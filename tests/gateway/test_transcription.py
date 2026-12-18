import hashlib
import os
import sqlite3
import threading
import time
from contextlib import closing
from typing import TYPE_CHECKING, BinaryIO, final
from unittest.mock import patch

from bazarr_scribe_adapter.gateway import transcription
from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.storage import jobs

from .case import ENGLISH, ENGLISH_SRT, PCM, SRT, TURKISH, VIDEO, GatewayCase

if TYPE_CHECKING:
    from httpx import Response


@final
class TranscriptionTests(GatewayCase):
    def test_exact_path_duration_and_cache(self) -> None:
        jobs.arm(VIDEO, 1.99)
        self.assertEqual(self.asr().status_code, 403)
        jobs.arm(VIDEO, 2)
        self.assertEqual(self.asr(video_file=VIDEO + "x").status_code, 403)
        response = self.asr()
        self.assertEqual((response.status_code, response.text), (200, SRT))
        # A cache hit for identical PCM does not consume any permit.
        self.assertEqual(self.asr(video_file=VIDEO + "x").text, SRT)
        self.assertEqual(self.asr(bytes(3200)).status_code, 403)
        self.assertEqual(len(self.provider.calls), 1)
        with self.assertRaises(ValueError):
            jobs.arm(VIDEO, 3)

    def test_failure_is_empty_and_never_resubmitted(self) -> None:
        jobs.arm(VIDEO, 2)
        self.reject_submission(ScribeError("sensitive message"))
        response = self.asr()
        self.assertEqual((response.status_code, response.content), (502, b""))
        self.assertEqual(self.asr().status_code, 409)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_failure_logs_only_verified_evidence_as_recoverable(self) -> None:
        self.review_dir.mkdir()
        self.reject_submission(ScribeError("provider detail"))
        fingerprint = hashlib.sha256(PCM).hexdigest()
        for profile, mode, reason in [
            (TURKISH, 0o200, "no verified complete response"),
            (ENGLISH, 0o600, "saved provider response available for review"),
        ]:
            target = profile.evidence_dir(self.review_dir)
            target.mkdir(parents=True, exist_ok=True)
            pending = target / f".{fingerprint}.json.pending"
            pending.touch(mode=mode)
            jobs.arm(VIDEO, 2, profile)
            with self.assertLogs(transcription.logger, level="WARNING") as logs:
                self.assertEqual(self.asr(language=profile.language).status_code, 502)
            self.assertIn(reason, logs.output[0])
            self.assertNotIn("provider detail", logs.output[0])

    def test_single_job_across_requests(self) -> None:
        started = threading.Event()
        finish = threading.Event()
        responses: list[Response] = []

        def wait_for_finish(audio: BinaryIO, duration: float, profile: Profile) -> object:
            started.set()
            self.assertTrue(finish.wait(5))
            return self.transcribe(audio, duration, profile)

        self.provider.respond = wait_for_finish
        jobs.arm(VIDEO, 2)
        thread = threading.Thread(target=lambda: responses.append(self.asr()))
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertEqual(self.asr().status_code, 503)
        finally:
            finish.set()
            thread.join(5)
        self.assertEqual(responses[0].status_code, 200)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_unarmed_requests_never_reach_provider(self) -> None:
        self.assertEqual(self.asr().status_code, 403)
        self.assertEqual(self.provider.calls, [])

    def test_pre_submission_failure_requires_fresh_operator_permit(self) -> None:
        for index, reason in enumerate(("connection was not established", "missing key"), start=1):
            with self.subTest(reason=reason):
                jobs.arm(VIDEO, 2)
                self.reject_submission(NotSubmitted(reason))
                self.assertEqual(self.asr().status_code, 503)
                self.assertEqual(self.asr().status_code, 403)
                self.assertEqual(self.provider.calls, [TURKISH] * index)
        jobs.arm(VIDEO, 2)
        self.provider.respond = self.transcribe
        response = self.asr()
        self.assertEqual((response.status_code, response.text), (200, SRT))
        self.assertEqual(self.provider.calls, [TURKISH] * 3)

    def test_two_languages_require_separate_permits_and_cache_entries(self) -> None:
        jobs.arm(VIDEO, 2)
        self.assertEqual(self.asr(language="en").status_code, 403)
        turkish = self.asr()
        self.assertEqual((turkish.status_code, turkish.text), (200, SRT))
        self.assertEqual(self.asr(language="en").status_code, 403)
        jobs.arm(VIDEO, 2, ENGLISH)
        english = self.asr(language="en")
        self.assertEqual((english.status_code, english.text), (200, ENGLISH_SRT))
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.asr(language="en").text, ENGLISH_SRT)
        self.assertEqual(self.provider.calls, [TURKISH, ENGLISH])

    def test_caption_config_and_vtt_reuse(self) -> None:
        english_captions = Profile("en", "eng", captions=True)
        jobs.arm(VIDEO, 2, english_captions)
        with patch.dict(os.environ, {"SCRIBE_CAPTIONS": "true"}):
            response = self.asr(language="en")
        self.assertEqual((response.status_code, response.text), (200, ENGLISH_SRT))
        vtt = self.asr(language="en", captions="true", output="vtt")
        self.assertEqual(vtt.status_code, 200)
        self.assertEqual(vtt.headers["content-type"].split(";")[0], "text/vtt")
        self.assertTrue(vtt.text.startswith("WEBVTT\n"))
        self.assertIn("00:00:00.500 --> 00:00:01.500\nHello", vtt.text)
        self.assertEqual(self.provider.calls, [english_captions])

    def test_legacy_turkish_database_preserves_cache_and_unused_permit(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        other_video = VIDEO + ".new"
        with closing(sqlite3.connect(self.state_dir / "scribe.sqlite3")) as conn, conn:
            _ = conn.executescript("""
                CREATE TABLE permits (
                    path_hash TEXT PRIMARY KEY, expires REAL NOT NULL,
                    max_seconds REAL NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE jobs (
                    fingerprint TEXT NOT NULL, revision TEXT NOT NULL, status TEXT NOT NULL,
                    srt TEXT, path_hash TEXT NOT NULL, duration REAL NOT NULL,
                    PRIMARY KEY (fingerprint, revision)
                );
            """)
            _ = conn.executemany(
                "INSERT INTO permits VALUES (?, ?, ?, ?)",
                [
                    (hashlib.sha256(VIDEO.encode("utf-8")).hexdigest(), time.time() + 600, 2, 1),
                    (
                        hashlib.sha256(other_video.encode("utf-8")).hexdigest(),
                        time.time() + 600,
                        2,
                        0,
                    ),
                ],
            )
            _ = conn.execute(
                "INSERT INTO jobs VALUES (?, 'scribe-v3:tr:srt:1', 'success', ?, ?, 2)",
                (fingerprint, SRT, hashlib.sha256(VIDEO.encode("utf-8")).hexdigest()),
            )
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.asr(language="en").status_code, 403)
        with self.assertRaisesRegex(ValueError, "already used"):
            jobs.arm(VIDEO, 2)
        with closing(jobs.connect()) as conn:
            other_fingerprint = hashlib.sha256(bytes(3200)).hexdigest()
            self.assertEqual(
                jobs.claim(conn, other_fingerprint, other_video, 0.1, ENGLISH), jobs.Claim(403)
            )
            self.assertEqual(
                jobs.claim(conn, other_fingerprint, other_video, 0.1, TURKISH), jobs.Claim(202)
            )
        self.assertEqual(self.provider.calls, [])

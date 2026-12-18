import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, cast, override
from unittest.mock import patch

import httpx

from bazarr_scribe_adapter.profiles import DEFAULT_LEGACY_PROFILE, Profile
from bazarr_scribe_adapter.scribe import provider
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.scribe.rendering import render_srt

from .tokens import audio_event, word

if TYPE_CHECKING:
    from collections.abc import Callable


class UploadTests(unittest.TestCase):
    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.audio: io.BytesIO = io.BytesIO(b"\x00\x01" * 16000)
        self.requests: int = 0

    @cached_property
    def directory(self) -> Path:
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    @property
    def review_dir(self) -> Path:
        return self.directory / "review"

    @property
    def key_path(self) -> Path:
        return self.directory / "key"

    @override
    def setUp(self) -> None:
        # Exercise multiple independent uploads without advancing the clock.
        _ = self.enterContext(patch("bazarr_scribe_adapter.scribe.pool._SPACING", 0.0))
        if not hasattr(os, "posix_fallocate"):
            # The mocked transport still writes to real disk. Use ftruncate as a
            # fixture on platforms that lack the Linux reservation syscall.
            _ = self.enterContext(
                patch.object(os, "posix_fallocate", create=True, new=self.reserve)
            )
        _ = self.key_path.write_text("fake-api-key\n", encoding="utf-8")
        _ = self.enterContext(patch.object(provider, "KEY_PATH", self.key_path))
        _ = self.enterContext(patch.object(provider, "REVIEW_DIR", self.review_dir))

    @staticmethod
    def reserve(descriptor: int, offset: int, length: int) -> None:
        os.ftruncate(descriptor, offset + length)

    def request(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
        profile: Profile = DEFAULT_LEGACY_PROFILE,
    ) -> str:
        def counted(request: httpx.Request) -> httpx.Response:
            self.requests += 1
            return handler(request)

        client = httpx.Client(transport=httpx.MockTransport(counted), trust_env=False)
        try:
            with patch.object(httpx, "Client", return_value=client):
                transcript = provider.transcribe(
                    self.audio, 1, profile, digest=hashlib.sha256(self.audio.getvalue()).digest()
                )
                return render_srt(transcript, 1, profile)
        finally:
            client.close()

    def test_posts_pcm_and_explicit_scribe_configuration(self) -> None:
        _ = self.audio.seek(500)

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), provider.API_URL)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["xi-api-key"], "fake-api-key")
            self.assertIn("multipart/form-data", request.headers["content-type"])
            body = request.read()
            for field, value in {
                "tag_audio_events": "false",
                "diarize": "false",
                "model_id": "scribe_v3",
                "language_code": "tur",
                "timestamps_granularity": "word",
                "file_format": "pcm_s16le_16",
            }.items():
                self.assertIn(f'name="{field}"\r\n\r\n{value}'.encode(), body)
            self.assertIn(self.audio.getvalue(), body)
            return httpx.Response(200, json={"words": [word("Merhaba.", 0, 0.8)]})

        self.assertIn("Merhaba.", self.request(handler))
        self.assertEqual(self.requests, 1)

    def test_profiles_submit_explicit_settings_and_store_distinct_evidence(self) -> None:
        for profile, text in (
            (DEFAULT_LEGACY_PROFILE, "Merhaba."),
            (Profile("fr", "fra"), "Bonjour."),
            (Profile("fr", "fra", captions=True), "Salut."),
        ):
            with self.subTest(profile=profile):
                transcript = {
                    "language_code": profile.language,
                    "words": [word(text, 0, 0.5), audio_event("(rires)", 0.5, 0.9)],
                }

                def handler(
                    request: httpx.Request,
                    profile: Profile = profile,
                    transcript: object = transcript,
                ) -> httpx.Response:
                    body = request.read()
                    self.assertIn(
                        f'name="language_code"\r\n\r\n{profile.provider_code}'.encode(), body
                    )
                    captions = str(profile.captions).lower()
                    self.assertIn(f'name="tag_audio_events"\r\n\r\n{captions}'.encode(), body)
                    return httpx.Response(200, json=transcript)

                subtitle = self.request(handler, profile)
                self.assertIn(text, subtitle)
                self.assertEqual("(rires)" in subtitle, profile.captions)
                digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
                saved = profile.evidence_dir(self.review_dir) / f"{digest}.json"
                self.assertEqual(cast("object", json.loads(saved.read_bytes())), transcript)
                with self.assertRaisesRegex(ScribeError, "pending operator review"):
                    _ = self.request(lambda request: self.fail("Duplicate charge"), profile)
        self.assertEqual(self.requests, 3)

    def test_success_is_recoverable_before_caller_commits(self) -> None:
        transcript = {"language_code": "tur", "words": [word("Merhaba.", 0, 0.8)]}
        _ = self.request(lambda request: httpx.Response(200, json=transcript))
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        saved = self.review_dir / f"{digest}.json"
        self.assertEqual(cast("object", json.loads(saved.read_bytes())), transcript)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)

    def test_missing_local_key_never_submits(self) -> None:
        self.key_path.unlink()
        with self.assertRaises(NotSubmitted):
            _ = self.request(lambda request: self.fail("unexpected paid request"))
        self.assertEqual(self.requests, 0)

    def test_review_staging_failure_happens_before_upload(self) -> None:
        with (
            patch.object(os, "open", side_effect=PermissionError("read-only")),
            self.assertRaises(NotSubmitted),
        ):
            _ = self.request(lambda request: self.fail("unexpected paid request"))
        self.assertEqual(self.requests, 0)

    def test_insufficient_reserved_space_never_submits(self) -> None:
        with (
            patch.object(os, "posix_fallocate", side_effect=OSError("no space")),
            self.assertRaises(NotSubmitted),
        ):
            _ = self.request(lambda request: self.fail("unexpected paid request"))
        self.assertEqual(self.requests, 0)
        self.assertEqual(list(self.review_dir.iterdir()), [])

    def test_publish_failure_preserves_pending_paid_response(self) -> None:
        with (
            patch.object(os, "replace", side_effect=OSError("rename failed")),
            self.assertRaisesRegex(OSError, "rename failed"),
        ):
            _ = self.request(
                lambda request: httpx.Response(200, json={"words": [word("Merhaba.", 0, 0.8)]})
            )
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        pending = self.review_dir / f".{digest}.json.pending"
        self.assertEqual(
            cast("object", json.loads(pending.read_bytes())), {"words": [word("Merhaba.", 0, 0.8)]}
        )
        self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o600)
        with self.assertRaisesRegex(ScribeError, "pending operator review"):
            _ = self.request(lambda request: self.fail("Duplicate charge"))

    def test_transport_failure_classification(self) -> None:
        for kind, was_unsent in (
            (httpx.ConnectError, True),
            (httpx.ConnectTimeout, True),
            (httpx.PoolTimeout, True),
            (httpx.UnsupportedProtocol, True),
            (httpx.WriteTimeout, False),
            (httpx.ReadTimeout, False),
            (httpx.RemoteProtocolError, False),
        ):

            def fail(
                request: httpx.Request, kind: type[httpx.TransportError] = kind
            ) -> httpx.Response:
                raise kind("mock transport failure", request=request)

            with self.subTest(kind=kind):
                with self.assertRaises(ScribeError) as failure:
                    _ = self.request(fail)
                self.assertEqual(isinstance(failure.exception, NotSubmitted), was_unsent)

    def test_http_failure_preserves_no_response_body_and_does_not_retry(self) -> None:
        with self.assertRaisesRegex(ScribeError, "^ElevenLabs returned HTTP 429$") as failure:
            _ = self.request(lambda request: httpx.Response(429, text="private response"))
        self.assertNotIsInstance(failure.exception, NotSubmitted)
        self.assertEqual(self.requests, 1)

    def test_confirmed_throttling_is_unbilled_without_immediate_retry(self) -> None:
        with self.assertRaises(NotSubmitted):
            _ = self.request(
                lambda request: httpx.Response(
                    429, json={"detail": {"code": "rate_limit_exceeded"}}
                )
            )
        self.assertEqual(self.requests, 1)

    def test_response_cap(self) -> None:
        with (
            patch.object(provider, "RESPONSE_LIMIT", 4),
            self.assertRaisesRegex(ScribeError, "response limit"),
        ):
            _ = self.request(lambda request: httpx.Response(200, content=b"12345"))
        self.assertEqual(self.requests, 1)

    def test_invalid_json_is_reported_safely(self) -> None:
        with self.assertRaisesRegex(ScribeError, "invalid transcript JSON"):
            _ = self.request(lambda request: httpx.Response(200, content=b"private response"))
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        saved = self.review_dir / f"{digest}.json"
        self.assertEqual(saved.read_bytes(), b"private response")
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        with self.assertRaisesRegex(ScribeError, "pending operator review"):
            _ = self.request(lambda request: self.fail("Duplicate charge"))
        self.assertEqual(self.requests, 1)

    def test_paid_quality_failure_is_preserved_and_prevents_rebilling(self) -> None:
        transcript = {
            "language_code": "tur",
            "words": [word(f"sözcük{index}", 0, 0) for index in range(182)],
        }
        with self.assertRaisesRegex(ScribeError, "timing is physically impossible"):
            _ = self.request(lambda request: httpx.Response(200, json=transcript))
        digest = hashlib.sha256(self.audio.getvalue()).hexdigest()
        review_file = self.review_dir / f"{digest}.json"
        self.assertEqual(cast("object", json.loads(review_file.read_bytes())), transcript)
        self.assertEqual(stat.S_IMODE(review_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.review_dir.stat().st_mode), 0o700)
        self.assertEqual(list(self.review_dir.iterdir()), [review_file])
        with self.assertRaisesRegex(ScribeError, "pending operator review"):
            _ = self.request(lambda request: self.fail("Duplicate charge"))
        self.assertEqual(self.requests, 1)

import hashlib
import io
import os
import stat
import sys
from contextlib import closing, redirect_stderr
from typing import final
from unittest.mock import patch

from bazarr_scribe_adapter import cli
from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.storage import jobs, recovery

from .case import ENGLISH, ENGLISH_SRT, PCM, SRT, TURKISH, VIDEO, GatewayCase


@final
class RecoveryTests(GatewayCase):
    def test_cli_selects_profile_and_requires_confirmation_for_release(self) -> None:
        with (
            patch.dict(os.environ, clear=True),
            patch.object(sys, "argv", ["scribe", "--arm", VIDEO, "2"]),
        ):
            cli.main()
            self.assertEqual(self.asr().status_code, 200)
            with self.assertRaisesRegex(ValueError, "already used"):
                jobs.arm(VIDEO, 2, TURKISH)
        with (
            patch.object(sys, "argv", ["scribe", "--arm", VIDEO, "2"]),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            cli.main()
        with patch.dict(os.environ, {"SCRIBE_LANGUAGES": "fr:fra", "SCRIBE_CAPTIONS": "true"}):
            with patch.object(sys, "argv", ["scribe", "--no-captions", "--arm", VIDEO, "2"]):
                cli.main()
            profile = Profile("fr", "fra")
            with closing(jobs.connect()) as conn:
                self.assertEqual(
                    jobs.claim(conn, hashlib.sha256(PCM).hexdigest(), VIDEO, 2, profile),
                    jobs.Claim(202),
                )
            with (
                patch.object(sys, "argv", ["scribe", "--no-captions", "--release", VIDEO]),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                cli.main()
            with patch.object(
                sys, "argv", ["scribe", "--no-captions", "--release", VIDEO, "--confirm-no-charge"]
            ):
                cli.main()
            with closing(jobs.connect()) as conn:
                self.assertEqual(
                    jobs.claim(conn, hashlib.sha256(PCM).hexdigest(), VIDEO, 2, profile),
                    jobs.Claim(403),
                )

    def test_release_requires_idle_failed_job_without_evidence_then_fresh_permit(self) -> None:
        jobs.arm(VIDEO, 2)
        self.reject_submission(ScribeError("rejected"))
        self.assertEqual(self.asr().status_code, 502)
        with jobs.exclusive_job(), self.assertRaisesRegex(ValueError, "active"):
            recovery.release(VIDEO)
        self.review_dir.mkdir()
        evidence = self.review_dir / f".{hashlib.sha256(PCM).hexdigest()}.json.pending"
        evidence.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "response exists"):
            recovery.release(VIDEO)
        evidence.unlink()
        self.assertEqual(self.asr().status_code, 409)
        recovery.release(VIDEO)
        self.assertEqual(self.asr().status_code, 403)
        self.assertEqual(self.provider.calls, [TURKISH])
        jobs.arm(VIDEO, 2)
        self.provider.respond = self.transcribe
        self.assertEqual(self.asr().text, SRT)
        with self.assertRaisesRegex(ValueError, "failed or claimed job"):
            recovery.release(VIDEO)

    def test_import_interrupted_job_requires_matching_evidence_and_idle_worker(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        jobs.arm(VIDEO, 2)
        with closing(jobs.connect()) as conn:
            self.assertEqual(jobs.claim(conn, fingerprint, VIDEO, 2), jobs.Claim(202))
        subtitle = self.state_dir / "verified.srt"
        _ = subtitle.write_text(SRT, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "no saved response"):
            recovery.import_srt(VIDEO, subtitle)
        self.review_dir.mkdir()
        pending = self.review_dir / f".{fingerprint}.json.pending"
        _ = pending.write_bytes(b"{}")
        pending.chmod(0o200)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            recovery.import_srt(VIDEO, subtitle)
        pending.chmod(0o600)
        with jobs.exclusive_job(), self.assertRaisesRegex(ValueError, "active"):
            recovery.import_srt(VIDEO, subtitle)
        recovery.import_srt(VIDEO, subtitle)
        self.assertEqual(self.asr().text, SRT)
        with self.assertRaisesRegex(ValueError, "already used"):
            jobs.arm(VIDEO, 2)
        self.assertEqual(self.provider.calls, [])

    def test_manually_reviewed_import_has_no_provider_call(self) -> None:
        jobs.arm(VIDEO, 2)
        self.reject_submission(ScribeError("review required"))
        self.assertEqual(self.asr().status_code, 502)
        subtitle = self.state_dir / "verified.srt"
        _ = subtitle.write_text("broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            recovery.import_srt(VIDEO, subtitle)
        self.assertEqual(self.asr().status_code, 409)
        fingerprint = hashlib.sha256(PCM).hexdigest()
        self.review_dir.mkdir()
        evidence = self.review_dir / f"{fingerprint}.json"
        evidence.symlink_to(subtitle)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            recovery.import_srt(VIDEO, subtitle)
        evidence.unlink()
        _ = evidence.write_bytes(b"{}")
        evidence.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private regular file"):
            recovery.import_srt(VIDEO, subtitle)
        evidence.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "did not pass"):
            recovery.import_srt(VIDEO, subtitle)
        _ = subtitle.write_text(SRT, encoding="utf-8")
        recovery.import_srt(VIDEO, subtitle)
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_review_evidence_is_isolated_by_language(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        jobs.arm(VIDEO, 2, TURKISH)
        jobs.arm(VIDEO, 2, ENGLISH)
        with closing(jobs.connect()) as conn:
            self.assertEqual(jobs.claim(conn, fingerprint, VIDEO, 2, TURKISH), jobs.Claim(202))
            self.assertEqual(jobs.claim(conn, fingerprint, VIDEO, 2, ENGLISH), jobs.Claim(202))
        subtitle = self.state_dir / "verified.srt"
        _ = subtitle.write_text(SRT, encoding="utf-8")
        self.review_dir.mkdir()
        evidence = self.review_dir / f"{fingerprint}.json"
        _ = evidence.write_bytes(b"{}")
        evidence.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "no saved response"):
            recovery.import_srt(VIDEO, subtitle, ENGLISH)
        recovery.import_srt(VIDEO, subtitle, TURKISH)
        self.assertEqual(self.asr().text, SRT)
        self.assertEqual(self.asr(language="en").status_code, 409)
        english_dir = ENGLISH.evidence_dir(self.review_dir)
        english_dir.mkdir()
        english_evidence = english_dir / f"{fingerprint}.json"
        _ = english_evidence.write_bytes(b"{}")
        english_evidence.chmod(0o600)
        _ = subtitle.write_text(ENGLISH_SRT, encoding="utf-8")
        recovery.import_srt(VIDEO, subtitle, ENGLISH)
        self.assertEqual(self.asr(language="en").text, ENGLISH_SRT)
        self.assertEqual(self.provider.calls, [])

    def test_release_archives_only_incomplete_private_pending_claim(self) -> None:
        fingerprint = hashlib.sha256(PCM).hexdigest()
        jobs.arm(VIDEO, 2)
        with closing(jobs.connect()) as conn:
            self.assertEqual(jobs.claim(conn, fingerprint, VIDEO, 2), jobs.Claim(202))
        with jobs.exclusive_job(), self.assertRaisesRegex(ValueError, "active"):
            recovery.release(VIDEO)
        self.review_dir.mkdir()
        evidence = self.review_dir / f".{fingerprint}.json.pending"
        evidence.touch()
        with self.assertRaisesRegex(ValueError, "response exists"):
            recovery.release(VIDEO)
        self.assertEqual(self.asr().status_code, 409)
        evidence.chmod(0o200)
        inode = evidence.stat().st_ino
        recovery.release(VIDEO)
        (archive,) = self.review_dir.glob(f".{fingerprint}.json.incomplete-*")
        self.assertEqual(archive.stat().st_ino, inode)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o200)
        self.assertFalse(evidence.exists())
        self.assertEqual(self.asr().status_code, 403)
        self.assertEqual(self.provider.calls, [])

import hashlib
import io
import json
import sys
import time
from contextlib import closing, redirect_stdout
from typing import TYPE_CHECKING, BinaryIO, cast, final, override
from unittest.mock import patch

import httpx

from bazarr_scribe_adapter import cli, settings
from bazarr_scribe_adapter.gateway import transcription
from bazarr_scribe_adapter.scribe import provider, spans
from bazarr_scribe_adapter.settings import Settings
from bazarr_scribe_adapter.storage import budget, jobs, recovery, repairs

from .case import TURKISH, VIDEO, GatewayCase

if TYPE_CHECKING:
    from bazarr_scribe_adapter.profiles import Profile

AUDIO = bytes(30 * 32_000)
FINGERPRINT = hashlib.sha256(AUDIO).hexdigest()
# A shouted word loops with zero length between clean speech.
PRIMARY = {
    "language_code": "tur",
    "words": [
        {"type": "word", "text": "Gel", "start": 1.0, "end": 1.5},
        {"type": "word", "text": "buraya.", "start": 8.0, "end": 8.5},
        *({"type": "word", "text": "hayır,", "start": 10.0, "end": 10.0} for _ in range(10)),
        {"type": "word", "text": "Sonra", "start": 11.5, "end": 12.0},
        {"type": "word", "text": "konuşuruz.", "start": 12.1, "end": 12.9},
    ],
}
# Cuts land at the first quiet frame in the 0.35 s before each clean word: 8.55 s and 11.2 s.
SLICE = (136_960, 179_361)
GOOD = {
    "language_code": "tur",
    "words": [
        {"type": "word", "text": "Hayır", "start": 0.8, "end": 1.0},
        {"type": "spacing", "text": " ", "start": 1.0, "end": 1.05},
        {"type": "word", "text": "dedim.", "start": 1.05, "end": 1.4},
    ],
}
# As many stacked words as a cluster fault: a loop, never retimed.
LOOP = {
    "language_code": "tur",
    "words": [{"type": "word", "text": "hayır", "start": 0.4, "end": 0.4} for _ in range(24)],
}
# A short, confident run stacked on one instant between clean words: kept, with spread timing.
STACKED = {
    "language_code": "tur",
    "words": [
        {"type": "word", "text": "Hayır", "start": 0.2, "end": 0.5},
        *(
            {"type": "word", "text": "hayır,", "start": 1.5, "end": 1.5, "logprob": -0.1}
            for _ in range(8)
        ),
        {"type": "word", "text": "dedim.", "start": 2.0, "end": 2.4},
    ],
}
THROTTLED = httpx.Response(429, json={"detail": {"code": "rate_limit_exceeded"}})


def field(request: httpx.Request, name: str) -> str | None:
    marker = f'name="{name}"\r\n\r\n'.encode()
    body = request.read()
    if marker not in body:
        return None
    return body.split(marker, 1)[1].split(b"\r\n", 1)[0].decode()


@final
class RepairTests(GatewayCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.slices: list[httpx.Request] = []
        self.answers: list[httpx.Response] = []

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(patch("bazarr_scribe_adapter.scribe.pool._SPACING", 0.0))
        for module in (settings, provider):
            _ = self.enterContext(patch.object(module, "REVIEW_DIR", self.review_dir))
        _ = self.enterContext(patch.object(provider, "KEY_PATH", self.state_dir / "key"))
        transport = httpx.MockTransport(self.slice)
        real = httpx.Client

        def client(**_options: object) -> httpx.Client:
            return real(transport=transport, trust_env=False)

        _ = self.enterContext(patch.object(httpx, "Client", side_effect=client))
        self.provider.respond = self.primary

    def primary(self, audio: BinaryIO, duration: float, profile: Profile) -> object:
        """Save the paid primary response exactly where the real provider would."""
        self.assertEqual((audio.read(), duration), (AUDIO, 30.0))
        path = profile.evidence_dir(self.review_dir) / f"{FINGERPRINT}.json"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(PRIMARY), encoding="utf-8")
        path.chmod(0o600)
        return PRIMARY

    def slice(self, request: httpx.Request) -> httpx.Response:
        self.slices.append(request)
        self.assertEqual(field(request, "file_format"), "pcm_s16le_16")
        self.assertEqual(field(request, "language_code"), "tur")
        self.assertIn(bytes((SLICE[1] - SLICE[0]) * 2), request.read())
        return self.answers.pop(0)

    def ladder(self) -> list[tuple[str | None, str | None]]:
        return [(field(r, "model_id"), field(r, "temperature")) for r in self.slices]

    def records(self) -> list[tuple[object, ...]]:
        with closing(jobs.connect()) as conn:
            return cast(
                "list[tuple[object, ...]]",
                conn.execute(
                    "SELECT sequence, first_sample, end_sample, model_id, temperature, account, status FROM repairs ORDER BY sequence"
                ).fetchall(),
            )

    def test_fault_is_re_transcribed_and_spliced_at_exact_offset(self) -> None:
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=GOOD)]
        response = self.asr(AUDIO)
        self.assertEqual(response.status_code, 200)
        self.assertIn("00:00:09,360 --> 00:00:09,960\nHayır dedim.", response.text)
        self.assertIn("Gel", response.text)
        self.assertIn("Sonra konuşuruz.", response.text)
        self.assertNotIn("hayır,", response.text)
        self.assertEqual(self.ladder(), [("scribe_v3", None)])
        self.assertEqual(self.records(), [(1, *SLICE, "scribe_v3", None, "@single", "saved")])
        saved = self.review_dir / f"{FINGERPRINT}.repair-1.json"
        self.assertTrue(repairs.private_file(saved))
        # The repaired subtitle is cached. Replays never pay again.
        self.assertEqual(self.asr(AUDIO).text, response.text)
        self.assertEqual((len(self.provider.calls), len(self.slices)), (1, 1))

    def test_retry_ladder_raises_temperature_then_falls_back_to_v2(self) -> None:
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=LOOP), httpx.Response(200, json=LOOP)]
        self.answers.append(httpx.Response(200, json=GOOD))
        self.assertEqual(self.asr(AUDIO).status_code, 200)
        self.assertEqual(
            self.ladder(), [("scribe_v3", None), ("scribe_v3", "0.2"), ("scribe_v2", None)]
        )

    def test_stacked_words_are_kept_only_after_every_rung_fails(self) -> None:
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=STACKED) for _ in range(3)]
        response = self.asr(AUDIO)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.ladder()), 3)
        self.assertIn("00:00:08,000 --> 00:00:12,000\nburaya. Hayır hayır, hayır,", response.text)
        self.assertEqual(response.text.count("hayır,"), 8)

    def test_stacked_words_need_the_other_model_to_agree(self) -> None:
        jobs.arm(VIDEO, 30)
        # scribe_v2 hears the same words around a different one, so neither v3 rung may
        # respace its repeats.
        heard = cast("list[dict[str, object]]", STACKED["words"])
        other = {
            **STACKED,
            "words": [heard[0], *({**w, "text": "Of!"} for w in heard[1:-1]), heard[-1]],
        }
        self.answers = [httpx.Response(200, json=STACKED) for _ in range(2)]
        self.answers.append(httpx.Response(200, json=other))
        self.assertEqual(self.asr(AUDIO).status_code, 502)
        self.assertEqual(len(self.ladder()), 3)

    def test_a_valid_later_rung_wins_over_stacked_words(self) -> None:
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=STACKED) for _ in range(2)]
        self.answers.append(httpx.Response(200, json=GOOD))
        response = self.asr(AUDIO)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Hayır dedim.", response.text)
        self.assertNotIn("hayır,", response.text)

    def test_caps_block_before_any_repair_request(self) -> None:
        jobs.arm(VIDEO, 30)
        # The planner gate refuses the plan before the ledger sees any slice.
        with patch.object(spans, "repair_allowance", return_value=1.0):
            self.assertEqual(self.asr(AUDIO).status_code, 502)
        self.assertEqual((self.slices, self.records()), ([], []))
        # Another path cannot repair this job, so it cannot retire this path's block.
        jobs.arm(VIDEO + ".copy", 30)
        self.assertEqual(self.asr(AUDIO, video_file=VIDEO + ".copy").status_code, 409)
        jobs.arm(VIDEO, 30)
        # The re-armed permit cannot fund a whole new transcript of changed audio.
        self.assertEqual(self.asr(AUDIO[:-2] + b"\x01\x00").status_code, 403)
        # It retries repair only. The primary response is reused.
        self.answers = [httpx.Response(200, json=GOOD)]
        self.assertEqual(self.asr(AUDIO).status_code, 200)
        self.assertEqual((len(self.provider.calls), len(self.slices)), (1, 1))

    def test_crash_after_saved_response_never_pays_again(self) -> None:
        class Crash(BaseException):
            pass

        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=GOOD)]
        with (
            patch.object(repairs.Call, "saved", side_effect=Crash),
            self.assertRaises(Crash),
        ):
            _ = transcription.process_audio(
                io.BytesIO(AUDIO), len(AUDIO), bytes.fromhex(FINGERPRINT), VIDEO, TURKISH, "srt"
            )
        self.assertEqual(self.records(), [(1, *SLICE, "scribe_v3", None, "@single", "sending")])
        # The interrupted job stays blocked: nothing is resent automatically.
        self.assertEqual(self.asr(AUDIO).status_code, 409)
        with jobs.exclusive_job(), self.assertRaisesRegex(ValueError, "already used"):
            jobs.arm(VIDEO, 30)
        # An idle re-arm retries repair only and reuses the saved slice.
        jobs.arm(VIDEO, 30)
        response = self.asr(AUDIO)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Hayır dedim.", response.text)
        self.assertEqual((len(self.provider.calls), len(self.slices)), (1, 1))
        self.assertEqual(self.records()[0][-1], "saved")

    def test_response_saved_before_an_interrupted_rename_is_reused(self) -> None:
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=GOOD)]
        with patch("bazarr_scribe_adapter.scribe.provider.os.replace", side_effect=OSError("x")):
            self.assertEqual(self.asr(AUDIO).status_code, 502)
        pending = self.review_dir / f".{FINGERPRINT}.repair-1.json.pending"
        self.assertTrue(repairs.private_file(pending))
        jobs.arm(VIDEO, 30)
        recovery.rerender(VIDEO, TURKISH)
        self.assertIn("Hayır dedim.", self.asr(AUDIO).text)
        # Offline publication retires the re-armed permit.
        self.assertEqual(self.asr(AUDIO[:-2] + b"\x01\x00").status_code, 403)
        self.assertEqual((len(self.provider.calls), len(self.slices)), (1, 1))
        # A re-rendered subtitle comes from saved responses, so a recheck may judge it.
        self.assertFalse(recovery.recheck(VIDEO, TURKISH).marked)

    def test_unresolved_repair_blocks_until_operator_re_arms(self) -> None:
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(500)]
        self.assertEqual(self.asr(AUDIO).status_code, 502)
        self.assertEqual(self.records(), [(1, *SLICE, "scribe_v3", None, "@single", "sending")])
        with self.assertRaisesRegex(ValueError, "did not pass validation"):
            recovery.rerender(VIDEO, TURKISH)
        self.assertEqual(self.asr(AUDIO).status_code, 409)
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=GOOD)]
        self.assertEqual(self.asr(AUDIO).status_code, 200)
        self.assertEqual([row[-1] for row in self.records()], ["lost", "saved"])
        self.assertEqual((len(self.provider.calls), len(self.slices)), (1, 2))

    def test_automatic_repair_only_retry_and_budget(self) -> None:
        limits = budget.Limits(max_seconds=60, daily_seconds=31, monthly_seconds=600)
        config = Settings(mode="automatic", limits=limits)
        key = TURKISH.permit_key(VIDEO)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))

        def grant() -> bool:
            with closing(jobs.connect()) as conn, conn:
                _ = conn.execute("BEGIN IMMEDIATE")
                now = time.time()
                return budget.eligible(conn, key, limits, now) and budget.authorize(conn, key, now)

        self.assertTrue(grant())
        # 30 s primary plus a 2.65 s slice exceeds the 31 s daily limit.
        self.assertEqual(self.asr(AUDIO).status_code, 503)
        self.assertEqual((self.slices, self.records()), ([], []))
        self.assertTrue(grant())
        self.assertEqual(self.asr(AUDIO).status_code, 503)

        config = Settings(mode="automatic", limits=budget.Limits(60, 60, 600))
        with patch.object(settings, "load_settings", return_value=config):
            # Without fresh authorization, the saved failure is not retried.
            self.assertEqual(self.asr(AUDIO).status_code, 409)
            self.assertTrue(grant())
            self.answers = [THROTTLED]
            self.assertEqual(self.asr(AUDIO).status_code, 503)
            self.assertEqual(self.records()[0][-1], "unsent")
            # Let the account cooldown that followed the throttling lapse.
            (self.state_dir / "pool.sqlite3").unlink()
            self.assertTrue(grant())
            self.answers = [httpx.Response(200, json=GOOD)]
            self.assertEqual(self.asr(AUDIO).status_code, 200)
            with closing(jobs.connect()) as conn:
                # 30 s primary + 2.65 s slice leaves 27.35 s today.
                self.assertTrue(
                    budget.fits(conn, time.time(), config.limits or limits, 27 * 16_000)
                )
                self.assertFalse(
                    budget.fits(conn, time.time(), config.limits or limits, 28 * 16_000)
                )
            # A successful job replays from cache only.
            self.assertTrue(grant())
            self.assertEqual(len(self.provider.calls), 1)
            self.assertEqual(len(self.slices), 2)

    def test_operator_permit_repairs_are_not_held_to_automatic_limits(self) -> None:
        config = Settings(mode="automatic", limits=budget.Limits(60, 1, 600))
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(500)]
        self.assertEqual(self.asr(AUDIO).status_code, 502)
        # A permit re-armed for the blocked job pays for its repair beyond the daily limit.
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=GOOD)]
        self.assertEqual(self.asr(AUDIO).status_code, 200)
        self.assertEqual(len(self.slices), 2)
        with closing(jobs.connect()) as conn:
            # Both 2.65 s slices, the lost one included, still count against shared limits.
            self.assertFalse(budget.fits(conn, time.time(), budget.Limits(60, 6, 600), 16_000))

    def test_blocked_job_receives_no_automatic_grant(self) -> None:
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(200, json=LOOP) for _ in range(3)]
        self.assertEqual(self.asr(AUDIO).status_code, 502)
        self.assertEqual(self.asr(AUDIO).status_code, 409)
        self.assertEqual(len(self.slices), 3)
        limits = budget.Limits(60, 600, 600)
        key = TURKISH.permit_key(VIDEO)
        with closing(jobs.connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            self.assertFalse(budget.eligible(conn, key, limits, time.time()))
            self.assertFalse(budget.authorize(conn, key, time.time()))
        # A re-armed permit that lapses unused does not turn the path into a free one.
        jobs.arm(VIDEO, 30)
        later = time.time() + 2 * 86400
        with closing(jobs.connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            self.assertFalse(budget.eligible(conn, key, limits, later))
            self.assertFalse(budget.authorize(conn, key, later))

    def deliver_with_an_older_detector(self) -> str:
        jobs.arm(VIDEO, 30)
        # An older detector missed the loop and delivered it.
        with patch.object(spans, "MAX_ZERO_LENGTH_RUN", 100):
            delivered = self.asr(AUDIO).text
        self.assertIn("hayır,", delivered)
        return delivered

    def test_recheck_marks_a_delivered_job_for_a_repair_only_retry(self) -> None:
        delivered = self.deliver_with_an_older_detector()
        with jobs.exclusive_job(), self.assertRaisesRegex(ValueError, "active"):
            _ = recovery.recheck(VIDEO, TURKISH)
        argv = ["scribe", "--language", "tr", "--recheck", VIDEO]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output:
            cli.main()
        self.assertIn("Marked for a repair-only retry · 1 window(s) cover", output.getvalue())
        self.assertIn("0:00:08 to 0:00:12", output.getvalue())
        self.assertIn(
            "Run --language tr --no-captions --arm '/tv/Türkçe/episode.mkv' 30,", output.getvalue()
        )
        # Idempotent, and the cached subtitle stays in service. A grant only replays it.
        self.assertTrue(recovery.recheck(VIDEO, TURKISH).marked)
        self.assertEqual(self.asr(AUDIO).text, delivered)
        config = Settings(mode="automatic", limits=budget.Limits(60, 600, 600))
        with patch.object(settings, "load_settings", return_value=config):
            with closing(jobs.connect()) as conn, conn:
                _ = conn.execute("BEGIN IMMEDIATE")
                key = TURKISH.permit_key(VIDEO)
                self.assertTrue(budget.authorize(conn, key, time.time()))
            self.assertEqual(self.asr(AUDIO).text, delivered)
        self.assertEqual((len(self.provider.calls), self.slices), (1, []))
        # Only a permit re-armed for the path pays for the retry, and only of that audio.
        jobs.arm(VIDEO, 30)
        self.assertEqual(self.asr(AUDIO[:-2] + b"\x01\x00").status_code, 403)
        self.answers = [httpx.Response(200, json=GOOD)]
        self.assertIn("Hayır dedim.", self.asr(AUDIO).text)
        self.assertEqual((len(self.provider.calls), len(self.slices)), (1, 1))
        self.assertFalse(recovery.recheck(VIDEO, TURKISH).marked)
        (self.review_dir / f"{FINGERPRINT}.json").unlink()
        with self.assertRaisesRegex(ValueError, "no complete saved response"):
            _ = recovery.recheck(VIDEO, TURKISH)

    def test_a_failed_or_interrupted_retry_keeps_the_delivered_subtitle(self) -> None:
        delivered = self.deliver_with_an_older_detector()
        self.assertTrue(recovery.recheck(VIDEO, TURKISH).marked)
        jobs.arm(VIDEO, 30)
        self.answers = [httpx.Response(500)]
        self.assertEqual(self.asr(AUDIO).status_code, 502)
        self.assertEqual(self.asr(AUDIO).text, delivered)
        # The job stays marked, so the operator may re-arm it again.
        jobs.arm(VIDEO, 30)
        with closing(jobs.connect()) as conn:
            claimed = jobs.claim(conn, FINGERPRINT, VIDEO, 30.0, TURKISH)
        self.assertEqual(claimed, jobs.Claim(202, repair=True, recheck=True))
        # The service stopped mid-repair. The next request serves the subtitle again.
        self.assertEqual(self.asr(AUDIO).text, delivered)
        jobs.arm(VIDEO, 30)
        with closing(jobs.connect()) as conn:
            claimed = jobs.claim(conn, FINGERPRINT, VIDEO, 30.0, TURKISH)
            self.assertEqual(claimed, jobs.Claim(202, repair=True, recheck=True))
            # Automatic searches may replay the kept subtitle meanwhile.
            limits = budget.Limits(60, 600, 600)
            key = TURKISH.permit_key(VIDEO)
            self.assertTrue(budget.eligible(conn, key, limits, time.time()))
        # So does re-arming while idle, which also issues a fresh permit for the next retry.
        with self.assertRaisesRegex(ValueError, "already used"), jobs.exclusive_job():
            jobs.arm(VIDEO, 30)
        jobs.arm(VIDEO, 30)
        with closing(jobs.connect()) as conn:
            row = cast("tuple[str, str]", conn.execute("SELECT status, srt FROM jobs").fetchone())
            self.assertEqual(row, ("success", delivered))
            self.assertTrue(repairs.marked(conn, FINGERPRINT, TURKISH))

        # A retry that saved its slice before stopping is published offline by a recheck.
        class Crash(BaseException):
            pass

        self.answers = [httpx.Response(200, json=GOOD)]
        with (
            patch.object(transcription, "render_srt", side_effect=Crash),
            self.assertRaises(Crash),
        ):
            _ = transcription.process_audio(
                io.BytesIO(AUDIO), len(AUDIO), bytes.fromhex(FINGERPRINT), VIDEO, TURKISH, "srt"
            )
        self.assertTrue(recovery.recheck(VIDEO, TURKISH).published)
        self.assertIn("Hayır dedim.", self.asr(AUDIO).text)
        self.assertFalse(recovery.recheck(VIDEO, TURKISH).marked)

    def test_recheck_leaves_rejected_and_imported_subtitles_to_the_operator(self) -> None:
        jobs.arm(VIDEO, 30)
        with patch.object(spans, "repair_allowance", return_value=1.0):
            self.assertEqual(self.asr(AUDIO).status_code, 502)
        with self.assertRaisesRegex(ValueError, "not delivered"):
            _ = recovery.recheck(VIDEO, TURKISH)
        subtitle = self.state_dir / "verified.srt"
        _ = subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\nGel\n\n", encoding="utf-8")
        recovery.import_srt(VIDEO, subtitle, TURKISH)
        with self.assertRaisesRegex(ValueError, "published by an operator"):
            _ = recovery.recheck(VIDEO, TURKISH)
        self.assertEqual(self.asr(AUDIO).text, subtitle.read_text(encoding="utf-8"))

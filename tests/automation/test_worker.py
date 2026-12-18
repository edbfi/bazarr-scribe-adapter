import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.automation import queue, service, worker
from bazarr_scribe_adapter.automation.client import Bazarr
from bazarr_scribe_adapter.gateway import detection
from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.scribe.detect import Detection
from bazarr_scribe_adapter.settings import Instance, Settings, Sources
from bazarr_scribe_adapter.storage import budget, detections, jobs

VIDEO = "/library/episode.mkv"
SOURCE = "/library/episode.tr.srt"
INSTANCE = Instance("main", "http://bazarr", Path("/unused"), targets=("en", "da"))
LIMITS = budget.Limits(max_seconds=2, daily_seconds=3, monthly_seconds=4)
# Room for one language check of at most two 32-second excerpts.
CHECK_LIMITS = budget.Limits(max_seconds=2, daily_seconds=70, monthly_seconds=700)
PCM = b"\x05\x00" * 32_000


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.api: Bazarr
        self.audio: tuple[str, ...] = ("tr",)
        self.missing: tuple[str, ...] = ("tr", "da")
        self.indexed: tuple[str, ...] = ()
        self.translations: list[tuple[str, str]] = []
        self.claims: list[int] = []
        self.searches: int = 0
        self.regular_score: int | None = None
        self.native_searches: int = 0
        self.change_during_search: bool = False
        self.lose_reply: bool = False
        self.duration: float = 2
        self.languages: str = "tr:tur"
        self.sources: Sources = ()
        self.limits: budget.Limits = LIMITS
        # Scribe's answers to language checks, and whether Bazarr still asks for them.
        self.answers: list[Detection] = []
        self.checks: int = 0
        self.bazarr_asks: bool = True
        self.slow_search: bool = False

    @override
    async def asyncSetUp(self) -> None:
        state = self.enterContext(tempfile.TemporaryDirectory())
        _ = self.enterContext(patch.object(settings, "STATE_DIR", Path(state)))
        _ = self.enterContext(patch("bazarr_scribe_adapter.scribe.pool._SPACING", 0.0))
        client = await self.enterAsyncContext(
            httpx.AsyncClient(
                base_url="http://bazarr/api/", transport=httpx.MockTransport(self.reply)
            )
        )
        self.api = Bazarr(client)

    def reply(self, request: httpx.Request) -> httpx.Response:
        ids = {"sonarrEpisodeId": 7, "sonarrSeriesId": 3}
        flags = {"forced": False, "hi": False}
        match request.method, request.url.path:
            case "GET", "/api/episodes/wanted":
                rows = [ids] if self.missing else []
                return httpx.Response(200, json={"data": rows, "total": len(rows)})
            case "GET", "/api/episodes":
                item = {
                    **ids,
                    "path": VIDEO,
                    "audio_language": [{"code2": code} for code in self.audio],
                    "missing_subtitles": [{"code2": code, **flags} for code in self.missing],
                    "subtitles": [
                        {"id": i, "code2": code, "path": f"/library/episode.{code}.srt", **flags}
                        for i, code in enumerate(self.indexed, 1)
                    ],
                }
                return httpx.Response(200, json={"data": [item]})
            case "GET", "/api/providers/episodes":
                self.searches += 1
                if self.change_during_search:
                    self.indexed = ("tr",)
                if self.slow_search:
                    raise httpx.ReadTimeout("Bazarr is still encoding")
                if not self.audio and (not self.bazarr_asks or self.language_check() != "tr"):
                    return httpx.Response(200, json={"data": []})
                candidate = {
                    "provider": "whisperai",
                    "language": "tr",
                    "subtitle": "token",
                    "release_info": ["transcribe Turkish audio -> Turkish SRT"],
                    "forced": "False",
                    "hearing_impaired": "False",
                }
                candidates: list[dict[str, object]] = [dict(candidate)]
                if self.regular_score is not None:
                    candidates.append(
                        {
                            **candidate,
                            "provider": "other",
                            "score": 92,
                            "orig_score": self.regular_score,
                        }
                    )
                return httpx.Response(200, json={"data": candidates})
            case "PATCH", "/api/episodes/subtitles":
                self.native_searches += 1
                form = parse_qs(request.content.decode())
                self.assertEqual(
                    (form["episodeid"], form["seriesid"], form["language"]), (["7"], ["3"], ["tr"])
                )
                return httpx.Response(204)
            case "POST", "/api/providers/episodes":
                # Simulate Bazarr calling back before the download request returns.
                with jobs.exclusive_job() as acquired, closing(jobs.connect()) as conn:
                    self.assertTrue(acquired)
                    self.claims.append(
                        jobs.claim(
                            conn, hashlib.sha256(PCM).hexdigest(), VIDEO, self.duration
                        ).status
                    )
                return httpx.Response(204)
            case "PATCH", "/api/subtitles":
                form = parse_qs(request.content.decode())
                self.translations.append((form["path"][0], form["language"][0]))
                if self.lose_reply:
                    raise httpx.ReadTimeout(f"private request for {VIDEO}")
                return httpx.Response(204)
            case _:
                self.fail(f"unexpected {request.method} {request.url}")

    def language_check(self) -> str:
        """Bazarr uploads untagged audio and reads the adapter's answer."""

        def identify(_excerpt: bytes) -> Detection:
            self.checks += 1
            return self.answers.pop(0)

        with patch.object(detection, "identify", identify):
            response = detection.detect_audio(
                io.BytesIO(PCM), len(PCM), hashlib.sha256(PCM).digest(), VIDEO
            )
        return cast("dict[str, str]", json.loads(response.content))["language_code"]

    async def scan(self, mode: str, now: int = 1000, grace: int = 0) -> None:
        instance = replace(INSTANCE, sources=self.sources)
        config = Settings((instance,), mode=mode, grace_seconds=grace, limits=self.limits)
        # Reopen state each time to exercise persistence across worker restarts.
        with (
            closing(jobs.connect()) as db,
            patch.dict(os.environ, SCRIBE_LANGUAGES=self.languages, SCRIBE_CAPTIONS="false"),
            patch.object(settings, "load_settings", return_value=config),
            patch("time.time", return_value=now),
        ):
            queue.initialize(db)
            scanner = worker.Worker(config, instance, self.api, db)
            await service.scan(scanner, "episode")

    async def test_dry_run_plans_both_paths_without_reserving_work(self) -> None:
        with self.assertLogs("bazarr_scribe_adapter", "DEBUG") as logs:
            await self.scan("dry-run")
            self.indexed = ("tr",)
            await self.scan("dry-run")
        self.assertNotIn(VIDEO, "".join(logs.output))
        # Per-item plans stay at DEBUG. Each pass logs one summary.
        self.assertEqual(
            [record.getMessage() for record in logs.records if record.levelname == "INFO"],
            [
                "main · episodes · dry run · inspected 1 · would transcribe tr 1",
                "main · episodes · dry run · inspected 1 · would translate tr→da 1",
            ],
        )
        self.assertTrue(
            any(
                r.levelname == "DEBUG" and "would translate" in r.getMessage() for r in logs.records
            )
        )
        self.assertEqual(self.searches, 0)
        self.assertEqual(self.translations, [])
        await self.scan("translate")
        self.assertEqual(self.translations, [(SOURCE, "da")])

    async def test_translate_waits_for_index_then_tracks_each_target_past_wanted(self) -> None:
        self.missing = ("da", "en", "ur")
        await self.scan("translate")
        self.assertEqual(self.searches, 0)
        self.assertEqual(self.translations, [])
        self.indexed = ("tr",)
        await self.scan("translate")
        await self.scan("translate")
        self.assertCountEqual(self.translations, [(SOURCE, "da"), (SOURCE, "en")])
        self.missing = ()
        self.indexed = ("tr", "da", "en")
        await self.scan("translate")
        self.missing = ("da",)
        self.indexed = ("tr", "en")
        await self.scan("translate")
        self.assertEqual(self.translations.count((SOURCE, "da")), 2)

    async def test_uncertain_acknowledgement_stays_pending_until_explicit_retry(self) -> None:
        self.indexed = ("tr",)
        with patch.object(Bazarr, "translate", side_effect=httpx.ConnectTimeout("offline")):
            await self.scan("translate")
        self.lose_reply = True
        with self.assertLogs(worker.logger, "WARNING") as logs:
            await self.scan("translate")
        self.assertNotIn(VIDEO, "".join(logs.output))
        self.lose_reply = False
        await self.scan("translate")
        self.assertEqual(len(self.translations), 1)
        with closing(jobs.connect()) as db:
            queue.forget(db, INSTANCE.name, "episode", 7, "da")
        await self.scan("translate")
        self.assertEqual(len(self.translations), 2)

    async def test_automatic_grace_and_callback_then_wait_for_index(self) -> None:
        await self.scan("automatic", 1000, 10)
        await self.scan("automatic", 1009, 10)
        self.assertEqual(self.searches, 0)
        await self.scan("automatic", 1010, 10)
        self.assertEqual(self.claims, [202])
        await self.scan("automatic", 1011, 10)
        self.assertEqual(self.claims, [202])
        self.assertEqual(self.translations, [])
        self.indexed = ("tr",)
        await self.scan("automatic", 1012, 10)
        self.assertEqual(self.translations, [(SOURCE, "da")])

    async def test_refreshed_index_supersedes_transcription_candidate(self) -> None:
        self.change_during_search = True
        await self.scan("automatic")
        self.assertEqual(self.searches, 1)
        self.assertEqual(self.claims, [])
        with closing(jobs.connect()) as db:
            self.assertFalse(budget.active(db, 1000))
        await self.scan("automatic")
        self.assertEqual(self.translations, [(SOURCE, "da")])

    async def test_excluded_audio_language_never_starts_paid_work(self) -> None:
        self.missing = ("da",)
        await self.scan("automatic")
        self.assertEqual(self.searches, 0)
        self.indexed = ("tr",)
        await self.scan("automatic")
        self.assertEqual(self.translations, [(SOURCE, "da")])

    async def test_ambiguous_or_disabled_audio_never_starts_provider_search(self) -> None:
        self.missing = ("tr", "en", "da")
        for self.audio in (("en",), ("en", "ar")):
            await self.scan("automatic")
        self.languages = "tr:tur,en:eng"
        self.audio = ("tr", "en")
        await self.scan("automatic")
        # Bazarr may send the wrong track when a file uses the other ISO 639-2 code.
        self.languages = "fr:fra"
        self.missing = ("fr", "da")
        self.audio = ("en", "fr")
        await self.scan("automatic")
        self.assertEqual(self.searches, 0)

    async def test_one_enabled_language_among_several_audio_tracks(self) -> None:
        self.audio = ("ar", "tr")
        await self.scan("automatic")
        self.assertEqual(self.claims, [202])
        # Another audio language's subtitle cannot become the source by default.
        self.indexed = ("ar", "tr")
        await self.scan("translate")
        self.assertEqual(self.translations, [(SOURCE, "da")])

    async def test_no_paid_transcription_outside_targets_and_sources(self) -> None:
        self.sources = ("ar",)
        await self.scan("automatic")
        # Two indexed sources would keep translation ambiguous after transcription.
        self.sources = "all"
        self.audio = ("tr", "ar", "en")
        self.indexed = ("ar", "en")
        await self.scan("automatic")
        self.assertEqual(self.searches, 0)

    async def test_translation_sources_default_to_transcription_languages(self) -> None:
        self.audio = ("en",)
        self.missing = ("da",)
        self.indexed = ("en",)
        with self.assertLogs(service.logger, "INFO") as logs:
            await self.scan("dry-run")
            self.sources = ("en",)
            await self.scan("dry-run")
            self.sources = "all"
            await self.scan("dry-run")
            self.audio = self.indexed = ("en", "ar")
            await self.scan("dry-run")
        self.assertEqual(
            [line.rpartition(" · ")[2] for line in logs.output],
            [
                "nothing to do",
                "would translate en→da 1",
                "would translate en→da 1",
                "nothing to do",
            ],
        )
        await self.scan("translate")
        self.assertEqual(self.translations, [])
        self.sources = ("ar",)
        await self.scan("translate")
        self.assertEqual(self.translations, [("/library/episode.ar.srt", "da")])

    async def test_active_grant_defers_work_then_callback_enforces_actual_duration(self) -> None:
        with closing(jobs.connect()) as db, db:
            _ = db.execute("BEGIN IMMEDIATE")
            self.assertTrue(budget.authorize(db, "another", 1000))
        await self.scan("automatic")
        self.assertEqual(self.searches, 0)
        with closing(jobs.connect()) as db, db:
            budget.revoke(db, "another")
        with jobs.exclusive_job():
            await self.scan("automatic", 1001)
        self.assertEqual(self.searches, 0)
        self.duration = 2.1
        await self.scan("automatic", 1001)
        self.assertEqual(self.claims, [403])
        with closing(jobs.connect()) as db:
            self.assertFalse(budget.active(db, 1001))

    async def test_native_search_before_paid_fallback_and_again_for_better_match(self) -> None:
        self.regular_score = 333
        await self.scan("automatic")
        self.regular_score = 334
        await self.scan("automatic", 4600)
        self.assertEqual(self.native_searches, 2)
        self.assertEqual(self.claims, [])
        with closing(jobs.connect()) as db:
            self.assertFalse(budget.active(db, 4600))
        await self.scan("automatic", 8199)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 8200)
        self.assertEqual(self.claims, [202])

    async def test_dry_run_counts_untagged_audio_without_checking(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        with self.assertLogs(service.logger, "INFO") as logs:
            await self.scan("dry-run")
            await self.scan("translate")
        self.assertEqual(
            [line.rpartition(" · ")[2] for line in logs.output],
            ["would detect audio language 1"],
        )
        self.assertEqual((self.searches, self.checks), (0, 0))

    async def test_untagged_audio_is_checked_after_grace_then_transcribed(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.answers = [Detection("tur", 0.97)]
        await self.scan("automatic", 1000, 10)
        self.assertEqual(self.searches, 0)
        await self.scan("automatic", 1010, 10)
        self.assertEqual((self.searches, self.checks, self.claims), (1, 1, []))
        with closing(jobs.connect()) as db:
            self.assertFalse(detections.active(db, 1010))
        # The next pass treats the audio as Turkish. Bazarr's later upload is a cache hit.
        await self.scan("automatic", 1011, 10)
        self.assertEqual((self.searches, self.checks, self.claims), (2, 1, [202]))
        self.indexed = ("tr",)
        await self.scan("automatic", 1012, 10)
        self.assertEqual(self.translations, [(SOURCE, "da")])

    async def test_other_or_uncertain_language_is_checked_once(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.answers = [Detection("ara", 0.99)]
        for now in (1000, 5000, 9000):
            await self.scan("automatic", now)
        self.assertEqual((self.searches, self.checks, self.claims), (1, 1, []))

    async def test_check_waits_while_bazarr_remembers_an_earlier_answer(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.bazarr_asks = False
        await self.scan("automatic", 1000)
        await self.scan("automatic", 1001)
        self.assertEqual((self.searches, self.checks), (1, 0))
        with closing(jobs.connect()) as db:
            self.assertFalse(detections.active(db, 1001))
        self.bazarr_asks = True
        self.answers = [Detection("tur", 0.97)]
        await self.scan("automatic", 4600)
        await self.scan("automatic", 4601)
        self.assertEqual((self.searches, self.checks, self.claims), (3, 1, [202]))

    async def test_check_needs_room_for_one_excerpt(self) -> None:
        self.audio = ()
        self.limits = budget.Limits(max_seconds=2, daily_seconds=31, monthly_seconds=700)
        await self.scan("automatic")
        self.assertEqual((self.searches, self.checks), (0, 0))
        self.limits = budget.Limits(max_seconds=2, daily_seconds=34, monthly_seconds=700)
        self.answers = [Detection("tur", 0.97)]
        await self.scan("automatic")
        self.assertEqual((self.searches, self.checks), (1, 1))

    async def test_check_for_an_indexed_subtitle_to_translate(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.missing = ("da",)
        self.indexed = ("tr",)
        await self.scan("translate")
        self.assertEqual((self.searches, self.translations), (0, []))
        self.answers = [Detection("tur", 0.97)]
        await self.scan("automatic")
        self.assertEqual((self.searches, self.checks), (1, 1))
        await self.scan("translate")
        self.assertEqual(self.translations, [(SOURCE, "da")])

    async def test_unreachable_or_failing_bazarr_releases_the_grant(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        request = httpx.Request("GET", "http://bazarr/api/providers/episodes")

        def failure(status: int) -> httpx.HTTPStatusError:
            response = httpx.Response(status)
            return httpx.HTTPStatusError(str(status), request=request, response=response)

        for now, error, pending in (
            (1000, httpx.ConnectError("offline"), False),
            (4600, failure(500), False),
            # A proxy gave up while Bazarr may still upload. The grant lapses on its own.
            (8200, failure(504), True),
        ):
            with patch.object(Bazarr, "candidates", side_effect=error):
                await self.scan("automatic", now)
            with closing(jobs.connect()) as db:
                self.assertEqual(detections.active(db, now), pending)

    async def test_operator_check_does_not_skip_automatic_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.languages = "tr:tur,en:eng"
        # An operator armed English and checked the audio. It is Turkish.
        jobs.arm(VIDEO, 2, Profile("en", "eng"))
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(900), "tr")
        await self.scan("automatic", 1000, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [202])

    def check_as_bazarr(self, now: float = 1000) -> str:
        """A language check that arrives outside a worker search."""
        config = Settings(mode="automatic", limits=self.limits)
        with (
            patch.object(settings, "load_settings", return_value=config),
            patch.dict(os.environ, SCRIBE_LANGUAGES=self.languages, SCRIBE_CAPTIONS="false"),
            patch("time.time", return_value=now),
        ):
            return self.language_check()

    async def test_grant_outlives_a_search_that_times_out(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.slow_search = True
        await self.scan("automatic", 1000, 10)
        await self.scan("automatic", 1010, 10)
        # Bazarr finishes encoding and uploads after the worker gave up waiting.
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1100), "tr")
        with closing(jobs.connect()) as db:
            self.assertFalse(detections.active(db, 1100))
        # Grace already passed before the check. The transcription search starts at once.
        self.slow_search = False
        await self.scan("automatic", 1101, 10)
        self.assertEqual((self.checks, self.claims), (1, [202]))

    async def test_tag_added_while_waiting_keeps_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        # Bazarr learns the audio tag before the language check is due.
        self.audio = ("tr",)
        await self.scan("automatic", 1001, 60)
        self.assertEqual((self.searches, self.claims), (0, []))
        await self.scan("automatic", 1061, 60)
        self.assertEqual(self.claims, [202])

    async def test_cached_answer_for_a_renamed_file_keeps_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.seed_answer()
        self.assertEqual(self.check_as_bazarr(950), "tr")
        await self.scan("automatic", 1000, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 1060, 60)
        self.assertEqual((self.checks, self.claims), (0, [202]))

    async def test_worker_check_answered_from_cache_keeps_served_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.seed_answer()
        await self.scan("automatic", 1000, 60)
        await self.scan("automatic", 1060, 60)
        self.assertEqual((self.searches, self.checks, self.claims), (1, 0, []))
        await self.scan("automatic", 1061, 60)
        self.assertEqual(self.claims, [202])

    async def test_late_cache_answer_after_a_timeout_keeps_served_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.seed_answer()
        self.slow_search = True
        await self.scan("automatic", 1000, 10)
        await self.scan("automatic", 1010, 10)
        # Bazarr uploads after the worker gave up. The cache answers it.
        self.assertEqual(self.check_as_bazarr(1100), "tr")
        self.slow_search = False
        await self.scan("automatic", 1101, 10)
        self.assertEqual((self.checks, self.claims), (0, [202]))

    def seed_answer(self) -> None:
        """Another path already paid for this audio's check."""
        fingerprint = hashlib.sha256(PCM).hexdigest()
        paid = detections.Funding("permit:original", metered=False)
        with closing(jobs.connect()) as db:
            with db:
                _ = db.execute("BEGIN IMMEDIATE")
                sequence = detections.begin(db, fingerprint, "/library/old.mkv", paid, 1, 900)
            assert sequence is not None
            detections.finish(db, fingerprint, sequence, "done", Detection("tur", 0.97))

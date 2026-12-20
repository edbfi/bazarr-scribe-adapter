import hashlib
import io
import itertools
import json
import math
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import AsyncExitStack, closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast, override
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

from bazarr_scribe_adapter import cli, settings
from bazarr_scribe_adapter.automation import lifecycle, queue, service, worker
from bazarr_scribe_adapter.automation.client import Bazarr
from bazarr_scribe_adapter.automation.lingarr import Lingarr
from bazarr_scribe_adapter.automation.models import (
    UNKNOWN_AUDIO,
    Item,
    Kind,
    Ref,
    Subtitle,
    digest,
)
from bazarr_scribe_adapter.gateway import detection
from bazarr_scribe_adapter.profiles import DEFAULT_LEGACY_PROFILE, Profile
from bazarr_scribe_adapter.scribe.detect import Detection
from bazarr_scribe_adapter.settings import Instance, Settings, Sources
from bazarr_scribe_adapter.storage import budget, detections, jobs

if TYPE_CHECKING:
    from collections.abc import Callable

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
        self.lingarr: Lingarr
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
        # A status Bazarr answers translation requests with before queuing anything.
        self.refuse: int | None = None
        self.retry_after: str | None = None
        self.duration: float = 2
        self.languages: str = "tr:tur"
        self.sources: Sources = ()
        self.limits: budget.Limits = LIMITS
        # Scribe's answers to language checks, and whether Bazarr still asks for them.
        self.answers: list[Detection] = []
        self.checks: int = 0
        self.bazarr_asks: bool = True
        # The audio Bazarr uploads for the path during a provider search.
        self.upload: bytes = PCM
        self.slow_search: bool = False
        # Bazarr's in-memory job queue and Lingarr's request history.
        self.jobs: list[dict[str, object]] = []
        self.requests: list[dict[str, object]] = []
        self.lingarr_up: bool = True
        self.whisper_status: str = "Good"
        self.targets: tuple[str, ...] = INSTANCE.targets
        self.max_translations: int = 3
        # Bazarr's movies. None of them by default, as if every one had been removed.
        self.movies: list[dict[str, object]] = []

    @override
    async def asyncSetUp(self) -> None:
        state = self.enterContext(tempfile.TemporaryDirectory())
        _ = self.enterContext(patch.object(settings, "STATE_DIR", Path(state)))
        _ = self.enterContext(patch("bazarr_scribe_adapter.scribe.pool._SPACING", 0.0))
        worker.OFFERS.clear()
        self.addCleanup(worker.OFFERS.clear)
        worker.THROTTLED.clear()
        self.addCleanup(worker.THROTTLED.clear)
        client = await self.enterAsyncContext(
            httpx.AsyncClient(
                base_url="http://bazarr/api/", transport=httpx.MockTransport(self.reply)
            )
        )
        self.api = Bazarr(client)
        self.lingarr = Lingarr(
            await self.enterAsyncContext(
                httpx.AsyncClient(
                    base_url="http://lingarr/api/",
                    transport=httpx.MockTransport(self.lingarr_reply),
                )
            )
        )

    def lingarr_reply(self, request: httpx.Request) -> httpx.Response:
        if not self.lingarr_up:
            raise httpx.ConnectError("connection refused")
        match request.method, request.url.path:
            case "GET", "/api/TranslationRequest/requests":
                self.assertEqual(request.url.params["pageSize"], "100")
                items = sorted(self.requests, key=lambda r: cast("int", r["id"]), reverse=True)
                return httpx.Response(200, json={"items": items, "totalCount": len(items)})
            case "GET", "/api/TranslationRequest/active":
                active = [
                    {"mediaType": r["mediaType"], "status": r["status"]}
                    for r in self.requests
                    if r["status"] in ("Pending", "InProgress")
                ]
                return httpx.Response(200, json=active)
            case _:
                self.fail(f"unexpected Lingarr {request.method} {request.url}")

    def run_job(self, target: str, status: str, error: str | None = None) -> None:
        """Bazarr runs its oldest queued job for ``target`` and Lingarr records the outcome."""
        name = f"Translating from TR to {target.upper()} using Lingarr"
        self.jobs.remove(next(job for job in self.jobs if job["job_name"] == name))
        self.requests.append(
            {
                "id": len(self.requests) + 1,
                "title": "Show - S01E01 · episode.tr.srt",
                "sourceLanguage": "tr",
                "targetLanguage": target,
                "mediaType": "Episode",
                "subtitleToTranslate": SOURCE,
                "status": status,
                **({"errorMessage": error} if error else {}),
            }
        )
        if status == "Completed":
            self.index(target)

    def index(self, target: str) -> None:
        self.indexed = (*self.indexed, target)
        self.missing = tuple(code for code in self.missing if code != target)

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
            case "GET", "/api/movies/wanted":
                return httpx.Response(200, json={"data": [], "total": 0})
            case "GET", "/api/movies":
                return httpx.Response(200, json={"data": self.movies})
            case "GET", "/api/providers/episodes":
                self.searches += 1
                if self.change_during_search:
                    self.indexed = ("tr",)
                if self.slow_search:
                    raise httpx.ReadTimeout("Bazarr is still encoding")
                if not self.audio and (
                    not self.bazarr_asks or self.language_check(self.upload) != "tr"
                ):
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
                if self.refuse:
                    # Raw bytes, as a server sends them. httpx decodes non-UTF-8 as Latin-1.
                    after = (self.retry_after or "").encode("latin-1")
                    headers = [(b"Retry-After", after)] if after else []
                    return httpx.Response(self.refuse, headers=headers)
                name = f"Translating from TR to {form['language'][0].upper()} using Lingarr"
                # Bazarr drops a request identical to a queued one.
                if not any(job["job_name"] == name for job in self.jobs):
                    self.jobs.append({"job_name": name, "status": "pending"})
                if self.lose_reply:
                    raise httpx.ReadTimeout(f"private request for {VIDEO}")
                return httpx.Response(204)
            case "GET", "/api/system/jobs":
                finished = {
                    "job_name": "Translated from TR to EN using Lingarr",
                    "status": "failed",
                }
                return httpx.Response(200, json={"data": [*self.jobs, finished]})
            case "GET", "/api/providers":
                status = {"name": "whisperai", "status": self.whisper_status, "retry": "-"}
                return httpx.Response(200, json={"data": [status]})
            case _:
                self.fail(f"unexpected {request.method} {request.url}")

    def language_check(self, audio: bytes = PCM) -> str:
        """Bazarr uploads untagged audio and reads the adapter's answer."""

        def identify(_excerpt: bytes) -> Detection:
            self.checks += 1
            return self.answers.pop(0)

        with patch.object(detection, "identify", identify):
            response = detection.detect_audio(
                io.BytesIO(audio), len(audio), hashlib.sha256(audio).digest(), VIDEO
            )
        return cast("dict[str, str]", json.loads(response.content))["language_code"]

    async def scan(
        self, mode: str, now: float = 1000, grace: int = 0, kinds: tuple[Kind, ...] | None = None
    ) -> None:
        instance = replace(
            INSTANCE,
            sources=self.sources,
            targets=self.targets,
            max_translations=self.max_translations,
        )
        config = Settings((instance,), mode=mode, grace_seconds=grace, limits=self.limits)
        # Reopen state each time to exercise persistence across worker restarts.
        with (
            closing(jobs.connect()) as db,
            patch.dict(os.environ, SCRIBE_LANGUAGES=self.languages, SCRIBE_CAPTIONS="false"),
            patch.object(settings, "load_settings", return_value=config),
            patch("time.time", return_value=now),
            # Retries wait the full backoff.
            patch("random.random", return_value=1.0),
        ):
            queue.initialize(db)
            lifecycle.initialize(db)
            if kinds is None:
                # As the service does between passes.
                worker.THROTTLED.clear()
            # Every pass scans episodes, then movies, each with its own worker. Only episodes
            # are planned here, so a dry run of movies would only add an empty summary.
            for kind in kinds or (("episode",) if mode == "dry-run" else ("episode", "movie")):
                # As the service forgets a kind's offer when its scan starts.
                _ = worker.OFFERS.pop((instance.name, kind), None)
                scanner = worker.Worker(config, instance, self.api, db, True, self.lingarr)
                await service.scan(scanner, kind)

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

    async def test_unsent_request_is_forgotten_and_a_lost_reply_is_tracked(self) -> None:
        self.indexed = ("tr",)
        with patch.object(Bazarr, "translate", side_effect=httpx.ConnectTimeout("offline")):
            await self.scan("translate")
        self.lose_reply = True
        with self.assertLogs(worker.logger, "WARNING") as logs:
            await self.scan("translate")
        self.assertNotIn(VIDEO, "".join(logs.output))
        self.lose_reply = False
        # Bazarr still lists the job, so the request is not repeated.
        await self.scan("translate", 1500)
        self.assertEqual(len(self.translations), 1)
        with closing(jobs.connect()) as db:
            lifecycle.forget(db, INSTANCE.name, "episode", 7, "da")
        await self.scan("translate", 1500)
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

    async def test_upload_during_grace_is_checked_and_grace_still_holds(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.assertEqual((self.searches, self.checks), (0, 0))
        # Bazarr's own search uploads the audio before grace ends. The worker marked it,
        # so Bazarr remembers the real language instead of an empty answer.
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1010), "tr")
        await self.scan("automatic", 1011, 60)
        self.assertEqual((self.searches, self.checks, self.claims), (0, 1, []))
        # The transcription still waits for the grace that began when the worker saw it.
        await self.scan("automatic", 1059, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 1060, 60)
        self.assertEqual((self.searches, self.checks, self.claims), (1, 1, [202]))

    async def test_mark_waits_for_the_last_12_hours_of_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        grace = 86_400
        await self.scan("automatic", 1000, grace)
        # Bazarr forgets an empty answer this early before grace ends.
        self.assertEqual(self.check_as_bazarr(1010), "")
        # Uploads from 12 hours before grace ends are checked, even before the next scan.
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1000 + grace - 43_200), "tr")
        self.assertEqual(self.checks, 1)

    async def test_upload_checked_while_the_worker_waits_needs_no_grant(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.97)]

        async def ready(_: worker.Worker) -> bool:
            # Bazarr's own search uploads the audio while the worker asks after whisperai.
            self.assertEqual(self.check_as_bazarr(1060), "tr")
            return True

        with patch.object(worker.Worker, "whisper_ready", ready):
            await self.scan("automatic", 1060, 60)
        self.assertEqual((self.searches, self.checks), (0, 1))
        with closing(jobs.connect()) as db:
            self.assertFalse(detections.active(db, 1060))
            self.assertIsNotNone(
                queue.Queue(db, "main").due(Ref("episode", 7, 3), UNKNOWN_AUDIO, 1060)
            )

    async def test_uncertain_check_keeps_the_original_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.4), Detection("tur", 0.5)]
        self.assertEqual(self.check_as_bazarr(1010), "und")
        await self.scan("automatic", 1011, 60)
        with closing(jobs.connect()) as db:
            # No more automatic checks, but the grace from first sight still holds.
            self.assertFalse(detections.marked(db, VIDEO))
        # Bazarr later reads a tag.
        self.audio = ("tr",)
        await self.scan("automatic", 1059, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 1060, 60)
        self.assertEqual((self.checks, self.claims), (1, [202]))

    async def test_new_audio_at_a_path_gets_a_new_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.4), Detection("tur", 0.5)]
        self.assertEqual(self.check_as_bazarr(1010), "und")
        await self.scan("automatic", 1011, 60)
        # The file is replaced in place, and Bazarr uploads the new audio.
        self.assertEqual(self.check_as_bazarr(5000, b"\x07\x00" * 32_000), "")
        await self.scan("automatic", 5001, 60)
        self.assertEqual(self.searches, 0)
        with closing(jobs.connect()) as db:
            grace = queue.Queue(db, "main").grace(Ref("episode", 7, 3), UNKNOWN_AUDIO)
        assert grace is not None
        self.assertGreater(grace, 5001)

    async def test_replacement_during_a_search_keeps_the_new_audios_check(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1010), "tr")
        search = Bazarr.candidates

        async def replaced(api: Bazarr, item: Item, language: str) -> object:
            found = await search(api, item, language)
            with closing(jobs.connect()) as db:
                queue.audio_changed(db, VIDEO, "f" * 64)
            return found

        with patch.object(Bazarr, "candidates", replaced):
            await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [])
        with closing(jobs.connect()) as db:
            waiting = queue.Queue(db, "main")
            grace = waiting.grace(Ref("episode", 7, 3), UNKNOWN_AUDIO)
            # No search chosen for the old audio remains.
            self.assertIsNone(waiting.grace(Ref("episode", 7, 3), "tr"))
        self.assertEqual(grace, 1060 + 60)

    async def test_replacement_with_known_audio_waits_for_its_own_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1010), "tr")
        # The replacement audio was checked before, as at another path.
        other = hashlib.sha256(b"\x07\x00" * 32_000).hexdigest()
        elsewhere = "/library/elsewhere.mkv"
        funding = detections.Funding("permit:test", metered=False)
        with closing(jobs.connect()) as db:
            detections.seen(db, elsewhere, other)
            with db:
                sequence = detections.begin(db, other, elsewhere, funding, 1, 1000)
            assert sequence is not None
            detections.finish(db, other, sequence, "done", Detection("tur", 0.97))
        resolve = worker.Worker.resolved
        replacements = [other]

        def replaced(scanner: worker.Worker, item: Item) -> Item:
            # The file is replaced in place while the pass reads the item.
            if replacements:
                with closing(jobs.connect()) as db:
                    queue.audio_changed(db, VIDEO, replacements.pop())
            return resolve(scanner, item)

        # Bazarr's provider search uploads the new audio.
        self.upload = b"\x07\x00" * 32_000
        with patch.object(worker.Worker, "resolved", replaced):
            await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [])

    async def test_replacement_does_not_replay_the_old_audios_transcript(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1010), "tr")
        await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [202])
        with closing(jobs.connect()) as db:
            jobs.settle(
                db,
                hashlib.sha256(PCM).hexdigest(),
                DEFAULT_LEGACY_PROFILE,
                "1\n00:00:00,500 --> 00:00:01,500\nMerhaba\n\n",
            )
        # The file is replaced in place by audio checked before, as at another path.
        audio = b"\x07\x00" * 32_000
        other = hashlib.sha256(audio).hexdigest()
        elsewhere = "/library/elsewhere.mkv"
        funding = detections.Funding("permit:test", metered=False)
        config = Settings(mode="automatic", grace_seconds=60, limits=self.limits)
        with (
            closing(jobs.connect()) as db,
            patch("time.time", return_value=1070),
            patch.object(settings, "load_settings", return_value=config),
        ):
            detections.seen(db, elsewhere, other)
            with db:
                sequence = detections.begin(db, other, elsewhere, funding, 1, 1000)
            assert sequence is not None
            detections.finish(db, other, sequence, "done", Detection("tur", 0.97))
            queue.audio_changed(db, VIDEO, other)
        self.upload = audio
        searches = self.searches
        await self.scan("automatic", 1071, 60)
        # The cached transcript is of the old audio. The new audio waits for its grace.
        self.assertEqual(self.searches, searches)

    async def test_audio_that_comes_back_during_a_pass_waits_for_its_new_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1010), "tr")
        first = hashlib.sha256(PCM).hexdigest()
        other = hashlib.sha256(b"\x07\x00" * 32_000).hexdigest()
        resolve = worker.Worker.resolved
        changes = [first, other]

        def replaced(scanner: worker.Worker, item: Item) -> Item:
            # The file is replaced and then restored while the pass reads the item.
            while changes:
                with closing(jobs.connect()) as db:
                    queue.audio_changed(db, VIDEO, changes.pop())
            return resolve(scanner, item)

        with patch.object(worker.Worker, "resolved", replaced):
            await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [])

    async def test_item_back_in_wanted_after_a_late_check_waits_for_a_new_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        # The worker's own check after grace finds the language.
        self.answers = [Detection("tur", 0.97)]
        await self.scan("automatic", 1060, 60)
        self.missing = ()
        await self.scan("automatic", 1100, 60)
        # The item comes back without a transcript. Its grace starts afresh.
        self.missing = ("tr", "da")
        await self.scan("automatic", 90_000, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 90_060, 60)
        self.assertEqual(self.claims, [202])

    async def test_tagged_file_replaced_by_untagged_audio_waits_for_its_check_grace(self) -> None:
        self.limits = CHECK_LIMITS
        # A tagged file queues its transcription search.
        await self.scan("automatic", 1000, 60)
        # It is replaced by an untagged file, whose check starts its own grace.
        self.audio = ()
        await self.scan("automatic", 1030, 60)
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1031), "tr")
        await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 1090, 60)
        self.assertEqual(self.claims, [202])

    async def test_upload_after_grace_transcribes_at_once(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.bazarr_asks = False
        await self.scan("automatic", 1000, 60)
        # Bazarr reuses an earlier empty answer, so the worker's check waits an hour.
        await self.scan("automatic", 1060, 60)
        self.assertEqual((self.searches, self.checks), (1, 0))
        # Its providers renew and its own search uploads the marked audio.
        self.bazarr_asks = True
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1100), "tr")
        await self.scan("automatic", 1101, 60)
        self.assertEqual((self.searches, self.checks, self.claims), (2, 1, [202]))

    async def test_tag_after_grace_transcribes_at_once(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        self.bazarr_asks = False
        await self.scan("automatic", 1000, 60)
        await self.scan("automatic", 1060, 60)
        self.assertEqual((self.searches, self.checks), (1, 0))
        # Bazarr reads a tag before the worker's check comes round again.
        self.audio = ("tr",)
        await self.scan("automatic", 1100, 60)
        self.assertEqual((self.searches, self.claims), (2, [202]))

    async def test_operator_permit_for_the_check_keeps_the_grace_deadline(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.97)]
        await self.scan("automatic", 1060, 60)
        self.assertEqual((self.searches, self.checks, self.claims), (1, 1, []))
        with closing(jobs.connect()) as db:
            waiting = queue.Queue(db, "main")
            # The next pass reaches the answered item before an older backlog.
            older = Item(Ref("episode", 8, 3), "/library/older.mkv", (), ("tr",), ())
            _ = waiting.remember(older, "source", UNKNOWN_AUDIO, 500)
            # A later search for the answered item does not hide its first place.
            _ = waiting.remember(
                Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), ()), "source", "ur", 9000
            )
            # Nor can an untried item.
            wanted = [Ref("episode", 9, 3), older.ref, Ref("episode", 7, 3)]
            waiting.schedule("episode", wanted)
            self.assertEqual(wanted[0], Ref("episode", 7, 3))
            self.assertEqual(waiting.grace(Ref("episode", 7, 3), UNKNOWN_AUDIO), 1060)
            waiting.forget_check(older)
        await self.scan("automatic", 1061, 60)
        # The permit holds the path for the operator, but grace no longer delays it.
        with closing(jobs.connect()) as db:
            ready = cast(
                "tuple[float] | None",
                db.execute(
                    "SELECT ready_at FROM automation WHERE action='source' AND language='tr'"
                ).fetchone(),
            )
        self.assertEqual(ready, (1060,))

    async def test_item_back_in_wanted_waits_for_a_new_grace(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.missing = ()
        await self.scan("automatic", 1100, 60)
        # A mark outlived its check, as one left by a worker stopped mid-pass.
        with closing(jobs.connect()) as db, db:
            detections.want(db, VIDEO, 1100, 1060, sweep=True, video=digest(VIDEO))
        # Its subtitle is deleted days later, but well within the mark's lifetime.
        self.missing = ("tr", "da")
        await self.scan("automatic", 90_000, 60)
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(90_010), "tr")
        await self.scan("automatic", 90_011, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 90_060, 60)
        self.assertEqual(self.claims, [202])

    async def test_mark_is_dropped_once_the_item_leaves_wanted(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.missing = ()
        await self.scan("automatic", 1010, 60)
        # Bazarr uploads it before the worker sees it back in Wanted.
        self.missing = ("tr", "da")
        self.assertEqual(self.check_as_bazarr(1070), "")
        self.assertEqual(self.checks, 0)

    async def test_item_back_in_wanted_with_a_tag_waits_for_a_new_grace(self) -> None:
        self.audio = ()
        await self.scan("automatic", 1000, 60)
        self.missing = ()
        await self.scan("automatic", 1010, 60)
        # A mark outlived its check, as one left by a worker stopped mid-pass.
        with closing(jobs.connect()) as db, db:
            detections.want(db, VIDEO, 1010, 1060, sweep=True, video=digest(VIDEO))
        self.missing = ("tr", "da")
        self.audio = ("tr",)
        await self.scan("automatic", 90_000, 60)
        self.assertEqual(self.claims, [])
        with closing(jobs.connect()) as db:
            self.assertFalse(detections.marked(db, VIDEO))
        await self.scan("automatic", 90_060, 60)
        self.assertEqual(self.claims, [202])

    async def test_inspected_item_is_marked_without_pass_allowance(self) -> None:
        config = Settings((INSTANCE,), mode="automatic", grace_seconds=60, limits=CHECK_LIMITS)
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr", "da"), (), untagged=True)
        with (
            closing(jobs.connect()) as db,
            patch.dict(os.environ, SCRIBE_LANGUAGES=self.languages, SCRIBE_CAPTIONS="false"),
        ):
            queue.initialize(db)
            lifecycle.initialize(db)
            scanner = worker.Worker(config, INSTANCE, self.api, db)
            self.assertEqual(await scanner.process(item, 0), 0)
            self.assertTrue(detections.marked(db, VIDEO))
            self.assertIsNotNone(scanner.check_deadline(item))

    async def test_grace_starts_on_first_sight_while_another_check_runs(self) -> None:
        config = Settings((INSTANCE,), mode="automatic", grace_seconds=60, limits=CHECK_LIMITS)
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr", "da"), (), untagged=True)
        with (
            closing(jobs.connect()) as db,
            patch.dict(os.environ, SCRIBE_LANGUAGES=self.languages, SCRIBE_CAPTIONS="false"),
        ):
            queue.initialize(db)
            lifecycle.initialize(db)
            scanner = worker.Worker(config, INSTANCE, self.api, db)
            with detections.exclusive():
                _ = await scanner.process(item, 0)
            self.assertIsNotNone(scanner.check_deadline(item))
            # The mark waits for the lock, and follows on the next pass.
            self.assertFalse(detections.marked(db, VIDEO))
            _ = await scanner.process(item, 0)
            self.assertTrue(detections.marked(db, VIDEO))

    def test_a_files_mark_follows_the_earliest_grace_still_waiting(self) -> None:
        first = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        second = replace(first, ref=Ref("episode", 8, 3))
        other = replace(first, ref=Ref("episode", 9, 3), path="/library/other.mkv")
        with closing(jobs.connect()) as db:
            queue.initialize(db)
            lifecycle.initialize(db)
            scanner = worker.Worker(Settings((INSTANCE,)), INSTANCE, self.api, db)
            waiting = scanner.queue

            def check(item: Item, grace: float) -> None:
                _ = waiting.remember(item, "source", UNKNOWN_AUDIO, grace)
                ready = waiting.file_grace(item)
                assert ready is not None
                with db:
                    detections.want(db, item.path, 1000, ready, sweep=False, video=digest(VIDEO))

            def mark() -> float | None:
                row = cast(
                    "tuple[float] | None",
                    db.execute(
                        "SELECT ready FROM detection_wants WHERE video = ?", (digest(VIDEO),)
                    ).fetchone(),
                )
                return None if row is None else row[0]

            # Episodes of one file share its mark, which takes the earliest grace.
            check(first, 1060)
            check(second, 2060)
            self.assertEqual(mark(), 1060)
            # Each episode's transcription still waits for its own grace.
            self.assertEqual(scanner.check_deadline(second), 2060)
            _ = waiting.remember(other, "source", UNKNOWN_AUDIO, 4060)
            # A retry moves when the check runs, not when its grace ends.
            for item in (first, second):
                waiting.defer(item.ref, UNKNOWN_AUDIO, 2060)
            self.assertEqual(scanner.check_deadline(first), 1060)
            # The first episode leaves Wanted. The second still waits, with its own grace.
            waiting.schedule("episode", [second.ref, other.ref])
            self.assertEqual(mark(), 2060)
            waiting.schedule("episode", [other.ref])
            self.assertFalse(detections.marked(db, VIDEO))
            # Forgetting one episode's check fits the mark the same way.
            check(first, 1060)
            check(second, 2060)
            waiting.defer(second.ref, UNKNOWN_AUDIO, 2060)
            waiting.forget_check(first)
            self.assertEqual(mark(), 2060)
            waiting.forget_check(second)
            self.assertFalse(detections.marked(db, VIDEO))
            # A sibling's transcription search leaves a retried check's grace alone.
            check(first, 1060)
            waiting.defer(first.ref, UNKNOWN_AUDIO, 1060)
            _ = waiting.remember(second, "source", "tr", 2060)
            waiting.schedule("episode", [first.ref])
            self.assertEqual(mark(), 1060)
            waiting.forget_check(first)
            # A refit to a later grace keeps the mark alive through its funding window.
            late = 30 * 86_400
            check(first, 1060)
            check(second, late)
            waiting.forget_check(first)
            self.assertEqual(mark(), late)
            expires = cast(
                "tuple[float]",
                db.execute("SELECT expires FROM detection_wants").fetchone(),
            )[0]
            self.assertGreater(expires, late)

    def test_renamed_item_drops_the_old_paths_mark(self) -> None:
        old = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        with closing(jobs.connect()) as db:
            queue.initialize(db)
            waiting = queue.Queue(db, "main")
            _ = waiting.remember(old, "source", UNKNOWN_AUDIO, 1060)
            with db:
                detections.want(db, VIDEO, 1000, 1060, sweep=True, video=digest(VIDEO))
            _ = waiting.reconcile(replace(old, path="/library/renamed.mkv"))
            self.assertFalse(detections.marked(db, VIDEO))

    async def test_failed_save_keeps_the_grace_deadline(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        self.answers = [Detection("tur", 0.97)]
        self.assertEqual(self.check_as_bazarr(1010), "tr")
        remember = queue.Queue.remember

        def fail(self: queue.Queue, item: Item, action: str, language: str, ready: float) -> bool:
            if language == "tr":
                raise sqlite3.OperationalError("database is locked")
            return remember(self, item, action, language, ready)

        # The pass logs the failure and moves on.
        with patch.object(queue.Queue, "remember", fail):
            await self.scan("automatic", 1011, 60)
        await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [202])

    async def test_no_check_when_the_heard_language_only_feeds_itself(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        # A Turkish subtitle is indexed, as one for the hearing impaired, and Turkish is the
        # only target. Hearing Turkish would make it the source for nothing to translate.
        self.targets = ("tr",)
        self.missing = ("tr",)
        self.indexed = ("tr",)
        await self.scan("automatic", 1000, 60)
        self.assertEqual(self.check_as_bazarr(1010), "")
        self.assertEqual(self.checks, 0)

    async def test_scan_during_a_check_keeps_the_grace_deadline(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        # The next pass runs between the two excerpts of a check of Bazarr's upload.
        fingerprint = hashlib.sha256(PCM).hexdigest()
        funding = detections.Funding("permit:test", metered=False)
        with closing(jobs.connect()) as db, detections.exclusive():
            detections.seen(db, VIDEO, fingerprint)
            for answer in (Detection("tur", 0.4), Detection("tur", 0.97)):
                with db:
                    sequence = detections.begin(db, fingerprint, VIDEO, funding, 1, 1049)
                assert sequence is not None
                detections.finish(db, fingerprint, sequence, "done", answer)
                if not answer.confident:
                    await self.scan("automatic", 1050, 60)
        await self.scan("automatic", 1059, 60)
        self.assertEqual(self.claims, [])
        await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [202])

    async def test_mark_is_dropped_once_no_check_is_needed(self) -> None:
        self.audio = ()
        self.limits = CHECK_LIMITS
        await self.scan("automatic", 1000, 60)
        # A regular provider fills the targets. Bazarr still searches the remaining
        # Turkish source, which would fill no target or translation.
        self.missing = ("tr",)
        self.indexed = ("en", "da")
        await self.scan("automatic", 1001, 60)
        self.assertEqual(self.check_as_bazarr(1002), "")
        self.assertEqual(self.checks, 0)

    async def test_lost_transcript_is_served_again_without_grace(self) -> None:
        await self.scan("automatic", 1000, 60)
        await self.scan("automatic", 1060, 60)
        self.assertEqual(self.claims, [202])
        fingerprint = hashlib.sha256(PCM).hexdigest()
        with closing(jobs.connect()) as db:
            jobs.settle(
                db,
                fingerprint,
                DEFAULT_LEGACY_PROFILE,
                "1\n00:00:00,500 --> 00:00:01,500\nMerhaba\n\n",
            )
        self.indexed = ("tr",)
        await self.scan("automatic", 1061, 60)
        # The subtitle is lost, as when Sonarr deletes it with a replaced file record.
        self.indexed = ()
        await self.scan("automatic", 1062, 60)
        self.assertEqual(self.claims, [202, 200])

    async def test_check_needs_room_for_one_excerpt(self) -> None:
        self.audio = ()
        # No admissible audio sends more than the 2-second per-file limit.
        self.limits = budget.Limits(max_seconds=2, daily_seconds=1, monthly_seconds=700)
        await self.scan("automatic")
        self.assertEqual((self.searches, self.checks), (0, 0))
        self.limits = budget.Limits(max_seconds=2, daily_seconds=2, monthly_seconds=700)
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

    def check_as_bazarr(self, now: float = 1000, audio: bytes = PCM) -> str:
        """A language check that arrives outside a worker search."""
        config = Settings(mode="automatic", limits=self.limits)
        with (
            patch.object(settings, "load_settings", return_value=config),
            patch.dict(os.environ, SCRIBE_LANGUAGES=self.languages, SCRIBE_CAPTIONS="false"),
            patch("time.time", return_value=now),
        ):
            return self.language_check(audio)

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

    def tracked(self) -> dict[str, tuple[str, int]]:
        with closing(jobs.connect()) as db:
            rows = lifecycle.Lifecycle(db, INSTANCE.name).rows()
        return {row.language: (row.state, row.attempts) for row in rows}

    def breaker(self) -> str:
        with closing(jobs.connect()) as db:
            return lifecycle.Lifecycle(db, INSTANCE.name).breaker().state

    async def test_backend_outage_pauses_translation_then_one_probe_resumes_it(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en", "ur")
        self.targets = ()
        await self.scan("translate", 1000)
        self.assertEqual(len(self.translations), 3)
        for target in ("da", "en", "ur"):
            self.run_job(target, "Failed", "All configured batch translation services failed.")
        with self.assertLogs(lifecycle.logger, "INFO") as logs:
            await self.scan("translate", 1200)
        self.assertIn("translations paused · next probe in 5m", "".join(logs.output))
        self.assertEqual(self.breaker(), "open")
        # Failures count against an item until they open the breaker for a backend outage.
        self.assertEqual(
            self.tracked(), {"da": ("retry", 1), "en": ("retry", 1), "ur": ("retry", 1)}
        )
        await self.scan("translate", 1499)
        self.assertEqual(len(self.translations), 3)
        # Half-open: exactly one probe, which fails again and doubles the wait.
        await self.scan("translate", 1500)
        self.assertEqual(self.translations[3:], [(SOURCE, "da")])
        await self.scan("translate", 1700)
        self.assertEqual(len(self.translations), 4)
        self.run_job("da", "Failed", "All configured batch translation services failed.")
        await self.scan("translate", 1900)
        self.assertEqual(self.breaker(), "open")
        # A failed probe costs no attempt. The next probe prefers another target.
        self.assertEqual(self.tracked()["da"], ("retry", 1))
        await self.scan("translate", 2499)
        self.assertEqual(len(self.translations), 4)
        await self.scan("translate", 2500)
        self.assertEqual(self.translations[4:], [(SOURCE, "en")])
        self.run_job("en", "Completed")
        with self.assertLogs(lifecycle.logger, "INFO") as logs:
            await self.scan("translate", 2700)
        self.assertIn("translation backend recovered", "".join(logs.output))
        self.assertEqual(self.breaker(), "closed")
        # Recovery releases the targets the outage held back.
        self.assertEqual(self.translations[5:], [(SOURCE, "da"), (SOURCE, "ur")])

    async def test_probes_take_turns_so_two_failing_targets_cannot_hold_the_breaker(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en", "ur")
        self.targets = ()
        await self.scan("translate", 1000)
        error = "All configured batch translation services failed."
        for target in ("da", "en", "ur"):
            self.run_job(target, "Failed", error)
        await self.scan("translate", 1200)
        # Danish and English fail whatever the backend's state. Urdu would succeed.
        for at, target in ((1500, "da"), (2500, "en")):
            await self.scan("translate", at)
            self.assertEqual(self.translations[-1], (SOURCE, target))
            self.run_job(target, "Failed", error)
            await self.scan("translate", at + 200)
        await self.scan("translate", 5000)
        self.assertEqual(self.translations[-1], (SOURCE, "ur"))
        self.run_job("ur", "Completed")
        await self.scan("translate", 5200)
        self.assertEqual(self.breaker(), "closed")

    async def test_a_finished_translation_is_forgotten_in_the_pass_that_settles_it(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da",)
        await self.scan("translate", 1000)
        # Bazarr indexes it, so the item leaves Wanted.
        self.run_job("da", "Completed")
        await self.scan("translate", 1200)
        self.assertEqual(self.tracked(), {})

    async def test_unreachable_lingarr_counts_lost_jobs_as_backend_failures(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en", "ur")
        self.targets = ()
        await self.scan("translate", 1000)
        # Lingarr restarts. Bazarr's jobs fail against it and leave its queue.
        self.lingarr_up = False
        self.jobs.clear()
        with self.assertLogs(worker.logger, "WARNING") as logs:
            await self.scan("translate", 1200)
        self.assertIn("cannot read Lingarr · ConnectError", "".join(logs.output))
        self.assertEqual(self.breaker(), "open")
        # The failures that opened the breaker each cost an attempt.
        self.assertEqual(sorted(self.tracked().values()), [("retry", 1)] * 3)

    async def test_jobs_lost_in_a_bazarr_restart_are_requested_again(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en")
        await self.scan("translate", 1000)
        self.assertEqual(len(self.translations), 2)
        # Still queued in Bazarr: nothing is repeated.
        await self.scan("translate", 1200)
        self.assertEqual(self.tracked(), {"da": ("queued", 0), "en": ("queued", 0)})
        # Bazarr restarts and its in-memory queue is gone.
        self.jobs.clear()
        await self.scan("translate", 1400)
        self.assertEqual(self.tracked(), {"da": ("retry", 1), "en": ("retry", 1)})
        await self.scan("translate", 1699)
        self.assertEqual(len(self.translations), 2)
        await self.scan("translate", 1700)
        self.assertEqual(len(self.translations), 4)
        self.assertEqual(self.tracked(), {"da": ("queued", 1), "en": ("queued", 1)})

    async def test_lingarr_progress_and_outcomes_drive_each_target(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en", "ur")
        self.targets = ()
        await self.scan("translate", 1000)
        self.jobs.clear()
        self.requests = [
            {"id": 1, "status": "InProgress", "mediaType": "Episode", "targetLanguage": "da",
             "subtitleToTranslate": SOURCE},
            # Bazarr gave up waiting, but Lingarr finished. A resend reuses its result.
            {"id": 2, "status": "Completed", "mediaType": "Episode", "targetLanguage": "en",
             "subtitleToTranslate": SOURCE},
            {"id": 3, "status": "Failed", "mediaType": "Episode", "targetLanguage": "ur",
             "subtitleToTranslate": SOURCE,
             "errorMessage": "All configured batch translation services were skipped, "
             + "no service supports tr->ur."},
        ]  # fmt: skip
        with self.assertLogs(lifecycle.logger, "INFO") as logs:
            await self.scan("translate", 1200)
        # Lingarr may say so while a service's language list cannot be read, and asking
        # again translates nothing, so it retries like any failure that may pass.
        self.assertIn(
            "ur translation retry in 5m · no Lingarr service supports", "".join(logs.output)
        )
        self.assertEqual(
            self.tracked(),
            {"da": ("running", 0), "en": ("translated", 0), "ur": ("retry", 1)},
        )
        await self.scan("translate", 1800)
        self.assertEqual(self.tracked()["en"], ("retry", 1))
        self.assertEqual(self.translations[3:], [(SOURCE, "ur")])
        await self.scan("translate", 2100)
        self.assertEqual(self.translations[4:], [(SOURCE, "en")])

    async def test_concurrency_cap_counts_requests_lingarr_is_already_running(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en")
        self.max_translations = 2
        self.requests = [
            {"id": 9, "status": "InProgress", "mediaType": "Movie", "targetLanguage": "de",
             "subtitleToTranslate": "/movies/other.en.srt"},
        ]  # fmt: skip
        await self.scan("translate", 1000)
        self.assertEqual(len(self.translations), 1)
        await self.scan("translate", 1001)
        self.assertEqual(len(self.translations), 1)
        self.requests.clear()
        await self.scan("translate", 1002)
        self.assertEqual(len(self.translations), 2)

    async def test_transcription_waits_while_bazarr_throttles_whisperai(self) -> None:
        self.whisper_status = "ConnectionError"
        with self.assertLogs(worker.logger, "INFO") as logs:
            await self.scan("automatic")
        self.assertIn("Bazarr throttles whisperai (ConnectionError, retry -)", "".join(logs.output))
        self.assertEqual((self.searches, self.claims), (0, []))
        # The item stays due. The next pass after the throttle searches at once.
        self.whisper_status = "Good"
        await self.scan("automatic", 1001)
        self.assertEqual(self.claims, [202])

    async def test_status_reports_the_pipeline_without_paths(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en")
        await self.scan("translate", 1000)
        self.jobs.clear()
        await self.scan("translate", 1200)
        with closing(jobs.connect()) as db:
            report = cli.pipeline_status(db, ["main", "idle"])
        self.assertEqual(
            report["idle"],
            {
                "breaker": {"state": "closed", "failures": 0, "reason": None, "next_probe": None},
                "translations": {},
                "tracked": [],
            },
        )
        self.assertEqual(
            report["main"],
            {
                "breaker": {
                    "state": "closed",
                    "failures": 2,
                    "reason": "lost before reaching Lingarr",
                    "next_probe": None,
                },
                "translations": {"retry": 2},
                "tracked": [
                    {
                        "kind": "episode",
                        "id": 7,
                        "pair": f"tr→{target}",
                        "state": "retry",
                        "attempts": 1,
                        "since": "1970-01-01T00:20:00+00:00",
                        "next_retry": "1970-01-01T00:25:00+00:00",
                        "reason": "lost before reaching Lingarr",
                    }
                    for target in ("da", "en")
                ],
            },
        )
        self.assertNotIn("library", json.dumps(report))

    async def test_lingarr_is_read_where_bazarr_sends_translations(self) -> None:
        seen: list[httpx.Request] = []

        def bazarr(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/system/settings")
            translator = {
                "translator_type": "lingarr",
                "lingarr_url": "http://lingarr:9876",
                "lingarr_token": "secret",
            }
            return httpx.Response(200, json={"translator": translator})

        def lingarr(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[])

        for address, host in ((None, "lingarr:9876"), ("http://10.0.0.5:9876", "10.0.0.5:9876")):
            instance = replace(INSTANCE, lingarr_url=address)
            async with (
                httpx.AsyncClient(
                    base_url="http://bazarr/api/", transport=httpx.MockTransport(bazarr)
                ) as client,
                AsyncExitStack() as stack,
            ):
                scanner = worker.Worker(Settings((instance,)), instance, Bazarr(client), self.db())
                mocked = partial(httpx.AsyncClient, transport=httpx.MockTransport(lingarr))
                with patch.object(httpx, "AsyncClient", mocked):
                    await service._connect_lingarr(scanner, stack)  # pyright: ignore[reportPrivateUsage]
                assert scanner.lingarr is not None
                self.assertEqual(await scanner.lingarr.active(), 0)
                self.assertTrue(scanner.uses_lingarr)
            self.assertEqual(seen[-1].url.netloc.decode(), host)
            self.assertEqual(seen[-1].headers["X-Api-Key"], "secret")

    def db(self) -> sqlite3.Connection:
        return self.enterContext(closing(jobs.connect()))

    async def test_finished_translation_frees_its_slot_in_the_same_pass(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en")
        self.max_translations = 1
        await self.scan("translate", 1000)
        self.run_job("da", "Completed")
        await self.scan("translate", 1900)
        self.assertEqual([target for _, target in self.translations], ["da", "en"])

    async def passes(
        self, start: float, end: float, outcome: Callable[[str], tuple[str, str | None]]
    ) -> list[tuple[float, str]]:
        """Pass every 15 minutes. Bazarr runs each queued job right after a pass.

        Returns each translation requested, with when.
        """
        sent: list[tuple[float, str]] = []
        at = start
        while at < end:
            before = len(self.translations)
            await self.scan("translate", at)
            sent += [(at, target) for _, target in self.translations[before:]]
            for job in list(self.jobs):
                target = cast("str", job["job_name"]).split()[-3].lower()
                self.run_job(target, *outcome(target))
            at += 900
        return sent

    async def test_a_long_outage_stops_no_target_and_recovery_resumes_them_all(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en", "ur")
        self.targets = ()
        down = ("Failed", "All configured batch translation services failed.")
        _ = await self.passes(1000, 1001, lambda _: down)
        # The night-long outage, and then some: two days of failures.
        day = 86_400
        sent = await self.passes(1900, 1900 + 2 * day, lambda _: down)
        self.assertEqual(self.breaker(), "open")
        # The failures that opened the breaker cost one attempt each, and nothing after them.
        self.assertEqual(self.tracked(), dict.fromkeys(("da", "en", "ur"), ("retry", 1)))
        # One probe at a time, an hour apart after the first four, taking turns.
        times = [at for at, _ in sent]
        self.assertEqual(len(times), len(set(times)))
        self.assertTrue(all(b - a >= 3600 for a, b in itertools.pairwise(times[4:])))
        self.assertGreaterEqual(len(sent), 30)
        turns = Counter(target for _, target in sent)
        self.assertEqual(set(turns), {"da", "en", "ur"})
        self.assertLessEqual(max(turns.values()) - min(turns.values()), 1)
        # The backend comes back. The next probe sees it, and the rest follow at once.
        end = 1900 + 2 * day
        sent = await self.passes(end, end + 4 * 3600, lambda _: ("Completed", None))
        self.assertEqual(self.breaker(), "closed")
        self.assertEqual((self.missing, self.tracked()), ((), {}))
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[1][0], sent[2][0])

    async def test_a_sole_target_one_attempt_from_its_limit_survives_a_long_outage(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da",)
        with closing(jobs.connect()) as db:
            lifecycle.initialize(db)
            for _ in range(lifecycle.BREAKER_THRESHOLD):
                lifecycle.Lifecycle(db, INSTANCE.name).failure(0, "down")
        down = ("Failed", "All configured batch translation services failed.")
        _ = await self.passes(1000, 1001, lambda _: down)
        with closing(jobs.connect()) as db, db:
            _ = db.execute("UPDATE translations SET attempts=?", (lifecycle.MAX_ATTEMPTS - 1,))
        sent = await self.passes(1900, 1900 + 86_400, lambda _: down)
        self.assertGreaterEqual(len(sent), 15)
        self.assertEqual(
            (self.breaker(), self.tracked()),
            ("open", {"da": ("retry", lifecycle.MAX_ATTEMPTS - 1)}),
        )
        end = 1900 + 86_400
        sent = await self.passes(end, end + 2 * 3600, lambda _: ("Completed", None))
        self.assertEqual(len(sent), 1)
        self.assertEqual((self.breaker(), self.missing, self.tracked()), ("closed", (), {}))

    async def test_a_poisoned_target_retries_daily_without_holding_the_breaker(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en", "ur")
        self.targets = ()
        poisoned = Item(Ref("episode", 7, 3), VIDEO, ("tr",), ("da",), (Subtitle("tr", SOURCE, 1),))
        with closing(jobs.connect()) as db:
            lifecycle.initialize(db)
            rows = lifecycle.Lifecycle(db, INSTANCE.name)
            # Danish always fails as if the backend were down. Its last failure opened the
            # breaker, one attempt short of its limit.
            _ = rows.send(
                poisoned, poisoned.subtitles[0], "da", 0, lifecycle.Observation(None, [], 0)
            )
            rows.refused(poisoned.ref, "da", 0, lifecycle.SERVICES_FAILED)
            with db:
                _ = db.execute(
                    "UPDATE translations SET attempts=?, ready_at=0",
                    (lifecycle.MAX_ATTEMPTS - 1,),
                )
            for _ in range(lifecycle.BREAKER_THRESHOLD):
                rows.failure(0, "down")

        def outcome(target: str) -> tuple[str, str | None]:
            if target == "da":
                return "Failed", "All configured batch translation services failed."
            return "Completed", None

        sent = await self.passes(1000, 1000 + 86_400, outcome)
        # A healthy target takes the probe, and the rest go once it succeeds.
        self.assertEqual(sent, [(1000, "en"), (1900, "da"), (1900, "ur")])
        # Danish failed beside a translation, so that failure was its own, and its last. It
        # now retries once a day, and holds nothing back.
        with closing(jobs.connect()) as db:
            row = lifecycle.Lifecycle(db, INSTANCE.name).get(poisoned.ref, "da")
        assert row is not None
        self.assertEqual((row.state, row.attempts), ("retry", lifecycle.MAX_ATTEMPTS))
        self.assertEqual(row.ready_at, 2800 + lifecycle.EXHAUSTED_SECONDS)
        self.assertEqual((self.breaker(), self.missing), ("closed", ("da",)))

    async def test_a_probe_without_a_verdict_backs_off_like_a_failed_one(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en", "ur")
        self.targets = ()
        with closing(jobs.connect()) as db:
            lifecycle.initialize(db)
            for _ in range(lifecycle.BREAKER_THRESHOLD):
                lifecycle.Lifecycle(db, INSTANCE.name).failure(0, "down")
        # Bazarr asks for time. Nothing was queued, and no target pays for it. Like a failed
        # probe, it doubles the wait for the next, here to 10 minutes, from any scan.
        self.refuse = 429
        for at in (1000, 1100, 1599):
            await self.scan("translate", at)
        self.assertEqual((len(self.translations), self.tracked()), (1, {"da": ("retry", 0)}))
        # Bazarr refuses the request itself. A target not tried yet takes that probe, so one
        # Bazarr keeps throttling cannot hold the others back. It pays, and the wait doubles.
        self.refuse = 400
        await self.scan("translate", 1600)
        await self.scan("translate", 2799)
        self.assertEqual(self.translations[1:], [(SOURCE, "en")])
        self.assertEqual(self.tracked(), {"da": ("retry", 0), "en": ("retry", 1)})
        self.refuse = None
        await self.scan("translate", 2800)
        self.assertEqual(len(self.translations), 3)

    async def test_a_redirect_leaves_the_request_unconfirmed(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da",)
        # A proxy redirected the request. Bazarr may have queued it, and the target pays
        # nothing until its queue says otherwise.
        self.refuse = 307
        await self.scan("translate", 1000)
        self.assertEqual(self.tracked(), {"da": ("queued", 0)})

    async def test_bazarr_throttling_holds_every_scan_until_the_next_pass(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en")
        self.targets = ()
        with closing(jobs.connect()) as db:
            lifecycle.initialize(db)
            rows = lifecycle.Lifecycle(db, INSTANCE.name)
            item = Item(Ref("episode", 7, 3), VIDEO, ("tr",), ("da",), (Subtitle("tr", SOURCE, 1),))
            # Danish is on its daily retry, past its attempts.
            _ = rows.send(item, item.subtitles[0], "da", 0, lifecycle.Observation(None, [], 0))
            with db:
                _ = db.execute(
                    "UPDATE translations SET state='retry', attempts=?, ready_at=0",
                    (lifecycle.MAX_ATTEMPTS,),
                )
        self.refuse = 429
        await self.scan("translate", 1000, kinds=("episode",))
        # Nothing was tried, so it is due again at no cost.
        self.assertEqual(
            (len(self.translations), self.tracked()),
            (1, {"da": ("retry", lifecycle.MAX_ATTEMPTS)}),
        )
        # Another scan of the instance in the same pass sends nothing, even once Bazarr
        # would take it.
        self.refuse = None
        await self.scan("translate", 1100, kinds=("episode",))
        self.assertEqual(len(self.translations), 1)
        await self.scan("translate", 1900)
        self.assertEqual(len(self.translations), 3)

    async def test_bazarr_retry_after_is_honoured_capped_or_ignored_when_malformed(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da",)
        self.targets = ()
        self.refuse = 429
        cases = {
            "120": 1120,
            "99999999999999999999": 1000 + lifecycle.EXHAUSTED_SECONDS,
            "\u00b2": 1000 + Settings.interval_seconds,
            "Wed, 21 Oct 2015 07:28:00 GMT": 1000 + Settings.interval_seconds,
        }
        for after, due_at in cases.items():
            with self.subTest(after=after):
                with closing(jobs.connect()) as db:
                    lifecycle.initialize(db)
                    _ = db.execute("DELETE FROM translations")
                    db.commit()
                self.retry_after = after
                worker.THROTTLED.clear()
                await self.scan("translate", 1000, kinds=("episode",))
                with closing(jobs.connect()) as db:
                    rows = lifecycle.Lifecycle(db, INSTANCE.name).rows()
                self.assertEqual(
                    [(row.language, row.state, row.ready_at) for row in rows],
                    [("da", "retry", due_at)],
                )

    async def test_a_probe_yields_to_a_better_one_the_other_kind_offered(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da",)
        with closing(jobs.connect()) as db:
            lifecycle.initialize(db)
            for _ in range(lifecycle.BREAKER_THRESHOLD):
                lifecycle.Lifecycle(db, INSTANCE.name).failure(0, "down")
        down = ("Failed", "All configured batch translation services failed.")
        _ = await self.passes(1000, 1001, lambda _: down)
        await self.scan("translate", 1200)
        # The movies' last scan offered a target that has not failed with the backend, or
        # one that failed with it before Danish did. Their next scan probes it.
        for offer in (-math.inf, 0.0):
            worker.OFFERS[INSTANCE.name, "movie"] = offer
            await self.scan("translate", 1800, kinds=("episode",))
            self.assertEqual(len(self.translations), 1)
        # A later failure does not hold it.
        worker.OFFERS[INSTANCE.name, "movie"] = 1500.0
        await self.scan("translate", 1800, kinds=("episode",))
        self.assertEqual(len(self.translations), 2)

    async def test_a_running_request_is_followed_even_without_a_free_slot(self) -> None:
        self.indexed = ("tr",)
        self.missing = ("da", "en")
        self.max_translations = 1
        # Someone already asked for English through Bazarr. It fills the only slot.
        self.requests = [
            {"id": 4, "status": "InProgress", "mediaType": "Episode", "targetLanguage": "en",
             "subtitleToTranslate": SOURCE},
        ]  # fmt: skip
        await self.scan("translate")
        self.assertEqual((self.translations, self.tracked()), ([], {"en": ("running", 0)}))

    async def test_a_retry_no_scan_can_send_does_not_block_the_probe(self) -> None:
        self.indexed = ("tr",)
        movie = Item(Ref("movie", 9), "/movies/m.mkv", ("tr",), ("da",), (Subtitle("tr", None, 2),))
        # Bazarr still lists the movie, but without the metadata a translation needs.
        self.movies = [{"radarrId": 9}]
        with closing(jobs.connect()) as db:
            lifecycle.initialize(db)
            rows = lifecycle.Lifecycle(db, INSTANCE.name)
            # It left a due retry behind that no scan can send.
            _ = rows.send(movie, movie.subtitles[0], "da", 0, lifecycle.Observation(None, [], 0))
            rows.refused(movie.ref, "da", 0, "test")
            for _ in range(lifecycle.BREAKER_THRESHOLD):
                rows.failure(0, "down")
        await self.scan("translate", 1000)
        self.run_job("da", "Failed", "All configured batch translation services failed.")
        await self.scan("translate", 1200)
        # The movie's scan cannot send it, so it offers nothing, and the episode probes.
        await self.scan("translate", 1800)
        self.assertEqual(len(self.translations), 2)
        # A probe that ended without a verdict also holds the next one for its wait.
        self.run_job("da", "Failed", "All configured batch translation services failed.")
        await self.scan("translate", 2000)
        with closing(jobs.connect()) as db:
            # A probe of that movie was admitted but never reached Lingarr.
            self.assertTrue(lifecycle.Lifecycle(db, INSTANCE.name).admit(5000))
        await self.scan("translate", 5000 + 2399)
        self.assertEqual(len(self.translations), 2)
        await self.scan("translate", 5000 + 2400)
        self.assertEqual(len(self.translations), 3)

    async def test_settled_translations_of_media_removed_from_bazarr_are_forgotten(self) -> None:
        self.indexed = ("tr",)
        self.missing = ()
        gone = Item(Ref("movie", 9), "/movies/m.mkv", ("tr",), ("da",), (Subtitle("tr", None, 2),))
        running = Item(
            Ref("movie", 8), "/movies/n.mkv", ("tr",), ("da",), (Subtitle("tr", None, 3),)
        )
        with closing(jobs.connect()) as db:
            lifecycle.initialize(db)
            rows = lifecycle.Lifecycle(db, INSTANCE.name)
            seen = lifecycle.Observation(None, [], 0)
            _ = rows.send(gone, gone.subtitles[0], "da", 0, seen)
            rows.refused(gone.ref, "da", 0, "test")
            # A request still in flight settles first, even for removed media.
            _ = rows.send(running, running.subtitles[0], "da", 999, seen)
        await self.scan("translate")
        with closing(jobs.connect()) as db:
            left = lifecycle.Lifecycle(db, INSTANCE.name).rows()
        self.assertEqual([(row.ref.id, row.state) for row in left], [(8, "queued")])

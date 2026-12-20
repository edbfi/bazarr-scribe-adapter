import hashlib
import json
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, cast, final, override
from unittest.mock import patch

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.automation import queue
from bazarr_scribe_adapter.automation.models import UNKNOWN_AUDIO, Item, Ref
from bazarr_scribe_adapter.gateway import detection
from bazarr_scribe_adapter.profiles import DEFAULT_LEGACY_PROFILE, Profile
from bazarr_scribe_adapter.scribe import provider, speech
from bazarr_scribe_adapter.scribe.detect import Detection
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.settings import Settings
from bazarr_scribe_adapter.storage import budget, detections, jobs

from .case import PCM, SRT, GatewayCase

if TYPE_CHECKING:
    from collections.abc import Generator

    from httpx import Response

VIDEO = "/tv/Türkçe/episode.mkv"
PARAMS = {"encode": "false", "video_file": VIDEO}
# Long enough for a second attempt from other scenes.
LONG_PCM = b"\x10\x00\xf0\xff" * (16_000 * 45)


@final
class DetectionTests(GatewayCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.answers: list[Detection | Exception] = []
        self.excerpts: list[bytes] = []

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(patch.object(detection, "identify", self.identify))
        _ = self.enterContext(patch("bazarr_scribe_adapter.scribe.pool._SPACING", 0.0))
        _ = self.enterContext(patch.object(detection, "LOCK_WAIT_SECONDS", 0.0))

    def identify(self, excerpt: bytes) -> Detection:
        self.excerpts.append(excerpt)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def detect(self, pcm: bytes = PCM, /, **overrides: str) -> Response:
        return self.client.post(
            "/detect-language", params=PARAMS | overrides, files={"audio_file": pcm}
        )

    def language(self, pcm: bytes = PCM, /, **overrides: str) -> str:
        response = self.detect(pcm, **overrides)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/json")
        body = cast("dict[str, str]", json.loads(response.content))
        # Bazarr reads both keys and treats an empty or "und" code as no detection.
        self.assertEqual(body["detected_language"], body["language_code"])
        return body["language_code"]

    def test_unfunded_check_is_empty_and_free(self) -> None:
        with self.assertLogs(detection.logger, "INFO") as logs:
            self.assertEqual(self.language(), "")
        self.assertIn("no permit or grant", logs.output[0])
        self.assertNotIn(VIDEO, "".join(logs.output))
        self.assertEqual(self.excerpts, [])

    def test_permit_funds_one_check_then_cache_and_transcription(self) -> None:
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.98)]
        self.assertEqual(self.language(), "tr")
        # Short audio is sent whole.
        self.assertEqual(self.excerpts, [PCM])
        # Bazarr uploads the audio again on later searches. The answer is cached.
        self.assertEqual(self.language(), "tr")
        self.assertEqual(len(self.excerpts), 1)
        # The permit still pays for the transcription.
        self.assertEqual(self.asr().text, SRT)

    def test_transcription_can_select_the_account_right_after_a_check(self) -> None:
        _ = self.enterContext(patch("bazarr_scribe_adapter.scribe.pool._SPACING", 1.0))
        _ = self.enterContext(patch.object(provider, "KEY_PATH", settings.KEY_PATH))
        _ = self.enterContext(patch.object(provider, "REVIEW_DIR", self.review_dir))

        def check(excerpt: bytes) -> Detection:
            # The real check reserves the account for its request spacing.
            _ = provider.select(len(excerpt) / 32_000)
            return Detection("tur", 0.98)

        jobs.arm(VIDEO, 2)
        with patch.object(detection, "identify", check):
            self.assertEqual(self.language(), "tr")
        # Bazarr may upload the transcription at once. It must not find the account cooling.
        self.assertEqual(provider.select(2).name, "@single")

    def test_cached_answer_follows_a_renamed_file(self) -> None:
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.98)]
        self.assertEqual(self.language(), "tr")
        renamed = "/tv/Türkçe/episode.renamed.mkv"
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, renamed, time.time()))
        self.assertEqual(self.language(PCM, video_file=renamed), "tr")
        with closing(jobs.connect()) as conn:
            self.assertEqual(detections.for_path(conn, renamed), Detection("tur", 0.98))
            # The answered path's open worker grant is released.
            self.assertFalse(detections.active(conn, time.time()))
            # Linking the answer costs nothing.
            self.assertTrue(budget.fits(conn, time.time(), budget.Limits(1, 1, 1), 16_000))
        self.assertEqual(len(self.excerpts), 1)

    def test_cached_answer_replaces_an_uncertain_one_for_the_path(self) -> None:
        other = "/tv/Türkçe/copy.mkv"
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.5)]
        self.assertEqual(self.language(), "und")
        jobs.arm(other, 2)
        self.answers = [Detection("tur", 0.98)]
        self.assertEqual(self.language(PCM, video_file=other), "tr")
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            self.assertEqual(detections.for_path(conn, VIDEO), Detection("tur", 0.98))

    def test_any_enabled_language_permit_funds_check(self) -> None:
        jobs.arm(VIDEO, 2, Profile("en", "eng"))
        self.answers = [Detection("eng", 0.9)]
        self.assertEqual(self.language(), "en")

    def test_other_languages_and_uncertainty_answer_und(self) -> None:
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("ara", 0.99)]
        self.assertEqual(self.language(), "und")
        # A confident answer is final even when no transcription is enabled for it.
        self.assertEqual(self.language(), "und")
        self.assertEqual(len(self.excerpts), 1)

    def test_uncertain_long_audio_tries_other_scenes_once(self) -> None:
        jobs.arm(VIDEO, 120)
        self.answers = [Detection("tur", 0.5), Detection("", 0.0)]
        self.assertEqual(self.language(LONG_PCM), "und")
        window = speech.WINDOW_SECONDS * 32_000
        self.assertEqual([len(e) for e in self.excerpts], [4 * window, 4 * window])
        # The permit funded its check. A new upload answers from the cache for free.
        self.assertEqual(self.language(LONG_PCM), "und")
        self.assertEqual(len(self.excerpts), 2)
        # Re-arming funds another check.
        jobs.arm(VIDEO, 120)
        self.answers = [Detection("tur", 0.95)]
        self.assertEqual(self.language(LONG_PCM), "tr")
        self.assertEqual(self.language(LONG_PCM), "tr")
        self.assertEqual(len(self.excerpts), 3)

    def test_unsent_check_keeps_permit_and_failed_check_spends_it(self) -> None:
        jobs.arm(VIDEO, 2)
        self.answers = [NotSubmitted("cooling down")]
        self.assertEqual(self.language(), "")
        self.answers = [ScribeError("ElevenLabs returned HTTP 500")]
        self.assertEqual(self.language(), "")
        self.assertEqual(self.language(), "")
        self.assertEqual(len(self.excerpts), 2)

    def test_permit_too_short_for_the_audio_funds_nothing(self) -> None:
        jobs.arm(VIDEO, 1.9)
        self.assertEqual(self.language(), "")
        self.assertEqual(self.excerpts, [])

    def test_automatic_grant_is_single_use_and_metered(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=90, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        self.assertEqual(self.language(LONG_PCM), "")
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        self.answers = [Detection("tur", 0.4), Detection("tur", 0.99)]
        self.assertEqual(self.language(LONG_PCM), "tr")
        with closing(jobs.connect()) as conn:
            self.assertFalse(detections.active(conn, time.time()))
            # Both 32-second excerpts count: 64 of 90 daily seconds are spent.
            self.assertTrue(budget.fits(conn, time.time(), limits, 26 * 16_000))
            self.assertFalse(budget.fits(conn, time.time(), limits, 26 * 16_000 + 1))
            self.assertTrue(detections.attempted(conn, VIDEO))
            found = detections.for_path(conn, VIDEO)
        self.assertEqual(found, Detection("tur", 0.99))

    def test_worker_mark_funds_one_metered_check(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time() + 3600, sweep=True, video="v")
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            self.assertFalse(detections.active(conn, time.time()))
            # The 2-second check counts against the budget.
            self.assertTrue(budget.fits(conn, time.time(), limits, 898 * 16_000))
            self.assertFalse(budget.fits(conn, time.time(), limits, 898 * 16_000 + 1))
        # The mark was spent. New audio under the same name waits for the worker.
        self.assertEqual(self.language(bytes(64_000)), "")
        self.assertEqual(len(self.excerpts), 1)

    def test_cache_hit_spends_a_worker_mark(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            self.assertFalse(detections.marked(conn, VIDEO))
        self.assertEqual(len(self.excerpts), 1)

    def test_worker_mark_outlives_a_long_grace_the_worker_rarely_reaches(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        # Renewed 8 days ago, with grace ending in 6 hours.
        with closing(jobs.connect()) as conn, conn:
            now = time.time()
            detections.want(conn, VIDEO, now - 8 * 86_400, now + 6 * 3600, sweep=True, video="v")
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")

    def test_answer_puts_the_files_waiting_check_first(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            waiting = queue.Queue(conn, "main")
            _ = waiting.remember(item, "source", UNKNOWN_AUDIO, 1000)
            # New audio at the same path starts its own grace, which promotion leaves.
            fresh = Item(Ref("episode", 8, 3), VIDEO, (), ("tr",), (), untagged=True)
            _ = waiting.remember(fresh, "source", UNKNOWN_AUDIO, time.time() + 3600)
            # The worker's request timed out, so the check waits on its hourly retry.
            waiting.defer(item.ref, UNKNOWN_AUDIO, time.time())
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            waiting = queue.Queue(conn, "main")
            self.assertIsNotNone(waiting.due(item.ref, UNKNOWN_AUDIO, 1))
            self.assertIsNone(waiting.due(fresh.ref, UNKNOWN_AUDIO, 1))

    def test_answer_in_a_disabled_language_promotes_nothing(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            waiting = queue.Queue(conn, "main")
            _ = waiting.remember(item, "source", UNKNOWN_AUDIO, 1000)
            waiting.defer(item.ref, UNKNOWN_AUDIO, time.time())
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("fra", 0.99)]
        self.assertEqual(self.language(), "und")
        with closing(jobs.connect()) as conn:
            self.assertIsNone(queue.Queue(conn, "main").due(item.ref, UNKNOWN_AUDIO, 1))

    def test_new_audio_restarts_grace_and_revokes_the_old_grant(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            waiting = queue.Queue(conn, "main")
            # The worker queued the transcription for the old audio and granted a check.
            _ = waiting.remember(item, "source", "tr", 1000)
            with conn:
                self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        # The file is replaced in place, and Bazarr uploads the new audio.
        self.assertEqual(self.language(bytes(64_000)), "")
        with closing(jobs.connect()) as conn:
            self.assertFalse(detections.active(conn, time.time()))
            # The transcription search was for the old audio.
            self.assertIsNone(queue.Queue(conn, "main").grace(item.ref, "tr"))

    def test_new_audio_sent_to_transcribe_first_still_restarts_grace(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            waiting = queue.Queue(conn, "main")
            _ = waiting.remember(item, "source", "tr", 1000)
            other = Item(Ref("episode", 8, 3), VIDEO, (), ("tr",), (), untagged=True)
            _ = waiting.remember(other, "source", UNKNOWN_AUDIO, 1000)
            with conn:
                self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        # Bazarr still remembers Turkish for the path and sends the new audio to /asr.
        self.assertEqual(self.asr(bytes(64_000)).status_code, 403)
        with closing(jobs.connect()) as conn:
            waiting = queue.Queue(conn, "main")
            self.assertIsNone(waiting.grace(item.ref, "tr"))
            self.assertFalse(detections.active(conn, time.time()))
            grace = waiting.grace(other.ref, UNKNOWN_AUDIO)
        assert grace is not None
        self.assertGreater(grace, time.time())
        # The change is handled once, so a repeat upload does not restart grace again.
        _ = self.asr(bytes(64_000))
        with closing(jobs.connect()) as conn:
            self.assertEqual(queue.Queue(conn, "main").grace(other.ref, UNKNOWN_AUDIO), grace)

    def test_new_audio_through_a_permit_restarts_grace_once(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 8, 3), VIDEO, (), ("tr",), (), untagged=True)
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            _ = queue.Queue(conn, "main").remember(item, "source", UNKNOWN_AUDIO, 1000)
        # An operator permit pays for the new audio's transcription, sent to /asr first.
        jobs.arm(VIDEO, 2)
        _ = self.asr(bytes(64_000))
        with closing(jobs.connect()) as conn:
            grace = queue.Queue(conn, "main").grace(item.ref, UNKNOWN_AUDIO)
        assert grace is not None
        self.assertGreater(grace, time.time())
        _ = self.asr(bytes(64_000))
        with closing(jobs.connect()) as conn:
            self.assertEqual(queue.Queue(conn, "main").grace(item.ref, UNKNOWN_AUDIO), grace)

    def test_new_audio_gets_a_mark_after_the_old_one_was_spent(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits, grace_seconds=60)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            _ = queue.Queue(conn, "main").remember(item, "source", UNKNOWN_AUDIO, 1000)
        # No mark exists for the old audio, as after a check spent it.
        self.assertEqual(self.language(), "")
        # The new audio's first upload is checked, since its grace ends within 12 hours.
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(bytes(64_000)), "tr")

    def test_new_audio_after_the_check_moved_to_a_transcription_is_checked(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits, grace_seconds=60)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        # The worker moved the check's grace to the transcription search.
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            _ = queue.Queue(conn, "main").remember(item, "source", "tr", 1000)
        # The file is replaced in place. Its first upload is checked at once.
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(bytes(64_000)), "tr")
        with closing(jobs.connect()) as conn:
            waiting = queue.Queue(conn, "main")
            self.assertIsNone(waiting.grace(item.ref, "tr"))
            self.assertIsNotNone(waiting.grace(item.ref, UNKNOWN_AUDIO))

    def test_new_audio_at_asr_does_not_wait_out_a_running_check(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        # A language check holds the check lock while it waits for the job lock /asr has.
        with detections.exclusive():
            _ = self.asr(bytes(64_000))
            with closing(jobs.connect()) as conn:
                self.assertFalse(
                    detections.changed(conn, VIDEO, hashlib.sha256(bytes(64_000)).hexdigest())
                )

    def test_claim_refuses_audio_no_longer_current_for_the_path(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        stale = hashlib.sha256(bytes(64_000)).hexdigest()
        # A check found the path's language, the worker granted a transcription, and then
        # Bazarr sent the old audio again.
        jobs.arm(VIDEO, 2, Profile("en", "eng"))
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            with conn:
                self.assertTrue(
                    budget.authorize(conn, DEFAULT_LEGACY_PROFILE.permit_key(VIDEO), time.time())
                )
            self.assertEqual(jobs.claim(conn, stale, VIDEO, 2.0).status, 403)
            # The worker's grant was for that audio, so it no longer holds the job slot.
            self.assertFalse(budget.active(conn, time.time()))

    def test_claim_spends_a_grant_on_another_stream_of_unchecked_audio(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        # An unfunded check recorded the first stream before the file gained language tags.
        self.assertEqual(self.language(), "")
        other = hashlib.sha256(bytes(64_000)).hexdigest()
        with closing(jobs.connect()) as conn:
            with conn:
                self.assertTrue(
                    budget.authorize(conn, DEFAULT_LEGACY_PROFILE.permit_key(VIDEO), time.time())
                )
            # Bazarr transcribes the tagged language's stream, which no answer chose.
            self.assertEqual(jobs.claim(conn, other, VIDEO, 2.0).status, 202)

    def test_asr_records_other_audio_against_an_unanswered_record_without_restart(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            _ = queue.Queue(conn, "main").remember(item, "source", UNKNOWN_AUDIO, 1000)
        # An unfunded check recorded the first stream before the file gained language tags.
        self.assertEqual(self.language(), "")
        _ = self.asr(bytes(64_000))
        with closing(jobs.connect()) as conn:
            # The worker now reads the audio Bazarr transcribes, and no grace restarted.
            version = detections.current(conn, VIDEO)
            assert version is not None
            self.assertEqual(version[0], hashlib.sha256(bytes(64_000)).hexdigest())
            self.assertEqual(queue.Queue(conn, "main").grace(item.ref, UNKNOWN_AUDIO), 1000)

    def test_check_skips_audio_replaced_while_it_waited(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        # An operator permit would pay for this check.
        jobs.arm(VIDEO, 2)
        waited = detection._briefly_exclusive  # pyright: ignore[reportPrivateUsage]

        @contextmanager
        def replaced() -> Generator[bool]:
            # Bazarr records other audio for the path while this check waits for /asr.
            with closing(jobs.connect()) as conn:
                queue.audio_changed(conn, VIDEO, "b" * 64)
            with waited() as idle:
                yield idle

        with patch.object(detection, "_briefly_exclusive", replaced):
            self.assertEqual(self.language(), "")
        self.assertEqual(self.excerpts, [])

    def test_new_audio_outside_automatic_mode_drops_the_old_audios_searches(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="translate", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        item = Item(Ref("episode", 7, 3), VIDEO, (), ("tr",), (), untagged=True)
        self.assertEqual(self.language(), "")
        with closing(jobs.connect()) as conn:
            queue.initialize(conn)
            _ = queue.Queue(conn, "main").remember(item, "source", "tr", 1000)
        self.assertEqual(self.language(bytes(64_000)), "")
        with closing(jobs.connect()) as conn:
            # A switch back to automatic mode finds no deadline chosen for the old audio.
            self.assertIsNone(queue.Queue(conn, "main").grace(item.ref, "tr"))

    def test_worker_mark_waits_for_budget_room(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=31, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        self.assertEqual(self.language(LONG_PCM), "")
        with closing(jobs.connect()) as conn:
            self.assertTrue(detections.marked(conn, VIDEO))
        self.assertEqual(self.excerpts, [])
        # Audio shorter than a full excerpt needs only room for itself.
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")

    def test_oversized_audio_is_declined_for_free_without_budget_room(self) -> None:
        limits = budget.Limits(max_seconds=1, daily_seconds=1, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        self.assertEqual(self.language(LONG_PCM), "")
        with closing(jobs.connect()) as conn:
            # The final row stops the worker from asking Bazarr for this audio again.
            self.assertTrue(detections.attempted(conn, VIDEO))
            self.assertFalse(detections.marked(conn, VIDEO))
        self.assertEqual(self.excerpts, [])

    def test_grant_reuses_an_uncertain_answer_without_budget_room(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        load = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 120)
        self.answers = [Detection("tur", 0.4), Detection("tur", 0.5)]
        self.assertEqual(self.language(LONG_PCM), "und")
        load.return_value = Settings(
            mode="automatic", limits=replace(limits, daily_seconds=31, monthly_seconds=31)
        )
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        with self.assertNoLogs(detection.logger, "WARNING"):
            self.assertEqual(self.language(LONG_PCM), "und")
        with closing(jobs.connect()) as conn:
            # The grant is spent on the free reuse rather than holding the worker's slot.
            self.assertFalse(detections.active(conn, time.time()))
        self.assertEqual(len(self.excerpts), 2)

    def test_permit_check_spends_the_worker_mark(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 2)
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            self.assertFalse(detections.marked(conn, VIDEO))
            # The permit paid, so the automatic budget is untouched.
            self.assertTrue(budget.fits(conn, time.time(), limits, 900 * 16_000))

    def test_permit_check_spends_a_waiting_worker_grant(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 2)
        # The worker's request timed out, so its grant was not revoked.
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        self.answers = [Detection("tur", 0.99)]
        self.assertEqual(self.language(), "tr")
        with closing(jobs.connect()) as conn:
            self.assertFalse(detections.active(conn, time.time()))

    def test_armed_permit_takes_over_a_worker_mark(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        # A permit too short for the audio funds nothing, and the automatic budget neither.
        jobs.arm(VIDEO, 1.9)
        self.assertEqual(self.language(), "")
        self.assertEqual(self.excerpts, [])

    def test_worker_mark_lapses_and_needs_automatic_mode(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="translate", limits=limits)
        load = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            detections.want(conn, VIDEO, time.time(), time.time(), sweep=True, video="v")
        with self.assertNoLogs(detection.logger, "WARNING"):
            self.assertEqual(self.language(), "")
        load.return_value = Settings(mode="automatic", limits=limits)
        with closing(jobs.connect()) as conn, conn:
            now = time.time()
            detections.want(
                conn,
                VIDEO,
                now - detections.WANT_SECONDS,
                now - detections.WANT_SECONDS,
                sweep=True,
                video="v",
            )
        self.assertEqual(self.language(), "")
        self.assertEqual(self.excerpts, [])

    def test_automatic_grant_respects_budget(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=31, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        with self.assertLogs(detection.logger, "WARNING") as logs:
            self.assertEqual(self.language(LONG_PCM), "")
        self.assertIn("budget exceeded", logs.output[0])
        self.assertEqual(self.excerpts, [])
        # The grant waits for room rather than being spent on no check.
        with closing(jobs.connect()) as conn:
            self.assertTrue(detections.active(conn, time.time()))

    def test_automatic_grant_never_pays_again_for_answered_audio(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.5)]
        self.assertEqual(self.language(), "und")
        renamed = "/tv/Türkçe/episode.renamed.mkv"
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, renamed, time.time()))
        self.assertEqual(self.language(PCM, video_file=renamed), "und")
        self.assertEqual(len(self.excerpts), 1)
        with closing(jobs.connect()) as conn:
            self.assertTrue(detections.attempted(conn, renamed))

    def test_audio_over_the_automatic_limit_is_declined_for_good(self) -> None:
        limits = budget.Limits(max_seconds=60, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        self.assertEqual(self.language(LONG_PCM), "")
        self.assertEqual(self.excerpts, [])
        with closing(jobs.connect()) as conn:
            # The worker does not ask Bazarr to upload this audio again.
            self.assertTrue(detections.attempted(conn, VIDEO))
            self.assertTrue(budget.fits(conn, time.time(), limits, 900 * 16_000))

    def test_check_waits_for_no_transcription(self) -> None:
        jobs.arm(VIDEO, 2)
        with jobs.exclusive_job() as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.language(), "")
        self.assertEqual(self.excerpts, [])
        # Nothing was spent. The permit funds the check once the transcription ends.
        self.answers = [Detection("tur", 0.98)]
        self.assertEqual(self.language(), "tr")

    def test_replaced_file_is_checked_again(self) -> None:
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.98)]
        self.assertEqual(self.language(), "tr")
        # A new release under the same name. Nothing funds its check yet.
        self.assertEqual(self.language(bytes(64_000)), "")
        with closing(jobs.connect()) as conn:
            self.assertIsNone(detections.for_path(conn, VIDEO))
            self.assertFalse(detections.attempted(conn, VIDEO))

    def test_check_waits_for_a_granted_transcription(self) -> None:
        jobs.arm(VIDEO, 2)
        with closing(jobs.connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            self.assertTrue(budget.authorize(conn, "another", time.time()))
        self.assertEqual(self.language(), "")
        self.assertEqual(self.excerpts, [])

    def test_automatic_transcription_refuses_audio_replaced_since_its_check(self) -> None:
        limits = budget.Limits(max_seconds=60, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 2)
        self.answers = [Detection("tur", 0.98)]
        self.assertEqual(self.language(), "tr")
        _ = self.asr()
        # The file is replaced under the same name. Bazarr still believes it is Turkish.
        replacement = bytes(64_000)
        with closing(jobs.connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            key = Profile("tr", "tur").permit_key(VIDEO)
            self.assertTrue(budget.authorize(conn, key, time.time()))
        self.assertEqual(self.asr(replacement).status_code, 403)
        self.assertEqual(self.provider.calls, [Profile("tr", "tur")])
        with closing(jobs.connect()) as conn:
            self.assertIsNone(detections.for_path(conn, VIDEO))
            self.assertFalse(budget.active(conn, time.time()))

    def test_new_audio_revokes_a_pending_automatic_transcription(self) -> None:
        limits = budget.Limits(max_seconds=60, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, VIDEO, time.time()))
        self.answers = [Detection("tur", 0.98)]
        self.assertEqual(self.language(), "tr")
        key = Profile("tr", "tur").permit_key(VIDEO)
        with closing(jobs.connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            self.assertTrue(budget.authorize(conn, key, time.time()))
        # Bazarr's own search uploads replacement audio while the grant waits.
        self.assertEqual(self.language(bytes(64_000)), "")
        with closing(jobs.connect()) as conn:
            self.assertFalse(budget.active(conn, time.time()))

    def test_first_upload_keeps_a_pending_automatic_transcription(self) -> None:
        key = Profile("tr", "tur").permit_key(VIDEO)
        with closing(jobs.connect()) as conn, conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            self.assertTrue(budget.authorize(conn, key, time.time()))
        # Bazarr checks an ambiguous tag for the first time. The audio is unchanged.
        self.assertEqual(self.language(), "")
        with closing(jobs.connect()) as conn:
            self.assertTrue(budget.active(conn, time.time()))

    def test_automatic_grant_never_resends_a_possibly_billed_check(self) -> None:
        limits = budget.Limits(max_seconds=120, daily_seconds=900, monthly_seconds=900)
        config = Settings(mode="automatic", limits=limits)
        _ = self.enterContext(patch.object(settings, "load_settings", return_value=config))
        jobs.arm(VIDEO, 2)
        self.answers = [ScribeError("ElevenLabs request timed out")]
        self.assertEqual(self.language(), "")
        renamed = "/tv/Türkçe/episode.renamed.mkv"
        with closing(jobs.connect()) as conn, conn:
            self.assertTrue(detections.authorize(conn, renamed, time.time()))
        self.assertEqual(self.language(PCM, video_file=renamed), "")
        self.assertEqual(len(self.excerpts), 1)

    def test_protocol_violations_are_rejected(self) -> None:
        for overrides in ({"encode": "true"}, {"video_file": "relative.mkv"}):
            with self.subTest(**overrides):
                response = self.detect(**overrides)
                self.assertEqual((response.status_code, response.content), (400, b""))
        response = self.client.post(
            "/detect-language", params={"encode": "false"}, files={"audio_file": PCM}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.detect(bytes(3)).status_code, 400)
        self.assertEqual(self.excerpts, [])

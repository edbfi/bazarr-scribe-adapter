import sqlite3
import unittest
from collections import Counter
from contextlib import closing
from typing import override
from unittest.mock import patch

from bazarr_scribe_adapter.automation import lifecycle
from bazarr_scribe_adapter.automation.lifecycle import ANY_PAIR, Lifecycle, Observation
from bazarr_scribe_adapter.automation.lingarr import Request
from bazarr_scribe_adapter.automation.models import Item, Ref, Subtitle, digest

EPISODE = Item(
    Ref("episode", 7, 3), "/tv/e.mkv", ("tr",), ("da",), (Subtitle("tr", "/tv/e.tr.srt", 1),)
)
MOVIE = Item(
    Ref("movie", 9), "/movies/m.mkv", ("tr",), ("da",), (Subtitle("tr", "/movies/m.tr.srt", 2),)
)


def running(request_id: int, item: Item) -> Request:
    source = item.subtitles[0].path
    assert source is not None
    media = "Episode" if item.ref.kind == "episode" else "Movie"
    return Request(request_id, "InProgress", media, "da", digest(source), None)


class LifecycleTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.db: sqlite3.Connection = sqlite3.connect(":memory:")
        self.rows: Lifecycle = Lifecycle(self.db, "main")

    @override
    def setUp(self) -> None:
        _ = self.enterContext(closing(self.db))
        lifecycle.initialize(self.db)
        _ = self.enterContext(patch("random.random", return_value=1.0))

    def send(self, item: Item, at: float, baseline: int = 0) -> None:
        _ = self.rows.send(item, item.subtitles[0], "da", at, baseline)

    def states(self) -> dict[str, str]:
        return {row.ref.kind: row.state for row in self.rows.rows()}

    def test_each_bazarr_job_covers_one_row_across_media_types(self) -> None:
        self.send(EPISODE, 100)
        self.send(MOVIE, 200)
        seen = Observation(Counter({("tr", "da"): 1}), [], 0, 1000)
        for kind in ("episode", "movie"):
            self.rows.settle(kind, seen, 1000)
        # Bazarr runs the older request first, so the job still queued is the newer one.
        self.assertEqual(self.states(), {"episode": "retry", "movie": "queued"})

    def test_requests_sent_after_the_observation_are_not_judged_by_it(self) -> None:
        # An earlier attempt was cancelled just before this one was sent.
        cancelled = Request(5, "Cancelled", "Episode", "da", running(5, EPISODE).source_file, None)
        self.send(EPISODE, 1050)
        self.rows.settle("episode", Observation(Counter(), [cancelled], 0, 1000), 5000)
        self.assertEqual(self.states(), {"episode": "queued"})

    def test_running_extraction_covers_an_embedded_translation(self) -> None:
        self.send(EPISODE, 100)
        self.rows.settle("episode", Observation(Counter({ANY_PAIR: 1}), [], 0, 1000), 1000)
        self.assertEqual(self.states(), {"episode": "queued"})

    def test_an_adopted_active_request_reports_its_outcome(self) -> None:
        # Lingarr already ran this request before the worker's baseline.
        self.send(EPISODE, 100, baseline=10)
        self.rows.settle("episode", Observation(Counter(), [running(5, EPISODE)], 1, 1000), 1000)
        self.assertEqual(self.states(), {"episode": "running"})
        cancelled = Request(5, "Cancelled", "Episode", "da", running(5, EPISODE).source_file, None)
        self.rows.settle("episode", Observation(Counter(), [cancelled], 0, 2000), 2000)
        self.assertEqual(self.states(), {"episode": "failed"})

    def test_only_a_translation_by_lingarr_closes_the_breaker(self) -> None:
        for _ in range(lifecycle.BREAKER_THRESHOLD):
            self.rows.failure(0, "down")
        self.assertTrue(self.rows.admit(10_000))
        self.send(EPISODE, 10_000)
        # The probe is still queued long after. No second probe.
        self.assertFalse(self.rows.admit(100_000))
        filled = Item(
            EPISODE.ref,
            EPISODE.path,
            ("tr",),
            (),
            (*EPISODE.subtitles, Subtitle("da", "/tv/e.da.srt", 3)),
        )
        # Another provider filled the target.
        self.assertEqual(self.rows.reconcile(filled, Observation(Counter(), [], 0, 0)), ["da"])
        self.assertEqual(self.rows.breaker().state, "probing")
        # That probe ended without a verdict, so the next one goes at once.
        self.assertTrue(self.rows.admit(20_000))
        self.send(EPISODE, 20_000)
        completed = Request(1, "Completed", "Episode", "da", running(1, EPISODE).source_file, None)
        _ = self.rows.reconcile(filled, Observation(Counter(), [completed], 0, 0))
        self.assertEqual(self.rows.breaker().state, "closed")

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

    def send(self, item: Item, at: float) -> None:
        _ = self.rows.send(item, item.subtitles[0], "da", at, Observation(Counter(), [], 0, at))

    def states(self) -> dict[str, str]:
        return {row.ref.kind: row.state for row in self.rows.rows()}

    def test_each_bazarr_job_covers_one_row_across_media_types(self) -> None:
        self.send(EPISODE, 100)
        self.send(MOVIE, 200)
        seen = Observation(Counter({("tr", "da"): 1}), [], 0, 1000)
        self.rows.settle(seen, 1000)
        # Bazarr runs the older request first, so the job still queued is the newer one.
        self.assertEqual(self.states(), {"episode": "retry", "movie": "queued"})

    def test_requests_sent_after_the_observation_are_not_judged_by_it(self) -> None:
        # An earlier attempt was cancelled just before this one was sent.
        cancelled = Request(5, "Cancelled", "Episode", "da", running(5, EPISODE).source_file, None)
        self.send(EPISODE, 1050)
        self.rows.settle(Observation(Counter(), [cancelled], 0, 1000), 5000)
        self.assertEqual(self.states(), {"episode": "queued"})

    def test_running_extraction_covers_an_embedded_translation(self) -> None:
        self.send(EPISODE, 100)
        self.rows.settle(Observation(Counter({ANY_PAIR: 1}), [], 0, 1000), 1000)
        self.assertEqual(self.states(), {"episode": "queued"})

    def test_an_identical_active_request_is_followed_instead_of_sent(self) -> None:
        # An earlier attempt still runs in Lingarr, which would refuse a duplicate.
        other = Request(10, "Completed", "Movie", "da", None, None)
        seen = Observation(Counter(), [other, running(5, EPISODE)], 1, 100)
        _, active = self.rows.send(EPISODE, EPISODE.subtitles[0], "da", 100, seen)
        self.assertTrue(active)
        self.assertEqual(self.states(), {"episode": "running"})
        cancelled = Request(5, "Cancelled", "Episode", "da", running(5, EPISODE).source_file, None)
        self.rows.settle(Observation(Counter(), [other, cancelled], 0, 1000), 1000)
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

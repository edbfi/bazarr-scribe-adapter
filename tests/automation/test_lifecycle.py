import itertools
import sqlite3
import unittest
from collections import Counter
from contextlib import closing
from dataclasses import replace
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

    def test_unrelated_jobs_cover_a_lost_request_only_for_a_while(self) -> None:
        self.send(EPISODE, 0)
        late = lifecycle.QUEUE_SECONDS
        # A stream of other jobs for the same pair, or of extractions, never ends.
        seen = Observation(Counter({("tr", "da"): 1, ANY_PAIR: 1}), [], 0, late)
        self.rows.settle(seen, late)
        row = self.rows.get(EPISODE.ref, "da")
        assert row is not None
        self.assertEqual((row.state, row.attempts), ("retry", 1))

    def test_requests_sent_after_the_observation_are_not_judged_by_it(self) -> None:
        # An earlier attempt was cancelled just before this one was sent.
        cancelled = Request(5, "Cancelled", "Episode", "da", running(5, EPISODE).source_file, None)
        self.send(EPISODE, 1050)
        self.rows.settle(Observation(Counter(), [cancelled], 0, 1000), 5000)
        self.assertEqual(self.states(), {"episode": "queued"})

    def test_a_request_bazarr_no_longer_runs_covers_no_queued_job(self) -> None:
        self.send(EPISODE, 100)
        self.send(MOVIE, 200)
        # Bazarr restarted. Lingarr still runs the episode, and the movie waits in Bazarr,
        # perhaps extracting an embedded source.
        for job in (("tr", "da"), ANY_PAIR):
            with self.subTest(job=job):
                seen = Observation(Counter({job: 1}), [running(1, EPISODE)], 1, 1000)
                self.rows.settle(seen, 1000)
                self.assertEqual(self.states(), {"episode": "running", "movie": "queued"})

    def test_without_lingarr_a_job_that_ended_unindexed_is_the_targets_failure(self) -> None:
        self.send(EPISODE, 100)
        self.rows.settle(Observation(Counter(), (), 0, 1000, lingarr=False), 1000)
        row = self.rows.get(EPISODE.ref, "da")
        assert row is not None
        self.assertEqual((row.state, row.attempts, self.rows.breaker().failures), ("retry", 1, 0))

    def test_recovery_keeps_a_target_bazarr_asked_to_wait(self) -> None:
        for _ in range(lifecycle.BREAKER_THRESHOLD):
            self.rows.failure(0, "down")
        self.send(EPISODE, 100)
        self.rows.throttled(EPISODE.ref, "da", 100, 400)
        self.rows.success()
        row = self.rows.get(EPISODE.ref, "da")
        assert row is not None
        self.assertEqual(row.ready_at, 400)

    def test_without_lingarr_a_target_stops_after_its_attempts(self) -> None:
        # Nothing shows why another translator failed, so it is not retried daily.
        late = 1000 + lifecycle.QUEUE_SECONDS
        for jobs in (Counter[tuple[str, str]](), Counter({("tr", "da"): 1})):
            with self.subTest(jobs=jobs):
                self.send(EPISODE, 100)
                _ = self.db.execute(
                    "UPDATE translations SET attempts=?", (lifecycle.MAX_ATTEMPTS - 1,)
                )
                self.rows.settle(Observation(jobs, (), 0, late, lingarr=False), late)
                self.assertEqual(self.states(), {"episode": "failed"})

    def test_running_extraction_covers_an_embedded_translation(self) -> None:
        self.send(EPISODE, 100)
        self.rows.settle(Observation(Counter({ANY_PAIR: 1}), [], 0, 1000), 1000)
        self.assertEqual(self.states(), {"episode": "queued"})

    def test_an_identical_active_request_is_followed_instead_of_sent(self) -> None:
        # An earlier attempt still runs in Lingarr, which would refuse a duplicate.
        other = Request(10, "Completed", "Movie", "da", None, None)
        seen = Observation(Counter(), [other, running(5, EPISODE)], 1, 100)
        self.assertTrue(self.rows.follow(EPISODE, EPISODE.subtitles[0], "da", 100, seen))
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
        self.assertFalse(self.rows.admit(10_000 + lifecycle.QUEUE_SECONDS - 1))
        filled = Item(
            EPISODE.ref,
            EPISODE.path,
            ("tr",),
            (),
            (*EPISODE.subtitles, Subtitle("da", "/tv/e.da.srt", 3)),
        )
        # Another provider filled the target while Lingarr still runs the probe.
        active = Observation(Counter(), [running(1, EPISODE)], 1, 0)
        self.assertEqual(self.rows.reconcile(filled, active), [])
        self.assertFalse(self.rows.admit(20_000))
        # The probe's failure still reaches the breaker before the row goes.
        error = "All configured batch translation services failed."
        failed = Observation(
            Counter(), [replace(running(1, EPISODE), status="Failed", error=error)], 0, 10_100
        )
        self.assertEqual(self.rows.reconcile(filled, failed), [])
        self.rows.settle(failed, 10_100)
        self.assertEqual(self.rows.breaker().state, "open")
        self.assertEqual(self.rows.reconcile(filled, failed), ["da"])
        # Bazarr loses the next probe.
        self.assertTrue(self.rows.admit(20_000))
        self.send(EPISODE, 20_000)
        self.assertEqual(self.rows.reconcile(filled, Observation(Counter(), [], 0, 0)), ["da"])
        self.assertEqual(self.rows.breaker().state, "probing")
        # That probe ended without a verdict, so the next one goes once its wait is over.
        self.assertFalse(self.rows.admit(20_599))
        self.assertTrue(self.rows.admit(30_000))
        self.send(EPISODE, 30_000)
        completed = Observation(
            Counter(), [replace(running(2, EPISODE), status="Completed")], 0, 30_100
        )
        self.assertEqual(self.rows.reconcile(filled, completed), [])
        self.rows.settle(completed, 30_100)
        self.assertEqual(self.rows.breaker().state, "closed")
        self.assertEqual(self.rows.reconcile(filled, completed), ["da"])

    def test_no_second_probe_while_one_is_in_flight(self) -> None:
        for _ in range(lifecycle.BREAKER_THRESHOLD):
            self.rows.failure(0, "down")
        self.assertTrue(self.rows.admit(10_000))
        self.send(EPISODE, 10_000)
        # An older request fails meanwhile, and the breaker backs off again.
        self.rows.failure(10_100, "down")
        self.assertEqual(self.rows.breaker().state, "open")
        self.assertFalse(self.rows.admit(20_000))
        # A request Lingarr reports running for hours stops holding up recovery.
        self.assertTrue(self.rows.admit(10_000 + lifecycle.QUEUE_SECONDS))

    def test_busy_counts_both_queues_once(self) -> None:
        # Bazarr extracts one source while Lingarr runs two requests from elsewhere.
        seen = Observation(Counter(), [], 2, 0, Counter({"running": 1}))
        self.assertEqual(self.rows.busy(seen), 3)
        # Once Bazarr's job reaches Lingarr, it is the same work.
        source = running(5, EPISODE).source_file
        assert source is not None
        jobs = Counter({"running": 1})
        seen = Observation(Counter(), [running(5, EPISODE)], 3, 0, jobs, Counter([(source, "da")]))
        self.assertEqual(self.rows.busy(seen), 3)
        # A request Lingarr still runs hours after it started is stuck there.
        self.send(EPISODE, 0)
        stuck = [running(5, EPISODE)]
        self.rows.settle(Observation(Counter(), stuck, 1, 100), 100)
        start = Observation(Counter(), stuck, 1, lifecycle.QUEUE_SECONDS)
        self.assertEqual(self.rows.busy(start), 1)
        late = 100 + lifecycle.QUEUE_SECONDS
        self.assertEqual(self.rows.busy(Observation(Counter(), stuck, 1, late)), 0)
        # It frees its slot even once it leaves Lingarr's recent page, and stays tracked.
        gone = Observation(Counter(), [], 1, late)
        self.rows.settle(gone, late)
        self.assertEqual((self.states(), self.rows.busy(gone)), ({"episode": "running"}, 0))
        # Once Lingarr's page shows every active request, even its own file jobs, the stuck
        # one has settled unseen.
        others = Observation(
            Counter(), [Request(8, "InProgress", "Movie", "da", None, None)], 1, late
        )
        self.assertEqual(self.rows.busy(others), 1)
        _ = self.db.execute("DELETE FROM translations")
        # Requests Bazarr no longer waits for are not the jobs it is running, even for the
        # same source when the target differs.
        orphans = [running(5, EPISODE), running(6, MOVIE)]
        other = Counter([("x", "da"), (source, "en")])
        seen = Observation(Counter(), orphans, 2, 0, Counter({"running": 2}), other)
        self.assertEqual(self.rows.busy(seen), 4)

    def test_failures_beside_a_translation_are_their_subtitles_whatever_the_order(self) -> None:
        def episode(media_id: int) -> Item:
            source = Subtitle("tr", f"/tv/{media_id}.tr.srt", media_id)
            return Item(
                Ref("episode", media_id, 3), f"/tv/{media_id}.mkv", ("tr",), ("da",), (source,)
            )

        items = (episode(5), episode(6), EPISODE, episode(8), MOVIE)
        error = "All configured batch translation services failed."
        last = lifecycle.MAX_ATTEMPTS - 1
        # Each target in turn translates, and sorts before, between or after the failures.
        for done in items:
            failing = [item for item in items if item is not done]
            with self.subTest(done=done.ref):
                _ = self.db.execute("DELETE FROM translations")
                _ = self.db.execute("DELETE FROM breakers")
                self.rows.failure(0, "down")
                for item in items:
                    self.send(item, 100)
                _ = self.db.execute("UPDATE translations SET attempts=?", (last,))
                requests = [replace(running(1, done), status="Completed")] + [
                    replace(running(i, item), status="Failed", error=error)
                    for i, item in enumerate(failing, 2)
                ]
                # Any failure may have come first. The third opens the breaker, and the fourth
                # follows it.
                self.rows.settle(Observation(Counter(), requests, 0, 1000), 1000)
                self.assertEqual(self.rows.breaker().state, "open")
                for item in failing:
                    row = self.rows.get(item.ref, "da")
                    assert row is not None
                    self.assertEqual((row.state, row.attempts), ("retry", lifecycle.MAX_ATTEMPTS))

    def test_the_next_probe_prefers_another_target(self) -> None:
        for _ in range(lifecycle.BREAKER_THRESHOLD):
            self.rows.failure(0, "down")
        self.assertTrue(self.rows.admit(10_000))
        self.send(EPISODE, 10_000)
        source = running(1, EPISODE).source_file
        failed = Request(
            1, "Failed", "Episode", "da", source, "All configured translation services failed."
        )
        self.rows.settle(Observation(Counter(), [failed], 0, 20_000), 20_000)
        # The probe failed on this target. It costs no attempt.
        self.assertEqual([(r.state, r.attempts) for r in self.rows.rows()], [("retry", 0)])
        self.assertIsNone(self.rows.admit(30_000, self.rows.get(EPISODE.ref, "da")))
        self.assertTrue(self.rows.admit(30_000, self.rows.get(MOVIE.ref, "da")))
        # A new attempt no longer reports the old fault.
        self.send(EPISODE, 30_000)
        self.assertEqual([r.reason for r in self.rows.rows()], [None])

    def test_any_target_tried_before_probes_after_untried_ones(self) -> None:
        for _ in range(lifecycle.BREAKER_THRESHOLD):
            self.rows.failure(0, "down")
        self.send(EPISODE, 0)
        # Not a backend failure, but a target that keeps hitting it must not keep the probe.
        self.rows.refused(EPISODE.ref, "da", 0, "interrupted by a Lingarr restart")
        self.assertIsNone(self.rows.admit(10_000, self.rows.get(EPISODE.ref, "da")))
        self.assertTrue(self.rows.admit(10_000, None))

    def test_an_outage_stops_no_target_however_long_it_lasts(self) -> None:
        for _ in range(lifecycle.BREAKER_THRESHOLD):
            self.rows.failure(0, "down")
        error = "All configured batch translation services failed."
        sent: list[float] = []
        # Two days of probes that all fail, the two targets taking turns. Probes wait without
        # jitter, so the cap holds them a full hour apart.
        _ = self.enterContext(patch("random.random", return_value=0.0))
        for number, item in enumerate([EPISODE, MOVIE] * 30, 1):
            now = self.rows.breaker().ready_at
            self.assertFalse(self.rows.admit(now - 1))
            self.assertTrue(self.rows.admit(now))
            self.send(item, now)
            sent.append(now)
            failed = replace(running(number, item), status="Failed", error=error)
            self.rows.settle(Observation(Counter(), [failed], 0, now + 1), now + 1)
        # Probes wait 5, 10, 20 and 40 minutes, then an hour each, forever.
        waits = [round(b - a) for a, b in itertools.pairwise(sent)]
        self.assertEqual(waits[:4], [601, 1201, 2401, 3601])
        self.assertEqual(set(waits[4:]), {3601})
        # Failures while the breaker is open are the outage's. No target runs out.
        self.assertEqual([(r.state, r.attempts) for r in self.rows.rows()], [("retry", 0)] * 2)
        self.rows.success()
        self.assertEqual([(r.state, r.ready_at) for r in self.rows.rows()], [("retry", 0)] * 2)

    def test_the_failures_that_open_the_breaker_stop_no_target(self) -> None:
        error = "All configured batch translation services failed."
        for item in (EPISODE, MOVIE):
            self.send(item, 100)
        _ = self.db.execute("UPDATE translations SET attempts=?", (lifecycle.MAX_ATTEMPTS - 1,))
        self.rows.failure(0, "down")
        failed = [
            replace(running(2, EPISODE), status="Failed", error=error),
            replace(running(3, MOVIE), status="Failed", error=error),
        ]
        # Something completed around them, which cannot tell the outage from the subtitles.
        other = Request(4, "Completed", "Episode", "en", "other", None)
        self.rows.settle(Observation(Counter(), [other, *failed], 0, 1000), 1000)
        # Each paid its last attempt, and now retries once a day instead of stopping.
        self.assertEqual(self.rows.breaker().state, "open")
        self.assertEqual(
            [(r.state, r.attempts, r.ready_at) for r in self.rows.rows()],
            [("retry", lifecycle.MAX_ATTEMPTS, 1000 + lifecycle.EXHAUSTED_SECONDS)] * 2,
        )
        # A recovery does not send them early, so one that always fails costs a day each.
        self.rows.success()
        self.assertEqual(
            {r.ready_at for r in self.rows.rows()}, {1000 + lifecycle.EXHAUSTED_SECONDS}
        )

    def test_failures_that_may_not_be_the_subtitles_never_stop_it(self) -> None:
        interrupted = replace(running(1, EPISODE), status="Interrupted")
        unindexed = replace(running(1, EPISODE), status="Completed")
        # Lingarr restarted, and Bazarr never indexed a translation Lingarr finished.
        for state, request in (("queued", interrupted), ("translated", unindexed)):
            with self.subTest(state=state):
                self.send(EPISODE, 100)
                _ = self.db.execute(
                    "UPDATE translations SET state=?, attempts=?, changed_at=100",
                    (state, lifecycle.MAX_ATTEMPTS),
                )
                self.rows.settle(Observation(Counter(), [request], 0, 1000), 1000)
                row = self.rows.get(EPISODE.ref, "da")
                assert row is not None
                self.assertEqual(
                    (row.state, row.ready_at), ("retry", 1000 + lifecycle.EXHAUSTED_SECONDS)
                )

    def test_subtitles_that_always_fail_retry_once_a_day_after_their_attempts(self) -> None:
        error = "All configured batch translation services failed."
        now = 0.0
        sent: list[float] = []
        # Ten days of a subtitle that fails while others translate.
        for number in range(1, 80, 2):
            row = self.rows.get(EPISODE.ref, "da")
            now = max(now, row.ready_at if row else 0) + 1
            if now > 10 * lifecycle.EXHAUSTED_SECONDS:
                break
            self.assertTrue(self.rows.admit(now))
            self.send(EPISODE, now)
            self.send(MOVIE, now)
            sent.append(now)
            failed = replace(running(number, EPISODE), status="Failed", error=error)
            done = replace(running(number + 1, MOVIE), status="Completed")
            self.rows.settle(Observation(Counter(), [failed, done], 0, now + 1), now + 1)
        row = self.rows.get(EPISODE.ref, "da")
        assert row is not None
        self.assertEqual(row.state, "retry")
        self.assertEqual(self.rows.breaker().state, "closed")
        # Its 8 attempts went in under a day. After them, one request a day.
        self.assertLess(sent[lifecycle.MAX_ATTEMPTS - 1], lifecycle.EXHAUSTED_SECONDS)
        waits = [b - a for a, b in itertools.pairwise(sent[lifecycle.MAX_ATTEMPTS - 1 :])]
        self.assertEqual(set(waits), {lifecycle.EXHAUSTED_SECONDS + 2})

    def test_a_resend_lingarr_answers_from_its_store_is_not_a_backend_failure(self) -> None:
        # Lingarr translated it before. A resend reuses that without a new request.
        done = replace(running(1, EPISODE), status="Completed")
        _ = self.rows.send(
            EPISODE, EPISODE.subtitles[0], "da", 1000, Observation(Counter(), [done], 0, 1000)
        )
        self.rows.settle(Observation(Counter(), [done], 0, 2000), 2000)
        row = self.rows.get(EPISODE.ref, "da")
        assert row is not None
        self.assertEqual((row.state, row.attempts, row.reason), ("retry", 1, lifecycle.UNINDEXED))
        self.assertEqual(self.rows.breaker().failures, 0)
        # Lingarr reuses only its latest result. After a failure, a lost resend is lost.
        failed = replace(running(2, EPISODE), status="Failed", error="boom")
        seen = Observation(Counter(), [failed, done], 0, 3000)
        _ = self.rows.send(EPISODE, EPISODE.subtitles[0], "da", 3000, seen)
        self.rows.settle(Observation(Counter(), [failed, done], 0, 4000), 4000)
        row = self.rows.get(EPISODE.ref, "da")
        assert row is not None
        self.assertEqual(row.reason, lifecycle.LOST)

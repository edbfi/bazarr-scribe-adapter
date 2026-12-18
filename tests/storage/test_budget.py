import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, override
from unittest.mock import patch

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.storage import budget, jobs

if TYPE_CHECKING:
    import sqlite3


NOW = datetime(2026, 12, 30, 23, 59, tzinfo=UTC).timestamp()
LIMITS = budget.Limits(max_seconds=2, daily_seconds=3, monthly_seconds=4)


class BudgetTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.conn: sqlite3.Connection

    @override
    def setUp(self) -> None:
        state = self.enterContext(tempfile.TemporaryDirectory())
        _ = self.enterContext(patch.object(settings, "STATE_DIR", Path(state)))
        self.conn = self.enterContext(closing(jobs.connect()))
        _ = self.conn.execute("BEGIN IMMEDIATE")

    def test_expiry_duplicate_and_revocation(self) -> None:
        self.assertTrue(budget.authorize(self.conn, "first", NOW))
        self.assertFalse(budget.authorize(self.conn, "first", NOW + 100))
        self.assertFalse(budget.consume(self.conn, "other", 1, LIMITS, NOW))
        self.assertTrue(budget.active(self.conn, NOW + 3599))
        self.assertFalse(budget.active(self.conn, NOW + 3600))
        self.assertFalse(budget.consume(self.conn, "first", 1, LIMITS, NOW + 3600))
        self.assertTrue(budget.authorize(self.conn, "first", NOW + 3600))
        budget.revoke(self.conn, "first")
        self.assertFalse(budget.consume(self.conn, "first", 1, LIMITS, NOW + 3600))

    def test_per_file_daily_and_monthly_limits_in_utc(self) -> None:
        def claim(key: str, duration: float, now: float = NOW) -> bool:
            self.assertTrue(budget.authorize(self.conn, key, now))
            return budget.consume(self.conn, key, duration, LIMITS, now)

        self.assertFalse(claim("too long", 2 + 1 / 16000))
        self.assertTrue(claim("episode", 1.75))
        self.assertFalse(claim("movie", 1.25 + 1 / 16000))
        self.assertTrue(claim("movie", 1.25))
        self.assertFalse(budget.eligible(self.conn, "next day", LIMITS, NOW))
        self.assertTrue(budget.eligible(self.conn, "next day", LIMITS, NOW + 60))
        self.assertTrue(claim("next day", 1, NOW + 60))
        self.assertFalse(budget.eligible(self.conn, "monthly", LIMITS, NOW + 60))
        self.assertTrue(budget.eligible(self.conn, "monthly", LIMITS, NOW + 60 + 86400))
        self.assertFalse(claim("monthly", 0.1, NOW + 60))
        self.assertTrue(claim("monthly", 2, NOW + 60 + 86400))

    def test_claim_and_usage_roll_back_together(self) -> None:
        self.assertTrue(budget.authorize(self.conn, "first", NOW))
        self.conn.commit()
        _ = self.conn.execute("BEGIN IMMEDIATE")
        self.assertTrue(budget.consume(self.conn, "first", 2, LIMITS, NOW))
        self.conn.rollback()
        _ = self.conn.execute("BEGIN IMMEDIATE")
        self.assertTrue(budget.consume(self.conn, "first", 2, LIMITS, NOW))
        self.assertFalse(budget.authorize(self.conn, "first", NOW))
        self.assertTrue(budget.authorize(self.conn, "second", NOW))
        self.assertFalse(budget.consume(self.conn, "second", 2, LIMITS, NOW))
        budget.refund(self.conn, "first")
        self.assertTrue(budget.authorize(self.conn, "second", NOW))
        self.assertTrue(budget.consume(self.conn, "second", 2, LIMITS, NOW))

    def test_auto_cannot_override_operator_duration_or_used_path(self) -> None:
        self.assertTrue(budget.authorize(self.conn, "manual", NOW))
        _ = self.conn.execute("INSERT INTO permits VALUES ('manual', ?, 1, 0)", (NOW + 100,))
        self.assertFalse(budget.consume(self.conn, "manual", 2, LIMITS, NOW))
        self.assertFalse(budget.authorize(self.conn, "manual", NOW))
        self.assertFalse(budget.eligible(self.conn, "manual", LIMITS, NOW + 100))
        self.assertTrue(budget.eligible(self.conn, "manual", LIMITS, NOW + 101))
        self.assertTrue(budget.authorize(self.conn, "manual", NOW + 101))
        self.assertTrue(budget.consume(self.conn, "manual", 1, LIMITS, NOW + 101))
        _ = self.conn.execute(
            "INSERT INTO jobs VALUES ('pcm', 'profile', 'success', 'srt', 'manual', 1)"
        )
        self.assertTrue(budget.authorize(self.conn, "manual", NOW + 102))
        self.assertFalse(budget.consume(self.conn, "manual", 1, LIMITS, NOW + 102))

    def test_preflight_is_read_only_and_preserves_known_cache_replays(self) -> None:
        _ = self.conn.execute("INSERT INTO permits VALUES ('used', ?, 1, 1)", (NOW - 1,))
        _ = self.conn.execute("INSERT INTO jobs VALUES ('pcm','profile','failed',NULL,'used',1)")
        # A failed job may retry repair only until it is blocked for review.
        self.assertTrue(budget.eligible(self.conn, "used", LIMITS, NOW))
        _ = self.conn.execute("INSERT INTO repair_blocks VALUES ('pcm','profile','review')")
        self.assertFalse(budget.eligible(self.conn, "used", LIMITS, NOW))
        _ = self.conn.execute("UPDATE jobs SET status='success', srt='srt'")
        # 2.9 seconds at 16 kHz leaves exactly one minimum-length upload.
        _ = self.conn.execute("INSERT INTO automatic_usage VALUES ('other','2026-12-30',46400)")
        self.assertTrue(budget.eligible(self.conn, "new", LIMITS, NOW))
        _ = self.conn.execute("UPDATE automatic_usage SET samples=samples+1")
        changes = self.conn.total_changes
        self.assertFalse(budget.eligible(self.conn, "new", LIMITS, NOW))
        self.assertTrue(budget.eligible(self.conn, "used", LIMITS, NOW))
        self.assertEqual(self.conn.total_changes, changes)

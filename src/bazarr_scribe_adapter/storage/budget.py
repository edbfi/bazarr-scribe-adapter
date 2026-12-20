"""Short-lived Bazarr authorizations and shared UTC limits on paid audio.

The caller owns the transaction. Authorization and consumption each run inside
BEGIN IMMEDIATE, with consumption in the same transaction as the job claim.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    import sqlite3

logger = logging.getLogger(__name__)
_SAMPLE_RATE = 16_000
_GRANT_SECONDS = 3600


@dataclass(frozen=True)
class Limits:
    max_seconds: int
    daily_seconds: int
    monthly_seconds: int

    def __post_init__(self) -> None:
        for value in (self.max_seconds, self.daily_seconds, self.monthly_seconds):
            if type(value) is not int or value <= 0:
                raise ValueError("automatic transcription limits must be positive whole seconds")
        if self.max_seconds > 10_800:
            raise ValueError("automatic transcription exceeds the three-hour limit")


def initialize(conn: sqlite3.Connection) -> None:
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS automatic_grants (
            path_hash TEXT PRIMARY KEY, expires REAL NOT NULL
        )
    """)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS automatic_usage (
            path_hash TEXT PRIMARY KEY, day TEXT NOT NULL, samples INTEGER NOT NULL
        )
    """)
    _ = conn.execute("CREATE INDEX IF NOT EXISTS usage_day ON automatic_usage(day)")


def active(conn: sqlite3.Connection, now: float) -> bool:
    return (
        conn.execute("SELECT 1 FROM automatic_grants WHERE expires > ? LIMIT 1", (now,)).fetchone()
        is not None
    )


def _state(conn: sqlite3.Connection, key: str, now: float) -> str | None:
    """Return None for a free path, otherwise whether its permit allows replay or repair."""
    # SQLite returns integer booleans per matching permit, using the default tuple factory.
    row = cast(
        "tuple[int, int] | None",
        conn.execute(
            """
            SELECT (claimed = 1 OR expires < ?) AND EXISTS (
                -- A claimed job that keeps its subtitle is an interrupted recheck retry.
                SELECT 1 FROM jobs WHERE path_hash = ?
                  AND (status = 'success' OR (status = 'claimed' AND srt IS NOT NULL))
            ),
            (claimed = 1 OR expires < ?) AND NOT EXISTS (
                SELECT 1 FROM jobs WHERE path_hash = ? AND status != 'failed'
            ) AND EXISTS (
                SELECT 1 FROM jobs WHERE path_hash = ? AND status = 'failed' AND NOT EXISTS (
                    SELECT 1 FROM repair_blocks AS b
                    WHERE b.fingerprint = jobs.fingerprint AND b.revision = jobs.revision
                ) AND NOT EXISTS (
                    -- Only an operator may resolve a repair request that never completed.
                    SELECT 1 FROM repairs AS r WHERE r.fingerprint = jobs.fingerprint
                    AND r.revision = jobs.revision AND r.status = 'sending'
                )
            )
            FROM permits WHERE path_hash = ? AND (
                -- A lapsed re-armed permit still belongs to its path's earlier job.
                claimed = 1 OR expires >= ? OR EXISTS (SELECT 1 FROM jobs WHERE path_hash = ?)
            )
            """,
            (now, key, now, key, key, key, now, key),
        ).fetchone(),
    )
    if row is None:
        return None
    return "replay" if row[0] else "repair" if row[1] else "used"


def fits(conn: sqlite3.Connection, now: float, limits: Limits, samples: int) -> bool:
    """Check daily and monthly limits, counting primary audio, billed repair slices and language checks."""
    today = datetime.fromtimestamp(now, UTC).date()
    month = today.replace(day=1).isoformat()
    return (
        conn.execute(
            """
            SELECT 1 WHERE (
                SELECT COALESCE(SUM(samples) FILTER (WHERE day = ?), 0) + ? <= ?
                   AND COALESCE(SUM(samples), 0) + ? <= ?
                FROM (
                    SELECT day, samples FROM automatic_usage WHERE day >= ?
                    UNION ALL
                    SELECT day, end_sample - first_sample FROM repairs
                    WHERE status != 'unsent' AND day >= ?
                    UNION ALL
                    SELECT day, samples FROM detections
                    WHERE metered = 1 AND status != 'unsent' AND day >= ?
                )
            )
            """,
            (
                today.isoformat(),
                samples,
                limits.daily_seconds * _SAMPLE_RATE,
                samples,
                limits.monthly_seconds * _SAMPLE_RATE,
                month,
                month,
                month,
            ),
        ).fetchone()
        is not None
    )


def replayable(conn: sqlite3.Connection, key: str, now: float) -> bool:
    """Whether the path's permit was spent on a transcript the cache can serve again."""
    return _state(conn, key, now) == "replay"


def eligible(conn: sqlite3.Connection, key: str, limits: Limits, now: float) -> bool:
    """Check for a known replay, or room for the shortest valid PCM upload (0.1s)."""
    state = _state(conn, key, now)
    if state == "replay":
        return True
    return state != "used" and fits(conn, now, limits, _SAMPLE_RATE // 10)


def authorize(conn: sqlite3.Connection, key: str, now: float) -> bool:
    """Reserve one callback for a new job, a cache replay or a repair-only retry."""
    _ = conn.execute("DELETE FROM automatic_grants WHERE expires <= ?", (now,))
    if _state(conn, key, now) == "used":
        return False
    _ = conn.execute(
        """
        DELETE FROM permits WHERE path_hash = ? AND claimed = 0 AND expires < ?
          AND NOT EXISTS (SELECT 1 FROM jobs WHERE path_hash = ?)
        """,
        (key, now, key),
    )
    grant = conn.execute(
        """
        INSERT INTO automatic_grants (path_hash, expires) VALUES (?, ?)
        ON CONFLICT(path_hash) DO NOTHING
        """,
        (key, now + _GRANT_SECONDS),
    )
    return bool(grant.rowcount)


def revoke(conn: sqlite3.Connection, key: str) -> None:
    _ = conn.execute("DELETE FROM automatic_grants WHERE path_hash = ?", (key,))


def refund(conn: sqlite3.Connection, key: str) -> None:
    """Only for confirmed non-submission or operator-confirmed release."""
    _ = conn.execute("DELETE FROM automatic_usage WHERE path_hash = ?", (key,))


def consume(
    conn: sqlite3.Connection, key: str, duration: float, limits: Limits, now: float
) -> bool:
    """Spend one grant on a cache miss. A denied callback must be authorized again."""
    grant = conn.execute(
        "DELETE FROM automatic_grants WHERE path_hash = ? AND expires > ?", (key, now)
    )
    if not grant.rowcount:
        return False
    if not 0 < duration <= limits.max_seconds:
        logger.warning("Automatic transcription declined · exceeds per-file duration limit")
        return False

    # Count exact PCM samples so repeated fractional durations cannot drift at a quota boundary.
    samples = round(duration * _SAMPLE_RATE)
    today = datetime.fromtimestamp(now, UTC).date()
    # The grant deletion above holds the write lock until the caller commits.
    if not fits(conn, now, limits, samples):
        logger.warning("Automatic transcription declined · budget exceeded")
        return False
    permit = conn.execute(
        """
        INSERT INTO permits (path_hash, expires, max_seconds, claimed) VALUES (?, ?, ?, 1)
        ON CONFLICT(path_hash) DO NOTHING
        """,
        (key, now, duration),
    )
    if not permit.rowcount:
        logger.warning("Automatic transcription declined · path already reserved")
        return False
    _ = conn.execute(
        "INSERT INTO automatic_usage (path_hash, day, samples) VALUES (?, ?, ?)",
        (key, today.isoformat(), samples),
    )
    return True

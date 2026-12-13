"""Serialize uploads and atomically claim, settle or clear paid work."""

import fcntl
import math
import sqlite3
import time
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.profiles import DEFAULT_LEGACY_PROFILE, Profile
from bazarr_scribe_adapter.storage import budget

if TYPE_CHECKING:
    from collections.abc import Generator

MAX_SECONDS = 3 * 60 * 60


@contextmanager
def exclusive_job() -> Generator[bool]:
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (settings.STATE_DIR / "job.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def connect() -> sqlite3.Connection:
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.STATE_DIR / "scribe.sqlite3")
    with conn:
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS permits (
                path_hash TEXT PRIMARY KEY, expires REAL NOT NULL,
                max_seconds REAL NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
            )
        """)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                fingerprint TEXT NOT NULL, revision TEXT NOT NULL,
                status TEXT NOT NULL, srt TEXT,
                path_hash TEXT NOT NULL, duration REAL NOT NULL,
                PRIMARY KEY (fingerprint, revision)
            )
        """)
        budget.initialize(conn)
    return conn


def arm(path: str, max_seconds: float, profile: Profile = DEFAULT_LEGACY_PROFILE) -> None:
    if (
        not path.startswith("/")
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= MAX_SECONDS
    ):
        raise ValueError(
            "requires an absolute video path and positive duration within the three-hour limit"
        )
    with closing(connect()) as conn, conn:
        permit = conn.execute(
            """
            INSERT INTO permits (path_hash, expires, max_seconds) VALUES (?, ?, ?)
            ON CONFLICT(path_hash) DO UPDATE SET
                expires = excluded.expires, max_seconds = excluded.max_seconds
            WHERE permits.claimed = 0
            """,
            (profile.permit_key(path), time.time() + 86400, max_seconds),
        )
        if not permit.rowcount:
            raise ValueError("permit already used")
        budget.revoke(conn, profile.permit_key(path))


def claim(
    conn: sqlite3.Connection,
    fingerprint: str,
    video_file: str,
    duration: float,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> tuple[int, str | None]:
    permit_key = profile.permit_key(video_file)
    with conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        # Connections use SQLite's default tuple row factory.
        row = cast(
            "tuple[object, object] | None",
            conn.execute(
                "SELECT status, srt FROM jobs WHERE fingerprint = ? AND revision = ?",
                (fingerprint, profile.revision),
            ).fetchone(),
        )
        if row is not None:
            budget.revoke(conn, permit_key)
            status, srt = row
            if status != "success":
                return 409, None
            if not isinstance(srt, str):
                raise sqlite3.DatabaseError("cached subtitle is missing")
            return 200, srt

        permit = conn.execute(
            "UPDATE permits SET claimed = 1 WHERE path_hash = ? AND expires >= ? AND max_seconds >= ? AND claimed = 0",
            (permit_key, time.time(), duration),
        )
        if not permit.rowcount:
            config = settings.load_settings()
            if (
                config.mode != "automatic"
                or config.limits is None
                or not budget.consume(conn, permit_key, duration, config.limits, time.time())
            ):
                return 403, None
        _ = conn.execute(
            "INSERT INTO jobs VALUES (?, ?, 'claimed', NULL, ?, ?)",
            (fingerprint, profile.revision, permit_key, duration),
        )
        return 202, None


def clear_unbilled(
    conn: sqlite3.Connection, fingerprint: str, profile: Profile, video_file: str
) -> None:
    """Drop the claim and refund duration in the caller's transaction."""
    key = profile.permit_key(video_file)
    _ = conn.execute(
        "DELETE FROM jobs WHERE fingerprint = ? AND revision = ?",
        (fingerprint, profile.revision),
    )
    _ = conn.execute("DELETE FROM permits WHERE path_hash = ?", (key,))
    budget.refund(conn, key)


def settle(conn: sqlite3.Connection, fingerprint: str, profile: Profile, srt: str | None) -> None:
    with conn:
        _ = conn.execute(
            "UPDATE jobs SET status = ?, srt = ? WHERE fingerprint = ? AND revision = ?",
            ("success" if srt is not None else "failed", srt, fingerprint, profile.revision),
        )

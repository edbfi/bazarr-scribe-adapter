"""Serialize uploads and atomically claim, settle or clear paid work."""

import fcntl
import math
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.profiles import DEFAULT_LEGACY_PROFILE, Profile
from bazarr_scribe_adapter.storage import budget, detections, repairs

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
        repairs.initialize(conn)
        detections.initialize(conn)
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
    key = profile.permit_key(path)
    with exclusive_job() as idle, closing(connect()) as conn, conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        if idle:
            # With no transcription running, a claimed job was interrupted by a crash.
            # Block it so only this explicit re-arm can retry its repair.
            rows = cast(
                "list[tuple[str]]",
                conn.execute(
                    "UPDATE jobs SET status = 'failed' WHERE path_hash = ? AND revision = ? AND status = 'claimed' AND srt IS NULL RETURNING fingerprint",
                    (key, profile.revision),
                ).fetchall(),
            )
            for (fingerprint,) in rows:
                repairs.block(conn, fingerprint, profile, "interrupted")
            # A repair of a delivered subtitle kept it. Serve it again and keep the mark.
            rows = cast(
                "list[tuple[str]]",
                conn.execute(
                    "SELECT fingerprint FROM jobs WHERE path_hash = ? AND revision = ? AND status = 'claimed' AND srt IS NOT NULL",
                    (key, profile.revision),
                ).fetchall(),
            )
            for (fingerprint,) in rows:
                restore(conn, fingerprint, profile)
        permit = conn.execute(
            """
            INSERT INTO permits (path_hash, expires, max_seconds) VALUES (?, ?, ?)
            ON CONFLICT(path_hash) DO UPDATE SET
                expires = excluded.expires, max_seconds = excluded.max_seconds, claimed = 0
            WHERE permits.claimed = 0 OR (
                -- Re-arming a rejected path authorizes a repair-only retry of saved audio.
                NOT EXISTS (
                    SELECT 1 FROM jobs WHERE path_hash = excluded.path_hash AND status != 'failed'
                )
                AND EXISTS (
                    SELECT 1 FROM jobs WHERE path_hash = excluded.path_hash AND status = 'failed'
                )
            ) OR EXISTS (
                -- So does re-arming a delivered job that a recheck marked for repair.
                SELECT 1 FROM jobs JOIN repair_blocks AS b
                  ON b.fingerprint = jobs.fingerprint AND b.revision = jobs.revision
                WHERE jobs.path_hash = excluded.path_hash AND jobs.status = 'success'
                  AND b.reason = 'recheck'
            )
            """,
            (key, time.time() + 86400, max_seconds),
        )
        if not permit.rowcount:
            raise ValueError("permit already used")
        budget.revoke(conn, key)
        # The permit, not the automatic budget, pays for the path's next check.
        detections.revoke(conn, path)
        _ = detections.unwant(conn, path, time.time())


@dataclass(frozen=True)
class Claim:
    status: int
    srt: str | None = None
    repair: bool = False
    # Automatic grants are metered by the daily and monthly limits. Operator permits are not.
    metered: bool = False
    # A repair of a delivered subtitle, which stays cached if the repair fails.
    recheck: bool = False


def claim(
    conn: sqlite3.Connection,
    fingerprint: str,
    video_file: str,
    duration: float,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> Claim:
    """Return a cached subtitle, a fresh or repair-only claim (202), or a refusal."""
    permit_key = profile.permit_key(video_file)
    with conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        # Connections use SQLite's default tuple row factory.
        row = cast(
            "tuple[object, object, object] | None",
            conn.execute(
                "SELECT status, srt, path_hash FROM jobs WHERE fingerprint = ? AND revision = ?",
                (fingerprint, profile.revision),
            ).fetchone(),
        )
        if row is not None:
            status, srt, job_path = row
            if status == "claimed" and srt is not None:
                # Only a recheck retry keeps its subtitle while claimed. The gateway holds the
                # job lock, so this one was interrupted: serve it again, still marked.
                restore(conn, fingerprint, profile)
                status = "success"
            # Only the path that paid for the rejected transcript may authorize its repair.
            funding = None
            marked = (
                status == "success"
                and job_path == permit_key
                and repairs.marked(conn, fingerprint, profile)
                # Keep the mark and serve the cache while the saved primary is unavailable.
                and _primary_available(profile, fingerprint)
            )
            if (status == "failed" or marked) and job_path == permit_key:
                funding = repairs.authorize(
                    conn,
                    fingerprint,
                    profile,
                    permit_key,
                    duration,
                    time.time(),
                    # The worker's grant is for the path's current audio only.
                    automatic=not detections.changed(conn, video_file, fingerprint),
                )
            if funding is not None:
                _ = conn.execute(
                    "UPDATE jobs SET status = 'claimed' WHERE fingerprint = ? AND revision = ?",
                    (fingerprint, profile.revision),
                )
                return Claim(202, repair=True, metered=funding == "grant", recheck=marked)
            budget.revoke(conn, permit_key)
            if status != "success":
                return Claim(409)
            if not isinstance(srt, str):
                raise sqlite3.DatabaseError("cached subtitle is missing")
            return Claim(200, srt)

        # A permit re-armed for a rejected or marked job pays for repairs of that audio only.
        permit = conn.execute(
            """
            UPDATE permits SET claimed = 1
            WHERE path_hash = ? AND expires >= ? AND max_seconds >= ? AND claimed = 0
              AND NOT EXISTS (SELECT 1 FROM jobs WHERE path_hash = ? AND status = 'failed')
              AND NOT EXISTS (
                SELECT 1 FROM jobs JOIN repair_blocks AS b
                  ON b.fingerprint = jobs.fingerprint AND b.revision = jobs.revision
                WHERE jobs.path_hash = ? AND b.reason = 'recheck'
              )
            """,
            (permit_key, time.time(), duration, permit_key, permit_key),
        )
        if not permit.rowcount:
            config = settings.load_settings()
            if config.mode != "automatic" or config.limits is None:
                return Claim(403)
            if detections.changed(conn, video_file, fingerprint):
                # Bazarr has since sent other audio for the path. The worker chose this
                # transcription for audio no longer current, so its grant goes too.
                budget.revoke(conn, permit_key)
                return Claim(403)
            if not budget.consume(conn, permit_key, duration, config.limits, time.time()):
                return Claim(403)
        _ = conn.execute(
            "INSERT INTO jobs VALUES (?, ?, 'claimed', NULL, ?, ?)",
            (fingerprint, profile.revision, permit_key, duration),
        )
        return Claim(202, metered=not permit.rowcount)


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
    _ = conn.execute(
        "DELETE FROM repair_blocks WHERE fingerprint = ? AND revision = ?",
        (fingerprint, profile.revision),
    )
    budget.refund(conn, key)


def _primary_available(profile: Profile, fingerprint: str) -> bool:
    try:
        return repairs.primary_response(profile, fingerprint) is not None
    except OSError:
        return False


def restore(conn: sqlite3.Connection, fingerprint: str, profile: Profile) -> None:
    """Serve a rechecked job's cached subtitle again, still marked, in the caller's transaction."""
    _ = conn.execute(
        "UPDATE jobs SET status = 'success' WHERE fingerprint = ? AND revision = ?",
        (fingerprint, profile.revision),
    )
    repairs.block(conn, fingerprint, profile, "recheck")


def delivered(conn: sqlite3.Connection, fingerprint: str, profile: Profile) -> bool:
    """Whether a subtitle of this audio in this profile is cached.

    As for a replay, a claimed job that keeps its subtitle is an interrupted recheck retry.
    """
    return (
        conn.execute(
            """
            SELECT 1 FROM jobs WHERE fingerprint = ? AND revision = ?
              AND (status = 'success' OR (status = 'claimed' AND srt IS NOT NULL))
            """,
            (fingerprint, profile.revision),
        ).fetchone()
        is not None
    )


def keep_delivered(conn: sqlite3.Connection, fingerprint: str, profile: Profile) -> None:
    """Serve the cached subtitle again after a failed repair, still marked for repair."""
    with conn:
        restore(conn, fingerprint, profile)


def settle(conn: sqlite3.Connection, fingerprint: str, profile: Profile, srt: str | None) -> None:
    with conn:
        _ = conn.execute(
            "UPDATE jobs SET status = ?, srt = ? WHERE fingerprint = ? AND revision = ?",
            ("success" if srt is not None else "failed", srt, fingerprint, profile.revision),
        )

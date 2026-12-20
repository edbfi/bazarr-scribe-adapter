"""Paid language checks, cached by PCM fingerprint, and what may fund them.

- A confident answer is reused for the same audio forever, so restarts and Bazarr's
  repeated uploads never pay twice.
- An unused operator permit for the path, in any enabled language, funds one check.
  Re-arming the path funds another. The permit stays available for the transcription.
- In automatic mode the worker grants one path at a time. The check consumes the grant
  and its excerpts count against the daily and monthly limits.
- In automatic mode the worker also marks untagged audio whose language could lead to a
  transcription or translation. Once grace has under 12 hours left, Bazarr's next upload
  of a marked path is checked at once. Bazarr remembers an empty answer for up to 12
  hours, so the answer it holds when grace ends is the real one. Once grace has ended the
  mark acts as a grant.
- One check sends at most ``MAX_ATTEMPTS`` excerpts. Each is recorded before it is sent.
- Each path maps to the audio Bazarr last uploaded for it. The worker reads answers through
  that mapping, so a rename keeps its answer and a replaced file is checked again.
"""

import fcntl
import hashlib
import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.scribe import pcm
from bazarr_scribe_adapter.scribe.detect import Detection
from bazarr_scribe_adapter.scribe.speech import FIRST_SAMPLES
from bazarr_scribe_adapter.storage import budget

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Generator, Iterable

    from bazarr_scribe_adapter.profiles import Profile

MAX_ATTEMPTS = 2
GRANT_SECONDS = 600
# The worker renews a waiting check's mark, and drops it when the item leaves Wanted.
# A mark the worker no longer tends, as after a switch out of automatic mode, lapses.
WANT_SECONDS = 7 * 86_400
# Bazarr's provider pool renews its providers, and the answers they remember, this often.
PROVIDER_MEMORY_SECONDS = 12 * 3600
logger = logging.getLogger(__name__)


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).date().isoformat()


def initialize(conn: sqlite3.Connection) -> None:
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS detections (
            fingerprint TEXT NOT NULL, sequence INTEGER NOT NULL, path_hash TEXT NOT NULL,
            funding TEXT NOT NULL, metered INTEGER NOT NULL, samples INTEGER NOT NULL,
            day TEXT NOT NULL, status TEXT NOT NULL, language TEXT, probability REAL,
            PRIMARY KEY (fingerprint, sequence)
        )
    """)
    _ = conn.execute("CREATE INDEX IF NOT EXISTS detections_path ON detections(path_hash)")
    _ = conn.execute("CREATE INDEX IF NOT EXISTS detections_day ON detections(day)")
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS path_audio (
            path_hash TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, granted INTEGER NOT NULL,
            generation INTEGER NOT NULL DEFAULT 0
        )
    """)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS detection_grants (
            path_hash TEXT PRIMARY KEY, expires REAL NOT NULL
        )
    """)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS detection_wants (
            path_hash TEXT PRIMARY KEY, expires REAL NOT NULL, ready REAL NOT NULL,
            video TEXT NOT NULL
        )
    """)
    _ = conn.execute("CREATE INDEX IF NOT EXISTS detection_wants_video ON detection_wants(video)")


def path_key(path: str) -> str:
    return hashlib.sha256(b"detect\0" + path.encode("utf-8")).hexdigest()


@contextmanager
def exclusive() -> Generator[None]:
    """Serialize checks so concurrent uploads of the same audio pay once."""
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (settings.STATE_DIR / "detect.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def idle() -> Generator[bool]:
    """Take the check lock only if no check holds it now."""
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (settings.STATE_DIR / "detect.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


@contextmanager
def soon(tries: int = 5, wait: float = 0.1) -> Generator[bool]:
    """Take the check lock if it frees up within a few short waits."""
    settings.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (settings.STATE_DIR / "detect.lock").open("a+b") as lock:
        for attempt in range(tries):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if attempt + 1 < tries:
                    time.sleep(wait)
            else:
                yield True
                return
        yield False


def _answer(conn: sqlite3.Connection, column: str, value: str) -> Detection | None:
    """Return the newest confident answer, else the newest completed one."""
    # Completed rows always carry a language (possibly empty) and a probability.
    rows = cast(
        "list[tuple[str, float]]",
        conn.execute(
            f"""
            SELECT language, probability FROM detections
            WHERE {column} = ? AND status = 'done' ORDER BY rowid DESC
            """,
            (value,),
        ).fetchall(),
    )
    found = [Detection(language, probability) for language, probability in rows]
    return next((d for d in found if d.confident), found[0] if found else None)


def cached(conn: sqlite3.Connection, fingerprint: str) -> Detection | None:
    return _answer(conn, "fingerprint", fingerprint)


def seen(conn: sqlite3.Connection, path: str, fingerprint: str) -> None:
    """Remember the audio Bazarr first sent for this path, such as after a rename.

    The automation queue's ``audio_changed`` handles later, different audio.
    """
    with conn:
        _ = conn.execute(
            """INSERT INTO path_audio (path_hash, fingerprint, granted) VALUES (?, ?, 0)
            ON CONFLICT(path_hash) DO NOTHING""",
            (path_key(path), fingerprint),
        )


def current(conn: sqlite3.Connection, path: str) -> tuple[str, int] | None:
    """Return the audio Bazarr last sent for this path, and how often it changed.

    The count tells audio that came back, as A to B to A, from audio that never left.
    """
    return cast(
        "tuple[str, int] | None",
        conn.execute(
            "SELECT fingerprint, generation FROM path_audio WHERE path_hash = ?",
            (path_key(path),),
        ).fetchone(),
    )


def changed(conn: sqlite3.Connection, path: str, fingerprint: str) -> bool:
    """Whether Bazarr last sent other audio for this path."""
    latest = _latest(conn, path)
    return latest is not None and latest[0] != fingerprint


def record(conn: sqlite3.Connection, path: str, fingerprint: str) -> bool:
    """Map the path to new audio Bazarr sent for it, and say whether it changed.

    The caller owns the transaction.
    """
    done = conn.execute(
        """UPDATE path_audio SET fingerprint = ?, granted = 0, generation = generation + 1
        WHERE path_hash = ? AND fingerprint != ?""",
        (fingerprint, path_key(path), fingerprint),
    )
    return bool(done.rowcount)


def _latest(conn: sqlite3.Connection, path: str) -> tuple[str, int] | None:
    return cast(
        "tuple[str, int] | None",
        conn.execute(
            "SELECT fingerprint, granted FROM path_audio WHERE path_hash = ?", (path_key(path),)
        ).fetchone(),
    )


def for_path(conn: sqlite3.Connection, path: str) -> Detection | None:
    """Return the answer for the audio Bazarr last sent with this path."""
    latest = _latest(conn, path)
    return None if latest is None else cached(conn, latest[0])


def attempted(conn: sqlite3.Connection, path: str) -> bool:
    """Whether the path's current audio has an answer or a check that may have been billed."""
    latest = _latest(conn, path)
    return (
        latest is not None
        and conn.execute(
            "SELECT 1 FROM detections WHERE fingerprint = ? AND status != 'unsent' LIMIT 1",
            (latest[0],),
        ).fetchone()
        is not None
    )


def granted(conn: sqlite3.Connection, path: str) -> bool:
    """Whether a grant, or a mark after grace, funded a check of the path's current audio."""
    latest = _latest(conn, path)
    return latest is not None and bool(latest[1])


def _use_grant(conn: sqlite3.Connection, path: str, now: float) -> bool:
    key = path_key(path)
    grant = conn.execute(
        "DELETE FROM detection_grants WHERE path_hash = ? AND expires > ?", (key, now)
    )
    if grant.rowcount:
        _ = conn.execute("UPDATE path_audio SET granted = 1 WHERE path_hash = ?", (key,))
    return bool(grant.rowcount)


def _use_want(conn: sqlite3.Connection, path: str, now: float) -> bool:
    key = path_key(path)
    mark = cast(
        "tuple[float] | None",
        conn.execute(
            """
            DELETE FROM detection_wants WHERE path_hash = ? AND expires > ? AND ready <= ?
            RETURNING ready
            """,
            # An empty answer Bazarr got before this window is gone by the end of grace.
            (key, now, now + PROVIDER_MEMORY_SECONDS),
        ).fetchone(),
    )
    if mark is not None and mark[0] <= now:
        # Grace has ended, so the check ends it for the transcription as a grant would.
        _ = conn.execute("UPDATE path_audio SET granted = 1 WHERE path_hash = ?", (key,))
    return mark is not None


def _settle_want(conn: sqlite3.Connection, path: str, now: float) -> None:
    """Drop the mark of a path checked some other way. After grace, that ends grace too."""
    ready = unwant(conn, path, now)
    if ready is not None and ready <= now:
        _ = conn.execute("UPDATE path_audio SET granted = 1 WHERE path_hash = ?", (path_key(path),))


def pending(conn: sqlite3.Connection, path: str, now: float) -> bool:
    """Whether a grant or a mark would fund a check of the path now."""
    key = path_key(path)
    return (
        conn.execute(
            """
            SELECT 1 FROM detection_grants WHERE path_hash = ? AND expires > ?
            UNION ALL
            SELECT 1 FROM detection_wants WHERE path_hash = ? AND expires > ? AND ready <= ?
            """,
            (key, now, key, now, now + PROVIDER_MEMORY_SECONDS),
        ).fetchone()
        is not None
    )


def starved(conn: sqlite3.Connection, path: str, now: float) -> bool:
    """Whether a grant or mark would fund a check of the path now but for the budget."""
    return settings.load_settings().mode == "automatic" and pending(conn, path, now)


def answered(conn: sqlite3.Connection, path: str, fingerprint: str, now: float) -> None:
    """Spend a worker grant or mark on an answer the cache already holds.

    Not if other audio was recorded for the path meanwhile: its grant and mark are
    its own.
    """
    with conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        if changed(conn, path, fingerprint):
            return
        _ = _use_grant(conn, path, now)
        _settle_want(conn, path, now)


@dataclass(frozen=True)
class Funding:
    """Names one authorization. Every excerpt it pays for records this name."""

    name: str
    metered: bool


def _spent(conn: sqlite3.Connection, name: str) -> int:
    return cast(
        "tuple[int]",
        conn.execute(
            "SELECT COUNT(*) FROM detections WHERE funding = ? AND status != 'unsent'", (name,)
        ).fetchone(),
    )[0]


def fund(
    conn: sqlite3.Connection,
    fingerprint: str,
    path: str,
    duration: float,
    profiles: Iterable[Profile],
    now: float,
) -> Funding | None:
    """Find an unused authorization for a new check. The caller holds the write lock."""
    for profile in profiles:
        key = profile.permit_key(path)
        # Only a permit that can still pay for a new transcription funds a check, not one
        # re-armed to repair a rejected or rechecked job.
        row = cast(
            "tuple[float] | None",
            conn.execute(
                """
                SELECT expires FROM permits
                WHERE path_hash = ? AND claimed = 0 AND expires >= ? AND max_seconds >= ?
                  AND NOT EXISTS (SELECT 1 FROM jobs WHERE path_hash = ? AND status = 'failed')
                  AND NOT EXISTS (
                    SELECT 1 FROM jobs JOIN repair_blocks AS b
                      ON b.fingerprint = jobs.fingerprint AND b.revision = jobs.revision
                    WHERE jobs.path_hash = ? AND b.reason = 'recheck'
                  )
                """,
                (key, now, duration, key, key),
            ).fetchone(),
        )
        if row is None:
            continue
        # Arming sets a new expiry, so each arm funds its own check.
        name = f"permit:{key}:{row[0]!r}"
        if not _spent(conn, name):
            # The permit pays for the check a worker grant or mark was waiting for.
            _ = _use_grant(conn, path, now)
            _settle_want(conn, path, now)
            return Funding(name, metered=False)
    config = settings.load_settings()
    limits = config.limits
    if config.mode != "automatic" or limits is None:
        return None
    key = path_key(path)
    # New audio recorded for the path meanwhile has its own grant or mark.
    if changed(conn, path, fingerprint) or not pending(conn, path, now):
        return None
    # A grant or mark waits for room in the budget, so a check it cannot pay for does not
    # spend it. The first excerpt is the whole audio when that is shorter. Audio over the
    # per-file limit costs nothing to decline.
    fits = 0 < duration <= limits.max_seconds
    # Audio checked before reuses its earlier answer for free.
    if (
        fits
        and not attempted(conn, path)
        and not budget.fits(
            conn, now, limits, min(FIRST_SAMPLES, round(duration * pcm.SAMPLE_RATE))
        )
    ):
        return None
    if _use_grant(conn, path, now):
        _ = unwant(conn, path, now)
        name = f"grant:{key}:{now!r}"
    elif _use_want(conn, path, now):
        # During grace a mark does not end grace for the transcription.
        name = f"want:{key}:{now!r}"
    else:
        return None
    if not fits:
        logger.warning("Automatic language check declined · exceeds per-file duration limit")
        # A free final row stops the worker from asking Bazarr for this audio again.
        _ = conn.execute(
            """
            INSERT INTO detections
            SELECT ?, COALESCE(MAX(sequence), 0) + 1, ?, ?, 0, 0, ?, 'declined', NULL, NULL
            FROM detections WHERE fingerprint = ?
            """,
            (fingerprint, key, name, _day(now), fingerprint),
        )
        return None
    return Funding(name, metered=True)


def begin(
    conn: sqlite3.Connection,
    fingerprint: str,
    path: str,
    funding: Funding,
    samples: int,
    now: float,
) -> int | None:
    """Record one excerpt before it is sent, or return None if the funding cannot pay."""
    if _spent(conn, funding.name) >= MAX_ATTEMPTS:
        return None
    config = settings.load_settings()
    if funding.metered and (
        config.limits is None or not budget.fits(conn, now, config.limits, samples)
    ):
        return None
    sequence = cast(
        "tuple[int]",
        conn.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM detections WHERE fingerprint = ?",
            (fingerprint,),
        ).fetchone(),
    )[0]
    _ = conn.execute(
        "INSERT INTO detections VALUES (?, ?, ?, ?, ?, ?, ?, 'sending', NULL, NULL)",
        (
            fingerprint,
            sequence,
            path_key(path),
            funding.name,
            int(funding.metered),
            samples,
            _day(now),
        ),
    )
    return sequence


def finish(
    conn: sqlite3.Connection,
    fingerprint: str,
    sequence: int,
    status: str,
    found: Detection | None = None,
) -> None:
    with conn:
        _ = conn.execute(
            """
            UPDATE detections SET status = ?, language = ?, probability = ?
            WHERE fingerprint = ? AND sequence = ?
            """,
            (
                status,
                None if found is None else found.language,
                None if found is None else found.probability,
                fingerprint,
                sequence,
            ),
        )


def active(conn: sqlite3.Connection, now: float) -> bool:
    return (
        conn.execute("SELECT 1 FROM detection_grants WHERE expires > ? LIMIT 1", (now,)).fetchone()
        is not None
    )


def authorize(conn: sqlite3.Connection, path: str, now: float) -> bool:
    """Let the next check for this path spend from the automatic budget."""
    _ = conn.execute("DELETE FROM detection_grants WHERE expires <= ?", (now,))
    grant = conn.execute(
        "INSERT INTO detection_grants VALUES (?, ?) ON CONFLICT(path_hash) DO NOTHING",
        (path_key(path), now + GRANT_SECONDS),
    )
    return bool(grant.rowcount)


def revoke(conn: sqlite3.Connection, path: str) -> None:
    _ = conn.execute("DELETE FROM detection_grants WHERE path_hash = ?", (path_key(path),))


def want(
    conn: sqlite3.Connection, path: str, now: float, ready: float, *, sweep: bool, video: str
) -> None:
    """Let Bazarr's next upload of this path spend from the automatic budget, even in grace.

    ``ready`` is when grace ends for the earliest check waiting on the file. ``video`` is
    the automation queue's digest of the path, so pruning its waiting checks refits or
    drops the mark. ``sweep`` also drops marks that have lapsed.
    """
    if sweep:
        _ = conn.execute("DELETE FROM detection_wants WHERE expires <= ?", (now,))
    # A mark lasts a week past its last renewal or the opening of its funding window, so a
    # long grace keeps it however busy the worker is. Renew it only when half its lifetime
    # is used, so a pass does not rewrite every mark.
    expires = max(now, ready - PROVIDER_MEMORY_SECONDS) + WANT_SECONDS
    _ = conn.execute(
        """
        INSERT INTO detection_wants VALUES (?, ?, ?, ?)
        ON CONFLICT(path_hash) DO UPDATE SET expires = excluded.expires, ready = excluded.ready
        WHERE excluded.expires > expires + ? OR excluded.ready != ready
        """,
        (path_key(path), expires, ready, video, WANT_SECONDS / 2),
    )


def settle_video(conn: sqlite3.Connection, video: str, ready: float | None) -> None:
    """Fit a file's mark to the earliest check still waiting on it, or drop it if none."""
    if ready is None:
        _ = conn.execute("DELETE FROM detection_wants WHERE video = ?", (video,))
    else:
        # A later funding window keeps the mark alive past it, as want would.
        _ = conn.execute(
            "UPDATE detection_wants SET ready = ?, expires = MAX(expires, ?) WHERE video = ?",
            (ready, ready - PROVIDER_MEMORY_SECONDS + WANT_SECONDS, video),
        )


def marked(conn: sqlite3.Connection, path: str) -> bool:
    """Whether the path has a mark, lapsed or not."""
    return (
        conn.execute(
            "SELECT 1 FROM detection_wants WHERE path_hash = ?", (path_key(path),)
        ).fetchone()
        is not None
    )


def unwant(conn: sqlite3.Connection, path: str, now: float) -> float | None:
    """Drop the path's mark and return when its grace ends, if it had not lapsed."""
    mark = cast(
        "tuple[float, float] | None",
        conn.execute(
            "DELETE FROM detection_wants WHERE path_hash = ? RETURNING ready, expires",
            (path_key(path),),
        ).fetchone(),
    )
    return None if mark is None or mark[1] <= now else mark[0]

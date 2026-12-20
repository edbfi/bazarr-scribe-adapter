"""Record paid repair slices and authorize repair-only retries of rejected transcripts.

Repair-only authorization applies when Bazarr sends the same audio again for a failed job:
- A complete saved primary response is required. Without one the job is blocked.
- A manual permit re-armed for the path authorizes a retry and clears any block. Repair
  requests that never saved a response stay billed and are marked lost.
- An automatic grant authorizes a retry only while the job is unblocked and every
  recorded repair request either saved its response or was confirmed unbilled.
- A job is blocked by any failure except an unbilled refusal, such as a spent budget
  or an account cooldown, which a later grant may retry.
- A block on a published job records its source, ``imported`` or ``rerendered``. A recheck
  marks a delivered job as ``recheck``: it keeps serving its cached subtitle, and only a
  permit re-armed for its path pays for a repair-only retry. A failed retry restores it.
- Each retry reuses the saved primary response and every saved slice that matches the
  plan, so it pays only for missing slices.
"""

import os
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.scribe import pcm
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.scribe.provider import pending_review_path
from bazarr_scribe_adapter.scribe.repair import LADDER
from bazarr_scribe_adapter.scribe.spans import TimingFault, repair_allowance
from bazarr_scribe_adapter.storage import budget

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

    from bazarr_scribe_adapter.profiles import Profile
    from bazarr_scribe_adapter.scribe.provider import Params


def initialize(conn: sqlite3.Connection) -> None:
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS repairs (
            fingerprint TEXT NOT NULL, revision TEXT NOT NULL, sequence INTEGER NOT NULL,
            path_hash TEXT NOT NULL, first_sample INTEGER NOT NULL, end_sample INTEGER NOT NULL,
            model_id TEXT NOT NULL, temperature REAL, account TEXT NOT NULL,
            day TEXT NOT NULL, status TEXT NOT NULL,
            PRIMARY KEY (fingerprint, revision, sequence)
        )
    """)
    _ = conn.execute("CREATE INDEX IF NOT EXISTS repairs_day ON repairs(day)")
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS repair_blocks (
            fingerprint TEXT NOT NULL, revision TEXT NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY (fingerprint, revision)
        )
    """)


def private_file(path: Path) -> bool:
    """Return whether ``path`` is a complete response: a 0600 regular file we own."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o600
    )


def complete(path: Path) -> Path | None:
    """Return ``path`` once it durably holds a complete response, finishing any rename.

    The provider sets mode 0600 only after the whole response is fsynced, so a private
    staging file is complete even if the process stopped before it was renamed.
    """
    if not private_file(path):
        if not private_file(pending := pending_review_path(path)):
            return None
        os.replace(pending, path)
    # Sync on every use: an earlier write or rename may have stopped before its sync.
    file = os.open(path, os.O_RDONLY)
    try:
        os.fsync(file)
    finally:
        os.close(file)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return path


def primary_response(profile: Profile, fingerprint: str) -> Path | None:
    return complete(profile.evidence_dir(settings.REVIEW_DIR) / f"{fingerprint}.json")


def repair_path(profile: Profile, fingerprint: str, sequence: int) -> Path:
    return profile.evidence_dir(settings.REVIEW_DIR) / f"{fingerprint}.repair-{sequence}.json"


def block(conn: sqlite3.Connection, fingerprint: str, profile: Profile, reason: str) -> None:
    _ = conn.execute(
        "INSERT OR REPLACE INTO repair_blocks VALUES (?, ?, ?)",
        (fingerprint, profile.revision, reason),
    )


def marked(conn: sqlite3.Connection, fingerprint: str, profile: Profile) -> bool:
    """Whether a recheck marked this delivered job for a repair-only retry."""
    return (
        conn.execute(
            "SELECT 1 FROM repair_blocks WHERE fingerprint = ? AND revision = ? AND reason = 'recheck'",
            (fingerprint, profile.revision),
        ).fetchone()
        is not None
    )


def _unresolved(conn: sqlite3.Connection, fingerprint: str, profile: Profile) -> list[int]:
    """Repair requests that may have been billed but have no complete saved response."""
    rows = cast(
        "list[tuple[int]]",
        conn.execute(
            "SELECT sequence FROM repairs WHERE fingerprint = ? AND revision = ? AND status = 'sending'",
            (fingerprint, profile.revision),
        ).fetchall(),
    )
    return [row[0] for row in rows if complete(repair_path(profile, fingerprint, row[0])) is None]


def authorize(
    conn: sqlite3.Connection,
    fingerprint: str,
    profile: Profile,
    permit_key: str,
    duration: float,
    now: float,
    *,
    automatic: bool = True,
) -> str | None:
    """Spend a fresh authorization on a repair-only retry and name what paid for it.

    The caller holds the write lock. Returns ``"permit"``, ``"grant"`` or None. Without
    ``automatic`` only an operator permit pays.
    """
    if primary_response(profile, fingerprint) is None:
        block(conn, fingerprint, profile, "no saved primary response")
        return None
    permit = conn.execute(
        "UPDATE permits SET claimed = 1 WHERE path_hash = ? AND expires >= ? AND max_seconds >= ? AND claimed = 0",
        (permit_key, now, duration),
    )
    if permit.rowcount:
        # The operator checked provider usage before re-arming. Unresolved requests stay
        # billed but no longer block, and their slices are requested again.
        _ = conn.executemany(
            "UPDATE repairs SET status = 'lost' WHERE fingerprint = ? AND revision = ? AND sequence = ?",
            [(fingerprint, profile.revision, n) for n in _unresolved(conn, fingerprint, profile)],
        )
        _ = conn.execute(
            "DELETE FROM repair_blocks WHERE fingerprint = ? AND revision = ?",
            (fingerprint, profile.revision),
        )
        return "permit"
    blocked = (
        conn.execute(
            "SELECT 1 FROM repair_blocks WHERE fingerprint = ? AND revision = ?",
            (fingerprint, profile.revision),
        ).fetchone()
        is not None
    )
    config = settings.load_settings()
    if (
        not automatic
        or blocked
        or _unresolved(conn, fingerprint, profile)
        or config.mode != "automatic"
        or config.limits is None
    ):
        return None
    grant = conn.execute(
        "DELETE FROM automatic_grants WHERE path_hash = ? AND expires > ?", (permit_key, now)
    )
    return "grant" if grant.rowcount else None


@dataclass(frozen=True)
class Ledger:
    """Per-job repair records. Each write commits before the caller continues."""

    conn: sqlite3.Connection
    fingerprint: str
    profile: Profile
    path_hash: str
    duration: float
    metered: bool = True

    def _rows(self, first: int, end: int, params: Params) -> list[tuple[int, str]]:
        return cast(
            "list[tuple[int, str]]",
            self.conn.execute(
                """
                SELECT sequence, status FROM repairs
                WHERE fingerprint = ? AND revision = ? AND first_sample = ? AND end_sample = ?
                  AND model_id = ? AND temperature IS ? AND status IN ('sending', 'saved')
                ORDER BY sequence
                """,
                (
                    self.fingerprint,
                    self.profile.revision,
                    first,
                    end,
                    params.model_id,
                    params.temperature,
                ),
            ).fetchall(),
        )

    def saved(self, first: int, end: int, params: Params) -> Path | None:
        for sequence, status in self._rows(first, end, params):
            path = repair_path(self.profile, self.fingerprint, sequence)
            if complete(path) is not None:
                # A crash after the response was saved still counts as saved.
                if status != "saved":
                    self.mark(sequence, "saved")
                return path
            raise ScribeError("A paid repair response is missing; check provider usage")
        return None

    def admit_locked(self, samples: int) -> None:
        billed = cast(
            "tuple[int]",
            self.conn.execute(
                "SELECT COALESCE(SUM(end_sample - first_sample), 0) FROM repairs WHERE fingerprint = ? AND revision = ? AND status != 'unsent'",
                (self.fingerprint, self.profile.revision),
            ).fetchone(),
        )[0]
        # Planning keeps the windows within the allowance. Each may climb the whole ladder.
        # Round to whole samples so a slice that ends exactly on the cap is not refused.
        cap = round(repair_allowance(self.duration) * len(LADDER) * pcm.SAMPLE_RATE)
        if billed + samples > cap:
            raise TimingFault("Timing repairs exceed the audio allowance")
        config = settings.load_settings()
        limits = config.limits if self.metered and config.mode == "automatic" else None
        if limits is not None and not budget.fits(self.conn, time.time(), limits, samples):
            raise NotSubmitted("Timing repair declined · budget exceeded")

    def admit(self, samples: int) -> None:
        with self.conn:
            _ = self.conn.execute("BEGIN IMMEDIATE")
            self.admit_locked(samples)

    def recorder(self, first: int, end: int, params: Params) -> Call:
        return Call(self, first, end, params)

    def mark(self, sequence: int, status: str) -> None:
        with self.conn:
            _ = self.conn.execute(
                "UPDATE repairs SET status = ? WHERE fingerprint = ? AND revision = ? AND sequence = ?",
                (status, self.fingerprint, self.profile.revision, sequence),
            )

    def saved_slices(self) -> list[tuple[int, int, Path]]:
        """Saved slices in request order, for an offline re-render."""
        rows = cast(
            "list[tuple[int, int, int]]",
            self.conn.execute(
                "SELECT sequence, first_sample, end_sample FROM repairs WHERE fingerprint = ? AND revision = ? AND status IN ('sending', 'saved') ORDER BY sequence",
                (self.fingerprint, self.profile.revision),
            ).fetchall(),
        )
        slices: list[tuple[int, int, Path]] = []
        for sequence, first, end in rows:
            path = repair_path(self.profile, self.fingerprint, sequence)
            if complete(path) is not None:
                slices.append((first, end, path))
        return slices


@dataclass
class Call:
    ledger: Ledger
    first: int
    end: int
    params: Params
    sequence: int = 0

    def begin(self, account: str) -> Path:
        ledger = self.ledger
        conn = ledger.conn
        with conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            ledger.admit_locked(self.end - self.first)
            self.sequence = cast(
                "tuple[int]",
                conn.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM repairs WHERE fingerprint = ? AND revision = ?",
                    (ledger.fingerprint, ledger.profile.revision),
                ).fetchone(),
            )[0]
            _ = conn.execute(
                "INSERT INTO repairs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sending')",
                (
                    ledger.fingerprint,
                    ledger.profile.revision,
                    self.sequence,
                    ledger.path_hash,
                    self.first,
                    self.end,
                    self.params.model_id,
                    self.params.temperature,
                    account,
                    datetime.now(UTC).date().isoformat(),
                ),
            )
        return repair_path(ledger.profile, ledger.fingerprint, self.sequence)

    def unsent(self) -> None:
        self.ledger.mark(self.sequence, "unsent")

    def saved(self) -> None:
        self.ledger.mark(self.sequence, "saved")

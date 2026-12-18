"""Persistent search scheduling and translation acknowledgements for each Bazarr instance."""

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter.automation.models import Ref

if TYPE_CHECKING:
    import sqlite3

    from bazarr_scribe_adapter.automation.models import Item, Kind


def initialize(db: sqlite3.Connection) -> None:
    _ = db.execute("""
        CREATE TABLE IF NOT EXISTS automation (
            instance TEXT, kind TEXT, media_id INTEGER, series_id INTEGER,
            video TEXT, action TEXT, language TEXT, ready_at REAL, regular_score INTEGER,
            extracting TEXT,
            PRIMARY KEY(instance, kind, media_id, action, language)
        )
    """)


def forget(db: sqlite3.Connection, instance: str, kind: str, media_id: int, language: str) -> None:
    initialize(db)
    with db:
        deleted = db.execute(
            """
            DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
            AND action='translate' AND language=?
        """,
            (instance, kind, media_id, language),
        )
        if not deleted.rowcount:
            raise ValueError("no pending translation")


def _identity(item: Item) -> str:
    return hashlib.sha256(item.path.encode()).hexdigest()


@dataclass(frozen=True)
class Queue:
    db: sqlite3.Connection
    instance: str

    def remember(
        self,
        item: Item,
        action: str,
        language: str,
        ready_at: float,
        *,
        extracting: str | None = None,
    ) -> bool:
        with self.db:
            row = self.db.execute(
                """
                INSERT INTO automation VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(instance,kind,media_id,action,language) DO NOTHING
            """,
                (
                    self.instance,
                    item.ref.kind,
                    item.ref.id,
                    item.ref.series_id,
                    _identity(item),
                    action,
                    language,
                    ready_at,
                    extracting,
                ),
            )
            return bool(row.rowcount)

    def discard(self, ref: Ref, language: str) -> None:
        with self.db:
            _ = self.db.execute(
                """DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
                AND action='source' AND language=?""",
                (self.instance, ref.kind, ref.id, language),
            )

    def pending_extraction(self, ref: Ref) -> bool:
        return (
            self.db.execute(
                """SELECT 1 FROM automation WHERE instance=? AND kind=? AND media_id=?
            AND extracting IS NOT NULL LIMIT 1""",
                (self.instance, ref.kind, ref.id),
            ).fetchone()
            is not None
        )

    def reconcile(self, item: Item) -> list[str]:
        """Drop stale paths and acknowledge only indexed, non-forced subtitles."""
        key = (self.instance, item.ref.kind, item.ref.id)
        indexed: list[str] = []
        with self.db:
            _ = self.db.execute(
                """
                DELETE FROM automation WHERE instance=? AND kind=? AND media_id=? AND video<>?
            """,
                (*key, _identity(item)),
            )
            # Another provider can fill the target before Bazarr finishes
            # extracting the source. Only its external file releases the guard.
            _ = self.db.executemany(
                """
                UPDATE automation SET extracting=NULL
                WHERE instance=? AND kind=? AND media_id=? AND extracting=?
                """,
                ((*key, s.language) for s in item.subtitles if s.path and not s.forced),
            )
            for sub in item.subtitles:
                if sub.forced:
                    continue
                done = self.db.execute(
                    """
                    DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
                    AND language=? AND extracting IS NULL AND (action='source' OR ?=0)
                """,
                    (*key, sub.language, int(sub.language in item.missing)),
                )
                if done.rowcount:
                    indexed.append(sub.language)

        return indexed

    def due(self, ref: Ref, language: str, now: float) -> tuple[int | None] | None:
        """Return the last score tried by Bazarr, or no row until the deadline."""
        # The score is a validated integer, initially NULL before a native search.
        return cast(
            "tuple[int | None] | None",
            self.db.execute(
                """
            SELECT regular_score FROM automation WHERE instance=? AND kind=? AND media_id=?
            AND action='source' AND language=? AND ready_at<=?
            """,
                (self.instance, ref.kind, ref.id, language, now),
            ).fetchone(),
        )

    def defer(self, ref: Ref, language: str, now: float, score: int | None = None) -> None:
        with self.db:
            _ = self.db.execute(
                """
                UPDATE automation SET ready_at=?, regular_score=COALESCE(?,regular_score)
                WHERE instance=? AND kind=? AND media_id=? AND action='source' AND language=?
                """,
                (now + 3600, score, self.instance, ref.kind, ref.id, language),
            )

    def schedule(self, kind: Kind, wanted: list[Ref]) -> set[Ref]:
        """Order Wanted by due date and return pending translations for reconciliation."""
        pending = set[Ref]()
        # Prefer untried and oldest due items. A page of unsupported releases
        # must not consume the entire search allowance on every scan.
        # Queue rows are written by remember() with integer media IDs and a numeric deadline.
        rows = cast(
            "list[tuple[int, int | None, str, float]]",
            self.db.execute(
                """
                SELECT media_id,series_id,action,ready_at FROM automation
                WHERE instance=? AND kind=?
                """,
                (self.instance, kind),
            ).fetchall(),
        )
        due: dict[Ref, float] = {}
        for mid, series, action, ready in rows:
            ref = Ref(kind, mid, series)
            if action == "source":
                due[ref] = ready
            else:
                pending.add(ref)
        with self.db:
            _ = self.db.executemany(
                "DELETE FROM automation WHERE instance=? AND kind=? AND media_id=? AND action='source'",
                ((self.instance, kind, ref.id) for ref in due.keys() - set(wanted)),
            )
        wanted.sort(key=lambda ref: due.get(ref, 0))

        return pending

    def overdue(self, kind: Kind, now: float) -> list[tuple[int, str]]:
        """Report stuck translations at most once per day."""
        with self.db:
            # RETURNING selects only the integer media ID and language from remember().
            return cast(
                "list[tuple[int, str]]",
                self.db.execute(
                    """
                    UPDATE automation SET ready_at=? WHERE instance=? AND kind=?
                    AND action='translate' AND ready_at<=? RETURNING media_id, language
                """,
                    (now + 86400, self.instance, kind, now),
                ).fetchall(),
            )

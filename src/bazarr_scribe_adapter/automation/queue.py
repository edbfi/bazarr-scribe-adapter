"""Persistent source search scheduling for each Bazarr instance."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter.automation.models import UNKNOWN_AUDIO, Ref, digest
from bazarr_scribe_adapter.storage import detections

if TYPE_CHECKING:
    import sqlite3

    from bazarr_scribe_adapter.automation.models import Item, Kind


def initialize(db: sqlite3.Connection) -> None:
    _ = db.execute("""
        CREATE TABLE IF NOT EXISTS automation (
            instance TEXT, kind TEXT, media_id INTEGER, series_id INTEGER,
            video TEXT, action TEXT, language TEXT, ready_at REAL, regular_score INTEGER,
            PRIMARY KEY(instance, kind, media_id, action, language)
        )
    """)
    _ = db.execute(
        "CREATE INDEX IF NOT EXISTS automation_video ON automation(video, action, language)"
    )


def _identity(item: Item) -> str:
    return digest(item.path)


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
    ) -> bool:
        with self.db:
            row = self.db.execute(
                """
                INSERT INTO automation
                (instance, kind, media_id, series_id, video, action, language, ready_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
            return bool(row.rowcount)

    def forget_check(self, item: Item) -> None:
        """Drop an item's waiting language check and fit its file's mark to those left."""
        with self.db:
            _ = self.db.execute(
                """DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
                AND action='source' AND language=?""",
                (self.instance, item.ref.kind, item.ref.id, UNKNOWN_AUDIO),
            )
            self._settle_marks({_identity(item)})

    def reconcile(self, item: Item) -> list[str]:
        """Drop stale paths and return source languages Bazarr has since indexed."""
        key = (self.instance, item.ref.kind, item.ref.id)
        indexed: list[str] = []
        with self.db:
            stale = cast(
                "list[tuple[str, str]]",
                self.db.execute(
                    """DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
                    AND video<>? RETURNING video, language""",
                    (*key, _identity(item)),
                ).fetchall(),
            )
            # Another file may take over the old path. Its language check no longer waits.
            self._settle_marks({video for video, language in stale if language == UNKNOWN_AUDIO})
            for language in sorted({sub.language for sub in item.subtitles if not sub.forced}):
                done = self.db.execute(
                    """DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
                    AND action='source' AND language=?""",
                    (*key, language),
                )
                if done.rowcount:
                    indexed.append(language)
        return indexed

    def start(self, item: Item, language: str, ready_at: float) -> bool:
        """Remember a search and return whether it starts a new grace for its file.

        Another item of the same file, as another episode of a multi-episode file, may
        already wait on one. Its earlier grace then still holds.
        """
        return self.remember(item, "source", language, ready_at) and not self.shared(item, language)

    def shared(self, item: Item, language: str) -> bool:
        """Whether another item waits on a search in this language for the same file."""
        return (
            self.db.execute(
                """
                SELECT 1 FROM automation WHERE video=? AND action='source' AND language=?
                AND NOT (instance=? AND kind=? AND media_id=?) LIMIT 1
                """,
                (_identity(item), language, self.instance, item.ref.kind, item.ref.id),
            ).fetchone()
            is not None
        )

    def _settle_marks(self, videos: set[str]) -> None:
        """Fit the marks of files whose checks were pruned to the checks still waiting.

        Another episode of the same file may still wait. Its mark then takes the earliest
        grace among those still waiting, not that of the episode that left.
        """
        for video in videos:
            row = cast(
                "tuple[float | None]",
                self.db.execute(
                    """SELECT MIN(ready_at) FROM automation
                    WHERE video=? AND action='source' AND language=?""",
                    (video, UNKNOWN_AUDIO),
                ).fetchone(),
            )
            detections.settle_video(self.db, video, row[0])

    def ready(self, ref: Ref, language: str) -> float | None:
        """Return when a search may next run, if one is waiting."""
        row = cast(
            "tuple[float] | None",
            self.db.execute(
                """SELECT ready_at FROM automation WHERE instance=? AND kind=? AND media_id=?
                AND action='source' AND language=?""",
                (self.instance, ref.kind, ref.id, language),
            ).fetchone(),
        )
        return None if row is None else row[0]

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

    def defer(
        self, ref: Ref, language: str, now: float, score: int | None = None, delay: float = 3600
    ) -> None:
        with self.db:
            _ = self.db.execute(
                """
                UPDATE automation SET ready_at=?, regular_score=COALESCE(?,regular_score)
                WHERE instance=? AND kind=? AND media_id=? AND action='source' AND language=?
                """,
                (now + delay, score, self.instance, ref.kind, ref.id, language),
            )

    def schedule(self, kind: Kind, wanted: list[Ref]) -> None:
        """Order Wanted by due date and forget searches for items that left it."""
        # Prefer untried and oldest due items. A page of unsupported releases
        # must not consume the entire search allowance on every scan.
        # Queue rows are written by remember() with integer media IDs and a numeric deadline.
        rows = cast(
            "list[tuple[int, int | None, float, str, str]]",
            self.db.execute(
                """
                SELECT media_id,series_id,ready_at,video,language FROM automation
                WHERE instance=? AND kind=? AND action='source'
                """,
                (self.instance, kind),
            ).fetchall(),
        )
        due = {Ref(kind, mid, series): ready for mid, series, ready, _, _ in rows}
        gone = due.keys() - set(wanted)
        with self.db:
            _ = self.db.executemany(
                "DELETE FROM automation WHERE instance=? AND kind=? AND media_id=? AND action='source'",
                ((self.instance, kind, ref.id) for ref in gone),
            )
            # Bazarr may still upload an item that left Wanted. Its language check no longer
            # waits.
            self._settle_marks(
                {
                    video
                    for mid, series, _, video, language in rows
                    if Ref(kind, mid, series) in gone and language == UNKNOWN_AUDIO
                }
            )
        wanted.sort(key=lambda ref: due.get(ref, 0))

"""Persistent source search scheduling for each Bazarr instance."""

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.automation.models import UNKNOWN_AUDIO, Ref, digest
from bazarr_scribe_adapter.profiles import configured_languages, profile_for
from bazarr_scribe_adapter.storage import budget, detections

if TYPE_CHECKING:
    import sqlite3

    from bazarr_scribe_adapter.automation.models import Item, Kind

logger = logging.getLogger(__name__)


def initialize(db: sqlite3.Connection) -> None:
    _ = db.execute("""
        CREATE TABLE IF NOT EXISTS automation (
            instance TEXT, kind TEXT, media_id INTEGER, series_id INTEGER,
            video TEXT, action TEXT, language TEXT, ready_at REAL, regular_score INTEGER,
            grace_at REAL,
            PRIMARY KEY(instance, kind, media_id, action, language)
        )
    """)
    _ = db.execute(
        "CREATE INDEX IF NOT EXISTS automation_video ON automation(video, action, language)"
    )


def _identity(item: Item) -> str:
    return digest(item.path)


def audio_changed(db: sqlite3.Connection, path: str, fingerprint: str) -> None:
    """Give new audio at a path its own grace, however the adapter first saw it.

    In one transaction it maps the path to the new audio, so the change is handled
    once, revokes the worker's grants made for the old audio, and restarts the file's
    waiting searches.
    """
    config = settings.load_settings()
    initialize(db)
    with db:
        # Another upload of the same new audio may have handled it already.
        if not detections.record(db, path, fingerprint):
            return
        # The worker chose its grants and searches for the old audio.
        revoke_transcriptions(db, path)
        detections.revoke(db, path)
        if config.mode == "automatic":
            logger.info("New audio for a checked path · its grace restarts")
        # In any mode, so a switch back to automatic mode finds no old audio's deadline.
        _restart(db, path, time.time() + config.grace_seconds)


def revoke_transcriptions(db: sqlite3.Connection, path: str) -> None:
    """Revoke the worker's transcription grants for a path. The caller owns the transaction."""
    # A grant may predate a change to the captions default, so revoke under both.
    for key in {
        profile_for(language, captions).permit_key(path)
        for language in configured_languages()
        for captions in (False, True)
    }:
        budget.revoke(db, key)


def _restart(db: sqlite3.Connection, path: str, ready_at: float) -> None:
    # Transcription searches were chosen for the old audio, which may have been another
    # language, so they go. Bazarr only uploads untagged audio for a language check, so
    # their items wait on a check of the new audio instead.
    video = digest(path)
    _ = db.execute(
        """
        INSERT INTO automation
        (instance, kind, media_id, series_id, video, action, language, ready_at, grace_at)
        SELECT DISTINCT instance, kind, media_id, series_id, video, 'source', ?1, ?2, ?2
        FROM automation WHERE video=?3 AND action='source' AND language<>?1
        ON CONFLICT(instance,kind,media_id,action,language) DO NOTHING
        """,
        (UNKNOWN_AUDIO, ready_at, video),
    )
    _ = db.execute(
        "DELETE FROM automation WHERE video=? AND action='source' AND language<>?",
        (video, UNKNOWN_AUDIO),
    )
    _ = db.execute(
        """UPDATE automation SET ready_at=?1, grace_at=?1
        WHERE video=?2 AND action='source' AND language=?3""",
        (ready_at, video, UNKNOWN_AUDIO),
    )
    grace = _file_grace(db, video)
    if grace is None:
        detections.settle_video(db, video, None)
    else:
        # A check of the old audio may have spent the mark. The new audio gets its own.
        detections.want(db, path, time.time(), grace, sweep=False, video=video)


def _file_grace(db: sqlite3.Connection, video: str) -> float | None:
    row = cast(
        "tuple[float | None]",
        db.execute(
            """SELECT MIN(grace_at) FROM automation
            WHERE video=? AND action='source' AND language=?""",
            (video, UNKNOWN_AUDIO),
        ).fetchone(),
    )
    return row[0]


# Below the 0 that untried items sort at, and due at any time.
PROMOTED = -1.0


def promote_file(db: sqlite3.Connection, path: str, now: float) -> None:
    """Put the language checks waiting on a file first, once its language is known.

    Only checks whose grace has ended, so new audio at the path waits for grace.
    """
    initialize(db)
    with db:
        _ = db.execute(
            """UPDATE automation SET ready_at=?
            WHERE video=? AND action='source' AND language=? AND grace_at<=?""",
            (PROMOTED, digest(path), UNKNOWN_AUDIO, now),
        )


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
        """Remember a search that may run from ``ready_at``, when its grace also ends."""
        with self.db:
            return self._insert(item, action, language, ready_at)

    def _insert(self, item: Item, action: str, language: str, ready_at: float) -> bool:
        row = self.db.execute(
            """
            INSERT INTO automation
            (instance, kind, media_id, series_id, video, action, language, ready_at, grace_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?8)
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

    def start_check(self, item: Item, ready_at: float) -> bool:
        """Queue an item's language check, whose grace ends at ``ready_at``, if it has none.

        A new check drops the item's transcription searches and grants, chosen without
        one, as for a tagged file replaced by an untagged one. Both in one transaction,
        so a check cannot outlive them half made. The path's language check grant stays,
        since another episode of the file may still be using it.
        """
        with self.db:
            if not self._insert(item, "source", UNKNOWN_AUDIO, ready_at):
                return False
            done = self.db.execute(
                """DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
                AND action='source' AND language<>?""",
                (self.instance, item.ref.kind, item.ref.id, UNKNOWN_AUDIO),
            )
            if done.rowcount:
                revoke_transcriptions(self.db, item.path)
            return True

    def forget_check(self, item: Item, grace: float | None = None) -> None:
        """Drop an item's waiting language check and fit its file's mark to those left.

        With ``grace``, only a check whose grace is still that one. New audio may have
        restarted it since.
        """
        with self.db:
            done = self.db.execute(
                """DELETE FROM automation WHERE instance=?1 AND kind=?2 AND media_id=?3
                AND action='source' AND language=?4 AND (?5 IS NULL OR grace_at=?5)""",
                (self.instance, item.ref.kind, item.ref.id, UNKNOWN_AUDIO, grace),
            )
            if grace is None or done.rowcount:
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

    def file_grace(self, item: Item) -> float | None:
        """Return the earliest grace among the language checks waiting on the item's file.

        Another episode of a multi-episode file may wait on the same file.
        """
        return _file_grace(self.db, _identity(item))

    def _settle_marks(self, videos: set[str]) -> None:
        """Fit the marks of files whose checks were pruned to the checks still waiting."""
        for video in videos:
            detections.settle_video(self.db, video, _file_grace(self.db, video))

    def grace(self, ref: Ref, language: str) -> float | None:
        """Return when a waiting search's grace ends. Retries do not move it."""
        row = cast(
            "tuple[float] | None",
            self.db.execute(
                """SELECT grace_at FROM automation WHERE instance=? AND kind=? AND media_id=?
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

    def defer(self, ref: Ref, language: str, now: float, score: int | None = None) -> None:
        with self.db:
            self.postpone(ref, language, now, score)

    def postpone(self, ref: Ref, language: str, now: float, score: int | None = None) -> None:
        """Defer a search an hour. The caller owns the transaction."""
        _ = self.db.execute(
            """
            UPDATE automation SET ready_at=?, regular_score=COALESCE(?,regular_score)
            WHERE instance=? AND kind=? AND media_id=? AND action='source' AND language=?
            """,
            (now + 3600, score, self.instance, ref.kind, ref.id, language),
        )

    def schedule(self, kind: Kind, wanted: list[Ref]) -> None:
        """Order Wanted by due date and forget searches for items that left it."""
        # Prefer untried and oldest due items. A page of unsupported releases
        # must not consume the entire search allowance on every scan.
        # Queue rows are written by remember() with integer media IDs and a numeric deadline.
        rows = cast(
            "list[tuple[int, int | None, float]]",
            self.db.execute(
                """
                SELECT media_id,series_id,ready_at FROM automation
                WHERE instance=? AND kind=? AND action='source'
                """,
                (self.instance, kind),
            ).fetchall(),
        )
        # A promoted language check puts its item first, ahead of untried items too,
        # whatever its other searches.
        due: dict[Ref, float] = {}
        for mid, series, ready in rows:
            ref = Ref(kind, mid, series)
            if due.get(ref, 0) >= 0:
                due[ref] = ready
        gone = due.keys() - set(wanted)
        with self.db:
            # Bazarr may still upload an item that left Wanted. Its language check no longer
            # waits. Refit from the rows deleted, which new audio may have changed since.
            checks: set[str] = set()
            for ref in gone:
                deleted = cast(
                    "list[tuple[str, str]]",
                    self.db.execute(
                        """DELETE FROM automation WHERE instance=? AND kind=? AND media_id=?
                        AND action='source' RETURNING video, language""",
                        (self.instance, kind, ref.id),
                    ).fetchall(),
                )
                checks |= {video for video, language in deleted if language == UNKNOWN_AUDIO}
            self._settle_marks(checks)
        wanted.sort(key=lambda ref: due.get(ref, 0))

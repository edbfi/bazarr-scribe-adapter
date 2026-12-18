"""Track each requested translation until Bazarr indexes it, and retry what fails.

Bazarr acknowledges a translation before it runs and keeps its job queue in memory.
Lingarr translates synchronously inside that job and records the outcome. The worker
reads both through their APIs and persists one row per target here, so a restart of
any of the three services leaves nothing stuck.
"""

import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, cast

from bazarr_scribe_adapter.automation import backoff
from bazarr_scribe_adapter.automation.models import Ref, digest

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable, Sequence

    from bazarr_scribe_adapter.automation.lingarr import Request
    from bazarr_scribe_adapter.automation.models import Item, Kind, Subtitle

logger = logging.getLogger(__name__)

type State = Literal["queued", "running", "translated", "retry", "failed"]
SERVICES_FAILED = "all Lingarr services failed"
UNREACHABLE = "lost while Lingarr was unreachable"
LOST = "lost before reaching Lingarr"
THROTTLED = "Bazarr asked to wait"
# Outcomes that are not the subtitle's fault. While the breaker is open, such a target
# waits its turn as a probe behind any other. All but THROTTLED also feed the breaker,
# and recovery releases them.
BACKEND = (SERVICES_FAILED, UNREACHABLE, LOST, THROTTLED)
UNINDEXED = "translated but not indexed by Bazarr"
ACTIVE = ("Pending", "InProgress")
# Bazarr renames a running embedded translation while it extracts, so its pair is unknown.
ANY_PAIR = ("*", "*")
# Requested from Bazarr and not yet finished in Lingarr.
IN_FLIGHT: tuple[State, ...] = ("queued", "running")
# Give up on an item after this many failures of its own. Library-wide failures, such as
# a translation backend outage, pause every item through the breaker instead. Once it is
# open they cost no attempt, and they never stop an item, so no outage can leave a target
# with nothing to retry it, or the breaker with nothing to probe.
MAX_ATTEMPTS = 8
# How often a target retries, up to a quarter sooner, once failures that may not be its own
# used up its attempts.
EXHAUSTED_SECONDS = 86_400
# Bazarr enqueues before it acknowledges, but allow it a moment before calling a job lost.
SETTLE_SECONDS = 120
# Bazarr indexes a translation before it marks the job complete. If Lingarr finished and
# Bazarr still lists nothing after this long, Bazarr lost the result. A resend is free:
# Lingarr answers identical content from the stored translation.
INDEX_SECONDS = 600
# Bazarr's jobs name only a language pair. Unrelated jobs of that pair, or extractions,
# may stand in for a lost request only this long, so a stream of them cannot hold it.
QUEUE_SECONDS = 6 * 3600
# Consecutive backend failures that pause translation for the whole instance.
BREAKER_THRESHOLD = 3


def initialize(db: sqlite3.Connection) -> None:
    with db:
        _ = db.execute("""
            CREATE TABLE IF NOT EXISTS translations (
                instance TEXT NOT NULL, kind TEXT NOT NULL, media_id INTEGER NOT NULL,
                series_id INTEGER, language TEXT NOT NULL, video TEXT NOT NULL,
                source TEXT NOT NULL, source_file TEXT, state TEXT NOT NULL,
                attempts INTEGER NOT NULL, sent_at REAL NOT NULL, changed_at REAL NOT NULL,
                ready_at REAL NOT NULL, lingarr_id INTEGER NOT NULL, reason TEXT,
                PRIMARY KEY (instance, kind, media_id, language)
            )
        """)
        _ = db.execute("""
            CREATE TABLE IF NOT EXISTS breakers (
                instance TEXT PRIMARY KEY, state TEXT NOT NULL, failures INTEGER NOT NULL,
                opens INTEGER NOT NULL, ready_at REAL NOT NULL, reason TEXT
            )
        """)


def forget(db: sqlite3.Connection, instance: str, kind: str, media_id: int, language: str) -> None:
    """Drop a tracked translation so the next pass plans it from scratch."""
    initialize(db)
    with db:
        deleted = db.execute(
            "DELETE FROM translations WHERE instance=? AND kind=? AND media_id=? AND language=?",
            (instance, kind, media_id, language),
        )
        if not deleted.rowcount:
            raise ValueError("no tracked translation")


@dataclass(frozen=True)
class Translation:
    ref: Ref
    language: str
    source: str
    # Digest of the source subtitle path. None while Bazarr extracts an embedded track.
    source_file: str | None
    state: State
    attempts: int
    sent_at: float
    changed_at: float
    ready_at: float
    # Lingarr request IDs up to this one belong to earlier attempts.
    lingarr_id: int
    reason: str | None

    @property
    def pair(self) -> tuple[str, str]:
        return self.source, self.language


_COLUMNS = (
    "kind, media_id, series_id, language, source, source_file, state, attempts, "
    + "sent_at, changed_at, ready_at, lingarr_id, reason"
)
type _Row = tuple[
    str, int, int | None, str, str, str | None, str, int, float, float, float, int, str | None
]


def _translation(row: _Row) -> Translation:
    return Translation(
        Ref(cast("Kind", row[0]), row[1], row[2]),
        row[3],
        row[4],
        row[5],
        cast("State", row[6]),
        row[7],
        row[8],
        row[9],
        row[10],
        row[11],
        row[12],
    )


@dataclass(frozen=True)
class Observation:
    """What Bazarr and Lingarr reported at the start of a pass."""

    # Pending or running Bazarr translation jobs by (source, target) language.
    jobs: Counter[tuple[str, str]] | None
    # Recent Lingarr requests, newest first, file jobs without a source. None when Lingarr
    # cannot be read.
    requests: Sequence[Request] | None
    # Pending or running Lingarr requests of any origin.
    active: int | None
    # When the observation started. Later requests are not in it.
    at: float = 0
    # Bazarr translation jobs of any origin by status, "pending" or "running".
    queue: Counter[str] = field(default_factory=Counter[str])
    # Running Bazarr translation jobs by the digest of the source path they report, and
    # by target language.
    sources: Counter[tuple[str, str]] = field(default_factory=Counter[tuple[str, str]])
    # Whether Bazarr translates through Lingarr. Otherwise nothing feeds the breaker.
    lingarr: bool = True

    @property
    def newest(self) -> int:
        return max((request.id for request in self.requests or ()), default=0)


type BreakerState = Literal["closed", "open", "probing"]


@dataclass(frozen=True)
class Breaker:
    state: BreakerState
    failures: int
    opens: int
    ready_at: float
    reason: str | None


CLOSED = Breaker("closed", 0, 0, 0, None)
# Bazarr sends Lingarr these regional codes instead of its own two-letter ones.
_LINGARR_CODES = {"zh": "zh-cn", "zt": "zh-tw", "pb": "pt-br", "ea": "es-mx"}


def classify(error: str | None) -> Literal["backend", "permanent", "item"]:
    """Sort a failed Lingarr request by who has to act on it."""
    text = (error or "").lower()
    if "no service supports" in text:
        # No configured service translates this pair, or, during an outage, a service's
        # language list could not be read. Lingarr answers it without translating anything.
        return "permanent"
    if text.startswith("all configured") and "services failed" in text:
        # Lingarr tried every service. The backend is down, not this subtitle.
        return "backend"
    if "operation was canceled" in text or "timed out" in text:
        # Lingarr gave up waiting, as it does on a backend that hangs.
        return "backend"
    return "item"


def due(row: Translation | None, now: float) -> bool:
    """Whether a target may be requested: untracked, or waiting for a retry that is due."""
    return row is None or (row.state == "retry" and row.ready_at <= now)


@dataclass(frozen=True)
class Lifecycle:
    db: sqlite3.Connection
    instance: str

    def get(self, ref: Ref, language: str) -> Translation | None:
        row = cast(
            "_Row | None",
            self.db.execute(
                f"""SELECT {_COLUMNS} FROM translations
                WHERE instance=? AND kind=? AND media_id=? AND language=?""",
                (self.instance, ref.kind, ref.id, language),
            ).fetchone(),
        )
        return None if row is None else _translation(row)

    def rows(self, kind: Kind | None = None, media_id: int | None = None) -> list[Translation]:
        query = f"SELECT {_COLUMNS} FROM translations WHERE instance=?"
        params: tuple[str | int, ...] = (self.instance,)
        if kind is not None:
            query += " AND kind=?"
            params = (*params, kind)
        if media_id is not None:
            query += " AND media_id=?"
            params = (*params, media_id)
        query += " ORDER BY kind, media_id, language"
        return [
            _translation(row)
            for row in cast("list[_Row]", self.db.execute(query, params).fetchall())
        ]

    def busy(self, seen: Observation) -> int:
        """Translations queued or running for this instance, of any origin."""
        flight = [row for row in self.rows() if row.state in IN_FLIGHT]
        # Lingarr times out a translation in half an hour. A request it still reports
        # active after hours is stuck there, and must not hold a slot forever.
        stalled = [row for row in flight if self.stalled(row, seen.at)]
        stuck: set[int] = set()
        unseen = 0
        for row in stalled:
            if row.state != "running":
                continue
            request = self._match(row, seen)
            if request is None:
                # It left Lingarr's recent page, but Lingarr may still count it as active.
                unseen += 1
            elif request.status in ACTIVE:
                stuck.add(request.id)
        ours = len(flight) - len(stalled)
        # A running Bazarr job is also active in Lingarr once its content arrives there.
        # Both report the same source path, so only matching pairs are the same work.
        sent = Counter(
            (r.source_file, r.target)
            for r in seen.requests or ()
            if r.source_file and r.status in ACTIVE and r.id not in stuck
        )
        jobs = Counter[tuple[str, str]]()
        for (source, target), count in seen.sources.items():
            jobs[source, _LINGARR_CODES.get(target, target)] += count
        both = (jobs & sent).total()
        active = seen.active or 0
        # An unseen stalled request can only be one of the active ones the page leaves out.
        shown = sum(r.status in ACTIVE for r in seen.requests or ())
        hidden = min(unseen, max(active - shown, 0))
        return max(ours, seen.queue.total() + active - min(len(stuck) + hidden, active) - both)

    @staticmethod
    def stalled(row: Translation, now: float) -> bool:
        """Whether a request has been in flight for longer than any real translation takes."""
        # A running one counts from when Lingarr was first seen running it.
        start = row.changed_at if row.state == "running" else row.sent_at
        return row.state in IN_FLIGHT and now - start >= QUEUE_SECONDS

    def extracting(self, ref: Ref) -> bool:
        """Whether Bazarr may still be extracting an embedded source for this item."""
        return (
            self.db.execute(
                """SELECT 1 FROM translations WHERE instance=? AND kind=? AND media_id=?
                AND source_file IS NULL AND state IN (?, ?) LIMIT 1""",
                (self.instance, ref.kind, ref.id, *IN_FLIGHT),
            ).fetchone()
            is not None
        )

    def follow(
        self, item: Item, source: Subtitle, target: str, now: float, seen: Observation
    ) -> bool:
        """Track an identical request already active in Lingarr instead of sending one.

        Lingarr would refuse the duplicate. The active request's outcome counts.
        """
        row = self._row(item, source, target, now, "running", seen.newest)
        request = self._match(row, seen)
        if request is None or request.status not in ACTIVE:
            return False
        self._upsert(item, replace(row, lingarr_id=request.id - 1))
        return True

    def send(
        self, item: Item, source: Subtitle, target: str, now: float, seen: Observation
    ) -> Translation | None:
        """Record a request before it is sent. Returns the previous row, if any."""
        previous = self.get(item.ref, target)
        # Lingarr requests up to the newest one observed belong to earlier attempts.
        self._upsert(item, self._row(item, source, target, now, "queued", seen.newest))
        return previous

    @staticmethod
    def _row(
        item: Item, source: Subtitle, target: str, now: float, state: State, baseline: int
    ) -> Translation:
        source_file = None if source.path is None else digest(source.path)
        return Translation(
            item.ref, target, source.language, source_file, state, 0, now, now, now, baseline, None
        )

    def _upsert(self, item: Item, row: Translation) -> None:
        with self.db:
            _ = self.db.execute(
                """
                INSERT INTO translations VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?,NULL)
                ON CONFLICT(instance, kind, media_id, language) DO UPDATE SET
                    video=excluded.video, source=excluded.source,
                    source_file=excluded.source_file, state=excluded.state,
                    sent_at=excluded.sent_at, changed_at=excluded.changed_at,
                    ready_at=excluded.ready_at, lingarr_id=excluded.lingarr_id, reason=NULL
                """,
                (
                    self.instance,
                    row.ref.kind,
                    row.ref.id,
                    row.ref.series_id,
                    row.language,
                    digest(item.path),
                    row.source,
                    row.source_file,
                    row.state,
                    row.sent_at,
                    row.changed_at,
                    row.ready_at,
                    row.lingarr_id,
                ),
            )

    def restore(self, ref: Ref, language: str, previous: Translation | None) -> None:
        """Undo send() for a request that never reached Bazarr."""
        with self.db:
            if previous is None:
                _ = self.db.execute(
                    """DELETE FROM translations
                    WHERE instance=? AND kind=? AND media_id=? AND language=?""",
                    (self.instance, ref.kind, ref.id, language),
                )
            else:
                self._write(previous)

    def _write(self, row: Translation) -> None:
        _ = self.db.execute(
            """
            UPDATE translations SET source_file=?, state=?, attempts=?, sent_at=?,
            changed_at=?, ready_at=?, lingarr_id=?, reason=?
            WHERE instance=? AND kind=? AND media_id=? AND language=?
            """,
            (
                row.source_file,
                row.state,
                row.attempts,
                row.sent_at,
                row.changed_at,
                row.ready_at,
                row.lingarr_id,
                row.reason,
                self.instance,
                row.ref.kind,
                row.ref.id,
                row.language,
            ),
        )

    def reconcile(self, item: Item, seen: Observation) -> list[str]:
        """Settle rows against Bazarr's index. Returns tracked targets that are now indexed.

        A row Lingarr has a request for settles first, so its outcome reaches the breaker.
        Another provider may fill a target, which proves nothing about the backend.
        """
        key = (self.instance, item.ref.kind, item.ref.id)
        indexed: list[str] = []
        with self.db:
            # The file was replaced or moved. Plan its subtitles again.
            _ = self.db.execute(
                "DELETE FROM translations WHERE instance=? AND kind=? AND media_id=? AND video<>?",
                (*key, digest(item.path)),
            )
            # Bazarr extracts an embedded source to an external file before it translates.
            _ = self.db.executemany(
                """UPDATE translations SET source_file=? WHERE instance=? AND kind=?
                AND media_id=? AND source=? AND source_file IS NULL""",
                (
                    (digest(s.path), *key, s.language)
                    for s in item.subtitles
                    if s.path and not s.forced
                ),
            )
            subtitles = {s.language for s in item.subtitles if not s.forced}
            for row in self.rows(item.ref.kind, item.ref.id):
                # Another provider can fill the target before Bazarr finishes extracting
                # the source. Only its external file releases the extraction guard.
                if row.language in item.missing or (
                    row.state in IN_FLIGHT and row.source_file is None
                ):
                    continue
                if row.state in IN_FLIGHT and self._match(row, seen) is not None:
                    continue
                if row.language not in subtitles:
                    # Bazarr no longer wants this target. Let a request in flight finish.
                    if row.state not in IN_FLIGHT:
                        self._delete(row)
                    continue
                self._delete(row)
                indexed.append(row.language)
        return indexed

    def _delete(self, row: Translation) -> None:
        _ = self.db.execute(
            "DELETE FROM translations WHERE instance=? AND kind=? AND media_id=? AND language=?",
            (self.instance, row.ref.kind, row.ref.id, row.language),
        )

    def prune(self, gone: Iterable[Ref]) -> None:
        """Forget settled rows for media Bazarr no longer has. Requests in flight settle first."""
        with self.db:
            for ref in gone:
                deleted = self.db.execute(
                    f"""DELETE FROM translations WHERE instance=? AND kind=? AND media_id=?
                    AND state NOT IN ({",".join("?" * len(IN_FLIGHT))})""",
                    (self.instance, ref.kind, ref.id, *IN_FLIGHT),
                )
                if deleted.rowcount:
                    logger.info(
                        "%s · %s %d · removed from Bazarr · translations forgotten",
                        self.instance,
                        ref.kind,
                        ref.id,
                    )

    def outstanding(self, kind: Kind) -> set[Ref]:
        return {row.ref for row in self.rows(kind)}

    def refused(self, ref: Ref, language: str, now: float, reason: str) -> None:
        row = self.get(ref, language)
        if row is not None:
            self._retry(row, now, reason, count=True)

    def throttled(self, ref: Ref, language: str, now: float, until: float) -> None:
        """Bazarr queued nothing and asked for time. Retry at no cost, behind other probes.

        Nothing was tried, so even a target past its attempts is due again ``until`` then.
        """
        row = self.get(ref, language)
        if row is not None:
            with self.db:
                self._write(
                    replace(row, state="retry", changed_at=now, ready_at=until, reason=THROTTLED)
                )

    def settle(self, seen: Observation, now: float) -> None:
        """Advance in-flight rows from what Bazarr and Lingarr reported.

        Bazarr's index must be reconciled first, so a finished job is not taken for a lost one.
        """
        if seen.jobs is None:
            # Without Bazarr's queue a waiting job is indistinguishable from a lost one.
            return
        # Bazarr's queue is shared by every row of the instance. Each job covers one row.
        jobs = seen.jobs.copy()
        sources = seen.sources.copy()
        unmatched: list[Translation] = []
        # Requests sent after the observation are not in it.
        matched = [
            (row, self._match(row, seen))
            for row in self.rows()
            if row.state in (*IN_FLIGHT, "translated") and row.sent_at <= seen.at
        ]
        if any(
            request is not None and request.status == "Completed" and row.state != "translated"
            for row, request in matched
        ):
            # A pass does not show which outcome came last. A translation closes the breaker
            # first, so the failures beside it are judged, and charged, with it closed.
            self.success()
        # Every outcome of the pass is judged by the breaker as the pass found it, so their
        # order does not matter. The breaker itself still counts each failure.
        start = self.breaker()
        for row, request in matched:
            if request is not None and request.status in ACTIVE:
                # Only Bazarr's running job for this source is this request. Lingarr keeps
                # running requests a restarted Bazarr no longer waits for. An embedded one,
                # renamed after its extraction, may cover another row until it ends.
                source = (row.source_file or "", row.language)
                if sources[source] > 0 and jobs[row.pair] > 0:
                    sources[source] -= 1
                    jobs[row.pair] -= 1
            if request is not None:
                self._observed(row, request, now, start)
            elif row.state == "translated":
                self._waiting_for_index(row, now)
            else:
                unmatched.append(row)
        # Bazarr runs its queue in order, so the jobs still queued are the newest requests.
        for row in sorted(unmatched, key=lambda row: row.sent_at, reverse=True):
            if row.state == "running" and self.stalled(row, seen.at):
                # Stuck in Lingarr and gone from its recent page. --status shows it.
                continue
            covered = [pair for pair in (row.pair, ANY_PAIR) if jobs[pair] > 0]
            if covered and seen.at - row.sent_at < QUEUE_SECONDS:
                jobs[covered[0]] -= 1
            elif covered:
                # A job of its pair may still be this request behind a long queue, and Bazarr
                # drops an identical one. The attempt still counts, so this cannot loop. With
                # another translator nothing shows why, so its attempts stop the target.
                reason = "unconfirmed in Bazarr's queue"
                self._retry(row, now, reason, count=True, transient=seen.lingarr)
            else:
                # Give Bazarr a moment before calling a request lost.
                if seen.at - row.sent_at < SETTLE_SECONDS:
                    continue
                latest = next((r for r in seen.requests or () if self._same(row, r)), None)
                if not seen.lingarr:
                    # Another translator failed inside Bazarr's job. No backend to pause, and
                    # nothing shows whose fault it was, so its attempts stop the target.
                    self._retry(row, now, "not indexed after Bazarr's job ended", count=True)
                elif (
                    latest is not None and latest.status == "Completed" and start.state == "closed"
                ):
                    # Lingarr answered from a stored translation without recording a request,
                    # and Bazarr lost the result again. That is this target's problem.
                    self._retry(row, now, UNINDEXED, count=True, transient=True)
                else:
                    # Bazarr lost the job, or it failed before Lingarr recorded it: against an
                    # unreachable Lingarr, or one Bazarr cannot reach although the adapter can.
                    reason = UNREACHABLE if seen.requests is None else LOST
                    self._backend(row, now, reason, start)

    @staticmethod
    def _same(row: Translation, request: Request) -> bool:
        """Whether a Lingarr request translates this row's source to its target."""
        return (
            row.source_file is not None
            and request.source_file == row.source_file
            and request.target == _LINGARR_CODES.get(row.language, row.language)
            and request.media_type == ("Episode" if row.ref.kind == "episode" else "Movie")
        )

    def _match(self, row: Translation, seen: Observation) -> Request | None:
        for request in seen.requests or ():  # Newest first.
            # Lingarr refuses a duplicate of an active request, so that one is ours.
            if self._same(row, request) and (
                request.id > row.lingarr_id or request.status in ACTIVE
            ):
                return request
        return None

    def _observed(self, row: Translation, request: Request, now: float, start: Breaker) -> None:
        status = request.status
        if status in ACTIVE:
            # Pin the request, even an older one adopted here, so its outcome is read later.
            adopted = replace(row, state="running", lingarr_id=request.id - 1)
            if adopted != row:
                with self.db:
                    self._write(replace(adopted, changed_at=now))
            return
        row = replace(row, lingarr_id=max(row.lingarr_id, request.id))
        if status == "Completed":
            if row.state == "translated":
                self._waiting_for_index(row, now)
                return
            with self.db:
                self._write(replace(row, state="translated", changed_at=now))
        elif status == "Cancelled":
            self._fail(row, now, "cancelled in Lingarr")
        elif status == "Interrupted":
            self._retry(row, now, "interrupted by a Lingarr restart", count=True, transient=True)
        else:
            match classify(request.error):
                case "permanent":
                    # Cheap to ask again, and a service's language list may come back.
                    reason = "no Lingarr service supports this language pair"
                    self._retry(row, now, reason, count=True, transient=True)
                case "backend":
                    self._backend(row, now, SERVICES_FAILED, start)
                case "item":
                    self._retry(row, now, "failed in Lingarr", count=True)

    def _backend(self, row: Translation, now: float, reason: str, start: Breaker) -> None:
        """Retry after a failure that may be the backend's, and count it for the breaker.

        ``start`` is the breaker as the pass found it.
        """
        self.failure(now, reason)
        # While the breaker is closed, the failure costs an attempt, even one that opens it.
        # Once it is open, failures are the outage's and cost nothing: the breaker sends at
        # most one probe an hour, the target that went longest ago first. No failure of this
        # kind stops a target, as none tells the subtitle's fault from the backend's. One
        # that keeps failing past its attempts retries once a day instead.
        self._retry(row, now, reason, count=start.state == "closed", transient=True)

    def _waiting_for_index(self, row: Translation, now: float) -> None:
        if now - row.changed_at >= INDEX_SECONDS:
            self._retry(row, now, UNINDEXED, count=True, transient=True)

    def _retry(
        self,
        row: Translation,
        now: float,
        reason: str,
        *,
        count: bool = False,
        transient: bool = False,
    ) -> None:
        row = replace(row, attempts=row.attempts + count, changed_at=now)
        # Only an error Lingarr reports for the request that names no backend failure, a
        # request Bazarr refuses, or a failure with a translator other than Lingarr stops a
        # target. Past its attempts, any other failure, such as an outage, a restart or a job
        # Bazarr lost, retries about once a day instead.
        if row.attempts >= MAX_ATTEMPTS and not transient:
            self._fail(row, now, f"gave up after {row.attempts} attempts · {reason}")
            return
        if row.attempts >= MAX_ATTEMPTS:
            wait = backoff.delay(1, EXHAUSTED_SECONDS, EXHAUSTED_SECONDS)
        elif count:
            wait = backoff.delay(row.attempts, backoff.RETRY_BASE, backoff.RETRY_CAP)
        else:
            # Backend failures wait for the breaker, not for a per-item delay.
            wait = 0
        with self.db:
            self._write(replace(row, state="retry", ready_at=now + wait, reason=reason))
        logger.info(
            "%s · %s %d · %s translation retry %s · %s",
            self.instance,
            row.ref.kind,
            row.ref.id,
            row.language,
            f"in {round(wait / 60)}m" if wait else "when translation may go on",
            reason,
        )

    def _fail(self, row: Translation, now: float, reason: str) -> None:
        with self.db:
            self._write(replace(row, state="failed", changed_at=now, reason=reason))
        logger.warning(
            "%s · %s %d · %s translation stopped · %s · retry with --forget-translation",
            self.instance,
            row.ref.kind,
            row.ref.id,
            row.language,
            reason,
        )

    # Circuit breaker for the instance's translation backend.

    def breaker(self) -> Breaker:
        row = cast(
            "tuple[BreakerState, int, int, float, str | None] | None",
            self.db.execute(
                """SELECT state, failures, opens, ready_at, reason
                FROM breakers WHERE instance=?""",
                (self.instance,),
            ).fetchone(),
        )
        return CLOSED if row is None else Breaker(*row)

    def _save(self, breaker: Breaker) -> None:
        with self.db:
            _ = self.db.execute(
                """INSERT INTO breakers (instance, state, failures, opens, ready_at, reason)
                VALUES (?,?,?,?,?,?) ON CONFLICT(instance) DO UPDATE SET
                state=excluded.state, failures=excluded.failures, opens=excluded.opens,
                ready_at=excluded.ready_at, reason=excluded.reason""",
                (
                    self.instance,
                    breaker.state,
                    breaker.failures,
                    breaker.opens,
                    breaker.ready_at,
                    breaker.reason,
                ),
            )

    def failure(self, now: float, reason: str) -> None:
        breaker = self.breaker()
        if breaker.state == "open":
            return
        failures = breaker.failures + 1
        if breaker.state == "closed" and failures < BREAKER_THRESHOLD:
            self._save(replace(breaker, failures=failures, reason=reason))
            return
        # A probe already counted itself when it went.
        opens = breaker.opens + (breaker.state == "closed")
        # One probe at a time needs no spread, and the cap holds them to one an hour.
        wait = backoff.ceiling(opens, backoff.PROBE_BASE, backoff.PROBE_CAP)
        self._save(Breaker("open", failures, opens, now + wait, reason))
        logger.warning(
            "%s · translation backend failing · %s · translations paused · next probe in %dm",
            self.instance,
            reason,
            round(wait / 60),
        )

    def success(self) -> None:
        breaker = self.breaker()
        if breaker.state != "closed":
            logger.info("%s · translation backend recovered · translations resume", self.instance)
            # Targets held back by the outage need not wait out their own delay.
            with self.db:
                # One past its attempts keeps its daily retry, so a subtitle that always
                # fails is not sent again on every recovery. One Bazarr asked to wait waits.
                held = (SERVICES_FAILED, UNREACHABLE, LOST)
                _ = self.db.execute(
                    "UPDATE translations SET ready_at=0 WHERE instance=? AND state='retry' "
                    + f"AND attempts<? AND reason IN ({','.join('?' * len(held))})",
                    (self.instance, MAX_ATTEMPTS, *held),
                )
        if breaker != CLOSED:
            self._save(CLOSED)

    def admit(self, now: float, row: Translation | None = None) -> bool | None:
        """Whether a translation may be sent now. When half-open, admits one probe.

        Returns None for a target already tried, while the breaker would probe: the caller
        probes with a target not tried yet first, and otherwise with the one that went
        longest ago, so every target takes its turn, however it failed.
        """
        breaker = self.breaker()
        if breaker.state == "closed":
            return True
        if now < breaker.ready_at:
            # Cooling down, or a probe went less than its wait ago and ended without a
            # verdict, such as one Bazarr refused or a Lingarr restart interrupted.
            return False
        if any(row.state in IN_FLIGHT and not self.stalled(row, now) for row in self.rows()):
            # A probe or an earlier request is still queued or running. Its outcome decides,
            # unless Lingarr has reported it running for hours.
            return False
        if row is not None:
            return None
        # The cooldown has expired, or the probe ended without a verdict. One real request
        # is the only probe that covers every backend, and it fails fast while one is down.
        # Each probe doubles the wait for the next, up to an hour, whatever its outcome.
        opens = breaker.opens + 1
        wait = backoff.ceiling(opens, backoff.PROBE_BASE, backoff.PROBE_CAP)
        self._save(replace(breaker, state="probing", opens=opens, ready_at=now + wait))
        logger.info("%s · probing the translation backend with one request", self.instance)
        return True

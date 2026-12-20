"""Decide when to request source audio or translate an indexed subtitle."""

import logging
import math
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import httpx

from bazarr_scribe_adapter.automation.lifecycle import (
    EXHAUSTED_SECONDS,
    Lifecycle,
    Observation,
    due,
)
from bazarr_scribe_adapter.automation.models import UNKNOWN_AUDIO, digest
from bazarr_scribe_adapter.automation.queue import Queue
from bazarr_scribe_adapter.profiles import (
    configured_languages,
    default_captions,
    enabled_language,
    profile_for,
)
from bazarr_scribe_adapter.scribe.pcm import SAMPLE_RATE
from bazarr_scribe_adapter.scribe.speech import FIRST_SAMPLES
from bazarr_scribe_adapter.storage import budget, detections, jobs

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Container

    from bazarr_scribe_adapter.automation.client import Bazarr
    from bazarr_scribe_adapter.automation.lingarr import Lingarr
    from bazarr_scribe_adapter.automation.models import Item, Kind, Ref, Subtitle
    from bazarr_scribe_adapter.settings import Instance, Settings

logger = logging.getLogger(__name__)
# The best probe each media kind's last scan of an instance could send but did not: -inf
# for a target not tried yet, otherwise when the target that went longest ago last went.
# Only consulted while the breaker is not closed. A scan that fails leaves none.
OFFERS: dict[tuple[str, str], float] = {}
# Instances whose Bazarr answered a translation request with 429 in this scheduler pass.
# None of their scans sends another before the next pass.
THROTTLED: set[str] = set()
UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
# Bazarr selects among several audio tracks by the ISO 639-2/B tag and otherwise
# falls back to the first track. Files may tag these languages with the T code.
AMBIGUOUS_TAGS = frozenset(
    [
        "bo",
        "cs",
        "cy",
        "de",
        "el",
        "eu",
        "fa",
        "fr",
        "hy",
        "is",
        "ka",
        "mi",
        "mk",
        "ms",
        "my",
        "nl",
        "ro",
        "sk",
        "sq",
        "zh",
    ]
)


def eligible(item: Item, scope: Container[str] | None) -> list[Subtitle]:
    """Subtitles that may be translated. A ``None`` scope allows any audio language."""
    # Forced subtitles cover only fragments.
    return [
        s
        for s in item.subtitles
        if not s.forced and s.language in item.audio and (scope is None or s.language in scope)
    ]


def source_for(item: Item, scope: Container[str] | None = None) -> Subtitle | None:
    # Prefer the post-processed external file.
    sources = eligible(item, scope)
    if len({s.language for s in sources}) != 1:
        return None
    return min(sources, key=lambda s: (s.path is None, s.hi, s.id))


def plan_summary(planned: Counter[tuple[str, str]]) -> str:
    groups: list[str] = []
    for action in ("detect", "transcribe", "translate"):
        counts = sorted(
            ((count, pair) for (kind, pair), count in planned.items() if kind == action),
            key=lambda entry: (-entry[0], entry[1]),
        )
        if counts:
            groups.append(f"would {action} " + ", ".join(f"{p} {n}" for n, p in counts))
    return " · ".join(groups) or "nothing to do"


def failure_summary(exc: Exception) -> str:
    # HTTP exceptions may include private URLs. Do not interpolate them into logs.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


@dataclass
class Worker:
    config: Settings
    instance: Instance
    api: Bazarr
    db: sqlite3.Connection
    # Bazarr's translator is Lingarr, and its client if the worker can reach it.
    uses_lingarr: bool = False
    lingarr: Lingarr | None = None
    queue: Queue = field(init=False)
    lifecycle: Lifecycle = field(init=False)
    granted: bool = field(init=False, default=False)
    # A transcription or language check waited for the busy job slot this pass.
    held: bool = field(init=False, default=False)
    # Dry-run actions by (action, language pair), summarized once per pass.
    planned: Counter[tuple[str, str]] = field(init=False, default_factory=Counter)
    seen: Observation = field(init=False, default=Observation(None, None, None))
    # Translations this pass may still send under the instance's concurrency cap.
    capacity: int = field(init=False, default=0)
    # The target tried before that went longest ago, probed only if no other target probed
    # this pass, with when it last changed.
    fallback: tuple[Item, Subtitle, str, float] | None = field(init=False, default=None)
    # The best probe this scan could send, ranked as in OFFERS.
    offer: float | None = field(init=False, default=None)
    # Whether Bazarr offers whisperai now. Checked once per pass.
    whisper: bool | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.queue = Queue(self.db, self.instance.name)
        self.lifecycle = Lifecycle(self.db, self.instance.name)

    def label(self, ref: Ref) -> str:
        return f"{self.instance.name} · {ref.kind} {ref.id}"

    def targets(self, item: Item) -> list[str]:
        allowed = self.instance.targets
        return [lang for lang in item.missing if not allowed or lang in allowed]

    def sources(self) -> Container[str] | None:
        # Library-wide translation is opt-in. By default translate only what
        # the adapter may transcribe.
        scope = self.instance.sources
        if scope == "all":
            return None
        return scope or configured_languages()

    def resolved(self, item: Item) -> Item:
        """Use a confident paid check for audio without a language tag."""
        if item.audio or not item.untagged:
            return item
        found = detections.for_path(self.db, item.path)
        language = enabled_language(found.language) if found and found.confident else None
        return replace(item, audio=(language,)) if language else item

    async def observe(self) -> None:
        """Read Bazarr's queue and Lingarr's requests before planning translations."""
        name = self.instance.name
        at = time.time()
        jobs = None
        queue = Counter[str]()
        sources = Counter[tuple[str, str]]()
        requests, active = (None, None) if self.uses_lingarr else ((), 0)
        try:
            jobs, queue, sources = await self.api.translation_jobs()
        except UNSENT:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("%s · cannot read Bazarr jobs · %s", name, failure_summary(exc))
        if self.lingarr is not None:
            try:
                requests = await self.lingarr.recent()
                active = await self.lingarr.active()
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("%s · cannot read Lingarr · %s", name, failure_summary(exc))
        self.seen = Observation(jobs, requests, active, at, queue, sources, self.uses_lingarr)

    def plan(self) -> None:
        """Set this pass's translation capacity once finished work is reconciled."""
        seen = self.seen
        # Without both queues, a new request could not be told apart from older ones and
        # other work could not be counted. Translation waits until both can be read.
        unseen = seen.jobs is None or seen.requests is None or seen.active is None
        self.capacity = 0 if unseen else self.instance.max_translations - self.lifecycle.busy(seen)
        if self.instance.name in THROTTLED:
            self.capacity = 0

    async def whisper_ready(self) -> bool:
        """Wait out a whisperai throttle in Bazarr instead of searching into it."""
        if self.whisper is None:
            name = self.instance.name
            try:
                status = await self.api.provider_status("whisperai")
            except UNSENT:
                raise
            except (httpx.HTTPError, ValueError) as exc:
                status = None
                logger.warning(
                    "%s · cannot read Bazarr providers · transcription waits · %s",
                    name,
                    failure_summary(exc),
                )
            else:
                if status is None:
                    logger.warning("%s · whisperai is not enabled in Bazarr", name)
                elif status[0] != "Good":
                    logger.info(
                        "%s · Bazarr throttles whisperai (%s, retry %s) · transcription waits",
                        name,
                        *status,
                    )
            self.whisper = status is not None and status[0] == "Good"
        return self.whisper

    def busy(self, now: float) -> bool:
        """Whether a granted transcription or language check still holds the job slot."""
        busy = budget.active(self.db, now) or detections.active(self.db, now)
        self.held |= busy
        return busy

    def check_deadline(self, item: Item) -> float | None:
        """Return when grace ends for a waiting language check."""
        return self.queue.grace(item.ref, UNKNOWN_AUDIO)

    def forget_check(self, item: Item, grace: float | None = None) -> None:
        """Drop a waiting language check and fit its file's mark to the checks left.

        With ``grace``, only a check whose grace is still that one.
        """
        if self.nothing_waits(item):
            return
        # Another episode still waiting keeps the mark, with its own grace.
        self.queue.forget_check(item, grace)

    def nothing_waits(self, item: Item) -> bool:
        """Whether the item has no check or mark of its own to drop, so writes can be skipped.

        Audio Bazarr has since tagged may still have both. Another episode of the file may
        still wait on its mark.
        """
        return self.queue.grace(item.ref, UNKNOWN_AUDIO) is None and (
            self.queue.shared(item, UNKNOWN_AUDIO) or not detections.marked(self.db, item.path)
        )

    def settle_unknown(self, item: Item) -> None:
        """Stop paying to check audio whose language a check left unknown.

        The check's row stays while the item is wanted, so its grace still holds if
        Bazarr tags the audio or an operator check finds the language. Having been
        attempted, the audio is not checked automatically again.
        """
        # The path's current audio must be the one checked. Replaced audio keeps its mark,
        # so check and drop in one write transaction.
        if not detections.marked(self.db, item.path):
            return
        with self.db:
            _ = self.db.execute("BEGIN IMMEDIATE")
            if detections.attempted(self.db, item.path):
                detections.unwant(self.db, item.path)

    def plan_check(self, item: Item) -> None:
        """Queue an untagged item's language check and mark its file."""
        if detections.attempted(self.db, item.path):
            return
        now = time.time()
        # Grace starts on first sight, whatever else is running.
        new = self.queue.remember(item, "source", UNKNOWN_AUDIO, now + self.config.grace_seconds)
        if new:
            # Searches queued while the audio needed no check, as when the file was
            # tagged, would skip this grace.
            self.queue.retire_searches(item)
        # A check in flight may have spent the mark without recording an excerpt yet. A
        # mark written now would outlive it, so wait until no check holds the lock. New
        # audio may also have restarted the file's grace meanwhile.
        # Reading the grace and writing the mark in one write transaction keeps a restart
        # recorded without the lock from landing in between.
        with detections.idle() as free:
            if not free:
                return
            with self.db:
                _ = self.db.execute("BEGIN IMMEDIATE")
                ready = self.queue.file_grace(item)
                if ready is None or detections.attempted(self.db, item.path):
                    return
                # Bazarr remembers an empty answer until its providers renew, within 12
                # hours. Its uploads in grace's last 12 hours are checked at once, so the
                # answer it holds when grace ends is real. The file's mark follows the
                # earliest grace of the checks waiting on it, so one left by an earlier grace
                # is replaced.
                detections.want(self.db, item.path, now, ready, sweep=new, video=digest(item.path))

    def checkable(self, item: Item) -> bool:
        """Whether learning the audio language could lead to a transcription or translation."""
        scope = self.sources()
        for language in configured_languages():
            heard = replace(item, audio=(language,))
            source = source_for(heard, scope)
            if source is not None:
                # The worker then translates from that source and never transcribes.
                if any(target != source.language for target in self.targets(heard)):
                    return True
            elif self.useful(heard, language):
                return True
        return False

    def reconcile(self, item: Item) -> None:
        for language in self.queue.reconcile(item):
            logger.info("%s · indexed %s", self.label(item.ref), language)
        for language in self.lifecycle.reconcile(item, self.seen):
            logger.info("%s · indexed %s translation", self.label(item.ref), language)

    async def process(self, item: Item, remaining: int) -> int:
        if self.config.mode != "dry-run":
            self.reconcile(item)
        # The audio this pass decides for. Writes that depend on its language check it is
        # still current, so new audio arriving meanwhile starts afresh.
        version = detections.current(self.db, item.path)
        waiting = self.check_deadline(item)
        item = self.resolved(item)
        live = self.config.mode != "dry-run"
        known = bool(item.audio) or not item.untagged
        targets = self.targets(item)
        if not known and not (targets and self.checkable(item)):
            if live:
                # No check is useful, so Bazarr's next upload should not be checked.
                self.forget_check(item)
            return 0
        if live and not known and self.config.mode != "translate":
            # Even without allowance left this pass, so Bazarr's next upload is checked.
            self.plan_check(item)
        if remaining <= 0:
            return 0
        # No check is needed. A waiting one would only skew the queue order, but its grace
        # deadline still holds for the transcription.
        settle = live and known
        deadline = waiting if settle else None
        outcome = 0
        source = source_for(item, self.sources()) if targets else None
        if source:
            outcome = await self._translate(item, source, targets, remaining)
        elif targets and self.config.mode != "translate":
            outcome = await self._transcribe(item, deadline, version=version)
        if settle and not self.nothing_waits(item):
            # The transcription has saved the deadline, so the check can go. After an
            # error it stays for the next pass. New audio may have restarted it, so check
            # and drop it in one write transaction.
            with self.db:
                _ = self.db.execute("BEGIN IMMEDIATE")
                if detections.current(self.db, item.path) == version:
                    self.forget_check(item, deadline)
        return outcome

    async def _translate(
        self, item: Item, source: Subtitle, targets: list[str], remaining: int
    ) -> int:
        ref = item.ref
        label = self.label(ref)
        if self.config.mode == "dry-run":
            for target in targets:
                if target != source.language:
                    logger.debug("%s · would translate %s → %s", label, source.language, target)
                    self.planned["translate", f"{source.language}→{target}"] += 1
            return 0
        now = time.time()
        if source.path is None:
            # Bazarr extracts to one shared filename. Wait until it has indexed
            # that external file before dispatching the remaining targets.
            if self.lifecycle.extracting(ref):
                return 0
            remaining = 1
        queued = 0
        for target in targets:
            row = self.lifecycle.get(ref, target)
            if target == source.language or not due(row, now):
                continue
            # Even with no room to send, track what Lingarr is already doing.
            if self.lifecycle.follow(item, source, target, now, self.seen):
                # An earlier request for it still runs in Lingarr. Follow that one.
                logger.info("%s · %s translation still running in Lingarr", label, target)
                continue
            if queued >= remaining or self.capacity <= 0:
                continue
            admitted = self.lifecycle.admit(now, row)
            if not admitted:
                rank = -math.inf if row is None else row.changed_at
                self.offer = rank if self.offer is None else min(self.offer, rank)
            if admitted is None:
                # It went before. Probe a target not tried yet first.
                assert row is not None
                if self.fallback is None or row.changed_at < self.fallback[3]:
                    self.fallback = (item, source, target, row.changed_at)
                continue
            if not admitted:
                continue
            queued += 1
            await self._dispatch(item, source, target, now)
        return queued

    async def probe_fallback(self, kind: Kind) -> None:
        """Probe with the target that went longest ago when no untried target could."""
        name = self.instance.name
        if self.offer is not None:
            OFFERS[name, kind] = self.offer
        if self.fallback is None or self.capacity <= 0:
            return
        now = time.time()
        item, source, target, failed_at = self.fallback
        if not due(self.lifecycle.get(item.ref, target), now):
            return
        # The other media kind's last scan offered a target not tried yet, or one that went
        # before this one. Its next scan probes that one.
        if any(
            offer < failed_at
            for (instance, other), offer in OFFERS.items()
            if instance == name and other != kind
        ):
            return
        if self.lifecycle.admit(now):
            # It is no longer on offer.
            _ = OFFERS.pop((name, kind), None)
            await self._dispatch(item, source, target, now)

    async def _dispatch(self, item: Item, source: Subtitle, target: str, now: float) -> None:
        ref = item.ref
        label = self.label(ref)
        # A 204 acknowledges enqueue only. Persist before sending, even if the
        # connection is lost before we see the acknowledgement.
        previous = self.lifecycle.send(item, source, target, now, self.seen)
        self.capacity -= 1
        retry = f" · retry {previous.attempts + 1}" if previous else ""
        logger.info("%s · requesting translation %s → %s%s", label, source.language, target, retry)
        try:
            await self.api.translate(ref, source, target)
        except UNSENT:
            self.lifecycle.restore(ref, target, previous)
            raise
        except httpx.HTTPStatusError as exc:
            if not exc.response.is_client_error:
                # A proxy may answer, or redirect, after Bazarr queued it. Its queue tells
                # next pass.
                logger.warning(
                    "%s · %s translation unconfirmed · %s · checking Bazarr's queue next pass",
                    label,
                    target,
                    failure_summary(exc),
                )
                return
            code = exc.response.status_code
            if code == 429:
                # Bazarr is throttling. Wait for the next pass, held before anything else can
                # fail. A refused probe also holds the next one until its wait is over.
                self.capacity = 0
                THROTTLED.add(self.instance.name)
                logger.warning("%s · %s translation deferred · HTTP 429", label, target)
                # Honour Bazarr's Retry-After, or let other targets go first next pass.
                after: str = exc.response.headers.get("Retry-After") or ""
                # Only plain seconds count, capped at the daily retry. Anything else waits a pass.
                wait = (
                    min(int(after), EXHAUSTED_SECONDS)
                    if after.isascii() and after.isdigit()
                    else self.config.interval_seconds
                )
                self.lifecycle.throttled(ref, target, now, now + wait)
            else:
                # Bazarr checks the request before it queues anything.
                self.lifecycle.refused(ref, target, now, f"Bazarr refused it with {code}")
        except (httpx.HTTPError, ValueError) as exc:
            # Bazarr drops an identical request while one is queued, so the next
            # pass can safely send it again if its queue does not show it.
            logger.warning(
                "%s · %s translation unconfirmed · %s · checking Bazarr's queue next pass",
                label,
                target,
                failure_summary(exc),
            )

    def useful(self, item: Item, language: str) -> bool:
        """Whether a transcript in this language fills a target or feeds translation."""
        label = self.label(item.ref)
        if language not in item.missing:
            logger.debug("%s · Bazarr does not request %s source subtitles", label, language)
            return False
        scope = self.sources()
        # Without a single eligible source today, a transcript feeds translation only if
        # no other in-scope subtitle language is indexed.
        others = {s.language for s in eligible(item, scope)} - {language}
        feeds = (scope is None or language in scope) and not others
        if language not in self.targets(item) and not feeds:
            logger.debug("%s · %s would fill no target or translation source", label, language)
            return False
        return True

    async def _transcribe(
        self, item: Item, deadline: float | None, *, version: tuple[str, int] | None
    ) -> int:
        if not item.audio:
            return await self._detect(item) if item.untagged else 0
        ref = item.ref
        label = self.label(ref)
        now = time.time()
        # Bazarr's WhisperAI provider selects the audio stream matching the requested
        # language, so one enabled language among several tracks is unambiguous.
        allowed = configured_languages()
        enabled = [language for language in item.audio if language in allowed]
        if len(enabled) != 1 or (len(item.audio) > 1 and enabled[0] in AMBIGUOUS_TAGS):
            logger.debug("%s · no unambiguous enabled audio language", label)
            return 0
        language = enabled[0]
        if not self.useful(item, language):
            return 0
        if self.config.mode == "dry-run":
            logger.debug("%s · would seek %s transcription after grace", label, language)
            self.planned["transcribe", language] += 1
            return 0

        # Give normal Bazarr provider searches a head start. Never hold a transaction
        # while waiting on Bazarr or while it calls back into /asr. The worker grants a
        # language check only after grace, so an item it checked may search at once.
        # A transcript the adapter delivered before is served from its cache for free.
        profile = profile_for(language, default_captions())
        permit = profile.permit_key(item.path)
        # The cache serves a transcript of this very audio only, not of audio it replaced.
        replay = budget.replayable(self.db, permit, now) and (
            version is None or jobs.delivered(self.db, version[0], profile)
        )
        # A check after grace ended passes that on through its row's deadline below, which
        # a later return to Wanted replaces with a fresh one.
        ready = now if replay else now + self.config.grace_seconds
        if deadline is not None:
            # Grace began when the worker first saw the untagged audio.
            ready = min(ready, deadline)
        with self.db:
            _ = self.db.execute("BEGIN IMMEDIATE")
            if detections.current(self.db, item.path) != version:
                # New audio since this pass read the language.
                return 0
            _ = self.queue.remember(item, "source", language, ready)
        due = self.queue.due(ref, language, now)
        if due is None or self.busy(now):
            return 0
        limits = self.config.limits
        if limits is None or not budget.eligible(self.db, permit, limits, now):
            logger.debug("%s · no automatic headroom or path unavailable", label)
            return 0
        if not await self.whisper_ready():
            return 0
        with jobs.exclusive_job() as idle:
            if not idle:
                self.held = True
                return 0

        try:
            return await self._search(item, language, due[0], permit, limits, version=version)
        except httpx.HTTPError, ValueError:
            self.queue.defer(ref, language, time.time())
            raise

    async def _detect(self, item: Item) -> int:
        """Have Bazarr upload untagged audio once so the adapter can check its language."""
        ref = item.ref
        label = self.label(ref)
        now = time.time()
        if detections.attempted(self.db, item.path):
            if self.config.mode != "dry-run":
                # A check may still be running or may just have found the language. The
                # next pass then carries the grace deadline over to the transcription.
                with detections.idle() as idle:
                    if idle and not self.resolved(item).audio:
                        logger.debug("%s · audio language unknown after a language check", label)
                        self.settle_unknown(item)
            return 0
        if self.config.mode == "dry-run":
            logger.debug("%s · would check audio language after grace", label)
            self.planned["detect", "audio language"] += 1
            return 0

        limits = self.config.limits
        if self.queue.due(ref, UNKNOWN_AUDIO, now) is None or self.busy(now):
            return 0
        # No check of audio within the per-file limit sends more than that limit.
        if limits is None or not budget.fits(
            self.db, now, limits, min(FIRST_SAMPLES, round(limits.max_seconds * SAMPLE_RATE))
        ):
            logger.debug("%s · no automatic headroom for a language check", label)
            return 0
        if not await self.whisper_ready():
            return 0
        with jobs.exclusive_job() as idle:
            if not idle:
                self.held = True
                return 0
        with detections.idle() as free:
            # A check of Bazarr's own upload may have run while the worker waited. Its
            # answer, or one still coming, needs no grant and keeps the item's place.
            if not free:
                # Another check holds the lock. This queue still wants the grant.
                self.held = True
                return 0
            with self.db:
                _ = self.db.execute("BEGIN IMMEDIATE")
                # New audio may also have restarted the file's grace. Checking, deferring
                # and granting in one transaction leaves no gap for that.
                if detections.attempted(self.db, item.path) or (
                    self.queue.due(ref, UNKNOWN_AUDIO, now) is None
                ):
                    return 0
                self.queue.postpone(ref, UNKNOWN_AUDIO, now)
                if not detections.authorize(self.db, item.path, now):
                    return 1
        granted, self.granted = self.granted, True
        logger.info("%s · checking audio language via Bazarr", label)
        # Bazarr's provider search uploads untagged audio to /detect-language. Encoding a
        # long episode can outlast this request, so after a timeout the single-use grant
        # lapses on its own.
        pending = False
        try:
            _ = await self.api.candidates(item, item.missing[0])
        except UNSENT:
            self.granted = granted
            raise
        except httpx.HTTPStatusError as error:
            # A proxy may give up while Bazarr is still encoding.
            pending = error.response.status_code in (502, 503, 504)
            raise
        except httpx.TransportError:
            pending = True
            raise
        finally:
            if not pending:
                with self.db:
                    detections.revoke(self.db, item.path)
        found = self.resolved(item)
        if found.audio:
            logger.info("%s · audio language %s", label, found.audio[0])
            # The next pass carries the row's grace over to the transcription, even when
            # an operator permit rather than the grant paid for the check. The gateway put
            # the item first once its grace had ended, unless new audio restarted it.
            return 1
        if not detections.attempted(self.db, item.path):
            # Bazarr reused an earlier empty answer. It forgets it within 12 hours.
            logger.info("%s · Bazarr sent no language check · retrying later", label)
            return 1
        logger.info("%s · audio language not enabled or uncertain", label)
        # Another check of the path, as one an operator permit pays for, may still run.
        with detections.idle() as idle:
            if idle and not self.resolved(item).audio:
                self.settle_unknown(item)
        return 1

    async def _search(
        self,
        item: Item,
        language: str,
        prior_score: int | None,
        permit: str,
        limits: budget.Limits,
        *,
        version: tuple[str, int] | None,
    ) -> int:
        ref = item.ref
        label = self.label(ref)
        candidates = await self.api.candidates(item, language)
        # Provider search can be slow and can itself refresh the index.
        if [self.resolved(i) for i in await self.api.items([ref])] != [item]:
            logger.info("%s · media changed during provider search, deferring", label)
            return 1
        score = candidates.regular_score
        if score is not None and (prior_score is None or score > prior_score):
            logger.info("%s · asking Bazarr to search regular providers for %s", label, language)
            await self.api.search_regular(ref, language)
            self.queue.defer(ref, language, time.time(), score)
            return 1
        token = candidates.token
        if not token:
            self.queue.defer(ref, language, time.time())
            logger.debug("%s · no %s transcription candidate in Bazarr profile", label, language)
            return 1
        with jobs.exclusive_job() as idle:
            if not idle:
                self.held = True
                return 1
            # New audio at the path may have dropped the search while Bazarr looked.
            if self.queue.due(ref, language, time.time()) is None:
                return 1
            self.queue.defer(ref, language, time.time())
            with self.db:
                _ = self.db.execute("BEGIN IMMEDIATE")
                now = time.time()
                if (
                    self.queue.grace(ref, language) is None
                    # New audio at the path since the worker chose this language.
                    or detections.current(self.db, item.path) != version
                    or budget.active(self.db, now)
                    or detections.active(self.db, now)
                    or not budget.eligible(self.db, permit, limits, now)
                    or not budget.authorize(self.db, permit, now)
                ):
                    logger.debug("%s · transcription authorization unavailable", label)
                    return 1
        logger.info("%s · requesting %s transcription via Bazarr", label, language)
        self.granted = True
        await self.api.download(ref, token)
        return 1

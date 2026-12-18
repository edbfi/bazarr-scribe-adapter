"""Decide when to request source audio or translate an indexed subtitle."""

import logging
import math
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import httpx

from bazarr_scribe_adapter.automation.lifecycle import (
    Lifecycle,
    Observation,
    backend_stopped,
    due,
)
from bazarr_scribe_adapter.automation.queue import Queue
from bazarr_scribe_adapter.profiles import (
    configured_languages,
    default_captions,
    enabled_language,
    profile_for,
)
from bazarr_scribe_adapter.scribe.speech import FIRST_SAMPLES
from bazarr_scribe_adapter.storage import budget, detections, jobs

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Container

    from bazarr_scribe_adapter.automation.client import Bazarr
    from bazarr_scribe_adapter.automation.lingarr import Lingarr
    from bazarr_scribe_adapter.automation.models import Item, Ref, Subtitle
    from bazarr_scribe_adapter.settings import Instance, Settings

logger = logging.getLogger(__name__)
# When each instance's scan of each media kind last started, for the life of the service.
# A probe held for the other kind waits until that kind has scanned.
SCANS: dict[tuple[str, str], float] = {}
UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)
# Queue key for an item whose audio language must be checked first.
UNKNOWN_AUDIO = "und"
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
    # The target whose backend failure is oldest, probed only if no other target probed
    # this pass, with when that failure happened.
    fallback: tuple[Item, Subtitle, str, float] | None = field(init=False, default=None)
    # The same for targets that stopped on backend failures, probed only if neither could.
    last_resort: tuple[Item, Subtitle, str, float] | None = field(init=False, default=None)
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

    def reconcile(self, item: Item) -> None:
        for language in self.queue.reconcile(item):
            logger.info("%s · indexed %s", self.label(item.ref), language)
        for language in self.lifecycle.reconcile(item, self.seen):
            logger.info("%s · indexed %s translation", self.label(item.ref), language)

    async def process(self, item: Item, remaining: int) -> int:
        if self.config.mode != "dry-run":
            self.reconcile(item)
        item = self.resolved(item)
        if self.config.mode != "dry-run" and (item.audio or not item.untagged):
            # No check is needed. A waiting one would only skew the queue order.
            self.queue.discard(item.ref, UNKNOWN_AUDIO)
        targets = self.targets(item)
        if not targets or remaining <= 0:
            return 0
        source = source_for(item, self.sources())
        if source:
            return await self._translate(item, source, targets, remaining)
        if self.config.mode == "translate":
            return 0
        return await self._transcribe(item)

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
            if target == source.language:
                continue
            if backend_stopped(row):
                assert row is not None
                if self.last_resort is None or row.changed_at < self.last_resort[3]:
                    self.last_resort = (item, source, target, row.changed_at)
                continue
            if not due(row, now):
                continue
            # Even with no room to send, track what Lingarr is already doing.
            if self.lifecycle.follow(item, source, target, now, self.seen):
                # An earlier request for it still runs in Lingarr. Follow that one.
                logger.info("%s · %s translation still running in Lingarr", label, target)
                continue
            if queued >= remaining or self.capacity <= 0:
                continue
            admitted = self.lifecycle.admit(now, row)
            if admitted is None:
                # It failed with the backend before. Probe another target first.
                assert row is not None
                if self.fallback is None or row.changed_at < self.fallback[3]:
                    self.fallback = (item, source, target, row.changed_at)
                continue
            if not admitted:
                continue
            queued += 1
            await self._dispatch(item, source, target, now)
        return queued

    async def probe_fallback(self) -> None:
        """Probe with the oldest backend failure's target when no other target could.

        With none, a target that stopped on backend failures probes, so an open breaker
        always has one to see the recovery.
        """
        breaker = self.lifecycle.breaker()
        candidate = self.fallback
        if candidate is None and breaker.state != "closed":
            candidate = self.last_resort
        if candidate is None or self.capacity <= 0:
            return
        now = time.time()
        item, source, target, failed_at = candidate
        row = self.lifecycle.get(item.ref, target)
        if not (due(row, now) or backend_stopped(row)):
            return
        # The other media kind's scan probes its older target, or, on alternate probes, any
        # target it has that has not failed with the backend, which this scan cannot see.
        # This one waits until that kind has scanned. Then it probes, so a target that no
        # scan can send, such as one with incomplete metadata, never blocks it.
        kind = item.ref.kind
        other = "movie" if kind == "episode" else "episode"
        turn = ("movie", "episode")[breaker.opens % 2]
        if (kind != turn or self.lifecycle.others_first(now, kind, failed_at)) and SCANS.get(
            (self.instance.name, other), -math.inf
        ) < self.lifecycle.deferred(now):
            return
        if self.lifecycle.admit(now):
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
            if exc.response.is_server_error:
                # A proxy may answer after Bazarr queued it. Its queue tells next pass.
                logger.warning(
                    "%s · %s translation unconfirmed · %s · checking Bazarr's queue next pass",
                    label,
                    target,
                    failure_summary(exc),
                )
                return
            code = exc.response.status_code
            if code == 429:
                # Bazarr queued nothing and asks for time. That is no fault of the target.
                self.lifecycle.restore(ref, target, previous)
                logger.warning("%s · %s translation deferred · HTTP 429", label, target)
            else:
                # Bazarr checks the request before it queues anything.
                self.lifecycle.refused(ref, target, now, f"Bazarr refused it with {code}")
            if code == 429 or self.lifecycle.breaker().state != "closed":
                # A refused probe leaves nothing in flight. Send nothing more this pass, and
                # no probe from any scan of the instance before the next one.
                self.capacity = 0
                self.lifecycle.defer(now + self.config.interval_seconds)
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

    async def _transcribe(self, item: Item) -> int:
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
        checked = detections.granted(self.db, item.path)
        ready = now if checked else now + self.config.grace_seconds
        _ = self.queue.remember(item, "source", language, ready)
        due = self.queue.due(ref, language, now)
        if due is None or self.busy(now):
            return 0
        limits = self.config.limits
        permit = profile_for(language, default_captions()).permit_key(item.path)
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
            return await self._search(item, language, due[0], permit, limits)
        except httpx.HTTPError, ValueError:
            self.queue.defer(ref, language, time.time())
            raise

    async def _detect(self, item: Item) -> int:
        """Have Bazarr upload untagged audio once so the adapter can check its language."""
        ref = item.ref
        label = self.label(ref)
        now = time.time()
        if detections.attempted(self.db, item.path):
            logger.debug("%s · audio language unknown after a language check", label)
            if self.config.mode != "dry-run":
                self.queue.discard(ref, UNKNOWN_AUDIO)
            return 0
        # Check only if an enabled language would lead to a transcription or translation.
        scope = self.sources()
        if not any(
            source_for(heard, scope) or self.useful(heard, language)
            for language in configured_languages()
            for heard in (replace(item, audio=(language,)),)
        ):
            return 0
        if self.config.mode == "dry-run":
            logger.debug("%s · would check audio language after grace", label)
            self.planned["detect", "audio language"] += 1
            return 0

        _ = self.queue.remember(item, "source", UNKNOWN_AUDIO, now + self.config.grace_seconds)
        limits = self.config.limits
        if self.queue.due(ref, UNKNOWN_AUDIO, now) is None or self.busy(now):
            return 0
        if limits is None or not budget.fits(self.db, now, limits, FIRST_SAMPLES):
            logger.debug("%s · no automatic headroom for a language check", label)
            return 0
        if not await self.whisper_ready():
            return 0
        with jobs.exclusive_job() as idle:
            if not idle:
                self.held = True
                return 0
        self.queue.defer(ref, UNKNOWN_AUDIO, now)
        with self.db:
            _ = self.db.execute("BEGIN IMMEDIATE")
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
        elif not detections.attempted(self.db, item.path):
            logger.info("%s · Bazarr sent no language check · retrying later", label)
            return 1
        else:
            logger.info("%s · audio language not enabled or uncertain", label)
        self.queue.discard(ref, UNKNOWN_AUDIO)
        return 1

    async def _search(
        self, item: Item, language: str, prior_score: int | None, permit: str, limits: budget.Limits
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
            self.queue.defer(ref, language, time.time())
            with self.db:
                _ = self.db.execute("BEGIN IMMEDIATE")
                now = time.time()
                if (
                    budget.active(self.db, now)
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

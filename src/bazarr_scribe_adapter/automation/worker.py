"""Decide when to request source audio or translate an indexed subtitle."""

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx

from bazarr_scribe_adapter.automation.queue import Queue, forget
from bazarr_scribe_adapter.profiles import configured_languages, default_captions, profile_for
from bazarr_scribe_adapter.storage import budget, jobs

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Container

    from bazarr_scribe_adapter.automation.client import Bazarr
    from bazarr_scribe_adapter.automation.models import Item, Ref, Subtitle
    from bazarr_scribe_adapter.settings import Instance, Settings

logger = logging.getLogger(__name__)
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


def source_for(item: Item, scope: Container[str] | None = None) -> Subtitle | None:
    """Pick the one subtitle to translate from. A ``None`` scope allows any audio language."""
    # Prefer the post-processed external file. Forced subtitles cover only fragments.
    sources = [
        s
        for s in item.subtitles
        if not s.forced and s.language in item.audio and (scope is None or s.language in scope)
    ]
    if len({s.language for s in sources}) != 1:
        return None
    return min(sources, key=lambda s: (s.path is None, s.hi, s.id))


def plan_summary(planned: Counter[tuple[str, str]]) -> str:
    groups: list[str] = []
    for action in ("transcribe", "translate"):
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
    queue: Queue = field(init=False)
    granted: bool = field(init=False, default=False)
    # Dry-run actions by (action, language pair), summarized once per pass.
    planned: Counter[tuple[str, str]] = field(init=False, default_factory=Counter)

    def __post_init__(self) -> None:
        self.queue = Queue(self.db, self.instance.name)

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

    async def process(self, item: Item, remaining: int) -> int:
        # Reconcile queued jobs even if the item has left Wanted.
        if self.config.mode != "dry-run":
            for language in self.queue.reconcile(item):
                logger.info("%s · indexed %s", self.label(item.ref), language)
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
        now = time.time()
        extracting = source.language if source.path is None else None
        if extracting and self.config.mode != "dry-run":
            # Bazarr extracts to one shared filename. Wait until it has indexed
            # that external file before dispatching the remaining targets.
            if self.queue.pending_extraction(ref):
                return 0
            remaining = 1
        queued = 0
        for target in targets:
            if target == source.language or queued >= remaining:
                continue
            if self.config.mode == "dry-run":
                logger.debug("%s · would translate %s → %s", label, source.language, target)
                self.planned["translate", f"{source.language}→{target}"] += 1
                continue
            # A 204 acknowledges enqueue only. Persist before sending, even if the
            # connection is lost before we see the acknowledgement.
            if self.queue.remember(item, "translate", target, now + 3600, extracting=extracting):
                logger.info("%s · requesting translation %s → %s", label, source.language, target)
                queued += 1
                try:
                    await self.api.translate(ref, source, target)
                except UNSENT:
                    forget(self.db, self.instance.name, ref.kind, ref.id, target)
                    raise
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning(
                        "%s · %s translation unconfirmed · %s · check Bazarr jobs before clearing",
                        label,
                        target,
                        failure_summary(exc),
                    )
        return queued

    async def _transcribe(self, item: Item) -> int:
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
        if language not in item.missing:
            logger.debug("%s · Bazarr does not request %s source subtitles", label, language)
            return 0
        scope = self.sources()
        # Without a single eligible source today, a transcript feeds translation only if
        # no other in-scope subtitle language is indexed.
        others = {
            s.language
            for s in item.subtitles
            if not s.forced and s.language in item.audio and (scope is None or s.language in scope)
        } - {language}
        feeds = (scope is None or language in scope) and not others
        if language not in self.targets(item) and not feeds:
            logger.debug("%s · %s would fill no target or translation source", label, language)
            return 0
        if self.config.mode == "dry-run":
            logger.debug("%s · would seek %s transcription after grace", label, language)
            self.planned["transcribe", language] += 1
            return 0

        # Give normal Bazarr provider searches a head start. Never hold a transaction
        # while waiting on Bazarr or while it calls back into /asr.
        _ = self.queue.remember(item, "source", language, now + self.config.grace_seconds)
        due = self.queue.due(ref, language, now)
        if due is None or budget.active(self.db, now):
            return 0
        limits = self.config.limits
        permit = profile_for(language, default_captions()).permit_key(item.path)
        if limits is None or not budget.eligible(self.db, permit, limits, now):
            logger.debug("%s · no automatic headroom or path unavailable", label)
            return 0
        with jobs.exclusive_job() as idle:
            if not idle:
                return 0

        try:
            return await self._search(item, language, due[0], permit, limits)
        except httpx.HTTPError, ValueError:
            self.queue.defer(ref, language, time.time())
            raise

    async def _search(
        self, item: Item, language: str, prior_score: int | None, permit: str, limits: budget.Limits
    ) -> int:
        ref = item.ref
        label = self.label(ref)
        candidates = await self.api.candidates(item, language)
        # Provider search can be slow and can itself refresh the index.
        if await self.api.items([ref]) != [item]:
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
                return 1
            self.queue.defer(ref, language, time.time())
            with self.db:
                _ = self.db.execute("BEGIN IMMEDIATE")
                now = time.time()
                if (
                    budget.active(self.db, now)
                    or not budget.eligible(self.db, permit, limits, now)
                    or not budget.authorize(self.db, permit, now)
                ):
                    logger.debug("%s · transcription authorization unavailable", label)
                    return 1
        logger.info("%s · requesting %s transcription via Bazarr", label, language)
        self.granted = True
        await self.api.download(ref, token)
        return 1

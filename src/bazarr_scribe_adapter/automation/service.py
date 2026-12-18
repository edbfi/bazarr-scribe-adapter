"""Run one polling loop per shared state directory and isolate failures by instance."""

import asyncio
import fcntl
import logging
import os
import sqlite3
import time
from contextlib import AsyncExitStack, closing
from typing import TYPE_CHECKING

import httpx

from bazarr_scribe_adapter.automation import lifecycle, queue
from bazarr_scribe_adapter.automation.client import Bazarr
from bazarr_scribe_adapter.automation.lingarr import Lingarr
from bazarr_scribe_adapter.automation.worker import (
    SCANS,
    THROTTLED,
    UNSENT,
    Worker,
    failure_summary,
    plan_summary,
)
from bazarr_scribe_adapter.settings import STATE_DIR
from bazarr_scribe_adapter.storage.jobs import connect

if TYPE_CHECKING:
    from bazarr_scribe_adapter.automation.models import Item, Kind, Ref
    from bazarr_scribe_adapter.settings import Instance, Settings

logger = logging.getLogger(__name__)
PAGE = 50
# Limit new remote jobs per pass, even on a large initial backlog.
BATCH = 8
KINDS: tuple[Kind, ...] = ("episode", "movie")


async def run(config: Settings) -> None:
    while True:
        try:
            await _lead(config)
        except Exception as exc:
            # The optional worker shares the gateway lifespan. Keep it alive
            # on setup failures while letting cancellation stop the task.
            logger.error(
                "Automation unavailable · retrying in %ds · %s",
                config.interval_seconds,
                failure_summary(exc),
            )
            await asyncio.sleep(config.interval_seconds)


async def _lead(config: Settings) -> None:
    state = STATE_DIR
    await asyncio.to_thread(state.mkdir, parents=True, exist_ok=True)
    with (state / "automation.lock").open("a+b") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(config.interval_seconds)
        logger.info(
            "Automation started · %s · %d instance(s) · interval %ds",
            config.mode,
            len(config.instances),
            config.interval_seconds,
        )
        # Default languages also scope translation sources unless set per instance.
        if (
            "SCRIBE_LANGUAGES" not in os.environ
            and config.languages is None
            and (config.mode != "translate" or any(not i.sources for i in config.instances))
        ):
            logger.warning(
                "Default languages enabled · set SCRIBE_LANGUAGES to restrict transcription "
                + "and default translation sources"
            )
        with closing(connect()) as db:
            queue.initialize(db)
            lifecycle.initialize(db)
            _ = db.execute("PRAGMA busy_timeout=100")
            schedule: list[tuple[Instance, Kind]] = [
                (instance, kind) for instance in config.instances for kind in KINDS
            ]
            first = 0
            while True:
                # The next available grant goes to the queue after the last
                # recipient, even if several intervening passes found it busy.
                granted = held = False
                for index in range(first, first + len(schedule)):
                    instance, kind = schedule[index % len(schedule)]
                    took, waited = await _scan(config, instance, kind, db)
                    held |= waited
                    if took:
                        first = (index + 1) % len(schedule)
                        granted = True
                if not granted and not held:
                    # No queue waited for a grant. Translation slots go to whichever queue
                    # scans first, so take turns.
                    first = (first + 1) % len(schedule)
                # A Bazarr that throttled translations this pass may take them again.
                THROTTLED.clear()
                await asyncio.sleep(config.interval_seconds)


async def _scan(
    config: Settings, instance: Instance, kind: Kind, db: sqlite3.Connection
) -> tuple[bool, bool]:
    """Whether the queue took a grant, and whether it found the job slot busy."""
    worker = None
    try:
        key = (await asyncio.to_thread(instance.key_file.read_text, encoding="utf-8")).strip()
        if not key or not key.isascii() or not key.isprintable():
            raise ValueError("invalid Bazarr key")
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=instance.url + "/api/",
                    headers={"X-API-KEY": key},
                    timeout=httpx.Timeout(90, connect=5),
                    trust_env=False,
                )
            )
            worker = Worker(config, instance, Bazarr(client), db)
            if config.mode != "dry-run":
                await _connect_lingarr(worker, stack)
            await scan(worker, kind)
    except Exception as exc:
        # Isolate a broken instance without losing this pass's grant rotation.
        logger.warning("%s · %s scan deferred · %s", instance.name, kind, failure_summary(exc))
    # A finished scan, even a failed one, had its chance at a probe held for it, including
    # a hold it started itself.
    SCANS[instance.name, kind] = time.time()
    # A late reconciliation error cannot undo a grant already committed.
    return (worker is not None and worker.granted, worker is not None and worker.held)


async def _connect_lingarr(worker: Worker, stack: AsyncExitStack) -> None:
    """Read Lingarr with the address and key Bazarr itself uses."""
    try:
        translator = await worker.api.translator()
    except UNSENT:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        # Assume Lingarr, which the worker supports, but treat it as unreadable.
        worker.uses_lingarr = True
        logger.warning(
            "%s · cannot read Bazarr's translator settings · %s",
            worker.instance.name,
            failure_summary(exc),
        )
        return
    worker.uses_lingarr = translator is not None
    if translator is None:
        # Without Lingarr no outcome could ever close a breaker it opened.
        worker.lifecycle.success()
        return
    url = worker.instance.lingarr_url or str(translator.url)
    client = await stack.enter_async_context(
        httpx.AsyncClient(
            base_url=url + "/api/",
            headers={"X-Api-Key": translator.token} if translator.token else {},
            timeout=httpx.Timeout(30, connect=5),
            trust_env=False,
        )
    )
    worker.lingarr = Lingarr(client)


async def scan(worker: Worker, kind: Kind) -> None:
    wanted: list[Ref] = []
    while True:
        refs, total = await worker.api.wanted(kind, len(wanted), PAGE)
        wanted.extend(refs)
        if not refs or len(wanted) >= total:
            break

    wanted = list(dict.fromkeys(wanted))
    if worker.config.mode != "dry-run":
        worker.queue.schedule(kind, wanted)
        await worker.observe()
        # Settle every tracked translation, even those that left Wanted, before planning
        # new ones, so finished work frees its slot and a failing backend pauses this pass.
        settled: list[Item] = []
        gone: set[Ref] = set()
        for tracked_kind in KINDS:
            tracked = sorted(worker.lifecycle.outstanding(tracked_kind), key=lambda ref: ref.id)
            for offset in range(0, len(tracked), PAGE):
                items, missing = await worker.api.lookup(tracked[offset : offset + PAGE])
                settled += items
                gone |= missing
        for item in settled:
            worker.reconcile(item)
        worker.lifecycle.settle(worker.seen, time.time())
        # Rows Lingarr had a request for settle only now. Forget what is done this pass.
        for item in settled:
            worker.reconcile(item)
        worker.lifecycle.prune(gone)
        worker.plan()
    count = attempts = 0
    for offset in range(0, len(wanted), PAGE):
        if attempts >= BATCH:
            break
        refs = wanted[offset : offset + PAGE]
        for item in await worker.api.items(refs):
            try:
                attempts += await worker.process(item, BATCH - attempts)
            except UNSENT as exc:
                logger.warning(
                    "%s · cannot reach Bazarr · %s", worker.label(item.ref), failure_summary(exc)
                )
                return
            except (ValueError, httpx.HTTPError, sqlite3.Error, OSError) as exc:
                attempts += 1
                logger.warning(
                    "%s · action deferred · %s", worker.label(item.ref), failure_summary(exc)
                )
            count += 1
    if worker.config.mode != "dry-run":
        try:
            await worker.probe_fallback()
        except UNSENT as exc:
            logger.warning(
                "%s · cannot reach Bazarr · %s", worker.instance.name, failure_summary(exc)
            )
    if worker.config.mode == "dry-run":
        # One line per pass. Per-item plans are logged at DEBUG.
        logger.info(
            "%s · %ss · dry run · inspected %d · %s",
            worker.instance.name,
            kind,
            count,
            plan_summary(worker.planned),
        )
        return
    logger.debug(
        "%s · %ss · inspected %d · attempted %d", worker.instance.name, kind, count, attempts
    )

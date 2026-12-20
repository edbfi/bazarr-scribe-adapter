"""Answer Bazarr's language check from the cache or from short funded excerpts.

Bazarr's WhisperAI provider asks for the language of audio without a usable tag. It
reads ``language_code`` and remembers the answer for the life of its provider pool:

- An enabled Whisper code, such as ``tr``, offers a Scribe transcription for it.
- ``und`` means the language was checked but is not one the adapter transcribes, or
  Scribe was unsure. Bazarr offers no transcription.
- An empty code means no check was funded or it failed. Bazarr offers no transcription.
"""

import json
import logging
import time
from contextlib import closing, contextmanager, nullcontext
from typing import TYPE_CHECKING

from litestar import MediaType, Response

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.automation import queue
from bazarr_scribe_adapter.profiles import (
    configured_languages,
    default_captions,
    enabled_language,
    profile_for,
)
from bazarr_scribe_adapter.scribe import pcm, pool, speech
from bazarr_scribe_adapter.scribe.detect import Detection, identify
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.storage import budget, detections, jobs
from bazarr_scribe_adapter.storage.jobs import connect

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Generator
    from typing import BinaryIO

    from bazarr_scribe_adapter.profiles import Profile

logger = logging.getLogger(__name__)
PCM_BYTES_PER_SECOND = 16_000 * 2
UNCHECKED = ""
# Wait up to two seconds for job.lock before deferring a check.
LOCK_TRIES = 20
LOCK_WAIT_SECONDS = 0.1
UNSUPPORTED = "und"


def language_response(code: str) -> Response[str]:
    body = json.dumps({"detected_language": code, "language_code": code})
    return Response(body, media_type=MediaType.JSON)


def _code(found: Detection | None) -> str:
    if found is None:
        return UNCHECKED
    if not found.confident:
        return UNSUPPORTED
    return enabled_language(found.language) or UNSUPPORTED


def detect_audio(audio: BinaryIO, size: int, digest: bytes, video_file: str) -> Response[str]:
    fingerprint = digest.hex()
    duration = size / PCM_BYTES_PER_SECOND
    label = f"Audio {fingerprint[:12]}"
    captions = default_captions()
    profiles = [profile_for(language, captions) for language in configured_languages()]

    with detections.exclusive(), closing(connect()) as conn:
        if detections.changed(conn, video_file, fingerprint):
            # New audio waits for its own grace, not the one the old audio began. The
            # change, its grant revocations and the restart commit together.
            queue.audio_changed(conn, video_file, fingerprint)
        detections.seen(conn, video_file, fingerprint)
        found = detections.cached(conn, fingerprint)
        if found is not None and found.confident:
            logger.info("%s · language %s · cache hit", label, found.language)
            detections.answered(conn, video_file, fingerprint, time.time())
            _promote(conn, video_file, fingerprint, found)
            return language_response(_code(found))
        # Paid checks share job.lock with /asr, so they never meet on an account while a
        # request is in flight. A transcription may run for hours, so do not wait for it.
        # A pending transcription grant expects its upload next. Leave job.lock free for it.
        pending = budget.active(conn, time.time())
        with nullcontext(False) if pending else _briefly_exclusive() as idle:
            if idle and not budget.active(conn, time.time()):
                found = _check(conn, audio, fingerprint, video_file, duration, profiles, found)
            else:
                logger.info("%s · language check deferred · a transcription is pending", label)
        _promote(conn, video_file, fingerprint, found)
    return language_response(_code(found))


def _promote(
    conn: sqlite3.Connection, video_file: str, fingerprint: str, found: Detection | None
) -> None:
    """Let the worker reach the file's items first, even after its own request timed out.

    Only for a language Bazarr can use. Bazarr gets no language for another one.
    """
    if _code(found) in (UNCHECKED, UNSUPPORTED) or settings.load_settings().mode != "automatic":
        return
    # The answer is for this audio. Other audio recorded for the path meanwhile waits, so
    # check and promote in one write transaction.
    queue.initialize(conn)
    with conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        if not detections.changed(conn, video_file, fingerprint):
            queue.promote_file(conn, video_file, time.time())


@contextmanager
def _briefly_exclusive() -> Generator[bool]:
    """Take job.lock, riding out the worker's brief holds but not a transcription."""
    for _ in range(LOCK_TRIES):
        with jobs.exclusive_job() as idle:
            if idle:
                yield True
                return
        time.sleep(LOCK_WAIT_SECONDS)
    yield False


def _check(
    conn: sqlite3.Connection,
    audio: BinaryIO,
    fingerprint: str,
    video_file: str,
    duration: float,
    profiles: list[Profile],
    found: Detection | None,
) -> Detection | None:
    """Pay for a check if something funds it. The caller holds both locks."""
    label = f"Audio {fingerprint[:12]}"
    with conn:
        _ = conn.execute("BEGIN IMMEDIATE")
        if detections.changed(conn, video_file, fingerprint):
            # Other audio was recorded for the path while this check waited. Its grants,
            # marks and answers are its own.
            logger.info("%s · language check skipped · the path has newer audio", label)
            return found
        now = time.time()
        funding = detections.fund(conn, fingerprint, video_file, duration, profiles, now)
        # Read in the same transaction, so a mark added or spent meanwhile cannot skew it.
        starved = funding is None and detections.starved(conn, video_file, now)
    if funding is None:
        if starved:
            # A grant or mark waits for room in the budget.
            logger.warning(
                "%s · %.1fs · language check declined · budget exceeded", label, duration
            )
        else:
            logger.info(
                "%s · %.1fs · language check declined · no permit or grant", label, duration
            )
        return found
    if funding.metered and detections.attempted(conn, video_file):
        # Only an operator permit pays to check the same audio again.
        logger.info("%s · reusing the earlier language check", label)
        return found

    sent = 0
    for attempt, ranges in enumerate(speech.plans(audio)):
        samples = sum(end - first for first, end in ranges)
        excerpt = speech.excerpt(audio, ranges)
        with conn:
            _ = conn.execute("BEGIN IMMEDIATE")
            sequence = detections.begin(
                conn, fingerprint, video_file, funding, samples, time.time()
            )
        if sequence is None:
            if not attempt:
                logger.warning("%s · language check declined · budget exceeded", label)
            break
        if sent:
            pool.wait_for_spacing()
        sent += 1
        try:
            result = identify(excerpt)
        except NotSubmitted as error:
            detections.finish(conn, fingerprint, sequence, "unsent")
            logger.warning("%s · language check not submitted · %s", label, error)
            break
        except ScribeError as error:
            detections.finish(conn, fingerprint, sequence, "failed")
            logger.warning("%s · language check failed · %s", label, error)
            break
        detections.finish(conn, fingerprint, sequence, "done", result)
        logger.info(
            "%s · language %s · probability %.2f · %.1fs checked",
            label,
            result.language or "none",
            result.probability,
            samples / pcm.SAMPLE_RATE,
        )
        found = result
        if result.confident:
            break
    if sent:
        # Bazarr may send the transcription at once. Let the account's request spacing
        # lapse before /asr can select it.
        pool.wait_for_spacing()
    return found

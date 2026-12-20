"""Turn a validated PCM upload into one cached or authorized subtitle response."""

import logging
from contextlib import closing
from typing import TYPE_CHECKING

from litestar import Response

from bazarr_scribe_adapter.automation import queue
from bazarr_scribe_adapter.profiles import format_subtitle
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.scribe.provider import load_response, transcribe
from bazarr_scribe_adapter.scribe.rendering import render_srt
from bazarr_scribe_adapter.scribe.repair import repair
from bazarr_scribe_adapter.scribe.validation import validate_srt
from bazarr_scribe_adapter.storage import detections, repairs
from bazarr_scribe_adapter.storage.jobs import (
    claim,
    clear_unbilled,
    connect,
    keep_delivered,
    settle,
)
from bazarr_scribe_adapter.storage.recovery import require_review_evidence

if TYPE_CHECKING:
    import sqlite3
    from typing import BinaryIO

    from bazarr_scribe_adapter.profiles import Profile

logger = logging.getLogger(__name__)
PCM_BYTES_PER_SECOND = 16_000 * 2


def subtitle_response(srt: str, output: str) -> Response[str]:
    media_type = "text/vtt" if output == "vtt" else "text/plain"
    return Response(format_subtitle(srt, output), media_type=media_type)


def _repair_and_render(
    conn: sqlite3.Connection,
    transcript: object,
    audio: BinaryIO,
    duration: float,
    profile: Profile,
    fingerprint: str,
    permit_key: str,
    *,
    metered: bool,
) -> str:
    ledger = repairs.Ledger(conn, fingerprint, profile, permit_key, duration, metered)
    srt = render_srt(repair(transcript, audio, duration, profile, ledger), duration, profile)
    validate_srt(srt, duration)
    return srt


def process_audio(
    audio: BinaryIO, size: int, digest: bytes, video_file: str, profile: Profile, output: str
) -> Response[str]:
    fingerprint = digest.hex()
    duration = size / PCM_BYTES_PER_SECOND

    with closing(connect()) as conn:
        # Bazarr may send replaced audio here first, as when it still remembers the old
        # audio's language. Record it, revoke the grants meant for the old audio and
        # restart the file's searches before claiming, so no grant chosen for the old
        # audio can pay for the new. Under the check lock where it can, so neither a
        # language check nor the worker's mark sees the change half made. This request
        # holds job.lock, which a check holding the check lock may wait for, so it waits
        # only briefly and otherwise goes ahead: the change is one transaction. When the
        # claim is then quickly refused or served from the cache, the check still gets
        # job.lock in time; a transcription keeps it, as it always has. A
        # path with no recorded audio is tagged, or untagged and never granted a
        # transcription, so a first language upload cannot race a claim that matters.
        if detections.replaced(conn, video_file, fingerprint):
            with detections.soon():
                if detections.replaced(conn, video_file, fingerprint):
                    queue.audio_changed(conn, video_file, fingerprint)
        elif detections.changed(conn, video_file, fingerprint):
            # The recorded audio's check found no language, so it chose nothing to revoke.
            # Record the audio Bazarr now sends, so the worker reads its transcripts and
            # checks it afresh.
            with conn:
                _ = detections.record(conn, video_file, fingerprint)
        claimed = claim(conn, fingerprint, video_file, duration, profile)
        if claimed.srt is not None:
            logger.info("Audio %s · %s · cache hit", fingerprint[:12], profile.language)
            return subtitle_response(claimed.srt, output)
        if claimed.status != 202:
            reason = (
                "prior submission needs review"
                if claimed.status == 409
                else "no valid permit or budget"
            )
            logger.warning(
                "Audio %s · %s · %.1fs · %s", fingerprint[:12], profile.language, duration, reason
            )
            return Response("", status_code=claimed.status)

        primary = None
        try:
            if claimed.repair:
                logger.info("Audio %s · repairing saved transcript", fingerprint[:12])
                path = repairs.primary_response(profile, fingerprint)
                if path is None:
                    raise ScribeError("saved primary response is unavailable")
                primary = load_response(path)
            else:
                primary = transcribe(audio, duration, profile, digest=digest)
            srt = _repair_and_render(
                conn,
                primary,
                audio,
                duration,
                profile,
                fingerprint,
                profile.permit_key(video_file),
                metered=claimed.metered,
            )
        except NotSubmitted as error:
            if primary is None and not claimed.repair:
                logger.warning("Scribe did not accept the job · authorization cleared")
                with conn:
                    clear_unbilled(conn, fingerprint, profile, video_file)
                return Response("", status_code=503)
            # Saved responses stay reusable. A fresh authorization retries repair only.
            logger.warning("Timing repair not submitted · %s", error)
            if claimed.recheck:
                keep_delivered(conn, fingerprint, profile)
            else:
                settle(conn, fingerprint, profile, None)
            return Response("", status_code=503)
        except Exception as error:
            try:
                require_review_evidence(profile, fingerprint)
            except OSError, ValueError:
                reason = "no verified complete response; check provider usage"
            else:
                reason = "saved provider response available for review"
            logger.warning("Scribe request failed for audio %s: %s", fingerprint, reason)
            # ScribeError messages are short and safe. Other errors may carry private detail.
            detail = str(error) if isinstance(error, ScribeError) else type(error).__name__
            logger.warning("Audio %s · %s", fingerprint[:12], detail)
            if claimed.recheck:
                logger.warning("Audio %s · cached subtitle kept", fingerprint[:12])
                keep_delivered(conn, fingerprint, profile)
                return Response("", status_code=502)
            with conn:
                repairs.block(conn, fingerprint, profile, type(error).__name__)
            settle(conn, fingerprint, profile, None)
            return Response("", status_code=502)

        settle(conn, fingerprint, profile, srt)
        logger.info(
            "Audio %s · %s · %.1fs · transcription saved",
            fingerprint[:12],
            profile.language,
            duration,
        )
        return subtitle_response(srt, output)

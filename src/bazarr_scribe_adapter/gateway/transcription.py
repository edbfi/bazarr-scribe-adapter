"""Turn a validated PCM upload into one cached or authorized subtitle response."""

import logging
from contextlib import closing
from typing import TYPE_CHECKING

from litestar import Response

from bazarr_scribe_adapter.profiles import format_subtitle
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.scribe.provider import transcribe
from bazarr_scribe_adapter.storage.jobs import claim, clear_unbilled, connect, settle
from bazarr_scribe_adapter.storage.recovery import require_review_evidence

if TYPE_CHECKING:
    from typing import BinaryIO

    from bazarr_scribe_adapter.profiles import Profile

logger = logging.getLogger(__name__)
PCM_BYTES_PER_SECOND = 16_000 * 2


def subtitle_response(srt: str, output: str) -> Response[str]:
    media_type = "text/vtt" if output == "vtt" else "text/plain"
    return Response(format_subtitle(srt, output), media_type=media_type)


def process_audio(
    audio: BinaryIO, size: int, digest: bytes, video_file: str, profile: Profile, output: str
) -> Response[str]:
    fingerprint = digest.hex()
    duration = size / PCM_BYTES_PER_SECOND

    with closing(connect()) as conn:
        status, srt = claim(conn, fingerprint, video_file, duration, profile)
        if srt is not None:
            logger.info("Audio %s · %s · cache hit", fingerprint[:12], profile.language)
            return subtitle_response(srt, output)
        if status != 202:
            reason = (
                "prior submission needs review" if status == 409 else "no valid permit or budget"
            )
            logger.warning(
                "Audio %s · %s · %.1fs · %s", fingerprint[:12], profile.language, duration, reason
            )
            return Response("", status_code=status)

        try:
            srt = transcribe(audio, duration, profile, digest=digest)
            if not srt.strip():
                raise ScribeError("empty_result")
        except NotSubmitted:
            logger.warning("Scribe did not accept the job · authorization cleared")
            with conn:
                clear_unbilled(conn, fingerprint, profile, video_file)
            return Response("", status_code=503)
        except Exception:
            try:
                require_review_evidence(profile, fingerprint)
            except OSError, ValueError:
                reason = "no verified complete response; check provider usage"
            else:
                reason = "saved provider response available for review"
            logger.warning("Scribe request failed for audio %s: %s", fingerprint, reason)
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

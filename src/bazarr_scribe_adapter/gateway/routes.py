"""Litestar handlers for Bazarr's WhisperAI requests and local readiness."""

import logging
import os
import sqlite3
from typing import TYPE_CHECKING, cast

from anyio.to_thread import run_sync
from litestar import Request, Response, post, route
from litestar.datastructures import State
from litestar.exceptions import HTTPException

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.gateway.detection import detect_audio
from bazarr_scribe_adapter.gateway.transcription import PCM_BYTES_PER_SECOND, process_audio
from bazarr_scribe_adapter.gateway.upload import InvalidUpload, UploadTooLarge, read_audio_upload
from bazarr_scribe_adapter.profiles import (
    configured_languages,
    default_captions,
    parse_captions,
    profile_for,
)
from bazarr_scribe_adapter.storage import jobs

if TYPE_CHECKING:
    from litestar.datastructures import MultiDict

GatewayRequest = Request[None, None, State]
logger = logging.getLogger(__name__)

MAX_PCM_BYTES = PCM_BYTES_PER_SECOND * jobs.MAX_SECONDS
MIN_PCM_BYTES = PCM_BYTES_PER_SECOND // 10
UPLOAD_TIMEOUT_SECONDS = 300
MULTIPART_OVERHEAD = 16 * 1024


@route("/status", http_method=["GET", "HEAD"])
async def status() -> dict[str, str]:
    return {"version": "ElevenLabs Scribe v3 adapter"}


@route("/healthz", http_method=["GET", "HEAD"])
async def healthz() -> Response[str]:
    try:
        _ = configured_languages()
        _ = default_captions()
        config = settings.load_settings()
    except ValueError:
        return Response("", status_code=503)
    keys = [account.key_file for account in config.accounts] or [
        config.key_file or settings.KEY_PATH
    ]
    ready = (
        any(key.is_file() and os.access(key, os.R_OK) for key in keys)
        and settings.STATE_DIR.is_dir()
        and os.access(settings.STATE_DIR, os.W_OK | os.X_OK)
    )
    return Response("", status_code=200 if ready else 503)


@post("/detect-language", status_code=200, request_max_body_size=None)
async def detect_language(request: GatewayRequest) -> Response[str]:
    params = cast("MultiDict[str]", request.query_params)
    video_file = params.get("video_file", "")
    if (
        any(len(params.getall(name, ())) != 1 for name in ("encode", "video_file"))
        or params.get("encode") != "false"
        or not video_file.startswith("/")
        or not request.headers.get("content-type", "").lower().startswith("multipart/form-data;")
    ):
        return Response("", status_code=400)
    try:
        declared_size = int(request.headers.get("content-length", "0"))
    except ValueError:
        return Response("", status_code=400)
    if declared_size > MAX_PCM_BYTES + MULTIPART_OVERHEAD:
        return Response("", status_code=413)

    try:
        async with read_audio_upload(
            request,
            max_pcm_bytes=MAX_PCM_BYTES,
            multipart_overhead=MULTIPART_OVERHEAD,
            timeout_seconds=UPLOAD_TIMEOUT_SECONDS,
        ) as (audio, size, digest):
            if size < MIN_PCM_BYTES or size % 2:
                return Response("", status_code=400)
            return await run_sync(detect_audio, audio, size, digest, video_file)
    except TimeoutError:
        return Response("", status_code=408)
    except UploadTooLarge:
        return Response("", status_code=413)
    except InvalidUpload, ValueError:
        return Response("", status_code=400)
    except sqlite3.Error:
        return Response("", status_code=503)
    except Exception as error:
        logger.warning("Language check failed: %s", type(error).__name__)
        return Response("", status_code=500)


@post("/asr", status_code=200, request_max_body_size=None)
async def asr(request: GatewayRequest) -> Response[str]:
    # HTTP query parameters are decoded strings, including repeated values.
    params = cast("MultiDict[str]", request.query_params)
    video_file = params.get("video_file", "")
    language = params.get("language", "")
    output = params.get("output", "")
    if (
        any(
            len(params.getall(name, ())) != 1
            for name in ("task", "language", "output", "encode", "video_file")
        )
        or params.get("task") != "transcribe"
        or output not in ("srt", "vtt")
        or len(params.getall("captions", ())) > 1
        or params.get("encode") != "false"
        or not video_file.startswith("/")
        or not request.headers.get("content-type", "").lower().startswith("multipart/form-data;")
    ):
        return Response("", status_code=400)

    try:
        captions_arg = params.get("captions")
        captions = default_captions() if captions_arg is None else parse_captions(captions_arg)
        profile = profile_for(language, captions)
        declared_size = int(request.headers.get("content-length", "0"))
    except ValueError:
        return Response("", status_code=400)
    if declared_size > MAX_PCM_BYTES + MULTIPART_OVERHEAD:
        return Response("", status_code=413)

    try:
        with jobs.exclusive_job() as acquired:
            if not acquired:
                logger.warning("Audio declined · another job is active")
                return Response("", status_code=503)
            async with read_audio_upload(
                request,
                max_pcm_bytes=MAX_PCM_BYTES,
                multipart_overhead=MULTIPART_OVERHEAD,
                timeout_seconds=UPLOAD_TIMEOUT_SECONDS,
            ) as (audio, size, digest):
                if size < MIN_PCM_BYTES or size % 2:
                    return Response("", status_code=400)
                return await run_sync(
                    process_audio, audio, size, digest, video_file, profile, output
                )
    except TimeoutError:
        return Response("", status_code=408)
    except UploadTooLarge:
        return Response("", status_code=413)
    except InvalidUpload:
        return Response("", status_code=400)
    except sqlite3.Error:
        return Response("", status_code=503)
    except Exception as error:
        logger.warning("Scribe request failed: %s", type(error).__name__)
        return Response("", status_code=500)


def empty_error(_request: GatewayRequest, exc: Exception) -> Response[str]:
    return Response("", status_code=exc.status_code if isinstance(exc, HTTPException) else 500)


# Litestar otherwise adds a successful OPTIONS handler to each route.
@route(["/status", "/healthz", "/detect-language", "/asr"], http_method="OPTIONS", status_code=405)
async def unsupported_options() -> bytes:
    return b""

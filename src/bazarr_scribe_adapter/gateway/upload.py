"""Bound multipart uploads, hashing only PCM bytes as they enter the spool."""

import asyncio
import hashlib
from contextlib import aclosing, asynccontextmanager, suppress
from tempfile import SpooledTemporaryFile
from typing import TYPE_CHECKING, cast

from litestar.exceptions import InternalServerException
from multipart import (  # pyright: ignore[reportMissingTypeStubs]  # multipart has no bundled type stubs
    MultipartSegment,
    ParserError,
    ParserLimitReached,
    PushMultipartParser,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from typing import BinaryIO

    from litestar import Request
    from litestar.datastructures import State


SPOOL_MAX_BYTES = 1024 * 1024
PARSE_CHUNK_BYTES = 256 * 1024


class InvalidUpload(ValueError):
    pass


class UploadTooLarge(ValueError):
    pass


async def _write_to_disk(audio: SpooledTemporaryFile[bytes], payload: bytes) -> None:
    # Keep the spool open until the worker finishes, even when the timeout or
    # request task is cancelled while a disk write is in progress.
    write = asyncio.create_task(asyncio.to_thread(audio.write, payload))
    try:
        _ = await asyncio.shield(write)
    except asyncio.CancelledError:
        with suppress(OSError):
            while not write.cancelled():
                try:
                    _ = await asyncio.shield(write)
                    break
                except asyncio.CancelledError:
                    continue
        raise


async def _read_multipart_audio(
    request: Request[None, None, State],
    audio: SpooledTemporaryFile[bytes],
    max_pcm_bytes: int,
    multipart_overhead: int,
) -> tuple[int, bytes]:
    media_type, params = request.content_type
    boundary = params.get("boundary", "")
    if media_type != "multipart/form-data" or not 0 < len(boundary) <= multipart_overhead:
        raise InvalidUpload("invalid multipart boundary")

    digest = hashlib.sha256()
    received = size = 0
    has_file = False

    try:
        parser = PushMultipartParser(
            boundary,
            max_segment_count=1,
            header_charset="latin-1",
        )
        async with aclosing(request.stream()) as stream:
            async for chunk in stream:
                received += len(chunk)
                if received > max_pcm_bytes + multipart_overhead:
                    raise UploadTooLarge("multipart request exceeds size limit")
                # The ASGI server may deliver a single large chunk. Limit the
                # temporary copies and spool writes the parser can cause.
                for offset in range(0, len(chunk), PARSE_CHUNK_BYTES):
                    for event in parser.parse(chunk[offset : offset + PARSE_CHUNK_BYTES]):
                        if isinstance(event, MultipartSegment):
                            if event.name != "audio_file" or event.filename is None:
                                raise InvalidUpload("expected an audio_file file part")
                            has_file = True
                        elif event is not None:
                            size += len(event)
                            if size > max_pcm_bytes:
                                raise UploadTooLarge("audio exceeds size limit")
                            digest.update(event)
                            if size > SPOOL_MAX_BYTES:
                                await _write_to_disk(audio, event)
                            else:
                                _ = audio.write(event)
                    # Observe the upload deadline even when receive() returned data
                    # without yielding to the event loop.
                    await asyncio.sleep(0)
        parser.close()
    except (InternalServerException, ParserError, ParserLimitReached) as error:
        raise InvalidUpload("invalid or incomplete multipart upload") from error
    if not has_file:
        raise InvalidUpload("missing audio_file")
    return size, digest.digest()


@asynccontextmanager
async def read_audio_upload(
    request: Request[None, None, State],
    *,
    max_pcm_bytes: int,
    multipart_overhead: int,
    timeout_seconds: float,
) -> AsyncGenerator[tuple[BinaryIO, int, bytes]]:
    with SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES, mode="w+b") as audio:
        async with asyncio.timeout(timeout_seconds):
            size, digest = await _read_multipart_audio(
                request, audio, max_pcm_bytes, multipart_overhead
            )
        _ = audio.seek(0)
        # BinaryIO is nominal in typeshed. A binary spool provides that file API
        # in both its memory-backed and disk-backed states.
        yield cast("BinaryIO", cast("object", audio)), size, digest

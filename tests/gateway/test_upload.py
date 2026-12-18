import asyncio
import tempfile
import threading
from typing import TYPE_CHECKING, BinaryIO, final
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient, Request, Response

from bazarr_scribe_adapter import app
from bazarr_scribe_adapter.gateway import routes, transcription
from bazarr_scribe_adapter.storage import jobs

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from bazarr_scribe_adapter.profiles import Profile

from .case import ASR_PARAMS, PCM, SRT, TURKISH, VIDEO, GatewayCase, transcript


@final
class UploadTests(GatewayCase):
    async def stream_upload(self, prepared: Request, body: AsyncIterator[bytes]) -> Response:
        transport = ASGITransport(app=app.app)  # pyright: ignore[reportArgumentType]  # httpx models ASGI messages as untyped mappings
        async with AsyncClient(transport=transport) as client:
            request = client.build_request(
                "POST",
                prepared.url,
                content=body,
                headers={"content-type": prepared.headers["content-type"]},
            )
            self.assertNotIn("content-length", request.headers)
            return await client.send(request)

    def test_audio_larger_than_framework_default_body_limit_is_accepted(self) -> None:
        pcm = bytes(11 * 1024 * 1024)
        seconds = len(pcm) / transcription.PCM_BYTES_PER_SECOND

        def transcribe(audio: BinaryIO, duration: float, _profile: Profile) -> object:
            self.assertEqual(audio.read(), pcm)
            self.assertEqual(duration, seconds)
            return transcript("Merhaba")

        self.provider.respond = transcribe
        jobs.arm(VIDEO, seconds)
        response = self.asr(pcm)
        self.assertEqual((response.status_code, response.text), (200, SRT))
        self.assertEqual(self.provider.calls, [TURKISH])

    def test_streamed_size_cap_without_content_length(self) -> None:
        request = self.client.build_request(
            "POST", "/asr", params=ASR_PARAMS, files={"audio_file": bytes(32_000)}
        )
        body = request.read()

        async def chunks() -> AsyncIterator[bytes]:
            yield body[:8]
            yield body[8:]

        with patch.object(routes, "MAX_PCM_BYTES", 8):
            response = asyncio.run(self.stream_upload(request, chunks()))
        self.assertEqual((response.status_code, response.content), (413, b""))
        self.assertEqual(self.provider.calls, [])

    def test_stalled_upload_closes_partial_file_and_preserves_permit(self) -> None:
        jobs.arm(VIDEO, 2)
        prepared = self.client.build_request(
            "POST", "/asr", params=ASR_PARAMS, files={"audio_file": PCM}
        )
        partial = prepared.read()[:512]

        async def stalled() -> AsyncIterator[bytes]:
            yield partial
            _ = await asyncio.Event().wait()

        with tempfile.SpooledTemporaryFile(mode="w+b") as spool:
            with (
                patch(
                    "bazarr_scribe_adapter.gateway.upload.SpooledTemporaryFile", return_value=spool
                ),
                patch.object(routes, "UPLOAD_TIMEOUT_SECONDS", 0.05),
            ):
                response = asyncio.run(self.stream_upload(prepared, stalled()))
            self.assertTrue(spool.closed)
        self.assertEqual((response.status_code, response.content), (408, b""))
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.asr().text, SRT)

    def test_cancelling_disk_write_keeps_spool_open_until_write_finishes(self) -> None:
        prepared = self.client.build_request(
            "POST", "/asr", params=ASR_PARAMS, files={"audio_file": PCM}
        )

        async def chunks() -> AsyncIterator[bytes]:
            yield prepared.read()

        async def cancel_during_write() -> None:
            loop = asyncio.get_running_loop()
            writing = asyncio.Event()
            finish = threading.Event()
            with tempfile.SpooledTemporaryFile(max_size=1, mode="w+b") as spool:
                spool.rollover()
                write = spool.write

                def blocked_write(data: bytes) -> int:
                    _ = loop.call_soon_threadsafe(writing.set)
                    if not finish.wait(5):
                        raise TimeoutError("test did not release disk writer")
                    return write(data)

                with (
                    patch("bazarr_scribe_adapter.gateway.upload.SPOOL_MAX_BYTES", 1),
                    patch(
                        "bazarr_scribe_adapter.gateway.upload.SpooledTemporaryFile",
                        return_value=spool,
                    ),
                    patch.object(spool, "write", blocked_write),
                ):
                    request = asyncio.create_task(self.stream_upload(prepared, chunks()))
                    try:
                        _ = await asyncio.wait_for(writing.wait(), timeout=5)
                        _ = request.cancel()
                        await asyncio.sleep(0)
                        self.assertFalse(spool.closed)
                        self.assertFalse(request.done())
                    finally:
                        finish.set()
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await request
                    self.assertTrue(spool.closed)

        asyncio.run(cancel_during_write())
        self.assertEqual(self.provider.calls, [])

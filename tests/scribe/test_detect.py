import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, override
from unittest.mock import patch

import httpx

from bazarr_scribe_adapter.scribe import detect, provider
from bazarr_scribe_adapter.scribe.detect import Detection
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError

if TYPE_CHECKING:
    from collections.abc import Callable

EXCERPT = b"\x01\x00" * 16_000


class IdentifyTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = directory / "key"
        _ = key.write_text("fake-api-key\n", encoding="utf-8")
        _ = self.enterContext(patch("bazarr_scribe_adapter.scribe.pool._SPACING", 0.0))
        _ = self.enterContext(patch.object(provider, "KEY_PATH", key))
        _ = self.enterContext(patch.object(provider, "REVIEW_DIR", directory / "review"))
        _ = self.enterContext(patch.object(detect, "REVIEW_DIR", directory / "review"))

    def identify(self, handler: Callable[[httpx.Request], httpx.Response]) -> Detection:
        client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
        try:
            with patch.object(httpx, "Client", return_value=client):
                return detect.identify(EXCERPT)
        finally:
            client.close()

    def test_posts_excerpt_without_language(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            body = request.read()
            self.assertEqual(request.headers["xi-api-key"], "fake-api-key")
            for field, value in {
                "model_id": "scribe_v3",
                "file_format": "pcm_s16le_16",
                "timestamps_granularity": "none",
                "tag_audio_events": "false",
                "diarize": "false",
            }.items():
                self.assertIn(f'name="{field}"\r\n\r\n{value}'.encode(), body)
            self.assertNotIn(b'name="language_code"', body)
            self.assertIn(EXCERPT, body)
            return httpx.Response(
                200, json={"language_code": "TUR", "language_probability": 0.97, "text": "…"}
            )

        found = self.identify(handler)
        self.assertEqual(found, Detection("tur", 0.97))
        self.assertTrue(found.confident)

    def test_throttling_is_unbilled_and_errors_may_be_billed(self) -> None:
        with self.assertRaises(ScribeError) as raised:
            _ = self.identify(lambda _r: httpx.Response(500))
        self.assertNotIsInstance(raised.exception, NotSubmitted)
        with self.assertRaises(NotSubmitted):
            _ = self.identify(self.refuse)
        # Throttling also cools the account down for later requests.
        throttled = {"detail": {"code": "rate_limit_exceeded"}}
        with self.assertRaises(NotSubmitted):
            _ = self.identify(lambda _r: httpx.Response(429, json=throttled))

    @staticmethod
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def test_responses_without_a_usable_language_are_uncertain(self) -> None:
        for body, expected in (
            (b'{"language_code": "tr", "language_probability": 0.5}', Detection("tr", 0.5)),
            (b'{"language_code": "tur", "language_probability": true}', Detection("", 0.0)),
            (b'{"language_code": "tur", "language_probability": 1.5}', Detection("", 0.0)),
            (b'{"language_code": "tur-x", "language_probability": 0.9}', Detection("", 0.0)),
            (b'{"text": ""}', Detection("", 0.0)),
        ):
            with self.subTest(body=body):
                self.assertEqual(detect.parse(body), expected)
        self.assertFalse(Detection("tr", 0.79).confident)
        for body in (b"[]", b"not json"):
            with self.subTest(body=body), self.assertRaises(ScribeError):
                _ = detect.parse(body)
        with patch.object(detect, "RESPONSE_LIMIT", 4), self.assertRaises(ScribeError):
            _ = self.identify(lambda _r: httpx.Response(200, content=b"{" + b" " * 8 + b"}"))

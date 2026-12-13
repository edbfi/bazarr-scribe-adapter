import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, final, override
from unittest.mock import patch

from litestar.testing import TestClient

from bazarr_scribe_adapter import app, settings
from bazarr_scribe_adapter.gateway import transcription
from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.storage import recovery

if TYPE_CHECKING:
    from collections.abc import Callable

    from httpx import Client, Response

VIDEO = "/tv/Türkçe/episode.mkv"
ASR_PARAMS = dict(video_file=VIDEO, task="transcribe", language="tr", encode="false", output="srt")
PCM = bytes(16_000) + b"\x05\x00" * 24_000
SRT = "1\n00:00:00,500 --> 00:00:01,500\nMerhaba\n"
ENGLISH_SRT = "1\n00:00:00,500 --> 00:00:01,500\nHello\n"
TURKISH = Profile("tr", "tur")
ENGLISH = Profile("en", "eng")


@final
class Provider:
    def __init__(self, respond: Callable[[BinaryIO, float, Profile], str]) -> None:
        self.respond = respond
        self.calls: list[Profile] = []

    def __call__(self, audio: BinaryIO, duration: float, profile: Profile, *, digest: bytes) -> str:
        # The streamed fingerprint must match the provider payload across spool boundaries.
        if digest != hashlib.sha256(audio.read()).digest():
            raise AssertionError("incorrect PCM fingerprint")
        _ = audio.seek(0)
        self.calls.append(profile)
        return self.respond(audio, duration, profile)


class GatewayCase(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.provider: Provider = Provider(self.transcribe)
        self.client: Client
        self.state_dir: Path
        self.review_dir: Path

    @override
    def setUp(self) -> None:
        state = self.enterContext(tempfile.TemporaryDirectory())
        env = os.environ | {
            "SCRIBE_LANGUAGES": "tr:tur,en:eng,da:dan,ur:urd",
            "SCRIBE_CAPTIONS": "false",
        }
        _ = env.pop("SCRIBE_CONFIG", None)
        _ = self.enterContext(patch.object(os, "environ", env))
        self.state_dir = Path(state)
        self.review_dir = self.state_dir / "review"
        _ = self.enterContext(patch.object(settings, "STATE_DIR", self.state_dir))
        key_path = self.state_dir / "key"
        _ = key_path.write_text("test-key", encoding="utf-8")
        _ = self.enterContext(patch.object(settings, "KEY_PATH", key_path))
        _ = self.enterContext(patch.object(recovery, "REVIEW_DIR", self.review_dir))
        _ = self.enterContext(patch.object(transcription, "transcribe", self.provider))
        self.client = self.enterContext(TestClient(app.app))

    def asr(self, pcm: bytes = PCM, /, **overrides: str) -> Response:
        return self.client.post("/asr", params=ASR_PARAMS | overrides, files={"audio_file": pcm})

    def transcribe(self, audio: BinaryIO, duration: float, profile: Profile) -> str:
        self.assertEqual(audio.read(), PCM)
        self.assertEqual(duration, 2.0)
        return ENGLISH_SRT if profile.language == ENGLISH.language else SRT

    def reject_submission(self, error: Exception) -> None:
        def reject(_audio: BinaryIO, _duration: float, _profile: Profile) -> str:
            raise error

        self.provider.respond = reject

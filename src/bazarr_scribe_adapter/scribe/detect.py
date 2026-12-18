"""Ask Scribe which language a short PCM excerpt is spoken in."""

import json
import logging
import re
from dataclasses import dataclass
from typing import cast

import httpx

from bazarr_scribe_adapter.scribe import pcm, pool
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.scribe.provider import API_URL, select, throttled
from bazarr_scribe_adapter.settings import REVIEW_DIR

logger = logging.getLogger(__name__)

RESPONSE_LIMIT = 1024 * 1024
MIN_PROBABILITY = 0.8


@dataclass(frozen=True)
class Detection:
    """Scribe's language code, lowercased, or empty when it named none."""

    language: str
    probability: float

    @property
    def confident(self) -> bool:
        return bool(self.language) and self.probability >= MIN_PROBABILITY


def identify(excerpt: bytes) -> Detection:
    """Send one excerpt without a language so Scribe detects it."""
    seconds = len(excerpt) / (pcm.SAMPLE_RATE * pcm.SAMPLE_BYTES)
    selected = select(seconds)
    logger.info("Account %s · checking language · %.1fs", selected.name, seconds)
    data = {
        "model_id": "scribe_v3",
        "timestamps_granularity": "none",
        "file_format": "pcm_s16le_16",
        "tag_audio_events": "false",
        "diarize": "false",
    }
    body = bytearray()
    try:
        with (
            httpx.Client(
                timeout=httpx.Timeout(connect=10, read=300, write=60, pool=10), trust_env=False
            ) as client,
            client.stream(
                "POST",
                API_URL,
                headers={"xi-api-key": selected.key},
                data=data,
                files={"file": ("audio.pcm", excerpt, "application/octet-stream")},
            ) as response,
        ):
            pool.record_response(REVIEW_DIR.parent, selected.name, response)
            if response.status_code == 429 and throttled(response):
                raise NotSubmitted("ElevenLabs declined the request due to throttling")
            if not response.is_success:
                logger.warning("Scribe returned HTTP %d", response.status_code)
                raise ScribeError(f"ElevenLabs returned HTTP {response.status_code}")
            for chunk in response.iter_bytes(chunk_size=65536):
                body.extend(chunk)
                if len(body) > RESPONSE_LIMIT:
                    raise ScribeError("ElevenLabs response exceeds the language check limit")
    except httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol:
        raise NotSubmitted("ElevenLabs connection was not established") from None
    except httpx.TimeoutException:
        raise ScribeError("ElevenLabs request timed out") from None
    except httpx.HTTPError, OSError, ValueError:
        raise ScribeError("ElevenLabs request failed") from None
    return parse(bytes(body))


def parse(body: bytes) -> Detection:
    try:
        payload = cast("object", json.loads(body))
    except ValueError, RecursionError:
        raise ScribeError("ElevenLabs returned invalid JSON") from None
    match payload:
        case {"language_code": str(code), "language_probability": float() | int() as probability}:
            # bool is an int subclass and never a probability.
            if (
                not isinstance(probability, bool)
                and 0 <= probability <= 1
                and re.fullmatch(r"[a-z]{2,3}", code := code.lower())
            ):
                return Detection(code, float(probability))
        case {}:
            pass
        case _:
            raise ScribeError("ElevenLabs returned an unexpected response")
    return Detection("", 0.0)

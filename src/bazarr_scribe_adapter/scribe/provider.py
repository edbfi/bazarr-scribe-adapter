"""Submit audio and preserve each complete provider response before it is used."""

import json
import logging
import math
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO, Protocol, cast

import httpx

from bazarr_scribe_adapter.scribe import pool
from bazarr_scribe_adapter.scribe.errors import NotSubmitted, ScribeError
from bazarr_scribe_adapter.settings import KEY_PATH, REVIEW_DIR, load_settings

if TYPE_CHECKING:
    from pathlib import Path

    from bazarr_scribe_adapter.profiles import Profile

logger = logging.getLogger(__name__)

API_URL = "https://api.elevenlabs.io/v1/speech-to-text"
RESPONSE_LIMIT = 32 * 1024 * 1024


@dataclass(frozen=True)
class Params:
    """Request settings that may differ between the primary request and repair retries."""

    model_id: str = "scribe_v3"
    temperature: float | None = None


class Recorder(Protocol):
    """Durable bookkeeping around one paid request."""

    def begin(self, account: str) -> Path:
        """Persist the attempt before any paid I/O and return its evidence path."""
        ...

    def unsent(self) -> None:
        """Record that the request was confirmed unbilled."""
        ...

    def saved(self) -> None:
        """Record that the complete response is durably saved."""
        ...


@dataclass(frozen=True)
class _Primary:
    path: Path

    def begin(self, account: str) -> Path:
        del account
        return self.path

    def unsent(self) -> None:
        pass

    def saved(self) -> None:
        pass


def primary_path(profile: Profile, digest: bytes) -> Path:
    return profile.evidence_dir(REVIEW_DIR) / f"{digest.hex()}.json"


def transcribe(
    audio: BinaryIO,
    duration_seconds: float,
    profile: Profile,
    *,
    digest: bytes,
) -> object:
    """Upload seekable raw mono 16 kHz signed 16-bit little-endian PCM once."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise NotSubmitted("Invalid audio duration")
    try:
        _ = audio.seek(0)
        review_path = primary_path(profile, digest)
        pending_path = pending_review_path(review_path)
        if (
            review_path.exists()
            or review_path.is_symlink()
            or pending_path.exists()
            or pending_path.is_symlink()
        ):
            raise ScribeError("A paid transcript is pending operator review")
    except OSError, ValueError:
        raise NotSubmitted("Unable to read PCM audio") from None
    return load_response(submit(audio, duration_seconds, profile, _Primary(review_path), Params()))


def select(duration_seconds: float) -> pool.Selection:
    """Choose the account for one request, or raise NotSubmitted before any paid I/O."""
    config = load_settings()
    try:
        return (
            pool.select_account(config.accounts, duration_seconds, REVIEW_DIR.parent)
            if config.accounts
            else pool.select_single(config.key_file or KEY_PATH, REVIEW_DIR.parent)
        )
    except pool.PoolUnavailable as error:
        raise NotSubmitted(str(error)) from None


def submit(
    audio: BinaryIO | bytes,
    duration_seconds: float,
    profile: Profile,
    recorder: Recorder,
    params: Params,
) -> Path:
    """Send one request and return the path of its complete, privately saved response."""
    selected = select(duration_seconds)
    review_path = recorder.begin(selected.name)
    try:
        staging, temporary = _open_review_staging(review_path)
    except OSError:
        recorder.unsent()
        raise NotSubmitted("Review storage is unavailable") from None

    completed = False
    try:
        with staging:
            try:
                os.posix_fallocate(staging.fileno(), 0, RESPONSE_LIMIT)
            except OSError:
                recorder.unsent()
                raise NotSubmitted("Cannot reserve review storage") from None
            logger.info(
                "Account %s · submitting %s · %.1fs · %s",
                selected.name,
                profile.language,
                duration_seconds,
                params.model_id,
            )
            try:
                _receive_response(audio, selected, staging, profile, params)
            except NotSubmitted:
                recorder.unsent()
                raise
            _ = staging.truncate(staging.tell())
            staging.flush()
            os.fsync(staging.fileno())
            # Import accepts mode 0600 only. A crash during receipt leaves mode 0200.
            os.fchmod(staging.fileno(), 0o600)
            # The synced body is paid evidence now. Keep it even if a later step fails.
            completed = True
            os.fsync(staging.fileno())
        os.replace(temporary, review_path)
        directory_fd = os.open(review_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if not completed:
            temporary.unlink(missing_ok=True)
    recorder.saved()
    return review_path


def load_response(path: Path) -> object:
    try:
        return cast("object", json.loads(path.read_bytes()))
    except ValueError, RecursionError:
        raise ScribeError("ElevenLabs returned invalid transcript JSON") from None


def pending_review_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.pending")


def _open_review_staging(path: Path) -> tuple[BinaryIO, Path]:
    REVIEW_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    REVIEW_DIR.chmod(0o700)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent != REVIEW_DIR:
        path.parent.chmod(0o700)
    pending = pending_review_path(path)
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o200)
    return os.fdopen(descriptor, "wb"), pending


def throttled(response: httpx.Response) -> bool:
    # Only an explicit provider rejection permits a new claim. Unknown or
    # truncated responses (including intermediary errors) stay blocked.
    body = bytearray()
    for chunk in response.iter_bytes(chunk_size=4096):
        body.extend(chunk)
        if len(body) > 16384:
            return False
    try:
        error = cast("object", json.loads(body))
    except ValueError, RecursionError:
        return False
    match error:
        case {"detail": {"code": "rate_limit_exceeded" | "concurrent_limit_exceeded"}}:
            return True
        case _:
            return False


def _receive_response(
    audio: BinaryIO | bytes,
    selected: pool.Selection,
    staging: BinaryIO,
    profile: Profile,
    params: Params,
) -> None:
    data = {
        "model_id": params.model_id,
        "language_code": profile.provider_code,
        "timestamps_granularity": "word",
        "file_format": "pcm_s16le_16",
        "tag_audio_events": str(profile.captions).lower(),
        "diarize": "false",
    }
    if params.temperature is not None:
        data["temperature"] = str(params.temperature)
    try:
        with (
            httpx.Client(
                timeout=httpx.Timeout(connect=10, read=1800, write=120, pool=10),
                trust_env=False,
            ) as client,
            client.stream(
                "POST",
                API_URL,
                headers={"xi-api-key": selected.key},
                data=data,
                files={"file": ("audio.pcm", audio, "application/octet-stream")},
            ) as response,
        ):
            pool.record_response(REVIEW_DIR.parent, selected.name, response)
            if response.status_code == 429 and throttled(response):
                raise NotSubmitted("ElevenLabs declined the request due to throttling")
            if not response.is_success:
                logger.warning("Scribe returned HTTP %d", response.status_code)
                raise ScribeError(f"ElevenLabs returned HTTP {response.status_code}")
            total = 0
            for chunk in response.iter_bytes(chunk_size=65536):
                total += len(chunk)
                if total > RESPONSE_LIMIT:
                    raise ScribeError("ElevenLabs transcript exceeds the response limit")
                _ = staging.write(chunk)
    except httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol:
        raise NotSubmitted("ElevenLabs connection was not established") from None
    except httpx.TimeoutException:
        raise ScribeError("ElevenLabs request timed out") from None
    except httpx.HTTPError, OSError, ValueError:
        raise ScribeError("ElevenLabs request failed") from None

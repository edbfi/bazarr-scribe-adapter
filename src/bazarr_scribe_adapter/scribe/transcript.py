"""Parse Scribe transcript tokens and check language and timing consistency."""

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeGuard

from bazarr_scribe_adapter.scribe.errors import ScribeError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from bazarr_scribe_adapter.profiles import Profile

TIMING_TOLERANCE = 0.250


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float
    space_before: bool
    audio_event: bool
    logprob: float | None = None


def _seconds(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ScribeError("ElevenLabs returned missing or invalid word timings")
    try:
        seconds = float(value)
    except OverflowError:
        raise ScribeError("ElevenLabs returned invalid word timings") from None
    if not math.isfinite(seconds):
        raise ScribeError("ElevenLabs returned invalid word timings")
    return seconds


def _is_mapping(value: object) -> TypeGuard[Mapping[object, object]]:
    return isinstance(value, dict)


def _is_list(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list)


def parse_words(transcript: object, duration_seconds: float, profile: Profile) -> list[Word]:
    words = parse_tokens(transcript, duration_seconds, profile)
    if not words:
        message = "no words or audio events" if profile.captions else "no spoken words"
        raise ScribeError(f"ElevenLabs returned {message}")
    return words


def parse_tokens(transcript: object, duration_seconds: float, profile: Profile) -> list[Word]:
    """Parse timed tokens. A repair slice of silence may legitimately contain none."""
    return [word for _, word in parse_indexed(transcript, duration_seconds, profile)]


def parse_indexed(
    transcript: object, duration_seconds: float, profile: Profile
) -> list[tuple[int, Word]]:
    """Parse timed tokens, each with its index in the response's token list."""
    if not _is_mapping(transcript):
        raise ScribeError("ElevenLabs returned an invalid word list")
    tokens = transcript.get("words")
    if not _is_list(tokens):
        raise ScribeError("ElevenLabs returned an invalid word list")

    for field in ("language_code", "language"):
        if field in transcript:
            language = transcript[field]
            if not isinstance(language, str) or not profile.accepts_language(language):
                raise ScribeError("ElevenLabs returned an unexpected transcript language")

    words: list[tuple[int, Word]] = []
    previous_dialogue_start = 0.0
    pending_space = False
    for index, token in enumerate(tokens):
        if not _is_mapping(token):
            raise ScribeError("ElevenLabs returned an invalid transcript token")
        token_type = token.get("type")
        audio_event = token_type == "audio_event"
        if audio_event and not profile.captions:
            continue
        if token_type == "spacing":
            pending_space = True
            continue
        raw_text = token.get("text")
        if (token_type != "word" and not audio_event) or not isinstance(raw_text, str):
            raise ScribeError("ElevenLabs returned an invalid transcript token")
        if any(ord(character) < 32 and not character.isspace() for character in raw_text):
            raise ScribeError("ElevenLabs returned invalid subtitle text")
        text = " ".join(raw_text.split())
        if not text:
            pending_space = True
            continue
        if "-->" in text:
            raise ScribeError("ElevenLabs returned an invalid subtitle cue marker")
        try:
            _ = text.encode("utf-8")
        except UnicodeError:
            raise ScribeError("ElevenLabs returned invalid subtitle text") from None

        start = _seconds(token.get("start"))
        if audio_event and start >= duration_seconds:
            continue
        end = _seconds(token.get("end"))
        if audio_event:
            if end < 0 or (start < 0 and end == 0):
                continue
            start = max(0.0, start)
            end = min(duration_seconds, end)
        # Each sound has its own interval. Only spoken words depend on token order.
        previous_start = 0.0 if audio_event else previous_dialogue_start
        if (
            start < previous_start - TIMING_TOLERANCE
            or start > duration_seconds + TIMING_TOLERANCE
            or end < start - TIMING_TOLERANCE
            or end > duration_seconds + TIMING_TOLERANCE
        ):
            raise ScribeError("Word timings are inconsistent with the audio and need review")

        start = min(duration_seconds, max(previous_start, start))
        end = min(duration_seconds, max(start, end))
        if not audio_event:
            previous_dialogue_start = start

        logprob = token.get("logprob")
        explicit_space = pending_space or raw_text[:1].isspace()
        words.append(
            (
                index,
                Word(
                    text,
                    start,
                    end,
                    explicit_space,
                    audio_event,
                    _seconds(logprob) if logprob is not None else None,
                ),
            )
        )
        if not audio_event:
            pending_space = raw_text[-1:].isspace()
    return words

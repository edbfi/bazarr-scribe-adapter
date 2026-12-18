"""Re-transcribe bounded audio slices around broken timing and splice them into the transcript.

Every paid slice is recorded by a ledger before it is sent and saved before it is used.
Saved slices are reused, so a retry or an offline re-render never pays for them again.
"""

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypeGuard, cast

from bazarr_scribe_adapter.scribe import pcm, pool
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.provider import Params, Recorder, load_response, submit
from bazarr_scribe_adapter.scribe.spans import (
    LOW_LOGPROB,
    TimingFault,
    Window,
    faults,
    mistimed,
    plan,
    spoken,
)
from bazarr_scribe_adapter.scribe.transcript import parse_tokens, parse_words

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path
    from typing import BinaryIO

    from bazarr_scribe_adapter.profiles import Profile
    from bazarr_scribe_adapter.scribe.transcript import Word

logger = logging.getLogger(__name__)

# Same request first, then a little sampling freedom, then the previous model generation.
LADDER = (Params(), Params(temperature=0.2), Params(model_id="scribe_v2"))


class Ledger(Protocol):
    def saved(self, first: int, end: int, params: Params) -> Path | None:
        """Return a saved response for this slice and request, or raise if one is ambiguous."""
        ...

    def admit(self, samples: int) -> None:
        """Raise unless this many more repair samples fit the job cap and budget."""
        ...

    def recorder(self, first: int, end: int, params: Params) -> Recorder: ...


@dataclass(frozen=True)
class Piece:
    first: int
    end: int
    transcript: Mapping[str, object]


def _is_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, dict)


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def accept(
    transcript: object, first: int, end: int, profile: Profile, *, speech: bool = False
) -> bool:
    """Check a slice response against the same invariants as a whole transcript.

    When the original transcript had confident speech in the slice, an empty response is
    rejected rather than allowed to erase that dialogue.
    """
    try:
        words = spoken(parse_tokens(transcript, (end - first) / pcm.SAMPLE_RATE, profile))
    except ScribeError:
        return False
    # The parser clamps late words to the slice end. They do not count as speech in it.
    length = (end - first) / pcm.SAMPLE_RATE
    return not faults(words) and (not speech or any(w.start < length for w in words))


def credible(words: Sequence[Word]) -> list[Word]:
    """Normally timed words, however confident. Collapsed ones may be hallucinations."""
    bad = faults(words)
    return [w for index, w in enumerate(words) if index not in bad and not mistimed(w)]


def had_speech(words: Sequence[Word], first: int, end: int, duration: float) -> bool:
    """Whether a confident credible original word starts inside the slice.

    A hallucination loop can end in a few normally timed words that the model scored
    poorly. Low-confidence words alone do not outweigh an empty re-transcription.
    """
    low, high = first / pcm.SAMPLE_RATE, end / pcm.SAMPLE_RATE
    return any(
        (low <= w.start < high or w.start >= high >= duration)
        and (w.logprob is None or w.logprob >= LOW_LOGPROB)
        for w in words
    )


def _rebased(token: object, offset: float, length: float) -> object | None:
    if not _is_mapping(token):
        return token
    start, end = _seconds(token, "start"), _seconds(token, "end")
    # The parser skips these captions when checking the slice. Do not revive them.
    if token.get("type") == "audio_event" and (
        (start is not None and start >= length)
        or (end is not None and (end < 0 or (end == 0 and start is not None and start < 0)))
    ):
        return None
    moved = dict(token)
    for field in ("start", "end"):
        value = token.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            moved[field] = offset + min(length, max(0.0, float(value)))
    return moved


def _seconds(token: Mapping[str, object], field: str) -> float | None:
    value = token.get(field)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _outside(
    start: float, end: float, bounds: Sequence[tuple[float, float]]
) -> list[tuple[float, float]]:
    """Return the parts of ``[start, end)`` outside every replaced range."""
    parts: list[tuple[float, float]] = []
    cursor = start
    for low, high in bounds:
        if high <= cursor or low >= end:
            continue
        if low > cursor:
            parts.append((cursor, low))
        cursor = max(cursor, high)
    if cursor < end:
        parts.append((cursor, end))
    return parts


def splice(transcript: object, pieces: Sequence[Piece], duration: float) -> dict[str, object]:
    """Replace every token that starts inside a piece with that piece's rebased tokens.

    Starts are normalized as the parser does, so planning and splicing agree. The
    piece that ends at the end of the audio also replaces tokens stamped exactly there.
    Sound captions overlapping a piece keep only their parts outside it.
    """
    if not _is_mapping(transcript) or not _is_list(tokens := transcript.get("words")):
        raise ScribeError("ElevenLabs returned an invalid word list")
    ordered = sorted(pieces, key=lambda piece: piece.first)
    bounds = [(p.first / pcm.SAMPLE_RATE, p.end / pcm.SAMPLE_RATE) for p in ordered]
    replacements: list[list[object]] = []
    for piece, (low, _) in zip(ordered, bounds, strict=True):
        words = piece.transcript.get("words")
        if not _is_list(words):
            raise ScribeError("ElevenLabs returned an invalid word list")
        # Use the same exact length as ``accept`` so both agree on the slice end.
        length = (piece.end - piece.first) / pcm.SAMPLE_RATE
        rebased = (_rebased(token, low, length) for token in words)
        replacements.append([token for token in rebased if token is not None])

    def replaced(start: float) -> bool:
        return any(low <= start < high or start >= high >= duration for low, high in bounds)

    result: list[object] = []
    pending = 0
    previous = 0.0
    dropping = False
    for token in tokens:
        if not _is_mapping(token):
            if not dropping:
                result.append(token)
            continue
        kind = token.get("type")
        start = _seconds(token, "start")
        if start is not None:
            # The parser skips blank words, so they must not advance the dialogue clock.
            text = token.get("text")
            spoken_word = kind == "word" and isinstance(text, str) and bool(text.strip())
            start = min(duration, max(previous if spoken_word else 0.0, start))
            if spoken_word:
                previous = start
                # Insert each piece before the first original word at or after its start.
                while pending < len(bounds) and start >= bounds[pending][0]:
                    result.extend(replacements[pending])
                    pending += 1
            dropping = replaced(start)
        end = _seconds(token, "end")
        if kind == "spacing":
            # Keep spacing so words on either side of a piece stay separate. Unspaced
            # scripts have no spacing tokens.
            result.append(token)
        elif kind == "audio_event" and start is not None and end is not None and end > start:
            parts = _outside(start, end, bounds)
            if parts == [(start, end)]:
                result.append(token)
            else:
                # Drop clipped slivers that would round to an empty cue padded into the piece.
                result.extend(
                    {**token, "start": a, "end": b}
                    for a, b in parts
                    if round(a * 1000) < round(b * 1000)
                )
        elif not dropping:
            result.append(token)
    for replacement in replacements[pending:]:
        result.extend(replacement)
    return {**transcript, "words": result}


def repair(
    transcript: object,
    audio: BinaryIO,
    duration: float,
    profile: Profile,
    ledger: Ledger,
) -> object:
    """Return ``transcript`` with every faulty window re-transcribed, or raise for review."""
    words = spoken(parse_words(transcript, duration, profile))
    windows = plan(words, duration)
    if not windows:
        return transcript
    limit = pcm.total_samples(audio)
    slices: list[tuple[int, int]] = []
    for window in windows:
        first = pcm.cut(audio, *window.left, limit) if window.left[1] > 0 else 0
        end = pcm.cut(audio, *window.right, limit) if window.right[0] < duration else limit
        if end - first < pcm.MIN_PIECE_SAMPLES:
            raise TimingFault("A timing repair window is too short to transcribe")
        slices.extend(pcm.split(audio, first, end))
    logger.info(
        "Timing repair · %d window(s) · %d slice(s) · %.1fs",
        len(windows),
        len(slices),
        sum(end - first for first, end in slices) / pcm.SAMPLE_RATE,
    )
    # Fail before the first paid slice if the planned audio cannot be afforded.
    needed = sum(
        end - first for first, end in slices if ledger.saved(first, end, LADDER[0]) is None
    )
    if needed:
        ledger.admit(needed)
    audio_seconds = limit / pcm.SAMPLE_RATE
    words = credible(words)
    pieces = [
        _repair_slice(
            audio, first, end, profile, ledger, had_speech(words, first, end, audio_seconds)
        )
        for first, end in slices
    ]
    return splice(transcript, pieces, audio_seconds)


def _repair_slice(
    audio: BinaryIO, first: int, end: int, profile: Profile, ledger: Ledger, speech: bool
) -> Piece:
    seconds = (end - first) / pcm.SAMPLE_RATE
    for params in LADDER:
        path = ledger.saved(first, end, params)
        if path is None:
            ledger.admit(end - first)
            pool.wait_for_spacing()
            path = submit(
                pcm.read(audio, first, end),
                seconds,
                profile,
                ledger.recorder(first, end, params),
                params,
            )
        # A read error stops the job. Only a response that fails checks earns a paid retry.
        try:
            response = load_response(path)
        except ScribeError:
            response = None
        if accept(response, first, end, profile, speech=speech):
            return Piece(first, end, cast("Mapping[str, object]", response))
        logger.warning(
            "Timing repair · slice at %.1fs failed checks with %s", first / pcm.SAMPLE_RATE, params
        )
    raise TimingFault("Timing repair did not produce valid timing")


def _covers(pieces: Sequence[Piece], window: Window, duration: float) -> bool:
    """Check that one contiguous run of pieces spans the window's interior."""
    need_first = max(0, math.floor(window.left[1] * pcm.SAMPLE_RATE))
    audio_end = round(duration * pcm.SAMPLE_RATE)
    need_end = (
        audio_end if window.right[0] >= duration else math.ceil(window.right[0] * pcm.SAMPLE_RATE)
    )
    need_end = min(audio_end, need_end)
    run: tuple[int, int] | None = None
    for piece in sorted(pieces, key=lambda item: item.first):
        if run is not None and piece.first == run[1]:
            run = (run[0], piece.end)
        else:
            run = (piece.first, piece.end)
        if run[0] <= need_first and run[1] >= need_end:
            return True
    return False


def rebuild(
    transcript: object,
    saved: Iterable[tuple[int, int, Path]],
    duration: float,
    profile: Profile,
) -> object:
    """Offline: splice saved slices, taking the first valid response per slice in ladder order.

    Every planned repair window must be covered by valid saved slices.
    """
    words = spoken(parse_words(transcript, duration, profile))
    windows = plan(words, duration)
    words = credible(words)
    chosen: list[Piece] = []
    for first, end, path in saved:
        if any(piece.first < end and first < piece.end for piece in chosen):
            continue
        try:
            response = load_response(path)
        except ScribeError:
            continue
        if accept(response, first, end, profile, speech=had_speech(words, first, end, duration)):
            chosen.append(Piece(first, end, cast("Mapping[str, object]", response)))
    if not all(_covers(chosen, window, duration) for window in windows):
        raise TimingFault("Saved repairs do not cover every timing fault")
    return splice(transcript, chosen, duration)

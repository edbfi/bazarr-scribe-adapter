"""Re-transcribe bounded audio slices around broken timing and splice them into the transcript.

Every paid slice is recorded by a ledger before it is sent and saved before it is used.
Saved slices are reused, so a retry or an offline re-render never pays for them again.
"""

import heapq
import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypeGuard, cast

from bazarr_scribe_adapter.scribe import pcm, pool
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.provider import Params, Recorder, load_response, submit
from bazarr_scribe_adapter.scribe.rendering import OPENING_PUNCTUATION
from bazarr_scribe_adapter.scribe.spans import (
    TimingFault,
    Window,
    agree,
    faults,
    plan,
    retime,
    speaks,
    spoken,
    stacked,
    suspicious,
)
from bazarr_scribe_adapter.scribe.transcript import parse_indexed, parse_tokens, parse_words

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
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


def retimed(transcript: object, first: int, end: int, profile: Profile) -> dict[str, object] | None:
    """Return the slice response with its stacked runs retimed, or None if it has none.

    Punctuation between two spoken words joins the word it attaches to: the following
    word once a token is spaced or opening, otherwise the preceding one. Punctuation after
    a run that ends the slice stays with the run, so no cue starts at the slice end. The
    word after a run keeps the start the parser gave it, even if that start was clamped
    to the run.
    """
    length = (end - first) / pcm.SAMPLE_RATE
    try:
        parsed = parse_indexed(transcript, length, profile)
    except ScribeError:
        return None
    pairs = [(index, word) for index, word in parsed if speaks(word)]
    words = [word for _, word in pairs]
    times = retime(words, length)
    if not times or not _is_mapping(transcript) or not _is_list(tokens := transcript.get("words")):
        return None
    moved = list(tokens)

    def stamp(index: int, start: float, end: float) -> None:
        moved[index] = {**cast("Mapping[str, object]", tokens[index]), "start": start, "end": end}

    def start_of(position: int) -> float:
        # Before the first spoken word or after the last, the run's own edge.
        position = min(max(position, 0), len(pairs) - 1)
        return times[position][0] if position in times else pairs[position][1].start

    positions = {index: position for position, (index, _) in enumerate(pairs)}
    dialogue = [(index, word) for index, word in parsed if not word.audio_event]
    for run_first, run_last in stacked(words):
        for position in range(run_first, run_last + 1):
            # A lone word inside a split run keeps the stamp the parser gave it.
            index, word = pairs[position]
            stamp(index, *times.get(position, (word.start, word.end)))
        if run_last + 1 < len(pairs):
            index, after = pairs[run_last + 1]
            stamp(index, after.start, after.end)
        low = pairs[run_first - 1][0] if run_first else -1
        high = pairs[run_last + 1][0] if run_last + 1 < len(pairs) else len(tokens)
        position, forward = run_first - 1, False
        for index, word in dialogue:
            if not low < index < high:
                continue
            if index in positions:
                position, forward = positions[index], False
                continue
            forward = forward or word.space_before or word.text[-1] in OPENING_PUNCTUATION
            start = start_of(position + 1 if forward else position)
            stamp(index, start, start)
    return {**transcript, "words": moved}


def credible(words: Sequence[Word]) -> list[Word]:
    """Words that are normally timed, confident and outside every hard fault.

    A hallucination loop can end in a few normally timed words that score poorly. The
    planner already treats those as suspicious, so they do not count as speech either.
    """
    bad = faults(words)
    return [w for index, w in enumerate(words) if index not in bad and not suspicious(w)]


def had_speech(words: Sequence[Word], first: int, end: int, duration: float) -> bool:
    """Whether any credible original word starts inside the slice."""
    low, high = first / pcm.SAMPLE_RATE, end / pcm.SAMPLE_RATE
    return any(low <= w.start < high or w.start >= high >= duration for w in words)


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
    responses: list[object] = []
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
        responses.append(response)
        logger.warning(
            "Timing repair · slice at %.1fs failed checks with %s", first / pcm.SAMPLE_RATE, params
        )
    piece = _fallback(responses, first, end, profile, speech)
    if piece is None:
        raise TimingFault("Timing repair did not produce valid timing")
    logger.warning(
        "Timing repair · slice at %.1fs keeps stacked words with spread timing",
        first / pcm.SAMPLE_RATE,
    )
    return piece


def _spoken(response: object, length: float, profile: Profile) -> list[Word] | None:
    try:
        return spoken(parse_tokens(response, length, profile))
    except ScribeError:
        return None


def _fallback(
    responses: Sequence[object], first: int, end: int, profile: Profile, speech: bool
) -> Piece | None:
    """After every ladder rung failed, take the first response that passes once retimed.

    ``responses`` are in ladder order, one per rung. Timing alone cannot tell a chant from
    a loop, so a response is retimed only if a rung from the other model agrees with its
    words: two independent models rarely invent the same speech.
    """
    if len(responses) != len(LADDER):
        return None
    length = (end - first) / pcm.SAMPLE_RATE
    heard = [_spoken(response, length, profile) for response in responses]
    for response, words, params in zip(responses, heard, LADDER, strict=True):
        if not words or not (times := retime(words, length)):
            continue
        if not any(
            other is not None and rung.model_id != params.model_id and agree(words, other, times)
            for other, rung in zip(heard, LADDER, strict=True)
        ):
            continue
        transcript = retimed(response, first, end, profile)
        if transcript is not None and accept(transcript, first, end, profile, speech=speech):
            return Piece(first, end, transcript)
    return None


def _bounds(window: Window, duration: float) -> tuple[int, int]:
    """Return the samples a repair must span: the window's interior."""
    need_first = max(0, math.floor(window.left[1] * pcm.SAMPLE_RATE))
    audio_end = round(duration * pcm.SAMPLE_RATE)
    need_end = (
        audio_end if window.right[0] >= duration else math.ceil(window.right[0] * pcm.SAMPLE_RATE)
    )
    return need_first, min(audio_end, need_end)


def _reach(
    ends: Mapping[int, list[Piece]],
    pieces: Sequence[Piece],
    starts: Mapping[int, list[Piece]],
    need_first: int,
    need_end: int,
    cost: Callable[[list[Piece]], tuple[int, ...]],
) -> dict[int, list[Piece]]:
    """Return every sample a run spanning ``need_first`` can reach, with its cheapest pieces.

    A run continues from one of ``ends`` or starts at or after it, by ``need_first``. Of
    runs reaching the same sample, the first found with the lowest ``cost`` is kept.
    Pieces only move forward and samples leave the queue in order, so every run into a
    sample is found before the sample is extended.
    """
    reached: dict[int, list[Piece]] = {}
    queue: list[int] = []

    def visit(sample: int, chosen: list[Piece]) -> None:
        known = reached.get(sample)
        if known is None:
            heapq.heappush(queue, sample)
        elif cost(chosen) >= cost(known):
            return
        reached[sample] = chosen

    for frontier, chosen in ends.items():
        visit(frontier, chosen)
        for piece in pieces:
            if frontier <= piece.first <= need_first:
                visit(piece.end, [*chosen, piece])
    while queue:
        sample = heapq.heappop(queue)
        if sample < need_end:
            for piece in starts.get(sample, []):
                visit(piece.end, [*reached[sample], piece])
    return reached


def _cover(
    pieces: Sequence[Piece],
    windows: Sequence[Window],
    duration: float,
    fallbacks: Sequence[Piece] = (),
) -> tuple[list[Piece], list[Window]]:
    """Choose non-overlapping pieces so that a contiguous run spans every window.

    Windows are taken in time order. After each one, every sample where a covering run can
    end is kept, because a run that ends later may already span the next window. A run may
    continue from there or a new one may start at or after it. Runs whose ``fallbacks``
    touch the fewest windows win, then those that retime the least window audio, then the
    least audio; among those, earlier listed pieces are tried first. Returns the chosen
    pieces and the windows no run can span.
    """
    every = [*pieces, *fallbacks]
    bounds = [_bounds(window, duration) for window in windows]

    def weight(piece: Piece) -> tuple[int, int, int]:
        inside = [min(piece.end, high) - max(piece.first, low) for low, high in bounds]
        overlaps = [length for length in inside if length > 0]
        return len(overlaps), sum(overlaps), piece.end - piece.first

    retimed = {id(piece): weight(piece) for piece in fallbacks}

    def cost(chosen: list[Piece]) -> tuple[int, ...]:
        weights = [retimed[id(piece)] for piece in chosen if id(piece) in retimed]
        return tuple(sum(parts) for parts in zip(*weights, strict=True)) or (0, 0, 0)

    starts: defaultdict[int, list[Piece]] = defaultdict(list)
    for piece in every:
        starts[piece.first].append(piece)
    # Where the last run ends, and the pieces chosen to get there.
    ends: dict[int, list[Piece]] = {0: []}
    missing: list[Window] = []
    for window in sorted(windows, key=lambda item: item.left):
        need_first, need_end = _bounds(window, duration)
        reached = _reach(ends, every, starts, need_first, need_end, cost)
        covered = {sample: chosen for sample, chosen in reached.items() if sample >= need_end}
        if covered:
            ends = covered
        else:
            missing.append(window)
    return min(ends.values(), key=cost), missing


def rebuild(
    transcript: object,
    saved: Iterable[tuple[int, int, Path]],
    duration: float,
    profile: Profile,
) -> object:
    """Offline: splice saved slices, taking the first valid response per slice in ladder order.

    A slice with a saved response for every rung and none valid falls back to retiming,
    as a live repair does, but only where valid slices cannot cover a window.

    ``saved`` is in request order. Each planned window must be spanned by valid slices from
    any mix of plans, so a window widened by a newer detector can use its own repair. Slices
    from later plans are tried first. Other valid slices that overlap nothing chosen are
    spliced in as well.
    """
    words = spoken(parse_words(transcript, duration, profile))
    windows = plan(words, duration)
    words = credible(words)
    requests = list(saved)
    latest = {(first, end): index for index, (first, end, _) in enumerate(requests)}
    # The sort is stable, so responses for the same slice keep their ladder order.
    requests.sort(key=lambda request: -latest[request[0], request[1]])
    groups: dict[tuple[int, int], list[Path]] = {}
    for first, end, path in requests:
        groups.setdefault((first, end), []).append(path)
    pieces: list[Piece] = []
    fallbacks: list[Piece] = []
    for (first, end), paths in groups.items():
        speech = had_speech(words, first, end, duration)
        failed: list[object] = []
        for path in paths:
            try:
                response = load_response(path)
            except ScribeError:
                response = None
            if accept(response, first, end, profile, speech=speech):
                pieces.append(Piece(first, end, cast("Mapping[str, object]", response)))
                break
            failed.append(response)
        else:
            # A slice whose whole ladder failed may keep stacked words, as a live repair does.
            piece = _fallback(failed, first, end, profile, speech)
            if piece is not None:
                fallbacks.append(piece)
    # Retimed slices are a last resort, only where valid slices cannot cover a window.
    chosen, missing = _cover(pieces, windows, duration, fallbacks)
    if missing:
        raise TimingFault("Saved repairs do not cover every timing fault")
    for piece in pieces:
        if all(other.end <= piece.first or piece.end <= other.first for other in chosen):
            chosen.append(piece)
    return splice(transcript, chosen, duration)

"""Find physically impossible dialogue timing and bound the audio that must be re-transcribed.

The detector uses language-agnostic invariants only. Hard faults mark a span as broken.
Soft signals never fail a transcript, but they widen a repair window that already touches
them. Audio events have their own timeline and are excluded from these checks.
"""

import difflib
import itertools
import unicodedata
from collections import Counter, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bazarr_scribe_adapter.scribe.errors import ScribeError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from bazarr_scribe_adapter.scribe.transcript import Word

# Hard faults. Clean Turkish drama peaks at about 41 alphanumeric characters per second.
CHARACTER_WINDOW_SECONDS = 1.0
MAX_CHARACTERS_PER_WINDOW = 60
CLUSTER_WINDOW_SECONDS = 0.5
MAX_CLUSTER_WORDS = 24
ZERO_LENGTH_SECONDS = 0.01
MAX_ZERO_LENGTH_RUN = 8
# Clean words stay under 5 s. Even a held sung note stays well below this.
MAX_WORD_SECONDS = 20.0
# Retiming. When every repair attempt stacks short, confident runs of words on single
# instants and both models agree on the words, they are spread across the silence around
# them at an ordinary speaking rate instead of failing the slice.
MIN_RETIMED_WORD_SECONDS = 0.125
MAX_RETIMED_WORD_SECONDS = 0.5
# Stacks are retimed only beside at least one confident word this long.
MIN_CREDIBLE_WORD_SECONDS = 0.1
# Share of the slice's words, back-to-back repeats collapsed, that two models must agree on.
MIN_AGREEMENT = 0.8
# The other model must hear at least one in this many of each stack's words near it.
HEARD_ONE_IN = 3
# Stamps are decimal seconds. Retiming cutoffs allow this much float rounding.
ROUNDING_SECONDS = 1e-9
SRT_RESOLUTION_SECONDS = 0.001
# Soft signals: songs can hold a note and quiet speech can score poorly.
LONG_WORD_SECONDS = 8.0
LOW_LOGPROB = -1.0
# Window boundaries.
PAUSE_SECONDS = 0.35
LONG_GAP_SECONDS = 2.0
PAUSE_SEARCH_SECONDS = 2.0
PAUSE_MARGIN_SECONDS = 0.05
MERGE_GAP_SECONDS = 10.0
# Repair caps. Exceeding either blocks the job for review. Each slice may be sent once per
# ladder rung, so a window of a third of the media keeps worst-case billing within one
# fresh transcript. The allowance never drops below one permitted window.
MAX_WINDOW_SECONDS = 600.0
REPAIR_ATTEMPTS = 3  # len(repair.LADDER), which imports this module
REPAIR_FRACTION = 0.10


class TimingFault(ScribeError):
    """Dialogue timing violates a physical invariant and needs repair or review."""


@dataclass(frozen=True)
class Window:
    """Audio to re-transcribe, cut somewhere inside each boundary pause (seconds)."""

    left: tuple[float, float]
    right: tuple[float, float]

    @property
    def longest(self) -> float:
        return self.right[1] - self.left[0]


def speaks(word: Word) -> bool:
    """Whether a token is a dialogue word with spoken content. Punctuation may share a timestamp."""
    return not word.audio_event and any(c.isalnum() for c in word.text)


def spoken(words: Sequence[Word]) -> list[Word]:
    return [w for w in words if speaks(w)]


def _characters(word: Word) -> int:
    return sum(character.isalnum() for character in word.text)


def _zero_length(word: Word) -> bool:
    return word.end - word.start < ZERO_LENGTH_SECONDS


def mistimed(word: Word) -> bool:
    return _zero_length(word) or word.end - word.start > LONG_WORD_SECONDS


def suspicious(word: Word) -> bool:
    return mistimed(word) or (word.logprob is not None and word.logprob < LOW_LOGPROB)


def faults(words: Sequence[Word]) -> set[int]:
    """Return indices into ``words`` (spoken words in token order) that break an invariant."""
    found: set[int] = set()
    # Each check flags a range ending at the current word. Extend the latest marked
    # range instead of re-adding its members, so dense pileups stay linear.
    covered: tuple[int, int] | None = None
    characters: deque[int] = deque()
    total = 0
    cluster: deque[int] = deque()
    run_start = 0
    for index, word in enumerate(words):
        low = index + 1
        characters.append(index)
        total += _characters(word)
        while word.start - words[characters[0]].start >= CHARACTER_WINDOW_SECONDS:
            total -= _characters(words[characters.popleft()])
        # One long token (a phrase in some scripts, a number) is not a rate on its own.
        if total > MAX_CHARACTERS_PER_WINDOW and len(characters) > 1:
            low = characters[0]

        cluster.append(index)
        while word.start - words[cluster[0]].start > CLUSTER_WINDOW_SECONDS:
            _ = cluster.popleft()
        if len(cluster) >= MAX_CLUSTER_WORDS:
            low = min(low, cluster[0])

        if word.end - word.start > MAX_WORD_SECONDS:
            low = min(low, index)
        if not _zero_length(word):
            run_start = index + 1
        elif index - run_start + 1 >= MAX_ZERO_LENGTH_RUN:
            low = min(low, run_start)

        if low > index:
            continue
        if covered is not None and low <= covered[1] + 1:
            found.update(range(low, covered[0]))
            found.update(range(covered[1] + 1, index + 1))
            covered = (min(low, covered[0]), index)
        else:
            found.update(range(low, index + 1))
            covered = (low, index)
    return found


def stacked(words: Sequence[Word]) -> list[tuple[int, int]]:
    """Return ``(first, last)`` of every zero-length run long enough to be a fault."""
    runs: list[tuple[int, int]] = []
    first = 0
    for index, word in enumerate([*words, None]):
        if word is not None and _zero_length(word):
            continue
        if index - first >= MAX_ZERO_LENGTH_RUN:
            runs.append((first, index - 1))
        first = index + 1
    return runs


def _instants(words: Sequence[Word], first: int, last: int) -> list[tuple[int, int]]:
    """Split a zero-length run wherever Scribe moves to a new instant after a silence."""
    groups = [(first, first)]
    for index in range(first + 1, last + 1):
        if words[index].start - words[index - 1].start > CLUSTER_WINDOW_SECONDS + ROUNDING_SECONDS:
            groups.append((index, index))
        else:
            groups[-1] = (groups[-1][0], index)
    return groups


def retime(words: Sequence[Word], length: float) -> dict[int, tuple[float, float]] | None:
    """Return new timing for every faulting zero-length run, or None if one is not credible.

    A run is split into stacks wherever its stamps move to a new instant after more than
    one cluster window. Each stack is spread evenly across its share of the silence
    between the words around the run, or the slice edges, at no more than
    ``MAX_RETIMED_WORD_SECONDS`` per word and centred on its stamps. Neighbouring stacks
    share the silence between them at the midpoint of their stamps. A lone word in the
    run keeps its stamp and bounds the stacks beside it; if the run still faults,
    ``faults`` rejects the result. A stack qualifies
    only if it fits in one cluster window, every word reports a confident logprob and its
    silence fits it at ``MIN_RETIMED_WORD_SECONDS`` per word. A slice may move fewer words
    than one cluster fault, must have a credible word of at least
    ``MIN_CREDIBLE_WORD_SECONDS`` and must not already break the cluster rule. Isolated
    zero-length words are routine Scribe output, stay where they are and do not count. Timing alone
    cannot tell a chant from a loop, so callers must also check ``agree``. The result
    must still pass ``faults``: retiming never relaxes the character-rate, cluster or
    long-word rules.
    """
    runs = stacked(words)
    if not any(
        not suspicious(w) and w.end - w.start + ROUNDING_SECONDS >= MIN_CREDIBLE_WORD_SECONDS
        for w in words
    ):
        return None
    # The cluster rule of ``faults`` on the original stamps: spreading must not hide it.
    if any(
        later.start - earlier.start <= CLUSTER_WINDOW_SECONDS
        for earlier, later in zip(words, words[MAX_CLUSTER_WORDS - 1 :], strict=False)
    ):
        return None
    reach = list(itertools.accumulate((word.end for word in words), max))
    times: dict[int, tuple[float, float]] = {}
    for first, last in runs:
        floor = reach[first - 1] if first else 0.0
        ceiling = words[last + 1].start if last + 1 < len(words) else length
        groups = _instants(words, first, last)
        middles = (
            min(max((words[end].start + words[start].start) / 2, floor), ceiling)
            for (_, end), (start, _) in itertools.pairwise(groups)
        )
        edges = [floor, *middles, ceiling]
        for index, ((start, end), (low, high)) in enumerate(
            zip(groups, itertools.pairwise(edges), strict=True)
        ):
            # A lone word keeps its stamp and bounds the stacks beside it. One within a
            # millisecond of the slice end would start a cue there, so such a run cannot
            # be spread.
            if start == end:
                if words[start].start >= length - SRT_RESOLUTION_SECONDS:
                    return None
                continue
            if index and groups[index - 1][0] == groups[index - 1][1]:
                low = max(floor, words[start - 1].start)
            if index + 1 < len(groups) and groups[index + 1][0] == groups[index + 1][1]:
                high = min(ceiling, words[end + 1].start)
            run = words[start : end + 1]
            count = len(run)
            if run[-1].start - run[0].start > CLUSTER_WINDOW_SECONDS + ROUNDING_SECONDS or any(
                w.logprob is None or w.logprob < LOW_LOGPROB for w in run
            ):
                return None
            span = min(high - low, count * MAX_RETIMED_WORD_SECONDS)
            if span + ROUNDING_SECONDS < count * MIN_RETIMED_WORD_SECONDS:
                return None
            centre = (run[0].start + run[-1].start) / 2
            begin = max(low, min(high - span, centre - span / 2))
            step = span / count
            for offset in range(count):
                times[start + offset] = (begin + offset * step, begin + (offset + 1) * step)
    return times if len(times) < MAX_CLUSTER_WORDS else None


def _bare(word: Word) -> str:
    """Lowercase text without punctuation, for comparison only.

    Combining marks are part of the letter, except the dot casefolding adds to a Turkish
    capital İ.
    """
    text = unicodedata.normalize("NFC", word.text.casefold().replace("i\u0307", "i"))
    return "".join(c for c in text if unicodedata.category(c)[0] in "LMN")


def _stacks(words: Sequence[Word]) -> list[tuple[int, int]]:
    """Return ``(first, last)`` of every two or more zero-length words back to back on one instant.

    A stack spans at most one cluster window from its first word, so close stamps never
    chain separate stacks into a wider one.
    """
    found: list[tuple[int, int]] = []
    first: int | None = None
    for index, word in enumerate([*words, None]):
        if (
            word is not None
            and _zero_length(word)
            and (
                first is None
                or word.start - words[first].start <= CLUSTER_WINDOW_SECONDS + ROUNDING_SECONDS
            )
        ):
            first = index if first is None else first
            continue
        if first is not None and index - 1 > first:
            found.append((first, index - 1))
        first = index if word is not None and _zero_length(word) else None
    return found


def _paired(mine: Sequence[float], theirs: Sequence[float]) -> list[int]:
    """Return positions in ``theirs`` paired one to one with starts in ``mine``.

    Pairs start within one cluster window of each other. The pairing is the largest
    possible, and the closest overall among those. Pairs never cross in time, which
    loses nothing on a line.
    """
    mine = sorted(mine)
    order = sorted(range(len(theirs)), key=theirs.__getitem__)
    best = [[(0, 0.0)] * (len(order) + 1) for _ in range(len(mine) + 1)]
    for i, mine_start in enumerate(mine, 1):
        for j, position in enumerate(order, 1):
            gap = abs(mine_start - theirs[position])
            count, distance = best[i - 1][j - 1]
            pair = (count + 1, distance - gap)
            fits = gap <= CLUSTER_WINDOW_SECONDS + ROUNDING_SECONDS
            best[i][j] = max(best[i - 1][j], best[i][j - 1], *([pair] if fits else []))
    positions: list[int] = []
    i, j = len(mine), len(order)
    while i and j:
        if best[i][j] == best[i - 1][j]:
            i -= 1
        elif best[i][j] == best[i][j - 1]:
            j -= 1
        else:
            positions.append(order[j - 1])
            i, j = i - 1, j - 1
    return positions


def _witnesses(words: Sequence[Word]) -> list[Word]:
    """Words of another transcript that may vouch for speech: none from a loop.

    A loop repeats anything. Pileups that break the cluster rule are loops, and so are
    words that break any other hard rule. The other model may stack a chant too: where
    its faulting zero-length runs hold fewer words than one cluster fault, as ``retime``
    allows, each instant in them counts as a single word.
    """
    runs = stacked(words)
    spared = (
        {index for first, last in runs for index in range(first, last + 1)}
        if sum(last - first + 1 for first, last in runs) < MAX_CLUSTER_WORDS
        else set[int]()
    )
    # The first word of each entry, and the entry each word belongs to.
    kept: list[int] = []
    entries: list[int] = []
    for index, word in enumerate(words):
        if not (
            index in spared
            and index - 1 in spared
            and abs(word.start - words[index - 1].start) <= ROUNDING_SECONDS
        ):
            kept.append(index)
        entries.append(len(kept) - 1)
    flagged = faults([words[index] for index in kept])
    looped = {index for index, entry in enumerate(entries) if entry in flagged}
    looped.update(
        index
        for first in range(len(words) - MAX_CLUSTER_WORDS + 1)
        if words[first + MAX_CLUSTER_WORDS - 1].start - words[first].start <= CLUSTER_WINDOW_SECONDS
        for index in range(first, first + MAX_CLUSTER_WORDS)
    )
    return [word for index, word in enumerate(words) if index not in looped]


def agree(
    words: Sequence[Word], other: Sequence[Word], times: Mapping[int, tuple[float, float]]
) -> bool:
    """Whether another model heard the same words, repeating where ``words`` stack.

    ``words`` and ``other`` are the spoken words of two independent transcripts and
    ``times`` the new timing ``retime`` gives ``words``. Words of ``other`` caught in a
    loop are left out first (see ``_witnesses``). The sequences must match by at
    least ``MIN_AGREEMENT`` once back-to-back repeats are collapsed, however often each
    repeats, and must share a word the retiming does not move. Collapsing hides how often
    a word repeats, so every stack in ``words``, moved or not, must also be heard by
    ``other``: at least one in ``HEARD_ONE_IN`` of its words, and two if retiming spreads
    a repeat, starting within one cluster window of where the stack ends up. Each word
    of ``other`` vouches for one stack only, and none paired with a word ``words`` says
    outside any stack. Agreeing on context alone, on a repeat elsewhere or with a loop
    proves nothing.
    """
    other = _witnesses(other)
    mine = [text for text, _ in itertools.groupby(map(_bare, words))]
    theirs = [text for text, _ in itertools.groupby(map(_bare, other))]
    matcher = difflib.SequenceMatcher(None, mine, theirs, autojunk=False)
    moved = {_bare(words[index]) for index in times}
    shared = {text for a, _, size in matcher.get_matching_blocks() for text in mine[a : a + size]}
    if matcher.ratio() < MIN_AGREEMENT or not shared - moved:
        return False
    heard: dict[str, list[float]] = {}
    for word in other:
        heard.setdefault(_bare(word), []).append(word.start)
    stacks = _stacks(words)
    inside = {index for first, last in stacks for index in range(first, last + 1)}
    said: dict[str, list[float]] = {}
    for index, word in enumerate(words):
        if index not in inside:
            said.setdefault(_bare(word), []).append(word.start)
    # The other model's copies of words ``words`` says outside any stack prove nothing
    # about a stack, so set aside as many of them as can be paired first.
    used = {
        (text, position) for text in said for position in _paired(said[text], heard.get(text, []))
    }
    windows = [
        (
            (times[first][0], times[last][1])
            if first in times
            else (words[first].start, words[last].end),
            first,
            last,
        )
        for first, last in stacks
    ]
    # Earliest window end first, taking the earliest free words, assigns the most.
    for (low, high), first, last in sorted(windows, key=lambda item: item[0][1]):
        margin = CLUSTER_WINDOW_SECONDS + ROUNDING_SECONDS
        low, high = low - margin, high + margin
        for text, count in Counter(map(_bare, words[first : last + 1])).items():
            # A repeat that retiming spreads must be heard repeating.
            needed = max(-(-count // HEARD_ONE_IN), 2 if first in times and count > 1 else 1)
            free = [
                (text, position)
                for position, start in enumerate(heard.get(text, []))
                if low <= start <= high and (text, position) not in used
            ][:needed]
            if len(free) < needed:
                return False
            used.update(free)
    return True


def _seeds(indices: set[int]) -> list[tuple[int, int]]:
    seeds: list[tuple[int, int]] = []
    for index in sorted(indices):
        if seeds and seeds[-1][1] == index - 1:
            seeds[-1] = (seeds[-1][0], index)
        else:
            seeds.append((index, index))
    return seeds


def _absorb(gap: float, neighbour: Word, edge_bad: bool) -> bool:
    return (
        suspicious(neighbour)
        or gap < PAUSE_SECONDS
        # The model may have skipped speech in a long untimed gap beside a fault.
        or (edge_bad and gap >= LONG_GAP_SECONDS)
    )


def _pause(outer: float, inner: float, edge_bad: bool, *, left: bool) -> tuple[float, float]:
    """Return the cut interval, keeping long pauses beside clean words out of the slice."""
    low, high = (outer, inner) if left else (inner, outer)
    if edge_bad:
        # Collapsed words carry no reliable end. Keep the whole gap in the slice and
        # cut beside the clean word.
        low, high = (low, low + PAUSE_SECONDS) if left else (high - PAUSE_SECONDS, high)
    elif high - low > PAUSE_SEARCH_SECONDS:
        low, high = (
            (high - PAUSE_SEARCH_SECONDS, high) if left else (low, low + PAUSE_SEARCH_SECONDS)
        )
    return low + PAUSE_MARGIN_SECONDS, high - PAUSE_MARGIN_SECONDS


def _expand(
    words: Sequence[Word],
    reach: Sequence[float],
    bad: set[int],
    span: tuple[int, int],
    duration: float,
    floor: int,
) -> tuple[Window, int]:
    """Grow a fault to clean pauses and return the window with its last word index.

    ``reach[i]`` is the latest end among ``words[: i + 1]``. The leftward walk stops at
    ``floor``, the first word after an earlier window, which merging absorbs anyway.
    """
    first, last = span
    edge_bad = True
    while first > floor:
        neighbour = words[first - 1]
        if not _absorb(words[first].start - reach[first - 1], neighbour, edge_bad):
            break
        first -= 1
        edge_bad = first in bad or suspicious(neighbour)
    # At the media edges, a clean word bounds the window like a clean neighbour would.
    if first > 0:
        left = _pause(reach[first - 1], words[first].start, edge_bad, left=True)
    else:
        clean = not edge_bad and words[0].start >= PAUSE_SECONDS
        left = _pause(0.0, words[0].start, False, left=True) if clean else (0.0, 0.0)

    edge_bad = True
    while last + 1 < len(words):
        neighbour = words[last + 1]
        if not _absorb(neighbour.start - reach[last], neighbour, edge_bad):
            break
        last += 1
        edge_bad = last in bad or suspicious(neighbour)
    if last + 1 < len(words):
        right = _pause(words[last + 1].start, reach[last], edge_bad, left=False)
    elif edge_bad or duration - reach[last] < PAUSE_SECONDS:
        right = (duration, duration)
    else:
        right = _pause(duration, reach[last], False, left=False)
    return Window(left, right), last


def plan(words: Sequence[Word], duration: float) -> list[Window]:
    """Return merged repair windows for spoken ``words``, or raise if the caps are exceeded."""
    bad = faults(words)
    # A long word can end after later words. Pauses start where every earlier word ends.
    reach = list(itertools.accumulate((word.end for word in words), max))
    expanded: list[Window] = []
    covered = -1
    for span in _seeds(bad):
        # A seed inside an earlier expansion would only repeat that walk.
        if span[1] <= covered:
            continue
        window, covered = _expand(words, reach, bad, span, duration, covered + 1)
        expanded.append(window)
    windows: list[Window] = []
    for window in sorted(expanded, key=lambda item: item.left):
        # Merge by time: neighbouring faults often share one corrupted stretch of audio.
        if windows and window.left[0] <= windows[-1].right[1] + MERGE_GAP_SECONDS:
            previous = windows[-1]
            windows[-1] = Window(previous.left, max(previous.right, window.right))
        else:
            windows.append(window)
    if any(window.longest > window_limit(duration) for window in windows):
        raise TimingFault("A timing repair window exceeds the window limit")
    if sum(window.longest for window in windows) > repair_allowance(duration):
        raise TimingFault("Timing repairs exceed the audio allowance")
    return windows


def window_limit(duration: float) -> float:
    return min(MAX_WINDOW_SECONDS, duration / REPAIR_ATTEMPTS)


def repair_allowance(duration: float) -> float:
    """Repair audio one plan may cover: one permitted window, or a fraction of long media."""
    return max(duration * REPAIR_FRACTION, window_limit(duration))

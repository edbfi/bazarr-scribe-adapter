"""Pick a few seconds of likely dialogue from long PCM for a paid language check.

Scribe bills silence and music like speech, so the check sends only short windows.
The windows come from several points spread across the audio, away from cold opens,
title music and end credits. Near each point the window with the most syllable-like
loudness changes wins. Steady music changes loudness slowly and silence not at all.
"""

import math
import sys
from array import array
from typing import TYPE_CHECKING

from bazarr_scribe_adapter.scribe import pcm

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import BinaryIO

WINDOW_SECONDS = 8
SEARCH_SECONDS = 90
# A second attempt listens to other scenes.
ANCHORS = ((0.2, 0.4, 0.6, 0.8), (0.1, 0.3, 0.5, 0.7))
# Audio no longer than one attempt is sent whole, once.
WHOLE_SECONDS = WINDOW_SECONDS * len(ANCHORS[0])
FIRST_SAMPLES = WHOLE_SECONDS * pcm.SAMPLE_RATE
MAX_SAMPLES = WINDOW_SECONDS * sum(len(anchors) for anchors in ANCHORS) * pcm.SAMPLE_RATE

_FRAME = pcm.FRAME_SAMPLES
_STEP_FRAMES = 25
# Syllables arrive every 100 to 300 ms. Compare frames 100 ms apart.
_LAG_FRAMES = 5
_MAX_DELTA_DB = 20.0
# Frames this far above the quietest tenth of the search range count as sound.
_ACTIVE_DB = 10.0
# About -50 dBFS. Quieter frames never count as sound.
_FLOOR_DB = 40.0

type Ranges = list[tuple[int, int]]


def plans(audio: BinaryIO) -> Iterator[Ranges]:
    """Yield the sample ranges for each attempt, planning each only when it is needed."""
    total = pcm.total_samples(audio)
    if total <= WHOLE_SECONDS * pcm.SAMPLE_RATE:
        yield [(0, total)]
        return
    for anchors in ANCHORS:
        yield _choose(audio, total, anchors)


def excerpt(audio: BinaryIO, ranges: Ranges) -> bytes:
    return b"".join(pcm.read(audio, first, end) for first, end in ranges)


def _choose(audio: BinaryIO, total: int, anchors: tuple[float, ...]) -> Ranges:
    window = WINDOW_SECONDS * pcm.SAMPLE_RATE
    # All anchors are 0.1 of the audio apart, so search ranges never overlap. On audio
    # under 160 s the windows are wider than the ranges and neighbours may share audio.
    half = min(SEARCH_SECONDS * pcm.SAMPLE_RATE // 2, total // 20)
    ranges: Ranges = []
    for anchor in anchors:
        centre = round(total * anchor)
        low = max(0, centre - half)
        high = min(total, centre + half)
        start = _best(audio, low, high, window)
        ranges.append((start, start + window))
    return ranges


def _levels(audio: BinaryIO, low: int, high: int) -> list[float]:
    samples = array("h")
    samples.frombytes(pcm.read(audio, low, high))
    if sys.byteorder != "little":
        samples.byteswap()
    levels: list[float] = []
    for offset in range(0, len(samples) - _FRAME + 1, _FRAME):
        frame = samples[offset : offset + _FRAME]
        levels.append(10 * math.log10(math.sumprod(frame, frame) / _FRAME + 1))
    return levels


def _best(audio: BinaryIO, low: int, high: int, window: int) -> int:
    """Return the start of the most speech-like window in ``[low, high)``."""
    if high - low <= window:
        # Short audio: centre the window on the range and keep it inside the audio.
        return max(0, min((low + high - window) // 2, pcm.total_samples(audio) - window))
    levels = _levels(audio, low, high)
    floor = sorted(levels)[len(levels) // 10]
    threshold = max(floor + _ACTIVE_DB, _FLOOR_DB)
    active = [level > threshold for level in levels]
    # Prefix sums of sounding frames and of loudness changes across sounding frames.
    sounding = [0]
    change = [0.0]
    for index, level in enumerate(levels):
        sounding.append(sounding[-1] + active[index])
        previous = index - _LAG_FRAMES
        delta = 0.0
        if previous >= 0 and (active[index] or active[previous]):
            delta = min(abs(level - levels[previous]), _MAX_DELTA_DB)
        change.append(change[-1] + delta)
    frames = window // _FRAME
    best, best_score = 0, -1.0
    for first in range(0, len(levels) - frames + 1, _STEP_FRAMES):
        end = first + frames
        score = (sounding[end] - sounding[first]) * (change[end] - change[first])
        # Ties keep the earliest window so a retry picks the same audio.
        if score > best_score:
            best, best_score = first, score
    return low + best * _FRAME

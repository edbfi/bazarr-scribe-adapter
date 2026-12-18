"""Read sample ranges from the 16 kHz mono s16le spool and cut it at quiet frames."""

import itertools
import math
import sys
from array import array
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import BinaryIO

SAMPLE_RATE = 16_000
SAMPLE_BYTES = 2
FRAME_SAMPLES = SAMPLE_RATE // 50
MIN_PIECE_SAMPLES = SAMPLE_RATE // 10
MAX_PIECE_SECONDS = 60
# Target shorter pieces so a cut can move to the quietest nearby frame and still fit.
TARGET_PIECE_SECONDS = 50
SPLIT_SEARCH_SECONDS = 5


def total_samples(audio: BinaryIO) -> int:
    _ = audio.seek(0, 2)
    return audio.tell() // SAMPLE_BYTES


def read(audio: BinaryIO, first: int, end: int) -> bytes:
    _ = audio.seek(first * SAMPLE_BYTES)
    data = audio.read((end - first) * SAMPLE_BYTES)
    if len(data) != (end - first) * SAMPLE_BYTES:
        raise OSError("PCM spool ended before the requested range")
    return data


def quietest(audio: BinaryIO, low: int, high: int) -> int:
    """Return the centre of the lowest-energy 20 ms frame in ``[low, high)``."""
    if high - low < FRAME_SAMPLES:
        return (low + high) // 2
    samples = array("h")
    samples.frombytes(read(audio, low, high))
    if sys.byteorder != "little":
        samples.byteswap()
    best, best_energy = low, math.inf
    for offset in range(0, len(samples) - FRAME_SAMPLES + 1, FRAME_SAMPLES):
        energy = sum(value * value for value in samples[offset : offset + FRAME_SAMPLES])
        # Ties keep the earliest frame so repeated planning picks the same cut.
        if energy < best_energy:
            best, best_energy = low + offset, energy
    return best + FRAME_SAMPLES // 2


def cut(audio: BinaryIO, low: float, high: float, limit: int) -> int:
    """Choose a cut sample inside a pause given in seconds, clamped to the audio."""
    first = min(limit, max(0, math.ceil(low * SAMPLE_RATE)))
    end = min(limit, max(first, math.floor(high * SAMPLE_RATE)))
    return quietest(audio, first, end)


def split(audio: BinaryIO, first: int, end: int) -> list[tuple[int, int]]:
    """Split ``[first, end)`` into pieces of at most 60 s at low-energy frames."""
    length = end - first
    if length <= MAX_PIECE_SECONDS * SAMPLE_RATE:
        return [(first, end)]
    count = math.ceil(length / (TARGET_PIECE_SECONDS * SAMPLE_RATE))
    search = SPLIT_SEARCH_SECONDS * SAMPLE_RATE
    cuts = [first]
    for index in range(1, count):
        ideal = first + length * index // count
        cuts.append(quietest(audio, ideal - search, ideal + search))
    cuts.append(end)
    return list(itertools.pairwise(cuts))

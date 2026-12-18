import io
import itertools
import random
import sys
import unittest
from array import array
from typing import final

from bazarr_scribe_adapter.scribe import pcm

RATE = pcm.SAMPLE_RATE
FRAME = pcm.FRAME_SAMPLES


def audio_of(samples: array[int]) -> io.BytesIO:
    if sys.byteorder != "little":
        samples.byteswap()
    return io.BytesIO(samples.tobytes())


def loud(seconds: float, seed: int = 1) -> array[int]:
    generator = random.Random(seed)
    return array("h", (generator.randint(-9000, 9000) for _ in range(int(seconds * RATE))))


def steady(seconds: float) -> array[int]:
    """Constant loud signal, so every frame ties unless silence is injected."""
    return array("h", [8000]) * int(seconds * RATE)


def silence(samples: array[int], start: int, frames: int = 1) -> None:
    samples[start : start + frames * FRAME] = array("h", [0]) * (frames * FRAME)


@final
class ReadTests(unittest.TestCase):
    def test_total_samples_and_exact_range(self) -> None:
        samples = array("h", range(100))
        audio = audio_of(samples)
        self.assertEqual(pcm.total_samples(audio), 100)
        data = pcm.read(audio, 10, 20)
        self.assertEqual(len(data), 20)
        decoded = array("h")
        decoded.frombytes(data)
        if sys.byteorder != "little":
            decoded.byteswap()
        self.assertEqual(list(decoded), list(range(10, 20)))

    def test_reading_past_the_end_raises(self) -> None:
        audio = audio_of(array("h", range(50)))
        with self.assertRaises(OSError):
            _ = pcm.read(audio, 40, 60)
        with self.assertRaises(OSError):
            _ = pcm.read(audio, 80, 90)


@final
class QuietestTests(unittest.TestCase):
    def test_lands_in_the_silent_gap(self) -> None:
        samples = loud(4)
        gap = 24_000  # frame aligned from the start of the search range
        silence(samples, gap, frames=3)
        audio = audio_of(samples)
        found = pcm.quietest(audio, 0, 4 * RATE)
        self.assertEqual(found, gap + FRAME // 2)

    def test_search_range_not_aligned_to_the_start_of_the_file(self) -> None:
        samples = loud(4)
        silence(samples, 30_000 + 5 * FRAME)
        found = pcm.quietest(audio_of(samples), 30_000, 40_000)
        self.assertEqual(found, 30_000 + 5 * FRAME + FRAME // 2)

    def test_ties_keep_the_earliest_frame(self) -> None:
        audio = audio_of(steady(2))
        self.assertEqual(pcm.quietest(audio, 3200, 20_000), 3200 + FRAME // 2)

    def test_range_shorter_than_a_frame_returns_the_middle(self) -> None:
        self.assertEqual(pcm.quietest(io.BytesIO(b""), 100, 200), 150)


@final
class CutTests(unittest.TestCase):
    def test_cut_stays_inside_the_pause(self) -> None:
        samples = loud(4)
        silence(samples, 24_000)
        silence(samples, 8_000, frames=5)
        audio = audio_of(samples)
        # The quieter-looking gap at 0.5 s is outside the pause and must be ignored.
        self.assertEqual(pcm.cut(audio, 1.0, 2.0, 4 * RATE), 24_000 + FRAME // 2)

    def test_cut_clamps_to_the_audio(self) -> None:
        samples = loud(4)
        audio = audio_of(samples)
        limit = len(samples)
        found = pcm.cut(audio, 3.5, 9.0, limit)
        self.assertGreaterEqual(found, 3.5 * RATE)
        self.assertLessEqual(found, limit)
        self.assertEqual(pcm.cut(audio, 10.0, 11.0, limit), limit)
        self.assertEqual(pcm.cut(audio, -2.0, 0.0, limit), 0)

    def test_inverted_pause_collapses_to_its_start(self) -> None:
        audio = audio_of(loud(4))
        self.assertEqual(pcm.cut(audio, 2.0, 1.0, 4 * RATE), 2 * RATE)


@final
class SplitTests(unittest.TestCase):
    def assert_tiles(self, pieces: list[tuple[int, int]], first: int, end: int) -> None:
        self.assertEqual(pieces[0][0], first)
        self.assertEqual(pieces[-1][1], end)
        for (_, stop), (start, _) in itertools.pairwise(pieces):
            self.assertEqual(stop, start)
        for start, stop in pieces:
            self.assertGreater(stop, start)
            self.assertLessEqual(stop - start, pcm.MAX_PIECE_SECONDS * RATE)

    def test_long_region_is_cut_at_quiet_points_near_the_ideal(self) -> None:
        first, end = 10 * RATE, 160 * RATE
        length = end - first
        samples = steady(170)
        quiet = [first + length * index // 3 + 32_000 for index in (1, 2)]
        for position in quiet:
            silence(samples, position)
        pieces = pcm.split(audio_of(samples), first, end)
        self.assertEqual(len(pieces), 3)
        self.assert_tiles(pieces, first, end)
        self.assertEqual([stop for _, stop in pieces[:-1]], [q + FRAME // 2 for q in quiet])

    def test_just_over_sixty_seconds_is_two_pieces(self) -> None:
        audio = audio_of(steady(70))
        self.assertEqual(pcm.split(audio, 0, 60 * RATE), [(0, 60 * RATE)])
        pieces = pcm.split(audio, 0, 60 * RATE + 1)
        self.assertEqual(len(pieces), 2)
        self.assert_tiles(pieces, 0, 60 * RATE + 1)

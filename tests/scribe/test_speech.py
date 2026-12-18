import io
import math
import random
import unittest
from array import array
from typing import override

from bazarr_scribe_adapter.scribe import speech

RATE = 16_000


def silence(seconds: float) -> array[int]:
    return array("h", bytes(round(seconds * RATE) * 2))


def music(seconds: float) -> array[int]:
    # A loud steady chord, like a title theme.
    second = array(
        "h", (round(3000 * (math.sin(n * 0.17) + math.sin(n * 0.23))) for n in range(RATE))
    )
    return (second * math.ceil(seconds))[: round(seconds * RATE)]


def dialogue(seconds: float, seed: int = 1) -> array[int]:
    # Syllables: noise bursts of 120 to 250 ms separated by short dips.
    rng = random.Random(seed)
    samples = array("h")
    while len(samples) < seconds * RATE:
        burst = rng.randint(1920, 4000)
        level = rng.randint(3000, 9000)
        samples.extend(round(rng.gauss(0, level / 3)) for _ in range(burst))
        samples.extend(round(rng.gauss(0, 30)) for _ in range(rng.randint(800, 2400)))
    return samples[: round(seconds * RATE)]


def spool(*parts: array[int]) -> io.BytesIO:
    joined = array("h")
    for part in parts:
        joined.extend(part)
    return io.BytesIO(joined.tobytes())


class SpeechTests(unittest.TestCase):
    def test_short_audio_is_sent_whole_once(self) -> None:
        audio = spool(dialogue(speech.WHOLE_SECONDS))
        self.assertEqual(list(speech.plans(audio)), [[(0, speech.WHOLE_SECONDS * RATE)]])

    def test_windows_prefer_dialogue_over_music_and_silence(self) -> None:
        # 200 s of audio: each search range spans 20 s around its anchor. Near the
        # 80 s anchor, music and then dialogue. Near 120 s, silence and then dialogue.
        # The other ranges hold only music.
        audio = spool(
            music(80), dialogue(10), music(20), silence(12), dialogue(10, seed=2), music(68)
        )
        first, second = list(speech.plans(audio))
        window = speech.WINDOW_SECONDS * RATE
        for ranges in (first, second):
            self.assertEqual(len(ranges), 4)
            self.assertTrue(all(end - start == window for start, end in ranges))
        self.assertGreaterEqual(first[1][0], 80 * RATE)
        self.assertLessEqual(first[1][1], 90 * RATE)
        self.assertGreaterEqual(first[2][0], 120 * RATE)
        self.assertLessEqual(first[2][1], 130 * RATE)
        # The second attempt hears other scenes. The excerpt joins the windows.
        self.assertTrue(all(a_end <= b or b_end <= a for a, a_end in first for b, b_end in second))
        excerpt = speech.excerpt(audio, first)
        self.assertEqual(len(excerpt), 4 * window * 2)
        self.assertEqual(excerpt[: window * 2], audio.getvalue()[first[0][0] * 2 : first[0][1] * 2])

    def test_audio_just_over_the_whole_limit_stays_in_bounds(self) -> None:
        total = speech.WHOLE_SECONDS * RATE + 2
        audio = spool(dialogue(total / RATE))
        for ranges in speech.plans(audio):
            self.assertTrue(all(0 <= start < end <= total for start, end in ranges))

    def test_long_audio_bounds_every_search(self) -> None:
        total = 3 * 3600 * RATE
        ranges = speech._choose(  # pyright: ignore[reportPrivateUsage]  # exercises range bounds without three hours of PCM
            _Silent(total), total, speech.ANCHORS[0]
        )
        half = speech.SEARCH_SECONDS * RATE // 2
        for anchor, (start, _end) in zip(speech.ANCHORS[0], ranges, strict=True):
            self.assertEqual(start, round(total * anchor) - half)
        self.assertEqual(sum(end - start for start, end in ranges) * 2, speech.MAX_SAMPLES)


class _Silent(io.BytesIO):
    """A seekable view of silent PCM of any length."""

    def __init__(self, samples: int) -> None:
        super().__init__()
        self.samples: int = samples
        self.position: int = 0

    @override
    def seek(self, offset: int, whence: int = 0) -> int:
        self.position = offset if whence == 0 else self.samples * 2 + offset
        return self.position

    @override
    def tell(self) -> int:
        return self.position

    @override
    def read(self, size: int | None = -1) -> bytes:
        size = self.samples * 2 - self.position if size is None or size < 0 else size
        self.position += size
        return bytes(size)

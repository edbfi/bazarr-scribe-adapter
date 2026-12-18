"""Stacked runs of confident words keep their text with spread timing; loops still fail."""

import json
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, final

from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.rendering import render_srt
from bazarr_scribe_adapter.scribe.repair import LADDER, accept, rebuild, retimed
from bazarr_scribe_adapter.scribe.spans import (
    CLUSTER_WINDOW_SECONDS,
    LOW_LOGPROB,
    MAX_CLUSTER_WORDS,
    MAX_RETIMED_WORD_SECONDS,
    MAX_ZERO_LENGTH_RUN,
    MIN_RETIMED_WORD_SECONDS,
    agree,
    faults,
    retime,
)
from bazarr_scribe_adapter.scribe.transcript import Word, parse_tokens
from bazarr_scribe_adapter.scribe.validation import validate_srt

from .tokens import word

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

RATE = 16_000
PROFILE = Profile("tr", "tur")
SPACE: Mapping[str, object] = {"type": "spacing", "text": " "}
LENGTH = 14.0


def spoken(text: str, start: float, end: float, logprob: float | None = None) -> Word:
    return Word(text, start, end, True, False, logprob)


def stack(text: str, at: float, count: int, logprob: float | None = -0.1) -> list[Word]:
    return [spoken(text, at, at, logprob) for _ in range(count)]


def chant() -> list[Word]:
    """Rapid repeats stacked on one instant between normally timed, confident speech."""
    return [
        spoken("Haydi", 4.9, 5.3, -0.01),
        spoken("gidin.", 5.35, 5.72, -0.02),
        *stack("dur,", 7.30, 12, -0.0),
        spoken("dur,", 7.94, 8.2, -0.01),
        spoken("artık.", 8.3, 8.8, -0.03),
    ]


def chant_v3() -> list[Word]:
    """The production slice as scribe_v3 returned it, with synthetic text (13.5 s).

    Five isolated zero-length repeats, a stack of 12 and a stack of 7: 24 zero-length
    words in all, but only the stack of 12 is a fault.
    """
    return [
        spoken("dur,", 0.0, 0.0, -0.08),
        spoken("dur,", 0.44, 1.08, -0.0),
        spoken("dur,", 1.08, 1.08, -0.0),
        spoken("dur,", 1.10, 1.12, -0.0),
        spoken("dur,", 1.12, 1.12, -0.0),
        spoken("dur,", 1.14, 1.36, -0.01),
        spoken("dur,", 1.48, 1.48, -0.01),
        *CALL_V3,
        spoken("dur,", 5.44, 5.56, -0.0),
        spoken("dur,", 5.58, 5.68, -0.0),
        spoken("dur,", 5.68, 5.68, -0.0),
        spoken("dur,", 5.68, 5.72, -0.0),
        *stack("dur,", 7.30, 12, -0.01),
        spoken("dur,", 7.94, 8.14, -0.0),
        spoken("dur,", 10.50, 10.52, -0.0),
        spoken("dur,", 10.52, 10.56, -0.0),
        *stack("dur,", 11.58, 7, -0.09),
        *ANSWER,
    ]


def chant_v2() -> list[Word]:
    """The same slice from scribe_v2: one zero-length run joins stacks 3 s apart."""
    return [
        *stack("dur,", 0.0, 5, -0.0),
        spoken("dur,", 0.02, 0.02, -0.0),
        spoken("dur,", 0.88, 0.90, -0.0),
        spoken("dur,", 0.90, 1.10, -0.0),
        spoken("dur,", 1.48, 1.48, -0.0),
        *CALL_V2,
        spoken("dur,", 5.44, 5.54, -0.0),
        spoken("dur,", 5.58, 5.68, -0.0),
        spoken("dur,", 5.68, 5.68, -0.0),
        spoken("dur,", 5.68, 5.70, -0.0),
        spoken("dur,", 5.76, 5.76, -0.0),
        spoken("dur,", 5.76, 5.82, -0.0),
        *stack("dur,", 7.30, 6, -0.0),
        spoken("dur,", 7.94, 8.50, -0.0),
        *stack("dur,", 8.50, 6, -0.0),
        *stack("dur,", 11.58, 5, -0.0),
        spoken("dur,", 11.58, 11.58, -0.02),
        spoken("dur,", 11.58, 11.58, -0.10),
        *ANSWER,
    ]


CALL_V3 = [
    spoken("Kapıyı", 1.52, 2.06, -0.0),
    spoken("kapat.", 2.12, 2.54, -0.0),
    spoken("Ne", 3.92, 4.02, -0.87),
    spoken("oldu?", 4.08, 4.20, -0.01),
    spoken("Ne", 4.40, 4.52, -0.0),
    spoken("oldu?", 4.54, 4.70, -0.0),
]
CALL_V2 = [
    spoken("Kapıyı", 1.52, 2.02, -0.0),
    spoken("kapat.", 2.12, 2.56, -0.0),
    spoken("Ne", 3.92, 4.02, -0.0),
    spoken("oldu?", 4.06, 4.24, -0.09),
    spoken("Ne", 4.40, 4.52, -0.0),
    spoken("oldu?", 4.54, 4.70, -0.0),
]
ANSWER = [
    spoken("Haydi", 11.62, 11.86, -0.0),
    spoken("çıkın", 11.90, 12.14, -0.0),
    spoken("hemen", 12.20, 12.54, -0.0),
    spoken("buradan.", 12.58, 13.08, -0.0),
]
CHANT_LENGTH = 13.5


def response(*parts: Sequence[Mapping[str, object]]) -> dict[str, object]:
    tokens: list[Mapping[str, object]] = []
    for part in parts:
        for token in part:
            if tokens and token.get("type") == "word" and str(token["text"])[0].isalnum():
                tokens.append(SPACE)
            tokens.append(token)
    return {"language_code": "tur", "words": tokens}


def tokens(words: list[Word]) -> list[dict[str, object]]:
    return [
        {
            **word(w.text, w.start, w.end),
            **({"logprob": w.logprob} if w.logprob is not None else {}),
        }
        for w in words
    ]


def parsed(transcript: object, length: float = LENGTH) -> list[Word]:
    return [w for w in parse_tokens(transcript, length, PROFILE) if not w.audio_event]


@final
class RetimeRuleTests(unittest.TestCase):
    def test_stacked_chant_is_spread_across_its_silence(self) -> None:
        words = chant()
        self.assertTrue(faults(words))
        times = retime(words, LENGTH)
        assert times is not None
        self.assertEqual(sorted(times), list(range(2, 14)))
        # The previous word ends at 5.72 s and the next starts at 7.94 s.
        self.assertAlmostEqual(times[2][0], 5.72)
        self.assertAlmostEqual(times[13][1], 7.94)
        steps = [end - start for start, end in times.values()]
        self.assertTrue(all(abs(step - 2.22 / 12) < 1e-9 for step in steps))
        moved = [
            spoken(w.text, *times[index]) if index in times else w for index, w in enumerate(words)
        ]
        self.assertEqual(faults(moved), set())

    def test_nothing_to_retime_without_a_faulting_run(self) -> None:
        clean = [spoken("bir", 1.0, 1.3), *stack("iki", 2.0, MAX_ZERO_LENGTH_RUN - 1)]
        self.assertEqual(retime([*clean, spoken("üç", 3.0, 3.3)], LENGTH), {})
        # A fast loop with real durations has nothing to retime. The rate rule still fails it.
        loop = [
            spoken(t, i * 0.025, i * 0.025 + 0.02) for i in range(20) for t in ("Ali", "nerede?")
        ]
        self.assertFalse(retime(loop, LENGTH))
        self.assertTrue(faults(loop))

    def test_a_long_silence_bounds_the_run_around_its_stamp(self) -> None:
        words = [spoken("bir", 0.5, 1.0), *stack("dur", 10.0, 8), spoken("iki", 20.0, 20.4)]
        times = retime(words, 30.0)
        assert times is not None
        span = 8 * MAX_RETIMED_WORD_SECONDS
        self.assertAlmostEqual(times[1][0], 10.0 - span / 2)
        self.assertAlmostEqual(times[8][1], 10.0 + span / 2)
        # A stamp beside the next word keeps the run inside the silence before it.
        words = [spoken("bir", 0.5, 1.0), *stack("dur", 11.58, 8), spoken("Çıkın", 11.62, 12.0)]
        times = retime(words, 30.0)
        assert times is not None
        self.assertAlmostEqual(times[1][0], 11.62 - span)
        self.assertAlmostEqual(times[8][1], 11.62)

    def test_a_lone_word_at_the_slice_end_is_not_spread(self) -> None:
        # It would start a cue at the slice end, so the ladder moves on instead.
        words = [spoken("bir", 0.5, 1.0), *stack("dur", 3.0, 8), *stack("dur", 10.0, 1)]
        self.assertIsNone(retime(words, 10.0))
        # Within a millisecond the cue would still start at the end once rendered.
        self.assertIsNone(retime(words, 10.00025))
        self.assertIsNotNone(retime(words[:-1], 10.0))

    def test_runs_at_the_slice_edges_use_the_edges(self) -> None:
        words = [*stack("dur", 0.0, 8), spoken("bir", 1.5, 1.9), *stack("dur", 3.0, 8)]
        times = retime(words, 3.0)
        assert times is not None
        self.assertAlmostEqual(times[0][0], 0.0)
        self.assertAlmostEqual(times[7][1], 1.5)
        self.assertAlmostEqual(times[9][0], 1.9)
        self.assertAlmostEqual(times[16][1], 3.0)

    def test_silence_must_fit_an_ordinary_speaking_rate(self) -> None:
        for count in (8, 16):
            fits = count * MIN_RETIMED_WORD_SECONDS
            for gap, expected in ((fits, True), (fits - 0.01, False)):
                with self.subTest(count=count, gap=gap):
                    words = [spoken("bir", 0.0, 1.0), *stack("dur", 1.0, count)]
                    words.append(spoken("iki", 1.0 + gap, 1.5 + gap))
                    self.assertIs(retime(words, LENGTH) is not None, expected)
        # A gap of exactly one second fits eight words despite float rounding.
        words = [spoken("bir", 0.0, 0.4), *stack("dur", 0.9, 8), spoken("iki", 1.4, 1.8)]
        self.assertIsNotNone(retime(words, LENGTH))

    def test_a_run_must_be_stacked_within_one_cluster_window(self) -> None:
        # A run smeared over more than half a second is no stack.
        for spacing, expected in ((CLUSTER_WINDOW_SECONDS / 7, True), (0.1, False)):
            with self.subTest(spacing=spacing):
                words = [spoken("bir", 0.0, 0.5)]
                words.extend(stack("dur", 1.0 + i * spacing, 1)[0] for i in range(8))
                words.append(spoken("iki", 40.0, 40.5))
                self.assertIs(retime(words, 60.0) is not None, expected)
        # Lone words seconds apart keep their stamps, so nothing is respaced and the run
        # still faults.
        words = [spoken("bir", 0.0, 0.5), *(stack("dur", 1.0 + i * 4, 1)[0] for i in range(8))]
        self.assertEqual(retime([*words, spoken("iki", 40.0, 40.5)], 60.0), {})
        # A lone word between two stacks stays put and bounds both.
        words = [spoken("bir", 0.0, 0.5), *stack("dur", 2.0, 11), *stack("dur", 5.0, 1)]
        words += [*stack("dur", 8.0, 11), spoken("iki", 10.0, 10.5)]
        times = retime(words, LENGTH)
        assert times is not None
        self.assertNotIn(12, times)
        self.assertLessEqual(times[11][1], 5.0)
        self.assertGreaterEqual(times[13][0], 5.0)
        # Two stacks separated by silence in one run share it at the midpoint of their stamps.
        words = [spoken("bir", 7.94, 8.5), *stack("dur", 8.5, 6), *stack("dur", 11.58, 7)]
        times = retime([*words, spoken("Haydi", 11.62, 11.86)], LENGTH)
        assert times is not None
        middle = (8.5 + 11.58) / 2
        self.assertAlmostEqual(times[1][0], 8.5)
        self.assertAlmostEqual(times[6][1], middle)
        self.assertAlmostEqual(times[7][0], middle)
        self.assertAlmostEqual(times[13][1], 11.62)
        # Stamps exactly half a second apart are stacked despite float rounding.
        words = [spoken("bir", 0.0, 0.5), *stack("dur", 0.6, 4), *stack("dur", 1.1, 4)]
        self.assertIsNotNone(retime([*words, spoken("iki", 40.0, 40.5)], 60.0))

    def test_a_slice_moves_fewer_words_than_one_cluster_fault(self) -> None:
        timed = spoken("bir", 0.0, 0.5)
        tail = spoken("son", 40.0, 40.5)
        shapes = {
            "one stack": ([timed, *stack("dur", 5.0, MAX_CLUSTER_WORDS - 1), tail], True),
            "one cluster": ([timed, *stack("dur", 5.0, MAX_CLUSTER_WORDS), tail], False),
            "many stacks": (
                [timed]
                + [
                    w
                    for t in (4, 8, 12)
                    for w in [*stack("dur", t, 8), spoken("ve", t + 2, t + 2.3)]
                ]
                + [tail],
                False,
            ),
            # Short stacks the detector allows stay put and do not count. The production
            # chant has exactly this shape, so only the other model hearing every stack
            # can tell it from a loop.
            "short stacks": (
                [timed, *stack("Ah!", 2.0, 8)]
                + [
                    w
                    for t in (4, 8, 12)
                    for w in [spoken("Ah!", t, t + 0.2), *stack("Ah!", t + 1, 7)]
                ]
                + [tail],
                True,
            ),
            # A stack beside a timed word is already a cluster fault before spreading.
            "beside a cluster": (
                [timed, *stack("Ah!", 6.0, 23), spoken("Ah!", 6.01, 6.2), tail],
                False,
            ),
            # Speech beside the stack must be credible, not stretched or doubtful.
            "doubtful speech": ([*stack("dur", 5.0, 8), spoken("bir", 9.0, 9.4, -2.0)], False),
            "only a sliver": ([*stack("hayır", 5.0, 8), spoken("hayır", 5.0, 5.02)], False),
            # Stamps a tenth of a second apart are long enough despite float rounding.
            "a tenth": ([*stack("hayır", 5.0, 8), spoken("evet", 1.1, 1.2)], True),
        }
        for name, (words, expected) in shapes.items():
            with self.subTest(name):
                self.assertIs(retime(words, 60.0) is not None, expected)

    def test_every_word_in_the_run_must_be_confident(self) -> None:
        # A run without a logprob cannot show it is confident.
        for logprob, expected in ((None, False), (LOW_LOGPROB, True), (LOW_LOGPROB - 0.01, False)):
            with self.subTest(logprob=logprob):
                words = [
                    spoken("bir", 0.0, 0.5),
                    *stack("dur", 3.0, 7),
                    *stack("yok", 3.0, 1, logprob),
                ]
                words.append(spoken("iki", 6.0, 6.5))
                self.assertIs(retime(words, LENGTH) is not None, expected)
        # One doubtful run fails the whole slice, even if another run qualifies.
        words = [*stack("dur", 1.0, 8), spoken("bir", 2.0, 2.5), *stack("yok", 4.0, 8, -2.3)]
        self.assertIsNone(retime([*words, spoken("iki", 9.0, 9.5)], LENGTH))

    def test_both_production_rungs_are_respaced(self) -> None:
        for name, words in (("v3", chant_v3()), ("v2", chant_v2())):
            with self.subTest(name):
                self.assertTrue(faults(words))
                times = retime(words, CHANT_LENGTH)
                assert times is not None
                moved = [
                    spoken(w.text, *times[index]) if index in times else w
                    for index, w in enumerate(words)
                ]
                self.assertEqual(faults(moved), set())
                self.assertEqual(
                    sorted(w.start for w in moved), [w.start for w in moved], "monotonic"
                )

    def test_models_agree_on_words_however_often_one_repeats(self) -> None:
        for mine, theirs in ((chant_v3(), chant_v2()), (chant_v2(), chant_v3())):
            times = retime(mine, CHANT_LENGTH)
            assert times is not None
            self.assertTrue(agree(mine, theirs, times))
        v3, v2 = chant_v3(), chant_v2()
        times = retime(v3, CHANT_LENGTH)
        assert times is not None
        # Different speech around the same chant is no agreement.
        other = [*v2[:9], spoken("Sus", 2.0, 2.3), spoken("artık.", 2.4, 2.9), *v2[15:]]
        self.assertFalse(agree(v3, other, times))
        # Shared context is not enough: the other model must repeat the moved word there.
        heard = [spoken(t, i, i + 0.3) for i, t in enumerate(["Gel", "bak", "şimdi", "git"])]
        words = [*heard[:2], *stack("Ah!", 2.5, 8), *heard[2:]]
        spread = {index: (2.3 + 0.1 * index, 2.4 + 0.1 * index) for index in range(2, 10)}
        for between, expected in (
            ([spoken("Of!", 2.5, 2.8)], False),
            ([spoken("Ah!", 2.5, 2.8)], False),
            (stack("Ah!", 2.5, 3), True),
        ):
            with self.subTest(between=[w.text for w in between]):
                self.assertIs(agree(words, [*heard[:2], *between, *heard[2:]], spread), expected)
        # A repeat heard elsewhere does not vouch for the stack.
        early = [*heard[:2], *stack("Ah!", 1.0, 2), *stack("Ah!", 7.0, 8), *heard[2:]]
        moved = {index: (6.0 + 0.2 * index, 6.2 + 0.2 * index) for index in range(4, 12)}
        late = [*heard[:2], *stack("Ah!", 1.0, 2), *stack("Of!", 7.0, 8), *heard[2:]]
        self.assertFalse(agree(early, late, moved))
        # Neither does a repeat in a neighbouring stack of the same run.
        two = [*heard[:2], *stack("Ah!", 2.0, 8), *stack("Ah!", 9.0, 8), *heard[2:]]
        spread = {2 + i: (1.0 + 0.25 * i, 1.25 + 0.25 * i) for i in range(8)}
        spread |= {10 + i: (8.0 + 0.25 * i, 8.25 + 0.25 * i) for i in range(8)}
        other = [*heard[:2], *stack("Ah!", 2.0, 8), *stack("Of!", 9.0, 8), *heard[2:]]
        self.assertTrue(agree(two, two, spread))
        self.assertFalse(agree(two, other, spread))
        # Each stack needs its own share of repeats from the other model: a few heard
        # words cannot vouch for a large stack, for two stacks at once, or from afar.
        context = [*heard[:2], spoken("Ah!", 1.0, 1.2)]
        stacks = [*context, *stack("Ah!", 3.0, 8), *stack("Ah!", 4.0, 8), *heard[2:]]
        spread = {3 + i: (2.0 + 0.125 * i, 2.125 + 0.125 * i) for i in range(16)}
        cases = {
            "two nearby": ([*context, *stack("Ah!", 3.2, 2), *heard[2:]], False),
            "enough for one": ([*context, *stack("Ah!", 3.2, 3), *heard[2:]], False),
            "long words": (
                [*context, *(spoken("Ah!", 1.0, 22.0) for _ in range(6)), *heard[2:]],
                False,
            ),
            "both heard": ([*context, *stack("Ah!", 3.2, 6), *heard[2:]], True),
        }
        for name, (theirs, expected) in cases.items():
            with self.subTest(name):
                self.assertIs(agree(stacks, theirs, spread), expected)
        # Stacks retiming leaves in place must be heard too.
        unmoved = [*heard[:2], *(w for t in (3, 5, 7) for w in stack("Ah!", t, 7)), *heard[2:]]
        for theirs, expected in ((heard, False), (unmoved, True)):
            self.assertIs(agree(unmoved, theirs, {}), expected)
        # A stack spans one cluster window from its first word: stamps 0.4 s apart do not
        # chain stacks into one wider window that far-off repeats could vouch for.
        around = [spoken("Gel", 0.0, 0.3), spoken("bak", 1.0, 1.3)]
        after = [spoken("şimdi", 10.0, 10.3), spoken("git", 11.0, 11.3)]
        chain = [*stack("Ah!", 8.0, 3), *stack("Ah!", 8.4, 1), *stack("Ah!", 8.8, 3)]
        words = [*around, *chain, *after]
        for theirs, expected in (
            (stack("Ah!", 9.2, 3), False),
            ([*stack("Ah!", 8.2, 2), *stack("Ah!", 8.8, 1)], True),
        ):
            self.assertIs(agree(words, [*around, *theirs, *after], {}), expected)
        # A loop in the other model vouches for nothing, however Scribe times its words,
        # but a chant it stacks on one instant counts, however many letters pile up there.
        context = [spoken(w.text, w.start * 5, w.start * 5 + 0.3) for w in heard]
        words = [*context[:2], *stack("Bravo!", 7.5, 8), *context[2:]]
        spread = {2 + i: (7.0 + 0.125 * i, 7.125 + 0.125 * i) for i in range(8)}
        loops = {
            "pileup": (stack("Bravo!", 7.5, MAX_CLUSTER_WORDS), False),
            "timed": ([spoken("Bravo!", 7 + i / 40, 7.02 + i / 40) for i in range(40)], False),
            "mixed": (
                [spoken("Bravo!", 7 + i / 25, 7 + i / 25 + i % 2 / 50) for i in range(24)],
                False,
            ),
            "smeared": ([spoken("Bravo!", 7 + i / 40, 7 + i / 40) for i in range(40)], False),
            "micro stacks": (
                [
                    w
                    for i in range(18)
                    for w in [
                        spoken("Bravo!", 6 + 0.17 * i, 6.02 + 0.17 * i),
                        *stack("Bravo!", 6.08 + 0.17 * i, 2),
                    ]
                ],
                False,
            ),
            "split": (
                [*stack("Bravo!", 7.0, 20), spoken("Bravo!", 7.3, 7.4), *stack("Bravo!", 7.51, 20)],
                False,
            ),
            "periodic": (
                [
                    w
                    for k in range(5)
                    for w in [
                        spoken("Bravo!", 6 + 0.7 * k, 6.05 + 0.7 * k),
                        *stack("Bravo!", 6.3 + 0.7 * k, 8),
                    ]
                ],
                False,
            ),
            "stacked": (stack("Bravo!", 7.5, 13), True),
            "few": (stack("Bravo!", 7.5, 3), True),
        }
        for name, (loop, expected) in loops.items():
            with self.subTest(name):
                self.assertIs(agree(words, [*context[:2], *loop, *context[2:]], spread), expected)
        # Context the other model only says inside a pileup is not shared either.
        piled = [w for t in context for w in stack(t.text, t.start, MAX_CLUSTER_WORDS)]
        theirs = [*piled[: 2 * MAX_CLUSTER_WORDS], *stack("Bravo!", 7.5, 3)]
        self.assertFalse(agree(words, [*theirs, *piled[2 * MAX_CLUSTER_WORDS :]], spread))
        # Copies of the candidate's own spoken repeats beside the stack do not count.
        said = [spoken("dur,", 5.3 + 0.1 * i, 5.38 + 0.1 * i) for i in range(4)]
        words = [*heard[:2], *said, *stack("dur,", 7.3, 12), *heard[2:]]
        spread = {6 + i: (5.68 + 0.19 * i, 5.87 + 0.19 * i) for i in range(12)}
        self.assertFalse(agree(words, [*heard[:2], *said, *heard[2:]], spread))
        self.assertTrue(agree(words, words, spread))
        # Nor do they when the other model stamps them a little later, into the window.
        said = [spoken("dur,", 3.01 + 0.1 * i, 3.09 + 0.1 * i) for i in range(4)]
        later = [spoken(w.text, w.start + 0.35, w.end + 0.35) for w in said]
        words = [*heard[:2], *said, *stack("dur,", 5.0, 12), *heard[2:]]
        spread = {6 + i: (3.85 + 0.19 * i, 4.04 + 0.19 * i) for i in range(12)}
        self.assertFalse(agree(words, [*heard[:2], *later, *heard[2:]], spread))
        # Every copy that can be paired with the candidate's own words is set aside, even
        # where pairing each with its nearest copy would leave some over.
        said = [spoken("dur,", t, t + 0.06) for t in (3.0, 3.08, 3.16, 3.28, 3.38, 3.48)]
        copies = [spoken("dur,", t, t + 0.04) for t in (2.6, 2.65, 2.7, 3.1, 3.15, 3.2)]
        words = [*heard[:2], *stack("dur,", 2.5, 8), *said, *heard[2:]]
        spread = {2 + i: (1.5 + 0.125 * i, 1.625 + 0.125 * i) for i in range(8)}
        self.assertFalse(agree(words, [*heard[:2], *copies, *heard[2:]], spread))
        # A word both models say between two stacks is set aside once, not per stack.
        between = spoken("dur,", 3.5, 3.6)
        words = [*heard[:2], *stack("dur,", 3.0, 8), between, *stack("dur,", 4.0, 8), *heard[2:]]
        spread = {2 + i: (2.0 + 0.125 * i, 2.125 + 0.125 * i) for i in range(8)}
        spread |= {11 + i: (4.0 + 0.125 * i, 4.125 + 0.125 * i) for i in range(8)}
        theirs = [*heard[:2], *stack("dur,", 2.5, 3), between, *stack("dur,", 4.5, 3), *heard[2:]]
        self.assertTrue(agree(words, theirs, spread))
        # A spread repeat must be heard repeating, even in a short stack.
        phrase = [
            *heard[:2],
            *(w for _ in range(2) for w in stack("Ah!", 3.0, 1) + stack("Of!", 3.0, 1)),
        ]
        phrase += heard[2:]
        spread = {2 + i: (2.0 + 0.25 * i, 2.25 + 0.25 * i) for i in range(4)}
        once = [*heard[:2], spoken("Ah!", 3.0, 3.2), spoken("Of!", 3.2, 3.4), *heard[2:]]
        self.assertFalse(agree(phrase, once, spread))
        self.assertTrue(agree(phrase, phrase, spread))
        # Casefolding a Turkish capital İ adds a combining dot that must not matter.
        upper = [spoken("Gel", 0.0, 0.3), *stack("İyi,", 1.0, 8), spoken("bak", 3.0, 3.3)]
        lower = [spoken("gel", 0.0, 0.3), *stack("iyi,", 1.0, 8), spoken("bak", 3.0, 3.3)]
        moved = {1 + i: (0.5 + 0.25 * i, 0.75 + 0.25 * i) for i in range(8)}
        self.assertTrue(agree(upper, lower, moved))
        # Dotted and dotless i are different Turkish letters.
        dotless = [spoken("gel", 0.0, 0.3), *stack("kır,", 1.0, 8), spoken("bak", 3.0, 3.3)]
        dotted = [spoken("gel", 0.0, 0.3), *stack("kir,", 1.0, 8), spoken("bak", 3.0, 3.3)]
        self.assertFalse(agree(dotless, dotted, moved))
        # Combining marks are part of a word: these are different Hindi words.
        hindi = [spoken("कल", 0.0, 0.3), *stack("काला", 1.0, 8), spoken("आज", 3.0, 3.3)]
        other = [spoken("कल", 0.0, 0.3), *stack("कल", 1.0, 8), spoken("आज", 3.0, 3.3)]
        moved = {1 + i: (0.5 + 0.25 * i, 0.75 + 0.25 * i) for i in range(8)}
        self.assertTrue(agree(hindi, hindi, moved))
        self.assertFalse(agree(hindi, other, moved))
        # Agreeing on the repeated word alone proves nothing.
        loop = [spoken("dur,", 0.0, 0.4), *stack("dur,", 2.0, 8), spoken("dur,", 4.0, 4.3)]
        self.assertFalse(agree(loop, loop, {index: (2.0, 2.1) for index in range(1, 9)}))
        # One changed word in five keeps the agreement threshold, two do not.
        words = [spoken(t, i, i + 0.3) for i, t in enumerate(["bir", "iki", "üç", "dört", "beş"])]
        one = [*words[:4], spoken("altı", 4.0, 4.3)]
        two = [*words[:3], spoken("yedi", 3.0, 3.3), spoken("altı", 4.0, 4.3)]
        self.assertTrue(agree(words, one, {}))
        self.assertFalse(agree(words, two, {}))


@final
class RetimedSliceTests(unittest.TestCase):
    def test_retimed_chant_passes_and_renders_monotonic_cues(self) -> None:
        transcript = response(tokens(chant()))
        self.assertFalse(accept(transcript, 0, round(LENGTH * RATE), PROFILE))
        fixed = retimed(transcript, 0, round(LENGTH * RATE), PROFILE)
        assert fixed is not None
        self.assertTrue(accept(fixed, 0, round(LENGTH * RATE), PROFILE, speech=True))
        words = parsed(fixed)
        self.assertEqual([w.text for w in words], [w.text for w in chant()])
        self.assertEqual(sorted(words, key=lambda w: w.start), words)
        self.assertTrue(all(w.end - w.start > 0.1 for w in words))
        srt = render_srt(fixed, LENGTH, PROFILE)
        validate_srt(srt, LENGTH)
        self.assertIn("dur, dur, dur,", srt)

    def test_punctuation_inside_a_run_moves_with_it(self) -> None:
        ellipsis = {"type": "word", "text": "…", "start": 7.30, "end": 7.30}
        dash = {"type": "word", "text": "-", "start": 7.30, "end": 7.30}
        words = chant()
        transcript = response(
            tokens(words[:2]),
            [dash],
            tokens(words[2:8]),
            [ellipsis],
            tokens(words[8:14]),
            [ellipsis],
            tokens(words[14:]),
            [{"type": "audio_event", "text": "(davul)", "start": 6.0, "end": 9.0}],
        )
        fixed = retimed(transcript, 0, round(LENGTH * RATE), PROFILE)
        assert fixed is not None
        self.assertTrue(accept(fixed, 0, round(LENGTH * RATE), PROFILE))
        dialogue = parsed(fixed)
        starts = [w.start for w in dialogue]
        self.assertEqual(sorted(starts), starts)
        marks = [w for w in dialogue if w.text in "…-"]
        # Unspaced punctuation joins the word before it.
        self.assertAlmostEqual(marks[0].start, 5.35)
        # Trailing punctuation takes the start of the run word before it.
        self.assertAlmostEqual(marks[-1].start, 7.94 - 2.22 / 12)
        # Sound captions keep their own timeline.
        captions = Profile("tr", "tur", captions=True)
        fixed = retimed(transcript, 0, round(LENGTH * RATE), captions)
        assert fixed is not None
        event = next(w for w in parse_tokens(fixed, LENGTH, captions) if w.audio_event)
        self.assertEqual((event.start, event.end), (6.0, 9.0))
        validate_srt(render_srt(fixed, LENGTH, captions), LENGTH)

    def test_punctuation_beside_a_neighbour_stays_with_it(self) -> None:
        transcript = {
            "language_code": "tur",
            "words": [
                word("Haydi", 0.0, 0.4),
                # Scribe may stamp neighbouring punctuation with the stack.
                word(".", 6.0, 6.0),
                *({**word("dur", 6.0, 6.0), "logprob": -0.1} for _ in range(8)),
                SPACE,
                word("(", 6.0, 6.0),
                word("artık", 12.0, 12.5),
                word(")", 12.5, 12.5),
            ],
        }
        fixed = retimed(transcript, 0, round(LENGTH * RATE), PROFILE)
        assert fixed is not None
        srt = render_srt(fixed, LENGTH, PROFILE)
        validate_srt(srt, LENGTH)
        self.assertIn("00:00:00,000 --> 00:00:00,500\nHaydi.\n", srt)
        self.assertIn("00:00:12,000 --> 00:00:12,500\n(artık)\n", srt)

    def test_a_run_at_the_end_of_the_media_renders(self) -> None:
        ellipsis = {"type": "word", "text": "…", "start": 3.0, "end": 3.0}
        words = [spoken("bir", 0.5, 1.0), *stack("dur", 3.0, 8)]
        transcript = response(tokens(words), [SPACE, ellipsis])
        fixed = retimed(transcript, 0, 3 * RATE, PROFILE)
        assert fixed is not None
        self.assertTrue(accept(fixed, 0, 3 * RATE, PROFILE))
        validate_srt(render_srt(fixed, 3.0, PROFILE), 3.0)

    def test_a_lone_word_inside_a_split_run_keeps_its_stamp(self) -> None:
        words = [spoken("bir", 0.0, 0.5), *stack("dur", 2.0, 11), *stack("dur", 5.0, 1)]
        words += [*stack("dur", 8.0, 11), spoken("iki", 10.0, 10.5)]
        fixed = retimed(response(tokens(words)), 0, round(LENGTH * RATE), PROFILE)
        assert fixed is not None
        self.assertTrue(accept(fixed, 0, round(LENGTH * RATE), PROFILE))
        lone = parsed(fixed)[12]
        self.assertEqual((lone.start, lone.end), (5.0, 5.0))
        validate_srt(render_srt(fixed, LENGTH, PROFILE), LENGTH)
        # The parser clamps the lone word from 4.9 s up to the mark before it. Moving the
        # mark with the stack must not let it fall back.
        mark = {"type": "word", "text": "…", "start": 5.0, "end": 5.0}
        lone = spoken("dur", 4.9, 4.9, -0.1)
        transcript = response(tokens(words[:12]), [mark], tokens([lone]), tokens(words[13:]))
        fixed = retimed(transcript, 0, round(LENGTH * RATE), PROFILE)
        assert fixed is not None
        kept = [w for w in parsed(fixed) if w.text == "dur" and w.start == w.end]
        self.assertEqual([(w.start, w.end) for w in kept], [(5.0, 5.0)])

    def test_the_word_after_a_run_keeps_its_clamped_start(self) -> None:
        # The parser clamps "iki" from 1.9 s up to the stack at 2.0 s.
        words = [spoken("bir", 0.5, 0.9), *stack("dur", 2.0, 8), spoken("iki", 1.9, 2.4)]
        fixed = retimed(response(tokens(words)), 0, 3 * RATE, PROFILE)
        assert fixed is not None
        after = parsed(fixed, 3.0)[-1]
        self.assertEqual((after.start, after.end), (2.0, 2.4))
        self.assertTrue(accept(fixed, 0, 3 * RATE, PROFILE))

    def test_retiming_never_relaxes_the_other_rules(self) -> None:
        # Long words spread at the fastest allowed rate still exceed 60 characters a second.
        rate = [spoken("a", 0.0, 0.5), *stack("abcdefghij", 1.0, 8), spoken("b", 1.5, 1.9)]
        # A word stretched past 20 s stays a fault after the run is spread.
        long = [*stack("dur", 0.5, 8), spoken("yok,", 2.0, 25.0), spoken("bir", 26.0, 26.4)]
        for name, words in (("character rate", rate), ("long word", long)):
            with self.subTest(name):
                fixed = retimed(response(tokens(words)), 0, 30 * RATE, PROFILE)
                assert fixed is not None
                self.assertFalse(accept(fixed, 0, 30 * RATE, PROFILE))

    def test_production_loop_shapes_are_still_rejected(self) -> None:
        loops = {
            # Hundreds of repeats stacked on a few instants, plus one stretched for minutes.
            "repeated answer": (
                [*stack("yok,", 2.0, 400), spoken("yok,", 2.0, 217.0), *stack("yok,", 217.0, 414)],
                240.0,
            ),
            # Hundreds of short exclamations stacked across a long stretch.
            "exclamation": ([w for t in range(90) for w in stack("Bravo!", float(t), 10)], 120.0),
            # A stack of nearly a cluster in otherwise empty audio.
            "lone stack": (stack("yok,", 6.0, MAX_CLUSTER_WORDS - 1), 14.0),
            # Short stacks behind every timed repeat.
            "periodic stacks": (
                [
                    w
                    for t in range(18)
                    for w in [
                        spoken("Bravo!", t * 3.2, t * 3.2 + 0.3),
                        *stack("Bravo!", t * 3.2 + 1.0, 8),
                    ]
                ],
                60.0,
            ),
            # The same question stacked twice, half a second apart, around one timed word.
            "split question": (
                [
                    spoken("Ne?", 0.0, 0.3),
                    *(
                        w
                        for _ in range(10)
                        for w in stack("Ali", 5.0, 1) + stack("nerede?", 5.0, 1)
                    ),
                    spoken("Ali", 5.3, 5.4),
                    *(
                        w
                        for _ in range(10)
                        for w in stack("nerede?", 5.51, 1) + stack("Ali", 5.51, 1)
                    ),
                ],
                20.0,
            ),
            # A question stacked twenty times inside one second.
            "question": (
                [w for _ in range(20) for w in stack("Ali", 3.0, 1) + stack("nerede?", 3.0, 1)],
                10.0,
            ),
        }
        for name, (words, length) in loops.items():
            with self.subTest(name):
                end = round(length * RATE)
                transcript = response(tokens(words))
                self.assertFalse(accept(transcript, 0, end, PROFILE))
                fixed = retimed(transcript, 0, end, PROFILE)
                self.assertFalse(fixed is not None and accept(fixed, 0, end, PROFILE))

    def test_malformed_or_clean_responses_are_not_retimed(self) -> None:
        self.assertIsNone(retimed(None, 0, RATE, PROFILE))
        self.assertIsNone(retimed({"words": [word("geç", 50.0, 51.0)]}, 0, RATE, PROFILE))
        self.assertIsNone(retimed(response([word("Selam", 0.5, 1.0)]), 0, 10 * RATE, PROFILE))


def word_texts(transcript: object, length: float = 60.0) -> list[str]:
    return [w.text for w in parsed(transcript, length)]


def write(directory: Path, name: str, body: object) -> Path:
    path = directory / name
    _ = path.write_text(json.dumps(body), encoding="utf-8")
    return path


@final
class RebuildRetimeTests(unittest.TestCase):
    def test_only_a_complete_failed_ladder_keeps_stacked_words(self) -> None:
        original = {
            "language_code": "tur",
            "words": [
                word("a", 1, 2),
                *(word("hayır", 10, 10) for _ in range(9)),
                word("b", 11.9, 12.2),
            ],
        }
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stacked = write(directory, "stacked.json", response(tokens(chant())))
        first, end = 0, round(11.7 * RATE)
        saved = [(first, end, stacked)] * (len(LADDER) - 1)
        with self.assertRaisesRegex(ScribeError, "do not cover"):
            _ = rebuild(original, saved, 60.0, PROFILE)
        result = rebuild(original, [*saved, (first, end, stacked)], 60.0, PROFILE)
        self.assertEqual(word_texts(result), [*(w.text for w in chant()), "b"])
        validate_srt(render_srt(result, 60.0, PROFILE), 60.0)
        # An older valid slice wins over a newer retimed one that covers the same window.
        older = write(directory, "older.json", response([word("Selam", 1.0, 1.5)]))
        newer = [(round(0.1 * RATE), end, stacked)] * len(LADDER)
        result = rebuild(original, [(first, end, older), *newer], 60.0, PROFILE)
        self.assertEqual(word_texts(result), ["Selam", "b"])
        # A strictly valid rung wins over a retimed one, wherever it sits in the ladder.
        good = write(directory, "good.json", response([word("Selam", 1.0, 1.5)]))
        result = rebuild(original, [*saved, (first, end, good)], 60.0, PROFILE)
        self.assertIn("Selam", json.dumps(result))
        self.assertNotIn("dur,", json.dumps(result))

    def test_retimed_slices_only_fill_windows_valid_slices_cannot(self) -> None:
        words: list[dict[str, str | float]] = []
        for at, before, after in ((100, "a", "b"), (130, "c", "d"), (160, "e", "f")):
            words.append(word(before, at - 2, at - 1))
            words.extend(word("hayır", at, at) for _ in range(9))
            words.append(word(after, at + 1.5, at + 2))
        original = {"language_code": "tur", "words": words}
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        small = [spoken("Haydi", 0.1, 0.4, -0.1), *stack("dur", 1.5, 8), spoken("git", 2.0, 2.3)]
        stacked = write(directory, "stacked.json", response(tokens(small)))
        head = write(directory, "head.json", response([word("bir", 0.5, 0.9)]))
        rest = write(directory, "rest.json", response([word("iki", 0.2, 0.6)]))
        middle = round(100.2 * RATE)
        # The first window has a valid two-slice chain. The second has a valid slice that
        # stops short of the third, which only a retimed slice spanning both reaches.
        saved = [(99 * RATE, middle, head), (middle, round(101.4 * RATE), rest)]
        saved.append((129 * RATE, 140 * RATE, head))
        # Newer full ladders: one for the first window, one spanning the last two, one unused.
        for first, end in ((99, 101.4), (129, 161.4), (180, 182.4)):
            saved += [(first * RATE, round(end * RATE), stacked)] * len(LADDER)
        result = rebuild(original, saved, 200.0, PROFILE)
        self.assertEqual(
            word_texts(result, 200.0),
            ["a", "bir", "iki", "b", "c", "Haydi", *["dur"] * 8, "git", "f"],
        )

    def test_a_retimed_slice_spanning_two_windows_still_covers_both(self) -> None:
        loop = [word("hayır", 0, 0) for _ in range(9)]
        original = {
            "language_code": "tur",
            "words": [
                word("a", 98, 99),
                *({**token, "start": 100, "end": 100} for token in loop),
                word("b", 101.5, 102),
                word("c", 128, 129),
                *({**token, "start": 130, "end": 130} for token in loop),
                word("d", 131.5, 132),
            ],
        }
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        small = [spoken("Haydi", 0.1, 0.4, -0.1), *stack("dur", 1.5, 8), spoken("git", 2.0, 2.3)]
        stacked = write(directory, "stacked.json", response(tokens(small)))
        # A valid slice covers only the first window. One retimed slice spans both.
        head = write(directory, "head.json", response([word("bir", 0.5, 0.9)]))
        saved = [(99 * RATE, 110 * RATE, head)]
        saved += [(99 * RATE, round(131.4 * RATE), stacked)] * len(LADDER)
        result = rebuild(original, saved, 200.0, PROFILE)
        self.assertEqual(word_texts(result, 200.0), ["a", "Haydi", *["dur"] * 8, "git", "d"])

    def test_a_valid_chain_wins_over_a_retimed_slice_spanning_two_windows(self) -> None:
        words: list[dict[str, str | float]] = []
        for at, before, after in ((100, "a", "b"), (130, "c", "d")):
            words.append(word(before, at - 2, at - 1))
            words.extend(word("hayır", at, at) for _ in range(9))
            words.append(word(after, at + 1.5, at + 2))
        original = {"language_code": "tur", "words": words}
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        small = [spoken("Haydi", 0.1, 0.4, -0.1), *stack("dur", 1.5, 8), spoken("git", 2.0, 2.3)]
        stacked = write(directory, "stacked.json", response(tokens(small)))
        head = write(directory, "head.json", response([word("bir", 0.5, 0.9)]))
        rest = write(directory, "rest.json", response([word("iki", 0.2, 0.6)]))
        middle, end = round(130.2 * RATE), round(131.4 * RATE)
        saved = [(99 * RATE, round(101.4 * RATE), head), (129 * RATE, middle, head)]
        saved.append((middle, end, rest))
        saved += [(99 * RATE, end, stacked)] * len(LADDER)
        result = rebuild(original, saved, 200.0, PROFILE)
        self.assertEqual(word_texts(result, 200.0), ["a", "bir", "b", "c", "bir", "iki", "d"])

    def test_a_newer_wide_retimed_slice_does_not_take_a_valid_window(self) -> None:
        words: list[dict[str, str | float]] = []
        for at, before, after in ((100, "a", "b"), (130, "c", "d")):
            words.append(word(before, at - 2, at - 1))
            words.extend(word("hayır", at, at) for _ in range(9))
            words.append(word(after, at + 1.5, at + 2))
        original = {"language_code": "tur", "words": words}
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        small = [spoken("Haydi", 0.1, 0.4, -0.1), *stack("dur", 1.5, 8), spoken("git", 2.0, 2.3)]
        stacked = write(directory, "stacked.json", response(tokens(small)))
        head = write(directory, "head.json", response([word("bir", 0.5, 0.9)]))
        end = round(131.4 * RATE)
        # Only the second window has a valid slice. A narrow retimed slice covers the first,
        # and a newer one spans both.
        saved = [(129 * RATE, end, head)]
        # The narrow one starts early, so it holds more audio than the newer one spanning both.
        saved += [(68 * RATE, round(101.4 * RATE), stacked)] * len(LADDER)
        saved += [(99 * RATE, end, stacked)] * len(LADDER)
        result = rebuild(original, saved, 200.0, PROFILE)
        self.assertEqual(
            word_texts(result, 200.0), ["Haydi", *["dur"] * 8, "git", "b", "c", "bir", "d"]
        )

    def test_the_production_chant_is_kept_when_both_models_agree(self) -> None:
        original = {
            "language_code": "tur",
            "words": [
                word("a", 0.5, 0.9),
                *(word("hayır", 7.3, 7.3) for _ in range(9)),
                word("b", 8.0, 8.4),
                word("c", 20.0, 20.4),
            ],
        }
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        v3 = write(directory, "v3.json", response(tokens(chant_v3())))
        v2 = write(directory, "v2.json", response(tokens(chant_v2())))
        span = (0, round(CHANT_LENGTH * RATE))
        texts = [w.text for w in chant_v3()]
        result = rebuild(original, [(*span, v3), (*span, v3), (*span, v2)], 60.0, PROFILE)
        self.assertEqual(word_texts(result), [*texts, "c"])
        validate_srt(render_srt(result, 60.0, PROFILE), 60.0)
        # With both v3 rungs beyond saving, the v2 rung is respaced instead.
        doubtful = [
            spoken(w.text, w.start, w.end, -2.0 if w.start == w.end else w.logprob)
            for w in chant_v3()
        ]
        bad = write(directory, "bad.json", response(tokens(doubtful)))
        result = rebuild(original, [(*span, bad), (*span, bad), (*span, v2)], 60.0, PROFILE)
        self.assertEqual(word_texts(result), [*(w.text for w in chant_v2()), "c"])
        validate_srt(render_srt(result, 60.0, PROFILE), 60.0)
        # Without the other model's agreement nothing is respaced. Saved responses carry no
        # model, so the third of a slice's three responses is the scribe_v2 rung.
        heard = [*chant_v2()[:9], spoken("Sus", 2.0, 2.3), spoken("artık.", 2.4, 2.9)]
        other = write(directory, "other.json", response(tokens([*heard, *chant_v2()[15:]])))
        for saved in ((v3, v3, other), (other, other, v2)):
            with (
                self.subTest(saved=[path.stem for path in saved]),
                self.assertRaisesRegex(ScribeError, "do not cover"),
            ):
                _ = rebuild(original, [(*span, path) for path in saved], 60.0, PROFILE)

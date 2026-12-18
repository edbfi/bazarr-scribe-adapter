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
        for spacing, expected in ((CLUSTER_WINDOW_SECONDS / 7, True), (0.1, False), (4.0, False)):
            with self.subTest(spacing=spacing):
                words = [spoken("bir", 0.0, 0.5)]
                words.extend(stack("dur", 1.0 + i * spacing, 1)[0] for i in range(8))
                words.append(spoken("iki", 40.0, 40.5))
                self.assertIs(retime(words, 60.0) is not None, expected)
        # Stamps exactly half a second apart are stacked despite float rounding.
        words = [spoken("bir", 0.0, 0.5), *stack("dur", 0.6, 4), *stack("dur", 1.1, 4)]
        self.assertIsNotNone(retime([*words, spoken("iki", 40.0, 40.5)], 60.0))

    def test_a_slice_stacks_fewer_words_than_one_cluster_fault(self) -> None:
        timed = spoken("bir", 0.0, 0.5)
        tail = spoken("son", 40.0, 40.5)
        shapes = {
            "one stack": ([timed, *stack("dur", 5.0, MAX_CLUSTER_WORDS - 1), tail], True),
            "one cluster": ([timed, *stack("dur", 5.0, MAX_CLUSTER_WORDS), tail], False),
            # Short stacks that the detector allows still count toward the budget.
            "short stacks": (
                [timed, *stack("Ah!", 2.0, 8)]
                + [
                    w
                    for t in (4, 8, 12)
                    for w in [spoken("Ah!", t, t + 0.2), *stack("Ah!", t + 1, 7)]
                ]
                + [tail],
                False,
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

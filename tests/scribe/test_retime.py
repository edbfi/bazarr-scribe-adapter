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


def stack(text: str, at: float, count: int, logprob: float | None = None) -> list[Word]:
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

    def test_a_run_as_large_as_a_cluster_fault_is_a_loop(self) -> None:
        for count, expected in ((MAX_CLUSTER_WORDS - 1, True), (MAX_CLUSTER_WORDS, False)):
            with self.subTest(count=count):
                words = [spoken("bir", 0.0, 0.5), *stack("dur", 5.0, count)]
                words.append(spoken("iki", 13.0, 13.5))
                self.assertIs(retime(words, LENGTH) is not None, expected)

    def test_a_run_must_be_stacked_within_one_cluster_window(self) -> None:
        for spacing, expected in ((CLUSTER_WINDOW_SECONDS / 7, True), (0.1, False), (4.0, False)):
            with self.subTest(spacing=spacing):
                words = [spoken("bir", 0.0, 0.5)]
                words.extend(spoken("dur", 1.0 + i * spacing, 1.0 + i * spacing) for i in range(8))
                words.append(spoken("iki", 40.0, 40.5))
                self.assertIs(retime(words, 60.0) is not None, expected)

    def test_a_cluster_in_the_original_stamps_is_a_loop(self) -> None:
        # Two stacks of twelve around one timed word: 25 words inside half a second.
        words = [*stack("dur", 3.0, 12), spoken("bir", 3.0, 3.2), *stack("dur", 3.2, 12)]
        self.assertTrue(faults(words))
        self.assertIsNone(retime([spoken("a", 0.0, 0.2), *words, spoken("b", 9.0, 9.5)], LENGTH))
        # The window edge rounds exactly as the cluster rule's does.
        words = [*stack("dur", 0.18, 12), *stack("dur", 0.68, 12)]
        self.assertTrue(faults(words))
        self.assertIsNone(retime([*words, spoken("b", 9.0, 9.5)], LENGTH))

    def test_every_word_in_the_run_must_be_confident(self) -> None:
        for logprob, expected in ((None, True), (LOW_LOGPROB, True), (LOW_LOGPROB - 0.01, False)):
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
        self.assertAlmostEqual(marks[0].start, 5.72)
        # Trailing punctuation takes the start of the run word before it.
        self.assertAlmostEqual(marks[-1].start, 7.94 - 2.22 / 12)
        # Sound captions keep their own timeline.
        captions = Profile("tr", "tur", captions=True)
        fixed = retimed(transcript, 0, round(LENGTH * RATE), captions)
        assert fixed is not None
        event = next(w for w in parse_tokens(fixed, LENGTH, captions) if w.audio_event)
        self.assertEqual((event.start, event.end), (6.0, 9.0))
        validate_srt(render_srt(fixed, LENGTH, captions), LENGTH)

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
        end = round(LENGTH * RATE)
        cases = {
            # Long words spread at the fastest allowed rate still exceed 60 characters a second.
            "character rate": [
                spoken("a", 0.0, 0.5),
                *stack("abcdefghij", 1.0, 8),
                spoken("b", 1.5, 1.9),
            ],
        }
        for name, words in cases.items():
            with self.subTest(name):
                transcript = response(tokens(words))
                fixed = retimed(transcript, 0, end, PROFILE)
                self.assertFalse(fixed is not None and accept(fixed, 0, end, PROFILE))
        # A word stretched past 20 s stays a fault after the run is spread.
        long = response(tokens([*stack("dur", 0.5, 8), spoken("yok,", 2.0, 25.0)]))
        fixed = retimed(long, 0, 30 * RATE, PROFILE)
        self.assertFalse(fixed is not None and accept(fixed, 0, 30 * RATE, PROFILE))

    def test_production_loop_shapes_are_still_rejected(self) -> None:
        loops = {
            # Hundreds of repeats stacked on a few instants, plus one stretched for minutes.
            "repeated answer": (
                [*stack("yok,", 2.0, 400), spoken("yok,", 2.0, 217.0), *stack("yok,", 217.0, 414)],
                240.0,
            ),
            # Hundreds of short exclamations stacked across a long stretch.
            "exclamation": ([w for t in range(90) for w in stack("Bravo!", float(t), 10)], 120.0),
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


def word_texts(transcript: object) -> list[str]:
    return [w.text for w in parsed(transcript, 60.0)]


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
        # A strictly valid rung wins over a retimed one, wherever it sits in the ladder.
        good = write(directory, "good.json", response([word("Selam", 1.0, 1.5)]))
        result = rebuild(original, [*saved, (first, end, good)], 60.0, PROFILE)
        self.assertIn("Selam", json.dumps(result))
        self.assertNotIn("dur,", json.dumps(result))

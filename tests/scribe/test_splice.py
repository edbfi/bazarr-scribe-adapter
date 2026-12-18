import json
import tempfile
import unittest
from pathlib import Path
from typing import cast, final

from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.repair import Piece, accept, credible, had_speech, rebuild, splice
from bazarr_scribe_adapter.scribe.spans import LOW_LOGPROB
from bazarr_scribe_adapter.scribe.transcript import Word

from .tokens import audio_event, word

RATE = 16_000
PROFILE = Profile("tr", "tur")
SPACE = {"type": "spacing", "text": " "}
DURATION = 60.0


def piece(first: float, end: float, words: list[dict[str, str | float]]) -> Piece:
    return Piece(round(first * RATE), round(end * RATE), {"words": words})


def tokens_of(transcript: object) -> list[dict[str, object]]:
    assert isinstance(transcript, dict)
    found = cast("dict[str, object]", transcript)["words"]
    assert isinstance(found, list)
    result: list[dict[str, object]] = []
    for token in cast("list[object]", found):
        assert isinstance(token, dict)
        result.append(cast("dict[str, object]", token))
    return result


def texts(transcript: object) -> list[str]:
    return [str(token["text"]) for token in tokens_of(transcript)]


def starts(transcript: object) -> list[float]:
    return [
        round(cast("float", token["start"]), 6)
        for token in tokens_of(transcript)
        if "start" in token
    ]


@final
class SpliceTests(unittest.TestCase):
    def test_tokens_starting_inside_a_piece_are_replaced(self) -> None:
        original = {
            "words": [
                word("a", 9.0, 9.5),
                word("b", 10.0, 10.5),
                word("c", 11.0, 11.5),
                word("d", 13.0, 13.5),
                word("e", 14.0, 14.5),
            ]
        }
        # The window is [10, 13): "b" starts at its first sample, "d" at its end.
        result = splice(
            original, [piece(10, 13, [word("x", 0.2, 0.6), word("y", 1.0, 1.5)])], DURATION
        )
        self.assertEqual(texts(result), ["a", "x", "y", "d", "e"])
        self.assertEqual(starts(result), [9.0, 10.2, 11.0, 13.0, 14.0])

    def test_replacement_is_rebased_by_the_exact_sample_offset_and_clamped(self) -> None:
        first = 10 * RATE + 8
        original = {"words": [word("a", 10.0, 10.0004), word("b", 10.001, 10.5), word("c", 20, 21)]}
        replacement = {
            "words": [word("x", -0.5, 0.2), word("y", 1.0, 1.5), word("z", 2.5, 5.0)],
        }
        result = splice(original, [Piece(first, first + 3 * RATE, replacement)], DURATION)
        self.assertEqual(texts(result), ["a", "x", "y", "z", "c"])
        offset = first / RATE
        self.assertAlmostEqual(offset, 10.0005)
        tokens = tokens_of(result)
        self.assertAlmostEqual(cast("float", tokens[1]["start"]), offset)
        self.assertAlmostEqual(cast("float", tokens[1]["end"]), offset + 0.2)
        self.assertAlmostEqual(cast("float", tokens[2]["start"]), offset + 1.0)
        self.assertAlmostEqual(cast("float", tokens[3]["end"]), offset + 3.0)
        # Tokens without that rebasing remain untouched.
        self.assertEqual(tokens[0]["end"], 10.0004)

    def test_pieces_in_any_order_are_inserted_in_time_order(self) -> None:
        original = {
            "words": [word("a", 1, 2), word("b", 11, 12), word("c", 21, 22), word("d", 31, 32)]
        }
        late = piece(30, 33, [word("late", 0.5, 1.0)])
        early = piece(10, 13, [word("early", 0.5, 1.0)])
        result = splice(original, [late, early], DURATION)
        self.assertEqual(texts(result), ["a", "early", "c", "late"])
        self.assertEqual(starts(result), [1, 10.5, 21, 30.5])

    def test_tokens_outside_pieces_keep_order_spacing_and_events(self) -> None:
        original = {
            "language_code": "tur",
            "text": "unused",
            "words": [
                word("a", 1.0, 1.5),
                SPACE,
                audio_event("(müzik)", 2.0, 4.0),
                word("b", 10.5, 11.0),
                SPACE,
                audio_event("(kapı)", 11.5, 11.8),
                SPACE,
                word("c", 20.0, 20.5),
                SPACE,
            ],
        }
        result = splice(original, [piece(10, 12, [word("x", 0.1, 0.5)])], DURATION)
        # Spacing inside the piece is kept so "x" and "c" stay separate words.
        self.assertEqual(texts(result), ["a", " ", "(müzik)", "x", " ", " ", "c", " "])
        self.assertEqual(result["language_code"], "tur")
        self.assertEqual(result["text"], "unused")

    def test_piece_after_every_token_is_appended(self) -> None:
        original = {"words": [word("a", 1, 2)]}
        result = splice(original, [piece(30, 33, [word("x", 0.5, 1.0)])], DURATION)
        self.assertEqual(texts(result), ["a", "x"])

    def test_empty_replacement_removes_the_window(self) -> None:
        original = {"words": [word("a", 1, 2), word("b", 11, 12), word("c", 21, 22)]}
        result = splice(original, [piece(10, 13, [])], DURATION)
        self.assertEqual(texts(result), ["a", "c"])

    def test_invalid_transcripts_are_rejected(self) -> None:
        with self.assertRaises(ScribeError):
            _ = splice({"words": "nope"}, [], DURATION)
        with self.assertRaises(ScribeError):
            _ = splice({"words": []}, [Piece(0, RATE, {"words": None})], DURATION)

    def test_captions_past_the_slice_end_are_not_revived(self) -> None:
        late = [word("x", 0.5, 1.0), audio_event("(kapı)", 2.1, 2.6)]
        result = splice({"words": []}, [piece(10, 12, late)], DURATION)
        self.assertEqual(texts(result), ["x"])

    def test_blank_words_do_not_move_the_dialogue_clock(self) -> None:
        original = {"words": [word(" ", 10.1, 10.1), word("kalır", 9.9, 9.95)]}
        result = splice(original, [piece(10, 12, [])], DURATION)
        self.assertIn("kalır", texts(result))

    def test_caption_slivers_are_dropped(self) -> None:
        brief = audio_event("(alkış)", 2.0001, 2.0002)
        original = {"words": [brief, audio_event("(müzik)", 9.9999, 11.0)]}
        result = splice(original, [piece(10, 12, [])], DURATION)
        # Untouched captions stay, however short. Clipped slivers go.
        self.assertEqual(tokens_of(result), [brief])

    def test_audio_end_is_replaced_and_captions_keep_only_outer_parts(self) -> None:
        original = {
            "words": [
                word("a", 1, 2),
                audio_event("(müzik)", 5.0, 30.0),
                *(word("hayır", DURATION, DURATION) for _ in range(3)),
            ]
        }
        pieces = [piece(10, 20, []), piece(50, DURATION, [word("son", 1.0, 2.0)])]
        result = splice(original, pieces, DURATION)
        self.assertEqual(texts(result), ["a", "(müzik)", "(müzik)", "son"])
        self.assertEqual(starts(result), [1, 5, 20, 51])


@final
class AcceptTests(unittest.TestCase):
    def test_empty_slice_of_silence_is_valid(self) -> None:
        self.assertTrue(accept({"language_code": "tur", "words": []}, 0, 10 * RATE, PROFILE))

    def test_ordinary_slice_is_valid(self) -> None:
        response = {"language_code": "tur", "words": [word("Selam", 0.5, 1.0)]}
        self.assertTrue(accept(response, 0, 10 * RATE, PROFILE))

    def test_zero_length_run_is_rejected(self) -> None:
        for count, expected in ((7, True), (8, False)):
            with self.subTest(count=count):
                words = [word(f"w{index}", 5.0, 5.0) for index in range(count)]
                self.assertIs(accept({"words": words}, 0, 10 * RATE, PROFILE), expected)

    def test_empty_slice_cannot_erase_original_speech(self) -> None:
        empty: dict[str, object] = {"language_code": "tur", "words": []}
        self.assertFalse(accept(empty, 0, 10 * RATE, PROFILE, speech=True))
        # A word the parser clamps to the slice end is not speech inside the slice.
        late = {"language_code": "tur", "words": [word("geç", 2.1, 2.2)]}
        self.assertFalse(accept(late, 0, 2 * RATE, PROFILE, speech=True))

    def test_mistimed_or_unconfident_words_do_not_protect_a_slice(self) -> None:
        cases = (
            (3.0, 3.5, None, True),
            (3.0, 3.5, LOW_LOGPROB, True),
            (3.0, 3.5, -1.02, False),
            (3.0, 3.0, None, False),
            (3.0, 12.0, None, False),
        )
        for start, end, logprob, expected in cases:
            with self.subTest(start=start, end=end, logprob=logprob):
                words = credible([Word("yok,", start, end, True, False, logprob=logprob)])
                self.assertIs(had_speech(words, 0, 10 * RATE, DURATION), expected)
        # One confident word among unconfident ones still protects the slice.
        mixed = [
            Word("yok,", 3.0, 3.12, True, False, logprob=-2.32),
            Word("Anne.", 6.0, 6.4, True, False, logprob=-0.5),
        ]
        self.assertTrue(had_speech(credible(mixed), 0, 10 * RATE, DURATION))

    def test_wrong_language_is_rejected(self) -> None:
        response = {"language_code": "eng", "words": [word("Hello", 0.5, 1.0)]}
        self.assertFalse(accept(response, 0, 10 * RATE, PROFILE))

    def test_malformed_or_out_of_range_responses_are_rejected(self) -> None:
        self.assertFalse(accept(None, 0, 10 * RATE, PROFILE))
        self.assertFalse(accept({"words": "x"}, 0, 10 * RATE, PROFILE))
        self.assertFalse(accept({"words": [word("geç", 50.0, 51.0)]}, 0, 10 * RATE, PROFILE))


def write(directory: Path, name: str, body: object) -> Path:
    path = directory / name
    _ = path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return path


@final
class RebuildTests(unittest.TestCase):
    def test_every_planned_window_must_be_covered(self) -> None:
        original = {
            "language_code": "tur",
            "words": [
                word("a", 1, 2),
                *(word("hayır", 10, 10) for _ in range(9)),
                word("b", 11.9, 12.2),
            ],
        }
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            head = write(directory, "1.json", {"words": [word("bir", 1.5, 2.0)]})
            tail = write(directory, "2.json", {"words": [word("hayır", 4.5, 5.0)]})
            with self.assertRaisesRegex(ScribeError, "do not cover"):
                _ = rebuild(original, [(0, 5 * RATE, head)], DURATION, PROFILE)
            saved = [(0, 5 * RATE, head), (5 * RATE, round(11.7 * RATE), tail)]
            result = rebuild(original, saved, DURATION, PROFILE)
            self.assertEqual(texts(result), ["bir", "hayır", "b"])
            # A fault at the end of audio whose length is not a float-exact sample count.
            duration = 16_441_344 / RATE
            words = [word("a", 1000, 1001), *(word("hayır", duration, duration) for _ in range(9))]
            _ = rebuild({"words": words}, [(0, 16_441_344, head)], duration, PROFILE)

    def test_empty_slice_wins_over_a_loop_tail_that_scored_poorly(self) -> None:
        def scored(text: str, start: float, end: float, logprob: float) -> dict[str, str | float]:
            return {**word(text, start, end), "logprob": logprob}

        # A zero-length loop around one stretched word ends in two normally timed but
        # low-confidence tails. The next real line is confident. Media long enough that
        # the window fits.
        duration = 180.0
        original = {
            "language_code": "tur",
            "words": [
                scored("Gel", 1.0, 1.5, -0.1),
                *(word("yok,", 5.0, 5.0) for _ in range(9)),
                word("yok,", 5.0, 30.0),
                *(word("yok,", 30.0, 30.0) for _ in range(9)),
                scored("yok,", 30.02, 30.14, -2.32),
                scored("yok,", 30.22, 30.24, -2.47),
                scored("Anne.", 45.0, 45.5, -0.04),
            ],
        }
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        head = write(directory, "head.json", {"words": [word("Gel", 1.0, 1.5)]})
        empty = write(directory, "empty.json", {"language_code": "tur", "words": []})
        tail = write(directory, "tail.json", {"words": [word("Anne.", 5.0, 5.5)]})
        saved = [(0, 20 * RATE, head), (20 * RATE, 40 * RATE, empty), (40 * RATE, 50 * RATE, tail)]
        result = rebuild(original, saved, duration, PROFILE)
        self.assertEqual(texts(result), ["Gel", "Anne."])
        self.assertEqual(starts(result), [1.0, 45.0])
        # An empty answer still cannot erase a confident original word.
        with self.assertRaisesRegex(ScribeError, "do not cover"):
            _ = rebuild(original, [*saved[:2], (40 * RATE, 50 * RATE, empty)], duration, PROFILE)

    def test_a_later_plan_wins_over_older_overlapping_slices(self) -> None:
        original = {
            "language_code": "tur",
            "words": [
                word("a", 1, 2),
                *(word("hayır", 10, 10) for _ in range(9)),
                word("b", 11.9, 12.2),
            ],
        }
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # An older detector repaired a narrower window. A newer one repaired the whole fault.
        narrow = write(directory, "1.json", {"words": [word("eski", 4.5, 5.0)]})
        wide = write(directory, "2.json", {"words": [word("bir", 1.5, 2.0), word("yeni", 9.5, 10)]})
        end = round(11.7 * RATE)
        result = rebuild(original, [(5 * RATE, end, narrow), (0, end, wide)], DURATION, PROFILE)
        self.assertEqual(texts(result), ["bir", "yeni", "b"])
        # A newer slice that covers only part of the fault does not displace a complete set.
        head = write(directory, "3.json", {"words": [word("bir", 1.5, 2.0)]})
        partial = write(directory, "4.json", {"words": [word("kısmi", 0.5, 1.0)]})
        saved = [(0, 5 * RATE, head), (5 * RATE, end, narrow), (4 * RATE, 8 * RATE, partial)]
        result = rebuild(original, saved, DURATION, PROFILE)
        self.assertEqual(texts(result), ["bir", "eski", "b"])
        # Neither recency nor request order alone finds a whole slice between partial ones.
        saved = [(4 * RATE, 8 * RATE, partial), (0, end, wide), (5 * RATE, end, narrow)]
        result = rebuild(original, saved, DURATION, PROFILE)
        self.assertEqual(texts(result), ["bir", "yeni", "b"])

    def test_a_slice_spanning_two_faults_does_not_block_a_valid_pair(self) -> None:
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
        first = write(directory, "1.json", {"words": [word("bir", 0.5, 1.0)]})
        second = write(directory, "2.json", {"words": [word("iki", 0.5, 1.0)]})
        both = write(directory, "3.json", {"words": [word("ikisi", 0.5, 1.0)]})
        saved = [
            (99 * RATE, round(101.4 * RATE), first),
            (129 * RATE, round(131.4 * RATE), second),
            # A newer slice that spans both faults ends after the first one needs.
            (99 * RATE, 130 * RATE, both),
        ]
        result = rebuild(original, saved, 200.0, PROFILE)
        self.assertEqual(texts(result), ["a", "bir", "b", "c", "iki", "d"])
        # An older slice spanning both faults still counts when a newer pair is incomplete.
        merged = write(directory, "4.json", {"words": [word("ikisi", 0.5, 1.0)]})
        looped = write(directory, "5.json", {"words": loop})
        saved = [
            (99 * RATE, round(131.4 * RATE), merged),
            (99 * RATE, round(101.4 * RATE), first),
            (129 * RATE, round(131.4 * RATE), looped),
        ]
        result = rebuild(original, saved, 200.0, PROFILE)
        self.assertEqual(texts(result), ["a", "ikisi", "d"])

    def test_first_valid_response_per_range_wins(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        original = {
            "language_code": "tur",
            "words": [
                word("old1", 1.0, 1.5),
                word("old2", 3.0, 3.5),
                word("mid", 12.0, 12.5),
                word("keep", 22.0, 22.5),
                word("orig25", 25.0, 25.5),
            ],
        }
        broken = write(directory, "broken.json", "{not json")
        wrong_language = write(
            directory, "language.json", {"language_code": "eng", "words": [word("wrong", 1, 2)]}
        )
        clustered = write(
            directory,
            "cluster.json",
            {"words": [word(f"z{index}", 5.0, 5.0) for index in range(9)]},
        )
        good = write(
            directory, "good.json", {"language_code": "tur", "words": [word("new", 2.0, 2.5)]}
        )
        later = write(
            directory, "later.json", {"language_code": "tur", "words": [word("alt", 3.0, 3.5)]}
        )
        adjacent = write(directory, "adjacent.json", {"words": [word("adj", 1.0, 1.5)]})
        out_of_range = write(directory, "range.json", {"words": [word("uzak", 100.0, 101.0)]})

        first, end = 0, 10 * RATE
        saved = [
            (first, end, broken),
            (first, end, wrong_language),
            (first, end, clustered),
            (first, end, good),
            (first, end, later),
            # Overlaps a chosen range, so it is skipped even though it is valid.
            (5 * RATE, 15 * RATE, later),
            # Touches the chosen range without overlapping it.
            (end, 20 * RATE, adjacent),
            # Entirely invalid, so the original tokens stay.
            (20 * RATE, 30 * RATE, out_of_range),
        ]
        result = rebuild(original, saved, DURATION, PROFILE)
        self.assertEqual(texts(result), ["new", "adj", "keep", "orig25"])
        self.assertEqual(starts(result), [2.0, 11.0, 22.0, 25.0])

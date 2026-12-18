import unittest
from typing import final

from bazarr_scribe_adapter.scribe.repair import LADDER
from bazarr_scribe_adapter.scribe.spans import (
    PAUSE_MARGIN_SECONDS,
    REPAIR_ATTEMPTS,
    TimingFault,
    Window,
    faults,
    plan,
    repair_allowance,
    spoken,
    window_limit,
)
from bazarr_scribe_adapter.scribe.transcript import Word

DURATION = 3600.0


def word(
    text: str,
    start: float,
    end: float,
    *,
    space: bool = True,
    event: bool = False,
    logprob: float | None = None,
) -> Word:
    return Word(text, start, end, space, event, logprob)


def clean_run(start: float, count: int, length: float = 1.5, pause: float = 0.5) -> list[Word]:
    """Slow repeated words, each separated by a natural pause."""
    words: list[Word] = []
    at = start
    for _ in range(count):
        words.append(word("tekrar", at, at + length))
        at += length + pause
    return words


def burst(at: float, count: int = 30) -> list[Word]:
    return [word(f"yığın{index}", at, at) for index in range(count)]


def island(base: float, span: int) -> list[Word]:
    """Zero-length bursts every 2 s across ``span`` seconds, with clean words 1 s outside."""
    words = [word("önce", base - 2, base - 1)]
    for offset in range(0, span + 1, 2):
        words.extend(burst(base + offset))
    words.append(word("sonra", base + span + 1, base + span + 2))
    return words


def total(windows: list[Window]) -> float:
    return sum(window.longest for window in windows)


@final
class ChantTests(unittest.TestCase):
    def test_stretched_word_and_zero_length_pile_get_clean_boundaries(self) -> None:
        words = clean_run(0, 20)
        stretched = len(words)
        words.append(word("uzun", 40.5, 71.5))
        piled = len(words)
        for at in (71.7, 72.0, 72.3):
            words.extend(burst(at, 60))
        resume = words[-1].end + 1.9
        words.extend(clean_run(resume, 20))

        found = faults(words)
        self.assertIn(stretched, found)
        self.assertEqual(found, set(range(stretched, piled + 180)))

        windows = plan(words, DURATION)
        self.assertEqual(len(windows), 1)
        window = windows[0]
        before, after = words[stretched - 1], words[piled + 180]
        self.assertGreaterEqual(window.left[0], before.end)
        self.assertLessEqual(window.left[1], words[stretched].start)
        self.assertGreaterEqual(window.right[0], words[piled + 179].end)
        self.assertLessEqual(window.right[1], after.start)

    def test_word_over_twenty_seconds_is_a_fault_on_its_own(self) -> None:
        words = [*clean_run(0, 5), word("uzun", 10.5, 31.0), *clean_run(32.0, 5)]
        self.assertEqual(faults(words), {5})
        (window,) = plan(words, DURATION)
        self.assertGreaterEqual(window.left[0], words[4].end)
        self.assertLessEqual(window.right[1], words[6].start)

    def test_word_just_under_the_limit_is_not_a_fault(self) -> None:
        words = [word("uzun", 1.0, 20.9), *clean_run(23.0, 3)]
        self.assertEqual(faults(words), set())


@final
class LoopTests(unittest.TestCase):
    def test_loop_with_swallowed_dialogue_merges_into_one_window(self) -> None:
        words = clean_run(0, 10)
        loop = [word("tekrar", 20.5, 20.5) for _ in range(300)]
        loop += [word(f"gerçek{index}", 20.5, 20.5) for index in range(40)]
        loop += [word("tekrar", 20.5, 20.5) for _ in range(300)]
        words.extend(loop)
        words.extend([word("uzun", 20.5, 30.3), word("uzun", 30.5, 41.0), word("uzun", 41.2, 53.6)])
        # An 88 s stretch with no words, then more zero-length bursts.
        for at in (141.6, 150.0, 160.0):
            words.extend(burst(at, 30))
        words.extend(clean_run(161.0, 10))

        found = faults(words)
        self.assertLessEqual(set(range(10, 650)), found)
        self.assertLessEqual(set(range(653, 743)), found)
        self.assertTrue(found.isdisjoint(range(10)))
        self.assertTrue(found.isdisjoint(range(743, len(words))))

        windows = plan(words, DURATION)
        self.assertEqual(len(windows), 1)
        window = windows[0]
        self.assertGreaterEqual(window.left[0], words[9].end)
        self.assertLessEqual(window.left[1], 20.5)
        self.assertGreaterEqual(window.right[0], 160.0)
        self.assertLessEqual(window.right[1], 161.0)
        self.assertLess(window.longest, 600.0)

    def test_separate_faults_within_ten_seconds_merge_and_far_ones_do_not(self) -> None:
        near = [*clean_run(0, 3), *burst(10.0), word("a", 12.0, 12.5), word("b", 13.5, 14.0)]
        near += [*burst(20.0), word("c", 21.0, 21.5)]
        self.assertEqual(len(plan(near, DURATION)), 1)

        far = [*clean_run(0, 3), *burst(10.0), word("a", 12.0, 12.5)]
        far += [word("b", 40.0, 40.5), *burst(60.0), word("c", 61.5, 62.0)]
        self.assertEqual(len(plan(far, DURATION)), 2)


@final
class CleanSpeechTests(unittest.TestCase):
    def assert_clean(self, words: list[Word]) -> None:
        dialogue = spoken(words)
        self.assertEqual(faults(dialogue), set())
        self.assertEqual(plan(dialogue, DURATION), [])

    def test_fast_clean_speech(self) -> None:
        # About 41 alphanumeric characters per second for a minute.
        words = [
            word("abcdefg"[: 6 + index % 2], index * 0.17, index * 0.17 + 0.17)
            for index in range(353)
        ]
        self.assert_clean(words)

    def test_short_zero_length_runs_and_floating_punctuation(self) -> None:
        words = [word("Başlangıç", 1.0, 1.4)]
        words.extend(word(f"kısa{index}", 2.0, 2.0) for index in range(5))
        words.append(word("devam", 4.0, 4.4))
        # Punctuation may share a timestamp however many there are.
        words.extend(word(",", 5.0, 5.0, space=False) for _ in range(30))
        words.append(word("son", 6.0, 6.4))
        self.assert_clean(words)

    def test_single_long_token(self) -> None:
        # Some scripts and numbers yield one token with many characters.
        words = [word("x" * 70, 1.0, 1.4), word("y" * 70, 5.0, 5.5)]
        self.assertEqual(faults(words), set())

    def test_held_sung_word(self) -> None:
        self.assert_clean([word("la", 0.0, 0.4), word("laaa", 1.0, 16.0), word("la", 17.0, 17.4)])

    def test_low_logprob_words(self) -> None:
        self.assert_clean(
            [
                word(f"şey{index}", index * 1.0, index * 1.0 + 0.5, logprob=-3.0)
                for index in range(40)
            ]
        )

    def test_unspaced_single_character_words(self) -> None:
        # Ten characters per second is a natural pace for CJK dialogue.
        text = "今日は天気がとても良いので散歩に行きましょう"
        words = [
            word(character, index * 0.1, index * 0.1 + 0.1, space=False)
            for index, character in enumerate(text * 6)
        ]
        self.assert_clean(words)

    def test_audio_events_are_ignored(self) -> None:
        events = [word("(müzik)", 3.0, 3.0, event=True) for _ in range(30)]
        events += [word("(alkış)", 3.0 + index * 0.01, 50.0, event=True) for index in range(40)]
        words = [word("Selam", 1.0, 1.4), *events, word("dünya", 60.0, 60.4)]
        self.assertEqual(faults(spoken(words)), set())
        self.assertEqual(plan(spoken(words), DURATION), [])
        # Without the filter the same events would look like a cluster.
        self.assertTrue(faults(events))


@final
class CapTests(unittest.TestCase):
    def test_window_over_ten_minutes_raises(self) -> None:
        words = [word("önce", 8.0, 9.0)]
        for index in range(80):
            words.extend(burst(10.0 + index * 8.0))
        words.append(word("sonra", 643.0, 644.0))
        with self.assertRaisesRegex(TimingFault, "window limit"):
            _ = plan(words, 10_000.0)

    def test_window_just_under_ten_minutes_passes(self) -> None:
        words = [word("önce", 8.0, 9.0)]
        for index in range(70):
            words.extend(burst(10.0 + index * 8.0))
        words.append(word("sonra", 563.0, 564.0))
        (window,) = plan(words, 10_000.0)
        self.assertLess(window.longest, 600.0)
        self.assertGreater(window.longest, 550.0)

    def test_total_over_allowance_raises(self) -> None:
        # Long media: ten percent of 8000 s outgrows one maximal window.
        words = [w for base in (10, 1000) for w in island(base, 420)]
        with self.assertRaisesRegex(TimingFault, "allowance"):
            _ = plan(words, 8000.0)

    def test_total_just_under_allowance_passes(self) -> None:
        words = [w for base in (10, 1000) for w in island(base, 396)]
        windows = plan(words, 8000.0)
        self.assertEqual(len(windows), 2)
        self.assertLess(total(windows), repair_allowance(8000.0))
        self.assertGreater(total(windows), 0.99 * repair_allowance(8000.0))

    def test_repairs_never_bill_more_than_a_fresh_transcript(self) -> None:
        self.assertEqual(REPAIR_ATTEMPTS, len(LADDER))
        for duration in (30.0, 1200.0, 2880.0, 8000.0):
            self.assertGreaterEqual(repair_allowance(duration), window_limit(duration))
            self.assertLessEqual(repair_allowance(duration) * len(LADDER), duration)

    def test_any_permitted_window_fits_a_short_episode(self) -> None:
        # Ten percent of a 48-minute episode is 288 s. A window the planner allows must fit.
        (window,) = plan(island(10, 590), 2880.0)
        self.assertGreater(window.longest, 0.10 * 2880.0)
        windows = plan([w for base in (10, 1000) for w in island(base, 146)], 2880.0)
        self.assertEqual(len(windows), 2)
        self.assertGreater(total(windows), 0.10 * 2880.0)

    def test_window_over_a_third_of_short_media_raises(self) -> None:
        with self.assertRaisesRegex(TimingFault, "window limit"):
            _ = plan(island(10, 420), 1200.0)
        (window,) = plan(island(10, 390), 1200.0)
        self.assertGreater(window.longest, 0.10 * 1200.0)

    def test_short_episode_total_over_one_window_raises(self) -> None:
        words = [w for base in (10, 1000) for w in island(base, 300)]
        with self.assertRaisesRegex(TimingFault, "allowance"):
            _ = plan(words, 1800.0)


@final
class WindowEdgeTests(unittest.TestCase):
    def test_cut_intervals_sit_inside_the_boundary_pauses(self) -> None:
        words = [word("önce", 9.0, 10.0), *burst(10.6), word("sonra", 12.0, 12.5)]
        (window,) = plan(words, DURATION)
        # Beside collapsed words, the whole gap is suspect: cut next to the clean word.
        self.assertAlmostEqual(window.left[0], 10.0 + PAUSE_MARGIN_SECONDS)
        self.assertAlmostEqual(window.left[1], 10.35 - PAUSE_MARGIN_SECONDS)
        self.assertAlmostEqual(window.right[0], 11.65 + PAUSE_MARGIN_SECONDS)
        self.assertAlmostEqual(window.right[1], 12.0 - PAUSE_MARGIN_SECONDS)

    def test_long_pause_beside_a_clean_word_is_limited_to_two_seconds(self) -> None:
        # The untimed gaps beside a fault are absorbed once; the next pause is cut short.
        words = [
            word("a", 1.0, 2.0),
            word("b", 7.0, 8.0),
            *burst(13.0),
            word("c", 18.0, 19.0),
            word("d", 24.0, 25.0),
        ]
        (window,) = plan(words, DURATION)
        self.assertAlmostEqual(window.left[0], 5.0 + PAUSE_MARGIN_SECONDS)
        self.assertAlmostEqual(window.left[1], 7.0 - PAUSE_MARGIN_SECONDS)
        self.assertAlmostEqual(window.right[0], 19.0 + PAUSE_MARGIN_SECONDS)
        self.assertAlmostEqual(window.right[1], 21.0 - PAUSE_MARGIN_SECONDS)

    def test_window_reaches_the_media_edges(self) -> None:
        words = [*burst(0.0), word("sonra", 1.5, 2.5)]
        (window,) = plan(words, 10.0)
        self.assertEqual(window.left, (0.0, 0.0))
        words = [*clean_run(0, 20), *burst(40.0)]
        (window,) = plan(words, 41.0)
        self.assertEqual(window.right, (41.0, 41.0))

    def test_pause_starts_after_an_earlier_longer_word_ends(self) -> None:
        # "kısa" ends at 9 s, but "uzun" is still being spoken until 10.4 s.
        words = [word("uzun", 7.0, 10.4), word("kısa", 8.0, 9.0), *burst(10.5)]
        words.append(word("sonra", 12.0, 12.5))
        (window,) = plan(words, 60.0)
        self.assertLessEqual(window.left[1], 7.0)

    def test_clean_final_word_bounds_a_long_silent_tail(self) -> None:
        # The untimed gap after the burst is absorbed, but credits silence is not.
        words = [word("önce", 0.0, 1.0), *burst(2.0), word("son", 5.0, 5.5)]
        (window,) = plan(words, 2000.0)
        self.assertAlmostEqual(window.right[0], 5.5 + PAUSE_MARGIN_SECONDS)
        self.assertAlmostEqual(window.right[1], 7.5 - PAUSE_MARGIN_SECONDS)

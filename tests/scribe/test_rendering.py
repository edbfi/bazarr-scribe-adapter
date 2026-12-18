import unittest

from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.rendering import render_srt
from bazarr_scribe_adapter.scribe.validation import validate_srt

from .tokens import audio_event, word


class RenderTests(unittest.TestCase):
    def test_turkish_spacing_and_punctuation(self) -> None:
        transcript = {
            "words": [
                word("İyi", 0.1, 0.3),
                {"type": "spacing", "text": " "},
                word("akşamlar", 0.3, 0.6),
                word("!", 0.6, 0.6),
                {"type": "audio_event", "text": "(music)", "start": 0.6, "end": 0.7},
                word("Hoş", 2.0, 2.3),
                word("geldiniz.", 2.3, 2.7),
            ]
        }
        self.assertEqual(
            render_srt(transcript, 5),
            "1\n00:00:00,100 --> 00:00:00,600\nİyi akşamlar!\n\n"
            + "2\n00:00:02,000 --> 00:00:02,700\nHoş geldiniz.\n\n",
        )

    def test_short_overlaps_and_tiny_reversals_preserve_words(self) -> None:
        transcript = {
            "words": [
                word("Bir", 0.2, 0.4),
                word("iki", 0.19, 0.18),
                word("üç", 0.3, 0.5),
            ]
        }
        self.assertIn("Bir iki üç", render_srt(transcript, 1))

    def test_fits_cue_within_media_duration(self) -> None:
        transcript = {"words": [word("Son.", 0.9, 1.15)]}
        self.assertIn("00:00:00,900 --> 00:00:01,000", render_srt(transcript, 1))

    def test_boundary_word_attaches_nearby_but_does_not_span_silence(self) -> None:
        for start in (9.9996, 10.05):
            final = word("son.", start, start)
            close = {"words": [word("En", 9.5, 9.8), final]}
            self.assertIn("En son.", render_srt(close, 10))
            distant = {"words": [word("Başlangıç.", 0.3, 0.6), final]}
            with self.assertRaisesRegex(ScribeError, "need review"):
                _ = render_srt(distant, 10)

    def test_impossible_cluster_requires_review(self) -> None:
        words = [word("Başlangıç.", 0.3, 0.6)]
        words.extend(word(f"sözcük{index}", 45, 45) for index in range(182))
        words.append(word("Bitiş.", 46, 46.5))
        with self.assertRaisesRegex(ScribeError, "timing is physically impossible"):
            _ = render_srt({"words": words}, 60)

    def test_nearby_repeated_words_are_preserved(self) -> None:
        transcript = {
            "words": [word("Hayır", 10 + index * 0.12, 10.1 + index * 0.12) for index in range(30)]
        }
        self.assertEqual(render_srt(transcript, 20).count("Hayır"), 30)

    def test_explicit_language_matches_profile(self) -> None:
        profile = Profile("ar", "ara")
        words = [word("مرحبا", 0.1, 0.4), word("بكم", 0.4, 0.8), word("؟", 0.8, 0.8)]
        for field in ("language", "language_code"):
            for matched in ("ar", "ara"):
                with self.subTest(field=field, matched=matched):
                    self.assertIn(
                        "مرحبا بكم؟",
                        render_srt({"words": words, field: matched}, 1, profile),
                    )
            for mismatched in ("en", None, ["ara"]):
                with (
                    self.subTest(field=field, mismatched=mismatched),
                    self.assertRaisesRegex(ScribeError, "unexpected transcript language"),
                ):
                    _ = render_srt({"words": words, field: mismatched}, 1, profile)

    def test_unspaced_scripts_preserve_words_and_punctuation(self) -> None:
        for profile, first, second, punctuation in (
            (Profile("ja", "jpn"), "おはよう", "ございます", "。"),
            (Profile("zh", "zho"), "今天", "晴天", "。"),
            (Profile("th", "tha"), "สวัสดี", "ครับ", "!"),
            (Profile("km", "khm"), "សួស្តី", "លោក", "។"),
        ):
            with self.subTest(language=profile.language):
                transcript = {
                    "words": [
                        word(first, 0, 0.3),
                        word(second, 0.3, 0.7),
                        word(punctuation, 0.7, 0.7),
                    ]
                }
                self.assertIn(first + second + punctuation, render_srt(transcript, 1, profile))

    def test_unspaced_lines_wrap_at_word_boundaries(self) -> None:
        profile = Profile("ja", "jpn")
        text = "おはようございます"
        words = [word(text, index / 4, (index + 1) / 4) for index in range(10)]
        words.append(word("。", 2.5, 2.5))
        subtitle = render_srt({"words": words}, 3, profile)
        validate_srt(subtitle, 3)
        lines = [line for line in subtitle.splitlines() if line.startswith(text)]
        self.assertEqual("".join(lines), text * 10 + "。")
        self.assertTrue(all(len(line) <= 42 for line in lines))
        self.assertGreater(len(lines), 1)

    def test_khmer_sentence_terminator_stays_with_preceding_word(self) -> None:
        transcript = {"words": [word("សួស្តី", 0.1, 0.4), word("។", 1.4, 1.4)]}
        srt = render_srt(transcript, 2, Profile("km", "khm"))
        self.assertIn("សួស្តី។", srt)
        self.assertEqual(srt.count("-->"), 1)

    def test_caption_events_are_optional_and_can_stand_alone(self) -> None:
        words = [word("Bonjour", 0, 0.7), audio_event("(rires)", 0.3, 0.6)]
        transcript = {"language_code": "fra", "words": words}
        self.assertNotIn("(rires)", render_srt(transcript, 1, Profile("fr", "fra")))
        captions = Profile("fr", "fra", captions=True)
        self.assertEqual(
            render_srt(transcript, 1, captions),
            "1\n00:00:00,000 --> 00:00:00,300\nBonjour\n\n"
            + "2\n00:00:00,300 --> 00:00:00,600\nBonjour\n(rires)\n\n"
            + "3\n00:00:00,600 --> 00:00:00,700\nBonjour\n\n",
        )
        self.assertIn("(rires)", render_srt({"words": words[1:]}, 1, captions))

    def test_separated_sound_uses_its_own_start_and_end(self) -> None:
        transcript = {"words": [word("Hello", 0.1, 0.2), audio_event("(footsteps)", 0.8, 0.9)]}
        srt = render_srt(transcript, 2, Profile("en", "eng", captions=True))
        self.assertEqual(
            srt,
            "1\n00:00:00,100 --> 00:00:00,600\nHello\n\n"
            + "2\n00:00:00,800 --> 00:00:00,900\n(footsteps)\n\n",
        )
        validate_srt(srt, 2)

    def test_sound_listed_after_dialogue_keeps_earlier_timing(self) -> None:
        knock = audio_event("(knock)", 0.15, 0.19)
        speech = word("Hello", 0.2, 0.5)
        for tokens in ([speech, knock], [knock, speech]):
            srt = render_srt({"words": tokens}, 1, Profile("en", "eng", captions=True))
            self.assertEqual(
                srt,
                "1\n00:00:00,150 --> 00:00:00,190\n(knock)\n\n"
                + "2\n00:00:00,200 --> 00:00:00,700\nHello\n\n",
            )
            validate_srt(srt, 1)

    def test_caption_at_audio_end_is_dropped_without_rejecting_dialogue(self) -> None:
        transcript = {
            "words": [
                word("Hello", 0.0, 1.0),
                audio_event("(applause)", 10.0, 10.5),
                audio_event("(applause)", 11.0, 12.0),
            ]
        }
        srt = render_srt(transcript, 10, Profile("en", "eng", captions=True))
        self.assertIn("Hello", srt)
        self.assertNotIn("applause", srt)
        validate_srt(srt, 10)

    def test_event_ending_at_clip_start_is_not_displayed(self) -> None:
        transcript = {
            "words": [
                audio_event("(before)", -0.5, 0.0),
                audio_event("(crossing)", -0.2, 0.1),
                audio_event("(at onset)", 0.0, 0.0),
                word("Hello", 0.5, 0.8),
            ]
        }
        srt = render_srt(transcript, 1, Profile("en", "eng", captions=True))
        self.assertNotIn("(before)", srt)
        self.assertIn("00:00:00,000 --> 00:00:00,100\n(crossing)\n(at onset)", srt)
        self.assertIn("00:00:00,100 --> 00:00:00,500\n(at onset)", srt)
        validate_srt(srt, 1)

    def test_zero_length_caption_has_a_readable_duration(self) -> None:
        transcript = {
            "words": [
                word("Hello", 0.0, 2.0),
                audio_event("(cough)", 1.5, 1.5),
            ]
        }
        srt = render_srt(transcript, 3, Profile("en", "eng", captions=True))
        self.assertIn("00:00:01,500 --> 00:00:02,000\nHello\n(cough)\n", srt)
        validate_srt(srt, 3)

    def test_invalid_transcripts_fail_with_safe_reasons(self) -> None:
        invalid: tuple[object, ...] = (
            {},
            {"words": []},
            {"words": [word("gizli", float("nan"), 1)]},
            {"words": [word("gizli", 0, 100)]},
            {"words": [word("gizli", 2, 2.5), word("gizli", 1, 1.5)]},
            {"words": [word("gizli\ud800", 0, 1)]},
        )
        for transcript in invalid:
            with self.subTest(transcript=transcript):
                with self.assertRaises(ScribeError) as failure:
                    _ = render_srt(transcript, 10)
                self.assertNotIn("gizli", str(failure.exception))

    def test_explicit_transcript_language_must_be_turkish(self) -> None:
        words = [word("Merhaba.", 0, 0.8)]
        for code in ("tur", "tr"):
            self.assertIn("Merhaba.", render_srt({"words": words, "language_code": code}, 1))
        with self.assertRaisesRegex(ScribeError, "unexpected transcript language"):
            _ = render_srt({"words": words, "language_code": "en"}, 1)

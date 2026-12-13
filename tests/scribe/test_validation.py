import unittest
from typing import ClassVar

from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.validation import validate_srt


class ValidateSrtTests(unittest.TestCase):
    cue: ClassVar[str] = "1\n00:00:00,000 --> 00:00:01,000\nİyi akşamlar."

    def test_accepts_utf8_and_adjacent_cues(self) -> None:
        second = "2\n00:00:01,000 --> 00:00:02,000\nHoş geldiniz."
        srt = (self.cue + "\n\n" + second + "\n").replace("\n", "\r\n")
        validate_srt(srt.encode("utf-8-sig"), 2)

    def test_invalid_srt(self) -> None:
        for srt in (
            b"\xff",
            self.cue + "\n\n1\n00:00:01,000 --> 00:00:02,000\nTekrar.",
            self.cue + "\n\n2\n00:00:00,999 --> 00:00:02,000\nÖrtüşme.",
            self.cue + "\n\n2\n00:00:01,000 --> 00:00:02,001\nTaşma.",
            self.cue.replace("00:00:01,000", "00:00:00,000"),
            self.cue.replace("İyi akşamlar.", ""),
        ):
            with self.subTest(srt=srt), self.assertRaises(ScribeError):
                validate_srt(srt, 2)

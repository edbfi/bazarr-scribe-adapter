"""Verify the structure and timing of generated or imported SRT subtitles."""

import math
import re

from bazarr_scribe_adapter.scribe.errors import ScribeError

SRT_INDEX = re.compile(r"[1-9][0-9]{0,11}")
SRT_TIME = r"([0-9]{2,8}):([0-5][0-9]):([0-5][0-9]),([0-9]{3})"
SRT_TIMING_LINE = re.compile(rf"{SRT_TIME}[ \t]+-->[ \t]+{SRT_TIME}")


def _timestamp_ms(parts: tuple[str, ...]) -> int:
    hours, minutes, seconds, milliseconds = map(int, parts)
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + milliseconds


def validate_srt(srt: str | bytes, duration_seconds: float) -> None:
    """Check UTF-8 SRT structure, cue order and timing against the source audio."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ScribeError("Invalid audio duration")
    try:
        if isinstance(srt, bytes):
            srt = srt.decode("utf-8-sig")
        else:
            _ = srt.encode("utf-8")
    except UnicodeError:
        raise ScribeError("SRT is not valid UTF-8") from None

    srt = srt.removeprefix("\ufeff").replace("\r\n", "\n").strip("\n")
    if not srt.strip():
        raise ScribeError("SRT is empty")

    previous_index = 0
    previous_end = 0
    duration_ms = round(duration_seconds * 1000)
    for cue in re.split(r"\n(?:[ \t]*\n)+", srt):
        lines = cue.split("\n")
        if len(lines) < 3 or not SRT_INDEX.fullmatch(lines[0].strip()):
            raise ScribeError("SRT has an invalid cue index or structure")
        index = int(lines[0])
        if index <= previous_index:
            raise ScribeError("SRT cue indices must increase")
        timing = SRT_TIMING_LINE.fullmatch(lines[1].strip())
        if timing is None:
            raise ScribeError("SRT has an invalid timing line")
        start = _timestamp_ms(timing.groups()[:4])
        end = _timestamp_ms(timing.groups()[4:])
        if start >= end or end > duration_ms:
            raise ScribeError("SRT cue timing falls outside the audio or has no duration")
        if start < previous_end:
            raise ScribeError("SRT cues overlap")
        if any(
            not line.strip()
            or "-->" in line
            or any(ord(character) < 32 and character != "\t" for character in line)
            for line in lines[2:]
        ):
            raise ScribeError("SRT has invalid or empty cue text")

        previous_index = index
        previous_end = end

"""Group dialogue and overlapping sound events into timed SRT cues."""

import itertools
import math
import textwrap

from bazarr_scribe_adapter.profiles import DEFAULT_LEGACY_PROFILE, Profile
from bazarr_scribe_adapter.scribe.errors import ScribeError
from bazarr_scribe_adapter.scribe.spans import TimingFault, faults, spoken
from bazarr_scribe_adapter.scribe.transcript import Word, parse_words

MAX_CUE_SECONDS = 6.0
MIN_CUE_MS = 500
PAUSE_SECONDS = 0.75
LINE_WIDTH = 42
CLOSING_PUNCTUATION = ".,!?;:%…)]}»”’、。，．！？；：％）】」』〉》〕］｝၊။។៕؟؛،"
OPENING_PUNCTUATION = "([{«“‘（【「『〈《〔［｛"
UNSPACED_LANGUAGES = frozenset(
    {
        "ja",
        "jpn",
        "zh",
        "zho",
        "cmn",
        "yue",
        "th",
        "tha",
        "lo",
        "lao",
        "my",
        "mya",
        "km",
        "khm",
    }
)


def _groups(words: list[Word], unspaced: bool) -> list[list[Word]]:
    groups: list[list[Word]] = []
    cue = [words[0]]
    end = words[0].end
    for word in words[1:]:
        candidate = [*cue, word]
        if (
            round(word.start * 1000) > round(cue[0].start * 1000)
            and not _attaches(cue[-1], word)
            and (
                word.start - end > PAUSE_SECONDS
                or word.end - cue[0].start > MAX_CUE_SECONDS
                or len(_wrap(candidate, unspaced)) > 2
            )
        ):
            groups.append(cue)
            candidate = [word]
            end = word.end
        cue = candidate
        end = max(end, word.end)
    groups.append(cue)
    return groups


def _attaches(previous: Word, word: Word) -> bool:
    return not word.space_before and (
        word.text[0] in CLOSING_PUNCTUATION or previous.text[-1] in OPENING_PUNCTUATION
    )


def _separator(previous: Word, word: Word, unspaced: bool) -> str:
    if _attaches(previous, word):
        return ""
    if unspaced and not word.space_before:
        return ""
    return " "


def _wrap(words: list[Word], unspaced: bool) -> list[str]:
    if not unspaced:
        text = words[0].text + "".join(
            _separator(previous, word, unspaced) + word.text
            for previous, word in itertools.pairwise(words)
        )
        return textwrap.wrap(text, width=LINE_WIDTH, break_long_words=False, break_on_hyphens=False)

    # Scribe provides word boundaries in these languages without spacing tokens.
    # Wrap at those boundaries and keep attached punctuation with the adjacent word.
    lines: list[str] = []
    line = ""
    segment = words[0].text
    separator = ""
    for previous, word in itertools.pairwise(words):
        if _attaches(previous, word):
            segment += word.text
            continue
        if line and len(line) + len(separator) + len(segment) > LINE_WIDTH:
            lines.append(line)
            line = ""
        line += (separator if line else "") + segment
        separator = _separator(previous, word, unspaced)
        segment = word.text
    if line and len(line) + len(separator) + len(segment) > LINE_WIDTH:
        lines.append(line)
        line = ""
    lines.append(line + (separator if line else "") + segment)
    return lines


def _timestamp(milliseconds: int) -> str:
    seconds, ms = divmod(milliseconds, 1000)
    minutes, s = divmod(seconds, 60)
    hours, m = divmod(minutes, 60)
    return f"{hours:02}:{m:02}:{s:02},{ms:03}"


def render_srt(
    transcript: object,
    duration_seconds: float,
    profile: Profile = DEFAULT_LEGACY_PROFILE,
) -> str:
    """Render a Scribe verbose response or raise ScribeError for review."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ScribeError("Invalid audio duration")
    unspaced = (
        profile.language.lower() in UNSPACED_LANGUAGES
        or profile.provider_code.lower() in UNSPACED_LANGUAGES
    )
    tokens = parse_words(transcript, duration_seconds, profile)
    if faults(spoken(tokens)):
        raise TimingFault("Dialogue timing is physically impossible and needs repair")
    dialogue = [word for word in tokens if not word.audio_event]
    groups = _groups(dialogue, unspaced) if dialogue else []
    duration_ms = round(duration_seconds * 1000)
    intervals: list[tuple[int, int, str]] = []
    for index, words in enumerate(groups):
        start = round(words[0].start * 1000)
        limit = duration_ms
        if index + 1 < len(groups):
            limit = round(groups[index + 1][0].start * 1000)
        end = min(limit, max(start + MIN_CUE_MS, round(max(word.end for word in words) * 1000)))
        if start >= end:
            raise ScribeError("Word timings cannot form valid subtitle cues and need review")
        lines = "\n".join(_wrap(words, unspaced))
        intervals.append((start, end, lines))

    events = [word for word in tokens if word.audio_event]
    if events:
        # Keep each sound on its own timeline. When a sound overlaps dialogue,
        # render both only during their shared interval to keep SRT cues disjoint.
        for event in events:
            start = round(event.start * 1000)
            if start >= duration_ms:
                continue
            end = round(event.end * 1000)
            if end <= start:
                end = min(duration_ms, start + MIN_CUE_MS)
            intervals.append((start, end, event.text))
        if not intervals:
            raise ScribeError("Transcript has no timed content inside the audio")
        intervals = _overlay_intervals(intervals)
    return "".join(
        f"{index}\n{_timestamp(start)} --> {_timestamp(end)}\n{text}\n\n"
        for index, (start, end, text) in enumerate(intervals, 1)
    )


def _overlay_intervals(intervals: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    # Ends sort before starts at a shared boundary. IDs keep dialogue ahead of
    # sound labels and distinguish simultaneous sounds with identical wording.
    boundaries: list[tuple[int, bool, int]] = []
    for index, (start, end, _) in enumerate(intervals):
        boundaries.extend(((start, True, index), (end, False, index)))
    active: set[int] = set()
    result: list[tuple[int, int, str]] = []
    previous = 0
    for timestamp, starts, index in sorted(boundaries):
        if active and timestamp > previous:
            text = "\n".join(intervals[item][2] for item in sorted(active))
            result.append((previous, timestamp, text))
        if starts:
            active.add(index)
        else:
            active.remove(index)
        previous = timestamp
    return result

"""Scribe response fragments shared by provider and rendering tests."""


def word(text: str, start: float, end: float) -> dict[str, str | float]:
    return {"type": "word", "text": text, "start": start, "end": end}


def audio_event(text: str, start: float, end: float) -> dict[str, str | float]:
    return {"type": "audio_event", "text": text, "start": start, "end": end}

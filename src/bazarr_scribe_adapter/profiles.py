"""Language selection, paid-transcription identity and subtitle output formats."""

import hashlib
import html
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bazarr_scribe_adapter.settings import (
    DEFAULT_LANGUAGES,
    load_settings,
    parse_languages,
    validate_pair,
)

if TYPE_CHECKING:
    from pathlib import Path


@dataclass(frozen=True)
class Profile:
    language: str
    provider_code: str
    captions: bool = False

    def __post_init__(self) -> None:
        validate_pair(self.language, self.provider_code)

    def accepts_language(self, value: str) -> bool:
        return value.lower() in (self.language, self.provider_code)

    @property
    def revision(self) -> str:
        # Preserve the identity of previously authorized and billed Turkish dialogue.
        if self == DEFAULT_LEGACY_PROFILE:
            return "scribe-v3:tr:srt:1"
        style = "captions" if self.captions else "dialogue"
        return f"scribe-v3:{self.language}:{self.provider_code}:{style}:1"

    def permit_key(self, path: str) -> str:
        identity = path if self == DEFAULT_LEGACY_PROFILE else f"{self.revision}\0{path}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def evidence_dir(self, root: Path) -> Path:
        return root if self == DEFAULT_LEGACY_PROFILE else root / self.revision


DEFAULT_LEGACY_PROFILE = Profile("tr", "tur")


def _language_map() -> dict[str, str]:
    if "SCRIBE_LANGUAGES" in os.environ:
        return parse_languages(os.environ["SCRIBE_LANGUAGES"])
    return parse_languages(load_settings().languages or DEFAULT_LANGUAGES)


def configured_languages() -> tuple[str, ...]:
    return tuple(_language_map())


def enabled_language(code: str) -> str | None:
    """Return the enabled Whisper code matching a Whisper or Scribe language code."""
    code = code.lower()
    return next(
        (
            language
            for language, provider in _language_map().items()
            if code in (language, provider)
        ),
        None,
    )


def profile_for(language: str, captions: bool = False) -> Profile:
    language = language.lower()
    provider_code = _language_map().get(language)
    if provider_code is None:
        raise ValueError("source language is not enabled in SCRIBE_LANGUAGES")
    return Profile(language, provider_code, captions)


def parse_captions(value: str) -> bool:
    match value.strip().lower():
        case "true":
            return True
        case "false":
            return False
        case _:
            raise ValueError("captions must be true or false")


def default_captions() -> bool:
    if "SCRIBE_CAPTIONS" in os.environ:
        return parse_captions(os.environ["SCRIBE_CAPTIONS"])
    return load_settings().captions or False


def format_subtitle(srt: str, output: str) -> str:
    """Format the same validated transcript without issuing a second paid request."""
    if output == "srt":
        return srt
    if output != "vtt":
        raise ValueError("supported subtitle formats are srt and vtt")
    blocks: list[str] = []
    normalized = srt.removeprefix("\ufeff").replace("\r\n", "\n").strip("\n")
    for cue in re.split(r"\n(?:[ \t]*\n)+", normalized):
        index, timing, dialogue = cue.split("\n", 2)
        blocks.append(
            f"{index.strip()}\n{timing.strip().replace(',', '.')}\n{html.escape(dialogue, quote=False)}"
        )
    return "WEBVTT\n\n" + "\n\n".join(blocks) + "\n\n"

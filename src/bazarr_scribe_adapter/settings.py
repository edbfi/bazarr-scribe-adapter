"""Opt-in automation and account configuration, read once at service startup."""

import logging
import os
import re
import time
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal, TypeGuard, cast

import httpx

from bazarr_scribe_adapter.scribe.pool import Account
from bazarr_scribe_adapter.storage.budget import Limits

KEY_PATH = Path("/run/secrets/elevenlabs_key")
STATE_DIR = Path(os.environ.get("SCRIBE_STATE_DIR", "/state"))
REVIEW_DIR = STATE_DIR / "review"


MAX_TRANSLATIONS = 3
# An empty tuple translates from the enabled transcription languages only.
type Sources = tuple[str, ...] | Literal["all"]


@dataclass(frozen=True)
class Instance:
    name: str
    url: str
    key_file: Path
    targets: tuple[str, ...] = ()
    sources: Sources = ()
    # Translations this instance may have queued or running at once, across Bazarr and Lingarr.
    max_translations: int = MAX_TRANSLATIONS
    # Lingarr's address as the adapter reaches it, when it differs from Bazarr's setting.
    lingarr_url: str | None = None


@dataclass(frozen=True)
class Settings:
    instances: tuple[Instance, ...] = ()
    accounts: tuple[Account, ...] = ()
    mode: str = "dry-run"
    interval_seconds: int = 900
    grace_seconds: int = 86400
    limits: Limits | None = None
    key_file: Path | None = None
    languages: str | None = None
    captions: bool | None = None


def _table(value: object) -> TypeGuard[dict[str, object]]:
    # TOML keys are always strings.
    return isinstance(value, dict)


def _tables(data: dict[str, object], key: str) -> list[dict[str, object]]:
    if key not in data:
        return []
    rows = data.pop(key)
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{key} must be an array of tables")
    result: list[dict[str, object]] = []
    for row in cast("list[object]", rows):  # Narrow each untyped TOML array member below.
        if not _table(row):
            raise ValueError(f"invalid {key} entry")
        result.append(row)
    return result


def _text(row: dict[str, object], key: str) -> str:
    value = row.pop(key, None)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"expected a nonempty {key}")
    return value


def _integer(row: dict[str, object], key: str, default: int = -1, minimum: int = 1) -> int:
    value = row.pop(key, default)
    if type(value) is not int or not minimum <= value <= 2**31 - 1:
        raise ValueError(f"invalid integer for {key}")
    return value


def _codes(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{key} must be a nonempty list of language codes")
    result: list[str] = []
    for code in cast("list[object]", value):  # TOML array validated one code at a time.
        if not isinstance(code, str) or not re.fullmatch("[a-z]{2,3}", code):
            raise ValueError(f"invalid {key} language")
        result.append(code)
    return tuple(result)


def _base_url(value: str) -> str:
    url = httpx.URL(value)
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise ValueError("invalid service URL")
    return str(url).rstrip("/")


def _sources(value: object) -> Sources:
    if value == "all":
        return "all"
    codes = _codes(value, "sources")
    if "all" in codes:
        # Reject a likely typo for the unquoted keyword.
        raise ValueError('use sources = "all" without brackets')
    return codes


DEFAULT_LANGUAGES = "en:eng,da:dan,ur:urd,tr:tur"


def parse_languages(value: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for pair in value.split(","):
        language, separator, code = pair.strip().lower().partition(":")
        if not separator:
            raise ValueError("SCRIBE_LANGUAGES requires distinct language:provider-code pairs")
        language, code = language.strip(), code.strip()
        validate_pair(language, code)
        if language in mapping:
            raise ValueError("duplicate language in SCRIBE_LANGUAGES")
        mapping[language] = code
    return mapping


def validate_pair(language: str, code: str) -> None:
    if not re.fullmatch(r"[a-z]{2,3}", language) or not re.fullmatch(r"[a-z]{3}", code):
        raise ValueError(
            "use a Whisper language code paired with a three-letter Scribe language code"
        )


def parse_settings(text: str) -> Settings:
    data: dict[str, object] = tomllib.loads(text)
    key_file = Path(_text(data, "key_file")) if "key_file" in data else None
    languages = _text(data, "languages") if "languages" in data else None
    if languages is not None:
        _ = parse_languages(languages)
    captions = data.pop("captions", None)
    if captions is not None and not isinstance(captions, bool):
        raise ValueError("captions must be a boolean")
    mode = data.pop("mode", "dry-run")
    if not isinstance(mode, str) or mode not in ("dry-run", "translate", "automatic"):
        raise ValueError("expected dry-run, translate or automatic mode")
    interval = _integer(data, "interval_seconds", 900, 10)
    grace = _integer(data, "grace_seconds", 86400, 0)
    limits = None
    if mode == "automatic" or "budget" in data:
        row = data.pop("budget", None)
        if not _table(row):
            raise ValueError("automatic mode requires a budget")
        limits = Limits(
            _integer(row, "max_seconds"),
            _integer(row, "daily_seconds"),
            _integer(row, "monthly_seconds"),
        )
        if row:
            raise ValueError("unknown budget setting")

    instances: list[Instance] = []
    for row in _tables(data, "bazarr"):
        name = _text(row, "name")
        base = _base_url(_text(row, "url"))
        key = Path(_text(row, "key_file"))
        targets = _codes(row.pop("targets"), "targets") if "targets" in row else ()
        sources = _sources(row.pop("sources")) if "sources" in row else ()
        max_translations = _integer(row, "max_translations", MAX_TRANSLATIONS, 1)
        lingarr = _base_url(_text(row, "lingarr_url")) if "lingarr_url" in row else None
        if row or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name) or not key.is_absolute():
            raise ValueError("invalid Bazarr instance settings")
        if any(other.name == name or other.url == base for other in instances):
            raise ValueError("duplicate Bazarr instance")
        instances.append(Instance(name, base, key, targets, sources, max_translations, lingarr))

    accounts: list[Account] = []
    for row in _tables(data, "account"):
        account = Account(
            _text(row, "name"),
            Path(_text(row, "key_file")),
            _integer(row, "credits_per_hour"),
            _integer(row, "reserve_credits", 0, 0),
        )
        if (
            row
            or not account.key_file.is_absolute()
            or any(a.name == account.name or a.key_file == account.key_file for a in accounts)
        ):
            raise ValueError("invalid or duplicate ElevenLabs account")
        accounts.append(account)
    if key_file is not None and (not key_file.is_absolute() or accounts):
        raise ValueError("use an absolute key_file or an account pool")
    if data or not (instances or accounts or key_file) or (not instances and mode != "dry-run"):
        raise ValueError("unknown settings or missing Bazarr/ElevenLabs configuration")
    return Settings(
        tuple(instances),
        tuple(accounts),
        mode,
        interval,
        grace,
        limits,
        key_file,
        languages,
        captions,
    )


@cache
def load_settings() -> Settings:
    path = os.environ.get("SCRIBE_CONFIG")
    if path is None:
        return Settings()
    try:
        return parse_settings(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, httpx.InvalidURL) as exc:
        # Never echo URLs or TOML input in startup errors.
        raise ValueError(f"Invalid SCRIBE_CONFIG ({type(exc).__name__})") from None


def configure_logging() -> None:
    level = os.environ.get("SCRIBE_LOG_LEVEL", "INFO").upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError("Invalid SCRIBE_LOG_LEVEL")
    logger = logging.getLogger("bazarr_scribe_adapter")
    logger.setLevel(level)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            "%(asctime)sZ  %(levelname)-8s  %(module)-16s  %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        logger.addHandler(handler)

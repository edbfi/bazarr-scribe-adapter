"""Collect an adapter configuration in memory using the runtime's validation rules."""

import os
import re
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from bazarr_scribe_adapter.profiles import parse_captions
from bazarr_scribe_adapter.settings import (
    DEFAULT_LANGUAGES,
    KEY_PATH,
    STATE_DIR,
    Instance,
    Settings,
    parse_languages,
)
from bazarr_scribe_adapter.setup.local import Files
from bazarr_scribe_adapter.setup.model import SetupError
from bazarr_scribe_adapter.storage.budget import Limits

if TYPE_CHECKING:
    from bazarr_scribe_adapter.setup.terminal import Terminal


def url(ui: Terminal, label: str) -> str:
    while True:
        raw = ui.ask(label, private=True)
        try:
            parsed = httpx.URL(raw)
            if (
                parsed.scheme in ("http", "https")
                and parsed.host
                and not parsed.userinfo
                and not parsed.query
                and not parsed.fragment
                and not any(c in raw for c in "?#\\")
                and raw.isprintable()
                and not any(c.isspace() for c in raw)
                and not parsed.path.rstrip("/").lower().endswith("/api")
            ):
                if parsed.scheme == "http":
                    ui.say(
                        "HTTP sends data in clear text. Only continue on a trusted network.",
                        "yellow",
                    )
                return str(parsed).rstrip("/")
        except httpx.InvalidURL:
            pass
        ui.say(
            "Use an http(s) base URL, including any prefix. Omit credentials, /api, query and fragment.",
            "yellow",
        )


def credential(
    ui: Terminal, files: Files, label: str, suffix: str | None = None, *, optional: bool = False
) -> tuple[Path | None, str]:
    ui.say(
        "Paste a key or enter the absolute path of a mounted key file."
        + (" Leave empty only if authentication is disabled." if optional else "")
    )
    while True:
        value = ui.ask(label, private=True)
        if value.startswith("/"):
            path = Path(value)
            return path, files.read_key(path)
        if optional and not value:
            return None, ""
        if value and value.isascii() and value.isprintable() and " " not in value:
            return files.stage_key(suffix, value) if suffix else None, value
        ui.say("Enter a nonempty key without spaces, or an absolute file path.", "yellow")


def open_files(ui: Terminal) -> Files:
    ui.heading(1, "Adapter · private files")
    ui.say(
        "Use the service account and its mounted paths. An existing TOML is a starting point. "
        + "Changes go to a new file beside it with .new appended."
    )
    default = os.environ.get("SCRIBE_CONFIG", "")
    if default and Path(default).is_absolute():
        ui.say("Press Enter to use the current SCRIBE_CONFIG.")
    elif STATE_DIR.is_absolute() and STATE_DIR.is_dir() and not default:
        ui.say("Press Enter for scribe.toml in the state directory, or choose another path.")
        default = str(STATE_DIR / "scribe.toml")
    while True:
        path = Path(ui.ask("Absolute TOML path (existing or new)", default, private=True))
        if path.is_absolute():
            break
        ui.say("Choose an absolute path in a private, persistent directory.", "yellow")
    files = Files.open(path)
    if files.path != files.destination:
        ui.say(
            f"Loaded {len(files.original.instances)} Bazarr connections. Existing aliases and connections will be kept.",
            "green",
        )
    if not STATE_DIR.is_dir() or not os.access(STATE_DIR, os.W_OK | os.X_OK):
        ui.note(
            "State storage is missing or not writable. Mount a writable, persistent SCRIBE_STATE_DIR before starting the service."
        )
    else:
        ui.say("State directory is writable.", "green")
    return files


def _scribe(ui: Terminal, files: Files) -> Path | None:
    config = files.original
    if config.accounts:
        keys = {files.read_key(account.key_file) for account in config.accounts}
        if len(keys) != len(config.accounts):
            raise SetupError("Duplicate ElevenLabs keys. Use one key per distinct quota.")
        ui.say(
            f"Keeping {len(keys)} accounts with readable keys. Subscription balances were not queried."
        )
        return None
    existing = config.key_file or KEY_PATH
    if existing.is_file() and ui.yes("Use the existing ElevenLabs key file?", default=True):
        _ = files.read_key(existing)
        return config.key_file
    ui.say(
        "ElevenLabs transcribes audio. Use a speech-to-text key. A pasted key will get a separate private file."
    )
    path, _ = credential(ui, files, "ElevenLabs key", "elevenlabs")
    return path


def adapter(ui: Terminal, files: Files) -> tuple[Settings, tuple[str, ...]]:
    config = files.original
    key_file = _scribe(ui, files)
    ui.heading(2, "What should the worker do?")
    ui.say(
        "All modes scan the entire Wanted backlog on every connected Bazarr. Manual permits still work."
    )
    ui.say(
        "  dry-run     Preview actions only. Start here.\n"
        + "  translate   Request translations of existing subtitles. Charges may apply.\n"
        + "  automatic   Also allow paid audio transcription after a waiting period."
    )
    mode = ui.choose("Mode", ("dry-run", "translate", "automatic"), config.mode)
    interval = ui.number("Seconds between scans", config.interval_seconds, 10)
    grace, limits = config.grace_seconds, config.limits
    if mode == "automatic":
        ui.say(
            "Let ordinary searches run first. Limits cover audio duration across all instances, not money or translation costs."
        )
        grace = ui.number("Wait before fallback (seconds)", grace, 0)
        limits = Limits(
            ui.number(
                "Maximum seconds per file (up to 10800)",
                limits.max_seconds if limits else None,
                maximum=10800,
            ),
            ui.number("Maximum seconds per UTC day", limits.daily_seconds if limits else None),
            ui.number("Maximum seconds per UTC month", limits.monthly_seconds if limits else None),
        )
    languages, captions = config.languages, config.captions
    if "SCRIBE_LANGUAGES" in os.environ:
        ui.say("Using SCRIBE_LANGUAGES from the service environment. It overrides TOML.")
        try:
            sources = parse_languages(os.environ["SCRIBE_LANGUAGES"])
        except ValueError:
            raise SetupError("Correct SCRIBE_LANGUAGES before running setup.") from None
    else:
        ui.say(
            "Which audio languages may be transcribed? Pair each Whisper code with a Scribe code. "
            + "For Turkish only, enter tr:tur. Changing pairs changes permit and cache matching."
        )
        while True:
            current = languages or DEFAULT_LANGUAGES
            value = ui.ask("Source pairs", current)
            try:
                sources = parse_languages(value)
                if sources != parse_languages(current):
                    languages = ",".join(f"{key}:{code}" for key, code in sources.items())
                break
            except ValueError:
                ui.say("Use distinct pairs such as tr:tur,en:eng.", "yellow")
    ui.say("Enabled audio codes · " + ", ".join(sources))
    if mode == "automatic":
        ui.say("Each enabled source may incur charges across every connected library.", "yellow")
    if "SCRIBE_CAPTIONS" in os.environ:
        try:
            flag = parse_captions(os.environ["SCRIBE_CAPTIONS"])
        except ValueError:
            raise SetupError("Set SCRIBE_CAPTIONS to true or false before running setup.") from None
        ui.say(f"Using SCRIBE_CAPTIONS from the environment ({flag}). It overrides TOML.")
    else:
        flag = ui.yes("Include sound events in captions?", default=bool(captions))
        if flag != bool(captions):
            captions = flag
    return replace(
        config,
        key_file=key_file,
        mode=mode,
        languages=languages,
        captions=captions,
        limits=limits,
        interval_seconds=interval,
        grace_seconds=grace,
    ), tuple(sources)


def instance(ui: Terminal, files: Files, others: list[Instance]) -> tuple[Instance, str]:
    number = len(others) + 1
    ui.say(f"Bazarr {number}", "bold cyan")
    if number <= len(files.original.instances):
        item = files.original.instances[number - 1]
        ui.say(f"Keeping the saved connection for {item.name}.")
        key = files.read_key(item.key_file)
    else:
        while True:
            name = ui.ask("Stable, non-private log alias", f"bazarr-{number}")
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name) and all(
                existing.name != name for existing in others
            ):
                break
            ui.say(
                "Choose a unique alias using up to 48 letters, digits, underscores or dashes.",
                "yellow",
            )
        address = url(ui, "Bazarr base URL reachable from the adapter")
        while any(other.url == address for other in others):
            ui.say("That URL is already in use. Enter a different Bazarr URL.", "yellow")
            address = url(ui, "Bazarr base URL reachable from the adapter")
        ui.say(
            "Find your Bazarr API key under Settings > General > Security. Pasted keys get separate private files."
        )
        path, key = credential(ui, files, "Bazarr key", f"bazarr-{number}")
        if path is None:
            raise SetupError("A Bazarr key is required.")
        item = Instance(name, address, path)
    ui.say(
        "Limit which missing ordinary profile languages the worker handles. This does not edit profiles."
    )
    while True:
        raw = ui.ask("Target codes (e.g. en,da) or all", ",".join(item.targets) or "all").lower()
        targets = () if raw == "all" else tuple(code.strip() for code in raw.split(","))
        if all(re.fullmatch("[a-z]{2,3}", code) for code in targets):
            item = replace(item, targets=tuple(dict.fromkeys(targets)))
            break
        ui.say("Use comma-separated two or three letter codes, or all.", "yellow")
    ui.say(
        "Translate from subtitles in which audio languages? By default only enabled transcription "
        + "languages are used. Choose all to translate across the whole library."
    )
    scope = item.sources
    current = scope if isinstance(scope, str) else ",".join(scope) or "enabled"
    while True:
        raw = ui.ask("Source codes (e.g. tr), enabled or all", current).lower()
        if raw in ("all", "enabled"):
            return replace(item, sources="all" if raw == "all" else ()), key
        sources = tuple(code.strip() for code in raw.split(","))
        if "all" not in sources and all(re.fullmatch("[a-z]{2,3}", code) for code in sources):
            return replace(item, sources=tuple(dict.fromkeys(sources))), key
        ui.say("Use comma-separated two or three letter codes, enabled or all.", "yellow")

"""Stage a new adapter configuration without replacing any existing files."""

import os
from dataclasses import dataclass, field
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

import httpx
import tomli_w

from bazarr_scribe_adapter.scribe import pool
from bazarr_scribe_adapter.settings import (
    DEFAULT_LANGUAGES,
    KEY_PATH,
    MAX_TRANSLATIONS,
    Settings,
    parse_languages,
    parse_settings,
)
from bazarr_scribe_adapter.setup.model import Change, SetupError

if TYPE_CHECKING:
    from pathlib import Path

    from bazarr_scribe_adapter.settings import Instance


def render(config: Settings) -> str:
    data: dict[str, object] = {
        "mode": config.mode,
        "interval_seconds": config.interval_seconds,
        "grace_seconds": config.grace_seconds,
    }
    if config.key_file:
        data["key_file"] = str(config.key_file)
    if config.languages:
        data["languages"] = config.languages
    if config.captions is not None:
        data["captions"] = config.captions
    if limits := config.limits:
        data["budget"] = {
            "max_seconds": limits.max_seconds,
            "daily_seconds": limits.daily_seconds,
            "monthly_seconds": limits.monthly_seconds,
        }
    if config.instances:
        data["bazarr"] = [
            {
                "name": item.name,
                "url": item.url,
                "key_file": str(item.key_file),
                **({"targets": item.targets} if item.targets else {}),
                **({"sources": item.sources} if item.sources else {}),
                **(
                    {"max_translations": item.max_translations}
                    if item.max_translations != MAX_TRANSLATIONS
                    else {}
                ),
                **({"lingarr_url": item.lingarr_url} if item.lingarr_url else {}),
            }
            for item in config.instances
        ]
    if config.accounts:
        data["account"] = [
            {
                "name": account.name,
                "key_file": str(account.key_file),
                "credits_per_hour": account.credits_per_hour,
                "reserve_credits": account.reserve_credits,
            }
            for account in config.accounts
        ]
    text = tomli_w.dumps(data)
    if parse_settings(text) != config:
        raise SetupError("Could not round-trip the proposed configuration.")
    return text


def _sources(item: Instance) -> str:
    scope = item.sources
    if isinstance(scope, str):
        return "All audio languages"
    return ", ".join(scope) or "Enabled transcription languages"


def _changes(old: Settings, new: Settings) -> list[Change]:
    changes: list[Change] = []

    def add(
        setting: str, current: object, proposed: object, reason: str, private: bool = False
    ) -> None:
        if current != proposed:
            changes.append(Change(setting, str(current), str(proposed), reason, private))

    add(
        "Worker",
        old.mode if old.instances else "Off",
        new.mode,
        "Scan the entire Wanted backlog. "
        + {
            "dry-run": "Only log possible actions.",
            "translate": "Queue translations of indexed subtitles. Charges may apply.",
            "automatic": "Queue translations and paid transcription after the grace period.",
        }[new.mode],
    )
    add(
        "Scan interval (seconds)",
        old.interval_seconds,
        new.interval_seconds,
        "Time between scans across all instances.",
    )
    add(
        "Grace period (seconds)",
        old.grace_seconds,
        new.grace_seconds,
        "Give regular providers time before looking for transcription candidates.",
    )
    if limits := new.limits:
        previous_limits = old.limits
        for label, before, after in (
            ("file", previous_limits.max_seconds if previous_limits else None, limits.max_seconds),
            (
                "UTC day",
                previous_limits.daily_seconds if previous_limits else None,
                limits.daily_seconds,
            ),
            (
                "UTC month",
                previous_limits.monthly_seconds if previous_limits else None,
                limits.monthly_seconds,
            ),
        ):
            add(
                f"Audio seconds per {label}",
                before or "Unset",
                after,
                "Cap automatic paid audio across all Bazarr instances.",
            )
    add(
        "ElevenLabs key file",
        old.key_file or KEY_PATH,
        new.key_file or KEY_PATH,
        "Read the speech-to-text key from this file.",
        True,
    )
    add(
        "Source languages",
        ", ".join(
            f"{key}:{value}"
            for key, value in parse_languages(old.languages or DEFAULT_LANGUAGES).items()
        ),
        ", ".join(
            f"{key}:{value}"
            for key, value in parse_languages(new.languages or DEFAULT_LANGUAGES).items()
        ),
        "Restrict transcription and permit matching to these language pairs.",
    )
    add(
        "Caption sound events",
        old.captions or False,
        new.captions or False,
        "Changes subtitle style and selects a separate permit and cache identity.",
    )
    existing = {item.name: item for item in old.instances}
    for number, item in enumerate(new.instances, 1):
        label = f"Bazarr {number}"
        previous = existing.get(item.name)
        if not previous:
            add(
                f"{label} alias",
                "",
                item.name,
                "Identify jobs and log entries. Keep this stable.",
            )
            add(f"{label} URL", "", item.url, "Send its API key and read Wanted here.", True)
            add(f"{label} key file", "", item.key_file, "Read this key on each scan.", True)
        add(
            f"{label} targets",
            (", ".join(previous.targets) or "All") if previous else "",
            ", ".join(item.targets) or "All",
            "Filter missing ordinary profile languages for this worker.",
        )
        add(
            f"{label} translation sources",
            _sources(previous) if previous else "",
            _sources(item),
            "Translate only from subtitles in these audio languages.",
        )
        add(
            f"{label} Lingarr URL",
            (previous.lingarr_url or "") if previous else "",
            item.lingarr_url or "",
            "Read Lingarr here instead of at the address Bazarr uses."
            if item.lingarr_url
            else "Read Lingarr at the address Bazarr uses.",
            True,
        )
    return changes


def _new_path(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise SetupError(
            "A destination already exists. Choose a new filename. Nothing is overwritten."
        )
    if not path.parent.is_dir() or not os.access(path.parent, os.W_OK | os.X_OK):
        raise SetupError("Choose an existing, writable private directory for new files.")


def _publish(path: Path, text: str) -> None:
    # A same-directory hard link publishes a complete 0600 file only if absent.
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as staged:
        _ = staged.write(text)
        staged.flush()
        os.fsync(staged.fileno())
        try:
            os.link(staged.name, path)
        except OSError:
            raise SetupError(
                "Could not publish the file. Check that the destination is unused and "
                + "the directory allows hard links."
            ) from None
    if path.read_text(encoding="utf-8") != text:
        raise SetupError("File verification failed. Check the new files before continuing.")


@dataclass(repr=False)
class Files:
    path: Path
    original: Settings
    destination: Path
    existing: dict[Path, str] = field(default_factory=dict)
    pending: dict[Path, tuple[str, str]] = field(default_factory=dict)
    output: str | None = None

    @classmethod
    def open(cls, path: Path) -> Files:
        if not path.exists():
            _new_path(path)
            return cls(path, Settings(), path)
        try:
            if not path.is_file():
                raise SetupError("Select a regular TOML file.")
            original = parse_settings(path.read_text(encoding="utf-8"))
        except ValueError, httpx.InvalidURL, OSError:
            raise SetupError("Cannot load this TOML. Check its permissions and settings.") from None
        return cls(path, original, path.with_name(path.name + ".new"))

    def read_key(self, path: Path) -> str:
        try:
            if not path.is_file():
                raise SetupError("Key file missing. Check its path inside the service.")
            key = pool.read_key(path)
        except pool.PoolUnavailable:
            raise SetupError("Cannot read the key. Use a single plain-text API key.") from None
        if self.existing.setdefault(path, key) != key:
            raise SetupError("A key file changed during setup. Run setup again.")
        return key

    def stage_key(self, suffix: str, value: str) -> Path:
        stem = f"{self.destination.name}.{suffix}"
        path = self.destination.with_name(f"{stem}.key")
        number = 1
        while path.exists() or path.is_symlink():
            number += 1
            path = self.destination.with_name(f"{stem}.{number}.key")
        _new_path(path)
        self.pending[path] = (suffix, value)
        return path

    def prepare(self, config: Settings) -> tuple[Change, ...]:
        if config == self.original:
            return ()
        self.output = render(config)
        self.check()
        return (
            Change(
                "Adapter TOML",
                "",
                str(self.destination),
                "Create a private file. Point SCRIBE_CONFIG here to activate it.",
                True,
            ),
            *(
                Change(
                    f"New {role} key file",
                    "",
                    str(path),
                    "Store the entered key separately with mode 0600.",
                    True,
                )
                for path, (role, _) in self.pending.items()
            ),
            *_changes(self.original, config),
        )

    def check(self) -> None:
        if (
            self.path != self.destination
            and parse_settings(self.path.read_text(encoding="utf-8")) != self.original
        ):
            raise SetupError("The original configuration changed. Review it again.")
        if self.output is not None:
            _new_path(self.destination)
        for path in self.pending:
            _new_path(path)
        for path, key in self.existing.items():
            if pool.read_key(path) != key:
                raise SetupError("A key file changed during review. Run setup again.")

    def apply(self) -> None:
        self.check()
        if self.output is None:
            return
        for path, (_, key) in self.pending.items():
            _publish(path, key + "\n")
        _publish(self.destination, self.output)

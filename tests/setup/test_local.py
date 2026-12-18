"""Private configuration storage and compatibility with manual adapter operation."""

import getpass
import io
import subprocess
import sys
import warnings
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.console import Console

from bazarr_scribe_adapter import cli, settings
from bazarr_scribe_adapter.profiles import Profile
from bazarr_scribe_adapter.scribe.pool import Account
from bazarr_scribe_adapter.settings import Instance, Settings, parse_settings
from bazarr_scribe_adapter.setup.local import Files, render
from bazarr_scribe_adapter.setup.model import SetupError
from bazarr_scribe_adapter.setup.terminal import Terminal
from bazarr_scribe_adapter.setup.wizard import run


def test_recheck_file_and_key_before_any_local_change(tmp_path: Path) -> None:
    key = tmp_path / "existing"
    _ = key.write_text("before")
    config = Settings(accounts=(Account("studio", key, 100, 25),))
    original = tmp_path / "existing.toml"
    _ = original.write_text("# preserve this\n" + render(config))
    files = Files.open(original)
    assert files.original == config
    assert files.read_key(key) == "before"
    new = files.stage_key("bazarr-1", "secret")
    updated = replace(config, instances=(Instance("one", "https://bazarr", new),))
    _ = files.prepare(updated)
    _ = key.write_text("after")
    with pytest.raises(SetupError, match="changed"):
        _ = files.read_key(key)
    with pytest.raises(SetupError, match="changed"):
        files.apply()
    _ = key.write_text("before")
    _ = original.write_text(render(replace(config, interval_seconds=60)))
    with pytest.raises(SetupError, match="changed"):
        files.apply()
    assert not files.destination.exists() and not new.exists()


@pytest.mark.parametrize("collision", ["key", "toml", "symlink"])
def test_will_not_clobber_files_appearing_after_review(tmp_path: Path, collision: str) -> None:
    path = tmp_path / "settings.toml"
    files = Files.open(path)
    key = files.stage_key("elevenlabs", "secret")
    _ = files.prepare(Settings(key_file=key))
    if collision == "symlink":
        path.symlink_to(tmp_path / "absent")
    elif collision == "key":
        _ = key.write_text("existing")
    else:
        _ = path.write_text("existing")
    with pytest.raises(SetupError, match="already exists"):
        files.apply()
    assert len(list(tmp_path.iterdir())) == 1
    assert not (tmp_path / "absent").exists()
    if collision != "symlink":
        assert next(tmp_path.iterdir()).read_text() == "existing"


@pytest.mark.parametrize(
    "value",
    [
        'key_file = "relative"',
        'key_file = "/key"\nlanguages = "tr:tur,TR:tur"',
        'key_file = "/key"\ncaptions = "false"',
        'key_file = "/key"\n[[account]]\nname="studio"\nkey_file="/another"\ncredits_per_hour=1',
    ],
)
def test_invalid_toml_extensions(value: str) -> None:
    with pytest.raises(ValueError):
        _ = parse_settings(value)


def test_manual_cli_uses_custom_profile_and_preserves_legacy_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "manual.toml"
    config = Settings(key_file=tmp_path / "key", languages="fr:fra", captions=True)
    _ = path.write_text(render(config))
    monkeypatch.delenv("SCRIBE_LANGUAGES", raising=False)
    monkeypatch.delenv("SCRIBE_CAPTIONS", raising=False)
    monkeypatch.setattr(sys, "argv", ["adapter", "--arm", "/movie", "120"])
    try:
        with patch.object(cli, "arm") as arm:
            monkeypatch.setenv("SCRIBE_CONFIG", str(path))
            settings.load_settings.cache_clear()
            cli.main()
            arm.assert_called_once_with("/movie", 120.0, Profile("fr", "fra", True))
            monkeypatch.delenv("SCRIBE_CONFIG")
            settings.load_settings.cache_clear()
            cli.main()
            arm.assert_called_with("/movie", 120.0, Profile("tr", "tur"))
            monkeypatch.setenv("SCRIBE_CONFIG", str(tmp_path / "missing.toml"))
            monkeypatch.setenv("SCRIBE_LANGUAGES", "da:dan")
            monkeypatch.setenv("SCRIBE_CAPTIONS", "true")
            settings.load_settings.cache_clear()
            cli.main()
            arm.assert_called_with("/movie", 120.0, Profile("da", "dan", True))
    finally:
        settings.load_settings.cache_clear()


def test_refuse_visible_fallback_and_piped_answers() -> None:
    def unsafe_prompt(_: str) -> str:
        warnings.warn("would echo", getpass.GetPassWarning, stacklevel=1)
        raise AssertionError("prompt failed to stop")

    screen = io.StringIO()
    with patch.object(getpass, "getpass", unsafe_prompt):
        assert run(Terminal(console=Console(file=screen))) == 1
    assert "Cannot disable echo" in screen.getvalue()
    result = subprocess.run(
        [sys.executable, "-m", "bazarr_scribe_adapter.setup", "--report"],
        input="private\nAPPLY\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and not result.stdout
    assert "interactive terminal" in result.stderr and "APPLY" not in result.stderr


def test_render_keeps_translation_limits_and_lingarr_address() -> None:
    instance = Instance("tv", "http://bazarr", Path("/keys/tv"))
    tuned = replace(instance, max_translations=5, lingarr_url="http://lingarr.local:9876")
    for item in (instance, tuned):
        config = Settings(instances=(item,), mode="translate")
        assert parse_settings(render(config)) == config
    assert "max_translations" not in render(Settings(instances=(instance,)))

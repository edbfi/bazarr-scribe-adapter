"""Drive the whole prompt sequence against stateful HTTP fixtures."""

import io
import json
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import parse_qs

import httpx
import pytest
from rich.console import Console

from bazarr_scribe_adapter import settings
from bazarr_scribe_adapter.profiles import configured_languages, default_captions
from bazarr_scribe_adapter.setup import local, questions
from bazarr_scribe_adapter.setup.terminal import Terminal
from bazarr_scribe_adapter.setup.wizard import run

if TYPE_CHECKING:
    from collections.abc import Iterator


_LINGARR_DEFAULTS = {
    "auth_enabled": "true",
    "automation_enabled": "true",
    "use_batch_translation": "false",
    "max_batch_size": "0",
}
_LINGARR_APPLIED = {
    "auth_enabled": "true",
    "automation_enabled": "false",
    "use_batch_translation": "true",
    "max_batch_size": "100",
}


class Services:
    def __init__(self) -> None:
        self.providers: dict[str, dict[str, dict[str, object]]] = {}
        self.lingarrs: dict[str, dict[str, str]] = {}
        self.writes: list[str] = []
        self.failure: int | None = None
        self.drift: bool = False
        self.sample: bool = False
        self.health: int = 200
        self.unconfirmed: bool = False

    def request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "callback.private":
            assert "X-API-KEY" not in request.headers
            assert path in ("/prefix/status", "/prefix/healthz")
            if path.endswith("/healthz"):
                return httpx.Response(self.health)
            return httpx.Response(200, json={"version": "ElevenLabs Scribe v3 adapter"})
        assert request.headers["X-API-KEY"] == "private-key-" + host[0:2]
        assert path.startswith("/prefix/api/")
        if host.startswith("l"):
            return self.lingarr(host, request)
        assert host.startswith("b")
        if host == "b9.private":
            return httpx.Response(401)
        if self.failure:
            return httpx.Response(
                self.failure, text="private details", headers={"Location": "https://wrong.private"}
            )
        if self.sample and path.endswith("/movies/wanted"):
            return httpx.Response(200, json={"data": [{"radarrId": 123}], "total": 1})
        if self.sample and path.endswith("/movies"):
            assert request.url.params["radarrid[]"] == "123"
            return httpx.Response(200, json={"data": [{"radarrId": 123, "path": "/private-media"}]})
        if path.endswith("/wanted"):
            assert request.method == "GET"
            return httpx.Response(200, json={"data": [], "total": 0})
        if path.endswith("/profiles"):
            assert request.method == "GET"
            return httpx.Response(
                200,
                json=[
                    {
                        "items": [
                            {
                                "language": language,
                                "forced": "False",
                                "hi": "False",
                                "audio_exclude": "False",
                            }
                            for language in ("tr", "en", "da")
                        ]
                    }
                ],
            )
        assert path.endswith("/system/settings")
        data = self.providers.setdefault(
            host,
            {
                "general": {"enabled_providers": ["first"], "use_whisper_fallback": True},
                "whisperai": {"endpoint": "https://old.private", "pass_video_name": False},
                "translator": {
                    "translator_type": "google_translate",
                    "lingarr_url": "",
                    "lingarr_token": "private-old",
                },
            },
        )
        if request.method == "GET":
            if self.drift:
                data["general"]["enabled_providers"] = ["other"]
            return httpx.Response(200, json=data)
        assert request.method == "POST"
        self.writes.append(host)
        if self.unconfirmed:
            raise httpx.ReadTimeout("private-error")
        for field, values in parse_qs(request.content.decode(), keep_blank_values=True).items():
            _, section, key = field.split("-")
            if key == "enabled_providers":
                data[section][key] = values
            elif values[0] in ("true", "false"):
                data[section][key] = values[0] == "true"
            else:
                data[section][key] = values[0]
        return httpx.Response(204)

    def lingarr(self, host: str, request: httpx.Request) -> httpx.Response:
        # Lingarr 1.5.0 seeds batching off with size 0. Automation is on in these fixtures.
        settings = self.lingarrs.setdefault(host, dict(_LINGARR_DEFAULTS))
        path = request.url.path
        if path.endswith("/Setting/multiple/get"):
            assert json.loads(request.content) == list(_LINGARR_DEFAULTS)
            return httpx.Response(200, json=settings)
        if path.endswith("/TranslationService"):
            return httpx.Response(200, json=[{"provider": "localai", "id": 2}])
        if path.endswith("/Plugin/localai/status"):
            assert request.url.params["serviceId"] == "2"
            return httpx.Response(
                200, json={"provider": "localai", "configured": True, "missingFields": []}
            )
        assert path.endswith("/Setting/multiple/set") and request.method == "POST"
        self.writes.append(host)
        body = cast("dict[str, str]", json.loads(request.content))
        assert set(body) <= set(_LINGARR_DEFAULTS) - {"auth_enabled"}
        settings.update(body)
        return httpx.Response(200)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for key in ("SCRIBE_CONFIG", "SCRIBE_LANGUAGES", "SCRIBE_CAPTIONS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(questions, "STATE_DIR", tmp_path)
    monkeypatch.setattr(questions, "KEY_PATH", tmp_path / "missing-key")
    settings.load_settings.cache_clear()
    yield tmp_path / 'private-"adapter".toml'
    settings.load_settings.cache_clear()


def start(path: Path) -> list[str]:
    return [str(path), "private-scribe-key", "", "", "tr:tur", "y"]


def connection(
    index: int, lingarr: int, *, reuse: bool = False, sources: tuple[str, ...] = ("",)
) -> list[str]:
    return [
        f"alias-{index}",
        f"https://b{index}.private/prefix/",
        f"private-key-b{index}",
        "en,da",
        *sources,
        "y",
        "https://callback.private/prefix",
        "y",
        "y",
        *([str(lingarr) if reuse else "0"] if index > 1 else []),
        *(
            []
            if reuse
            else [f"https://l{lingarr}.private/prefix", f"private-key-l{lingarr}", "y", "y"]
        ),
        "y",
    ]


def drive(
    services: Services,
    answers: list[str],
    *,
    expected: int = 0,
    preview: bool = False,
    drift: bool = False,
    reveal: bool = False,
) -> Terminal:
    remaining = deque(answers)
    screen = io.StringIO()

    def respond(label: str, private: bool) -> str:
        if label.startswith("Type APPLY"):
            assert not preview and not services.writes
            assert "Current" in screen.getvalue() and "Proposed" in screen.getvalue()
            services.drift = drift
        assert remaining, label
        answer = remaining.popleft()
        if "private" in answer:
            assert private
        return answer

    ui = Terminal(respond, Console(file=screen, width=88, color_system=None))
    result = run(ui, check_only=preview, transport=httpx.MockTransport(services.request))
    assert result == expected, screen.getvalue()
    assert not remaining
    report = ui.summary.json()
    for value in (".private", "private-", "private details", "alias-", "tr:tur"):
        assert value not in report
    if not reveal:
        for value in (".private", "private-", "private details"):
            assert value not in screen.getvalue()
    return ui


def test_multiple_instances_and_shared_translator(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    services = Services()
    answers = (
        start(home)
        + connection(1, 1)
        + ["y"]
        + connection(2, 2, sources=("ALL",))
        + ["y"]
        + connection(3, 1, reuse=True, sources=("tr,all", "tr, ar,tr"))
        + ["n", "n", "APPLY"]
    )
    ui = drive(services, answers)
    assert ui.summary.status == "verified"
    assert services.writes == ["l1.private", "l2.private", "b1.private", "b2.private", "b3.private"]
    assert len(ui.summary.verified) == 6
    assert services.lingarrs == {"l1.private": _LINGARR_APPLIED, "l2.private": _LINGARR_APPLIED}
    assert "batch translation is off" not in ui.summary.json()
    for number, translator in ((1, 1), (2, 2), (3, 1)):
        remote = services.providers[f"b{number}.private"]
        assert remote["general"]["enabled_providers"] == ["first", "whisperai"]
        assert remote["translator"]["lingarr_token"] == f"private-key-l{translator}"
        assert remote["translator"]["lingarr_url"] == f"https://l{translator}.private/prefix"
    assert all((file.stat().st_mode & 0o777) == 0o600 for file in home.parent.iterdir())
    assert "private-key-" not in home.read_text()
    assert "private-scribe-key" not in home.read_text()
    monkeypatch.setenv("SCRIBE_CONFIG", str(home))
    config = settings.load_settings()
    assert len(config.instances) == 3 and config.mode == "dry-run"
    assert config.key_file and config.key_file.read_text().strip() == "private-scribe-key"
    assert configured_languages() == ("tr",) and default_captions()
    monkeypatch.setenv("SCRIBE_LANGUAGES", "fr:fra")
    monkeypatch.setenv("SCRIBE_CAPTIONS", "false")
    assert configured_languages() == ("fr",) and not default_captions()
    for number, instance in enumerate(config.instances, 1):
        assert instance.key_file.read_text().strip() == f"private-key-b{number}"
        assert instance.targets == ("en", "da")
        assert instance.lingarr_url is None
    assert [instance.sources for instance in config.instances] == [(), "all", ("tr", "ar")]


@pytest.mark.parametrize("confirmation", ["", "yes", "apply", "preview"])
def test_only_explicit_apply_writes(home: Path, confirmation: str) -> None:
    services = Services()
    preview = confirmation == "preview"
    answers = start(home) + connection(1, 1) + ["n", "y"] + ([] if preview else [confirmation])
    ui = drive(services, answers, preview=preview, reveal=True)
    assert ui.summary.status == ("preview" if preview else "cancelled")
    assert not services.writes and not list(home.parent.iterdir())


@pytest.mark.parametrize("code", [301, 401, 403, 500])
def test_bad_connection_stops_without_leaking(home: Path, code: int) -> None:
    services = Services()
    services.failure = code
    ui = drive(services, start(home) + connection(1, 1)[:5] + ["n"], expected=1)
    assert ui.summary.status == "stopped" and str(code) in ui.summary.json()
    assert not services.writes and not list(home.parent.iterdir())


def test_drift_aborts_every_write(home: Path) -> None:
    services = Services()
    ui = drive(
        services, start(home) + connection(1, 1) + ["n", "n", "APPLY"], expected=1, drift=True
    )
    assert ui.summary.status == "stopped"
    assert not services.writes and not list(home.parent.iterdir())


def test_lost_reply_names_completed_steps_without_retry(home: Path) -> None:
    services = Services()
    services.unconfirmed = True
    ui = drive(services, start(home) + connection(1, 1) + ["n", "n", "APPLY"], expected=1)
    assert home.is_file() and services.writes == ["l1.private", "b1.private"]
    assert ui.summary.status == "unconfirmed"
    assert ui.summary.verified == ["Adapter", "Lingarr 1"]


def test_existing_config_repeat_and_new_paid_budget(home: Path) -> None:
    services = Services()
    _ = drive(services, start(home) + connection(1, 1) + ["n", "n", "APPLY"])
    original = home.read_bytes()
    services.writes.clear()
    repeated = [
        "",
        "",
        "y",
        "https://callback.private/prefix",
        "y",
        "y",
        "https://l1.private/prefix",
        "private-key-l1",
        "y",
        "n",
        "n",
    ]
    ui = drive(services, [str(home), "y", "", "", "", "", *repeated])
    assert not any(ui.summary.reviewed.values()) and not services.writes
    _ = drive(
        services,
        [
            str(home),
            "y",
            "automatic",
            "",
            "0",
            "12000",
            "300",
            "600",
            "900",
            "",
            "",
            *repeated,
            "APPLY",
        ],
    )
    assert home.read_bytes() == original and not services.writes
    updated = settings.parse_settings(Path(str(home) + ".new").read_text())
    assert updated.mode == "automatic" and updated.grace_seconds == 0
    assert updated.limits and updated.limits.max_seconds == 300


def test_rerun_with_one_lingarr_url_drops_the_adapter_override(home: Path) -> None:
    services = Services()
    _ = drive(services, start(home) + connection(1, 1) + ["n", "n", "APPLY"])
    config = settings.parse_settings(home.read_text())
    stale = replace(config.instances[0], lingarr_url="https://old.private")
    _ = home.write_text(local.render(replace(config, instances=(stale,))))
    services.writes.clear()
    repeated = [
        "",
        "",
        "y",
        "https://callback.private/prefix",
        "y",
        "y",
        "https://l1.private/prefix",
        "private-key-l1",
        "y",
        "n",
        "n",
        "APPLY",
    ]
    ui = drive(services, [str(home), "y", "", "", "", "", *repeated])
    assert "Lingarr URL" in ui.summary.json()
    updated = settings.parse_settings(Path(str(home) + ".new").read_text())
    assert updated.instances[0].lingarr_url is None


def test_retry_replaces_the_failed_pair_only(home: Path) -> None:
    services = Services()
    answers = (
        start(home)
        + connection(1, 1)
        + ["y"]
        + connection(9, 2)[:5]
        + ["y"]
        + connection(2, 1, reuse=True)
        + ["n", "n", "APPLY"]
    )
    ui = drive(services, answers)
    assert ui.summary.status == "verified" and services.writes == [
        "l1.private",
        "b1.private",
        "b2.private",
    ]
    assert all("b9" not in file.read_text() for file in home.parent.iterdir())


def test_mounted_keys_and_translate_only_keep_whisper_and_schedule(home: Path) -> None:
    services = Services()
    services.sample = True
    paths: list[str] = []
    for value in ("private-scribe-key", "private-key-b1", "private-key-l1"):
        path = home.parent / value
        _ = path.write_text(value)
        paths.append(str(path))
    answers = [
        str(home),
        paths[0],
        "translate",
        "",
        "",
        "",
        "tv",
        "https://b1.private/prefix",
        paths[1],
        "",
        "",
        "",
        "y",
        "https://l1.private/prefix",
        paths[2],
        "n",
        "n",
        "n",
        "https://other.private",
        "n",
        "n",
        "APPLY",
    ]
    ui = drive(services, answers)
    assert services.writes == ["b1.private"]
    assert "sampled movie" in ui.summary.json()
    assert "alternate route" in ui.summary.json()
    assert "batch translation is off" in ui.summary.json()
    assert services.lingarrs == {"l1.private": _LINGARR_DEFAULTS}
    data = services.providers["b1.private"]
    assert data["whisperai"]["pass_video_name"] is False
    assert data["translator"]["lingarr_url"] == "https://other.private"
    assert len(list(home.parent.iterdir())) == 4
    saved = settings.parse_settings(home.read_text())
    assert saved.key_file == Path(paths[0])
    # The adapter keeps reading Lingarr at the address setup reached.
    assert saved.instances[0].lingarr_url == "https://l1.private/prefix"


def test_running_adapter_not_ready(home: Path) -> None:
    services = Services()
    services.health = 503
    ui = drive(services, start(home) + connection(1, 1)[:8] + ["n"], expected=1)
    assert "not ready" in ui.summary.json()
    assert not list(home.parent.iterdir()) and not services.writes


def test_reprompt_duplicate_alias_and_reject_url_credentials(home: Path) -> None:
    services = Services()
    answers = (
        start(home)
        + connection(1, 1)
        + [
            "y",
            "alias-1",
            "alias-2",
            "https://user:private-password@b2.private/prefix",
            "https://b2.private/prefix?key=private-value",
            "https://b2.private/prefix/api",
            "https://b1.private/prefix",
        ]
    )
    ui = drive(services, answers + connection(2, 1, reuse=True)[1:] + ["n", "n", "APPLY"])
    assert ui.summary.status == "verified"
    assert [i.name for i in settings.parse_settings(home.read_text()).instances] == [
        "alias-1",
        "alias-2",
    ]

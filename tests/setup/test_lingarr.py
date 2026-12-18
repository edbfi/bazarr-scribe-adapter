"""Settings, translation services and plugin status for Lingarr 1.5.0."""

import json
from dataclasses import dataclass, field
from typing import cast

import httpx
import pytest

from bazarr_scribe_adapter.setup import lingarr
from bazarr_scribe_adapter.setup.model import SetupError

_URL = "https://private.example/prefix/api/"
_SERVICE = {"id": 3, "provider": "LocalAI", "name": "private name", "position": 0}
_SETTINGS: dict[str, object] = {
    "auth_enabled": "true",
    "automation_enabled": "true",
    "use_batch_translation": "true",
    "max_batch_size": "100",
}
_STATUS: dict[str, object] = {
    "provider": "localai",
    "configured": True,
    "missingFields": [],
}


@dataclass
class _Server:
    settings: dict[str, object] = field(default_factory=lambda: dict(_SETTINGS))
    services: list[dict[str, object]] = field(default_factory=lambda: [dict(_SERVICE)])
    status: dict[str, object] = field(default_factory=lambda: dict(_STATUS))
    writes: list[dict[str, str]] = field(default_factory=list)
    ignore_update: bool = False

    @property
    def updates(self) -> int:
        return len(self.writes)

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url=_URL,
            headers={"X-Api-Key": "private-key"},
            transport=httpx.MockTransport(self.reply),
        )

    def reply(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Api-Key"] == "private-key"
        method, path = request.method, request.url.path
        if (method, path) == ("POST", "/prefix/api/Setting/multiple/get"):
            assert json.loads(request.content) == list(_SETTINGS)
            return httpx.Response(200, json=self.settings)
        if (method, path) == ("GET", "/prefix/api/TranslationService"):
            return httpx.Response(200, json=self.services)
        if (method, path) in (
            ("GET", "/prefix/api/Plugin/google/status"),
            ("GET", "/prefix/api/Plugin/ray/status"),
        ):
            return httpx.Response(200, json={**_STATUS, "provider": path.split("/")[-2]})
        if (method, path) == ("GET", "/prefix/api/Plugin/LocalAI/status"):
            service_id = request.url.params["serviceId"]
            assert service_id in {"3", "7"}
            if service_id == "7":
                return httpx.Response(
                    200, json={**_STATUS, "missingFields": ["private"], "configured": False}
                )
            return httpx.Response(200, json=self.status)
        assert (method, path) == ("POST", "/prefix/api/Setting/multiple/set")
        body = cast("dict[str, str]", json.loads(request.content))
        assert body and set(body) <= set(_SETTINGS) - {"auth_enabled"}
        assert all(type(value) is str for value in body.values())
        self.writes.append(body)
        if not self.ignore_update:
            self.settings.update(body)
        return httpx.Response(200)


def test_checks_each_service_by_id_without_reading_secrets_or_scheduling_work() -> None:
    server = _Server()
    server.services.append({**_SERVICE, "id": 7, "position": 1})
    server.settings["auth_enabled"] = "false"
    with server.client() as client:
        plan = lingarr.plan(client)
        assert (plan.auth_enabled, plan.automation_enabled, plan.service_count) == (False, True, 2)
        assert not plan.changes
        assert any("service 2" in message for message in plan.warnings)
        assert any("authentication" in message for message in plan.warnings)
        assert any("duplicate" in message for message in plan.warnings)
        assert "private" not in repr((plan, plan.warnings))
        plan.apply(client)
        assert server.updates == 0


def test_disable_after_review_and_no_second_write() -> None:
    server = _Server()
    with server.client() as client:
        plan = lingarr.plan(client).without_automation()
        (change,) = plan.changes
        assert "automation_enabled" in change.setting
        assert (change.current, change.proposed) == ("true", "false")
        assert "all libraries" in change.reason
        assert server.updates == 0
        plan.apply(client)
        assert server.settings["automation_enabled"] == "false"
        next_plan = lingarr.plan(client).without_automation()
        assert not next_plan.changes
        next_plan.apply(client)
        assert server.writes == [{"automation_enabled": "false"}]


def test_rechecks_target_and_settings_before_writing_and_verifies_afterward() -> None:
    server = _Server()
    with server.client() as client:
        plan = lingarr.plan(client).without_automation()
        client.base_url = "https://other.example/api/"
        with pytest.raises(SetupError, match="changed"):
            plan.apply(client)
        client.base_url = _URL
        server.settings["auth_enabled"] = "false"
        with pytest.raises(SetupError, match="changed"):
            plan.apply(client)
        assert server.updates == 0
        server.settings["auth_enabled"] = "true"
        server.ignore_update = True
        with pytest.raises(SetupError, match="verification"):
            plan.apply(client)
        assert server.updates == 1


def test_enable_batching_after_review_then_verify_once() -> None:
    server = _Server(
        settings={**_SETTINGS, "use_batch_translation": "false", "max_batch_size": "0"}
    )
    with server.client() as client:
        plan = lingarr.plan(client)
        assert (plan.batch_translation, plan.max_batch_size, plan.batching_ready) == (
            False,
            0,
            False,
        )
        assert any("32 minutes" in message for message in plan.warnings)
        plan = plan.with_batching()
        assert not any("batch" in message.lower() for message in plan.warnings)
        batching, size = plan.changes
        assert "use_batch_translation" in batching.setting
        assert (batching.current, batching.proposed) == ("false", "true")
        assert "max_batch_size" in size.setting
        assert (size.current, size.proposed) == ("0", "100")
        assert "private" not in repr((plan, plan.warnings, [c.reason for c in plan.changes]))
        assert server.updates == 0
        plan.apply(client)
        assert server.writes == [{"use_batch_translation": "true", "max_batch_size": "100"}]


def test_automation_and_batching_share_one_verified_write() -> None:
    server = _Server(settings={**_SETTINGS, "use_batch_translation": "false"})
    with server.client() as client:
        plan = lingarr.plan(client).without_automation().with_batching()
        assert [change.proposed for change in plan.changes] == ["false", "true"]
        plan.apply(client)
        assert server.writes == [{"automation_enabled": "false", "use_batch_translation": "true"}]
        assert server.settings == {
            **_SETTINGS,
            "automation_enabled": "false",
            "use_batch_translation": "true",
        }


@pytest.mark.parametrize(
    ("enabled", "size", "proposed", "warning"),
    [
        ("false", "150", {"use_batch_translation": "true"}, "32 minutes"),
        # Lingarr stores its environment value verbatim and batches only for "true".
        ("False", "150", {"use_batch_translation": "true"}, "32 minutes"),
        ("true", "0", {"max_batch_size": "100"}, "whole subtitle"),
        ("true", "-1", {"max_batch_size": "100"}, "0 or less"),
        ("true", "10", {"max_batch_size": "100"}, "below 50"),
        ("true", "500", {"max_batch_size": "100"}, "above 200"),
        # Lingarr reads unparsable or overflowing sizes as 10,000.
        ("true", "1.5", {"max_batch_size": "100"}, "above 200"),
        ("true", "\uff11\uff10\uff10", {"max_batch_size": "100"}, "above 200"),
        ("true", "2147483648", {"max_batch_size": "100"}, "above 200"),
        ("true", "50", {}, None),
        ("true", "200", {}, None),
        ("true", " +0150\n\0", {}, None),
    ],
)
def test_batching_keeps_a_suitable_size_and_replaces_others(
    enabled: str, size: str, proposed: dict[str, str], warning: str | None
) -> None:
    server = _Server(
        settings={**_SETTINGS, "use_batch_translation": enabled, "max_batch_size": size}
    )
    with server.client() as client:
        declined = lingarr.plan(client)
        assert declined.batching_ready is (not proposed)
        assert not declined.changes
        batch_warnings = [message for message in declined.warnings if "batch" in message.lower()]
        if warning is None:
            assert not batch_warnings
        else:
            (message,) = batch_warnings
            assert warning in message
        accepted = declined.with_batching()
        assert not any("batch" in message.lower() for message in accepted.warnings)
        accepted.apply(client)
        assert server.writes == ([proposed] if proposed else [])
        assert lingarr.plan(client).batching_ready


def test_batching_follows_the_services_that_support_it() -> None:
    google: dict[str, object] = {**_SERVICE, "id": 4, "provider": "google"}
    server = _Server(settings={**_SETTINGS, "use_batch_translation": "false"}, services=[google])
    with server.client() as client:
        # The setting cannot affect a cascade without batch-capable services.
        plan = lingarr.plan(client)
        assert (plan.batch_support, plan.batching_ready) == ("none", True)
        assert not any("batch" in message.lower() for message in plan.warnings)
        assert not plan.with_batching().changes
        # A batch-capable service missing settings cannot take over from Google.
        server.services.insert(0, {**_SERVICE, "id": 7})
        assert lingarr.plan(client).batch_support == "none"
        server.services.insert(0, dict(_SERVICE))
        plan = lingarr.plan(client)
        assert (plan.batch_support, plan.batching_ready) == ("some", False)
        assert not any("does not fall back" in message for message in plan.warnings)
        plan = plan.with_batching()
        assert any("does not fall back" in message for message in plan.warnings)
        plan.apply(client)
        assert server.writes == [{"use_batch_translation": "true"}]
        # A plugin may batch with its own recommended size. Warn only while batching is off.
        server.services = [{**_SERVICE, "id": 5, "provider": "ray"}]
        server.settings.update(use_batch_translation="false", max_batch_size="0")
        plan = lingarr.plan(client)
        assert (plan.batch_support, plan.batching_ready) == ("plugin", True)
        assert any("plugin" in message for message in plan.warnings)
        assert not plan.with_batching().changes
        server.settings["use_batch_translation"] = "true"
        assert not any("batch" in m.lower() for m in lingarr.plan(client).warnings)
        # A plugin beside a line-only service changes the cascade only if it batches.
        server.services.append({**_SERVICE, "id": 4, "provider": "google"})
        assert any("If a plugin service batches" in m for m in lingarr.plan(client).warnings)
        # Beside a known batch service, the plugin cannot make batching optional advice,
        # and Lingarr still skips services that cannot batch.
        server.services.append(dict(_SERVICE))
        assert any("does not fall back" in m for m in lingarr.plan(client).warnings)
        server.settings["use_batch_translation"] = "false"
        assert any("so localai translate" in m for m in lingarr.plan(client).warnings)


def test_batching_rechecks_before_writing_and_verifies_afterward() -> None:
    server = _Server(settings={**_SETTINGS, "max_batch_size": "0"})
    with server.client() as client:
        plan = lingarr.plan(client).with_batching()
        server.settings["max_batch_size"] = "120"
        with pytest.raises(SetupError, match="changed"):
            plan.apply(client)
        # Same effective values, different stored text.
        server.settings["max_batch_size"] = "-0"
        with pytest.raises(SetupError, match="changed"):
            plan.apply(client)
        server.settings.update(max_batch_size="0", use_batch_translation="True")
        raw = lingarr.plan(client).with_batching()
        assert raw.changes[0].current == "'True' (read as false)"
        server.settings["use_batch_translation"] = "false"
        with pytest.raises(SetupError, match="changed"):
            raw.apply(client)
        server.settings["max_batch_size"] = "0"
        server.settings["use_batch_translation"] = "false"
        with pytest.raises(SetupError, match="changed"):
            plan.apply(client)
        assert server.updates == 0
        server.settings["use_batch_translation"] = "true"
        server.ignore_update = True
        with pytest.raises(SetupError, match="verification") as error:
            plan.apply(client)
        assert "private" not in str(error.value)
        assert server.writes == [{"max_batch_size": "100"}]


@pytest.mark.parametrize(
    "server",
    [
        _Server(settings={**_SETTINGS, "automation_enabled": True}),
        _Server(settings={"automation_enabled": "false"}),
        _Server(settings={**_SETTINGS, "use_batch_translation": False}),
        _Server(settings={key: _SETTINGS[key] for key in _SETTINGS if key != "max_batch_size"}),
        _Server(settings={**_SETTINGS, "max_batch_size": 100}),
        _Server(services=[]),
        _Server(services=[{**_SERVICE, "provider": "../private"}]),
        _Server(services=[{**_SERVICE, "id": True}]),
        _Server(services=[dict(_SERVICE), dict(_SERVICE)]),
        _Server(status={**_STATUS, "provider": "other-private"}),
        _Server(status={**_STATUS, "configured": 1}),
        _Server(status={**_STATUS, "missingFields": ["private"]}),
        _Server(status={**_STATUS, "missingFields": ["private"], "configured": False}),
    ],
)
def test_incomplete_or_inconsistent_configuration_fails_closed(server: _Server) -> None:
    with server.client() as client, pytest.raises(SetupError) as error:
        _ = lingarr.plan(client).without_automation()
    assert "private" not in str(error.value)
    assert server.updates == 0


@pytest.mark.parametrize("code", [200, 401, 403])
def test_proxy_and_authentication_failures_keep_private_values_out_of_errors(code: int) -> None:
    def reply(_: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text="private response")

    with (
        httpx.Client(base_url=_URL, transport=httpx.MockTransport(reply)) as client,
        pytest.raises(SetupError) as error,
    ):
        _ = lingarr.plan(client)
    assert "private" not in str(error.value)

"""Contracts from Lingarr 1.4.1 and 1.5.0's Setting, TranslationService and Plugin controllers."""

import json
from dataclasses import dataclass, field

import httpx
import pytest

from bazarr_scribe_adapter.setup import lingarr
from bazarr_scribe_adapter.setup.model import SetupError

_URL = "https://private.example/prefix/api/"
_SERVICE = {"id": 3, "provider": "private-provider", "name": "private name", "position": 0}
_STATUS: dict[str, object] = {
    "provider": "private-provider",
    "configured": True,
    "missingFields": [],
}


@dataclass
class _Server:
    settings: dict[str, object] = field(
        default_factory=lambda: {"automation_enabled": "true", "auth_enabled": "true"}
    )
    services: list[dict[str, object]] = field(default_factory=lambda: [dict(_SERVICE)])
    status: dict[str, object] = field(default_factory=lambda: dict(_STATUS))
    updates: int = 0
    ignore_update: bool = False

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
            assert json.loads(request.content) == [
                "auth_enabled",
                "automation_enabled",
                "service_type",
            ]
            return httpx.Response(200, json=self.settings)
        if (method, path) == ("GET", "/prefix/api/TranslationService"):
            assert "service_type" not in self.settings
            return httpx.Response(200, json=self.services)
        if (method, path) == ("GET", "/prefix/api/Plugin/private-provider/status"):
            if "service_type" in self.settings:
                assert not request.url.params
            else:
                assert request.url.params["serviceId"] in {"3", "7"}
            if request.url.params.get("serviceId") == "7":
                return httpx.Response(
                    200, json={**_STATUS, "missingFields": ["private"], "configured": False}
                )
            return httpx.Response(200, json=self.status)
        assert (method, path) == ("POST", "/prefix/api/Setting/multiple/set")
        assert json.loads(request.content) == {"automation_enabled": "false"}
        self.updates += 1
        if not self.ignore_update:
            self.settings["automation_enabled"] = "false"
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


@pytest.mark.parametrize("legacy", [None, "private-provider", '["private-provider"]'])
def test_disable_after_review_and_no_second_write(legacy: str | None) -> None:
    server = _Server()
    if legacy:
        server.settings["service_type"] = legacy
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
        assert server.updates == 1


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


@pytest.mark.parametrize(
    "server",
    [
        _Server(settings={"automation_enabled": True, "auth_enabled": "true"}),
        _Server(settings={"automation_enabled": "false"}),
        _Server(
            settings={
                "automation_enabled": "false",
                "auth_enabled": "true",
                "service_type": "[private",
            }
        ),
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

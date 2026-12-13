"""Inspect Lingarr's translation services without submitting subtitle content."""

import json
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, TypeGuard, cast

from bazarr_scribe_adapter.automation.models import is_row
from bazarr_scribe_adapter.setup.model import Change, SetupError

if TYPE_CHECKING:
    import httpx

    from bazarr_scribe_adapter.automation.models import Row


@dataclass(frozen=True, repr=False)
class _Service:
    provider: str
    service_id: int | None
    configured: bool


@dataclass(frozen=True)
class Plan:
    auth_enabled: bool
    automation_enabled: bool
    _url: httpx.URL = field(repr=False)
    _services: tuple[_Service, ...] = field(repr=False)
    _disable_automation: bool = False

    @property
    def service_count(self) -> int:
        return len(self._services)

    @property
    def warnings(self) -> tuple[str, ...]:
        warnings: list[str] = []
        if not self.auth_enabled:
            warnings.append("Lingarr authentication is disabled. Its API cannot verify a key.")
        if self.automation_enabled and not self._disable_automation:
            warnings.append("Lingarr's schedule may duplicate translations requested by Bazarr.")
        for index, service in enumerate(self._services, start=1):
            if not service.configured:
                warnings.append(
                    f"Translation service {index} is missing required settings. "
                    + "Check Lingarr's Settings > Services in priority order."
                )
        return tuple(warnings)

    def without_automation(self) -> Plan:
        return replace(self, _disable_automation=self.automation_enabled)

    @property
    def changes(self) -> tuple[Change, ...]:
        if not self._disable_automation:
            return ()
        return (
            Change(
                "Scheduled translation (automation_enabled)",
                "true",
                "false",
                "Avoid duplicate translations. Stops Lingarr's scheduled translations across "
                + "all libraries. Existing translation requests and Bazarr submissions continue.",
            ),
        )

    def check(self, client: httpx.Client) -> None:
        if client.base_url != self._url or plan(client) != replace(self, _disable_automation=False):
            raise SetupError("Lingarr changed since inspection. Review a new plan before applying.")

    def apply(self, client: httpx.Client) -> None:
        self.check(client)
        if not self.changes:
            return
        response = client.post(
            "Setting/multiple/set", json={"automation_enabled": "false"}, follow_redirects=False
        )
        _ = response.raise_for_status()
        # The controller returns Ok() with no body despite the boolean OpenAPI schema.
        if response.status_code != 200 or response.content.strip() not in (b"", b"true"):
            raise SetupError(
                "Lingarr did not confirm the update. Check its schedule before retrying."
            )
        if plan(client) != replace(self, automation_enabled=False, _disable_automation=False):
            raise SetupError("Lingarr verification failed. Recheck its schedule and services.")


def _array(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _read(response: httpx.Response) -> object:
    if response.status_code == 401:
        raise SetupError("Lingarr requires authentication. Check the API key.")
    if response.status_code == 403:
        raise SetupError("Lingarr denied access. Complete onboarding and check API permissions.")
    _ = response.raise_for_status()
    if response.status_code != 200:
        raise SetupError("Unexpected Lingarr API status. Check the URL and version.")
    try:
        return cast("object", response.json())
    except ValueError, RecursionError:
        raise SetupError("Expected Lingarr JSON. Check the URL, base path and proxy.") from None


def _providers(client: httpx.Client, settings: Row) -> list[tuple[object, int | None]]:
    # Lingarr 1.4 stores a string or JSON array. Migration 26 in 1.5 removes the
    # key and introduces per-service IDs, including multiple copies of a provider.
    if "service_type" in settings:
        raw = settings["service_type"]
        if not isinstance(raw, str):
            raise SetupError("Invalid Lingarr service_type. Check Settings > Services.")
        if not raw.lstrip().startswith("["):
            return [(raw, None)]
        try:
            providers = cast("object", json.loads(raw))
        except ValueError, RecursionError:
            providers = None
        if not _array(providers):
            raise SetupError("Invalid Lingarr service_type. Check Settings > Services.")
        return [(provider, None) for provider in providers]

    services = _read(client.get("TranslationService", follow_redirects=False))
    if not _array(services):
        raise SetupError("Expected a Lingarr service list. Check the version and URL.")
    result: list[tuple[object, int | None]] = []
    ids: set[int] = set()
    for service in services:
        if not is_row(service):
            raise SetupError("Invalid Lingarr translation service.")
        service_id = service.get("id")
        if type(service_id) is not int or service_id < 1 or service_id in ids:
            raise SetupError("Invalid or repeated Lingarr translation service ID.")
        ids.add(service_id)
        result.append((service.get("provider"), service_id))
    return result


def _status(client: httpx.Client, provider: object, service_id: int | None) -> _Service:
    if not isinstance(provider, str) or not re.fullmatch(
        r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*", provider
    ):
        raise SetupError("Invalid Lingarr provider ID. Check Settings > Services.")
    params = {"serviceId": service_id} if service_id is not None else {}
    status = _read(client.get(f"Plugin/{provider}/status", params=params, follow_redirects=False))
    if is_row(status):
        name = status.get("provider")
        configured = status.get("configured")
        missing = status.get("missingFields")
        if (
            isinstance(name, str)
            and name.lower() == provider.lower()
            and _array(missing)
            and isinstance(configured, bool)
            and configured == (not missing)
        ):
            return _Service(provider, service_id, configured)
    raise SetupError("Unexpected Lingarr provider status. Check the version and service settings.")


def plan(client: httpx.Client) -> Plan:
    """Read only the fields Bazarr needs. Lingarr's library filters do not gate /translate/content."""
    settings = _read(
        client.post(
            "Setting/multiple/get",
            json=["auth_enabled", "automation_enabled", "service_type"],
            follow_redirects=False,
        )
    )
    if not is_row(settings) or any(
        settings.get(key) not in ("true", "false") for key in ("auth_enabled", "automation_enabled")
    ):
        raise SetupError(
            "Invalid Lingarr authentication or scheduling settings. Check the version."
        )
    services = tuple(_status(client, *item) for item in _providers(client, settings))
    if not any(service.configured for service in services):
        raise SetupError(
            "No Lingarr service has all required settings. Configure one in Settings > Services."
        )
    return Plan(
        settings["auth_enabled"] == "true",
        settings["automation_enabled"] == "true",
        client.base_url,
        services,
    )

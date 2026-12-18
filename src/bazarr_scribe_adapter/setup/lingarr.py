"""Inspect Lingarr's translation services without submitting subtitle content."""

import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, TypeGuard, cast

from bazarr_scribe_adapter.automation.models import is_row
from bazarr_scribe_adapter.setup.model import Change, SetupError

if TYPE_CHECKING:
    import httpx


@dataclass(frozen=True, repr=False)
class _Service:
    provider: str
    service_id: int
    configured: bool


# Lingarr 1.5.0 sends every subtitle line as its own model request unless batching is on.
# A batch size of 0 sends the whole subtitle in one request. Below this range, long episodes
# stay close to Bazarr's timeout. Above it, one request risks Lingarr's per-request timeout
# and the model's output limit. A size the operator chose inside the range is kept.
_BATCH_SIZES = range(50, 201)
_BATCH_SIZE = 100
_FLAGS = ("auth_enabled", "automation_enabled")
# Lingarr 1.5.0 built-in providers with and without IBatchTranslationService. Batch mode
# uses only the former. Other providers are plugins, which may support batches or not.
_BATCH_PROVIDERS = frozenset(("anthropic", "gemini", "localai", "mistral", "openai", "xai"))
_LINE_PROVIDERS = frozenset(
    ("bing", "deepl", "deepseek", "google", "libretranslate", "microsoft", "yandex")
)


@dataclass(frozen=True)
class Plan:
    auth_enabled: bool
    automation_enabled: bool
    batch_translation: bool
    max_batch_size: int
    _url: httpx.URL = field(repr=False)
    _services: tuple[_Service, ...] = field(repr=False)
    # The stored text, so drift between values with the same effective size is still caught.
    _raw_batch_size: str = field(repr=False, default="")
    _raw_batch_translation: str = field(repr=False, default="")
    _disable_automation: bool = False
    _enable_batching: bool = False

    @property
    def service_count(self) -> int:
        return len(self._services)

    @property
    def _usable(self) -> list[str]:
        # Services missing settings cannot translate either way.
        return [s.provider.lower() for s in self._services if s.configured]

    @property
    def batch_support(self) -> Literal["none", "some", "all", "plugin"]:
        usable = self._usable
        if any(p not in _BATCH_PROVIDERS and p not in _LINE_PROVIDERS for p in usable):
            return "plugin"
        capable = sum(p in _BATCH_PROVIDERS for p in usable)
        return "none" if not capable else "all" if capable == len(usable) else "some"

    @property
    def batching_ready(self) -> bool:
        # Without a batch-capable service the setting has no effect. Plugins may
        # recommend other sizes, so setup proposes nothing for them.
        return self.batch_support in ("none", "plugin") or (
            self.batch_translation and self.max_batch_size in _BATCH_SIZES
        )

    @property
    def proposed_batch_size(self) -> int:
        return self.max_batch_size if self.max_batch_size in _BATCH_SIZES else _BATCH_SIZE

    @property
    def warnings(self) -> tuple[str, ...]:
        warnings: list[str] = []
        if not self.auth_enabled:
            warnings.append("Lingarr authentication is disabled. Its API cannot verify a key.")
        if self.automation_enabled and not self._disable_automation:
            warnings.append("Lingarr's schedule may duplicate translations requested by Bazarr.")
        if not self._enable_batching and not self.batching_ready:
            warnings.extend(self._batching_warnings())
        usable = self._usable
        known = ", ".join(sorted({p for p in usable if p in _BATCH_PROVIDERS}))
        if self.batch_support == "plugin" and not self.batch_translation:
            warnings.append(
                f"Lingarr batch translation is off, so {known} translate one line per request. "
                + "Turn it on in Lingarr's translation settings, and in USE_BATCH_TRANSLATION if "
                + "set, unless your plugin needs it off. Batch mode skips services that "
                + "cannot batch."
                if known
                else "Lingarr batch translation is off. If your plugin service supports batches, "
                + "turn it on so long subtitles finish within Bazarr's Lingarr timeout."
            )
        if (
            self.batch_support in ("some", "plugin")
            and any(p not in _BATCH_PROVIDERS for p in usable)
            and len(usable) > 1
            and (self.batch_translation or self._enable_batching)
        ):
            # Without a known batch provider, only a batching plugin changes the cascade.
            warnings.append(
                "Batch translation uses only batch-capable services. If they all fail, "
                + "Lingarr does not fall back to the others."
                if known
                else "If a plugin service batches, batch translation uses only batch-capable "
                + "services and Lingarr does not fall back to the others."
            )
        for index, service in enumerate(self._services, start=1):
            if not service.configured:
                warnings.append(
                    f"Translation service {index} is missing required settings. "
                    + "Check Lingarr's Settings > Services in priority order."
                )
        return tuple(warnings)

    def _batching_warnings(self) -> tuple[str, ...]:
        if not self.batch_translation:
            return (
                "Lingarr batch translation is off. One model request per subtitle line makes "
                + "long subtitles exceed Bazarr's Lingarr timeout (32 minutes by default).",
            )
        if self.max_batch_size <= 0:
            return (
                "Lingarr's batch size is 0 or less, so a whole subtitle goes in one model request. "
                + "Long subtitles can exceed Lingarr's request timeout or the model's output limit.",
            )
        if self.max_batch_size < _BATCH_SIZES.start:
            return (
                f"Lingarr's batch size is below {_BATCH_SIZES.start}. "
                + "Long subtitles can still exceed Bazarr's Lingarr timeout.",
            )
        if self.max_batch_size >= _BATCH_SIZES.stop:
            return (
                f"Lingarr's batch size is above {_BATCH_SIZES.stop - 1}. One model request can "
                + "exceed Lingarr's request timeout or the model's output limit.",
            )
        return ()

    def without_automation(self) -> Plan:
        return replace(self, _disable_automation=self.automation_enabled)

    def with_batching(self) -> Plan:
        return replace(self, _enable_batching=not self.batching_ready)

    def _proposals(self) -> tuple[tuple[str, Change], ...]:
        proposals: list[tuple[str, Change]] = []
        if self._disable_automation:
            proposals.append(
                (
                    "automation_enabled",
                    Change(
                        "Scheduled translation (automation_enabled)",
                        "true",
                        "false",
                        "Avoid duplicate translations. Stops Lingarr's scheduled translations "
                        + "across all libraries. Existing translation requests and Bazarr "
                        + "submissions continue.",
                    ),
                )
            )
        if self._enable_batching and not self.batch_translation:
            proposals.append(
                (
                    "use_batch_translation",
                    Change(
                        "Batch translation (use_batch_translation)",
                        self._shown_batch_translation,
                        "true",
                        "Send many subtitle lines per model request so long subtitles finish "
                        + "within Bazarr's timeout. Applies to every Lingarr translation by "
                        + "services that support batches, such as LocalAI and OpenAI. If "
                        + "Lingarr's environment sets USE_BATCH_TRANSLATION, update it too. "
                        + "Lingarr restores it on restart.",
                    ),
                )
            )
        if self._enable_batching and self.max_batch_size != self.proposed_batch_size:
            proposals.append(
                (
                    "max_batch_size",
                    Change(
                        "Batch size (max_batch_size)",
                        self._shown_batch_size,
                        str(self.proposed_batch_size),
                        f"Send at most {self.proposed_batch_size} lines per request. Small batches "
                        + "stay slow. Large ones, or 0 for a whole subtitle, can exceed Lingarr's "
                        + "request timeout or the model's output limit.",
                    ),
                )
            )
        return tuple(proposals)

    @property
    def _shown_batch_translation(self) -> str:
        raw = self._raw_batch_translation
        return raw if raw == "false" else f"{raw!a} (read as false)"

    @property
    def _shown_batch_size(self) -> str:
        if self._raw_batch_size == str(self.max_batch_size):
            return self._raw_batch_size
        return f"{self._raw_batch_size!a} (read as {self.max_batch_size})"

    @property
    def changes(self) -> tuple[Change, ...]:
        return tuple(change for _, change in self._proposals())

    def _inspected(self) -> Plan:
        return replace(self, _disable_automation=False, _enable_batching=False)

    def check(self, client: httpx.Client) -> None:
        if client.base_url != self._url or plan(client) != self._inspected():
            raise SetupError("Lingarr changed since inspection. Review a new plan before applying.")

    def apply(self, client: httpx.Client) -> None:
        self.check(client)
        updates = {key: change.proposed for key, change in self._proposals()}
        if not updates:
            return
        # Lingarr saves every key in one transaction or rejects the whole request.
        response = client.post("Setting/multiple/set", json=updates, follow_redirects=False)
        _ = response.raise_for_status()
        # The controller returns Ok() with no body despite the boolean OpenAPI schema.
        if response.status_code != 200 or response.content.strip() not in (b"", b"true"):
            raise SetupError(
                "Lingarr did not confirm the update. Check its schedule and batch translation "
                + "before retrying."
            )
        resized = "max_batch_size" in updates
        expected = replace(
            self._inspected(),
            automation_enabled=self.automation_enabled and not self._disable_automation,
            batch_translation=self.batch_translation or self._enable_batching,
            max_batch_size=self.proposed_batch_size if resized else self.max_batch_size,
            _raw_batch_size=str(self.proposed_batch_size) if resized else self._raw_batch_size,
            _raw_batch_translation=(
                "true" if "use_batch_translation" in updates else self._raw_batch_translation
            ),
        )
        if plan(client) != expected:
            raise SetupError(
                "Lingarr verification failed. Recheck its schedule, batch translation and services."
            )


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


def _providers(client: httpx.Client) -> list[tuple[object, int]]:
    services = _read(client.get("TranslationService", follow_redirects=False))
    if not _array(services):
        raise SetupError("Expected a Lingarr service list. Check the version and URL.")
    result: list[tuple[object, int]] = []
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


def _status(client: httpx.Client, provider: object, service_id: int) -> _Service:
    if not isinstance(provider, str) or not re.fullmatch(
        r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*", provider
    ):
        raise SetupError("Invalid Lingarr provider ID. Check Settings > Services.")
    status = _read(
        client.get(
            f"Plugin/{provider}/status", params={"serviceId": service_id}, follow_redirects=False
        )
    )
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


def _batch_size(value: str) -> int:
    # Lingarr stores settings as strings and reads this one with int.TryParse, which allows
    # surrounding whitespace and a sign. Anything else falls back to 10,000 lines.
    match = re.fullmatch(r"[\t-\r ]*([+-]?)0*([0-9]{1,10})[\t-\r ]*", value.rstrip("\0"))
    size = int(match[1] + match[2]) if match else None
    return size if size is not None and -(2**31) <= size < 2**31 else 10000


def plan(client: httpx.Client) -> Plan:
    """Read only the fields Bazarr needs. Lingarr's library filters do not gate /translate/content."""
    settings = _read(
        client.post(
            "Setting/multiple/get",
            json=[*_FLAGS, "use_batch_translation", "max_batch_size"],
            follow_redirects=False,
        )
    )
    # Lingarr copies USE_BATCH_TRANSLATION verbatim from its environment and batches
    # only for the exact value "true".
    if not is_row(settings) or any(settings.get(key) not in ("true", "false") for key in _FLAGS):
        raise SetupError(
            "Invalid Lingarr authentication, scheduling or batch settings. Check the version."
        )
    batching = settings.get("use_batch_translation")
    batch_size = settings.get("max_batch_size")
    if not isinstance(batching, str) or not isinstance(batch_size, str):
        raise SetupError("Invalid Lingarr batch settings. Check the version.")
    services = tuple(_status(client, *item) for item in _providers(client))
    if not any(service.configured for service in services):
        raise SetupError(
            "No Lingarr service has all required settings. Configure one in Settings > Services."
        )
    return Plan(
        settings["auth_enabled"] == "true",
        settings["automation_enabled"] == "true",
        batching == "true",
        _batch_size(batch_size),
        client.base_url,
        services,
        batch_size,
        batching,
    )

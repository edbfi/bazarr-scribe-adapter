"""Plan narrow edits through Bazarr's own settings form, with read-back checks."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from bazarr_scribe_adapter.automation.models import is_row, rows
from bazarr_scribe_adapter.setup.model import Change, SetupError

if TYPE_CHECKING:
    import httpx

    from bazarr_scribe_adapter.automation.models import Row

_SETTINGS = "system/settings"
_PROVIDERS = "general.enabled_providers"
_ENDPOINT = "whisperai.endpoint"
_PASS_NAME = "whisperai.pass_video_name"
_FALLBACK = "general.use_whisper_fallback"
_TRANSLATOR = "translator.translator_type"
_LINGARR = "translator.lingarr_url"
_TOKEN = "translator.lingarr_token"
type _Value = str | bool | tuple[str, ...]


def _get(client: httpx.Client, path: str) -> object:
    response = client.get(path)
    _ = response.raise_for_status()
    try:
        if response.status_code == 200:
            return cast("object", response.json())
    except ValueError, RecursionError:
        pass
    raise SetupError("Expected Bazarr JSON. Check the base URL and reverse proxy.")


def _settings(client: httpx.Client) -> Row:
    data = _get(client, _SETTINGS)
    if not is_row(data) or not is_row(data.get("general")):
        raise SetupError("Could not recognize Bazarr settings. Check the version and URL.")
    return data


def _providers(data: Row) -> tuple[str, ...]:
    general = data.get("general")
    value = general.get("enabled_providers") if is_row(general) else None
    if not isinstance(value, list):
        raise SetupError("Could not read Bazarr providers.")
    providers: list[str] = []
    for item in cast("list[object]", value):  # Validate the untyped JSON array below.
        # Reject values Bazarr's form parser would interpret as an empty provider list.
        if not isinstance(item, str) or item in ("", "None", "null", "undefined"):
            raise SetupError("Check the enabled provider list in Bazarr before continuing.")
        providers.append(item)
    return tuple(providers)


def _value(data: Row, name: str) -> _Value:
    if name == _PROVIDERS:
        return _providers(data)
    section, key = name.split(".")
    group = data.get(section)
    value = group.get(key) if is_row(group) else None
    if name in (_PASS_NAME, _FALLBACK):
        if isinstance(value, bool):
            return value
    elif isinstance(value, str):
        return value
    raise SetupError(
        f"Bazarr returned a missing or incompatible {name} setting. Check its version."
    )


@dataclass(frozen=True, repr=False)
class Plan:
    changes: tuple[Change, ...]
    warnings: tuple[str, ...]
    _base: httpx.URL
    _before: dict[str, _Value]
    _after: dict[str, _Value]

    def _matches(self, client: httpx.Client, expected: dict[str, _Value]) -> bool:
        if client.base_url != self._base:
            raise SetupError("This plan belongs to a different Bazarr instance.")
        data = _settings(client)
        return all(_value(data, name) == value for name, value in expected.items())

    def check(self, client: httpx.Client) -> None:
        if not self._matches(client, self._before):
            raise SetupError("Bazarr settings changed after review. Run setup again.")

    def apply(self, client: httpx.Client) -> None:
        self.check(client)
        if not self.changes:
            return
        # save_settings() consumes repeated form fields for arrays and lowercase booleans.
        # Never round-trip the GET body. In particular languages-profiles is a replacement.
        form = {
            "settings-" + name.replace(".", "-"): str(value).lower()
            if isinstance(value, bool)
            else value
            for name, value in self._after.items()
            if value != self._before[name]
        }
        response = client.post(_SETTINGS, data=form)
        _ = response.raise_for_status()
        if response.status_code != 204 or not self._matches(client, self._after):
            raise SetupError(
                "Bazarr did not confirm the requested settings. Check them before retrying."
            )


def _profile_warnings(
    client: httpx.Client, sources: tuple[str, ...], targets: tuple[str, ...]
) -> list[str]:
    # Both basic and enhanced profiles expose a flat items list. These are necessary
    # conditions only. Assignments, cutoffs and actual audio still determine Wanted.
    data = _get(client, "system/languages/profiles")
    ordinary: set[str] = set()
    matching_audio: set[str] = set()
    other_audio: set[str] = set()
    try:
        for profile in rows(data):
            for item in rows(profile.get("items")):
                code = item.get("language")
                if (
                    not isinstance(code, str)
                    or item.get("forced") not in ("True", "False")
                    or item.get("hi") not in ("True", "False", "Excluded")
                    or item.get("audio_exclude") not in ("True", "False")
                    or item.get("audio_only_include", "False") not in ("True", "False")
                ):
                    raise ValueError
                if item.get("forced") == "False" and item.get("hi") in ("False", "Excluded"):
                    ordinary.add(code)
                    if item.get("audio_exclude") == "False":
                        matching_audio.add(code)
                    if item.get("audio_only_include") != "True":
                        other_audio.add(code)
    except ValueError:
        raise SetupError("Could not read Bazarr language profiles. Check its version.") from None

    if not ordinary:
        return ["Add ordinary subtitles to a Bazarr language profile and assign it to your media."]
    warnings: list[str] = []
    if sources and matching_audio.isdisjoint(sources):
        warnings.append(
            "No profile requests ordinary subtitles for a selected source with matching audio. "
            + "Allow matching audio in a profile for automatic transcription."
        )
    if set(targets) - ordinary:
        warnings.append(
            "Some translation targets are absent from ordinary profile entries. "
            + "Bazarr must list them as missing before the worker can translate."
        )
    if (set(targets) & ordinary) - other_audio:
        warnings.append(
            "Some targets require matching audio in every profile that requests them. "
            + "Allow other audio languages to translate into these targets."
        )
    return warnings


def _check_token(token: str) -> None:
    # Bazarr tries integer, boolean and null conversions even on text fields.
    try:
        changes = str(int(token)) != token
    except ValueError:
        changes = token in ("true", "false", "None", "null", "undefined")
    if changes:
        raise SetupError("Bazarr would alter this Lingarr key on save. Use a different key.")


def plan(
    client: httpx.Client,
    *,
    adapter_url: str | None,
    lingarr_url: str | None,
    lingarr_key: str = "",
    sources: tuple[str, ...] = (),
    targets: tuple[str, ...] = (),
) -> Plan:
    data = _settings(client)
    before: dict[str, _Value] = {}
    after: dict[str, _Value] = {}
    changes: list[Change] = []

    def propose(name: str, label: str, desired: _Value, reason: str) -> None:
        current = before[name] = _value(data, name)
        if name == _ENDPOINT and isinstance(current, str) and current.rstrip("/") == desired:
            # The Whisper provider already strips trailing slashes.
            desired = current
        after[name] = desired
        if current == desired:
            return
        private = name in (_ENDPOINT, _LINGARR, _TOKEN) or (
            name == _TRANSLATOR
            and current not in ("google_translate", "gemini", "openai_compatible")
        )
        if name == _TOKEN:
            _check_token(lingarr_key)
        changes.append(Change(label, str(current), str(desired), reason, private))

    if adapter_url is not None:
        providers = before[_PROVIDERS] = _providers(data)
        after[_PROVIDERS] = providers
        if "whisperai" not in providers:
            after[_PROVIDERS] = (*providers, "whisperai")
            changes.append(
                Change(
                    "WhisperAI provider",
                    "Disabled",
                    "Enabled",
                    "Offer transcription alongside your existing providers.",
                )
            )
        propose(
            _ENDPOINT,
            "WhisperAI endpoint",
            adapter_url.rstrip("/"),
            "Route Whisper audio from this entire Bazarr instance to the adapter.",
        )
        propose(
            _PASS_NAME,
            "Pass video name",
            True,
            "Send the media path so the adapter can match permits and cache entries.",
        )
        # Series and import fallback also depend on this master switch.
        propose(
            _FALLBACK,
            "Whisper fallback",
            False,
            "Stop Bazarr's own fallback from competing with controlled transcription.",
        )
    if lingarr_url is not None:
        propose(
            _TRANSLATOR,
            "Default translator",
            "lingarr",
            "Send Bazarr translations, including manual jobs, to Lingarr. Charges may apply.",
        )
        propose(
            _LINGARR,
            "Lingarr URL",
            lingarr_url.rstrip("/"),
            "Send subtitles, media titles, paths and the configured Lingarr key to this address.",
        )
        # No new key is required when authentication is disabled. Preserve a stored
        # key only for the same destination. Never forward it to a new endpoint.
        if not lingarr_key and str(before[_LINGARR]).rstrip("/") == after[_LINGARR]:
            after[_TOKEN] = before[_TOKEN] = _value(data, _TOKEN)
        else:
            propose(
                _TOKEN,
                "Lingarr API key",
                lingarr_key,
                "Set the credential Bazarr sends to this Lingarr instance."
                if lingarr_key
                else "Remove the old key so it cannot be sent to a different Lingarr.",
            )

    warnings = _profile_warnings(client, sources if adapter_url else (), targets)
    general = data.get("general")
    if (
        is_row(general)
        and general.get("use_radarr") is False
        and general.get("use_sonarr") is False
    ):
        warnings.append("Enable Sonarr or Radarr in Bazarr to keep your media library in sync.")
    translator = data.get("translator")
    if lingarr_url and is_row(translator) and translator.get("translate_fallback_enabled") is True:
        warnings.append("Bazarr translation fallback is on. Check for duplicate translation jobs.")
    return Plan(tuple(changes), tuple(warnings), client.base_url, before, after)

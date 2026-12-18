"""Inspect every connection, review one plan, then recheck and apply it in order."""

import getpass
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast

import httpx

from bazarr_scribe_adapter.automation import models
from bazarr_scribe_adapter.scribe.pool import PoolUnavailable
from bazarr_scribe_adapter.setup import bazarr, lingarr, questions
from bazarr_scribe_adapter.setup.model import SetupError

if TYPE_CHECKING:
    from bazarr_scribe_adapter.settings import Instance, Settings
    from bazarr_scribe_adapter.setup.local import Files
    from bazarr_scribe_adapter.setup.model import Change
    from bazarr_scribe_adapter.setup.terminal import Terminal


@dataclass(repr=False)
class Remote:
    label: str
    client: httpx.Client
    plan: bazarr.Plan | lingarr.Plan


@dataclass(repr=False)
class Translator:
    remote: Remote
    url: str
    key: str
    first_pair: str


def _wanted(ui: Terminal, client: httpx.Client, kind: models.Kind) -> int:
    response = client.get(f"{kind}s/wanted", params={"start": 0, "length": 1})
    _ = response.raise_for_status()
    try:
        payload = cast("object", response.json())
        if response.status_code != 200 or not models.is_row(payload):
            raise ValueError
        total = models.integer(payload.get("total"), 0)
        refs = [models.parse_ref(kind, row) for row in models.rows(payload.get("data"))]
        if len(refs) != min(1, total):
            raise ValueError
    except ValueError, RecursionError:
        raise SetupError(f"Unexpected {kind} Wanted response. Check the Bazarr version.") from None
    if refs:
        ref = refs[0]
        detail = client.get(f"{kind}s", params={f"{ref.id_field}[]": ref.id})
        _ = detail.raise_for_status()
        try:
            payload = cast("object", detail.json())
            if detail.status_code != 200 or not models.is_row(payload):
                raise ValueError
            (row,) = models.rows(payload.get("data"))
            item = models.parse_item(kind, row)
            if item.ref != ref or not item.audio:
                raise ValueError
        except ValueError, RecursionError:
            ui.note(
                f"The sampled {kind} lacks usable metadata. Check audio tags, absolute paths and subtitle indexing."
            )
        else:
            ui.say(f"Sample {kind} · worker can read audio and subtitle metadata.", "green")
    return total


@dataclass
class Session:
    ui: Terminal
    stack: ExitStack
    transport: httpx.BaseTransport | None

    def client(self, url: str, key: str) -> httpx.Client:
        return self.stack.enter_context(
            httpx.Client(
                base_url=url + "/api/",
                headers={"X-API-KEY": key} if key else {},
                timeout=httpx.Timeout(15, connect=5),
                trust_env=False,
                transport=self.transport,
            )
        )

    def translator(self, files: Files, translators: list[Translator]) -> Translator | None:
        ui = self.ui
        if not ui.yes("Connect this Bazarr to Lingarr?", default=True):
            ui.note(
                "Keeping Bazarr's current translator unchecked. It will handle any translation jobs."
            )
            return None
        first_pair = ui.summary.component
        if translators:
            for option in translators:
                ui.say(f"{option.remote.label} · first paired with {option.first_pair}")
            ui.say("Use an existing Lingarr number, or enter 0 for another instance.")
            selected = ui.number("Lingarr number", 1, 0, len(translators))
            if selected:
                return translators[selected - 1]
        label = f"Lingarr {len(translators) + 1}"
        ui.summary.component = label
        ui.say(label, "bold cyan")
        ui.say(
            "Use Lingarr's Settings > Authentication for the API key. Finish Lingarr onboarding first."
        )
        address = questions.url(ui, "Lingarr base URL reachable from setup")
        if any(other.url == address for other in translators):
            raise SetupError("That Lingarr was already added. Select its number when pairing.")
        _, key = questions.credential(ui, files, "Lingarr API key", optional=True)
        client = self.client(address, key)
        ui.say("Reading scheduler, batch translation and translation service requirements…")
        plan = lingarr.plan(client)
        ui.say(
            f"Found {plan.service_count} translation service(s). At least one has all required fields.",
            "green",
        )
        if plan.automation_enabled:
            ui.say(
                "Lingarr automation is on. A dry run cannot duplicate jobs. In translate or automatic mode, overlapping libraries could cost you twice."
            )
            if ui.yes("Stop scheduled translation across ALL libraries on this Lingarr?"):
                plan = plan.without_automation()
        if not plan.batching_ready and plan.batch_translation:
            ui.say(
                f"Lingarr batch translation is on with a batch size of {plan.max_batch_size}. Small batches can outlast Bazarr's timeout. Very large ones, or 0 for a whole subtitle, can hit Lingarr's request timeout or the model's output limit."
            )
            if ui.yes(f"Set the batch size to {plan.proposed_batch_size}?", default=True):
                plan = plan.with_batching()
        elif not plan.batching_ready:
            ui.say(
                "Lingarr batch translation sends many subtitle lines per model request. Without it, long subtitles can outlast Bazarr's timeout."
            )
            if plan.batch_support == "some":
                ui.say(
                    "Only some of your services support batches. Batch mode uses only those. If they all fail, Lingarr does not fall back to the others."
                )
            if ui.yes(
                f"Turn on batch translation with up to {plan.proposed_batch_size} lines per request?",
                default=plan.batch_support == "all",
            ):
                plan = plan.with_batching()
        for warning in plan.warnings:
            ui.note(warning)
        translator = Translator(Remote(label, client, plan), address, key, first_pair)
        translators.append(translator)
        return translator

    def gateway(self, address: str) -> None:
        ui = self.ui
        if not ui.yes(
            "Is the adapter running and reachable here at that URL? Check identity and health now"
        ):
            ui.note(
                "Adapter connection deferred. Use Bazarr's WhisperAI Test Connection after startup."
            )
            return
        with httpx.Client(
            base_url=address + "/", timeout=5, trust_env=False, transport=self.transport
        ) as client:
            response = client.get("status")
            _ = response.raise_for_status()
            try:
                body = cast("object", response.json()) if response.status_code == 200 else None
            except ValueError, RecursionError:
                body = None
            if body != {"version": "ElevenLabs Scribe v3 adapter"}:
                raise SetupError("The endpoint did not identify itself as the Scribe adapter.")
            if client.get("healthz").status_code != 200:
                raise SetupError(
                    "The adapter is not ready. Check its state volume, key files and configuration."
                )
        ui.say("Current adapter identity and readiness verified from here.", "green")

    def pair(
        self,
        files: Files,
        instances: list[Instance],
        translators: list[Translator],
        mode: str,
        sources: tuple[str, ...],
    ) -> tuple[Instance, Remote]:
        ui = self.ui
        label = f"Bazarr {len(instances) + 1}"
        ui.summary.component = label
        item, key = questions.instance(ui, files, instances)
        client = self.client(item.url, key)
        ui.say("Checking Wanted and up to one sample per media type. No files are downloaded.")
        episodes, movies = _wanted(ui, client, "episode"), _wanted(ui, client, "movie")
        ui.say(f"Wanted · Episodes {episodes}   Movies {movies}", "green")
        callback = None
        if mode == "automatic":
            ui.say("Automatic transcription needs WhisperAI to send audio to this adapter.")
        if ui.yes("Set up WhisperAI transcription?", default=mode != "translate"):
            ui.say("Keep the adapter private. Its audio endpoint has no caller authentication.")
            callback = questions.url(ui, "Adapter base URL as seen by this Bazarr")
            self.gateway(callback)
        elif mode == "automatic":
            raise SetupError("Automatic mode requires the adapter as the WhisperAI provider.")
        translator = self.translator(files, translators)
        ui.summary.component = label
        target_url = None
        if translator:
            ui.say(
                f"{label} → {translator.remote.label}. Bazarr stores and sends the Lingarr key to this address."
            )
            if ui.yes("Can Bazarr use the same Lingarr URL?", default=True):
                target_url = translator.url
            else:
                target_url = questions.url(ui, "Lingarr base URL as seen by this Bazarr")
                ui.note(
                    "This alternate route cannot be verified here. Confirm it reaches the same Lingarr before applying."
                )
            # The adapter reads Lingarr at the address setup reached when Bazarr's differs.
            override = None if target_url == translator.url else translator.url
            item = replace(item, lingarr_url=override)
        else:
            label += " · existing translator"
        ui.say("Reading provider settings and language profiles…")
        plan = bazarr.plan(
            client,
            adapter_url=callback,
            lingarr_url=target_url,
            lingarr_key=translator.key if translator else "",
            sources=sources,
            targets=item.targets,
        )
        for warning in plan.warnings:
            ui.note(warning)
        if translator:
            label += " → " + translator.remote.label
        return item, Remote(label, client, plan)

    def connect(
        self, files: Files, config: Settings, sources: tuple[str, ...]
    ) -> tuple[Settings, list[Remote]]:
        ui = self.ui
        ui.heading(3, "Connect each Bazarr and choose its translator")
        ui.say("Use the latest stable release of Bazarr and, if you use it, Lingarr.")
        ui.say(
            "Use trusted base URLs with any reverse proxy prefix, without /api. No redirects are followed."
        )
        instances: list[Instance] = []
        translators: list[Translator] = []
        remotes: list[Remote] = []
        while True:
            # A failed inspection can be retried without retaining its keys,
            # connections or warnings. Previously reviewed instances stay intact.
            candidate = replace(files, existing=files.existing.copy(), pending=files.pending.copy())
            choices = translators.copy()
            note_count = len(ui.summary.notes)
            with ExitStack() as attempt:
                try:
                    item, remote = Session(ui, attempt, self.transport).pair(
                        candidate, instances, choices, config.mode, sources
                    )
                except (SetupError, httpx.HTTPError) as exc:
                    ui.say(f"{ui.summary.component} · {_explain(exc)}", "yellow")
                    number = len(instances) + 1
                    if number <= len(config.instances):
                        ui.say(
                            "Retry reads the saved Bazarr key file again. Update it first if needed. "
                            + "For a new Bazarr URL or key path, correct the TOML and restart setup."
                        )
                        retry = f"Retry saved Bazarr {number} and choose its integrations again?"
                    else:
                        retry = f"Re-enter the connections for Bazarr {number}?"
                    if not ui.yes(retry):
                        raise
                    del ui.summary.notes[note_count:]
                    continue
                _ = self.stack.enter_context(attempt.pop_all())
            files.existing, files.pending = candidate.existing, candidate.pending
            translators = choices
            remotes.append(remote)
            instances.append(item)
            if len(instances) >= len(config.instances) and not ui.yes("Add another Bazarr?"):
                break
        return replace(config, instances=tuple(instances)), [
            t.remote for t in translators
        ] + remotes


def _finish(
    ui: Terminal, files: Files, config: Settings, remotes: list[Remote], check_only: bool
) -> None:
    report = ui.summary
    report.component = "Adapter"
    local = files.prepare(config)
    groups: dict[str, tuple[Change, ...]] = {"Adapter": local}
    groups.update((remote.label, remote.plan.changes) for remote in remotes)
    ui.heading(4, "Review · nothing has been changed")
    ui.say(
        "Pause existing jobs and automation first. Remote changes take effect immediately for every user. The new TOML takes effect when the adapter starts with it."
    )
    reveal = ui.yes(
        "Show exact private values including URLs and tokens on THIS terminal? Only on a private screen"
    )
    ui.say(f"Worker · {config.mode}   Scan interval · {config.interval_seconds} seconds", "bold")
    for number, item in enumerate(config.instances, 1):
        ui.say(f"Bazarr {number} · {item.name}" + (f"  {item.url!a}" if reveal else ""))
    if reveal:
        for remote in remotes:
            if isinstance(remote.plan, lingarr.Plan):
                ui.say(f"{remote.label} · {str(remote.client.base_url)!a}")
    for component, changes in groups.items():
        ui.review(component, changes, reveal)
        report.reviewed[component] = [change.setting for change in changes]
    ui.say("Setup submits no jobs. It cannot verify paid provider credentials or language support.")
    if check_only:
        report.status = "preview"
        ui.heading(5, "Preview only · no writes")
        return
    if any(groups.values()):
        ui.say(
            "Each component is checked again. A failure stops later changes. Earlier writes cannot be rolled back as a group.",
            "yellow",
        )
        if ui.ask("Type APPLY to approve all listed changes, or Enter to cancel") != "APPLY":
            report.status = "cancelled"
            ui.heading(5, "Cancelled · no writes")
            return
    ui.heading(5, "Recheck and verify")
    files.check()
    for remote in remotes:
        report.component = remote.label
        remote.plan.check(remote.client)
    report.component = "Adapter"
    if local:
        report.status = "applying"
        files.apply()
    report.verified.append("Adapter")
    ui.say("✓ Adapter configuration and key files checked", "green")
    for remote in remotes:
        report.component = remote.label
        if remote.plan.changes:
            report.status = "applying"
            remote.plan.apply(remote.client)
        report.verified.append(remote.label)
        ui.say(f"✓ {remote.label} · selected settings verified", "green")
    report.status = "verified"
    report.component = "Setup"
    if report.notes:
        ui.say("Review the warnings above before starting the worker.", "yellow")
    ui.say("Next steps", "bold cyan")
    if files.output:
        ui.say(
            "Set SCRIBE_CONFIG to the new TOML"
            + (" (.new beside the original)." if files.path != files.destination else ".")
        )
    else:
        ui.say("Use the existing TOML as SCRIBE_CONFIG.")
    ui.say(
        "Start or safely restart the adapter with the same mounts and environment. Check /healthz and review worker logs."
    )
    ui.say(
        "From each Bazarr, test WhisperAI if configured. Check assigned profiles, then try one known subtitle before enabling paid work."
    )


def _explain(exc: SetupError | httpx.HTTPError | httpx.InvalidURL) -> str:
    if isinstance(exc, SetupError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return f"HTTP {code}. " + (
            "Check the API key and permissions."
            if code in (401, 403)
            else "Check the service, base URL, proxy and API version."
        )
    return "Connection failed. Check the host, port, TLS certificate and network access."


def run(
    ui: Terminal, *, check_only: bool = False, transport: httpx.BaseTransport | None = None
) -> int:
    ui.say("Bazarr Scribe Adapter   /   Guided setup", "bold cyan")
    ui.say("Use a private terminal outside any agent session. Ctrl+C stops setup.")
    if check_only:
        ui.say("Preview only · setup will make no changes.", "bold green")
    else:
        ui.say("Setup reads settings first. Nothing changes until you type APPLY.")
    ui.say(
        "Bazarr manages your media. The adapter transcribes audio and can ask Bazarr to translate subtitles through Lingarr."
    )
    try:
        with ExitStack() as stack:
            files = questions.open_files(ui)
            config, sources = questions.adapter(ui, files)
            config, remotes = Session(ui, stack, transport).connect(files, config, sources)
            _finish(ui, files, config, remotes, check_only)
            return 0
    except KeyboardInterrupt, EOFError:
        message = "Setup interrupted."
    except getpass.GetPassWarning:
        message = "Cannot disable echo. Use a private interactive terminal."
    except (SetupError, httpx.HTTPError, httpx.InvalidURL) as exc:
        message = _explain(exc)
    except OSError, PoolUnavailable:
        message = (
            "Cannot access a file. Check paths, permissions and whether destinations are unused."
        )
    except ValueError, RecursionError:
        message = (
            "Invalid settings or API response. Check the configuration, URL and service version."
        )
    if ui.summary.status in ("applying", "verified"):
        ui.summary.status = "unconfirmed"
        ui.note(
            "Writes may have succeeded. Check the last component and saved files before retrying. No rollback attempted."
        )
    else:
        ui.summary.status = "stopped"
        ui.say("No changes were applied.")
    ui.say(ui.summary.component, "bold red")
    ui.note(message)
    return 1

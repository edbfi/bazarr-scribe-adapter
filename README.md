<p align="center">
  <img src="assets/bazarr-scribe-adapter-logo.svg" alt="bazarr-scribe-adapter logo" width="160" height="160">
</p>

<h1 align="center">bazarr-scribe-adapter</h1>

<p align="center"><strong>A WhisperAI-compatible Bazarr provider backed by ElevenLabs Scribe v3.</strong></p>

<p align="center">
  <a href="https://github.com/edbfi/bazarr-scribe-adapter/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue?style=flat" alt="License: AGPL-3.0-or-later"></a>
  <a href="https://github.com/python/cpython" title="CPython source"><img src="https://img.shields.io/badge/Python-3776AB?style=flat" alt="Python"></a>
  <a href="https://github.com/litestar-org/litestar"><img src="https://img.shields.io/badge/Litestar-3D4451?style=flat" alt="Litestar"></a>
  <a href="https://github.com/emmett-framework/granian"><img src="https://img.shields.io/badge/Granian-2094F3?style=flat" alt="Granian"></a>
  <a href="https://github.com/edbfi/bazarr-scribe-adapter/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://img.shields.io/github/actions/workflow/status/edbfi/bazarr-scribe-adapter/ci.yml?branch=main&amp;event=push&amp;label=CI&amp;style=flat" alt="CI"></a>
</p>

Bazarr can use Scribe v3 to transcribe a Turkish episode, post-process the SRT and ask
Lingarr for the English, Urdu and Danish subtitles still missing from its language profile.
An optional worker inside the adapter coordinates those steps through Bazarr's API. It
can also translate existing subtitles without paying for transcription.

Without a configuration file, the adapter uses manual permits.
Both workflows cache completed transcripts and block uncertain submissions.

We support only the [latest stable Bazarr](https://github.com/morpheus65535/bazarr/releases/latest)
and, if you use Lingarr, the [latest stable Lingarr](https://github.com/lingarr-translate/lingarr/releases/latest).

## Configuration

For optional guided setup, run `python -m bazarr_scribe_adapter.setup` in a private terminal.

| Setting | Default |
| --- | --- |
| `SCRIBE_LANGUAGES` | `en:eng,da:dan,ur:urd,tr:tur` |
| `SCRIBE_CAPTIONS` | `false` |
| `SCRIBE_STATE_DIR` | `/state` |
| `SCRIBE_CONFIG` | unset (optional TOML file) |
| `SCRIBE_LOG_LEVEL` | `INFO` |
| Single ElevenLabs key | `/run/secrets/elevenlabs_key` |

In Bazarr, point WhisperAI at the adapter, enable **Pass video name** and keep fallback off.
The container image lives in [edbfi/bazarr-scribe-adapter-docker](https://github.com/edbfi/bazarr-scribe-adapter-docker).

### Worker scope

Each `[[bazarr]]` entry in the TOML can narrow what the worker does.

```toml
[[bazarr]]
name = "tv"
url = "http://bazarr:6767"
key_file = "/run/secrets/bazarr_key"
targets = ["en", "da"]  # missing languages to fill. Default: all
sources = ["tr"]        # subtitle languages to translate from
```

By default, `sources` is the set of enabled transcription languages (`SCRIBE_LANGUAGES`
or `languages`). The worker translates only those subtitles. To translate from any
indexed subtitle that matches an audio track, set `sources = "all"`. On a large library,
that can mean thousands of translations. Either way, an item is translated only when its
eligible subtitles share one language.

The worker transcribes a missing subtitle only when exactly one enabled language
matches the audio tracks, and only if the result fills a target or can be
translated. Bazarr's WhisperAI provider then sends the matching stream.
This relies on standard three-letter track tags, such as `tur`. Bazarr falls back to the
first track when no tag matches. Languages with two ISO 639-2 codes, such as French
(`fre`/`fra`), therefore still need a single audio track.

Dry runs log one summary per instance and media type on each pass. Set `SCRIBE_LOG_LEVEL=DEBUG`
to log each planned action.

## Timing repair

Scribe sometimes loses its timing for a stretch of an episode: words pile up at one
instant or one word spans half a minute. The adapter checks every transcript against
physical limits that do not depend on the language: spoken characters per second,
runs of zero-length words and implausibly long words. When a check fails, the adapter
cuts the audio at quiet points around the failure, transcribes only those slices again
and splices them in. Each slice is at most 60 seconds. If a slice still fails, the
adapter retries it at `temperature=0.2` and then with `scribe_v2`. A slice that comes
back otherwise valid but empty is rejected only if the original transcript had a normally
timed, confident word in it. Clean episodes cost nothing extra.

Each repair window is limited to the smaller of 10 minutes and a third of the episode.
Together the windows may cover 10% of the episode, or one full window if that is more.
These retries may send each slice up to three times, and the billed repair audio of a
job, counted across re-armed retries, is capped at three times that allowance. Repairs
therefore never bill more audio than a fresh transcription. Repairs of automatic jobs
count against the automatic budget. Every repair request is recorded before it is sent,
and its response is saved before it is used.

If a repair fails or the service stops mid-repair, the job is blocked with all of its
evidence until an operator re-arms the path. If a repair is declined unbilled, for
example because the budget is spent, a later automatic grant or a re-armed permit
retries the repair only. The retry reuses the saved responses and pays only for missing
slices, so a slice whose responses all failed the checks stays failed. Use
`--import-srt` for that job.

A delivered subtitle is served from the cache, so a better detector does not reach it on
its own. `--recheck` runs the current checks on the saved responses offline, without a
provider request. If they no longer produce a valid subtitle, it marks the job and prints
the full repair plan. The cached subtitle stays in service. Re-arm the path and search for
the subtitle again in Bazarr: the permit pays for a repair-only retry of that audio, which
reuses saved slices whose cuts and settings match. A failed retry keeps the cached subtitle
and the mark. After a stop mid-retry, the next request or an idle `--arm` serves it again.
Running `--recheck` again reports the same plan. If a marked job's saved responses now pass,
for example because a stopped retry saved the missing slices, it publishes their subtitle
offline. `--recheck` leaves subtitles published with `--import-srt` alone.

| Command | Effect |
| --- | --- |
| `--arm PATH SECONDS` | Authorizes a new job, or a repair-only retry of a rejected or marked one |
| `--rerender PATH` | Rebuilds a rejected job's subtitle offline from saved responses |
| `--recheck PATH` | Marks a delivered job for a repair-only retry if current checks find new faults |
| `--import-srt PATH FILE` | Publishes a reviewed subtitle for a rejected job |
| `--release PATH --confirm-no-charge` | Clears a failed job that has no saved response |

## Development

The server has four main components.

| Package | Responsibility |
| --- | --- |
| [automation](src/bazarr_scribe_adapter/automation) | Bazarr API contracts, Wanted scans, scheduling and translation tracking |
| [gateway](src/bazarr_scribe_adapter/gateway) | WhisperAI routes, streaming multipart uploads and transcription requests |
| [scribe](src/bazarr_scribe_adapter/scribe) | Account selection, ElevenLabs requests, transcript parsing, subtitle rendering and validation |
| [storage](src/bazarr_scribe_adapter/storage) | SQLite jobs, permits, duration budgets and recovery |

The application entry point wires these together. Configuration, language profiles
and the operator CLI live at the package root.

```sh
uv sync
uv run --locked prek run --all-files --hook-stage manual
uv build
uv run --locked python scripts/smoke.py
```

The wheel smoke test installs the built wheel into a clean environment and starts
the packaged Litestar application with the `litestar-granian` Granian plugin.

## License

[AGPL-3.0-or-later](LICENSE).

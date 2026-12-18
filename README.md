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

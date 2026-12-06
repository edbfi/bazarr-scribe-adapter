<p align="center">
  <img src="docs/assets/bazarr-scribe-adapter-logo.svg" alt="bazarr-scribe-adapter logo" width="160" height="160">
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

A WhisperAI-compatible API that lets Bazarr transcribe audio with ElevenLabs Scribe v3. Every paid
transcription needs an operator permit, results are cached, and anything uncertain fails closed.
See [docs/operations.md](docs/operations.md) for the API, the operator CLI and recovery.

## Configuration

| Setting | Default |
| --- | --- |
| `SCRIBE_LANGUAGES` | `en:eng,da:dan,ur:urd,tr:tur` |
| `SCRIBE_CAPTIONS` | `false` |
| `SCRIBE_STATE_DIR` | `/state` |
| ElevenLabs key | `/run/secrets/elevenlabs_key` |

In Bazarr, point WhisperAI at the adapter, enable **Pass video name** and keep fallback off.
The container image lives in [edbfi/bazarr-scribe-adapter-docker](https://github.com/edbfi/bazarr-scribe-adapter-docker).

## Development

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

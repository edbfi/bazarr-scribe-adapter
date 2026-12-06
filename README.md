<p align="center">
  <img src="docs/assets/bazarr-scribe-adapter-logo.svg" alt="bazarr-scribe-adapter logo" width="160" height="160">
</p>

<h1 align="center">bazarr-scribe-adapter</h1>

<p align="center"><strong>A WhisperAI-compatible Bazarr provider backed by ElevenLabs Scribe v3.</strong></p>

<p align="center">
  <a href="https://github.com/edbfi/bazarr-scribe-adapter/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue?style=flat" alt="License: AGPL-3.0-or-later"></a>
  <a href="https://github.com/python/cpython" title="CPython source"><img src="https://img.shields.io/badge/Python-3776AB?style=flat" alt="Python"></a>
  <a href="https://github.com/Kludex/starlette"><img src="https://img.shields.io/badge/Starlette-3D4451?style=flat" alt="Starlette"></a>
  <a href="https://github.com/Kludex/uvicorn"><img src="https://img.shields.io/badge/Uvicorn-2094F3?style=flat" alt="Uvicorn"></a>
  <a href="https://github.com/edbfi/bazarr-scribe-adapter/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://img.shields.io/github/actions/workflow/status/edbfi/bazarr-scribe-adapter/ci.yml?branch=main&amp;event=push&amp;label=CI&amp;style=flat" alt="CI"></a>
</p>

Bazarr sends the selected audio track as raw mono 16 kHz signed 16-bit little-endian PCM.
The adapter transcribes it once with Scribe v3 and returns a validated UTF-8 subtitle in the
source language. Bazarr and Bazarr4K can share one instance; translation stays with Lingarr.

## What it does

- `POST /asr` takes `task=transcribe`, `encode=false`, `output=srt|vtt`, an absolute
  `video_file`, an enabled `language`, an optional `captions=true|false` and one `audio_file`
  of up to three hours. `POST /detect-language` returns 422.
- `GET /status` reports the version. `GET /healthz` returns 200 only when the configuration
  parses, the key is readable and the state directory is writable.
- Identical audio under the same language and caption style is served from the cache, for
  either Bazarr instance, without another paid request.

## Configuration

| Setting | Contract |
| --- | --- |
| `SCRIBE_LANGUAGES` | `language:scribe-code` pairs, default `en:eng,da:dan,ur:urd,tr:tur`. |
| `SCRIBE_CAPTIONS` | `true` adds timed sounds such as laughter. The default `false` gives dialogue only. |
| `SCRIBE_STATE_DIR` | Private, lockable directory for the ledger, cache and saved responses, default `/state`. Each job reserves 32 MiB there. |
| `/run/secrets/elevenlabs_key` | The ElevenLabs key, as a read-only file readable by the service user. |

Existing Turkish dialogue permits and cache entries keep working while `tr:tur` stays in
`SCRIBE_LANGUAGES` and the effective style is dialogue: `SCRIBE_CAPTIONS` false, or an
explicit `captions=false`. CLI commands without `--language` select Turkish when
`SCRIBE_LANGUAGES` is unset, and otherwise the only configured language; with several
configured languages they must pass `--language`.

## Operation

Point each Bazarr WhisperAI provider at the adapter, enable **Pass video name** (without it
every request is rejected) and keep automatic fallback off. Every paid request, meaning a
cache miss, needs an operator permit for the exact video path Bazarr sends, the language and
the caption style. Run the CLI as the service user:

```sh
python -m bazarr_scribe_adapter.app --language tr --arm "$video" "$max_seconds"
```

- `--arm VIDEO MAX_SECONDS` allows one transcription of at most `MAX_SECONDS` (three hours
  at most) for 24 hours. A successful job consumes the permit for good.
- `--import-srt VIDEO SRT_FILE` stores a reviewed UTF-8 SRT of at most 4 MiB for a rejected
  or interrupted job whose saved response under `review/` is complete (mode 0600).
- `--release VIDEO --confirm-no-charge` clears a failed or interrupted job with no complete
  response, after ElevenLabs confirms the request was never charged and is no longer
  processing. A retry needs a fresh permit.

Pass `--language` when several languages are configured, and `--captions` or
`--no-captions` to pick a style. Import and release refuse to run while a job is active.
Run the CLI inside the service, so it shares its `SCRIBE_STATE_DIR`, `SCRIBE_LANGUAGES` and
`SCRIBE_CAPTIONS`. To import or release a job after removing or remapping its language, run
the CLI with `SCRIBE_LANGUAGES` set to the job's original pair and its original caption flag.

**Fail closed.** Malformed or duplicated requests, and unarmed cache misses, get an empty
4xx and never reach ElevenLabs. A malformed `SCRIBE_LANGUAGES` or `SCRIBE_CAPTIONS` turns `/healthz`
503 and `/asr` 400, except that `/asr` requests with an explicit `captions` value ignore a
malformed `SCRIBE_CAPTIONS`. A local preflight failure, such as a missing key or no disk space, clears the
job and needs a fresh permit. A job whose billing is uncertain stays blocked (409) until it
is imported or released; the adapter never resubmits paid audio. Preserve the state
directory and its saved responses.

## Container

The container image lives in [edbfi/bazarr-scribe-adapter-docker](https://github.com/edbfi/bazarr-scribe-adapter-docker).

## Development

```sh
uv sync
uv run --locked prek run --all-files --hook-stage manual
```

## License

Original code in bazarr-scribe-adapter is free software: you may redistribute it and/or
modify it under the GNU Affero General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later version
(`AGPL-3.0-or-later`). See [LICENSE](LICENSE) for the full terms.

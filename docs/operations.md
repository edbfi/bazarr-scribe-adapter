# Operations

See [automation and account pools](automation.md) to let Bazarr handle a Wanted backlog.

## API

- `POST /asr` takes `task=transcribe`, `encode=false`, `output=srt|vtt`, an absolute
  `video_file`, an enabled `language`, an optional `captions=true|false` and one `audio_file`
  of up to three hours. `POST /detect-language` returns 422.
- `GET /status` returns the adapter's fixed identity string, which Bazarr reads as its
  version. `GET /healthz` returns 200 only when the configuration parses, at least one Scribe key file is
  readable and the state directory is writable.
- Identical audio under the same language and caption style is served from the cache, for
  either Bazarr instance, without another paid request.

## Server launcher

The installed wheel uses Litestar's `GranianPlugin` from `litestar-granian` to
start the server. Run this command as the service user. The `--no-access-log`
flag keeps request paths and query parameters out of the server access log.

```sh
python -m litestar --app bazarr_scribe_adapter.app:app run \
  --host 127.0.0.1 --port 8000 --no-access-log --workers-kill-timeout 1800
```

Before a planned restart, pause submissions from all Bazarr instances, including
API jobs from the automation worker. As the
service user, wait for the current upload or transcription to release its job
lock, then stop the service:

```sh
flock -x "${SCRIBE_STATE_DIR:-/state}/job.lock" true
```

The launcher gives workers up to 30 minutes to shut down after SIGTERM. A job
can take longer, so drain it before sending the signal. Allow the service
manager at least 30 minutes and five seconds before it force-kills the process.

The [Docker image](https://github.com/edbfi/bazarr-scribe-adapter-docker) tracks
adapter release tags. Coordinate its switch from `-m uvicorn` to the Litestar
command above with the first migrated release. Keep its bind address
`0.0.0.0`, configured port, state volume and secret mount.

## Operator CLI

Point each Bazarr WhisperAI provider at the adapter, enable **Pass video name** (without it
every request is rejected) and keep automatic fallback off. By default, every
cache miss needs an operator permit for the exact video path Bazarr sends, the language and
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
  processing. A retry needs a fresh permit. In automatic mode the worker can issue it
  on a subsequent scan.

Pass `--language` when several languages are configured, and `--captions` or
`--no-captions` to pick a style. Import and release refuse to run while a job is active.
Run the CLI inside the service, so it shares its `SCRIBE_STATE_DIR`, `SCRIBE_LANGUAGES` and
`SCRIBE_CAPTIONS`. To import or release a job after removing or remapping its language, run
the CLI with `SCRIBE_LANGUAGES` set to the job's original pair and its original caption flag.

**Recovery evidence.** Each paid response is saved under `$SCRIBE_STATE_DIR/review/` as
`<audio-sha256>.json`: directly in `review/` for Turkish dialogue, and in a per-profile
subdirectory for every other language and caption style. While a response is being written
it is `.<audio-sha256>.json.pending` with mode 0200, and it becomes `<audio-sha256>.json`
with mode 0600 once complete. Import checks cue order, overlap and bounds against the
original audio duration. Release refuses complete evidence, archives an incomplete
`.pending` file as `.incomplete-<id>` and sends no audio.

**Fail closed.** Malformed or duplicated requests, and unarmed cache misses, get an empty
4xx and never reach ElevenLabs. A malformed `SCRIBE_LANGUAGES` or `SCRIBE_CAPTIONS` turns `/healthz`
503 and `/asr` 400, except that `/asr` requests with an explicit `captions` value ignore a
malformed `SCRIBE_CAPTIONS`. A local preflight failure or an explicit
[rate-limit rejection](automation.md#pool-distinct-elevenlabs-accounts) clears
the job and needs fresh authorization. A job whose billing is uncertain stays blocked (409) until it
is imported or released; the adapter never resubmits paid audio. Preserve the state
directory and its saved responses.

## Compatibility

Existing Turkish dialogue permits and cache entries keep working while `tr:tur` stays in
`SCRIBE_LANGUAGES` and the effective style is dialogue: `SCRIBE_CAPTIONS` false, or an
explicit `captions=false`. CLI commands without `--language` select Turkish when
`SCRIBE_LANGUAGES` is unset, and otherwise the only configured language; with several
configured languages they must pass `--language`.

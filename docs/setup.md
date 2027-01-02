# Setup and operation

Commands on this page are shortened to `scribe`. With Docker, define it first, in the folder with your `compose.yaml`:

```sh
scribe() {
  docker compose exec bazarr-scribe-adapter s6-setuidgid hotio \
    /app/.venv/bin/python -m bazarr_scribe_adapter.app "$@"
}
```

## Permits

Allow one file with `scribe --arm PATH SECONDS`. `PATH` is the absolute path Bazarr uses, and `SECONDS` the longest audio you accept, at most 10800.

- A permit lasts 24 hours and pays for one transcription, plus one [language check](#audio-without-a-language-tag) if the file needs it.
- Add `--language tr` to any command about a file when more than one language is enabled.
- The adapter only transcribes. It refuses Bazarr's Whisper results marked `translate`.

## Languages and captions

Set these in the environment, then recreate the container:

| Variable | Holds | Default |
| --- | --- | --- |
| `SCRIBE_LANGUAGES` | pairs of Whisper and Scribe language codes | `en:eng,da:dan,ur:urd,tr:tur` |
| `SCRIBE_CAPTIONS` | `true` to include sounds such as laughter | `false` |

If you change `SCRIBE_CAPTIONS` later, files you already had transcribed need a new permit and are billed again.

## Automation

Let the adapter work through Bazarr's Wanted list by itself. Start with a dry run, which only logs what it would do.

1. Save this as `scribe/data/scribe.toml`, owned by `PUID`. It is `/config/data/scribe.toml` in the container.

   ```toml
   mode = "dry-run"

   [budget]                 # seconds of audio, not money
   max_seconds = 7200       # per file
   daily_seconds = 14400
   monthly_seconds = 216000

   [[bazarr]]
   name = "main"
   url = "http://bazarr:6767"
   key_file = "/run/secrets/bazarr_key"
   targets = ["en", "da"]   # leave out for every missing language
   ```

2. Save Bazarr's API key in a private file and mount it read-only at `/run/secrets/bazarr_key`.
3. Set `SCRIBE_CONFIG=/config/data/scribe.toml` and recreate the container.
4. In Bazarr, under **Settings > Subtitles > Processing**, leave **Use Whisper as Fallback for Automated Searches** off.
5. Read the log. It shows totals, or every file with `SCRIBE_LOG_LEVEL=DEBUG`. When the plan looks right, change `mode` and restart the adapter.

| Mode | What it does |
| --- | --- |
| `dry-run` | logs a plan |
| `translate` | has Bazarr translate subtitles you already have |
| `automatic` | also transcribes, within the budget |

> [!WARNING]
> The worker covers the whole Wanted list. Your translation service may charge too, and the budget doesn't limit that.

These settings are optional. The first two go above `[budget]`, the others under `[[bazarr]]`:

| Setting | Holds | Default |
| --- | --- | --- |
| `interval_seconds` | time between scans | `900` |
| `grace_seconds` | how long other providers get to find a subtitle first | `86400` |
| `sources` | subtitle languages to translate from, or `"all"` | the enabled languages |
| `max_translations` | translations waiting or running at once | `3` |
| `lingarr_url` | Lingarr's address, if the adapter can't use the one set in Bazarr | none |

The worker skips a file when it can't tell which audio track to transcribe. The file's language profile in Bazarr must include the spoken language and the languages you want.

To be guided instead, run `python -m bazarr_scribe_adapter.setup` in a private terminal, with the same Docker prefix. It can also change Bazarr and Lingarr, but only after you type `APPLY`. Add `--check` to only preview.

## Audio without a language tag

Let Bazarr find the missing tags: under **Settings > Languages**, turn on **Deep analyze media file to get audio tracks language** and leave **Treat unknown language audio track as** empty.

The adapter then sends ElevenLabs at most 64 seconds of audio to learn the language. A permit pays for this, or the budget in `automatic` mode.

- Bazarr remembers an answer for up to 12 hours. If it already asked about a file before you allowed it, restart Bazarr and search again.
- Keep `grace_seconds` at `43200` or more, or new files can wait up to 12 hours longer.
- If Scribe is unsure, or the language isn't enabled, the file is not transcribed.

## Translation

Set up [Lingarr](https://github.com/lingarr-translate/lingarr), latest stable release, as the translator in Bazarr. The worker asks Bazarr for each translation and retries the ones that fail. If Lingarr is down, it pauses and resumes by itself.

Run `scribe --status` to see every translation it tracks:

- **`failed`:** it has stopped retrying. Fix the cause, then run `scribe --forget-translation INSTANCE KIND ID LANGUAGE` with the values shown. `KIND` is `episode` or `movie`, and `LANGUAGE` the code after the arrow.
- **`stalled`:** Lingarr may be stuck. Restart Lingarr. If nothing changes, forget the translation as above.

## Failed transcriptions

The adapter checks the timing of every transcript and sends only the bad parts again, in slices of up to 60 seconds. If that doesn't help, it blocks the file instead of paying again.

After each fix, search for the file again in Bazarr to get its subtitle.

| Situation | What to do |
| --- | --- |
| The log says `authorization cleared` | Nothing was billed. Fix the connection or the key, then run `--arm` again. |
| The log says `check provider usage` or `prior submission needs review` | Look in your ElevenLabs account. Only if nothing was charged, run `scribe --release PATH --confirm-no-charge`, then `--arm` again. If it reports a saved response, continue with the next row. |
| The timing could not be repaired | Run `--arm` again. Only missing parts are paid for. |
| It still fails | Write or correct the subtitle yourself and run `scribe --import-srt PATH FILE`. `FILE` is a path in the container. |
| You updated the adapter | `scribe --rerender PATH` rebuilds a failed subtitle from saved responses, free of charge. |
| A finished subtitle has bad timing | `scribe --recheck PATH` looks for faults, free of charge. If it finds any, it prints the `--arm` options to use. |

If ElevenLabs charged you but no response was saved, add a subtitle in Bazarr yourself.

## Several ElevenLabs accounts

Mount each key file read-only and add one entry per account to the [settings file](#automation). They replace the single key. Without automation, a file with only these entries is enough, with `SCRIBE_CONFIG` set to its path. The adapter picks the account with the largest share of its credits left, so each key also needs permission to read the subscription.

```toml
[[account]]
name = "first"
key_file = "/run/secrets/elevenlabs_first"
credits_per_hour = 1200   # example: use what your plan charges for an hour of audio
reserve_credits = 500     # never go below this
```

## Data and logs

Keep the data folder, `/config/data` in Docker. It holds the permits, the budget and every paid response. Without it, files are paid for again. It contains transcripts, so keep it private. Stop the adapter before you copy it.

For more detail in the log, set `SCRIBE_LOG_LEVEL=DEBUG`. For health checks, use `/healthz`, which answers 200 when the key is readable and the data folder writable.

Keep `stop_grace_period` at 35 minutes. A running transcription gets 30 minutes to finish when the adapter stops.

## Without Docker

You need [uv](https://docs.astral.sh/uv/) and Git. Save the API key in a private file first.

```sh
git clone https://github.com/edbfi/bazarr-scribe-adapter
cd bazarr-scribe-adapter
mkdir -m 700 state
echo 'key_file = "/absolute/path/to/elevenlabs_key"' > state/scribe.toml
export SCRIBE_STATE_DIR="$PWD/state" SCRIBE_CONFIG="$PWD/state/scribe.toml"
export SCRIBE_LANGUAGES=tr:tur
uv run --no-dev litestar --app bazarr_scribe_adapter.app:app run \
  --port 9000 --workers-kill-timeout 1800
```

It listens on `127.0.0.1` only. For the commands above, set the same variables and use `uv run --no-dev python -m bazarr_scribe_adapter.app`.

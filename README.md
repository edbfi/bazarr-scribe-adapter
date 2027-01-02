<p align="center">
  <img src="assets/bazarr-scribe-adapter-logo.svg" alt="bazarr-scribe-adapter logo" width="160" height="160">
</p>

<h1 align="center">bazarr-scribe-adapter</h1>

<p align="center">
  <strong>Subtitles for Bazarr, transcribed by ElevenLabs Scribe</strong>
</p>

<p align="center">
  <a href="https://github.com/edbfi/bazarr-scribe-adapter/actions/workflows/ci.yml?query=branch%3Amain"><img src="https://img.shields.io/github/actions/workflow/status/edbfi/bazarr-scribe-adapter/ci.yml?branch=main&amp;event=push&amp;label=CI&amp;style=flat" alt="CI on main"></a>
  <a href="https://github.com/python/cpython" title="CPython source"><img src="https://img.shields.io/badge/Python-3776AB?style=flat&amp;logo=python&amp;logoColor=white" alt="Python"></a>
  <a href="https://github.com/litestar-org/litestar" title="Litestar source"><img src="https://img.shields.io/badge/Litestar-EDB641?style=flat" alt="Litestar"></a>
  <a href="https://github.com/emmett-framework/granian" title="Granian source"><img src="https://img.shields.io/badge/Granian-2094F3?style=flat" alt="Granian"></a>
  <br>
  <a href="https://github.com/edbfi/bazarr-scribe-adapter/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue?style=flat" alt="License: AGPL-3.0-or-later"></a>
  <a href="https://github.com/edbfi/bazarr-scribe-adapter/releases/latest"><img src="https://img.shields.io/github/v/release/edbfi/bazarr-scribe-adapter?sort=semver&amp;style=flat&amp;color=blue" alt="Latest release"></a>
</p>

When nobody has made subtitles for an episode or film, [Bazarr](https://github.com/morpheus65535/bazarr) can have its audio transcribed. This adapter takes the place of Bazarr's Whisper server and sends the audio to [ElevenLabs Scribe](https://elevenlabs.io/speech-to-text).

<p align="center">
  <img src="assets/readme/transcribe.gif" alt="Terminal: one episode is allowed, the adapter log shows its audio being submitted and the transcription saved, and the finished Turkish subtitle file is printed" width="800">
</p>

## Quick start

You need the latest stable Bazarr, Docker, and an ElevenLabs API key with access to speech to text.

> [!WARNING]
> ElevenLabs charges for transcription, and the audio leaves your server. See [what is sent and what it costs](#privacy-and-cost).

1. Save the API key in a file called `elevenlabs_key` next to Bazarr's `compose.yaml`, and run `chmod 600 elevenlabs_key`.

2. Add the adapter beside Bazarr in `compose.yaml`, then run `docker compose up -d`. `PUID` must be the user who owns the key file.

   ```yaml
   services:
     bazarr-scribe-adapter:
       image: ghcr.io/edbfi/bazarr-scribe-adapter-docker:release
       environment:
         - PUID=1000
         - PGID=1000
         - SCRIBE_LANGUAGES=tr:tur
       volumes:
         - ./scribe:/config
         - ./elevenlabs_key:/run/secrets/elevenlabs_key:ro
       stop_grace_period: 35m
   ```

3. In Bazarr, open **Settings > Providers** and add **Whisper**:
   - Set **Whisper ASR Docker Endpoint** to `http://bazarr-scribe-adapter:9000`.
   - Turn on **Pass video filename to Whisper (for logging)**. The adapter refuses requests without it.

4. Allow one file. Give its path exactly as Bazarr shows it, and the longest audio you accept, in seconds:

   ```sh
   docker compose exec bazarr-scribe-adapter s6-setuidgid hotio \
     /app/.venv/bin/python -m bazarr_scribe_adapter.app \
     --arm "/tv/Night Ferry/Night Ferry - S01E03.mkv" 3600
   ```

5. Search for that file's subtitles by hand in Bazarr and pick the Whisper result. Its language profile must include the spoken language.

[bazarr-scribe-adapter-docker](https://github.com/edbfi/bazarr-scribe-adapter-docker) has more about the image. You can also [run it without Docker](docs/setup.md#without-docker).

## Privacy and cost

- **What is sent:** the audio track, its language and the transcription options. File names, paths and subtitles are not sent to ElevenLabs.
- **What it costs:** nothing is sent until you allow a file or turn on [automatic mode](docs/setup.md#automation). Retries of [badly timed parts](docs/setup.md#failed-transcriptions) can at most double a file's billed audio. Asking again for the same audio, language and caption setting is free.
- **Your API key:** it is read from its file when needed, sent only to ElevenLabs and never logged.
- **Access:** the adapter has no login. Keep port 9000 on a private network.

## How it works

```mermaid
flowchart LR
    bazarr["<b>Bazarr</b>"] -- "audio" --> adapter["<b>Adapter</b><br/>permit, budget, cache"]
    adapter -- "audio" --> scribe["<b>ElevenLabs Scribe</b>"]
    scribe -- "timed words" --> adapter
    adapter -- "subtitles" --> bazarr
    bazarr <--> lingarr["<b>Lingarr</b><br/>optional translation"]
```

## Configuration

| Variable | What to set |
| --- | --- |
| `SCRIBE_LANGUAGES` | The [spoken languages](docs/setup.md#languages-and-captions) you want transcribed, such as `tr:tur,en:eng`. |
| `SCRIBE_CONFIG` | The path of a settings file, for [automation](docs/setup.md#automation). |

[Setup and operation](docs/setup.md) also covers audio without a language tag, translation with Lingarr and failed transcriptions.

## License

[AGPL-3.0-or-later](LICENSE).

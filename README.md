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
max_translations = 3    # translations queued or running at once. Default: 3
# lingarr_url = "http://lingarr:9876"  # only if the adapter reaches Lingarr at another address
```

By default, `sources` is the set of enabled transcription languages (`SCRIBE_LANGUAGES`
or `languages`). The worker translates only those subtitles. To translate from any
indexed subtitle that matches an audio track, set `sources = "all"`. On a large library,
that can mean thousands of translations. Either way, an item is translated only when its
eligible subtitles share one language.

The worker transcribes a missing subtitle only when exactly one enabled language
matches the audio tracks, or a [language check](#untagged-audio) found one, and only if
the result fills a target or can be translated. Bazarr's WhisperAI provider then sends the matching stream.
This relies on standard three-letter track tags, such as `tur`. Bazarr falls back to the
first track when no tag matches. Languages with two ISO 639-2 codes, such as French
(`fre`/`fra`), therefore still need a single audio track.

Dry runs log one summary per instance and media type on each pass. Set `SCRIBE_LOG_LEVEL=DEBUG`
to log each planned action.

### Translation lifecycle

Bazarr acknowledges a translation before it runs, keeps its job queue in memory and
does not retry a failed Lingarr call. The worker tracks every target it requests in its
state database until Bazarr indexes the translation. On each pass it reads Bazarr's job
queue and Lingarr's recent translation requests, using the Lingarr address and key from
Bazarr's translator settings. It never sends subtitles to Lingarr itself. Every retry goes
through Bazarr again, and Bazarr ignores a request that matches one it has queued.

| Observation | Action |
| --- | --- |
| Queued in Bazarr or running in Lingarr | Wait |
| Gone from Bazarr's queue before Lingarr recorded it, for example after a restart | Retry, and count it as a backend failure. With another translator, retry with backoff |
| Lingarr finished, but Bazarr lost the result | Retry. Lingarr reuses its stored translation |
| Lingarr failed the request, or was interrupted by a restart | Retry with backoff |
| All Lingarr services failed or timed out, or Lingarr is unreachable | Pause translation for the instance |
| No Lingarr service supports the language pair | Retry with backoff. Lingarr also says so when a service's language list cannot be read |
| Someone cancelled it in Lingarr | Stop and report |

Retries wait 5 minutes, then double up to 6 hours, with jitter. Each target has 8
attempts. Once they are spent, only an error Lingarr reports for the request that names
no backend or language-pair failure, or Bazarr refusing the request, stops the target. Any other failure,
such as a backend outage, a Lingarr restart, or a job Bazarr lost, makes the target
retry about once a day instead. So no outage leaves a target that needs an operator,
and a subtitle that keeps failing that way costs one request a day. One that crashes
Lingarr also interrupts what else is running then. With a translator other than Lingarr,
the worker cannot see why a translation failed, so a target stops after its 8 attempts
and `--forget-translation` restarts it.

Three backend failures in a row pause translation for the whole instance. Each of them
costs its target an attempt, like any failure while translation runs. While translation
is paused, backend failures cost nothing. After 5 minutes the worker sends one request
as a probe, and each probe doubles the wait for the next, up to an hour, whether it
fails or ends without a verdict, for example when Bazarr refuses it. When the worker sees
Lingarr complete a request it tracks, translation resumes and every target the outage
held back with attempts left is due again. Probes go to targets not tried yet first,
then to the target that went longest ago, however it failed. A scan of episodes or
movies probes with a target tried before only if the other kind's last scan offered
nothing better. Jobs that Bazarr loses before Lingarr records them also count as backend
failures, so a Bazarr restart can pause translation until the next probe. If Bazarr
answers a translation request with 429, the instance sends no more until the next pass,
and that target waits as long as Bazarr's `Retry-After` asks, or a pass. Settled targets
of media removed from Bazarr are forgotten.

At most `max_translations` translations are queued or running at once per instance.
The count includes requests Lingarr is running for anyone else. Bazarr runs only a few
jobs at once, shared with its searches, so a higher limit mostly lengthens its queue.

The worker also reads Bazarr's provider status before it searches for a transcription.
While Bazarr throttles whisperai, for example for 5 minutes after the adapter restarts,
the worker waits and searches on a later pass.

The `--status` command prints each instance's breaker and tracked translations as JSON.
For a paused instance, `next_probe` is the earliest time the next probe may go.
A translation still in flight after 6 hours is marked `stalled`: Lingarr may be stuck on
it, and it no longer takes a slot. Restarting Lingarr marks it interrupted, and the
worker retries it. If it has already left Lingarr's 100 most recent requests, the worker
can no longer see that, so clear it with `--forget-translation`.
To retry a stopped target, clear it with `--forget-translation INSTANCE KIND MEDIA_ID LANGUAGE`.

## Untagged audio

When a file's audio has no language tag, or its only tag is `und`, Bazarr uploads the
first track to `/detect-language` before it offers a transcription. The adapter answers from its
cache, or it pays Scribe to identify a short excerpt. The excerpt is four 8-second windows
near 20, 40, 60 and 80% of the audio. Each window is the most speech-like stretch within
45 seconds of its point, so cold opens, title music and credits are skipped. If Scribe is
less than 80% sure, one more excerpt from other scenes is sent. A check bills at most
64 seconds of audio, about 20 credits. Audio of 32 seconds or less is sent whole.

A check needs funding:

- `--arm PATH SECONDS`, for any enabled language, funds one check. The permit still pays
  for a transcription if the check finds its language. Arming the path again funds
  another check.
- In automatic mode, the worker marks each untagged item whose audio language could lead
  to a transcription or translation. Once its grace period has less than 12 hours left,
  the adapter checks Bazarr's next upload of a marked item at once. Bazarr remembers an
  empty answer for up to 12 hours, so when grace ends it usually holds the real
  language. If Bazarr has not uploaded it by then, the worker asks Bazarr to. Either way
  each item is checked once, the excerpts count against the budget, and a transcription
  still waits for grace to end. A check the budget cannot pay for waits, and Bazarr may
  then keep an empty answer for up to 12 hours. A cached answer also covers a renamed
  file.
  Keep `grace_seconds` at 12 hours or more. Bazarr usually uploads a new file before the
  worker's first scan sees it, and that upload gets an empty answer. With a shorter grace,
  Bazarr can still hold that answer when grace ends, and the item waits until Bazarr
  renews its providers.
  The worker sees untagged audio only if Bazarr reads the tags from the file itself. In
  Bazarr's language settings, turn on **Deep analyze media file to get audio tracks
  language** and leave **Treat unknown language audio track as** empty.

| Answer | Meaning |
| --- | --- |
| An enabled code, such as `tr` | Bazarr offers a Scribe transcription in that language |
| `und` | Another language, or Scribe was unsure. No transcription is offered |
| Empty | No check was funded, it failed, or a transcription was pending. Restart Bazarr, or wait, before you search again |

Answers are stored per audio fingerprint, so a restart or a repeated upload never pays
again. Bazarr's provider remembers each answer for up to 12 hours. If Bazarr already asked
about a path, restart Bazarr after arming it, or wait, before you search again.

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

Scribe can also stack rapid repeats, such as a chanted word, on one instant. If all three
attempts fail, the adapter may respace the stacked words, but only when the `scribe_v3`
and `scribe_v2` attempts hear the same words: their word sequences must match by at least
80% once back-to-back repeats are collapsed, they must share a word that is not respaced,
and the other model must hear every stack: at least one in three of its words, and at
least two for a repeat that is respaced, starting within half a second of where the stack
ends up. Each heard word vouches for one stack only, and never when it matches a word the
respaced response says outside a stack. Words the other model says inside its own loop
(a pileup of 24 words in half a second, or words that break another hard limit) count
neither as heard nor as shared. Its own stacks are judged like the respaced response's:
while its faulting zero-length runs hold fewer than 24 words, each instant in them counts
as one word. The production chant this was built for passes
with little margin, so a similar chant may still be rejected. Two independent models
rarely invent the same speech. The adapter then takes the first agreeing response it can
respace. Each stack is spread evenly across the silence around it, at 0.125 to 0.5 seconds
per word. A run of stacks separated by silence splits the silence between them, and a lone
zero-length word between them keeps its time. A stack qualifies only if it sits within
half a second, every word reports a confident score and the silence fits it at that pace.
The slice may move fewer than 24 words in all, must contain a confident word at least 0.1
seconds long and must not already put 24 words in half a second. Isolated zero- length
words are routine Scribe output, stay where they are and do not count. The respaced slice
must still pass every other check, so loops that break the character-rate, cluster or
long-word limits still fail. A short loop that both models hear can still be kept. An
offline re-render does the same, but only for slices with all three responses saved,
taking the third as the `scribe_v2` attempt, and only where no valid slice covers the
fault.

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
| `--arm PATH SECONDS` | Authorizes a new job and one language check, or a repair-only retry of a rejected or marked job |
| `--rerender PATH` | Rebuilds a rejected job's subtitle offline from saved responses |
| `--recheck PATH` | Marks a delivered job for a repair-only retry if current checks find new faults |
| `--import-srt PATH FILE` | Publishes a reviewed subtitle for a rejected job |
| `--release PATH --confirm-no-charge` | Clears a failed job that has no saved response |
| `--status` | Prints the translation pipeline as JSON |
| `--forget-translation INSTANCE KIND MEDIA_ID LANGUAGE` | Clears a tracked translation so the worker plans it again |

## Development

The server has four main components.

| Package | Responsibility |
| --- | --- |
| [automation](src/bazarr_scribe_adapter/automation) | Bazarr and Lingarr API contracts, Wanted scans, scheduling and the translation lifecycle |
| [gateway](src/bazarr_scribe_adapter/gateway) | WhisperAI routes, streaming multipart uploads and transcription requests |
| [scribe](src/bazarr_scribe_adapter/scribe) | Account selection, ElevenLabs requests, transcript parsing, subtitle rendering and validation |
| [storage](src/bazarr_scribe_adapter/storage) | SQLite jobs, permits, duration budgets and recovery |

The application entry point wires these together. Configuration, language profiles
and the operator CLI live at the package root.

```sh
uv python install -- "$(cat .python-version)"
# Keep Python 3.15 available for tooling even if the app moves to another minor version.
uv python install 3.15
uv sync --locked
uv run --locked prek run --all-files --hook-stage manual
uv build
uv run --locked python scripts/smoke.py
```

The wheel smoke test installs the built wheel into a clean environment and starts
the packaged Litestar application with the `litestar-granian` Granian plugin.

## License

[AGPL-3.0-or-later](LICENSE).

# Bazarr automation and Scribe accounts

The adapter can coordinate one or more Bazarr instances from the existing Litestar
process. Bazarr owns media paths, provider selection, audio extraction, subtitle
processing and translation. Only Bazarr needs access to the media and to Lingarr.

Tested with Bazarr [master at bfe4593b](https://github.com/morpheus65535/bazarr/tree/bfe4593b04caa16eb4a09c2a233777b0bd7723b6)
and [development at 63233e50](https://github.com/morpheus65535/bazarr/tree/63233e50926eee5386efdf1e179bc594b4214727).
The worker expects HTTP 204 when Bazarr queues a job and supports translation
from an external `path` or embedded `subtitles_id`. On other versions, check
the Bazarr job queue before clearing an unconfirmed request.

## Try a Turkish series

1. Configure Bazarr's normal subtitle providers and scheduled searches. Include
   ordinary Turkish subtitles in the series profile along with the languages you
   want, for example English, Urdu and Danish. Make sure the Turkish audio track
   is tagged and that the profile permits Turkish for matching audio.
2. In Bazarr enable WhisperAI, point its endpoint at the adapter and enable **Pass
   video name**. Keep WhisperAI fallback off. Use absolute Linux paths as Bazarr
   sees them after path mapping. Test Connection checks the adapter's identity.
3. Choose Lingarr as Bazarr's translator and configure its URL, token and translation
   languages there. Try translating an existing SRT in Bazarr. Disable other
   automatic translation rules for these items to avoid duplicate jobs.
4. Save the example below as a private TOML file. Set `SCRIBE_CONFIG` to its path
   inside the adapter and `SCRIBE_LANGUAGES=tr:tur` to restrict transcription to
   Turkish. Mount the Bazarr API key as a separate plain text file. Use a trusted
   network or HTTPS. Keep the adapter private since the WhisperAI callback has
   no caller authentication. Persist `SCRIBE_STATE_DIR` on local storage.
5. Start the [server](operations.md#server-launcher) and review the dry-run logs.
   Change the mode and restart to enable work. Each instance scans **all** its
   Wanted movies and episodes, including the backlog.

```toml
mode = "dry-run"
interval_seconds = 900
grace_seconds = 86400

[budget]
max_seconds = 7200
daily_seconds = 14400
monthly_seconds = 72000

[[bazarr]]
name = "home"
url = "http://bazarr:6767"
key_file = "/run/secrets/bazarr_key"
# Optional restriction. Omit to use all missing ordinary profile languages.
targets = ["en", "ur", "da"]
```

Repeat `[[bazarr]]` for another instance with a unique, stable name and URL.
Include any base path in the URL and omit the final `/api`. The worker rereads
the key file each pass. Restart after changing TOML or environment settings.

| Mode | Worker behavior |
| --- | --- |
| `dry-run` (default) | Read Wanted and metadata, log possible actions. No provider search or job requests. |
| `translate` | Ask Bazarr to translate existing indexed subtitles. Translation may incur charges through Lingarr. |
| `automatic` | Also allow paid transcription after the grace period. Requires all three budget limits. |

The modes govern the worker. [Manual permits](operations.md#operator-cli) and
cached audio still work in every mode. Omit `[[bazarr]]` entirely for an account
pool without a worker. Unset `SCRIBE_CONFIG` to restore the single-key manual setup.

## How a job progresses

- The worker reads Wanted in pages, then checks Bazarr's indexed subtitles and
  normal missing languages. It prefers external subtitles matching the audio,
  then resolved embedded tracks. Forced tracks cannot serve as full dialogue.
  Ambiguous source languages, incomplete metadata and forced or HI-only targets
  are skipped. Bazarr must expose the source in its index. Check its embedded
  subtitle filters and extraction support for image-based tracks.
- Paid fallback requires Bazarr to list the audio language itself as missing
  for ordinary subtitles. A profile that excludes matching audio therefore
  cannot trigger paid work. The optional target filter applies separately.
  The worker waits from first observation (24 hours by default,
  zero allowed). Set this longer than Bazarr's usual provider search interval.
  Wanted does not certify that a search finished. If a normal subtitle arrives
  during this window, translation can start on the next scan. Otherwise the worker
  checks provider results. If a regular provider has a matching non-forced
  subtitle, the worker asks Bazarr to run a targeted search using its own scoring
  rules and waits an hour for indexing. A higher raw score gets another search.
  If the source is still missing at the next eligible check, the worker can
  select a unique same-language WhisperAI transcription. It rechecks metadata
  before requesting the download.
  This uses Bazarr's manual download endpoint and its manual upgrade rules.
- Bazarr sends PCM to `/asr`. One short-lived grant covers the exact mapped path,
  language and caption style for up to an hour. On a cache miss the adapter
  checks actual audio duration, including any silence Bazarr added, and charges
  the automatic budget in the same SQLite transaction as the job claim. Limits
  are per file, UTC day and calendar month across all instances and accounts.
  The maximum per file is 10,800 seconds. Manual permits have their own limits.
- After Bazarr saves, processes and indexes the SRT, the next scan uses the
  indexed path for each still-missing target. For embedded subtitles it passes
  the subtitle database ID for one target and waits for Bazarr to index the
  extracted file before sending other targets. Even if another provider fills
  the first target, that extraction stays pending until the external source
  appears or an operator clears the job. The worker uses Bazarr's configured
  translator. It never requests WhisperAI translation.
- Only one worker leads per state directory. It rotates priority across instances
  and media types after granting work. Exhausted budgets and pending billing
  reviews skip new source searches. Known successful paths remain eligible for
  cache replay. Every pass allows up to eight
  source attempts or translation requests per media type per instance. The minimum
  interval between passes is ten seconds. A source search can recur after
  an hour if the subtitle is still missing. A used permit blocks new charges
  for different audio at the same path and profile.

## Pool distinct ElevenLabs accounts

By default the adapter uses `/run/secrets/elevenlabs_key` and needs only speech
to text access. To replace it, append one table per independent account. Each key
also needs access to [subscription usage](https://elevenlabs.io/docs/api-reference/user/subscription/get).
Keep names stable across key rotations. Multiple keys on one shared quota count
as one account. Supply just one of them.

```toml
# Illustrative estimates only. Replace with conservative values for each plan.
[[account]]
name = "studio"
key_file = "/run/secrets/studio_key"
credits_per_hour = 1000
reserve_credits = 2000

[[account]]
name = "archive"
key_file = "/run/secrets/archive_key"
credits_per_hour = 1200
reserve_credits = 500
```

Before uploading any paid audio, the adapter reads each available account's
`character_count` and `character_limit`. It subtracts usage, the optional reserve
(default zero) and the estimated cost rounded up to whole credits. The largest
remaining fraction of the account limit wins. The least recently used account
wins ties. Missing keys, duplicate key values, unreadable balances, negative
projections and accounts in cooldown are skipped. There is no fallback to the
single key when a pool is configured.

Estimate credits per hour from your account usage and [plan pricing](https://elevenlabs.io/pricing/api).
The estimates cannot reserve credits with ElevenLabs or account for delayed
metering or other clients. Set appropriate spending controls at the provider.

One audio job runs at a time across the pool. ElevenLabs counts a mono
[batch transcription](https://elevenlabs.io/docs/overview/capabilities/speech-to-text/)
as one to three concurrent slots depending on duration. Each account waits at
least a second between jobs. On [HTTP 429](https://elevenlabs.io/docs/eleven-api/resources/errors)
the adapter honors `Retry-After` or backs off exponentially from one minute to
one hour. Cooldowns persist in `pool.sqlite3`. An account that fails a balance
check can be skipped before upload. A Scribe POST returning 429 with an explicit
`detail.code` of `rate_limit_exceeded` or `concurrent_limit_exceeded` releases
the claim and refunds the duration for a later attempt. There is no immediate
retry. Unknown rejections and ambiguous responses keep the billing block.

## Logs and recovery

Set `SCRIBE_LOG_LEVEL` to `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`.
Use DEBUG for scan totals and skipped candidates. Logs use UTC, account or
instance aliases, media IDs and short audio hashes. Keep aliases non-sensitive
and Granian access logs off. Health checks verify local file access only.

A Bazarr acknowledgement means queued. The adapter records each translation
before sending it and waits for the indexed result across restarts. If the
connection could not be established, the next scan can retry. A lost reply
leaves the request pending. After an hour it warns about pending translations
or extractions, then daily. Check the job in Bazarr and
Lingarr. Only after confirming it failed or was cancelled, clear that one pending
target to allow a new request on the next eligible scan (example episode 88).

```sh
uv run --locked python -m bazarr_scribe_adapter.app --forget-translation home episode 88 da
```

Use `movie` with the Radarr ID or `episode` with the Sonarr episode ID.
This command cannot release a paid transcription. A confirmed local preflight
failure refunds the automatic duration. Uncertain submissions keep their debit
and block resubmission. Follow [transcript recovery](operations.md#operator-cli)
after checking ElevenLabs usage. Never delete the state directory to retry.

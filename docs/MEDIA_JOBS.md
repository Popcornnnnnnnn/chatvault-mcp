# Private media jobs

Export an authorized local snapshot and inspect each result before saving files. The optional tools run over stdio with a selected profile and the [read-only Companion](COMPANION.md). They never open a client, send a message, install a worker or use the network. Ordinary history tools and their defaults are unchanged.

**Evidence boundary.** A registered profile supports local search, chat transcripts, cached media and voice exports. The fixture publisher for missing originals, supplied voice transcripts, saved stickers and shared notes exists only in a newly created synthetic profile. Each synthetic cache success requires a fresh readback and reports `synthetic_cache_verified=true`. Native support remains unverified. The ordinary `wechat_core_download_original` and `wechat_core_media_operation` tools remain unavailable.

## Try a local export

Run from the checkout with the CLI and Swift toolchain already available. Use this fresh synthetic profile for every example below. The generated observation lasts one hour. No WeChat account or credentials are required.

```sh
work="$(mktemp -d)"
profile="$work/alpha"
swift build --disable-sandbox --package-path companion --scratch-path "$work/build" -c release
helper="$(swift build --package-path companion --scratch-path "$work/build" -c release --show-bin-path)/wechat-companion"
wechat-mcp companion init-demo --profile "$profile" --name alpha --with-media
wechat-mcp companion client-config --profile "$profile" --companion "$helper" --media-tools

profile_media_job() {
  wechat-mcp companion media-job "$1" --profile "$profile" --companion "$helper"
}

target='{"session":"wxid_alice","instance":"demo-alpha","generation":1}'
printf '{"target":%s,"reference":{"source_id":"5302"}}\n' "$target" | profile_media_job info
request="$(printf '{"request":{"target":%s,"method":"chat","format":"md","include_media":true,"idempotency_key":"review-1"}}' "$target")"
job="$(printf '%s\n' "$request" | profile_media_job start | python3 -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')"
printf '{"job_id":"%s","steps":10}\n' "$job" | profile_media_job run
printf '{"job_id":"%s"}\n' "$job" | profile_media_job get
printf '{"job_id":"%s"}\n' "$job" | profile_media_job save
```

This sample reports `partial` because several attachments are missing. Look for `chat.md` and available files in the returned private directory. Each missing item has its own reason. Saving again refuses to overwrite the directory. If the process exits during a copy, retrying `save` on that job reclaims only its recorded private staging directory. A replaced directory or an unexpected file stops recovery. After a completed rename the existing output always wins. To exercise cancellation, use a fresh key, run one step and call `cancel` before the remaining steps. Reopen the same profile and query `get` by job ID.

For an existing **registered** profile, `wechat-mcp companion init-media --profile DIR` creates only the private store. Supply an owner-authorized, [account-bound snapshot](COMPANION.md) and a fresh registration with both `read` and `media` permission. No automatic discovery or client data import occurs. Run `wechat-mcp mcp --connection-profile DIR --companion /absolute/path/to/wechat-companion --media-tools`. The default profile still offers nine tools. The flag adds the two scoped message reads and these ten tools, for 21 total. Opting into the separate [action sandbox](MESSAGE_ACTIONS.md) on a synthetic profile gives 26.

## Stdio and CLI arguments

Pass one JSON object on stdin to `companion media-job OPERATION`. The CLI operations below use the same fields as their MCP counterparts. Use an exact `target` like the one above. A `login` has only `instance` and `generation`. Keep message IDs as positive decimal strings.

| MCP tool | CLI operation | Arguments and effect |
| --- | --- | --- |
| `wechat_media_search` | `search` | `login`, `query` and optional `limit`, `offset`. Search message text, attachment titles and attributable favorites, newest first. No OCR, file-body scan or external index |
| `wechat_media_info` | `info` | `target` and `reference`. Inspect variants, voice transcript origin or note revision and slots |
| `wechat_media_stickers` | `stickers` | `target` with optional `offset` and `limit`. Page the inventory, indicate availability and link duplicate content |
| `wechat_media_sticker_preview` | `preview` | `target` and `sticker_id`. Return up to 256 KiB of verified image bytes as base64 |
| `wechat_media_scan` | `scan` | `target`, optional `offset`, `limit` and `advance`. Apply the owner's rule to a page of up to 100 items and optionally process each eligible item |
| `wechat_media_job_start` | `start` | `request`. Reserve a job with one stable idempotency key |
| `wechat_media_job_run` | `run` | `job_id` and optional `steps`, 1–100. Process bounded batches and return the new state |
| `wechat_media_job_get` | `get` | `job_id` and optional `limit`, `offset`. Inspect progress or a page of outcomes |
| `wechat_media_job_cancel` | `cancel` | `job_id`. Cancel pending work and erase staged files. Completed work retains its result |
| `wechat_media_job_read` | `read` | `job_id`, published `name`, optional byte `offset` and `limit`. Decode base64 and follow `next_offset` until null. Compare the full size and SHA-256 |

Every result identifies `synthetic`, `network_used` and `native_verified`. An unavailable request reports a code. A job reports its own state. Use the original request to recover a lost start receipt. Changing the request under the same key is a conflict. A cancelled, failed or timed-out job keeps its original key. A new manual attempt requires a new key and fresh authorization for any acquisition. A worker can stop after any batch. The next explicit `run` continues from durable progress. No scheduler runs between calls. A paused or waiting job has a reason. The next worker rechecks eligibility and the deadline. Inspection also expires overdue jobs.

During a temporary Companion outage, `get` and `cancel` can use a fresh, matching local registration and snapshot. The local CLI can omit `--companion` for these two operations. A `progress_only=true` response includes the stored state, counts and deadline. It omits file metadata and bytes. Recovery requires the same actor, instance, login generation, permissions and privacy scope. After logout, revocation or registration expiry, access stays closed. Running jobs or saving and reading artifacts requires the full connection.

## Choose a request

Each `request` includes `target`, `idempotency_key`, `method` and optional `timeout_seconds` from 1 to 86,400, default 600. Use a new key for new work. Job output is capped at 128 MiB. A local media item is capped at 50 MiB, with a 10 MiB raw voice limit. Save only reviewed results. Chat exports apply profile exclusions and text redaction. Attachments contain the original bytes and can contain sensitive data.

| Method | Additional fields | Result |
| --- | --- | --- |
| `chat` | `format` of `jsonl` (default), `txt` or `md`. Optional `include_media` | UTF-8 chronological transcript. TXT separates UTC time, message ID, sender, type, text and attachment with tabs and escapes embedded delimiters. Markdown keeps untrusted content literal |
| `media` | `reference`, optional `variant` | Unmodified available bytes. `preview` favors a thumbnail. `normal` and `thumbnail` require their exact variant. `default` selects an available resource. `original` requires a matching HD candidate or a verified fixture original. Check `variant` and `source`. An opaque DAT stays opaque |
| `wav` | `reference` | 16 kHz mono PCM WAV from local voice bytes. A missing decoder yields `codec_unavailable`. Voice stores without a verifiable conversation mapping are unavailable |
| `stickers` | `stickers` as an array of 1–500 distinct IDs or the string `all` | Preserve selected bytes, including GIF frames. A batch reports each missing or invalid file |
| `note` | `reference` including `revision` and optional zero-based `index` | Export the document plus its items or one exact attachment. Optional name and size must match unambiguously |
| `acquire` | `reference` for an exact missing source or note slot | Copy a matching synthetic input to a newly verified private cache entry after owner authorization |

The demo offers a cached file `5300`, a sample video container `5301`, two small image variants `5302` and missing file/video `5303` and `5304`. Use `{"source_id":"5305","revision":1,"index":1}` for the note image. Slot 2 is the video. Slots 0 and 3 intentionally share a name and length. The group `demo_team@chatroom` has a separate image `5401`. Voice references `5002`, `5310` and `5311` demonstrate supplied, local and absent text. No transcription service runs.

## Owner-only decisions

`authorize` binds the entire request to the selected login, current permissions, message and asset proof. It expires in 120 seconds and is consumed once. The example can only populate the private synthetic cache.

```sh
orig="$(printf '{"request":{"target":%s,"method":"acquire","reference":{"source_id":"5302"},"idempotency_key":"original-1"}}' "$target")"
printf '%s\n' "$orig" | profile_media_job authorize
original_job="$(printf '%s\n' "$orig" | profile_media_job start | python3 -c 'import json,sys;print(json.load(sys.stdin)["job_id"])')"
printf '{"job_id":"%s"}\n' "$original_job" | profile_media_job run
printf '{"target":%s,"reference":{"source_id":"5302"}}\n' "$target" | profile_media_job info
```

The second inspection of `5302` should now show a 7,028-byte synthetic original beside the two smaller variants. A thumbnail, a different digest, a replaced input and an expired job cannot create the new cache proof. The result remains `native_verified=false`.

Use `rule` to allow an explicit scan to queue work automatically. Limits are bytes per item. Omitted types default to zero. Each exact conversation needs its own rule. `budget` bounds cumulative successful bytes under that rule. `reserve` keeps at least 16 MiB free, with additional room for staging. Low space pauses work. Changing a rule cancels outstanding work under its prior version. Replacing it with all zeroes disables the rule.

```sh
printf '{"rule":{"target":%s,"image":65536,"file":4096,"note_image":4096,"note_video":2048,"budget":131072}}\n' "$target" | profile_media_job rule
printf '{"target":%s,"advance":true}\n' "$target" | profile_media_job scan
```

With `advance=true`, one call processes the eligible jobs on this page. Follow `has_more` with an increased `offset`. Repeating a scan under the same rule reuses its job IDs. Omit `advance` to queue only, then use `run` on selected jobs. A missing input may still arrive before the deadline. No background scan, network transfer or operating-system service is installed. `save` accepts only a published job ID. It writes verified files into a new owner-only subdirectory of `PROFILE/media-jobs`. Both the job database and saved copies remain private local data. Stop the test processes before removing the disposable workspace. Changing the owner policy invalidates previous job scopes. The CLI discards invalidated staged data immediately and subsequent inspections also enforce expiry and revocation. A copy already saved by the owner remains on disk.

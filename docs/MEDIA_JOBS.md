# Private media jobs

Export an authorized local snapshot and inspect each result before saving files. The optional tools run over stdio with a selected profile and the [read-only Companion](COMPANION.md). They never open a client, send a message, install a worker or use the network. Ordinary history tools and their defaults are unchanged.

**Evidence boundary.** A registered profile supports local search, chat transcripts, cached media and voice exports, [sticker messages and shared notes](#sticker-messages-and-shared-notes). Only a newly created synthetic profile supplies the demo saved-sticker catalog, fixture notes, missing originals and sample transcripts. Each synthetic cache success requires a fresh readback and reports `synthetic_cache_verified=true`. Native support remains unverified. The ordinary `wechat_core_download_original` and `wechat_core_media_operation` tools remain unavailable.

## Portable offline archive

Both `archive export` and `archive verify` require a POSIX system such as macOS or Linux. Export reads an authorized decrypted snapshot. Verification needs only the copied directory and the CLI. Neither command requires Companion, a chat client, a network connection or registration. The separate `import-zip` command reads client-generated ZIPs and cannot restore this directory to a client.

```sh
chatvault-mcp archive export -c snapshot.json --session wxid_alice \
  --since 2026-12-01T00:00:00Z --until 2026-12-31T23:59:59Z -o review
# Copy the entire private directory, preserving permissions. On the other machine:
chatvault-mcp archive verify review
chatvault-mcp archive verify review --json
```

Open **review/index.html** in a browser offline. The static page needs no installed CLI. Search for a contract name and read the latest matching entry first. The timestamp jumps to its message. Open the relative file link for the saved copy. A newer missing revision stays visible even if an older copy opens. The transcript is chronological, with rich cards summarized. The CLI prints the inventory in both modes. With `--json`, inspect `verified`, `counts`, and `attachments` with message number, UTC time, title, status, reason and optional file name, size and SHA-256.

| Status | What the evidence supports |
| --- | --- |
| `original` | A document matches its message checksum and passes a basic format check (UTF-8 TXT, PDF, DOCX, XLSX or PPTX), or decoded HD image bytes match the declared length and digest. No guarantee of app compatibility, provenance or file safety. |
| `preview_only` | A readable PNG, JPEG or GIF is included. The original could not be established. |
| `missing` | The indexed paths are absent under an accessible local cache root. This says nothing about other devices or servers. |
| `unknown` | `forward_contents_unchecked` means the inner attachments of a merged forward could not be checked, even if the text mentions a picture. Other reasons include missing identity or index evidence, unavailable cache, unreadable bytes and unsupported media such as voice, video and stickers. A checksum-matched file of unconfirmed format is preserved as `.bin`. |

Use an exact session ID. Both bounds are optional and inclusive. Dates without a zone use local time, with date-only values at midnight. With no bounds the whole visible snapshot session is selected, excluding separate recall archives. Narrow the range if it exceeds 5,000 messages, 16 MiB of manifest or 128 MiB of copied files. Individual reads are capped at 50 MiB. See [input selection](CONFIG.md#portable-archive-inputs).

**Windows is unsupported for both export and verification.** Both commands require POSIX owner-only permissions. Export creates the directory with mode `0700` and files with mode `0600`. On the receiving machine, the user running verification must own the directory and files, with no group or other access. Preserve permissions when copying.

Text is filtered and redacted but **copied bytes are unredacted and the archive is unencrypted**. Protect it in transit. Verification checks `manifest.json`, regenerates the expected page, and compares file hashes. It rejects unsafe links, extra entries and changed files with nonzero exit status. A successful check validates the copy, including any documented gaps. It cannot authenticate a maliciously replaced bundle. Open only trusted copies. No downloads, recovery or write-back occur.

## Try a local export

Run from the checkout with the CLI and Swift toolchain already available. Use this fresh synthetic profile for every example below. The generated observation lasts one hour. No Desktop Chat 4.x account or credentials are required.

```sh
work="$(mktemp -d)"
profile="$work/alpha"
swift build --disable-sandbox --package-path companion --scratch-path "$work/build" -c release
helper="$(swift build --package-path companion --scratch-path "$work/build" -c release --show-bin-path)/wechat-companion"
chatvault-mcp companion init-demo --profile "$profile" --name alpha --with-media
chatvault-mcp companion client-config --profile "$profile" --companion "$helper" --media-tools

profile_media_job() {
  chatvault-mcp companion media-job "$1" --profile "$profile" --companion "$helper"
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

For an existing **registered** profile, `chatvault-mcp companion init-media --profile DIR` creates only the private store. Supply an owner-authorized, [account-bound snapshot](COMPANION.md) and a fresh registration with both `read` and `media` permission. No automatic discovery or client data import occurs. Run `chatvault-mcp mcp --connection-profile DIR --companion /absolute/path/to/wechat-companion --media-tools`. The default profile still offers nine tools. The flag adds the two scoped message reads and these ten tools, for 21 total. Opting into the separate [action sandbox](MESSAGE_ACTIONS.md) on a synthetic profile gives 26.

## Stdio and CLI arguments

Pass one JSON object on stdin to `companion media-job OPERATION`. The CLI operations below use the same fields as their MCP counterparts. Use an exact `target` like the one above. A `login` has only `instance` and `generation`. Keep message IDs as positive decimal strings.

| MCP tool | CLI operation | Arguments and effect |
| --- | --- | --- |
| `wechat_media_search` | `search` | `login`, `query` and optional `limit`, `offset`. Search message text, attachment titles and attributable favorites, newest first. No OCR, file-body scan or external index |
| `wechat_media_info` | `info` | `target` and `reference`. Inspect variants, voice transcript origin or note revision and slots |
| `wechat_media_stickers` | `stickers` | `target` with optional `offset` and `limit`. Use `inventory` of `saved` (default, demo only) or `chat` (visible sticker messages) |
| `wechat_media_sticker_preview` | `preview` | `target`, `sticker_id` and the same `inventory` as the list. Return up to 256 KiB of verified image bytes as base64 |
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
| `stickers` | `stickers` as an array of 1–500 distinct IDs or the string `all` | Export from the demo saved catalog. Keep GIF frames and report each missing or invalid file |
| `chat_stickers` | `stickers` as an array of 1–500 distinct message IDs or the string `all` | Export visible sticker messages in the selected conversation, with per-item results |
| `note` | `reference` including `revision` and optional zero-based `index` | Export the document plus its items or one exact attachment. Optional name and size must match unambiguously |
| `acquire` | `reference` for an exact missing source or note slot | Copy a matching synthetic input to a newly verified private cache entry after owner authorization |

The demo offers a cached file `5300`, a sample video container `5301`, two small image variants `5302` and missing file/video `5303` and `5304`. Use `{"source_id":"5305","revision":1,"index":1}` for the note image. Slot 2 is the video. Slots 0 and 3 intentionally share a name and length. The group `demo_team@chatroom` has a separate image `5401`. Voice references `5002`, `5310` and `5311` demonstrate supplied, local and absent text. No transcription service runs.

## Sticker messages and shared notes

Use an authorized snapshot with `read` and `media` grants. The following examples use the helper above. Substitute your selected target and message IDs. The demo catalog IDs such as `blink` belong to a separate inventory. A snapshot without type-47 messages returns an empty chat inventory.

```sh
printf '{"target":%s,"inventory":"chat","limit":20}\n' "$target" | profile_media_job stickers
printf '{"target":%s,"inventory":"chat","sticker_id":"8002"}\n' "$target" | profile_media_job preview
printf '{"request":{"target":%s,"method":"chat_stickers","stickers":["8002","8004"],"idempotency_key":"images-1"}}\n' "$target" | profile_media_job start

info="$(printf '{"target":%s,"reference":{"source_id":"8000"}}\n' "$target" | profile_media_job info)"
revision="$(printf '%s\n' "$info" | python3 -c 'import json,sys; print(json.load(sys.stdin)["revision"])')"
# Omit index for the full document and its attachments.
printf '{"request":{"target":%s,"method":"note","reference":{"source_id":"8000","revision":%s,"index":0},"idempotency_key":"note-1"}}\n' "$target" "$revision" | profile_media_job start
```

Advance each job with `run`, inspect `get`, then use `read` or the owner's `save`. The MCP equivalents accept the same arguments. Keep each returned `job_id` separate.

- **Chat stickers.** The list shows one entry per visible sticker message with a positive server ID, oldest first. Repeated messages retain their IDs. `same_reference_as` links to the first matching message digest. `cache_candidate` means a matching local index or cache entry exists. Preview and export separately check exact message identity, byte length when supplied, digest and image structure. They support plain PNG, JPEG and GIF up to 8 MiB, preserve GIF frames and enforce the 256 KiB preview limit. A chat occurrence gives no evidence of saved status.
- **Notes.** `info` reads type-24 app messages containing a direct or XML-escaped record with up to 1,000 blocks and 65,536 body characters. It returns the filtered title, joined text and ordered non-text slots. `block_index` refers to the original block position. Use the returned `index` to select an attachment. The numeric `revision` identifies this local message snapshot. It is independent of any client revision number. Ambiguous optional name or size hints fail. A changed note invalidates an in-progress job.
- **Files.** The note document is a JSON projection. Binary export requires full MD5 and length from the record plus a unique matching candidate in the existing local media index or conversation image cache. Files use generated `.bin` names. Images use the supported plain formats above, and video requires a recognized MP4 container. Unsupported slots, missing bytes and failed checks have separate item outcomes. Only a successful export establishes the artifact size and SHA-256. The reader never follows a URL, opens a path supplied in the message or downloads missing data.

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

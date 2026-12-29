# Group join from QR images

`auto_join_group` is an opt-in desktop workflow for joining WeChat groups from QR codes shared in allowlisted chats. ChatVault keeps its default read-only behavior and 50-tool MCP catalog unchanged until you explicitly enable this rule.

ChatVault handles local image lookup, QR recognition, request-message templates, duplicate and crash-safe state, event logs, and loopback webhooks. Driving the official WeChat client is delegated to a local **desktop adapter command** that you configure. The adapter receives a JSON request on stdin and replies with a JSON result on stdout; this keeps platform UI automation separate from the archive and lets the same workflow use any WeChat 4.x Windows adapter.

## Configuration

Add `auto_join_group` to `config.json` (see `config.example.json` for all fields):

```json
{
  "auto_join_group": {
    "enabled": true,
    "monitor_groups": ["Demo source group"],
    "apply_reason": "Hi, I'd like to join the project discussion as {sender}.",
    "auto_submit": true,
    "deduplicate": true,
    "adapter_cmd": "powershell -NoProfile -File C:\\path\\to\\group_join_adapter.ps1",
    "qr_decoder_cmd": ""
  }
}
```

- `enabled` defaults to `false`; enabling requires `monitor_groups` and `adapter_cmd`.
- `monitor_groups` is an allowlist of exact group display names or local `@chatroom` IDs. Missing or ambiguous names stop that cycle with an error instead of guessing another chat.
- `apply_reason` supports `{source_group}`, `{source_session}`, `{sender}`, `{date}`, `{time}`, and `{qr_digest}`. Unknown fields, attribute/index access, and conversion flags are rejected at startup. The rendered message is trimmed to 200 characters.
- `auto_submit` is passed to the adapter. `false` asks the adapter to fill the join form without submitting; `true` lets it submit once.
- `deduplicate` (default `true`) uses a SHA-256 digest of the decoded invite link. Once a code has been submitted or reported with a terminal status it is not resubmitted.
- `adapter_cmd` is parsed with `shlex` (no shell redirection) and receives one JSON object on stdin. `CHATVAULT_GROUP_JOIN_ADAPTER_CMD` overrides it.
- `qr_decoder_cmd` optionally replaces the built-in OpenCV decoder. Install the optional extra with `pip install "popcornnn-chatvault-mcp[qr]"` for OpenCV, or use a decoder such as `python C:\path\to\decode_qr.py`. `CHATVAULT_GROUP_JOIN_QR_DECODER_CMD` overrides it.
- `group_qr_patterns` optionally overrides the default WeChat group-invite URL patterns; unrelated images and QR codes are ignored.
- `webhook_url` must be loopback (`http://127.0.0.1:...`, `localhost`, or `[::1]`). Events are also appended to `event_log` (default: `group-join-events.jsonl` beside the state file).
- `state_path` defaults to `<decrypted_dir>/group-join-state.json`; `backfill_seconds` defaults to `0` on cold start.

The event log and state contain only metadata and digests; the raw invite link is sent only to the adapter.

## Running it

One-shot check (useful before enabling a background `sync --watch`):

```sh
chatvault-mcp group-join check --config ~/.config/chatvault-mcp/config.json --dry-run --json
chatvault-mcp group-join check --json
chatvault-mcp group-join state --json
```

`sync --watch` starts the watcher automatically when `auto_join_group.enabled` is true in the selected config. It scans image messages in the allowlisted chats after each sync cycle. If the message arrives before the local image, the scanner keeps its place for up to 60 seconds, including across restarts. It checks again during sync and idle fallback sweeps, then reports `image_unavailable` once on expiry. This retry only covers missing local files and never repeats a decoder or adapter call. Keep `--fallback-interval` below 60 seconds to allow idle retries. Only type-3 image messages are considered, and unrelated images/QR codes do not create events.

`GET /api/group-join/state` returns the recent recorded outcomes and non-secret configuration summary. It uses the existing REST Bearer token and loopback guard.

## Adapter protocol

Request on stdin (`wechat.core.group_join.request.v1`):

```json
{
  "schema": "wechat.core.group_join.request.v1",
  "action": "join_group",
  "qr_content": "https://weixin.qq.com/g/...",
  "qr_content_kind": "group_invite",
  "reason": "Hi, I'd like to join the project discussion as Alice.",
  "auto_submit": true,
  "source_session": "123@chatroom",
  "source_display_name": "Demo source group",
  "source_server_id": 42,
  "sender": "Alice",
  "dedup_key": "<sha256>"
}
```

Result on stdout (`wechat.core.group_join.result.v1`):

```json
{
  "status": "pending",
  "submitted": true,
  "group_name": "Project discussion",
  "message": "request submitted; waiting for approval",
  "retryable": false
}
```

Accepted `status` values: `joined`, `pending`, `already_member`, `expired`, `full`, `not_group`, `unclear`, `failed`. Exit `0` and print exactly one JSON object. A non-zero exit, timeout, or invalid JSON is treated as `unclear` — the workflow stops and reports it without resubmitting. A spawn failure (executable not found) is recorded as `adapter_unavailable` and may be retried for a later message. `retryable: true` is honored only when `submitted` is also `false`; submitted or unclear outcomes are never resubmitted.

The adapter should use the official client's own QR recognition / join dialog and respect the normal approval flow and OS security controls. A Windows adapter can use UI Automation, WeChat's context menu (**Recognize QR Code in Image**), and the join dialog. Do not click or submit blindly if the client state is ambiguous; return `unclear`.

## Outcome and deduplication rules

- The workflow persists `submitting` **before** invoking the adapter. If the process crashes mid-call, the next run reports `unclear` and never repeats the click for the same code.
- Terminal statuses (`joined`, `pending`, `already_member`, `expired`, `full`, `not_group`, `unclear`, `failed`) are skipped for the same code when `deduplicate` is true.
- Unclear outcomes are deliberately terminal: fix the client state and inspect `group-join state` before removing that digest from the state file if a manual retry is required.
- A webhook delivery failure is reported in the event (`webhook_delivered: false`) but does not cause a second join attempt.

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
    "auto_submit": false,
    "deduplicate": true,
    "adapter_cmd": "powershell -NoProfile -File C:\\path\\to\\group_join_adapter.ps1",
    "qr_decoder_cmd": ""
  }
}
```

- `enabled` defaults to `false`; enabling requires `monitor_groups` and `adapter_cmd`.
- `monitor_groups` is an allowlist of exact group display names or local `@chatroom` IDs. Missing or ambiguous names stop that cycle with an error instead of guessing another chat.
- `apply_reason` supports `{source_group}`, `{source_session}`, `{sender}`, `{date}`, `{time}`, and `{qr_digest}`. Unknown fields, attribute/index access, and conversion flags are rejected at startup. The rendered message is trimmed to 200 characters.
- `auto_submit` is passed to the adapter and defaults to `false`. `false` asks the adapter to fill the join form without submitting; `true` lets it submit once. ChatVault 0.13.0 and earlier default to `true`, so set the value explicitly on those versions.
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
  "auto_submit": false,
  "source_session": "123@chatroom",
  "source_display_name": "Demo source group",
  "source_server_id": 42,
  "sender": "Alice",
  "dedup_key": "<sha256>",
  "image_path": "C:\\Users\\Alice\\.local\\share\\chatvault-mcp\\images\\qr.png"
}
```

`image_path` is the locally decoded source image path (optional for older adapters). It is local-only: it is sent to the adapter on stdin and is not recorded in state, events, or webhooks.

Result on stdout (`wechat.core.group_join.result.v1`):

```json
{
  "status": "pending",
  "submitted": false,
  "group_name": "Project discussion",
  "message": "join form ready; auto_submit=false",
  "retryable": false
}
```

Accepted `status` values: `joined`, `pending`, `already_member`, `expired`, `full`, `not_group`, `unclear`, `failed`. Exit `0` and print exactly one JSON object. A non-zero exit, timeout, or invalid JSON is treated as `unclear` — the workflow stops and reports it without resubmitting. A spawn failure (executable not found) is recorded as `adapter_unavailable` and may be retried for a later message. `retryable: true` is honored only when `submitted` is also `false`; submitted or unclear outcomes are never resubmitted.

The adapter should use the official client's own QR recognition / join dialog and respect the normal approval flow and OS security controls. A Windows adapter can use UI Automation, WeChat's context menu (**Recognize QR Code in Image**), and the join dialog. Do not click or submit blindly if the client state is ambiguous; return `unclear`.

### Bundled Windows reference adapter

The repository ships `adapters/windows/group_join_adapter.ps1`, a Windows PowerShell 5.1+ adapter built for WeChat 4.x. Testing on Windows 11 with WeChat 4.2.2 covered QR extraction. Form checks used synthetic controls. A real group application form and submission remain unverified. It needs a logged-in desktop WeChat session on the same interactive desktop as ChatVault, plus the built-in Windows OCR languages (English and/or Simplified Chinese). Configure it with the full path to the script:

```json
{
  "auto_join_group": {
    "enabled": true,
    "monitor_groups": ["Demo source group"],
    "auto_submit": false,
    "adapter_cmd": "powershell -NoProfile -ExecutionPolicy Bypass -File C:\\path\\to\\adapters\\windows\\group_join_adapter.ps1"
  }
}
```

It performs only official-client UI steps:

1. Finds the logged-in WeChat main window and restores it if hidden in the tray.
2. Stages the decoded source image (`image_path`) in **File Transfer / 文件传输助手** via the clipboard, then locates the newly rendered QR image on screen.
3. Opens the image's context menu (**Open in new window**), then the viewer's **Extract QR code / 识别图中二维码** action.
4. Reads the resulting WeChat join page/dialog with Windows OCR, fills the rendered `reason` into the request-message field, and, when `auto_submit` is true, clicks the join/apply button once and reads the confirmation.

The workflow uses preview mode when `auto_submit` is omitted. On ChatVault 0.13.0 and earlier, set `auto_submit: false` explicitly. The Windows adapter requires a JSON boolean in the request. In preview mode it only fills a single, labeled, empty, writable Windows UI Automation field on a separate recognized join surface. A verified fill returns `pending` with `submitted: false`. If the form or field cannot be confirmed, expect `unclear` and review manually. This can include WeChat versions that do not expose an accessible edit control.

Expired, full, already-member, pending-approval, busy and failure pages are mapped to the matching adapter statuses; when the outcome cannot be confirmed after a click it returns `unclear` rather than retrying. Set `CHATVAULT_GROUP_JOIN_ADAPTER_DEBUG=1` to write step diagnostics to stderr (stdout remains one JSON result).

Even a preview attempts to send the image to File Transfer. Keep that conversation visible in the sidebar, avoid other chats with the same name, and do not interact with the desktop during a run. OCR checks the sidebar and chat header but cannot authenticate a recipient. If recognition fails or focus changes, inspect the chat and any unsent draft before retrying. Use `group-join state` to inspect outcomes. The adapter closes only its own leftover image viewer / embedded WeChat web view at startup; it never closes the main WeChat window.

## Outcome and deduplication rules

- The workflow persists `submitting` **before** invoking the adapter. If the process crashes mid-call, the next run reports `unclear` and never repeats the click for the same code.
- Terminal statuses (`joined`, `pending`, `already_member`, `expired`, `full`, `not_group`, `unclear`, `failed`) are skipped for the same code when `deduplicate` is true.
- Unclear outcomes are deliberately terminal: fix the client state and inspect `group-join state` before removing that digest from the state file if a manual retry is required.
- A webhook delivery failure is reported in the event (`webhook_delivered: false`) but does not cause a second join attempt.

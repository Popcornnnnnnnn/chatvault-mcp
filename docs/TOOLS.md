# FastMCP & REST API Reference

The default FastMCP server exposes 48 tools, or 38 with `--core-only`. The optional [connection profile](#connection-profile) has its own smaller catalog. The REST API is independent of both.

> **API compatibility (v0.8.0):** Following the brand rename to **ChatVault MCP** (`chatvault-mcp` / `chatvault_mcp`), all legacy MCP tool names (`wechat_core_*`, `wechat_*`, `wechat_desktop_*`, `wechat_social_*`, `wechat_sandbox_*`), resource URIs (`wechat-core://`), response schemas (`wechat.*`), MCP server IDs, and upstream Desktop Chat 4.x client paths remain unchanged for backward API compatibility.

[Project maintenance](MAINTENANCE.md) is available through the owner CLI and native window only. No tool can use those controls to clear caches, perform version checks or grant itself permissions.

## Native window status

The [explicit desktop check](COMPANION.md#native-window-check) has a separate stdio entry point. `chatvault-mcp companion window-status --app "$desk" --stdio` lists only `wechat_window_status`. It accepts `{}`, returns `wechat.window-survey.v1` and reports process and window counts only when the observations are consistent. Account count remains unknown. No standard, profile, REST or HTTP catalog gains this tool.

## Session counts

The separate [session totals command](COMPANION.md#session-totals-for-one-account) exposes one zero-argument stdio tool, `wechat_session_counts`. On success, `wechat.session-counts.v1` reports `state=observed`, the snapshot modification time in Unix seconds (`snapshot_at`), all `SessionTable` rows (`sessions`), rows with a positive unread count (`unread_sessions`) and the sum of unread counts (`unread_messages`). Counts may differ from a Dock badge or the number of visible chats.

An unavailable read omits all totals and supplies an error code. A pinned source with an empty output directory returns `state=unavailable`, `code=awaiting_snapshot` and `source_updated_at`. This Unix timestamp is the latest file modification time of the selected database and its nonempty write-ahead log. It cannot establish a login, a new message or an empty account. A matching publication becomes readable on the next call after verification. Neither the tool nor its caller can select a different source, browse content or send messages. The server returns `native_verified=false` and `external_dispatch=false`.

## Visible list observation

The [one-time owner observation](COMPANION.md#one-time-visible-list-observation) exposes only `wechat_visible_sessions` with no parameters. It returns `wechat.visible-sessions.v1` with `scope=visible_rows_only`, `visible_rows`, `red_badges`, `observed_at` and `expires_at`. An expired or revoked observation omits the counts. Repeating the request cannot refresh the sample. No existing server catalog or session snapshot is changed.

## Connection profile

Select one private profile with `mcp --connection-profile DIR`. The [operator guide](COMPANION.md) covers stdio, Streamable HTTP, registration and revocation. These nine tools form the default scoped registry. Resolve a name first, then supply the exact conversation ID to the other tools. Local results include `source=local_snapshot` and `live=false`. A policy denial returns a redacted error envelope with a stable `code`.

| Tool | Parameters | Result |
| --- | --- | --- |
| `wechat_core_health` | None | Connection and snapshot states, negotiated protocol, grants, source and filtered instance diagnostics |
| `wechat_core_instances` | None | Current registrations visible to the profile, including logged-out, disconnected and incompatible entries |
| `wechat_core_resolve_session` | `query`, optional `limit` (1–100) | Rank permitted snapshot contacts and conversations. A tied name yields stable candidates and no chosen session, even at limit 1 |
| `wechat_core_resolve_instance` | `session`, optional `capability` (read, media or events), `instance` and `generation` | Exact route and temporary handle. Multiple eligible matches produce `ambiguous_instance` |
| `wechat_core_messages` | `session`, optional `limit`, `cursor`, `latest`, `compact`, `since`, `until`, `type_`, `sender`, `order` | Stable snapshot ordering with a decimal `server_id_str` for exact selection |
| `wechat_core_context` | `session`, `server_id` (decimal string or integer), optional `before`, `after` | Local context around a unique message |
| `wechat_core_search` | `session`, `query`, optional `limit`, `cursor`, `since`, `until`, `type_`, `sender` | Local matches confined to the specified conversation |
| `wechat_core_media_status` | `group`, `source_server_id` | Availability and provenance under the media grant. No export or download |
| `wechat_core_events` | `group`, optional `cursor`, `limit`, `wait_seconds` (0–30), event `handle` | Up to 100 change hints, next cursor or an explicit gap |

Subscribe to `wechat-core://events/{group}` using a percent-encoded identifier. A resource notification signals that the head changed. Re-read `wechat_core_events` with the last processed cursor. Persist `next_cursor` after processing. Cancel idle requests with MCP cancellation or end a subscription with `resources/unsubscribe`. Resubscribe after reconnecting or changing permissions.

The profile's opaque event cursors are separate from legacy numeric journal cursors and from message page cursors. A gap returns no events, a null `next_cursor`, a reason and `resume_cursor` for explicit recovery at the earliest retained position. Silent rewind and automatic account switching are disabled.

With `--message-tools`, the scoped server also offers `wechat_core_sessions` and `wechat_core_message_count`. The [offline action guide](MESSAGE_ACTIONS.md) describes these reads and the five extra `wechat_sandbox_*` tools on an explicitly configured synthetic stdio server. A standard server has no action sandbox.

An initialized profile can enable [ten scoped media tools](MEDIA_JOBS.md#stdio-and-cli-arguments) with `--media-tools` over stdio. These add search, inspection, sticker previews, a rule scan and durable job management. The server exposes 21 tools including scoped message reads, or 26 with an explicitly configured action sandbox. The standard server keeps its existing catalog. Native downloads remain closed.

The [social tool reference](SOCIAL.md#tool-reference) lists the optional `wechat_social_*` tools. With `--social-tools` a registered profile lists 21 tools in total and an initialized synthetic profile lists 24. With `--social-sandbox` the demo lists 27, or 44 alongside both the message sandbox and media jobs. Each of these options requires an explicit Companion and stdio. The terminal picker and ZIP save command stay local to the owner.

See the [desktop catalog](DESKTOP.md#read-only-stdio-tools) for the eight optional `wechat_desktop_*` reads. A connection profile with `--desktop-tools` alone lists 17 tools. Add this count independently of other optional catalogs. The flag requires stdio, an initialized workspace and a trusted companion. No tool here changes rules, reveals amounts or advances a rehearsal.

## Core FastMCP Tools (38 Tools)

All tool outputs conform to `wechat.core.v1` envelopes (or redacted `wechat.core.error.v1` error envelopes).

For media, decoded images, WAV files and Moments exports, follow the path in the result. The exporter separates different sources and content versions under the configured output directory. It checks existing bytes before reuse and preserves earlier files. A snapshot with no bound media directory cannot search the user's other account caches. These output protections do not isolate shared databases. Use the [local storage check](MAINTENANCE.md#compare-two-storage-configurations) for that comparison.

| Tool Name | Parameters | Description | Output Schema |
|---|---|---|---|
| `wechat_core_health` | None | Reports live DB availability, active capabilities, send adapter scope, and outbound queue counts. | `wechat.core.v1` health dictionary |
| `wechat_core_sessions` | `limit: int = 100`, `offset: int = 0`, `refresh: bool = False`, `query: str = ""`, `is_group: bool?`, `unread_only: bool = False`, `since: int?` | Lists conversation sessions with optional text/group/unread/recency filters, message counts, and freshness. | `sessions: list[dict]`, `total`, `has_more` |
| `wechat_core_stats` | `refresh: bool = False` | Counts total chats, messages, contacts, shard count, and time bounds. | `chats`, `messages`, `contacts`, `shard_count` |
| `wechat_core_sync_history` | None | Refreshes snapshot reader without advancing event cursors. | `status: "synced"`, `refresh_performed: True` |
| `wechat_core_contacts` | `query: str = ""`, `limit: int = 50`, `refresh: bool = False`, `offset: int = 0` | Searches local contact directory by nickname, remark, or alias. | `contacts: list[dict]`, `total`, `has_more` |
| `wechat_core_group_members` | `group: str` (req), `limit: int = 100`, `offset: int = 0`, `refresh: bool = False` | Reads stored group member rows from `contact.db` (`chat_room` + `chatroom_member`). | `group`, `owner`, `members: list[dict]`, `total`, `unresolved_count` |
| `wechat_core_resolve_session` | `query: str` (req), `limit: int = 10`, `refresh: bool = False` | Resolves a fuzzy name, remark, alias, or wxid into ranked session candidates with ambiguity detection (enforces `PrivacyPolicy`). | `found`, `ambiguous`, `session`, `display_name`, `candidates: list[dict]` |
| `wechat_core_messages` | `session: str` (req), `since: int = 0`, `until: int?`, `limit: int = 50`, `cursor: str?`, `refresh: bool = False`, `offset: int = 0`, `order: str = "asc"`, `latest: bool = False`, `compact: bool = False`, `sender: str?`, `max_chars: int?`, `type_: int?`, `include_recalls: bool = True` | Retrieves paged conversation messages (supports `latest=True`, `compact=True` XML summaries, sender filter, time bounds, `max_chars` budget, and silent in-place recall restoration via `include_recalls=True`; enforces `PrivacyPolicy`). | `messages: list[dict]`, `count`, `has_more`, `next_cursor` |
| `wechat_core_context` | `session: str` (req), `server_id: int?`, `around_time: int?`, `before: int = 10`, `after: int = 10`, `compact: bool = True`, `refresh: bool = False`, `include_recalls: bool = True` | Fetches chronological messages immediately before and after a `server_id` or timestamp anchor with optional in-place recall restoration (`include_recalls=True`; enforces `PrivacyPolicy`). | `found`, `messages: list[dict]`, `count`, `anchor_index`, `before_count`, `after_count` |
| `wechat_core_unread` | `limit: int = 20`, `preview_messages: int = 3`, `compact: bool = True`, `include_groups: bool = True`, `refresh: bool = False` | Summarizes unread sessions with optional compact previews of the latest messages in one call (enforces `PrivacyPolicy`). | `unread_sessions: list[dict]`, `total_unread_sessions`, `total_unread_messages`, `has_more` |
| `wechat_core_dossier` | `contact: str` (req), `days: int = 90`, `max_messages: int = 100`, `format: str = "markdown"`, `refresh: bool = False` | Compiles an offline pre-meeting contact dossier across DMs, shared groups, Moments, recalls, and Favorites (enforces `PrivacyPolicy`). | `found`, `contact`, `format`, `markdown` or structured dossier dict |
| `wechat_core_favorites` | `query: str?`, `fav_type: str?`, `tag: str?`, `limit: int = 20`, `offset: int = 0`, `refresh: bool = False` | Lists or searches parsed Favorites (`favorite.db`) with CDN/auth keys stripped and `PrivacyPolicy` filtering. | `available`, `favorites: list[dict]`, `total`, `has_more` |
| `wechat_core_timeline` | `session_type: str = "all"`, `since: int?`, `until: int?`, `query: str?`, `limit: int = 50`, `order: str = "desc"`, `cursor: str?`, `redact: bool = False`, `refresh: bool = False`, `include_recalls: bool = True` | Cross-session chronological timeline across DMs/groups with opaque cursor pagination, `PrivacyPolicy` filtering, in-place recall restoration (`include_recalls=True`), and optional PII/secret redaction. | `messages: list[dict]`, `count`, `has_more`, `next_cursor`, `meta` |
| `wechat_core_recalls` | `session: str?`, `since: int?`, `limit: int = 50`, `offset: int = 0`, `refresh: bool = True`, `compact: bool = True` | Lists withdrawn messages preserved by the anti-recall archive (`compact=True` summarizes XML & strips internal CDN URLs and local paths). | `recalls: list[dict]`, `total`, `freshness` |
| `wechat_core_recall_stats` | None | Summarizes recall coverage, indexed messages, tip vs diff counts. | `total`, `indexed_messages`, `tip`, `diff` |
| `wechat_core_search` | `query: str` (req), `session: str` (req), `since: int = 0`, `until: int?`, `limit: int = 20`, `refresh: bool = False`, `cursor: str?`, `offset: int = 0`, `type_: int?`, `sender: str?`, `compact: bool = False` | Searches decoded messages within a specific session with time/type/sender filters, compact snippets, and offset/cursor pagination. | `results: list[dict]`, `matches`, `offset`, `has_more`, `next_cursor` (plus `messages` when `compact=False`) |
| `wechat_core_search_all` | `query: str` (req), `since: int = 0`, `until: int?`, `limit: int = 20`, `cursor: str?`, `refresh: bool = False`, `include_index: bool = False`, `offset: int = 0`, `type_: int?`, `sender: str?`, `compact: bool = False` | Searches decoded messages across all authorized chat history (ordered by session recency), and optionally Favorites + multimodal FTS5 index (`include_index=True`). | `results: list[dict]`, `scanned`, `matches`, `offset`, `has_more`, `next_cursor`, optional index/favorite hits |
| `wechat_core_import_zip` | `zip_path: str` (req), `session_name: str?` | Imports a Desktop Chat 4.1.13+ merge-forward ZIP archive safely into the configured private SQLite archive (`imported_archive_path` or `<runtime_dir>/imported/imported.sqlite`). | `status`, `archive_db_path`, `media_dir`, `sessions`, `imported`, `deduplicated`, `attachments_extracted` |
| `wechat_core_imported_search` | `query: str` (req), `session: str?`, `limit: int = 50`, `redact: bool = False` | Searches imported forward-ZIP archives (read-only) with `PrivacyPolicy` filtering and optional PII/secret redaction. | `results: list[dict]`, `count`, `total`, `archive_present`, `redacted` |
| `wechat_core_moments` | `limit: int = 20`, `offset: int = 0`, `user: str?`, `since: int = 0`, `until: int?`, `refresh: bool = False` | Reads paged Moments posts from decrypted snapshot. | `posts: list[dict]`, `total`, `has_more` |
| `wechat_core_moments_search` | `query: str` (req), `limit: int = 20`, `offset: int = 0`, `user: str?`, `refresh: bool = False` | Searches Moments posts by text or author. | `posts: list[dict]`, `matches`, `has_more` |
| `wechat_core_moments_image_export` | `tid: int` (req), `media_id: str?`, `quality: str = "full"`, `refresh: bool = False` | Exports or ISAAC-64 decrypts a Moments photo/video to a private (`0600`) file. | `wechat.core.v1` (`status`, `path`, `format`) |
| `wechat_core_moments_cache_export` | `limit: int = 10`, `refresh: bool = False` | Exports recent photos/videos from the selected account's local cache. | `exported: list[dict]`, `count`. Missing source gives `status=unavailable`. Publication failures include `failed_count` and `partial` or `unavailable`. |
| `wechat_core_refresh` | None | Refreshes group history and discovery journal without sending. | `refreshed: True`, `new_events`, `status: "synced"` |
| `wechat_core_events` | `group: str` (req), `cursor: str?`, `limit: int = 100`, `refresh: bool = False` | Polls durable events from `EventJournal` with resumable cursor. | `wechat.core.events.v1`, `events: list`, `next_cursor` |
| `wechat_core_media_status` | `group: str` (req), `source_server_id: str` (req), `refresh: bool = False`, `verify_after_open: bool = False` | Resolves local `hardlink.db` / `VoiceInfo` / disk availability and container encryption type. | `media_bytes_available`, `encrypted_container`, `resources`, `acquisition_plan` |
| `wechat_core_media_inbox` | `session: str = ""`, `since: int = 0`, `until: int?`, `limit: int = 50`, `refresh: bool = False` | Lists media messages missing verified local originals. | `items: list[dict]`, `total` |
| `wechat_core_download_original` | `session: str` (req), `source_server_id: str` (req) | Not implemented in local-only `chatvault-mcp` (returns `NotImplementedError`). | `wechat.core.error.v1` (`NotImplementedError`) |
| `wechat_core_media_operation` | `operation_id: str` (req), `refresh: bool = False` | Not implemented in local-only `chatvault-mcp` (returns `NotImplementedError`). | `wechat.core.error.v1` (`NotImplementedError`) |
| `wechat_core_media_retention` | `session: str = ""`, `since: int = 0`, `until: int?`, `limit: int = 50`, `refresh: bool = False`, `retention_seconds: int = 604800` | Lists missing local originals with arrival age and `expired` / `expiring_soon` / `within_window` hints. | `items: list[dict]`, `total`, `expired` |
| `wechat_core_media_export` | `resource_id: str` (req), `session: str` (req), `source_server_id: str` (req), `refresh: bool = False` | Copies unchanged local media bytes to private `media_export_dir` (`0600`). | `wechat.core.media.export.v1`, `exported_path`, `sha256`, `size` |
| `wechat_core_audio_derive` | `resource_id: str` (req), `session: str` (req), `source_server_id: str` (req), `refresh: bool = False`, `transcribe: bool = False` | Decodes local SILK v3 (`pilk`) or `OPUS_RAW_V1` (`libopus`) `VoiceInfo` audio to 16 kHz PCM WAV; optionally runs local STT (`transcribe=True`). | `wechat.core.media.audio-derivation.v1`, `wav_path`, `codec`, `duration_ms`, optional `transcript` |
| `wechat_core_image_derive` | `resource_id: str` (req), `session: str` (req), `source_server_id: str` (req), `refresh: bool = False`, `ocr: bool = False`, `ocr_backend: str = "auto"` | Decodes plain, legacy XOR, V1, or V2 DAT images without mutating the source file or exposing keys; optionally runs local OCR (`ocr=True`). | `wechat.core.media.image-derivation.v1`, `image_path`, `format`, `width`, `height`, optional `ocr_text` |
| `wechat_core_send_text` | `body: str` (req), `idempotency_key: str` (req), `target: str` (req), `draft_only: bool = False`, `display_name: str = ""` | Sends or stages text via an explicitly configured adapter. Requires a nonblank key. Keep the same key on subsequent inspection. | `status`, `state`, `operation_id`, `receipt`, `deduplicated`, optional `draft_only`. Hold `unknown` and `submitted` without replay |
| `wechat_core_reply_quote` | `body: str` (req), `idempotency_key: str` (req), `source_server_id: str` (req), `target: str` (req) | Native quote submission is unavailable. Do not downgrade to plain text. | `wechat.core.error.v1` (`NotImplementedError`) |
| `wechat_core_operation_get` | `idempotency_key: str` (req) | Reads the scoped operation and up to ten recent attempts without sending. | `idempotency_key`, `operation_id`, `status`, `attempts`, `attempt_history`, `receipt`, `delivery`, `retry_unknown=False` |
| `wechat_core_reconcile` | `idempotency_key: str` (req), `refresh: bool = False`, `confirm: bool = False` | Optionally corroborates the outbound server ID in local history. A text candidate never establishes delivery. See [receipts](REPLY.md#operation-receipts). | `status`, `reconciliation.observation`, `state_confirmed_from_local_proof`, `confirmed_at`, safe record without body or metadata |
| `wechat_core_queue_control` | `paused: bool` (req) | Persists paused/resumed state in the outbound SQLite ledger. | `paused: bool`, `counts` |

> **Snapshot Cursors:** In `wechat_core_messages`, `wechat_core_search`, and `wechat_core_search_all`, pass either `cursor` (`cursor_<offset>`) or `offset > 0`, not both. On `wechat_core_search` with `compact=True`, duplicate `messages` is omitted in favor of `results`.

Pass `--core-only` (or set `CHATVAULT_MCP_CORE_ONLY=1`) to `chatvault-mcp mcp` or `chatvault-mcp serve` to advertise only the 38 `wechat_core_*` tools without legacy aliases.

## Legacy Alias Tools (10 Tools)

| Legacy Tool | Alias Target | Notes |
|---|---|---|
| `wechat_stats` | `wechat_core_stats` | Direct pass-through |
| `wechat_chats` | `wechat_core_sessions` | Direct pass-through |
| `wechat_messages` | `wechat_core_messages` | Maps `username` to `session`; rejects non-zero or non-int `since_id` with `UnsafeLegacyCursor` error |
| `wechat_search` | `wechat_core_search_all` | Maps `q` to `query` (does not accept `include_index`) |
| `wechat_contacts` | `wechat_core_contacts` | Maps `q` to `query`; default `limit: int = 20` |
| `wechat_sync` | `wechat_core_sync_history` | Direct pass-through |
| `wechat_moments` | `wechat_core_moments` | Direct pass-through |
| `wechat_moments_search` | `wechat_core_moments_search` | Direct pass-through |
| `wechat_moments_image_export` | `wechat_core_moments_image_export` | Direct pass-through |
| `wechat_moments_cache_export` | `wechat_core_moments_cache_export` | Direct pass-through |

## Resource Push Protocol

- **URI template:** `wechat-core://events/{group}`
- **Schema:** `wechat.core.event-resource.v1`
- Emits atomic notifications with updated `head_cursor` when `kqueue` detects database modifications.

## REST API Endpoints (`:8300`)

Every endpoint requires an `Authorization: Bearer <token>` header. Read the token
from `api-token` in the [runtime directory](CONFIG.md#rest-authentication-and-private-files).
Missing or invalid credentials return HTTP 401.

> **Trusted Local Surface:** Unlike MCP tools and privacy-aware CLI commands (`timeline`, `dossier`, `find`, `resolve`, `context`, `report`, `export`), the bearer-authenticated loopback REST API is a trusted local admin/pipeline query surface and does not apply `PrivacyPolicy` hide-lists.

- `GET /api/stats` — Total chats, messages, and contact statistics.
- `GET /api/chats?limit=100&offset=0&q=&is_group=&unread_only=false&since_time=` — Paged chat session list with optional text/group/unread/recency filters.
- `GET /api/sessions/resolve?q=<query>&limit=10` — Resolve fuzzy name, remark, alias, or wxid into ranked session candidates with ambiguity detection.
- `GET /api/chats/{username}/messages?limit=100&offset=0&since_id=0&order=asc&latest=false&compact=false&include_recalls=true` — Conversation messages with optional in-place recall restoration (also accepts `type`, `since_time`, `until_time`, `sender`, and `include_recalls`).
- `GET /api/chats/{username}/context?server_id=&around_time=&before=10&after=10&compact=true&include_recalls=true` — Chronological context window around a `server_id` or timestamp anchor with optional in-place recall restoration (`include_recalls`).
- `GET /api/contacts?q=&limit=50` — Local contacts directory search.
- `GET /api/search?q=<query>&limit=50` — Full-text message search (accepts `session`, `since_time`, `until_time`, `offset`, `type`, `sender`, and `compact`).
- `GET /api/dossier/{contact}?days=90&max_messages=100` — Offline pre-meeting person dossier (DMs, shared groups, Moments, shared media/files, recalls, Favorites, open loops).
- `GET /api/favorites?q=&type=&tag=&limit=20&offset=0` — List or search parsed Favorites (`favorite.db`, secrets/CDN keys stripped).
- `GET /api/index/stats` — Private FTS5 trigram index counts and freshness.
- `GET /api/index/search?q=<query>&kind=&session=&limit=20&offset=0` — Search indexed Favorites, Chats, Apple Vision OCR images, and Whisper voice transcripts (`q` is required, `min_length=1`; optional `kind`: `favorite|chat|image_ocr|voice`).
- `POST /api/sync` — Trigger on-demand WAL checkpoint and decryption.

## MCP Resources & Prompts (Offline Capabilities)

To preserve a compact **48-tool** schema (or **38** with `--core-only`), multimodal index views and prompts remain exposed as native MCP Resources and Prompts (plus direct `wechat_core_resolve_session`, `wechat_core_context`, `wechat_core_unread`, `wechat_core_dossier`, and `wechat_core_favorites` tools):

- **Resources / Templates**:
  - `wechat-core://health`
  - `wechat-core://dossier/{contact}`
  - `wechat-core://favorites`
  - `wechat-core://favorites/search/{query}`
  - `wechat-core://index/stats`
  - `wechat-core://events/{group}`
- **Prompts**:
  - `pre_meeting_brief(contact, days=90)`
  - `search_multimodal_recall(query)`
  - `group_digest(group, limit=50)`
- **CLI Commands** (global flags: `--version`, `-c/--config FILE`, `-v/--verbose`):
  - `chatvault-mcp setup [--client claude-desktop|cursor|claude-code|codex|antigravity] [--demo] [--demo-dir DIR] [--core-only] [--print] [--write] [--config-path FILE] [--json]` — guided onboarding checklist plus copyable snippet (`--print`) or safe JSON config merge with `.bak` backup (`--write`).
  - `chatvault-mcp demo [--dir DIR] [--reset] [--clean] [--json]` and `chatvault-mcp mcp --demo [--demo-dir DIR]` — create and serve an isolated synthetic sandbox (chats, V2 `.dat` image, SILK voice, Favorites, Moments, Recall) with zero SIP changes or real data access.
  - `chatvault-mcp send-queue status --json` reports submitted, unknown and unbound work. `send-queue list --unbound [--limit N] [--json]` lists migration candidates without bodies. `send-queue bind KEY --account ACCOUNT --target TARGET` requires the configured account and exact target, removes earlier approval and places one local item in review. See [migration](REPLY.md#migrating-an-existing-ledger).
  - `chatvault-mcp doctor [-c/--config FILE] [--db-dir DIR] [--json] [--strict]` — read-only environment, permission, key, snapshot, decoder, and send-scope diagnostic suite (`--strict` exits `1` only when `overall == "fail"`).
  - `chatvault-mcp keys [-m/--method auto|lldb|vm] [-o/--output FILE] [--db-dir DIR] [--pid PID] [--timeout SEC] [--image-keys-only] [--shadow-bootstrap] [--wechat-app APP] [--passphrase-file FILE | --passphrase-hex HEX] [--discover-external] [--import/--import-path FILE] [--import-format auto|wxkey|wechat-cli|wcdb-key-tool|greenbubbles] [--json] [-c/--config FILE]` — extract, derive offline from passphrase (prefer `--passphrase-file` over `--passphrase-hex` to avoid `argv`/history exposure), discover external BYOK sources, or import/verify SQLCipher and V2 `.dat` image keys.
    - A failed shadow run with no verified databases exits with status 1. The `diagnostic_code` field distinguishes `permission_denied`, `debugger_failed`, `timeout`, `no_databases`, `no_output`, `invalid_output`, `operation_failed` and `unverified`. A generic process exit does not establish a macOS restriction. Share only the code and software versions, never raw logs or key files. Keep system protections enabled. ZIP import and `wechat_core_imported_search` cover only exported messages and do not enable live sync.
  - `chatvault-mcp timeline [--db-dir DIR] [-c/--config FILE] [--session-type/--type all|dm|group] [--since TS] [--until TS] [--query/--search/-q TEXT] [--sender NAME] [--limit 50] [--order desc|asc] [--cursor CUR] [--redact] [--include-hidden] [--include-recalls/--no-include-recalls] [--json]` — query unified cross-session chronological messages with `PrivacyPolicy` filtering, in-place recall restoration, and optional redaction.
  - `chatvault-mcp import-zip ZIP_PATH [--archive-db FILE] [--media-dir DIR] [--session-name NAME] [-c/--config FILE] [--json]` — safely validate and import Desktop Chat 4.1.13+ merge-forward ZIP transcripts & attachments into SQLite + FTS5.
  - `chatvault-mcp report daily|favorites|portrait|style [--db-dir DIR] [-c/--config FILE] [--session ID] [--days N] [--limit N] [-o/--output FILE] [--redact] [--include-hidden] [--include-recalls/--no-include-recalls] [--claims-file FILE] [--validate-evidence] [--json]` — generate zero-dependency interactive HTML or JSON reports with `PrivacyPolicy` filtering and optional `EvidenceValidator` checks.
  - `chatvault-mcp export obsidian|html|csv|jsonl [--db-dir DIR] [-c/--config FILE] [--session ID] [--days N] [--since TS] [--until TS] [--limit N] -o/--output PATH [--redact] [--include-hidden] [--include-recalls/--no-include-recalls] [--json]` — export `PrivacyPolicy`-filtered messages privately (`0600`/`0700`) to Obsidian Markdown, offline chat-bubble HTML, formula-safe CSV, or JSONL.
  - `chatvault-mcp dossier <contact> [--days 90] [--max-messages 100] [--db-dir DIR] [--json]`, `chatvault-mcp favorites [-q/--query TEXT] [--type TYPE] [--tag TAG] [--limit 20] [--offset 0] [--db-dir DIR] [--json]`, `chatvault-mcp index [--favorites/--no-favorites] [--chats/--no-chats] [--images/--no-images] [--voice/--no-voice] [--limit 50] [--session ID] [--ocr auto|vision|tesseract] [--whisper-model FILE] [--transcribe-cmd CMD] [--stats] [--db-dir DIR] [--json]`, `chatvault-mcp resolve <query> [--limit 10] [--db-dir DIR] [--json]`, `chatvault-mcp context <session> [--server-id ID | --around-time TS] [--before 10] [--after 10] [--raw] [--include-recalls/--no-include-recalls] [--db-dir DIR] [--json]`, `chatvault-mcp find <query> [--kind favorite|chat|image_ocr|voice] [--session ID] [--since TS] [--until TS] [--sender NAME] [--compact] [--index-only] [--limit 20] [--db-dir DIR] [--json]`.
    (All CLI commands are exposed via both `chatvault-mcp` and `popcornnn-chatvault-mcp`.)
  - `chatvault-mcp info [-c/--config FILE] [--db-dir DIR] [--wxid WXID]` — show resolved config, active account, and discovered storage paths.
  - `chatvault-mcp sync [-f/--force] [--refresh] [--db-dir DIR] [-k/--keys FILE] [-o/--output DIR] [-c/--config FILE]` — checkpoint WAL and decrypt database shards (`--refresh` triggers a Moments timeline fetch).
  - `chatvault-mcp decrypt DB_PATH OUTPUT_PATH -k/--key KEY` — decrypt a single SQLCipher 4 database file.
  - `chatvault-mcp mcp [--transport stdio|streamable-http|sse] [--host HOST] [--port PORT] [--http-token-file FILE] [--insecure-no-auth] [--db-dir DIR] [-c/--config FILE] [--core-only] [--demo] [--demo-dir DIR]` — run the FastMCP server (`48` tools, or `38` with `--core-only` / `CHATVAULT_MCP_CORE_ONLY=1`); HTTP and deprecated legacy SSE transports enforce loopback `Host`/`Origin` DNS-rebinding checks and Bearer auth by default.
  - `chatvault-mcp api [--host HOST] [--port PORT] [--db-dir DIR] [-c/--config FILE]` — run the loopback FastAPI REST service (default `127.0.0.1:8300`).
  - `chatvault-mcp serve [--host HOST] [--port PORT] [--mcp-port PORT] [--mcp-transport sse|streamable-http] [--http-token-file FILE] [--insecure-no-auth] [--mode all|mcp|api] [--db-dir DIR] [--core-only] [-c/--config FILE]` — unified service runner (`--mode all` runs REST on `:8300` and secured FastMCP SSE on `:8301` or Streamable HTTP on `:8302/mcp`).
  - `chatvault-mcp recall [-i/--interval 2.0] [-a/--archive-dir DIR] [--db-dir DIR] [-s/--session ID] [--once] [-c/--config FILE]` — run dual-signal anti-recall monitor (CLI `--interval` defaults to `2.0`s).
  - `chatvault-mcp upgrade [--check] [--json]` — check GitHub Releases and upgrade Homebrew / `uv` / `pipx` installations. (For outbound `send` and `reply` CLI options, see [REPLY.md](REPLY.md).)

# Configuration, Client Setup & Troubleshooting

> **Rename & compatibility (v0.8.0):** Primary CLI is `chatvault-mcp`, Python module is `chatvault_mcp`, and environment variables use the `CHATVAULT_*` prefix. Legacy API identifiers (`wechat_core_*` / `wechat_*` tools, `wechat-core://` URIs, `wechat.*` schemas, server IDs), CLI aliases (`wechat-mcp`, `popcornnn-wechat-mcp`), the `wechat_mcp` Python import shim, `WECHAT_*` environment variable fallbacks, and upstream Desktop Chat 4.x client paths remain unchanged for backward compatibility.

## First connection

For your first query, use a separate **read-only demo**. It contains three synthetic conversations and needs no desktop account. If an agent is already connected, check its server name and `demo_mode` before running an example. Do not switch an existing account to demo mode.

**Check your installation before connecting a client.** If `chatvault-mcp demo --help` lists `--check`, run `chatvault-mcp demo --check`. Add `--json` for scripts. This starts a temporary local stdio server, verifies the read-only catalog and demo data source, then searches Alice’s conversation for Coffee Lab. It removes the temporary workspace on exit and leaves existing demos and client settings alone.

- Exit 0 means the local server answered. If your client still cannot connect, check its executable path, arguments and selected server.
- Exit 1 includes the failing stage and a hint. Share only `stage` and `hint` when reporting a failure.
- If the option is missing (including on 0.9.2 and earlier), use the client example or the two-step CLI check below.

**With an MCP client and uv**, use the [demo entry in the README](../README_EN.md). The client starts the stdio process. An idle terminal after starting the server directly means it may be waiting for MCP requests.

**With the installed CLI**, choose your client and preview its entry. These examples do not write client configuration.

```bash
chatvault-mcp setup --client codex --demo --read-only --toolsets triage --print
chatvault-mcp setup --client claude-code --demo --read-only --toolsets triage --print
chatvault-mcp setup --client cursor --demo --read-only --toolsets triage --print
```

Use one entry. The setup command calls it `wechat-demo`. The hand-written README example uses `chatvault-demo`. Apply it in the chosen client with permission and reconnect. If the client cannot find the executable, give it the absolute path returned by `command -v chatvault-mcp` or `where.exe chatvault-mcp` on Windows.

Ask **“Where and when did Alice suggest meeting?”** Expect **Coffee Lab, tomorrow at 3 pm**. [Check the tool responses](TOOLS.md#first-query) to distinguish a working connection from a configuration preview.

For a CLI check without an MCP client, create the demo first. Verification reads the existing workspace.

```bash
chatvault-mcp demo --json
chatvault-mcp setup --demo --read-only --toolsets triage --verify --json
```

After the owner chooses to connect an authorized local archive, use a separate entry without `--demo`. Keep `--read-only --toolsets triage` for daily queries. Verify the selected server and archive, then check `db_available=true`. A demo reports `demo_mode=true`. Other servers can omit that field, so its absence alone cannot identify the archive. Real query results may be sent to the selected model. Read-only access still allows local snapshot refresh. See [client examples](#mcp-client-configurations) for other configurations.

## Local source authorization

Use `chatvault-mcp setup --json` to preview `onboarding.accounts`, `onboarding.selected_account`, storage and access before choosing. Account labels are masked. Existing `db_dir` or unambiguous `wxid` selections are shown as saved.

`chatvault-mcp setup --interactive` guides MCP client configuration. For local stdio setup without `--demo`, it first offers the source wizard when it finds accounts, a ZIP source, or an offline or revoked selection. For a read-only local query check, run `chatvault-mcp setup --verify --json` separately. It includes the four results below under `verify.checks` and also supports existing configurations without a source grant.

Run `chatvault-mcp setup --onboard` in a private terminal on the source device. Use the same `--config FILE` throughout if you keep separate accounts. The wizard never registers clients, starts a watcher, enables sending or needs a network connection.

- **local** lists Desktop Chat 4.x accounts with masked suffixes. Select an account by number. The wizard checks the configured or default owner-only `keys.json` against that account's message databases. Confirm snapshot creation to save the selection across restarts. If the check fails, choose **authorize** to supply the path to another authorized local `keys.json`, **retry** after granting file access to the terminal, or **local** to reselect. No credential is created from a login. Keep OS protections enabled. Never put keys in chat, logs, diagnostics, cloud folders or on another device.
- **zip** imports a Desktop Chat 4.1.13+ merge-forward ZIP and its attachments into an isolated archive. Use `--read-only --toolsets search` for `wechat_core_imported_search`. The triage preset omits this tool. This source has no live sync.
- **demo** creates or reuses the synthetic sandbox without replacing a selection. Connect with `chatvault-mcp mcp --demo --read-only`.
- **cancel** or EOF leaves the active configuration unchanged. No retry runs in the background. **current** checks the same saved source after restart. A missing directory never selects another account.

Local snapshots and imported archives are readable private files under the app data directory (`sources/`). The selected configuration stores the absolute source and storage paths, a credential file reference and a generated `source_grant` record. Source environment overrides are rejected. Multiple discovered accounts require explicit selection. Use `setup --client` with the same configuration after authorization. Only share results with a trusted client.

Adding `--json` or `--verify` to `chatvault-mcp setup --onboard` checks the saved local or ZIP grant without opening the wizard. With no grant the status is `unconfigured`. To check an existing demo, use `chatvault-mcp setup --demo --verify`.

The `wechat.core.onboarding.v1` JSON report contains no paths, credentials, account names or message content. `account_match` covers the selected message store. For snapshots, `text_readable` samples up to five text rows per chat across up to 25 recent chats. For ZIPs it checks visible imported rows. `visible_dates` gives the visible UTC date bounds. `media_sample` checks local availability of one attachment without downloading it. A ZIP or demo has no live account match.

`ready` and `partial` exit successfully. Check individual results for missing media or incomplete data. `offline` means unavailable source storage, independent of internet connectivity. `no_records` means no visible messages. `read_failed` means a read could not be verified. `missing`, `wrong_account`, `permission_denied` and `unsupported` have distinct local recovery steps. `expired` means previously verified credentials disappeared or stopped matching. Reopen **current** and authorize again. Client settings and unrelated configuration are retained.

Run `chatvault-mcp setup --revoke` separately with the same config to disable its `source_grant`. Running MCP and REST services using that grant deny subsequent access, even after a new grant replaces it. To reconnect, authorize the account again or reimport the ZIP, then restart the services using that config. Revocation retains local files and does not erase results already received or control separately configured readers. Never share the private configuration or snapshot directory.

## Visible chat without database access

On macOS 14+, run `chatvault-mcp vision --check` to check Screen Recording permission, then `chatvault-mcp vision --once` for a redacted observation. See [visible chat OCR](VISION_FALLBACK.md) for window selection, privacy limits and incremental watching.

## Outbound ledger upgrade

Use a separate `CHATVAULT_SEND_LEDGER` for each account. Stop older writers before opening a ledger with the new code. Missing account bindings are never inferred from the active profile. Use [the explicit migration workflow](REPLY.md#migrating-an-existing-ledger) for eligible queued work. No new send permission is enabled by migration.

## Separate local accounts

Use one [connection profile](COMPANION.md) per account for read-only access. For two legacy `--config` workers, choosing different `db_dir` values leaves other defaults shared. Set distinct `keys_file`, `decrypted_dir`, `runtime_dir`, `decoded_image_dir`, `media_export_dir` and `audio_export_dir` values. Keep optional archives and any explicit outbound ledger separate. Check both files with [maintenance isolation](MAINTENANCE.md#compare-two-storage-configurations) before starting either worker. The check is optional and cannot change your settings.

Media tools return the actual output path. Configured exports use private subdirectories based on local source paths, the configured account when available, media type and content. Do not construct the path from the original filename or assume an old file was updated in place. Embedders passing both a history reader and a configuration must use the same snapshot directory for both.

Give each worker its own MCP client entry and pass its configuration as a separate argument. For example, run these commands in separate processes after the isolation check passes.

```sh
chatvault-mcp maintenance isolation "$config_a" "$config_b" --strict
chatvault-mcp mcp --config "$config_a" --transport stdio
chatvault-mcp mcp --config "$config_b" --transport stdio
```

Use distinct loopback ports for simultaneous HTTP workers. The client entry name and the scheduler label only identify the process. The configuration selects its data. Check inherited `CHATVAULT_*` and legacy `WECHAT_*` path overrides, especially `CHATVAULT_MCP_HTTP_TOKEN_FILE`. Use separate token files and keep their contents private.

Single-account `mcp`, `api` and `serve` stop on an unreadable, missing or malformed explicitly selected file, including duplicate JSON keys. With only a configured `decrypted_dir` and no source or account selector, these services use the snapshot without discovering a live account. Supply `db_dir` for live sync. The REST and MCP workers in `serve --mode all` share one resolved configuration. When source and snapshot are the same directory, service reads can refresh the snapshot view but cannot run source sync.

## Configuration Precedence

**Explicit CLI Flags > Environment Variables > JSON Config File > Auto-Discovery Defaults**

Copy [config.example.json](../config.example.json) to `~/.config/chatvault-mcp/config.json` to customize defaults.

> **Config notes:** `sqlcipher_bin` is resolved via `SQLCIPHER_PATH` / `CHATVAULT_SQLCIPHER_PATH` or `PATH` (not loaded from `config.json`), and `mcp_transport` / `mcp_port` are controlled by `chatvault-mcp mcp` and `chatvault-mcp serve` CLI flags rather than `config.json`. `Config` defaults `summary_default_tone` / `summary_default_template` to `"analytical"` / `"quick_brief"` (while `SummaryPipeline` itself defaults to `"technical"` / `"default_card"` and accepts tones `"technical"`, `"executive"`, `"casual"`, `"bulletin"`), and `chatvault-mcp recall` CLI `--interval` defaults to `2.0`s (vs `recall_interval_seconds: 3` in `Config`).

```json
{
  "wxid": "",
  "db_dir": "",
  "decrypted_dir": "~/.local/share/chatvault-mcp/decrypted",
  "keys_file": "~/.config/chatvault-mcp/keys.json",
  "decoded_image_dir": "~/.local/share/chatvault-mcp/decoded_images",
  "media_export_dir": "~/.local/share/chatvault-mcp/media_export",
  "audio_export_dir": "~/.local/share/chatvault-mcp/decoded_audio",
  "runtime_dir": "~/.local/share/chatvault-mcp/runtime",
  "sqlcipher_bin": null,
  "api_host": "127.0.0.1",
  "api_port": 8300,
  "mcp_transport": "stdio",
  "mcp_port": 8301,
  "sync_interval_seconds": 20,
  "log_level": "INFO",
  "debounce_interval_ms": 500,
  "max_watches": 50,
  "recall_interval_seconds": 3,
  "recall_archive_path": "~/.local/share/chatvault-mcp/recall-archive.sqlite",
  "imported_archive_path": null,
  "summary_base_url": "https://api.openai.com/v1",
  "summary_api_key": null,
  "summary_model": "gpt-4o-mini",
  "summary_default_tone": "analytical",
  "summary_default_template": "quick_brief",
  "whisper_model_path": null,
  "transcribe_cmd": null,
  "embed_url": null,
  "embed_model": null,
  "embed_provider": "auto",
  "embed_timeout_seconds": 15.0,
  "summary_timeout_seconds": 30,
  "image_aes_key": null,
  "image_xor_key": null,
  "send_api_url": null,
  "send_outbound_mode": null,
  "send_api_token": null,
  "send_allowed_targets": [],
  "send_blocked_targets": [],
  "send_timeout_seconds": 15.0,
  "send_require_allowlist": true,
  "send_allow_groups": false,
  "send_min_target_interval_seconds": 10.0,
  "send_min_global_interval_seconds": 3.0,
  "send_max_per_minute": 3,
  "send_max_per_hour": 25,
  "send_max_per_day": 120,
  "send_max_body_length": 500,
  "send_block_xml_payloads": true,
  "send_dedupe_window_seconds": 300.0,
  "send_max_identical_targets_in_window": 2,
  "send_quiet_hours": null,
  "send_quiet_hours_exempt_self": true,
  "send_circuit_breaker_threshold": 2,
  "send_approval_mode": "off",
  "send_reply_jitter_min_seconds": 2.0,
  "send_reply_jitter_max_seconds": 6.0,
  "send_toxic_flow_guard_enabled": true,
  "send_toxic_flow_ttl_seconds": 900.0,
  "send_toxic_flow_min_overlap_chars": 24,
  "excluded_contacts": [],
  "excluded_groups": [],
  "excluded_tags": [],
  "excluded_group_members": {},
  "live_sqlcipher_enabled": false
}
```

`excluded_group_members` maps a group (ID or name) to members (wxid or name) hidden only inside that group. For example `{"team@chatroom": ["wxid_alice"]}` hides Alice's messages and previews in that group while keeping her visible in other groups and private chats. Prefer group IDs when names are ambiguous; matching is fail-closed across matching names. The same filter applies to CLI, MCP, REST, archive/export, reports, and local triage.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `CHATVAULT_CONFIG_FILE` | `~/.config/chatvault-mcp/config.json` | Path to JSON config file |
| `CHATVAULT_E2E_RELAY_TOKEN` | unset | Optional bearer token for `e2e-sync --relay-url`; never printed. |
| `CHATVAULT_DB_DIR` | Auto-discovered | Path to Desktop Chat 4.x `db_storage` folder |
| `CHATVAULT_KEYS_FILE` | `~/.config/chatvault-mcp/keys.json` | Path to extracted encryption keys |
| `CHATVAULT_DECRYPTED_DIR` | `~/.local/share/chatvault-mcp/decrypted` | Path for decrypted SQLite shards |
| `CHATVAULT_SAVE_TRANSCRIPT` | `0` | Save call assistant transcripts on this Mac |
| `CHATVAULT_RUNTIME_DIR` | `~/.local/share/chatvault-mcp/runtime` | Runtime directory containing private token files (`api-token`, `mcp-http-token`) |
| `CHATVAULT_MCP_HTTP_TOKEN_FILE` | `<runtime_dir>/mcp-http-token` | Optional private (`0600`) Bearer token file for single-account/demo MCP Streamable HTTP (`/mcp`) and legacy SSE (`/sse`); ignored by `--connection-profile` |
| `CHATVAULT_API_HOST` | `127.0.0.1` | REST API bind host (loopback only) |
| `CHATVAULT_API_PORT` | `8300` | REST API bind port |
| `CHATVAULT_SYNC_INTERVAL` | `20` | Interval in seconds between WAL checks |
| `CHATVAULT_LOG_LEVEL` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `CHATVAULT_DEBOUNCE_INTERVAL_MS` | `500` | Native watcher file event debounce duration |
| `CHATVAULT_MAX_WATCHES` | `50` | Maximum native watcher descriptors (kqueue/inotify) |
| `CHATVAULT_RECALL_INTERVAL_SECONDS` | `3` | Anti-recall monitor polling interval |
| `CHATVAULT_RECALL_ARCHIVE_PATH` | `~/.local/share/chatvault-mcp/recall-archive.sqlite` | SQLite file for preserved recalled messages |
| `CHATVAULT_IMPORTED_ARCHIVE_PATH` | `<runtime_dir>/imported/imported.sqlite` | Optional override path to the private SQLite archive for imported forward-ZIP chats |
| `CHATVAULT_SUMMARY_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible endpoint |
| `CHATVAULT_SUMMARY_API_KEY` | None | API key for summary pipeline |
| `CHATVAULT_SUMMARY_MODEL` | `gpt-4o-mini` | LLM model for link summaries |
| `CHATVAULT_DECODED_IMAGE_DIR` | `~/.local/share/chatvault-mcp/decoded_images` | Private directory (`0700`) for decoded chat images |
| `CHATVAULT_MEDIA_EXPORT_DIR` | `~/.local/share/chatvault-mcp/media_export` | Private directory (`0700`) for exported local media and Moments |
| `CHATVAULT_AUDIO_EXPORT_DIR` | `~/.local/share/chatvault-mcp/decoded_audio` | Private directory (`0700`) for derived 16 kHz WAV audio |
| `CHATVAULT_IMAGE_AES_KEY` | Auto-derived offline (`kvcomm`) | Optional 16-byte / 32-hex AES-128 key override for Desktop Chat 4.1+ V2 `.dat` images (when unset and absent from `keys.json`, performs a bounded read-only scan of `msg/attach` `.dat` samples and `kvcomm` `uin` metadata) |
| `CHATVAULT_IMAGE_XOR_KEY` | Auto-detected | Optional 1-byte XOR tail/legacy key override (e.g. `0xe5`) |
| `CHATVAULT_MOMENTS_ADAPTER_CMD` | Unset | Trusted executable and arguments for [approved Moments actions](SOCIAL.md#dispatch-through-a-local-moments-helper). Only `moments_adapter="command"` can invoke it |
| `CHATVAULT_GROUP_JOIN_ADAPTER_CMD` | Unset | Overrides `auto_join_group.adapter_cmd` for the opt-in [group-join workflow](GROUP_JOIN.md) |
| `CHATVAULT_GROUP_JOIN_ADAPTER_DEBUG` | Unset | Enables stderr step diagnostics in the bundled Windows group-join adapter |
| `CHATVAULT_GROUP_JOIN_QR_DECODER_CMD` | Unset | Overrides `auto_join_group.qr_decoder_cmd` for local QR image recognition |
| `CHATVAULT_SEND_API` | None | Optional HTTP send adapter URL (e.g. `http://127.0.0.1:<port>/send_private_msg`) |
| `CHATVAULT_SEND_TOKEN` | None | Optional Bearer token for the outbound HTTP send adapter |
| `CHATVAULT_SEND_ALLOWED_TARGETS` | Empty (`filehelper` always allowed unless blocked) | Comma-separated session allowlist for outbound sending |
| `CHATVAULT_SEND_BLOCKED_TARGETS` | Empty | Comma-separated session blocklist for outbound sending |
| `CHATVAULT_SEND_TIMEOUT` | `15.0` | Timeout in seconds for outbound HTTP adapter calls |
| `CHATVAULT_SEND_LEDGER` | `<runtime_dir>/outbound.sqlite` | Private SQLite WAL operation ledger. Use a separate file per account and preserve it across upgrades. See [receipt recovery](REPLY.md#operation-receipts) |
| `CHATVAULT_SEND_REQUIRE_ALLOWLIST` | `1` (`true`) | Require target to be in allowlist (`filehelper` exempt unless blocked); set `0` to opt out |
| `CHATVAULT_SEND_ALLOW_GROUPS` | `0` (`false`) | Allow sending to `*@chatroom` group sessions when explicitly enabled |
| `CHATVAULT_SEND_MIN_TARGET_INTERVAL` | `10.0` | Minimum seconds between consecutive sends to the same target |
| `CHATVAULT_SEND_MIN_GLOBAL_INTERVAL` | `3.0` | Minimum seconds between any two outbound sends |
| `CHATVAULT_SEND_MAX_PER_MINUTE` | `3` | Sliding 60s outbound send limit |
| `CHATVAULT_SEND_MAX_PER_HOUR` | `25` | Sliding 1h outbound send quota |
| `CHATVAULT_SEND_MAX_PER_DAY` | `120` | Outbound send quota since local midnight |
| `CHATVAULT_SEND_MAX_BODY_LENGTH` | `500` | Maximum outbound text length in characters |
| `CHATVAULT_SEND_BLOCK_XML` | `1` (`true`) | Reject raw XML / `appmsg` / `sysmsg` outbound payloads |
| `CHATVAULT_SEND_DEDUPE_WINDOW_SECONDS` | `300.0` | Window in seconds for identical-body duplicate and broadcast dedupe |
| `CHATVAULT_SEND_MAX_IDENTICAL_TARGETS` | `2` | Maximum other distinct targets permitted for the same normalized body within dedupe window |
| `CHATVAULT_SEND_QUIET_HOURS` | None | Optional `"HH:MM-HH:MM"` quiet window (supports overnight spans like `"23:30-07:30"`) |
| `CHATVAULT_SEND_QUIET_HOURS_EXEMPT_SELF` | `1` (`true`) | Exempt `filehelper` from `CHATVAULT_SEND_QUIET_HOURS` |
| `CHATVAULT_SEND_CIRCUIT_BREAKER_THRESHOLD` | `2` | Auto-pause outbound queue after N consecutive delivery failures (`0` disables) |
| `CHATVAULT_SEND_APPROVAL_MODE` | `off` | Approval gating mode: `off`, `non_allowlist`, or `all` |
| `CHATVAULT_REPLY_JITTER_MIN_SECONDS` | `2.0` | Minimum human-like delay in seconds between `ReplyEngine` deliveries |
| `CHATVAULT_REPLY_JITTER_MAX_SECONDS` | `6.0` | Maximum human-like delay in seconds between `ReplyEngine` deliveries |
| `CHATVAULT_SEND_TOXIC_FLOW_GUARD` | `1` (`true`) | Downgrade suspected cross-session exfiltration payloads to `awaiting_approval` (`send_toxic_flow_guard_enabled`) |
| `CHATVAULT_SEND_TOXIC_FLOW_TTL_SECONDS` | `900.0` | Window in seconds for tracking untrusted read content in the toxic-flow guard (`send_toxic_flow_ttl_seconds`) |
| `CHATVAULT_SEND_TOXIC_FLOW_MIN_OVERLAP_CHARS` | `24` | Minimum character overlap before toxic-flow guard triggers (`send_toxic_flow_min_overlap_chars`) |
| `CHATVAULT_EXCLUDED_CONTACTS` | Empty | Comma-separated contact wxids, remarks, nicknames, or aliases hidden by `PrivacyPolicy` |
| `CHATVAULT_EXCLUDED_GROUPS` | Empty | Comma-separated `@chatroom` IDs or group display names hidden by `PrivacyPolicy` |
| `CHATVAULT_EXCLUDED_TAGS` | Empty | Comma-separated contact tags hidden by `PrivacyPolicy` |
| `CHATVAULT_EXCLUDED_GROUP_MEMBERS` | Empty | JSON object mapping a group ID/name to member IDs/names hidden only in that group, e.g. `{"team@chatroom":["wxid_alice"]}` |
| `CHATVAULT_MCP_CORE_ONLY` | `0` (`false`) | Remove legacy aliases from the selected tools. With no explicit toolset, this leaves 40 core tools. |
| `CHATVAULT_MCP_TOOLSETS` | Unset (50 tools) | Comma-separated atomic toolsets (`read`, `search`, `favorites`, `moments`, `recalls`, `media`, `outbound`, `admin`, `legacy`) or presets (`minimal`, `triage`, `default`, `social`, `ops`, `core`, `all`). Explicit `default` means `triage` (10 tools). Explicit `core` and `all` include [three opt-in reads](TOOLS.md#core-fastmcp-tools-40-tools). |
| `CHATVAULT_MCP_GRAPH` | `0` | Set to `1` to enable two read-only [memory graph](MEMORY_GRAPH.md) resource templates when the selected tools include `wechat_core_relationships`. Build the graph separately with `chatvault-mcp graph update`. |
| `CHATVAULT_MCP_READ_ONLY` | `0` (`false`) | Same as `--read-only` (`34` standard / `27` core when toolsets are unset). MCP tools may update only the local decrypted snapshot, sync state and recall archive (`recall-archive.sqlite`). Read-only demo tools write nothing. |
| `CHATVAULT_MCP_DEMO` | `0` (`false`) | Start `chatvault-mcp mcp` against an isolated synthetic demo sandbox |
| `CHATVAULT_MCP_SPOTLIGHTING` | `1` (`true`) | Frame untrusted chat content with Spotlighting metadata (`--spotlighting` / `--no-spotlighting`) |
| `CHATVAULT_MCP_SPOTLIGHTING_MODE` | `envelope` | Spotlighting mode: `envelope` or `delimited` |
| `CHATVAULT_EMBED_URL` | None | Loopback-only embedding endpoint URL (`embed_url`) for hybrid/semantic search |
| `CHATVAULT_EMBED_MODEL` | None | Embedding model name (`embed_model`) |
| `CHATVAULT_EMBED_PROVIDER` | `auto` | Embedding provider (`auto`, `ollama`, `openai`; `embed_provider`) |
| `CHATVAULT_EMBED_TIMEOUT_SECONDS` | `15.0` | Timeout in seconds for local embedding calls (`embed_timeout_seconds`) |
| `CHATVAULT_LIVE_SQLCIPHER` | `0` (`false`) | Opt-in toggle (`1`/`true`) for staged read-only `LiveSQLCipherPool` queries (`live_sqlcipher_enabled`) |
| `CHATVAULT_INCLUDE_BIZ_MESSAGES` | `1` (`true`) | Include service-account messages in core sync, history, search, statistics, unread previews and the timeline. Set `0`, `false`, `off` or `no` in both sync and reader processes to opt out (legacy alias `WECHAT_INCLUDE_BIZ_MESSAGES`). With this setting, sync classifies `biz_message_*.db` as media, so a sync that includes media can still copy those databases. |
| `CHATVAULT_MCP_AUTO_SYNC` | `1` (`true`) | Automatically run core incremental sync (`sync_core_if_stale`) before MCP queries |
| `CHATVAULT_MCP_AUTO_SYNC_INTERVAL` | `1.0` | Throttle interval (seconds) between MCP pre-query `sync_core_if_stale` checks |
| `CHATVAULT_PASSPHRASE_FILE` | `<keys_dir>/passphrase.key` | Optional `0600` fallback file for saved SQLCipher 4 account passphrase when macOS Keychain is unavailable or disabled |
| `CHATVAULT_MCP_DISABLE_KEYCHAIN` | `0` (`false`) | Disable macOS Keychain lookups/writes for saved account passphrase (uses `CHATVAULT_PASSPHRASE_FILE` / `passphrase.key` instead) |

## Group digest inputs

The [daily group digest](TOOLS.md#daily-group-digest) reads the configured `decrypted_dir` and applies the configuration's privacy exclusions. Use `-c CONFIG` to select the account configuration or `--db-dir DIR` to point to an authorized decrypted snapshot. A pinned configuration requires the same snapshot. Use a finished snapshot. If SQLite still has pending journal data, retry after sync completes.

Match `--status-file FILE` to the job that produced that snapshot. The default daemon writes `~/.local/share/chatvault-mcp/scheduled-sync.status`. Custom daemon labels default to `scheduled-sync.<label>.status` in the same directory. Foreground `sync` writes a status file only when given `--status-file`. These aggregate files contain no account ID, so a status file from another account can make stale data appear current.

The digest preserves the daemon's timestamp, state, exit code and available counts in `last_sync`. Missing or unreadable status yields `null`. Even an `ok` status can include skipped databases, busy sources or reused snapshots. These leave the whole day unverified (`sync_incomplete`).

## Portable archive inputs

[`archive export`](MEDIA_JOBS.md#portable-offline-archive) reads the configured `decrypted_dir` snapshot and the corresponding cache beside `db_dir` (`db_storage`). It uses the configured privacy exclusions and explicit image settings, without account discovery, sync or key search. To select another snapshot, use `--db-dir PATH_TO_DECRYPTED`. This resets the media root to that snapshot. If the matching cache is elsewhere, add `--media-root PATH_CONTAINING_MSG`. Either override drops the configured image keys. Keep inputs from the same account. `archive verify` needs only the copied directory. Both commands require POSIX.

## REST authentication and private files

The first launch of `chatvault-mcp api` or `chatvault-mcp serve --mode all` creates
`api-token` in the runtime directory with owner-only permissions. Existing REST
clients should read that file and send its contents as a bearer token. For remote
clients, terminate HTTPS at a reverse proxy forwarding to the loopback listener.
Stdio MCP clients use their existing configuration.

The built-in REST and MCP HTTP servers disable Uvicorn access logs. Request paths
and query strings can contain chat identifiers and search terms. Check logging
separately if you run a reverse proxy or a custom ASGI server. REST validation
errors report the field, error type and message without returning the submitted
value. Unexpected REST failures return a generic 500 and log the exception type.

When Desktop Chat 4.x source discovery fails, stdio can serve existing history from an
explicitly configured `decrypted_dir` or `CHATVAULT_DECRYPTED_DIR`.

Key extraction writes owner-only key files, including when invoked via `sudo`.
On the next sync, the service tightens permissions on an existing key file and
up-to-date decrypted databases it owns. If older files belong to another account,
check their ownership and permissions before reusing them.

## MCP Client Configurations

These examples assume an installed CLI and one authorized local snapshot. For synthetic data, use the [demo configuration](#first-connection) instead. Merge a single entry into the client and preserve any existing servers. For a non-default configuration, preview the entry with `chatvault-mcp setup --client <client> --config <file> --read-only --toolsets triage --print`.

### Claude Desktop (`~/Library/Application Support/Claude/claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "wechat": {
      "command": "chatvault-mcp",
      "args": ["mcp", "--transport", "stdio", "--read-only", "--toolsets", "triage"]
    }
  }
}
```

### Cursor (`~/.cursor/mcp.json`) & Antigravity (`~/.gemini/config/mcp_config.json`)

Use the same JSON entry as Claude Desktop. To generate a client-specific entry, use `setup --client <client> --read-only --toolsets triage --print`. After reviewing the preview, you can replace `--print` with `--write` for Claude Desktop, Cursor, Antigravity, Windsurf or OpenClaw. Setup backs up an existing file before changing it. Codex and Claude Code support preview only.

### Claude Code

The generated `--print` command uses POSIX shell quoting. For Windows paths with spaces, use the structured entry in PowerShell. Preview the first two lines and run the final two only after reviewing the executable and arguments.

```powershell
$registration = chatvault-mcp setup --client claude-code --read-only --toolsets triage --json | ConvertFrom-Json
$registration.entry
$serverArgs = @($registration.server_name, '--', $registration.entry.command) + $registration.entry.args
claude mcp add @serverArgs
```

For a POSIX shell with ChatVault on the client’s PATH, use

```bash
claude mcp add wechat -- chatvault-mcp mcp --transport stdio --read-only --toolsets triage
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.wechat]
command = "chatvault-mcp"
args = ["mcp", "--transport", "stdio", "--read-only", "--toolsets", "triage"]
```

### Read-only connections and Streamable HTTP

An HTTP client connects to an existing server. Set `--read-only`, `--toolsets`, `--core-only` and `--demo-dir` on that server. With `setup --transport streamable-http`, version 0.9.2 silently ignores these options when generating a client entry. Version 0.10.0 rejects them, including explicit `--no-read-only` and `--no-core-only`. In both versions, `setup --demo` only names the HTTP entry `wechat-demo`. Check `wechat_core_health` on the connected endpoint for `demo_mode=true` before trying a demo query. A local `setup --verify` cannot verify the endpoint.

Streamable HTTP (`/mcp`) works in both single-account mode and isolated connection-profile mode. It binds strictly to loopback (`127.0.0.1` or `::1`), enforces exact `Host` (`421`) and `Origin` (`403`) DNS-rebinding checks, and requires `Authorization: Bearer <token>` (`401`) on every request.

```sh
# Single-account persistent local Streamable HTTP server (auto-creates 0600 <runtime_dir>/mcp-http-token)
chatvault-mcp mcp --transport streamable-http --port 8302

# Unified REST (:8300) + Streamable HTTP (:8302/mcp)
chatvault-mcp serve --mode all --mcp-transport streamable-http

# Isolated read-only connection profile
chatvault-mcp mcp --connection-profile DIR --companion /absolute/path/to/wechat-companion
chatvault-mcp mcp --connection-profile DIR --transport streamable-http --port 8302
```

In single-account or `--demo` mode, Streamable HTTP uses `--http-token-file`, `CHATVAULT_MCP_HTTP_TOKEN_FILE` (or legacy `WECHAT_MCP_HTTP_TOKEN_FILE`), or an auto-managed owner-only (`0600`) `<runtime_dir>/mcp-http-token` file created on first launch. The HTTP demo continues to restrict the standard catalog to local reads.

Use [the Companion guide](COMPANION.md) to create a private profile and generate a stdio or HTTP entry. A connection profile has a dedicated, read-only registry and never falls back to default account discovery. Keep one profile and one token per account. The profile is selected only by an explicit CLI option. The Swift helper is optional; without it, authorized local snapshot queries still work. Profile mode always uses the selected profile's private `http-token` file and refuses `--http-token-file`, `--config`, `--db-dir`, or `--demo`. Neither mode reuses the REST `api-token`.

```json
{
  "mcpServers": {
    "chatvault-http": {
      "url": "http://127.0.0.1:8302/mcp",
      "headers": {
        "Authorization": "Bearer ${CHATVAULT_MCP_HTTP_TOKEN}"
      }
    }
  }
}
```

### Legacy SSE (Deprecated)

> **Deprecated:** Legacy HTTP+SSE (`--transport sse` on `:8301/sse`) is deprecated and emits a startup deprecation warning. Migrate clients to `--transport streamable-http` (`/mcp`) or `--transport stdio`.

Legacy SSE still uses the standard tool catalog, binds strictly to loopback (`127.0.0.1` or `::1`), enforces `TransportSecuritySettings` with exact `Host` (`421`) and `Origin` (`403`) DNS-rebinding checks, restricts routes to `/sse` and `/messages/?session_id=...`, and requires `Authorization: Bearer <token>` (`401`) by default (using `--http-token-file`, `CHATVAULT_MCP_HTTP_TOKEN_FILE`, or `<runtime_dir>/mcp-http-token`). Use stdio or authenticated Streamable HTTP for a connection profile.

Existing legacy SSE client configs pointing at `http://localhost:8301/sse` must update `localhost` to `127.0.0.1` (to satisfy the exact loopback `Host` check) alongside adding `Authorization: Bearer <token>` (or migrating to `http://127.0.0.1:8302/mcp`).

For legacy SSE clients that cannot send Bearer headers yet, pass `--insecure-no-auth` (only supported with `--transport sse`, never with `--transport streamable-http` or `--connection-profile`). This emits a loud security warning while keeping loopback binding and `Host`/`Origin` DNS-rebinding checks enforced.

```json
{
  "mcpServers": {
    "wechat-sse": {
      "url": "http://127.0.0.1:8301/sse",
      "headers": {
        "Authorization": "Bearer ${CHATVAULT_MCP_HTTP_TOKEN}"
      }
    }
  }
}
```

> **Runtime Token Note:** Starting the REST service via `chatvault-mcp serve --mode api`, `chatvault-mcp api`, or `chatvault-mcp serve --mode all` creates `<runtime_dir>/api-token` (`0600`) on first launch. Starting single-account MCP over `--transport streamable-http`, `--transport sse`, or `chatvault-mcp serve --mode all` creates `<runtime_dir>/mcp-http-token` (`0600`) when `--http-token-file` / `CHATVAULT_MCP_HTTP_TOKEN_FILE` is not specified.

### Optional scoped reads and action rehearsal

`mcp --connection-profile DIR --message-tools` enables two more read-only tools. For stdio, `companion client-config` accepts the same flag. For HTTP, use it on the server.

For [contacts, groups, Moments and notes](SOCIAL.md), use `--social-tools` with a registered snapshot or a new demo created with `companion init-demo --with-social`. Both `mcp` and `companion client-config` require a profile, explicit `--companion` and stdio. `--social-sandbox` includes these reads and enables private rehearsals on that demo only. The owner CLI uses `companion social` and requires `--sandbox` for actions and operation lookup. With the command adapter configured and explicitly selected, an approved `simulate` can change WeChat. Demo data and receipts stay under `social/` inside the profile. Saving a ZIP uses `social-exports/`. No global setting activates either surface.

For the [desktop workspace](DESKTOP.md), use `companion init-demo --with-desktop` for a new synthetic profile or `companion init-desktop` with an explicit registered instance and generation. The private store lives under `desktop/` inside that profile. The owner invokes `companion desk` for JSON commands or `companion desktop` with a trusted `--app` and `--companion` for a local window. Specify `--profile` once per login. The optional `--desktop-tools` flag on `mcp` or `companion client-config` requires stdio and a trusted helper. It grants no authority to edit rules or record observations. Existing send and reply settings are independent.

For local media jobs, initialize a new demo with `companion init-demo --with-media` or add an empty job store to a registered snapshot profile with `companion init-media`. Both `mcp` and `companion client-config` accept `--media-tools` only with a profile, explicit Companion and stdio. Read and media grants are required. Only synthetic profiles have a fixture publisher. See [media jobs](MEDIA_JOBS.md) for owner-only rules, authorization, output storage and examples.

`companion init-demo --with-actions` creates a **new synthetic profile** with private exercise files. The separate `--action-sandbox` flag requires this profile, an explicit Swift Companion executable and stdio. It includes the additional read tools. No setting in a standard profile, environment variable or send adapter can activate the sandbox. See [the walkthrough](MESSAGE_ACTIONS.md).

### Read-only window observation

Run `chatvault-mcp companion window-status --app "$desk"` with the absolute path to the trusted project desktop program. Add `--stdio` for the separate [one-tool server](TOOLS.md#native-window-status). These options are local to this command. No profile, login, listening port, client configuration or default tool catalog is changed. See [how to interpret the counts](COMPANION.md#native-window-check).

### Project maintenance

[Owner commands](MAINTENANCE.md) need no new configuration file. `maintenance diagnose` accepts optional paths to trusted local programs and an initialized desktop profile. The desktop requires `--allow-update-check` and confirmation for each online check. CI and the disable switch take precedence. Offscreen verification reads no existing user cache.

### Additional Environment Variables

| Variable | Default / Alias | Purpose |
| --- | --- | --- |
| `CHATVAULT_WXID` | Auto-discovered | Explicit Desktop Chat 4.x account `wxid` override when `CHATVAULT_DB_DIR` is unset |
| `SQLCIPHER_PATH`, `CHATVAULT_SQLCIPHER_PATH` | Auto-discovered (`PATH` / Homebrew) | Explicit path to the `sqlcipher` CLI binary |
| `CHATVAULT_FFMPEG_PATH`, `FFMPEG_PATH` | Auto-discovered (`PATH` / common install paths) | Optional path to `ffmpeg` with HEVC decoding, used to read full-size WXGF images. An invalid `CHATVAULT_FFMPEG_PATH` disables decoding instead of using another binary. Without `ffmpeg`, the local thumbnail is used |
| `CHATVAULT_SYNC_INTERVAL_SECONDS` | `20` (alias of `CHATVAULT_SYNC_INTERVAL`) | Interval in seconds between WAL sync checks |
| `CHATVAULT_WATCHER_DEBOUNCE_MS` | `500` (alias of `CHATVAULT_DEBOUNCE_INTERVAL_MS`) | Native watcher file event debounce duration in milliseconds |
| `CHATVAULT_WATCHER_MAX_WATCHES` | `50` (alias of `CHATVAULT_MAX_WATCHES`) | Maximum descriptors watched by the native watcher (`kqueue`/`inotify`) |
| `CHATVAULT_RECALL_INTERVAL` | `3` (alias of `CHATVAULT_RECALL_INTERVAL_SECONDS`) | Config polling interval in seconds for anti-recall scanning |
| `CHATVAULT_SUMMARY_DEFAULT_TONE` | `analytical` (`Config`) / `technical` (`SummaryPipeline`) | Default editorial tone (`technical`, `executive`, `casual`, `bulletin`) |
| `CHATVAULT_SUMMARY_DEFAULT_TEMPLATE` | `quick_brief` (`Config`) / `default_card` (`SummaryPipeline`) | Default visual card template for group link summaries |
| `CHATVAULT_SUMMARY_TIMEOUT_SECONDS`, `CHATVAULT_SUMMARY_TIMEOUT` | `30` | Timeout in seconds for summary LLM HTTP calls |
| `CHATVAULT_MCP_NO_UPDATE_CHECK` | Unset (`0`) | Set to `1` / `true` to disable daily checks and explicit maintenance requests to GitHub |
| `CHATVAULT_MCP_CACHE_DIR` | `~/.config/chatvault-mcp` | Directory for `update-check.json`. Cleanup excludes custom locations |
| `ONEBOT_SEND_API`, `ONEBOT_TOKEN`, `ONEBOT_SEND_TIMEOUT` | Fallback aliases | Legacy aliases for `CHATVAULT_SEND_API`, `CHATVAULT_SEND_TOKEN`, and `CHATVAULT_SEND_TIMEOUT` |

### Multimodal OCR & Voice Indexing Options

| Env Variable | JSON Key | Default | Description |
| --- | --- | --- | --- |
| `CHATVAULT_WHISPER_MODEL` | `whisper_model_path` | `null` | Optional path to local `ggml-*.bin` Whisper model for `whisper-cli` voice transcription |
| `CHATVAULT_TRANSCRIBE_CMD` | `transcribe_cmd` | `null` | Optional local speech-to-text command template receiving `{wav}` (e.g. `mlx_whisper {wav}`) |

- **OCR backend (`--ocr auto|vision|tesseract`):** On macOS, `auto` selects native Apple Vision OCR (`/usr/bin/swift`) for `zh-Hans`, `zh-Hant`, and `en-US`, falling back to `tesseract` (`chi_sim`/`eng`) if available. On Linux and Windows, put Tesseract on `PATH` with `chi_sim` or `eng` language data. `doctor --json` reports the detected executable backend under `media_decoders`. It does not test language packs or OCR quality.
- **Whisper model auto-discovery:** When `CHATVAULT_WHISPER_MODEL` / `whisper_model_path` is unset, `chatvault-mcp index --voice` scans `~/.local/share/chatvault-mcp/models`, `~/.cache/whisper`, `~/.local/share/whisper`, and `~/Library/Application Support/whisper` for `ggml-*.bin` (requires `whisper-cli` on `PATH`), or delegates to `CHATVAULT_TRANSCRIBE_CMD` / `transcribe_cmd`.
- **Chat history FTS5 indexing (`--chats`):** Opt in via `chatvault-mcp index --chats [--session ID] [--limit N]` to cursor-index decrypted chat tables incrementally for `find --kind chat` and `wechat_core_search_all(..., include_index=True)`.

## Outbound voice call sandbox

Pass `--sandbox DIR` on every `call-control` invocation. Use the same private directory for the CLI and the optional stdio server so they share durable attempt receipts. Start the server with this command.

```bash
chatvault-mcp call-control --sandbox DIR mcp
```

This server supports synthetic [preview and status](TOOLS.md#outbound-voice-call-sandbox) only. It ignores `CHATVAULT_CALL_ADAPTER_CMD` and rejects explicit `--adapter-cmd`. Approval stays in the CLI. The standard MCP server and inbound call assistant are unchanged.

### External outbound call helper

The CLI defaults to offline simulation. To use a trusted local WeChat UI helper, pass `--adapter-cmd COMMAND` on the `call-control` group before `preview`, `approve` or `status`. The option takes precedence over `CHATVAULT_CALL_ADAPTER_CMD`. Scope the variable to the intended commands and unset it for simulations. **Approval with a helper can place a real call.** An optional macOS [example UI helper](#example-macos-ui-helper) is included in `scripts/wechat_ui_helper.swift`.

Use a separate private directory for each account and helper. Use absolute paths and keep the helper, working directory, account, arguments and environment stable. ChatVault splits the command with `shlex.split` and starts it directly without a shell. Quote paths with spaces inside the command string. Keep secrets out of arguments. The private receipt binds the parsed arguments, executable path and working directory by digest, which does not verify executable contents or the logged-in account.

See the [CLI example and JSON protocol](TOOLS.md#external-call-helper-protocol). The helper runs with your privileges and must verify the account and call identity itself. Use only a helper you trust to perform read-only lookups and to refuse uncertain operations.

### Example macOS UI helper

`scripts/wechat_ui_helper.swift` is an optional trusted example for WeChat 4.2.x on macOS, tested with WeChat 4.2.2 and its English UI. It speaks both the [call protocol](TOOLS.md#external-call-helper-protocol) and the [Moments helper protocol](SOCIAL.md#dispatch-through-a-local-moments-helper). The helper uses macOS Vision OCR and synthetic clicks; grant Accessibility and Screen Recording to the process that runs it, keep WeChat logged in and visible, and review every preview before approval.

It opens chats and looks up sidebar names through [wechat-send-bridge](https://github.com/Popcornnnnnnnn/wechat-send-bridge) `wxsend`, observes the call menu and call window, waits for the authorized duration and clicks the hang-up control. It reports native call verification only after observing the target in the call window. Call targets must support WeChat voice calls; the helper does not switch accounts or infer a missing identity. Set `CHATVAULT_WECHAT_HELPER_ALIASES` to a JSON object mapping an exact target ID to its visible chat title when they differ.

For Moments, the example supports `publish`, `like`, `unlike`, `comment` and `reply`. `publish` requires one image supplied by `CHATVAULT_WECHAT_HELPER_IMAGE`; `audience` may be `self` or `public`. It reports `native_verified=false` after the composer closes because the private feed may not be readable from OCR. For feed actions, set `CHATVAULT_WECHAT_HELPER_ALIASES` so each fixture post ID (`target`/`post_id`) maps to an exact visible OCR phrase on that post. A reply also needs its `parent` comment ID mapped to an exact visible phrase; optional author and destination mappings let the helper check the visible name near the target. The helper finds the post in the visible feed, opens its two-dot action menu, selects Like/Cancel/Comment, uses the visible comment input or the parent comment Reply menu, and sends through the visible Send control. Comments and replies report `native_verified=true` only when the posted text is observed in OCR; likes report `native_verified=false`. Ambiguous targets, missing mappings or missing UI controls exit nonzero.

```sh
swiftc -O scripts/wechat_ui_helper.swift -o "$HOME/.local/bin/chatvault-wechat-ui-helper"
export CHATVAULT_WECHAT_WXSEND_BIN=/absolute/path/to/wechat-send-bridge/wxsend
export CHATVAULT_WECHAT_HELPER_STATE_DIR="$HOME/.local/share/chatvault-mcp/wechat-ui-helper"
export CHATVAULT_WECHAT_HELPER_IMAGE=/absolute/path/to/image.png
helper="$HOME/.local/bin/chatvault-wechat-ui-helper"
chatvault-mcp call-control --sandbox DIR --adapter-cmd "$helper" preview --key trial-1 --target DISPLAY_NAME --hangup-after 10
CHATVAULT_MOMENTS_ADAPTER_CMD="$helper" chatvault-mcp companion social --profile PROFILE --companion COMPANION --sandbox preview
```

Use a private state directory per account and helper. The helper stores attempt mappings atomically with mode `0600`; do not share the directory or point it at another logged-in account. Set `CHATVAULT_WECHAT_HELPER_DEBUG=1` to print OCR diagnostics to stderr; never enable it when logs could expose chat content. Compile and review the script before trusting it; newer WeChat releases can move controls, so verify the UI after upgrading.

## Silent call routing

> GPT-Live, silent routing with a separate feed and live transcripts require 0.10.0. Check your version with `chatvault-mcp --version` and [verify audio devices](SILENT_AUDIO.md#macos-silent-audio-check) before setting up a call.

Speaker playback requires explicit `--route speaker` and is audible in the room. The default `--route silent` needs a separate driver that is not yet distributed with ChatVault. Set `--mic-device` to its input-only microphone and `--playback-device` to its matching output-only feed. The defaults are `ChatVault Mic` and `ChatVault Mic Feed`. Keep BlackHole 2ch as the capture device. The Mac can stay muted. The assistant keeps the capture loopback unmuted and restores its mute and volume after the call ends or on the next launch after a crash. End the call manually before recovering settings.

## Optional GPT-Live call assistant

`call-assistant` uses `local` by default. For full-duplex audio on macOS in a checkout that includes the Live engine, use `uv sync --extra live`. The Live engine needs CoreAudio process monitoring, ffmpeg and BlackHole 2ch. It does not need Whisper or a local speech model.

Set `OPENAI_API_KEY` through your environment's secret manager. If it is empty or unset, the assistant looks for a macOS Keychain generic password with service `chatvault-call-assistant` and account `openai`. Keep the key out of CLI arguments and policy files. Missing credentials, a missing extra or a failed connection stop the run. Only explicit `--engine openai-live` enables this service.

Follow local rules on notice and consent **before** streaming. Caller audio and any other sound routed to BlackHole go to OpenAI. The assistant sets `store:false` and saves no live audio locally. Abuse-monitoring data may still be retained for up to 30 days. Voice sessions cost approximately US$0.05 per minute (2026-12-27). The default 240-second budget is about US$0.20. Speaker replies are audible in the room.

The policy's `disclosure` supplies the requested greeting. The model may paraphrase or omit it. Verify the caller yourself. [See routing, time limits and shutdown](TOOLS.md#call-assistant-on-macos).

## Call agent

**从源码试用（macOS）**　0.10.0 起已包含通话 Agent 参数。请在源码目录运行下方命令，确认帮助中有 `--agent` 选项。按[语音服务设置](#optional-gpt-live-call-assistant)配置凭据，安装 ffmpeg 和 BlackHole 2ch。默认静音还需要[单独的驱动](#silent-call-routing)，请核对麦克风和回送设备是否配对。若未安装静音驱动且房间里可以外放，请在检查和通话时都加上 `--route speaker`。暂停其他音频，先告知来电人并取得必要同意，再手动接听。

**Try from source on macOS.** The 0.10.0 release includes the call-agent options. Run the commands below from the source directory and check that the help output includes `--agent` before continuing. [Configure GPT-Live](#optional-gpt-live-call-assistant), install ffmpeg and BlackHole 2ch, and check for the [separate silent driver](#silent-call-routing) and its paired mic and feed. Without that driver, add `--route speaker` only if audible replies are appropriate. Pause other audio, obtain any necessary consent and answer manually.

```sh
uv sync --extra live
source .venv/bin/activate
chatvault-mcp call-assistant --help
chatvault-mcp call-assistant --list-devices
chatvault-mcp call-assistant --check-audio --engine openai-live
```

上面的预检和下方的通话示例都默认静音。核对设备时和通话时请用相同的参数。

- 静音需要单独的驱动。如果设备名称不同，用 `--capture-device` 指定来电回环、`--mic-device` 指定单向麦克风、`--playback-device` 指定配对的回送设备。
- 只有允许旁人听到 AI 回复时，才使用外放。在预检和通话命令末尾都加上 `--route speaker`，省略 `--mic-device`。外放仍需来电回环。

预检不会切换设备、接听电话或连接模型。通过后仍需实测双向声音。

The check above and call below both default to silent mode. Use the same device options for both. For custom names, set `--capture-device` for the incoming loopback, `--mic-device` for the silent microphone and `--playback-device` for its feed. For audible replies, add `--route speaker` to both commands and omit `--mic-device`. You still need the incoming loopback. The audio check does not start a call, switch devices or connect to a model. Test two-way audio separately.

All three permissions are off unless you explicitly pass `--agent FILE` with `--engine openai-live`. Create your own UTF-8 JSON file. This example enables all three for a test call.

```json
{
  "public_facts": ["Parcels can be left at reception."],
  "steering": true,
  "follow_up": true
}
```

Pass only information suitable for **every caller**. The assistant cannot verify identity. The file must be owned by you, regular and at most 16 KiB. Reading the file restricts its permissions to the owner. Omit fields to leave them off. Unknown or duplicate fields and non-boolean switches are rejected.

- `public_facts` adds up to 12 single-line facts of 120 characters each to the OpenAI session. These are literal strings. The assistant cannot use them to open files or access calendars or chat history.
- `steering` requires `--view`. Type one direction of up to 120 characters while connected. It goes to OpenAI and the response may reveal it to the caller. Service acceptance confirms receipt only. Check the reply bubble. A lost acknowledgment leaves delivery unconfirmed. No automatic retries. Keep the private viewer URL to yourself.
- **Take over call** in the GPT-Live live view does not need the agent file or `steering`. It stops audio upload and playback, cancels queued directions and the active response, and restores your microphone and speakers immediately. Repeated clicks and clicks without an active call are safe. A takeover records a local `takeover` event in saved transcripts and reports `manual_takeover` with `taken_over: true` in `--json`.
- `follow_up` creates one local task after a call with caller speech. It stores an unverified excerpt of up to 200 characters from the last three caller turns plus urgency, time, ID and completion state in `call-tasks/` under the runtime directory. This is independent of transcript saving. A notification can show caller words unless you use `--no-notify`. Completing a task keeps its file and does not contact anyone. Use `--limit` to show fewer tasks. Chat history filters such as `--session` and `--since` are unavailable for tasks and transcripts.

```sh
chatvault-mcp call-assistant --engine openai-live --caller test --wait --view --agent ./agent.json
chatvault-mcp calls --tasks
chatvault-mcp calls --tasks --done ID
```

**中文示例**　把示例里的公开资料换成「快递可以放前台」，保存到自己的 `agent.json`。只写任何来电人都能知道的内容。接听后可在窗口输入「问他几点到」，看 AI 的实际回复。指示可能被来电人听到，送达状态不代表 AI 已经照说。启用待办后，即使没有保存逐字稿，每通有来电人发言的电话也会在本机保存一条待核实的留言摘录。上面的 `ID` 用列表里的待办编号替换，标记完成不会回复来电人。GPT-Live 通话中点击实时窗口的「接管通话」无需启用 `steering`：立即停止音频上传和播放，取消排队指示和当前回复，恢复麦克风和扬声器；重复点击或没有通话时点击都安全。

## Local call transcripts

Saving is off by default. Set `CHATVAULT_SAVE_TRANSCRIPT=1` to keep text and timestamps from both speakers on this Mac. Use `--no-save-transcript` to override it for one call. The assistant appends JSONL to `call-transcripts/` under the configured runtime directory (directory mode `0700`, file mode `0600`). The files contain no audio or credentials. Delete the corresponding JSONL file to remove a saved conversation.

`--view` works independently of saving. It opens a temporary loopback page in the default browser. Keep its private URL to yourself. Use `calls --transcripts --open ID --handoff` for a read-only handoff summary of one saved call. [View and reopen calls](TOOLS.md#view-and-reopen-calls).

## Continuous Sync Daemon & Salt-Rotation Auto-Heal

- **Foreground incremental watch (`chatvault-mcp sync --watch`):** Watches `db_storage` and its Desktop Chat 4.x subdirectories with `kqueue` on macOS/BSD, `inotify` on Linux and recursive directory change notifications on Windows, debouncing WAL bursts (`--debounce-ms`). On Windows a directory change wakes the sync loop, which checks for stale databases. If notifications fail, polling continues (5 seconds by default on Windows). All platforms run periodic sweeps (`--fallback-interval`, `--full-sync-interval`) and write aggregate-only counts to `--status-file`. Pass `--core-only` to watch only `session.db`, `contact.db`, and `message_*.db`.
- **Background macOS LaunchAgent (`chatvault-mcp daemon`):** Install and manage a `KeepAlive` background watcher cleanly:
  ```bash
  chatvault-mcp daemon install [--core-only] [--debounce-ms 300] [--fallback-interval 15] [--superagent-rules FILE]
  chatvault-mcp daemon status [--json]
  chatvault-mcp daemon uninstall [--keep-plist]
  ```
- **Optional account passphrase auto-heal (`keys --save-passphrase`):** When extracting or importing keys via `chatvault-mcp keys --save-passphrase` (supported across LLDB, `--shadow-bootstrap`, `--passphrase-file`, `--passphrase-hex`, and `wcdb-key-tool`/`greenbubbles` `--import`), `chatvault-mcp` can store the 32-byte account passphrase in macOS Keychain (`wechat-mcp-passphrase`, via stdin pipe) or an owner-only `0600` file (`--passphrase-store file`). If the desktop chat client later rotates a shard's SQLCipher salt (for example during `VACUUM`), `SyncManager` automatically derives and verifies the new shard key, updates `keys.json` (`0600`), and decrypts immediately without re-attaching LLDB. *Security note:* opting in allows background Keychain reads via `/usr/bin/security` (or from `0600` `passphrase.key`) without interactive prompts; remove anytime with `chatvault-mcp keys --clear-passphrase`, and verify every shard's Page 1 HMAC health anytime with `chatvault-mcp doctor`.

### SuperAgent watch triage

Opt in for one foreground watcher by passing a separate [triage rules file](LOCAL_TRIAGE.md#inputs-and-policy).
Use `{}` for defaults. For example, save `{"attention":{"focus_mode":true}}` as `triage.json` and run

```sh
chatvault-mcp sync --watch --core-only --config config.json --superagent-rules triage.json
```

To deliver local desktop notifications for new alerts, add a `notify` policy to the
same rules file. It is disabled by default; opt in explicitly:

```json
{
  "attention": {"focus_mode": true},
  "notify": {"enabled": true, "routes": ["interrupt"], "retry_seconds": 30, "max_attempts": 3}
}
```

The watcher sends metadata-only notifications (`ChatVault · priority`, event type
and a short opaque session reference plus reason codes); message text, names and
sender IDs are not included. `routes` defaults to `["interrupt"]`; add `"digest"`
only if you want every digest-routed alert to notify too. Success updates the
archived alert's `notification_sent` flag. Failed notifications stay in the private
state and retry after `retry_seconds` (5–3600) up to `max_attempts` (1–10), including
after a restart; an unsupported desktop notifier is retried and then abandoned
with a count. Notification failures never roll back triage or advance offsets.
A successful send is recorded before the next cycle, so the same alert is not sent
twice. The foreground watcher prints `superagent notify: sent=… retry=… abandoned=…`
when it dispatches. `daemon install --superagent-rules FILE` puts the same rules
and notifications in the background LaunchAgent or systemd user service.

To batch digest-routed alerts into a scheduled summary, add local `HH:MM`
times and an optional `utc_offset_minutes` (−840–840, default 0 UTC) to
`notify`:

```json
{
  "attention": {"focus_mode": true},
  "notify": {
    "enabled": true,
    "routes": ["digest"],
    "retry_seconds": 30,
    "max_attempts": 3,
    "digest_times": ["12:00", "18:00"],
    "utc_offset_minutes": 480
  }
}
```

Digest-routed alerts are held for the next scheduled local minute after the
alert is recorded and then sent as one metadata-only notification
(`ChatVault · digest (N)`, containing only alert and conversation counts).
Alerts recorded after a slot wait for the next one, including late-arriving
messages; each due slot is summarized separately. Interrupt-routed alerts still send
immediately. A failed digest keeps the same batch pending and retries after
`retry_seconds` up to `max_attempts`; a successful batch marks all included
alerts `notification_sent`. Leaving `digest_times` empty keeps the existing
per-alert behavior. Changes to `notify` rules apply to alerts recorded afterward;
already pending batches retain their recorded route and schedule.

The first successful snapshot records starting positions without sending read receipts or producing alerts.
Later cycles, including the first cycle after a restart, read appended rows in regular
message shards. Each table has its own SQLite rowid position. Older or equal message
timestamps are eligible, even beyond the offline replay window. In-place edits and
rows inserted at or below a saved rowid are outside this mode. Use a separate
decrypted directory for each account.

Rules load at startup. The account ID supplies the default `self_id`. Contact,
group and tag exclusions run before scoring. When exclusions are active, unverified
senders are skipped. Missing contact metadata stops triage until a later cycle.
Cooldown, rate limits and quiet hours use message time. A nonempty cycle prints
only counts such as `superagent: interrupt=0 digest=2`; notification counts appear
only when the `notify` policy is enabled. Routes are suggestions for notification
routing and downstream consumers. Models and trigger actions are still separate;
the `notify` policy is the only active delivery added by this option.

The private file `<runtime_dir>/superagent/<scope>.sqlite` is scoped by account,
source directory and decrypted directory. The watcher commits its positions and
[alert metadata](LOCAL_TRIAGE.md#try-it) together, without message text, names
or `input_line`. To read the latest alerts, substitute the file for `FILE` below.

```sh
sqlite3 -readonly FILE 'SELECT summary FROM alerts_v1 ORDER BY rowid DESC LIMIT 10'
```

The file retains summaries and linkable identifiers until deleted. Protect it as
private data. Removing it while stopped resets both history and starting positions.
Omit `--superagent-rules` to disable triage without deleting state. Re-enabling it
catches up on rows appended while it was off.

### Linux and Windows background sync

Use absolute paths inside each configuration. Keep one stable label per account and avoid names that differ only by case. On macOS, preview the generated arguments with `--print-only` before installing.

```sh
chatvault-mcp daemon install --label local.chatvault.alpha --config "$config_a" --print-only
chatvault-mcp daemon install --label local.chatvault.alpha --config "$config_a"
chatvault-mcp daemon install --label local.chatvault.bravo --config "$config_b"
chatvault-mcp daemon status --label local.chatvault.alpha --config "$config_a" --json
chatvault-mcp daemon uninstall --label local.chatvault.alpha --config "$config_a"
```

- Install records absolute config and status paths, including a config selected through `CHATVAULT_CONFIG_FILE`. The default job keeps `~/.local/share/chatvault-mcp/scheduled-sync.status`. Custom jobs default to `scheduled-sync.<label>.status` in the same directory. If you supply `--status-file`, use a different file for each job.
- Reinstall older custom jobs with the same label and configuration to move future writes off the shared default. Status cannot attribute that legacy file to a custom label. Existing status files and account data remain after uninstall.
- Status and uninstall accept an optional `--config` path check against the installed job. A different label inside the plist, an unrecognized command or an attempt to change the installed config path stops the operation. To reassign a label, uninstall the old job first. Without a matching plist, uninstall skips launchctl.
- On Windows, use `chatvault-mcp daemon task install --label alpha --config "$config_a"` with absolute `db_dir`, `keys_file`, `decrypted_dir` and `runtime_dir`. Repeat with a separate label and file for the other account. Use the exact label for `status`, `stop` and `uninstall`. Supplying `--config` also checks the registered arguments, even after the file is removed. Task Scheduler coverage is synthetic.

Use a persistent installation and a separate JSON config for each account. Set **absolute paths** for `db_dir`, `keys_file`, `decrypted_dir` and `runtime_dir`. Run `chatvault-mcp sync --core-only --config FILE` first and check the counts. The background watcher reads these four paths from the file at each start. A missing or incomplete file prevents startup and automatic account discovery. Keep the file private and use a regular file without symlink components.

#### Linux

Run as your signed-in user without sudo in a session with `systemctl --user`. Preview and then install the polling watcher with these commands.

```bash
chatvault-mcp daemon install --config "$HOME/.config/chatvault-mcp/config.json" --core-only --print-only
chatvault-mcp daemon install --config "$HOME/.config/chatvault-mcp/config.json" --core-only
chatvault-mcp daemon status --json
```

Installation enables and starts `chatvault-mcp-sync.service` under `$XDG_CONFIG_HOME/systemd/user` (default `~/.config/systemd/user`). It runs `sync --watch` when the user manager starts and retries failures after ten seconds. It does not enable login lingering. Without a user manager, run `chatvault-mcp sync --watch --config FILE` in the foreground.

- Check `active_state`, `enabled`, `pid` and `last_sync` separately. A loaded unit can be inactive. `last_sync` is a saved aggregate snapshot, not a heartbeat. If the manager is unreachable, `manager_error` explains the failure and live state is unknown. The unit discards console output. For diagnostics, stop it and run the foreground command.
- Use the same `--label NAME` on every command for a separate account. This creates `chatvault-mcp-sync-NAME.service` and a separate aggregate status file. If you override `--status-file` at install time, pass it to `status` too.
- `chatvault-mcp daemon uninstall --keep-unit` stops and disables the service. Repeat the same install command to resume. Use `chatvault-mcp daemon uninstall` before changing the executable, options or config path. It preserves your config, snapshots and status file.
- `--print-only` renders without writing. `install --no-load` stages a file without checking the config or contacting systemd. Use `--unit-dir DIR` for offline staging. `uninstall --no-unload` removes only the file and does **not** stop or disable an active service. If activation fails, inspect `status` and retry the same install after restoring the user session.

#### Windows

Use a standard account and a Python installation with `pythonw.exe`. Task Scheduler starts the watcher immediately and at sign-in, then checks every minute for a missing process. Repeat install to resume after `stop`. Use the same `--label NAME` on each command for separate accounts.

```powershell
chatvault-mcp daemon task install --config "C:\ChatVault\config.json"
chatvault-mcp daemon task status --json
chatvault-mcp daemon task stop
chatvault-mcp daemon task uninstall
```

The Windows status command reports task state only. Successful foreground sync does not verify Task Scheduler or systemd login startup.

## Opt-in group join from QR images

`auto_submit` defaults to `false` (preview). Set it to `true` to let the adapter submit. ChatVault 0.13.0 and earlier permit submission when it is omitted, so set `auto_submit: false` explicitly on those versions. The Windows reference adapter still sends the image to File Transfer during a preview.

Enable `auto_join_group` in `config.json` to watch image messages in allowlisted source chats and call a local desktop adapter. It is off by default and does not change MCP tools. Run `chatvault-mcp group-join check` once or leave it running with `sync --watch`; both work only through the configured adapter. See [Group join from QR images](GROUP_JOIN.md) for configuration, the adapter JSON protocol, events, and the REST state endpoint.

```json
"auto_join_group": {
  "enabled": true,
  "monitor_groups": ["Demo source group"],
  "apply_reason": "Hi, I'd like to join the project discussion.",
  "auto_submit": false,
  "deduplicate": true,
  "adapter_cmd": "powershell -NoProfile -File C:\\path\\to\\group_join_adapter.ps1",
  "qr_decoder_cmd": ""
}
```

## Troubleshooting & FAQ

- **`Shadow bootstrap failed [code]` on macOS** — Follow the hint printed by `--shadow-bootstrap`. `desktop_wechat_running` / `client_exited` means the shadow client exited before capture; WeChat 4.x runs one instance, so quit desktop WeChat completely before retrying (`--shadow-bootstrap --pid PID` attaches to the running process instead). Use the [safe feedback template](SAFETY.md#shadow-bootstrap-feedback) to report the bracketed code and versions. Keep system protections enabled and leave out logs and paths.
- **`PermissionError: task_for_pid failed with kern_return_t=5` (Hardened Runtime & SIP):** Stock signed macOS Desktop Chat 4.1/4.2 builds use **Hardened Runtime** without `get-task-allow`, so macOS System Integrity Protection (SIP) blocks LLDB / `task_for_pid` attachment even when `sudo DevToolsSecurity -enable` is enabled. Extracting new SQLCipher keys requires relaxing SIP debugging restrictions or attaching to a debug-signed binary copy; meanwhile `chatvault-mcp doctor`, `chatvault-mcp demo`, `chatvault-mcp keys --image-keys-only`, reading existing `keys.json` / decrypted snapshots, `chatvault-mcp keys --import FILE`, `chatvault-mcp keys --passphrase-file FILE`, and `chatvault-mcp import-zip <archive.zip>` all work with stock SIP enabled.
- **`Operation not permitted` reading client container directory:** Grant **Full Disk Access** to your terminal, IDE, or Python runtime in **System Settings → Privacy & Security → Full Disk Access**.
- **`UnsafeLegacyCursor: Maximum server ID is not an incremental cursor`:** In Desktop Chat 4.0+, `server_id` is not globally monotonic across shards. Legacy `since_id` is rejected; use cursor pagination (`wechat_core_messages`) or `wechat_core_events`.
- **Windows and Linux are in testing.** Compatibility depends on the OS, desktop client build and ChatVault version. Check the [verified versions](KEY_COMPATIBILITY.md) and [release notes](../CHANGELOG.md) for differences between 0.9.2 and 0.10.0. [Background sync](#linux-and-windows-background-sync) requires a working local configuration and does not acquire keys. For an account-free trial, start with the [read-only demo](#first-connection), run `chatvault-mcp demo`, or use `chatvault-mcp import-zip` for an authorized export.
- **`window_sharing` warning on macOS Desktop Chat 4.2.2 (`kCGWindowSharingState=0` / `NSWindowSharingNone`):** The main window blocks screenshots, which only affects screenshot/GUI tooling (such as `wxsend`); local database decryption, sync, search, MCP, and REST reads are unaffected.
- **`database is locked` during decryption:** `chatvault-mcp` reads live WAL frames into memory snapshots; if contention persists, run `chatvault-mcp sync --force`.

<!-- mcp-name: io.github.Popcornnnnnnnn/chatvault-mcp -->
# ChatVault MCP

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Python: >=3.10](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![Platform: macOS | Windows Phase 1](https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20Phase%201-lightgrey)](#platform-and-version-matrix)
[![FastMCP: 50/40 Tools](https://img.shields.io/badge/FastMCP-50%20%2F%2040%20Tools-success)](docs/TOOLS.md)
[![LINUX DO](https://img.shields.io/badge/Community-LINUX%20DO-1c1c1e)](https://linux.do/)

**English** | [简体中文](README_CN.md)

On-device chat archive, decryption, and retrieval MCP server for Desktop Chat 4.x — pure-Python SQLCipher 4 decryptor, hybrid search engine, REST API (`:8300`), and guarded send bridge (`GPL-3.0-or-later`). Full support targets macOS (4.0, 4.1, and 4.2 desktop chat clients); Windows Phase 1 covers BYOK decryption, queries, MCP, REST, `demo`, and iLink outbound.

**Platform fingerprint:** Targets Desktop Chat 4.x (4.0 / 4.1 / 4.2) local containers using SQLCipher 4 shards, `.dat` media (V1/V2), `sns.db` (Moments), `favorite.db` (Favorites), `wxid_` / `@chatroom` IDs, Full Disk Access / LLDB / APFS shadow bootstrap, and optional 1:1 iLink Bot outbound.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-en-dark.svg">
  <img alt="ChatVault MCP architecture" src="docs/assets/architecture-en-light.svg">
</picture>

## Setup with your AI agent

Paste this prompt into Claude Code, Codex, Cursor, or Antigravity to inspect your Mac read-only and pick your install path interactively:

```text
Follow https://raw.githubusercontent.com/Popcornnnnnnnn/chatvault-mcp/main/skills/chatvault-mcp-setup/SKILL.md to inspect my Mac read-only and guide me step by step through setting up ChatVault MCP with clear plain-language choices before making any changes.
```

Install the bundled agent skills (`chatvault-mcp-setup` and `chatvault-mcp`) with `npx skills add Popcornnnnnnnn/chatvault-mcp`, or install the full plugin (MCP server + skills):
- Claude Code: `claude plugin install chatvault-mcp --marketplace Popcornnnnnnnn/chatvault-mcp`
- Antigravity (local clone): `agy plugin install ./plugins/chatvault-mcp`

## What is supported

### Live-verified capabilities

| Area | Supported today | Requirements and limits |
| --- | --- | --- |
| **Chats, contacts, Moments, Favorites** | Multi-shard chats, contacts, group members, reply `threads`, `crm` relationships, Favorites (`favorite.db`), Moments (`sns.db` + ISAAC-64 cache export), `timeline`, `dossier`, `open-loops`, read-only `calls` | Needs Full Disk Access on macOS and SQLCipher 4 keys in `keys.json` |
| **Service accounts (opt-in)** | Set `CHATVAULT_INCLUDE_BIZ_MESSAGES=1` for the sync and reader processes to include service notifications in core sync, history, search, statistics, unread previews and the timeline. Use compact mode for template cards and article lists. | Off by default. Pushes stay out of relationship analysis and the persistent chat index. With a hide list, service chats without a verified contact are hidden. |
| **Anti-recall** | Dual-signal archival (`chatvault-mcp recall`, recall MCP tools, `/api/recalls`) plus automatic in-place restoration at the original chronological position in message reads, context, timeline, and exports (`include_recalls=True`, `--no-include-recalls` to disable) | Requires `chatvault-mcp recall` running before messages are revoked; restores inside ChatVault MCP surfaces only, never modifies the desktop client |
| **Key extraction (`keys`)** | 4.0/4.1 Mach VM live scan (`--method vm`), 4.2+ non-sudo LLDB RW memory scan (`-m lldb`, no restart), APFS Shadow Bootstrap (`--shadow-bootstrap`), BYOK (`--import`, `--discover-external`, `--passphrase-file`), offline V2 `.dat` image key derivation (`--image-keys-only`), Page 1 HMAC checks, Keychain salt-rotation auto-heal | File access and developer settings do not confirm debugger access. If blocked, keep macOS protections enabled. Use `import-zip` and imported-archive search for exported conversations only. |
| **Sync, search, and exports** | Continuous `kqueue` incremental sync (`sync --watch`), macOS LaunchAgent (`daemon`), MCP pre-query auto-sync, SQLite FTS5 + loopback Ollama/OpenAI vector RRF hybrid search, read-only watch triggers, zero-SIP merge-forward ZIP import (`import-zip`), HTML reports (`report`), private Obsidian/HTML/CSV/JSONL export (`export`) | Local-only loopback embeddings; `kqueue` falls back to polling on Windows |
| **Media, OCR, and STT** | Plain/XOR/V1/V2 `.dat` images, Apple Vision OCR, native MCP `ImageContent` (`return_image=True`), SILK v3 (`pilk`) and `OPUS_RAW_V1` (`libopus`) to WAV, local Whisper/custom STT, PDFKit/OOXML document text extraction, local `.mp4` video export | Local cached media only; no remote download from upstream servers; videos are not auto-indexed |
| **MCP and REST** | 50 FastMCP tools (40 with `--core-only`, 34 with `--read-only`, or composable `--toolsets`), 8 MCP Resources, 4 Prompts, Streamable HTTP (`:8302/mcp`), legacy SSE (`:8301`), bearer-authenticated REST API (`:8300`) | Unified fail-closed `privacy_scope` (`excluded_contacts`, `excluded_groups`, `excluded_tags`, `--redact`); REST returns HTTP `503` if privacy metadata is unreadable |
| **Multi-account (dual-client)** | Concurrent isolated sync, LaunchAgent daemons, 40-tool MCP servers (e.g. primary + secondary instances), inode-pinned `companion session-counts`, storage overlap checks (`maintenance isolation`), and dual zero-focus iLink send/receive | Live-verified on macOS Desktop Chat 4.2.1. See [Multi-account isolation](#multi-account-isolation) |
| **Outbound send (off by default)** | 4.2+ default: official 1:1 iLink Bot (`setup --outbound --outbound-mode ilink`) + draft staging (`send --stage`) via the companion send bridge (`v0.3.0+`, see [docs/REPLY.md](docs/REPLY.md)). 4.0/4.1: desktop `wxsend`. Allowlist-only, quotas, circuit breaker, `send-queue` approval, and P1 idempotent operation receipts (`operation_get`, `reconcile`) | Disabled until configured. Groups and XML blocked. On 4.2+ (including 4.2.2), main-window screenshot blocking (`NSWindowSharingNone`) blocks GUI `wxsend` without affecting local DB reads. Uncertain (`submitted`/`unknown`) sends never auto-replay |

### Platform and version matrix

**Linux and Windows are not yet verified on a real desktop chat client, and neither has built-in live key extraction.** Ubuntu and Windows CI tests use synthetic databases only. Signing into the desktop client on Linux or Windows does not create a key file or give ChatVault database keys; you must supply your own authorized matching key file or 32-byte passphrase (`keys --import` / `keys --passphrase-file` / `keys --discover-external`), or use `demo` / `import-zip`. On macOS 4.2.2, the main window blocks screenshots (`NSWindowSharingNone` / `kCGWindowSharingState=0`); this affects screenshot/GUI tooling only and does not affect local reads, sync, MCP, or REST.

| Capability | macOS 4.0 | macOS 4.1 | macOS 4.2 | Windows Phase 1 (synthetic/CI only) |
| --- | --- | --- | --- | --- |
| Decrypt, query, MCP, REST, `demo` | Supported | Supported | Supported (4.2.2 reads unaffected by screenshot block) | Supported (CI/synthetic only) |
| Live key extraction (`vm` / `lldb` / `shadow`) | Supported | Supported | LLDB / Shadow | BYOK import only (Phase 2 planned) |
| Offline V2 `.dat` image keys (`kvcomm`) | V1 fixed key | Supported | Supported | BYOK / manual override |
| Moments (`sns.db` + cache export) | If present | Verified (4.1.12) | Verified (4.2.1) | Read `sns.db` if present |
| Real-time sync (`kqueue` / LaunchAgent) | Supported | Supported | Supported | Polling with optional Task Scheduler startup |
| Apple Vision OCR / `pilk` SILK extra | Supported | Supported | Supported | No Vision OCR; no default `pilk` wheel |
| Outbound send | `wxsend` / iLink | `wxsend` / iLink | iLink + `--stage` | iLink bridge |

### Optional modules (offline and synthetic verified)

- **Swift Companion and Streamable HTTP (`:8302/mcp`)**: Per-account read-only connection profiles (9 base tools plus opt-in message, media, social, and desktop catalogs), explicit local registrations, scoped event cursors, and bearer token rotation. See [docs/COMPANION.md](docs/COMPANION.md).
- **Swift Desktop Workspace**: Bilingual (ZH/EN) macOS app for up to 8 profiles with reply rule testing, recall/payment/roster views, local alerts, and maintenance checks. Write rehearsals use synthetic data only. See [docs/DESKTOP.md](docs/DESKTOP.md).
- **Call assistant (`chatvault-mcp calls`, `chatvault-mcp call-assistant`)**: Read-only local call records plus human-answered virtual-audio loopback screening. **macOS-only; not yet verified on a real live call.**
- **Maintenance CLI (`chatvault-mcp maintenance`)**: Account-free startup diagnostics, storage isolation checks, release checks, and reviewed cache cleanup. See [docs/MAINTENANCE.md](docs/MAINTENANCE.md).

### Explicitly not supported

- **No client patching or forced dual-launch (`SYS07`)**: ChatVault MCP never modifies client binaries or launches a second desktop client.
- **No native window recall interception (`REC07`)**: ChatVault MCP never injects dylibs or hooks the desktop client UI; recalls are restored in ChatVault MCP reads, REST API, timeline, and exports instead.
- **No arbitrary friend or group background send**: Official iLink Bot covers 1:1 bot chat and owner commands only.
- **No native quote-reply or remote media download**: Quote-reply sending and remote original-media download explicitly return `NotImplementedError`.
- **No cloud upload or telemetry**: All keys, decrypted snapshots, indexes, and exports stay local at `0600`/`0700`.

### Background sync on Windows

Tested with synthetic data only. Live desktop chat on Windows remains unverified. Set absolute paths for `db_dir`, `keys_file`, `decrypted_dir` and `runtime_dir` in the configuration.

Use a persistent Python installation with `pythonw.exe`. From a standard account, run
`chatvault-mcp daemon task install --config "C:\ChatVault\config.json"`.
The task starts immediately and at sign-in. A one-minute schedule restarts missing processes and ignores ticks while sync is running.
Use `daemon task status --json` for process state, `daemon task stop` to disable automatic starts, and repeat install to resume.
Use `daemon task uninstall` before changing configuration paths or removing Python. Add the same `--label` to each command for separate accounts.

## Multi-account isolation

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/multi-account-en-dark.svg">
  <img alt="ChatVault MCP dual-account and multi-account isolation" src="docs/assets/multi-account-en-light.svg">
</picture>

- **Full runtime separation**: Run separate config, `keys.json`, decrypted snapshot directory, LaunchAgent daemon, named MCP server instances (e.g. `chatvault`, `chatvault-b`), and optional iLink Bot bridge per running Desktop Chat 4.x account.
- **Fail-closed verification**: `chatvault-mcp maintenance isolation` blocks overlapping storage paths, and `chatvault-mcp companion session-counts` pins source device/inode identities and rejects crossed snapshots with `snapshot_mismatch`.
- **Zero GUI focus stealing**: Background sync uses `kqueue`, key extraction on 4.2+ uses non-sudo LLDB RW memory scanning, and dual-account sending uses official iLink Bots without UI clicks.

<details>
<summary><strong>Manual install, quick-start commands, and minimal MCP config</strong></summary>

### Prerequisites and install

1. Grant **Full Disk Access** to your terminal or IDE in **System Settings > Privacy & Security** so it can read the local Desktop Chat 4.x container directory (see [docs/CONFIG.md](docs/CONFIG.md) for exact paths).
2. Enable LLDB developer attachment if using live key extraction:
   ```bash
   sudo DevToolsSecurity -enable
   sudo dscl . append /Groups/_developer GroupMembership "$(whoami)"
   ```
3. Install with Homebrew (recommended on macOS), `uv`, or `pip`:
   ```bash
   brew install Popcornnnnnnnn/tap/chatvault-mcp
   # or fast wheel install via uv / pip:
   uv tool install popcornnn-chatvault-mcp
   pip install popcornnn-chatvault-mcp
   # or sandbox trial with zero setup:
   uvx --from popcornnn-chatvault-mcp chatvault-mcp mcp --demo
   ```
   If Homebrew 6.0+ refuses the formula as untrusted, run `brew trust --formula popcornnnnnnnn/tap/chatvault-mcp` and retry.
   Update anytime with `chatvault-mcp upgrade`. Set `CHATVAULT_MCP_NO_UPDATE_CHECK=1` to disable daily interactive update checks.

### Core CLI commands

```bash
chatvault-mcp doctor                                           # check permissions, SIP/LLDB, Page 1 HMAC keys, and bridge health
chatvault-mcp setup --interactive                              # guided onboarding + --verify + optional iLink bridge
chatvault-mcp setup --client claude-desktop --write            # write JSON MCP config (Claude Desktop / Cursor / Antigravity / Windsurf / OpenClaw; use --print for Codex / Claude Code)
chatvault-mcp keys -m lldb -o ~/.config/chatvault-mcp/keys.json # 4.2+ non-sudo LLDB RW scan (or -m vm on 4.1, --shadow-bootstrap, --import)
chatvault-mcp keys --image-keys-only                           # offline V2 .dat image key derivation
chatvault-mcp sync --watch --core-only                         # continuous kqueue incremental sync
chatvault-mcp recall --interval 2.0                            # dual-signal anti-recall monitor and local archive
chatvault-mcp daemon install                                   # install KeepAlive macOS LaunchAgent
chatvault-mcp index --chats --images --files --embed           # build FTS5 + loopback vector index
chatvault-mcp find "reimbursement" --semantic                  # hybrid RRF lexical + semantic search
chatvault-mcp dossier "Alice"                                  # offline pre-meeting contact dossier
chatvault-mcp open-loops --days 14                             # unanswered DMs, @mentions, and open commitments
chatvault-mcp timeline --limit 50 --redact                     # cross-session timeline with PII redaction
chatvault-mcp import-zip ./chat-export.zip --json              # zero-SIP merge-forward ZIP import
chatvault-mcp report daily --days 7 --redact -o digest.html    # interactive offline HTML report
chatvault-mcp export obsidian --session wxid_alice -o vault    # private Obsidian Markdown export (0600/0700)
chatvault-mcp send filehelper "Draft note" --stage             # 4.2+ default: stage draft without pressing Send
chatvault-mcp companion session-counts --config source.json    # inode-pinned read-only session totals
chatvault-mcp maintenance diagnose                             # account-free startup and package check
chatvault-mcp maintenance isolation a.json b.json --strict     # verify disjoint multi-account storage paths
chatvault-mcp mcp --transport stdio --core-only                # FastMCP stdio server (40 core tools; omit --core-only for 50)
chatvault-mcp serve --mode all --port 8300 --mcp-port 8301     # REST API (:8300) + FastMCP SSE (:8301)
```

### Minimal MCP client config

```json
{
  "mcpServers": {
    "chatvault": { "command": "chatvault-mcp", "args": ["mcp", "--transport", "stdio", "--core-only"] }
  }
}
```

For REST bearer tokens, environment variables (`CHATVAULT_*` with legacy fallback), MCP API compatibility details, and per-client snippets, see [docs/CONFIG.md](docs/CONFIG.md).

</details>

## Documentation router

| Topic | Guide |
| --- | --- |
| All 50/40 FastMCP tools, Resources, Prompts, Streamable HTTP, SSE, REST endpoints | [docs/TOOLS.md](docs/TOOLS.md) |
| Configuration, env vars, privacy scope, REST auth, client configs, FAQ | [docs/CONFIG.md](docs/CONFIG.md) |
| Outbound send, iLink, guardrails, `send-queue`, P1 operation receipts, queue migration | [docs/REPLY.md](docs/REPLY.md) |
| Multi-account profiles, Swift Companion, `session-counts`, Streamable HTTP | [docs/COMPANION.md](docs/COMPANION.md) |
| Optional bilingual macOS Desktop Workspace | [docs/DESKTOP.md](docs/DESKTOP.md) |
| Contacts, groups, Moments ZIP export, and synthetic social rehearsals | [docs/SOCIAL.md](docs/SOCIAL.md) |
| Scoped media search, resumable export jobs, and acquisition limits | [docs/MEDIA_JOBS.md](docs/MEDIA_JOBS.md) |
| Targeted message queries and offline action rehearsal | [docs/MESSAGE_ACTIONS.md](docs/MESSAGE_ACTIONS.md) |
| Maintenance CLI, storage isolation checks, cache cleanup, offline build kit | [docs/MAINTENANCE.md](docs/MAINTENANCE.md) |
| Capability roadmap (P0 to P7), multi-account boundaries, and live evidence log | [docs/ROADMAP.md](docs/ROADMAP.md) · [docs/PROGRESS.md](docs/PROGRESS.md) |
| Agent skill workflows (`npx skills add Popcornnnnnnnn/chatvault-mcp`) | [skills/chatvault-mcp/SKILL.md](skills/chatvault-mcp/SKILL.md) |

Licensed under [GPL-3.0-or-later](LICENSE). Community: [LINUX DO](https://linux.do/).

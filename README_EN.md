# ChatVault MCP

[简体中文](README.md) | **English**

[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20%2F%20Linux%20in%20testing-lightgrey)](#platform-and-version-support)
[![LINUX DO](https://img.shields.io/badge/Community-LINUX%20DO-1c1c1e)](https://linux.do/)

**Ask Claude, Codex or Cursor to find a quote, summarise a group chat or list your follow-ups.**

For Desktop Chat 4.x. Search runs on your computer with no telemetry and leaves your original messages untouched. A cloud model may receive the results your AI looks up.

![Demo: an AI assistant answers questions with quotes, promises and group decisions from ChatVault's sample chats](https://raw.githubusercontent.com/Popcornnnnnnnn/chatvault-mcp/main/.github/readme/demo-en.gif)

[Install](#install) · [Will it work on my computer?](#will-it-work-on-my-computer) · [Try the demo](#try-the-demo-data-first) · [Features](#features) · [Privacy and safety](#privacy-and-safety)

## Will it work on my computer?

| System | Status | Notes |
| --- | --- | --- |
| macOS | Supported | Primary platform, client 4.0 / 4.1 / 4.2 |
| Windows | In testing | Key access and core sync verified (Windows 11 ARM64, 4.2.2) |
| Linux | In testing | Key access and core sync verified (Ubuntu 24.04 arm64, 4.1.13) |

Other Windows and Linux features are mostly tested with synthetic data. ChatVault only reads history already stored on this computer. First-time setup usually needs the local database key, and whether that works depends on your system and client version. See [platform and version support](#platform-and-version-support). If the key is unavailable, you can import a chat ZIP or supply your own key.

## Install

### Let your AI set it up (recommended)

On **macOS**, paste this into Claude Code, Codex, Cursor or Antigravity. On Windows or Linux, check [the table above](#will-it-work-on-my-computer) first.

```text
Follow https://raw.githubusercontent.com/Popcornnnnnnnn/chatvault-mcp/main/skills/chatvault-mcp-setup/SKILL.md
Inspect my Mac and installed version read-only. Ask before making changes. Preserve existing MCP
settings and use chatvault as a separate server with --read-only --toolsets triage. Leave sending off.
Verify the connection and report only the conversation count and sync status. Keep messages private.
```

If you also use the demo, select `chatvault` for your own conversations. ChatVault leaves the original messages untouched. Sending requires separate configuration.

### Install it yourself

```bash
brew install Popcornnnnnnnn/tap/chatvault-mcp
chatvault-mcp setup --onboard
```

On the source device, select one local account, a forwarded ZIP or the synthetic demo. For a local account, the wizard checks existing credentials first. If needed, supply only the path to an authorized local `keys.json`. Keep system protections enabled and never paste or transfer keys. Use `chatvault-mcp setup --onboard --json` to check the saved account or ZIP without changing it. Use `chatvault-mcp setup --revoke` to revoke that grant while keeping local files. The demo leaves your selection intact. Check it separately with `chatvault-mcp setup --demo --verify`. See [local source authorization](docs/CONFIG.md#local-source-authorization).

`uv tool install popcornnn-chatvault-mcp` works too. Permissions, common commands and client configuration are in the collapsed section below.

<details>
<summary><strong>Agent Skills and plugins</strong></summary>

Skills provide instructions. The plugin also registers an MCP server with 40 core tools, including actions that can change state. For read-only queries, use the read-only configuration above.

- Skills: `npx skills add Popcornnnnnnnn/chatvault-mcp`
- Claude Code plugin: `claude plugin install chatvault-mcp --marketplace Popcornnnnnnnn/chatvault-mcp`
- Antigravity plugin (local clone): `agy plugin install ./plugins/chatvault-mcp`

</details>

<details>
<summary><strong>Manual install, quick-start commands, and minimal MCP config</strong></summary>

### Prerequisites and install

- On macOS, your terminal or IDE may need **Full Disk Access** under **System Settings → Privacy & Security** to read local chat history. Run `chatvault-mcp doctor` to check first. See the [configuration guide](docs/CONFIG.md).
- As an alternative to Homebrew or uv, run `pip install popcornnn-chatvault-mcp` in a Python 3.10+ virtual environment.
- Update with `chatvault-mcp upgrade`. Set `CHATVAULT_MCP_NO_UPDATE_CHECK=1` to disable daily interactive update checks.

### Core CLI commands

```bash
chatvault-mcp doctor                                           # check permissions, data availability and bridge health
chatvault-mcp setup --interactive                              # guided MCP client setup, with optional source selection and outbound bridge
chatvault-mcp setup --verify                                   # read-only local query, account match, text, dates and media sample
chatvault-mcp setup --client claude-desktop --read-only --toolsets triage --print  # preview a read-only entry with 10 tools. Replace --print with --write to update a JSON client after review
chatvault-mcp sync --watch --core-only                         # continuous kqueue incremental sync
chatvault-mcp recall --interval 2.0                            # dual-signal anti-recall monitor and local archive
chatvault-mcp daemon install                                   # install KeepAlive macOS LaunchAgent
chatvault-mcp index --chats --images --files --embed           # build FTS5 + loopback vector index
chatvault-mcp find "reimbursement" --semantic                  # hybrid RRF lexical + semantic search
chatvault-mcp dossier "Alice"                                  # offline pre-meeting contact dossier
chatvault-mcp open-loops --days 14                             # unanswered DMs, @mentions, and open commitments
chatvault-mcp timeline --limit 50 --redact                     # cross-session timeline with PII redaction
chatvault-mcp import-zip ./chat-export.zip --json              # import a merged-forward ZIP
chatvault-mcp report daily --days 7 --redact -o digest.html    # interactive offline HTML report
chatvault-mcp group-digest --group ID --yesterday              # read-only group text digest (JSON with sync coverage)
chatvault-mcp e2e-sync demo                                    # offline demo of encrypted snapshots and two-device convergence
chatvault-mcp triage --rules triage.json --list-watch          # read-only list of archived SuperAgent metadata alerts
chatvault-mcp export obsidian --session wxid_alice -o vault    # private Obsidian Markdown export (0600/0700)
chatvault-mcp send filehelper "Draft note" --stage             # 4.2+ default: stage draft without pressing Send
chatvault-mcp companion session-counts --config source.json    # inode-pinned read-only session totals
chatvault-mcp maintenance diagnose                             # account-free startup and package check
chatvault-mcp maintenance isolation a.json b.json --strict     # verify disjoint multi-account storage paths
chatvault-mcp mcp --transport stdio --core-only                # FastMCP stdio server (40 core tools; omit --core-only for 50)
chatvault-mcp serve --mode all --port 8300 --mcp-port 8301     # REST API (:8300) + FastMCP SSE (:8301)
```

**Read on another computer.** Export and verification require a POSIX system such as macOS or Linux. Run `chatvault-mcp archive export --session wxid_alice --since 2026-12-01 -o review` on a readable local snapshot. Copy the whole directory with private permissions intact, run `chatvault-mcp archive verify review` and open `review/index.html` in a browser. Use the browser’s Find command to locate a contract in the newest-first attachment list. Verification can pass with missing or unknown attachments, including unchecked items inside merged forwards. Original files and previews are labeled separately. The archive is unencrypted and attachments are unredacted. No recovery or write-back. See [portable archives](docs/MEDIA_JOBS.md#portable-offline-archive).

### Minimal MCP client config

Use this for your own chats after installing `chatvault-mcp`, configuring your account and completing the first sync. The client must be able to find the executable.

```json
{
  "mcpServers": {
    "chatvault": { "command": "chatvault-mcp", "args": ["mcp", "--transport", "stdio", "--read-only", "--toolsets", "triage"] }
  }
}
```

For REST bearer tokens, environment variables (`CHATVAULT_*` with legacy fallback), MCP API compatibility details, and per-client snippets, see [docs/CONFIG.md](docs/CONFIG.md).

</details>

## Try the demo data first

No login, key or personal chats needed. Give the prompt below to your AI to reproduce the demo above.

<details>
<summary><strong>Show the steps</strong></summary>

Paste this into an agent that can configure MCP. The demo runs without a chat account, database key or access to your own messages.

```text
Add a stdio MCP server called chatvault-demo to this AI client. Keep all existing entries.
Launch it with uvx --from popcornnn-chatvault-mcp==0.13.0 chatvault-mcp mcp --demo --read-only --toolsets triage
Ask before installing uv or writing configuration. Use only chatvault-demo and confirm
demo_mode=true before querying.
List the conversations, then find out when and where I'm meeting Alice tomorrow and what
we're going to discuss. Quote the original message.
```

**A successful connection** lists **3 sample conversations**. Alice suggests meeting **tomorrow at 3 pm at Coffee Lab** to go over the v1.0 release checklist. Her original message is in Chinese.

> 明天下午三点在 Coffee Lab 过一遍 v1.0 发布清单，我发你最新设计稿。

**Want to check locally first?** On 0.10.0 or newer, run `chatvault-mcp demo --check` to start a temporary read-only MCP server, confirm sending is disabled and find Alice’s meeting. Expect 10 read-only tools and 3 conversations. The check cleans up the temporary data and leaves client settings alone. [Troubleshoot the first connection](docs/CONFIG.md#first-connection)

### Configure the demo manually in a client that uses mcpServers

Install [uv](https://docs.astral.sh/uv/), add the `chatvault-demo` entry to your existing settings and reconnect the MCP server. The client starts the stdio process. If you run the command in a terminal, it waits for client input.

```json
{
  "mcpServers": {
    "chatvault-demo": {
      "command": "uvx",
      "args": ["--from", "popcornnn-chatvault-mcp==0.13.0", "chatvault-mcp", "mcp", "--demo", "--read-only", "--toolsets", "triage"]
    }
  }
}
```

This example uses [PyPI 0.13.0](https://pypi.org/project/popcornnn-chatvault-mcp/0.13.0/). The `--demo` flag selects synthetic data. The `--read-only --toolsets triage` options expose 10 tools for everyday tasks including unread triage, search, timelines and meeting briefs.

[Check the connection](docs/CONFIG.md#first-connection) · [Verify the first query](docs/TOOLS.md#first-query)

</details>

## Features

Once you've connected your own chats, try asking:

> - Which messages haven't I replied to today? Put the important ones first.
> - Who mentioned the expense report last month? Show me the exact words and the context.
> - This group had 300 messages today. Summarise the decisions and what I need to do.

<details>
<summary><strong>Chat history</strong></summary>

| Feature | What it does |
| --- | --- |
| **Global search** | Search all direct and group chats, filtered by chat, time, sender and message type |
| **Semantic search** (opt-in) | Find messages by meaning, with embeddings from Ollama or a compatible service on your machine |
| **Context and reply threads** | Read the messages around a hit and rebuild group discussions from quoted replies |
| **Unread triage** | Summarise unread chats with a preview of recent messages |
| **Timeline** | See every chat in one chronological view |
| **Recalled messages** (opt-in) | With the watcher running beforehand, recalled messages are kept locally and shown in their original place in reads and exports |
| **Message cards** | Read transfers, red packets, links, group announcements, pats and merged forwards. Search and export mini-program card metadata (subtypes 33, 36, 40 and 44). ChatVault never launches or opens the mini program |
| **Service accounts** | Read and search template cards such as payment and delivery notices, and article pushes by default. Set `CHATVAULT_INCLUDE_BIZ_MESSAGES=0` in both sync and reader processes to disable |
| [Daily group digest](docs/TOOLS.md#daily-group-digest) | Export plain-text messages for selected groups and a day as JSON, with the latest sync status and intervals of uncertain coverage. Never starts a sync |
| **ZIP import** | Import merged-forward ZIP files exported by the client and search them without a database key |

</details>

<details>
<summary><strong>Images, voice and files</strong></summary>

| Feature | What it does |
| --- | --- |
| **Images** | Decode encrypted local images so that a vision-capable AI can look at them |
| **Text in images** | Extract text from screenshots and photos, and index it for search |
| [Visible chat OCR](docs/VISION_FALLBACK.md) (0.10.0, macOS 14+) | With screen recording permission, read the text visible in one chat window on your Mac |
| **Voice to text** | Use transcripts the client already made, or transcribe with a local Whisper |
| **File contents** | Extract text from PDF, Office and text files |
| **Media export** | Export images, voice, video and files already cached on your machine |

</details>

<details>
<summary><strong>Moments, favorites and groups</strong></summary>

| Feature | What it does |
| --- | --- |
| **Moments** | Browse and search cached posts, including shared links, Channels cards and places, and export photos and videos |
| **Moments interactions** (opt-in) | See likes and comments from your notifications |
| **Moments actions** (macOS, optional helper, opt-in) | Review and approve a like, unlike, comment, reply or publish through a local command adapter; an example UI helper ships in the source and changes real Moments |
| **Favorites** | Search saved messages, links, notes and chat records |
| **Group members** | See the owner and the member list |
| **Group signups** (opt-in) | Look up signup lists and who joined |
| **Friend requests** (opt-in) | Look up requests you received and sent |
| **Call records** | List voice and video calls, or only the missed ones |

</details>

<details>
<summary><strong>People and follow-ups</strong></summary>

| Feature | What it does |
| --- | --- |
| **Contacts** | Find people by nickname, remark or ID, with candidates to choose from when names match |
| **Meeting brief** | Summarise direct chats, shared groups, Moments and favorites for one person |
| **Relationship signals** | See how often you talk, who has gone quiet and which groups you share, or compare two contacts |
| [Local memory graph](docs/MEMORY_GRAPH.md) (0.10.0) | Index people, groups and topics from a local snapshot. MCP access is opt-in |
| **Open loops** | Find unanswered direct messages, group mentions and promises not yet kept |

</details>

<details>
<summary><strong>Automation and export</strong></summary>

| Feature | What it does |
| --- | --- |
| **Continuous sync** | Update incrementally in the background, optionally from sign-in |
| **Watch rules** (opt-in) | Show a notification, save a copy or call a local webhook when a new message matches a rule |
| [Offline triage](docs/LOCAL_TRIAGE.md) (0.10.0) | Filter JSONL messages and deduplicate metadata-only alerts |
| **SuperAgent alerts** (opt-in) | Triage newly watched messages locally, keep retrying metadata-only notifications and batch them into scheduled digest summaries by local time; list archived alerts read-only from the CLI |
| **Encrypted snapshots** (opt-in) | Share an encrypted export through a local directory or an HTTP conditional-write endpoint with `e2e-sync`, including diff, status and verified pull. Anyone with the passphrase can read and author the vault |
| [Order review](docs/WORKFLOW.md) (0.10.0) | Review proposed order changes from messages before approving and exporting them to JSONL or CSV |
| **Reports** | Create offline HTML reports: daily digest, favorites, a person's portrait and messaging style |
| **Export** | Export to Obsidian, HTML, CSV or JSONL |
| **Sending** (opt-in) | Stage a draft for you to confirm, or send to allowlisted one-to-one chats through the official iLink Bot |
| **Outbound calls and timed hang-up** (macOS, optional helper, opt-in) | `call-control` previews the contact, account and duration, then CLI approval dispatches it. It can simulate offline; with a trusted local helper, it can dial a real voice call and hang up after the authorized duration |
| **Call agent** (macOS, source build, opt-in) | [Check for the `--agent` option](docs/CONFIG.md#call-agent) and run `chatvault-mcp call-assistant --check-audio --engine openai-live` before answering. With GPT-Live, choose which facts to share, type a direction during a call or keep a local follow-up. Facts and directions go to OpenAI and may reach any caller. Follow-ups store a message excerpt even when transcript saving is off. |
| **Auto-reply** (opt-in) | Reply by your own rules, with an allowlist, rate limits and a review queue |
| **Call assistant** (macOS, 0.10.0) | Answer manually and let AI respond. Follow both sides live (`--view`) or save transcripts locally (`--save-transcript`, off by default). The default silent route needs a separate driver. [Check audio first](docs/SILENT_AUDIO.md#macos-silent-audio-check). The default engine runs locally. Optional GPT-Live sends audio to OpenAI and incurs charges. Inform callers and obtain consent as required. [Setup and costs](docs/TOOLS.md#call-assistant-on-macos) |

</details>

<details>
<summary><strong>Privacy and integration</strong></summary>

| Feature | What it does |
| --- | --- |
| **Hide list** | Hide contacts, groups, tags or specific members inside one group. Reads, statistics, exports and local triage all apply the rules; if the settings cannot be read, access is refused |
| **Redaction** | Mask phone numbers, emails, ID numbers and links in the commands and tools that support it |
| **Read-only mode** | Expose only reading tools with `--read-only` |
| **Prompt-injection guard** | Mark chat content as untrusted data and hold suspicious cross-chat sends |
| **Multiple accounts** | Separate configuration, keys, sync and MCP server for each account |
| **MCP** | 50 tools by default, 40 with `--core-only`. Select individual toolsets as needed. The full server also offers 5 static resources, 3 resource templates and 4 prompts over stdio, HTTP or SSE |
| **REST API** | For scripts and other programs, with token authentication |
| **Desktop workspace** (optional) | A separate bilingual macOS app for testing reply rules and viewing alerts |

See the [tool reference](docs/TOOLS.md) and [configuration guide](docs/CONFIG.md) for parameters and how to turn features on.

</details>

This list covers MCP tools, CLI commands and optional components. Opt-in features are off by default. Features marked **0.10.0** are available since 0.10.0, and the demo above uses the PyPI 0.13.0 package. If you installed the CLI, check `chatvault-mcp --version` and the [changelog](CHANGELOG.md). Available options can differ between versions; check the command’s `--help`.

## Privacy and safety

- **Local search:** Indexing and search happen on your computer. The AI you connect sees what it looks up, and a cloud model may receive those results off-device.
- **Daily queries leave the client alone:** Only an explicit `keys` command may read the client process. ChatVault does not inject code, capture traffic or rewrite your original messages.
- **Use at your own risk:** There is no guarantee your account won't be restricted. Start with demo data or a secondary account.

<details>
<summary><strong>Full details</strong></summary>

- **Your data stays on your machine:** ChatVault reads a local SQLCipher 4 copy with a key held by the local client or supplied by you, then indexes and searches it locally, with no telemetry. The AI you connect sees what it looks up, so whether that leaves your machine depends on your model.
- **Read-only by default, with every feature included:** the default package keeps all features. Daily queries read the local snapshot and existing keys without touching the client process; only an explicit `keys` command reads process memory or attaches a debugger. ChatVault does not inject code, intercept traffic or change the chat client or its original data. Sending messages is something you turn on. For the most conservative setup, import a chat ZIP or use a key you supply against an existing snapshot.
- **Built for macOS** (client 4.0 / 4.1 / 4.2). Windows and Linux are still in testing: live key extraction and core sync have been verified on a real client, while other features remain mostly synthetic-tested.

</details>

Unofficial open-source project, not affiliated with Tencent; all trademarks belong to their respective owners. Before use, read the [disclaimer](DISCLAIMER.md): provided as is, at your own risk. See [docs/SAFETY.md](docs/SAFETY.md) for the data scope, key access methods and account-safety notes.

## Platform and version support

<details>
<summary><strong>Show tested versions, the feature matrix and Windows background sync</strong></summary>

**macOS is the primary platform.** Windows and Linux are in testing. Version 0.10.0 and later include verified live key extraction and core sync on Windows and Linux; you can also supply your own authorised key, use the demo or import a chat ZIP.

The [compatibility record](docs/KEY_COMPATIBILITY.md) covers these **`main` checks**:

- **macOS 27.3.1, client 4.2.2 (270861)**. A fresh setup synced the core databases. See [client update checks](CONTRIBUTING.md#client-update-checks).
- **Windows 11 ARM64 / desktop client 4.2.2.13**: `keys --method vm` (ctypes process-memory scan) verified 19/19 database keys by HMAC; isolated `sync --core-only` synchronized 3/3 core databases.
- **Ubuntu 24.04 arm64 / desktop client 4.1.13.29**: `keys --method vm` (`/proc/<pid>/mem` scan) verified 19/19 database keys by HMAC; `check-linux.py --live` passed import, increment, restart and media-byte checks. With `kernel.yama.ptrace_scope=1`, run with `sudo` or a `CAP_SYS_PTRACE` helper.
- Other features (search, export, background sync, outbound send, OCR) remain mostly synthetic-tested on these platforms. You can also supply your own authorized matching key file or 32-byte passphrase (`keys --import` / `--passphrase-file` / `--discover-external`), or use `demo` / `import-zip`. See [docs/KEY_COMPATIBILITY.md](docs/KEY_COMPATIBILITY.md) for the version/method matrix.

Other operating systems, architectures and client versions still need separate verification.

| Capability | macOS 4.0 | macOS 4.1 | macOS 4.2 | Windows (in testing; key extraction/core sync verified) | Linux (in testing; key extraction/core sync verified) |
| --- | --- | --- | --- | --- | --- |
| Read, query, MCP, REST, `demo` | Supported | Supported | Supported (4.2.2 verification covers only database access with an existing setup) | Supported | Supported |
| Live key extraction (`vm` / `lldb` / `shadow`) | Supported | Supported | `lldb` verified (22/25) | `vm` verified; own key import also works | `vm` verified; own key import also works |
| Offline V2 `.dat` image keys (`kvcomm`) | V1 fixed key | Supported | Supported | Your own key or manual override | Your own key or manual override |
| Moments (`sns.db` + cache export) | If present | Verified (4.1.12) | Verified (4.2.1) | Read `sns.db` if present | Read `sns.db` if present |
| Real-time sync (`kqueue` / LaunchAgent) | Supported | Supported | Supported | Polling with optional Task Scheduler startup | Polling, no automatic startup yet |
| Apple Vision OCR / `pilk` SILK extra | Supported | Supported | Supported | No Vision OCR; no default `pilk` wheel | Tesseract OCR, optional `pilk` |
| Outbound send | `wxsend` / iLink | `wxsend` / iLink | iLink + `--stage` | iLink bridge | Not verified |

### Background sync on Windows

Core-only sync has been verified on Windows 11 / desktop client 4.2.2.13; the background daemon and Task Scheduler startup remain synthetic-tested only, and long-running use with a live client is unverified. Set absolute paths for `db_dir`, `keys_file`, `decrypted_dir` and `runtime_dir` in the configuration.

Use a persistent Python installation with `pythonw.exe`. From a standard account, run
`chatvault-mcp daemon task install --config "C:\ChatVault\config.json"`.
The task starts immediately and at sign-in. A one-minute schedule restarts missing processes and ignores ticks while sync is running.
Use `daemon task status --json` for process state, `daemon task stop` to disable automatic starts, and repeat install to resume.
Use `daemon task uninstall` before changing configuration paths or removing Python. Add the same `--label` to each command for separate accounts.

</details>

## Not supported

- **Changing the chat client:** By default ChatVault does not inject code, patch the client, intercept traffic or rewrite original data. Recalled messages therefore appear in ChatVault results, not in the client window. The optional experimental `shadow` key path launches a temporary client copy; see the [safety notes](docs/SAFETY.md).
- **Background sending to ordinary friends or groups:** The official iLink Bot covers one-to-one bot chats only.
- **Sending quoted replies or downloading originals from the server:** ChatVault only handles files already cached on your machine.
- **Bypassing system protection:** If the system or the client does not allow reading the key, leave that protection on. You can still import a ZIP or use the demo data.

## Multi-account isolation

<details>
<summary><strong>Show multi-account details</strong></summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/multi-account-en-dark.svg">
  <img alt="ChatVault MCP dual-account and multi-account isolation" src="docs/assets/multi-account-en-light.svg">
</picture>

- **Full runtime separation**: Run separate config, `keys.json`, local readable snapshot directory, LaunchAgent daemon, named MCP server instances (e.g. `chatvault`, `chatvault-b`), and optional iLink Bot bridge per running Desktop Chat 4.x account.
- **Fail-closed verification**: `chatvault-mcp maintenance isolation` blocks overlapping storage paths, and `chatvault-mcp companion session-counts` pins source device/inode identities and rejects crossed snapshots with `snapshot_mismatch`.
- On macOS, background sync uses `kqueue`. Each account can have its own iLink Bot bridge.

</details>

## Architecture

<details>
<summary><strong>Show the architecture diagram</strong></summary>

ChatVault uses the local key to read the client's local SQLCipher 4 databases into a readable copy on your machine, searches and indexes that copy, and serves the results over MCP, REST or the command line. Reading uses a built-in pure-Python SQLCipher 4 implementation.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-en-dark.svg">
  <img alt="ChatVault MCP architecture" src="docs/assets/architecture-en-light.svg">
</picture>

</details>

## Documentation

[Browse guides by task](docs/README.md)

| Topic | Guide |
| --- | --- |
| All 50/40 FastMCP tools, Resources, Prompts, Streamable HTTP, SSE, REST endpoints | [docs/TOOLS.md](docs/TOOLS.md) |
| Configuration, env vars, privacy scope, REST auth, client configs, FAQ | [docs/CONFIG.md](docs/CONFIG.md) |
| Data scope, key access methods, account safety and reviewer talking points | [docs/SAFETY.md](docs/SAFETY.md) |
| Use risks and limitation of liability | [DISCLAIMER.md](DISCLAIMER.md) |
| Outbound send, iLink, guardrails, `send-queue`, P1 operation receipts, queue migration | [docs/REPLY.md](docs/REPLY.md) |
| Multi-account profiles, Swift Companion, `session-counts`, Streamable HTTP | [docs/COMPANION.md](docs/COMPANION.md) |
| Optional bilingual macOS Desktop Workspace | [docs/DESKTOP.md](docs/DESKTOP.md) |
| Contacts, groups, Moments ZIP export, and synthetic social rehearsals | [docs/SOCIAL.md](docs/SOCIAL.md) |
| Scoped media search, resumable export jobs, and acquisition limits | [docs/MEDIA_JOBS.md](docs/MEDIA_JOBS.md) |
| Encrypted multi-device snapshots (`e2e-sync`, local/HTTP relay, passphrase and limits) | [docs/E2E_SYNC.md](docs/E2E_SYNC.md) |
| Offline triage, SuperAgent watch alerts and scheduled digests | [docs/LOCAL_TRIAGE.md](docs/LOCAL_TRIAGE.md) · [docs/CONFIG.md](docs/CONFIG.md#superagent-watch-triage) |
| Example macOS UI helper (outbound calls and Moments) | [docs/CONFIG.md](docs/CONFIG.md#example-macos-ui-helper) |
| Targeted message queries and offline action rehearsal | [docs/MESSAGE_ACTIONS.md](docs/MESSAGE_ACTIONS.md) |
| Maintenance CLI, storage isolation checks, cache cleanup, offline build kit | [docs/MAINTENANCE.md](docs/MAINTENANCE.md) |
| Capability roadmap (P0 to P7), multi-account boundaries, and live evidence log | [docs/ROADMAP.md](docs/ROADMAP.md) · [docs/PROGRESS.md](docs/PROGRESS.md) |
| Agent skill workflows (`npx skills add Popcornnnnnnnn/chatvault-mcp`) | [skills/chatvault-mcp/SKILL.md](skills/chatvault-mcp/SKILL.md) |

Licensed under [GPL-3.0-or-later](LICENSE) with the [disclaimer](DISCLAIMER.md). Unofficial project, not affiliated with Tencent or its affiliates; all trademarks belong to their respective owners. Community: [LINUX DO](https://linux.do/) ([discussion](https://linux.do/t/topic/3439466)).

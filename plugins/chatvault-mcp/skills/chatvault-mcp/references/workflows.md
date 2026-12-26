# ChatVault MCP Reference Workflows

Detailed operational guide for `chatvault-mcp` active CLI commands, MCP tools (`40` core / `50` total; tool names remain `wechat_core_*` for API compatibility), Python library APIs (`chatvault_mcp`), privacy hide-lists, and diagnostics.

## Installation & Upgrades

```bash
# Homebrew (recommended on macOS)
brew install Popcornnnnnnnn/tap/chatvault-mcp
chatvault-mcp upgrade

# Or uv tool install from PyPI
uv tool install popcornnn-chatvault-mcp

# Agent Skill installation
npx skills add Popcornnnnnnnn/chatvault-mcp
```

## Cold-Start Checklist

1. **Diagnose environment:**
   ```bash
   chatvault-mcp doctor --json
   ```
   Verify:
   - `full_disk_access`: Terminal/IDE can read `~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/`.
   - `keys_file`: `~/.config/chatvault-mcp/keys.json` exists with `0600` permissions (or offline V2 image keys are derivable).
   - `decrypted_snapshots`: `~/.local/share/chatvault-mcp/decrypted/` contains decrypted shards such as `decrypted/message/message_0.db`, `decrypted/contact/contact.db`, and `decrypted/session/session.db`.
2. **Safe dry-run with synthetic sandbox:**
   ```bash
   chatvault-mcp demo --json
   chatvault-mcp dossier wxid_alice --db-dir ~/.local/share/chatvault-mcp/demo/decrypted
   chatvault-mcp find "Coffee" --db-dir ~/.local/share/chatvault-mcp/demo/decrypted
   ```
   Clean up sandbox anytime with `chatvault-mcp demo --clean`.

## Key Bootstrap Modes

- **Offline V2 image key derivation** (active CLI, zero process attachment):
  ```bash
  chatvault-mcp keys --image-keys-only --output ~/.config/chatvault-mcp/keys.json
  ```
- **Direct LLDB / Mach VM capture** (active CLI; requires DevToolsSecurity + relaxed SIP debugging):
  ```bash
  chatvault-mcp keys --method lldb --timeout 180
  ```
- **Shadow bootstrap** (active CLI; no-SIP debug-signed shadow client copy for key capture):
  ```bash
  chatvault-mcp keys --shadow-bootstrap --output ~/.config/chatvault-mcp/keys.json
  ```
- **Discover & import BYOK / backup keys or passphrases** (active CLI):
  ```bash
  chatvault-mcp keys --discover-external --json
  chatvault-mcp keys --import ~/.config/chatvault-mcp/imported-keys.json --import-format auto --output ~/.config/chatvault-mcp/keys.json
  chatvault-mcp keys --passphrase-file ~/.config/chatvault-mcp/passphrase.key --output ~/.config/chatvault-mcp/keys.json
  chatvault-mcp keys --passphrase-hex <64-hex-passphrase> --output ~/.config/chatvault-mcp/keys.json
  ```
  > Prefer `--passphrase-file` (`0600` regular file, 64-hex text or 32 raw bytes); `--passphrase-hex` exposes the passphrase in shell history and process `argv` (`ps`).

After acquiring keys, materialize decrypted SQLite snapshots:

```bash
chatvault-mcp sync
```

## Active Query Commands

### Person Dossier (`dossier`)

Compile an offline pre-meeting contact dossier across DMs, shared groups, Moments, media/files, recalls, Favorites, and open-loop questions/commitments:

```bash
chatvault-mcp dossier "Alice" --days 90 --max-messages 100
chatvault-mcp dossier wxid_alice --json
```

### Favorites & Multimodal Search (`favorites`, `index`, `find`)

```bash
chatvault-mcp favorites -q "architecture" --type link --tag work --limit 20
chatvault-mcp index --favorites --images --ocr vision
chatvault-mcp index --voice --whisper-model /path/to/ggml-base.bin
chatvault-mcp find "invoice" --kind image_ocr --limit 20 --json
```

## Cross-Session Timeline (`chatvault-mcp timeline` & `wechat_core_timeline`)

Active CLI & MCP usage (`40` core / `50` total tools):

```bash
chatvault-mcp timeline --since 1700000000 --until 1790000000 --session-type all --order desc --limit 100 --redact --json
chatvault-mcp timeline --type group --query "deploy" --cursor "<next_cursor>" --json
chatvault-mcp timeline --include-hidden --redact   # CLI-only override to include hide-listed chats
```

Python library usage:

```python
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.privacy import PrivacyPolicy

policy = PrivacyPolicy.from_env_and_config(
    {"excluded_groups": ["Private Ops"], "excluded_tags": ["medical"]}
)
tl = TimelineReader(HistoryReader("~/.local/share/chatvault-mcp/decrypted"), privacy_policy=policy)
page = tl.query_timeline(since=1700000000, limit=50, order="desc", session_type="all", redact=True)
```

### Read-Only Live SQLCipher Snapshots (`LiveSQLCipherPool`)

```python
from chatvault_mcp.db.live_sqlcipher import LiveSQLCipherPool

with LiveSQLCipherPool(db_dir, keys_map) as pool:
    rows = pool.query("message/message_0.db", "SELECT COUNT(*) AS n FROM Name2Id")
```

`LiveSQLCipherPool` stages isolated `0o700`/`0o600` snapshots of `.db`, `-wal`, and `-shm`, refreshes automatically on `(mtime_ns, size)` changes, requires 64-hex keys, and enforces strict read-only `SELECT`/`WITH` queries (config toggle: `live_sqlcipher_enabled` / `CHATVAULT_LIVE_SQLCIPHER=1`, with fallback to `WECHAT_LIVE_SQLCIPHER=1`).

### ZIP Archive Import, Interactive Reports & Private Exporters

Active CLI & MCP entrypoints (`40` core / `50` total tools, configured via `imported_archive_path` / `CHATVAULT_IMPORTED_ARCHIVE_PATH`):

```bash
# Import merge-forward ZIP into private SQLite + FTS5 (0600/0700)
chatvault-mcp import-zip ./chat-export.zip --json

# Generate zero-dep interactive HTML or JSON reports with PrivacyPolicy + --redact
chatvault-mcp report daily --days 7 --redact --claims-file ./claims.json --validate-evidence -o ./digest.html
chatvault-mcp report favorites -q "architecture" --redact -o ./favorites.html
chatvault-mcp report portrait --session wxid_alice --days 90 --redact -o ./portrait.html
chatvault-mcp report style --session wxid_alice --redact --json

# Export PrivacyPolicy-filtered chats privately (0600/0700)
chatvault-mcp export obsidian --session wxid_alice --redact -o ./vault
chatvault-mcp export html --session wxid_alice --redact -o ./alice.html
chatvault-mcp export csv --since 1700000000 --redact -o ./chats.csv
chatvault-mcp export jsonl --days 30 --redact -o ./chats.jsonl
```

Rich media & document/audio helpers exported from `chatvault_mcp.db`:
- `decode_audio_to_wav(audio_bytes, output_wav, sample_rate=16000)` — decodes both SILK v3 (`pilk`) and `OPUS_RAW_V1` (`libopus`).
- `extract_document_text(path, max_chars=50000, page_start=1, page_limit=20)` — bounded `.txt`/`.docx`/`.xlsx`/`.pptx`/`.pdf` extraction.
- `EmoticonResolver` and `parse_rich_message(msg_type, content)` — XML/SysMsg classification without network fetches.

Always pass `--redact` when generating shareable evidence or summary reports.

## Privacy Policy Configuration

`Config`, `chatvault-mcp timeline`, `doctor`, and the MCP server automatically load `excluded_contacts`, `excluded_groups`, and `excluded_tags` from `config.json` and `CHATVAULT_EXCLUDED_*` (falling back to `WECHAT_EXCLUDED_*`):

```json
{
  "excluded_contacts": ["wxid_bob", "Confidential Alias"],
  "excluded_groups": ["demo_team@chatroom", "Private Ops"],
  "excluded_tags": ["personal", "medical"],
  "live_sqlcipher_enabled": false
}
```

Or pass comma-separated environment variables:

```bash
export CHATVAULT_EXCLUDED_CONTACTS="wxid_bob,Confidential Alias"
export CHATVAULT_EXCLUDED_GROUPS="demo_team@chatroom,Private Ops"
export CHATVAULT_EXCLUDED_TAGS="personal,medical"
```

### Redaction Guarantees

`redact_text` / `redact_message` (and `--redact`) removes:
- CN mobile (`+86 138...`, `0086138...`, `13812345678`) and international phone numbers (`+1-...`, `+44 ...`, `(415) ...`)
- Email addresses (including sentence-final punctuation like `bob@example.com.`, while preserving `@chatroom` and `@im.chatroom` session identifiers)
- 18-digit CN Resident ID numbers
- 13–19 digit card/account runs (explicitly guarded against Unix second/ms/us/ns timestamps, `YYYYMMDDHHMMSS`, and UUIDs)
- API keys & credentials (`sk-`, `ghp_`, `gho_`, `AIza`, `AKIA`, `xoxb-`, `Bearer <token>`, PEM private key blocks, SQLCipher `x'<hex>'` pragmas)
- URLs when `redact_urls=True`

## MCP Client & Server Setup (Active CLI)

```bash
# Guided onboarding wizard, verification & safe localhost iLink outbound config
chatvault-mcp setup --interactive
chatvault-mcp setup --verify
chatvault-mcp setup --outbound --outbound-mode ilink

# Print config snippet without modifying client files
chatvault-mcp setup --client codex --core-only --print

# Safely merge into Claude Desktop config (writes .bak backup)
chatvault-mcp setup --client claude-desktop --core-only --write

# Manage local + loopback bridge approvals and quarantined iLink senders
chatvault-mcp send-queue review

# Run stdio MCP server (40 core tools with --core-only, 50 total by default; add --read-only or --toolsets)
chatvault-mcp mcp --transport stdio --core-only
```

## Troubleshooting

- **Permission denied reading `xwechat_files`:** Grant Full Disk Access to the terminal or MCP host in macOS System Settings -> Privacy & Security -> Full Disk Access.
- **LLDB `task_for_pid` blocked by SIP:** Do not disable SIP unnecessarily; use `chatvault-mcp demo`, `chatvault-mcp keys --image-keys-only`, `chatvault-mcp keys --shadow-bootstrap`, or `chatvault-mcp keys --import`.
- **Database locked / stale snapshot:** Run `chatvault-mcp sync --force` so 3-tier WAL checkpointing produces a clean read-only snapshot.
- **Key hygiene incident check:** Never paste raw keys or decrypted `.db` files into prompts or commits; verify `~/.config/chatvault-mcp/keys.json` mode is `0600`.

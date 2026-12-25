# Security Policy

## Supported Versions

Security fixes are released on the latest `0.8.x` release line:

| Version | Supported |
| --- | --- |
| `0.8.x` | Yes |
| `< 0.8.0` | No (upgrade to latest `0.8.x`) |

## Sensitive Local Artifacts

ChatVault MCP (`chatvault-mcp`) operates strictly on local macOS/Windows Weixin 4.x data and stores sensitive artifacts locally with owner-only (`0600` file / `0700` directory) permissions:

- `~/.config/chatvault-mcp/keys.json` (or legacy `~/.config/wechat-mcp/keys.json`) — SQLCipher 4 database keys and derived V2 `.dat` image AES/XOR keys.
- `~/.local/share/chatvault-mcp/runtime/api-token` — Bearer authentication token required by the local REST API (`:8300`).
- `~/.local/share/chatvault-mcp/runtime/mcp-http-token` — Bearer authentication token required by local single-account MCP Streamable HTTP (`:8302/mcp`) and legacy SSE (`:8301/sse`) when `--http-token-file` is not specified.
- `~/.local/share/chatvault-mcp/decrypted/` — Decrypted SQLite database snapshots.
- `~/.local/share/chatvault-mcp/recall-archive.sqlite`, `multimodal-index.sqlite`, and `outbound.sqlite` — Local recall, FTS5 search index, and outbound idempotency ledgers.
- `~/.local/share/chatvault-mcp/decoded_images/`, `decoded_audio/`, and `media_export/` — Private derived/exported media files (`0700`/`0600`).
- `~/.config/chatvault-mcp/config.json` — Optional user settings such as `summary_api_key` or `send_api_token`.

**Never** paste any of these files, raw decryption keys, Bearer tokens, real `wxid`/`uin` identifiers, or chat transcripts in public GitHub issues, pull requests, or discussions.

## Reporting a Vulnerability

Please report security issues privately using **GitHub Security Advisories**:

- Go to `https://github.com/Popcornnnnnnnn/chatvault-mcp/security/advisories/new` and submit a private report.

Do **not** open a public GitHub issue for unpatched security vulnerabilities. When reporting, please include:

1. Affected version (`chatvault-mcp --version`) and macOS / Windows / Python / Weixin 4.x versions.
2. Clear reproduction steps or a minimal proof of concept using synthetic data.
3. Redacted `chatvault-mcp doctor --json` output if environment-related.

## Security Model & macOS Platform Disclaimers

- **Read-only by default:** ChatVault MCP never sends Weixin messages or auto-replies unless you explicitly configure an external outbound send adapter (`CHATVAULT_SEND_API` / legacy `WECHAT_SEND_API` / `send_api_url` or `chatvault-mcp reply --transport-cmd`) and target policy.
- **Loopback REST API & MCP HTTP/SSE Transports:** `chatvault-mcp api`, `chatvault-mcp serve`, and `chatvault-mcp mcp --transport streamable-http|sse` enforce loopback binding (`127.0.0.1` / `::1`) and require `Authorization: Bearer <token>` on every endpoint by default. MCP HTTP transports (`/mcp` and deprecated legacy `/sse` + `/messages/`) also enforce `TransportSecuritySettings` with strict `Host` (`421`) and `Origin` (`403`) DNS-rebinding checks. Legacy SSE offers an explicit `--insecure-no-auth` opt-out (with a startup security warning) solely for legacy loopback clients that cannot send Bearer headers; loopback binding and `Host`/`Origin` checks remain enforced. Use an HTTPS reverse proxy if remote access is required.
- **macOS Full Disk Access & SIP:** Reading Weixin's container requires explicit user approval under **System Settings -> Privacy & Security -> Full Disk Access**. Stock macOS Weixin 4.1/4.2 builds ship with **Hardened Runtime** (without `get-task-allow`), so macOS System Integrity Protection (SIP) blocks attaching `lldb` / `task_for_pid` by default. ChatVault MCP does not bypass SIP or TCC; `chatvault-mcp doctor` inspects these states read-only, and offline capabilities (`chatvault-mcp keys --image-keys-only`, `chatvault-mcp demo`, and reading existing snapshots) work with stock SIP enabled.

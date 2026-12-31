---
name: chatvault-mcp-setup
description: Install, connect, verify or troubleshoot ChatVault MCP for an AI client. Reuse existing connections, try a synthetic read-only demo, or connect an authorized local archive. For everyday chat queries use chatvault-mcp.
---

# Connect ChatVault MCP

Use the user's language. Start with their requested client, account and data source. Ask only for missing choices. Explain what will change and get permission before installing software, writing configuration or accessing personal data. Reuse any approval already given for that exact action.

## 1. Choose the shortest path

- **Already connected** — Inspect the client's MCP server list and `tools/list`. Look for `wechat_core_health` on the selected server. If it works and the source matches, skip installation and use the [daily skill](../chatvault-mcp/SKILL.md). A client may have a working server even when no CLI is on the shell's PATH.
- **Trying ChatVault** — Use the demo below. It creates a local synthetic workspace. It needs no desktop account, special permissions or outbound messaging.
- **Existing local history or an exported ZIP** — Use the authorized data path below. Keep demo and real registrations separate.
- **CLI only** — Check the OS, `chatvault-mcp --version` and `chatvault-mcp setup --help`. Reuse a working installation. If needed, use `uv tool install popcornnn-chatvault-mcp` or, on macOS, `brew install Popcornnnnnnnn/tap/chatvault-mcp`. Python 3.10+ is required. Use the installed CLI's help and the connected server's schemas to decide what is available. A feature on the repository's main branch may still be unreleased.

macOS is the primary platform. Windows and Linux are in testing. Use native paths and only the features the installed build supports. Do not apply macOS permission or desktop automation steps on other platforms.

## 2. Try the synthetic demo

When the host supports a temporary stdio connection, have **the client** launch this command. A stdio server waits for a client and does not open a chat UI.

```bash
uvx --from popcornnn-chatvault-mcp==0.13.0 chatvault-mcp mcp --demo --read-only --toolsets triage
```

With an installed CLI, use `chatvault-mcp mcp --demo --read-only --toolsets triage`. For a persistent connection see section 3. To verify data without an MCP client, run `chatvault-mcp demo --json` and then `chatvault-mcp setup --demo --verify --json`. Check `verify.ok` and `verify.sessions_found`. This verifies local data only.

### Confirm the client can answer a question

Use only the selected demo connection. Check each response before the next call.

| Step | Call | Expected from the standard demo |
| --- | --- | --- |
| Discover | `tools/list` | 10 tools for read-only `triage`, including the three below |
| Confirm source | `wechat_core_health` with `{}` | `demo_mode: true`. Stop if missing or false to avoid querying real chats. |
| List | `wechat_core_sessions` with `{"limit":3}` | Three conversations |
| Search | `wechat_core_search_all` with `{"query":"Coffee Lab","limit":3}` | A message from Alice about meeting tomorrow at 3 pm (明天下午三点) at Coffee Lab |

Try “Alice 约我明天几点、在哪里见面？” Answer from the returned message. If the demo is missing, start the demo server first. If a result differs, check the selected server, its launch arguments and the demo directory. Do not reset a workspace or switch to a personal account to make the check pass.

## 3. Register one client

If the existing connection works, leave it alone. Otherwise preview the configuration for the user's client. These examples assume a persistent CLI installation.

```bash
chatvault-mcp setup --client codex --demo --read-only --toolsets triage --print
chatvault-mcp setup --client claude-code --demo --read-only --toolsets triage --print
chatvault-mcp setup --client cursor --demo --read-only --toolsets triage --print
```

- `codex` prints TOML and `claude-code` prints a POSIX shell command. On Windows, replace `--print` with `--json` for Claude Code. Pass `server_name`, `--`, `entry.command` and each item in `entry.args` as separate arguments to `claude mcp add` for stdio. Do not paste POSIX quoting into cmd.exe. Apply the preview only after approval.
- `cursor`, `claude-desktop`, `antigravity`, `windsurf` and `openclaw` support JSON writes. After approval, replace `--print` with `--write` in the matching preview command. Stop on a conflict. Preserve existing restrictions and other servers.
- Verify the executable path is available to the client, especially when launched outside a terminal. Avoid registering an ephemeral package cache path. For a real source, omit `--demo` only after section 4. Generated entries use `wechat-demo` and `wechat` respectively. The README uses the custom IDs `chatvault-demo` and `chatvault`. Reuse a matching registration, including one supplied by a plugin.
- For Streamable HTTP, the client points to an existing endpoint. Confirm the data source and permissions on the server. The client-side name alone cannot select demo data.
- Reload the client if needed. Repeat discovery and the relevant checks. Report what actually worked, any remaining permission step and one example question. A generated snippet alone does not prove connectivity.

## 4. Connect authorized data

When available, have the owner run `chatvault-mcp setup --onboard` privately on the source device. Never select an account by activity order or collect credentials through the client. Keep system protections enabled. For a saved selection, check `chatvault-mcp setup --onboard --json` locally first. Respect cancellation and revocation. Explain any partial result. Use the same configuration throughout, including `chatvault-mcp setup --revoke` if the owner requests revocation.

1. Confirm which account or export is in scope. Explain that the connected model can see query results. Offer `excluded_contacts`, `excluded_groups` and `excluded_tags` before connecting. A local read-only server can still refresh snapshots and sync state.
2. For an existing setup, inspect `chatvault-mcp doctor --json` and `chatvault-mcp setup --json` locally. Share only the readiness state, missing prerequisite or sanitized error code. On macOS, explain any required Full Disk Access for the actual host and leave granting it to the owner.
3. For an explicitly supplied export, use `chatvault-mcp import-zip --help` to confirm support. Importing writes a private local archive. Search that archive with `wechat_core_imported_search` when advertised. It is outside `triage`. An export does not enable live sync.
4. Run `chatvault-mcp setup --verify --json` separately from configuration writes. Check the reported source and `verify.ok`. If the archive or snapshot is unavailable, stop at that boundary. Do not run credential operations such as `--shadow-bootstrap` or `--discover-external`, weaken system protections or request secrets.
5. For an authorized snapshot, register the read-only profile, then verify health and a small query in the target client. Keep real identifiers, message bodies, local paths, `bot_token` and other credentials out of diagnostic output.

## Optional outbound messaging

Keep this separate from onboarding. Only discuss it if requested. `ilink` uses a separate 1:1 bot. Desktop `stage` puts a draft into an input box and `send` can deliver it. Avoid desktop GUI sending on macOS client 4.2+ or unknown versions. Window capture can be restricted by `NSWindowSharingNone`. Keep target checks enabled.

The `non_allowlist` policy queues non-allowlisted destinations for approval. `all` queues every message. Leave `chatvault-mcp send-queue review` to the owner. Never approve, send or replay a queued item as a connection test.

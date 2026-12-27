# ChatVault task reference

Use the connected client's tool schemas first. For installation, preview and verification steps, see [the setup skill](../../chatvault-mcp-setup/SKILL.md). To install just the agent skills with the user's consent, use `npx skills add Popcornnnnnnnn/chatvault-mcp`. The skills provide instructions. A separate MCP registration or CLI installation runs queries.

## Pick the narrowest connection

| Need | Launch arguments after `chatvault-mcp mcp` |
| --- | --- |
| First demo, including a group digest and meeting brief | `--demo --read-only --toolsets triage` |
| Daily search and summaries on an authorized snapshot | `--read-only --toolsets triage` |
| Basic reads and cross-chat search, without dossiers or timelines | `--read-only --toolsets minimal` |
| Daily reads plus Favorites and imported archive search | `--read-only --toolsets triage,favorites,search` |
| Existing plugin compatibility | `--core-only` exposes the core catalog, including actions. This flag alone does not enforce read-only access. |

Check `tools/list` after changing profiles. Use only the selected source. A scoped connection may require an exact session ID and forbid global searches. Never add a broader server to work around those limits.

## Query an authorized snapshot from the CLI

Use `chatvault-mcp --version` and the relevant subcommand's `--help` to check availability. Choose one command for the question. The names below are examples. Resolve a real name unambiguously before reading the conversation. Keep raw output private.

```bash
chatvault-mcp resolve "Alice" --json
chatvault-mcp dossier "Alice" --days 30 --max-messages 50
chatvault-mcp find "release checklist" --limit 5 --compact
chatvault-mcp timeline --order desc --limit 20 --redact --json
chatvault-mcp favorites -q "roadmap" --limit 5
```

For a CLI-only demo, run `chatvault-mcp demo --json` first. Use the returned `decrypted_dir` explicitly as `--db-dir` for a supported command. Do not run unscoped commands against a real account to test a demo.

## Additional requests

- **Favorites and Moments** — Use `wechat_core_favorites` or `wechat_core_moments_search` only when advertised and requested. Keep each source identifiable in the answer.
- **Images and voice** — When the schema permits, `wechat_core_search_all` with `include_index=true` can include cached OCR, voice transcripts and Favorites. Identify machine-derived evidence. A missing index does not establish that the content is absent. Building an index or deriving media is a separate action.
- **Forwarded ZIP** — With explicit permission, `chatvault-mcp import-zip ./chat-export.zip --json` writes a private local archive. Use `wechat_core_imported_search` with a short query and `redact=true` when available. Label the result as an imported archive and state any coverage limits.
- **Saved report** — Confirm the scope and output location. For example, `chatvault-mcp report daily --days 7 --redact -o ./digest.html` writes a local report. Redaction can leave identifying context. Inspect it before any separately authorized sharing.
- **Calls** — Check the installed CLI's `call-assistant --help` before suggesting options. Treat live calls, third-party audio processing and transcript storage as separate opt-ins. Have the owner confirm the caller, answer and hang up manually. Never start a call just to test a connection.

## Recovery and privacy

| Symptom | Next step |
| --- | --- |
| Server starts but the client shows no tools | Confirm the client launched the stdio process, reload the registration and inspect the active tool list. A terminal waiting for input is normal for stdio. |
| Server reachable, no results | Confirm demo versus real source, account, time range and available snapshots. `chatvault-mcp setup --verify --json` checks data readability separately from the client's connection. |
| Missing permission or stale data | Use `chatvault-mcp doctor --json` locally with authorization. Report a short diagnostic code, version and missing prerequisite. Never share raw logs, account paths or database files. |
| Response cut short | Narrow the window, use compact results and paginate with the original filters. Report the actual range covered. |
| Uncertain delivery | Use `wechat_core_operation_get` or `wechat_core_reconcile` if available. Do not replay the send. |

Honor `excluded_contacts`, `excluded_groups` and `excluded_tags` and their environment equivalents `CHATVAULT_EXCLUDED_CONTACTS`, `CHATVAULT_EXCLUDED_GROUPS` and `CHATVAULT_EXCLUDED_TAGS`. Do not reveal hidden identities, override the filters or change the owner's privacy settings during a query.

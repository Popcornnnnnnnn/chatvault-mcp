# ChatVault MCP Plugin

One-command plugin bundle for Claude Code and Antigravity.

## Install

- **Claude Code (in-session)**:
  ```text
  /plugin marketplace add Popcornnnnnnnn/chatvault-mcp
  /plugin install chatvault-mcp@chatvault-mcp
  ```
- **Claude Code (CLI)**:
  ```bash
  claude plugin install chatvault-mcp --marketplace Popcornnnnnnnn/chatvault-mcp
  ```
- **Antigravity (from a local clone)**:
  ```bash
  agy plugin install ./plugins/chatvault-mcp
  ```

## What This Plugin Installs

- **MCP server (`wechat`, server ID kept for API compatibility)**: Runs `uvx --from popcornnn-chatvault-mcp chatvault-mcp mcp --transport stdio --core-only` (40 on-device Desktop Chat 4.x core tools).
- **Agent skills**:
  - `chatvault-mcp-setup`: Read-only environment probe and interactive onboarding guide.
  - `chatvault-mcp`: Daily workflows for search, timelines, dossiers, Favorites, Moments, exports, and privacy redaction.

## Prerequisites

- **macOS Full Disk Access**: Grant Full Disk Access to your terminal or IDE in **System Settings > Privacy & Security** so `chatvault-mcp` can read local Desktop Chat 4.x storage.
- **`uv` / `uvx`**: Required to launch `popcornnn-chatvault-mcp` on demand via `uvx`.
- **SQLCipher 4 keys**: Run `chatvault-mcp doctor` or follow the `chatvault-mcp-setup` skill to bootstrap local keys.

## Documentation

See the [main README](https://github.com/Popcornnnnnnnn/chatvault-mcp#readme) for full capabilities, platform support, privacy controls, and CLI reference.

# ChatVault MCP Plugin

This bundle connects Claude Code or Antigravity to ChatVault and includes two agent skills. Use [setup](skills/chatvault-mcp-setup/SKILL.md) to connect a client and [daily queries](skills/chatvault-mcp/SKILL.md) to find messages, summarize a group or prepare a meeting brief.

## Try the demo first

Use the quick start’s `chatvault-demo` stdio connection or reuse the CLI’s `wechat-demo` entry. The client launches this command using `uvx` from uv.

```bash
uvx --from popcornnn-chatvault-mcp==0.13.0 chatvault-mcp mcp --demo --read-only --toolsets triage
```

The demo uses synthetic data and requires no desktop account. Confirm `wechat_core_health` returns `demo_mode: true`. Ask **“Where and when did Alice suggest meeting?”** The standard demo has three conversations and one match for “Coffee Lab” at 3 pm tomorrow.

## Install the plugin

The bundled [server configuration](mcp_config.json) uses the existing `wechat` ID and launches `uvx --from popcornnn-chatvault-mcp chatvault-mcp mcp --transport stdio --core-only`. It targets a configured local account and exposes 40 core tools. Some tools can change state. For a read-only connection, follow the setup skill with `--read-only --toolsets triage` instead. Do not register a second copy of an existing server.

In a Claude Code session, run both commands.

```text
/plugin marketplace add Popcornnnnnnnn/chatvault-mcp
/plugin install chatvault-mcp@chatvault-mcp
```

For Antigravity, run this from the repository root.

```bash
agy plugin install ./plugins/chatvault-mcp
```

Make sure the host can find `uvx`. After reloading the client, check `tools/list`, verify the intended account and run a small authorized query. On macOS the host may need Full Disk Access for personal data. Query results are visible to the connected model. Keep credentials and private diagnostics out of the conversation.

See the [project README](https://github.com/Popcornnnnnnnn/chatvault-mcp#readme) for platform support and the [tool reference](https://github.com/Popcornnnnnnnn/chatvault-mcp/blob/main/docs/TOOLS.md) for the full catalog.

# ChatVault 文档 · Documentation

第一次使用，请从 [中文上手指南](../README.md) 或 [English quick start](../README_EN.md) 开始。演示数据和真实聊天记录分开存放。安装包包含哪些功能，以[对应版本的发布记录](../CHANGELOG.md)为准。

Start with the demo before connecting an account. The [changelog](../CHANGELOG.md) separates released features from changes on `main`.

## 使用与接入 · Using ChatVault

| 我想做什么 / Goal | 从这里开始 / Start here |
| --- | --- |
| 让 Agent 帮我安装 / Guided setup | [Setup skill](../skills/chatvault-mcp-setup/SKILL.md) · [Client configuration](CONFIG.md#mcp-client-configurations) |
| 验证第一次查询 / Check the first result | [Read-only demo](CONFIG.md#first-connection) · [Tool selection](TOOLS.md#first-query) |
| 查消息、整理未读、准备会面 / Search, triage and prepare for meetings | [Agent workflows](../skills/chatvault-mcp/SKILL.md) · [Core tools](TOOLS.md#core-fastmcp-tools-40-tools) |
| 解决连接问题 / Diagnose a connection | [Troubleshooting](CONFIG.md#troubleshooting--faq) · [Local maintenance](MAINTENANCE.md) |
| 限制可访问的账号和内容 / Scope account access | [Separate accounts](CONFIG.md#separate-local-accounts) · [Connection profiles](TOOLS.md#connection-profile) |
| 配置消息发送和人工确认 / Configure outbound approval | [Reply controls](REPLY.md) · [Message actions](MESSAGE_ACTIONS.md) |
| 了解 Mac 通话助手 / Learn about calls on macOS | [Call assistant](TOOLS.md#call-assistant-on-macos) · [Transcript settings](CONFIG.md#local-call-transcripts) |

## 开发与维护 · Development

- [MCP and REST reference](TOOLS.md) · [Configuration](CONFIG.md) · [Architecture](ARCHITECTURE.md)
- [Contributing](../CONTRIBUTING.md) · [Acceptance checks](ACCEPTANCE.md) · [Progress](PROGRESS.md) · [Roadmap](ROADMAP.md)

以下是研究原型，不能用来判断正式版支持哪些功能。 These design studies do not indicate released capabilities.

- [Memory graph](MEMORY_GRAPH_SPIKE.md) · [Workflow runtime](WORKFLOW_SPIKE.md) · [Multi-device sync](E2E_SYNC_SPIKE.md) · [Background agent](SUPERAGENT_SPIKE.md)

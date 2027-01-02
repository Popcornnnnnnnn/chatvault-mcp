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
| 了解安全边界与对外口径 / Review data scope and talking points | [安全边界与口径](SAFETY.md) · [Safety scope](SAFETY.md#一句话口径--one-sentence-scope) |
| 从二维码申请加群 / Join groups from QR images | [群二维码自动申请](GROUP_JOIN.md) · [Group join](GROUP_JOIN.md) |
| 阅读使用风险与责任限制 / Read the disclaimer | [使用风险与免责声明](../DISCLAIMER.md) · [Disclaimer](../DISCLAIMER.md#english) |
| 检查 Mac 通话设备 / Check call devices | [静音预检](SILENT_AUDIO.md) · [Silent audio check](SILENT_AUDIO.md#macos-silent-audio-check) · [Call assistant](TOOLS.md#call-assistant-on-macos) · [Transcript settings](CONFIG.md#local-call-transcripts) |
| 离线整理消息、群日报和订单 / Review messages, group digests and orders | [Local triage](LOCAL_TRIAGE.md) · [Daily group digest](TOOLS.md#daily-group-digest) · [Order workflow](WORKFLOW.md) |
| 配置监听提醒与定时摘要 / Watch alerts and scheduled digests | [Local triage](LOCAL_TRIAGE.md) · [SuperAgent watch triage](CONFIG.md#superagent-watch-triage) |
| 多设备加密快照 / Encrypted multi-device snapshots | [e2e-sync](E2E_SYNC.md) · [Snapshot spike](E2E_SYNC_SPIKE.md) |
| 审核并操作朋友圈或外呼 / Review and dispatch Moments actions or outbound calls | [Moments helper](SOCIAL.md#dispatch-through-a-local-moments-helper) · [Example macOS UI helper](CONFIG.md#example-macos-ui-helper) · [Outbound call sandbox](TOOLS.md#outbound-voice-call-sandbox) |
| 识别窗口文字、查询关系 / Read visible text and explore relationships | [Visible chat OCR](VISION_FALLBACK.md) · [Memory graph](MEMORY_GRAPH.md) |

## 开发与维护 · Development

- [macOS 离线演示包与首次启动检查 / macOS demo app and first-launch check](../desktop/README.md)
- [MCP and REST reference](TOOLS.md) · [Configuration](CONFIG.md) · [Architecture](ARCHITECTURE.md)
- [Contributing](../CONTRIBUTING.md) · [Safety and scope](SAFETY.md) · [Acceptance checks](ACCEPTANCE.md) · [Progress](PROGRESS.md) · [Roadmap](ROADMAP.md)

以下是研究原型，不能用来判断正式版支持哪些功能。 These design studies do not indicate released capabilities.

- [Memory graph](MEMORY_GRAPH_SPIKE.md) · [Workflow runtime](WORKFLOW_SPIKE.md) · [Multi-device sync](E2E_SYNC_SPIKE.md) · [Background agent](SUPERAGENT_SPIKE.md)

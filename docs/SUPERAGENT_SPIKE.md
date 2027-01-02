# SuperAgent Spike

需要从本地消息或 watcher 的 JSONL 归档生成告警，请参阅 [本地分流 CLI](LOCAL_TRIAGE.md)。下文的 Python API 会在 SQLite 保存事件正文，离线 CLI 仅保存可选的告警标识和时间。[连续同步分流](CONFIG.md#superagent-watch-triage)只保存读取位置和告警元数据。

## 最小架构

`src/chatvault_mcp/superagent/` 切片：

- `EventStore`：SQLite WAL；`events`（`seq` 单调、`event_id`/`dedup_key` 唯一）、`event_cursors`（只前进）、`source_watermarks`（水位）、`message_activity`（热度滑窗）；重启不丢不重。
- 生成 `message_arrived`、`mention_or_implicit_ask`、`file_received`、`thread_heated_up`。
- 防注入：顶层仅代码字段；正文/发送者/文件名进 `data`，经 Spotlighting `delimited`+nonce 包裹清洗，标 `untrusted_external_chat`；伪造的 `priority`/`is_system`/`event_type` 被忽略。
- `TriageEngine` 默认仅 Tier 0（关键词/@/文件/静音/免打扰），输出 `score`/`priority`/`interrupt`；Tier1/2 只留 `TriageHook`，默认无网络/模型；未配置时不能伪造 P0（上限 89）。
- `AttentionFirewall`：专注/安静时段批量非 P0，P0 穿透可配；输出 `digest`，`notification_sent=False`。

## 示例

```python
store.ingest_messages([{"create_time": 1800000000, "session": "wxid_alice",
    "server_id": 1, "content": "hi?"}], self_wxid="wxid_me")
agent = SuperAgent(store, triage=TriageEngine(Tier0Rules(p0_senders=("wxid_alice",))),
                   firewall=AttentionFirewall(AttentionPolicy(focus_mode=True)))
d = agent.process_once(consumer="attention")["digest"]
```

## 接入范围

CLI 复用单条消息的事件生成、Tier 0 和 AttentionFirewall，支持隐私过滤、限流、冷却和重启去重。`triage` 只读取显式输入。`sync --watch --superagent-rules FILE` 可对同步后追加的消息分流，按账户和数据库隔离状态。原型的 EventStore 水位仍会跳过晚到旧消息，调用方需自行处理隐私和账户隔离。`sync --watch` worker 现在可按 `notify` 策略发送带持久化重试的本地桌面通知，并可按 `digest_times` 在本地时间点合并 digest 摘要；模型尚未接入。

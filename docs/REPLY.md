# Auto-reply pipeline

A deterministic, idempotent reply loop layered on the existing read API. It reads
inbound messages, matches configurable rules, durably queues replies, and delivers
them through a pluggable **send transport**. The real Desktop Chat 4.x send primitive plugs
into that transport; until then the default transport is a no-op that keeps replies
`unwired` in the ledger.

The rule loop runs independently of MCP. The CLI and MCP share the same operation ledger.

## Flow

```
HistoryReader / EventJournal  ->  RuleSet.match  ->  OutboundLedger (SQLite)
                                                        |
                                                  ReplyEngine.flush
                                                        |
                                                  SendTransport.send
```

Package: `src/chatvault_mcp/reply/`

| Module | Role |
|---|---|
| `models.py` | `IncomingMessage`, `OutboundRequest`, `SendResult`, `DeliveryState` |
| `ledger.py` | Durable idempotent outbound queue and append-only attempt identities |
| `dispatch.py` | Consumes a durable claim once and saves the result |
| `receipts.py` | Exact request digest, adapter interpretation and public evidence fields |
| `reconcile.py` | Independent local history checks without a transport call |
| `rules.py` | Declarative match + body templating |
| `sources.py` | `ListSource`, `ReaderPollSource` (polls `HistoryReader`) |
| `transport.py` | `NoopTransport` (default), `CommandTransport`, and `HttpSendTransport` |
| `engine.py` | `ReplyEngine`: ingest -> match -> enqueue -> guarded flush with jitter |
| `../send_policy.py` | `SendSafetyPolicy`: allowlist, group block, rate/quota limits, dedupe, quiet hours, breaker, approvals |

## CLI

```
chatvault-mcp reply --rules reply-rules.example.json --once --db-dir <decrypted_dir>
chatvault-mcp reply --rules rules.json --interval 10 --transport-cmd "/path/to/send-helper"
```

- `--once` runs a single poll + ingest + flush and prints a JSON summary.
- Without `--transport-cmd` the transport is `NoopTransport`: replies are queued and
  marked `unwired` (proving the whole pipeline) but not sent.
- The ledger defaults to `<runtime_dir>/reply-queue.sqlite`; override with `--ledger`.
- Sessions come from the rules; a catch-all rule (no `session`) polls recent chats.

## Rules JSON

```json
{
  "rules": [
    {
      "name": "greet",
      "session": "wxid_example",
      "match": "contains",
      "pattern": "hello",
      "body": "Hi {sender}! (auto-reply)",
      "priority": 10
    }
  ]
}
```

Fields: `name`, `body`, `session` (omit for any), `match` (`any`|`contains`|`exact`|`regex`),
`pattern`, `reply_quote`, `allow_group`, `enabled`, `priority`. Highest priority wins;
first match per inbound message. Body placeholders: `{body}`/`{text}`, `{sender}`,
`{sender_wxid}`, `{session}`, `{msg_id}`.

## Operation receipts

Keep the original `idempotency_key` for the entire request. Use `wechat_core_operation_get` to inspect it. Use `wechat_core_reconcile` with `confirm=true` only when local corroboration is wanted. Neither tool calls the send adapter. With `refresh=true` and confirmation enabled, the reader refreshes before checking history.

| Send response | Ledger state | What to do |
| --- | --- | --- |
| `pending` | `sending` | Another worker owns the attempt. Inspect later |
| `awaiting_approval` | `awaiting_approval` | Use the indicated local or bridge approval path once |
| `staged` | `staged` | Inspect the draft. No delivery has been established |
| `submitted` | `submitted` | The adapter accepted work. Inspect by the same key |
| `unknown` | `unknown` | Stop and check independent evidence. Do not resend or use a fresh key |
| `ok` | `sent` | Check `receipt.reason` and `state_confirmed_from_local_proof` to see what is known |
| `failed` | `failed` | Inspect the rejection. Only retry a known failure deliberately |
| `rejected` | `rejected` | The operator or adapter declined, or the original permission was revoked. The same key cannot be used again |

An unexpired lease blocks concurrent calls. On expiry (default 300 seconds) the operation becomes `unknown` and is excluded from flush. Result persistence can also fail. If the disk remains unavailable, a caller can see `unknown` while the last durable row is still `sending`. Reopen the same ledger and inspect it after storage recovers. Never clear a lease or delete the database to force a retry.

A local `operation_id` survives retries. The ten most recent attempts are exposed newest first in `attempt_history`. The caller's key, local operation ID, adapter operation ID and outbound server ID serve different purposes. Confirming a message adds no attempt and leaves the adapter receipt intact. `delivery` remains `unknown` because recipient delivery is outside the evidence available here.

For a plain text confirmation we require a configured account binding, a positive outbound `server_id` from the adapter and a matching message in the permitted conversation. The sender, type and exact text must agree. The timestamp must fall from five seconds before the dispatch reservation to five minutes after it. An unmatched or absent ID never falls back to proof by body. Without an ID we inspect up to 100 newest text records in the time window. `candidate_only`, `ambiguous_text` and `incomplete_window` are informational. A draft, unbound legacy row or explicit failure cannot be confirmed by this text check.

An existing quote intent has its own narrow local proof check. It requires matching `source_server_id` and `reply_to`, a **different** outbound ID in the adapter receipt, and a unique visible record for each ID in the target session. The authored text and the quoted parent's ID, text, author, type and timestamp must agree with the stored records. Group replies also require the correct room and speaking member. Both plain and quoted text checks recognize one exact sender prefix on a group row. A different member prefix cannot match. If the original local row ID was recorded, it must agree too. An unrecognized format, ambiguous ID or incomplete shard inventory cannot establish proof. An exact match reports `matched_quote_reference` and preserves the adapter receipt. This is a check against local history, with coverage limited to the tested text-quote structure.

The [synthetic action workspace](MESSAGE_ACTIONS.md) uses separate operation IDs and stores. The regular MCP quote command remains unavailable. Never replace a requested quote with an unquoted message.

CLI `send` and `send-queue approve` return JSON and exit 2 for an unknown outcome. `submitted` exits 0 and is still unconfirmed. Inspect the JSON even on a zero exit. Linked bridge decisions consume a separate durable claim. A partial decision exits 1 and requires inspection. A remote-only approval has no local claim if the ledger or matching hold does not exist.

## Profile-gated replies

The optional `reply --connection-profile DIR --config FILE` adds restrictions to the existing rule runner. It requires a registered profile matching the explicit configuration's account. A synthetic profile cannot be used with this CLI path. Do not override the source with `--db-dir`. Use a dedicated ledger per profile. The default for this mode is `DIR/reply-queue.sqlite`.

Polling is confined to permitted conversations. Enqueueing requires both read and write access. Each queued intent records a digest of the account, target and profile revision. The worker rechecks access before claiming and immediately before calling the selected adapter. Existing approval, pause, rate and target restrictions still apply. Changing or omitting the profile cannot reactivate an old intent.

- A message that lacks an active read and write grant at ingestion increments `skipped_scope` without creating work. There is no automatic backfill for messages already passed by the polling cursor.
- A confirmed revocation before claim increments `scope_revoked` and records `rejected` with no new attempt. Loss of authorization between claim and dispatch also stops before any adapter call.
- If the profile is missing, unreadable or belongs to another worker, `scope_held` records the skip. The correct owner may still inspect the row. Held work does not consume the current worker's batch limit. The polling CLI reports changes to the held count. Large shared ledgers still incur a scan for skipped rows.
- A worker that encounters a temporary policy read failure or queue pause after claim can defer the original item only before calling the adapter. The closed attempt records `before_dispatch`. The next flush must validate the original grant and obtain a new claim. Expired attempts stay `unknown` and cannot enter this path. An immediate, user-initiated send never becomes an automatic retry.

The Python bridge-decision helper requires the original profile for approval of a profile-bound hold. It rechecks the grant after recording the decision claim. An unrelated or missing profile cannot approve it. Declining a hold remains possible after revocation.

The read-only Companion provides no send transport. These checks add no permissions to the ordinary CLI, SDK, external bridge or native client. A policy change cannot recall work that already crossed the dispatch boundary.

## Migrating an existing ledger

Opening an older file upgrades it in place. Stop other application versions first and preserve a consistent backup. Keep a separate ledger for each account. Never let an older writer reclaim a state it does not understand.

- Inspect `send-queue status --json`, the health tool or `doctor` for `unbound`, `submitted` and `unknown` counts. Unbound is a subset of queued or held work and must not be added to the total.
- Run `chatvault-mcp send-queue list --unbound --json` locally to see keys, targets, operation IDs, state, creation times and attempts without message bodies. Treat even these identifiers as private.
- After independently checking ownership, `chatvault-mcp send-queue bind KEY --account ACCOUNT --target TARGET` binds a single eligible item to the configured account. Supply the exact stored target. Binding removes any prior approval and returns `awaiting_approval`. It performs no adapter call. Review the content separately before deciding.
- A bridge hold, draft, uncertain result or previously attempted work other than explicitly unwired replies is ineligible. Do not assign these to a new actor. Linked bridge decisions must use the original account and endpoint. A late acknowledgement is kept under `receipt.late` without lifting quarantine.

## Adapter contract

Keep outbound adapters disabled until explicitly configured. Test with synthetic fixtures first.

- Use a direct endpoint with a positive timeout. HTTP is limited to loopback. Remote endpoints require HTTPS. Send requests ignore proxy environment variables and refuse redirects. Responses over 1 MiB and truncated responses leave the outcome `unknown`. Keep the same target and `display_name` when retrying a known failure.
- An iLink sender decision requires HTTP 200, `status="ok"` and a matching `sender.sender_id` with `sender.status` set to `approved` or `blocked` as requested. If confirmation is missing, check `chatvault-mcp send-queue ilink-senders` before taking further action.
- HTTP uses the existing bridge or OneBot JSON schema and an opaque `Idempotency-Key` header for cooperating adapters. An adapter may ignore the header. Explicit `submitted`, `unknown`, a bare HTTP 202, invalid JSON, duplicate JSON keys, unrecognized states and response timeouts cannot claim `sent`. A legacy `{"status":"ok","retcode":0}` without a state is labeled `legacy_ok`. A configured bridge may supply `operation_id` and a separate positive outbound `server_id`. Contradictions such as `status=ok` with a nonzero `retcode`, a send acknowledgement for a draft, an approval hold without an ID or an HTTP error after possible dispatch are held as `unknown`.
- Command helpers receive `idempotency_key`, `target`, `body`, `source_msg_id`, `reply_to` and `metadata` on stdin, with optional `operation_id` and `source_server_id`. Emit one JSON object on stdout with an explicit `state` and optional `detail`, `operation_id` and `server_id`. Return an explicit rejection as structured JSON with a zero exit. Any nonzero exit, signal, timeout or missing or malformed acknowledgement is uncertain after launch. Only report `unwired` when no dispatch was possible. A conflicting delivery signal prevents requeueing. The ledger discards free-form helper diagnostics.
- For linked bridge decisions, an HTTP 202 cannot establish a final send or rejection. Check the held operation after a lost response. Never repeat the decision to obtain a receipt.
- Source IDs are distinct from the outbound ID used for proof. The HTTP adapter refuses quote intent by default. The opt-in Python adapter contract requires a verified source ID. Real quote execution is still unavailable through `wechat_core_reply_quote`. Do not treat a payload echo as a native quote.

See [architecture](ARCHITECTURE.md) for persistence and [decisions](DECISIONS.md) for upgrade and rollback limits.

## CGEvent send transport (`wxsend`)

An optional injection-free send helper — maintained in the companion open-source
repository [Popcornnnnnnnn/wechat-send-bridge](https://github.com/Popcornnnnnnnn/wechat-send-bridge) — drives the 4.x desktop chat client UI with synthetic events (open chat by search, verify recipient header with Apple Vision OCR, paste body, click Send).

```
chatvault-mcp reply --rules rules.json \
  --transport-cmd "<SEND_HELPER_DIR>/wxsend json"
```

It reads the standard transport JSON on stdin. For the search step it uses
`display_name` (top-level, or `metadata.display_name`). The pipeline fills that in
automatically: a rule's optional `target_name` wins; otherwise it resolves the session
with `HistoryReader.sender.resolve_display_name` (this returns the localized name, e.g.
`文件传输助手`, so set `target_name` when your desktop chat client UI is in another language);
otherwise it falls back to the raw session id.

Rules example with an explicit display name:

```json
{ "name": "greet", "session": "filehelper", "target_name": "File Transfer",
  "match": "any", "body": "auto-reply: {body}" }
```

Requirements / caveats:

- The helper needs **Accessibility** permission (it posts `CGEvent`).
- It uses window-relative coordinates; retune with `wxsend bounds` + `WS_*` env if the
  window is resized.
- The desktop chat client's login panel is Secure-Input protected, so log in manually; `wxsend` drives
  the logged-in window only.
- **Bridge capability checks**. Setting `send_outbound_mode` to `stage` restricts CLI, MCP and Python sends to drafts. ChatVault checks loopback `GET /status` before a bridge write, including when a configured bridge uses a OneBot-compatible URL. A real send requires `send_mode="send"`. Drafts require `supports_stage=true` and a known mode (`stage` or `send`). An unavailable or incompatible bridge receives no POST. Standalone OneBot sends without a configured bridge mode keep their existing protocol.
- **Draft-only staging (`draft_only=True` / `chatvault-mcp send --stage`):** When pairing with `wechat-send-bridge` (`POST /send`), passing `draft_only=True` in `wechat_core_send_text` or `--stage` in `chatvault-mcp send` pastes the draft into the desktop chat composer without pressing Send, fails closed unless the adapter confirms `state="staged"` (or `draft_only=true` when `state` is omitted), records `state="staged"` in `chatvault-mcp`'s local `OutboundLedger` without consuming local send-rate/daily quotas (note: `wechat-send-bridge`'s own `SendGuard` still tracks staged requests in its guard/dedupe windows), handles bridge HTTP `202` `approval_required` responses with valid IDs as `awaiting_approval` without triggering retries, and blocks reusing the same `idempotency_key` across draft and non-draft sends.

## Safety & Outbound Guardrails

> [!IMPORTANT]
> Outbound guardrails reduce accidental bursts, unwanted recipients, XML/appmsg leaks, and retry storms, but **no client-side guardrail can guarantee zero platform enforcement or zero account risk**. Keep outbound disabled unless needed, start with `filehelper` only, and use conservative limits.

By default (`SendSafetyPolicy`), both `chatvault-mcp send` / `wechat_core_send_text` and `chatvault-mcp reply` enforce atomic SQLite-backed guardrails (`BEGIN IMMEDIATE`) before claiming any outbound message:

- **Allowlist-first (`require_allowlist=True`)**: Only `filehelper` and explicitly listed `CHATVAULT_SEND_ALLOWED_TARGETS` are permitted unless you opt out (`CHATVAULT_SEND_REQUIRE_ALLOWLIST=0`). `CHATVAULT_SEND_BLOCKED_TARGETS` always wins (including against `filehelper`).
- **Group chats disabled by default (`allow_groups=False`)**: `*@chatroom` and `*@im.chatroom` targets are blocked unless `CHATVAULT_SEND_ALLOW_GROUPS=1` is set.
- **Content checks**: Plain text is capped at `max_body_length=500` (`CHATVAULT_SEND_MAX_BODY_LENGTH`), and XML / `appmsg` / `sysmsg` envelopes are blocked (`CHATVAULT_SEND_BLOCK_XML=1`).
- **Rate limits & sliding-window quotas**:
  - Minimum `10s` per target (`CHATVAULT_SEND_MIN_TARGET_INTERVAL`) and `3s` global spacing (`CHATVAULT_SEND_MIN_GLOBAL_INTERVAL`)
  - `3/min` (`CHATVAULT_SEND_MAX_PER_MINUTE`), `25/hour` (`CHATVAULT_SEND_MAX_PER_HOUR`), `120/day` since local midnight (`CHATVAULT_SEND_MAX_PER_DAY`)
  - Normalized duplicate/broadcast dedupe within `300s` (`CHATVAULT_SEND_DEDUPE_WINDOW_SECONDS`, max `2` other distinct targets via `CHATVAULT_SEND_MAX_IDENTICAL_TARGETS`)
- **Quiet hours & jitter**: Optional `CHATVAULT_SEND_QUIET_HOURS="HH:MM-HH:MM"` (supports overnight spans such as `"23:30-07:30"`, with `filehelper` exempt when `CHATVAULT_SEND_QUIET_HOURS_EXEMPT_SELF=1`). `ReplyEngine` also applies bounded human-like spacing (`CHATVAULT_REPLY_JITTER_MIN_SECONDS=2.0` to `CHATVAULT_REPLY_JITTER_MAX_SECONDS=6.0`) between deliveries and defers remaining `pending` rows cleanly without failing them if a rate/quota/quiet-hours/pause gate hits. Distinct queued work blocked by a temporary duplicate window is deferred. The original held operation is never requeued.
- **Circuit breaker**: `2` consecutive failed or uncertain outcomes (`CHATVAULT_SEND_CIRCUIT_BREAKER_THRESHOLD=2`) automatically pause the queue (`paused=1`, `paused_reason="circuit_breaker: ..."`). Inspect and clear with `chatvault-mcp send-queue resume` or `wechat_core_queue_control(paused=False)`.
- **Optional human approval queue (`CHATVAULT_SEND_APPROVAL_MODE`) & bridge control**: `"off"` (default), `"non_allowlist"`, or `"all"`. Note: for **macOS Desktop Chat 4.2+** (`NSWindowSharingNone`), prefer `BRIDGE_TRANSPORT=ilink` (`chatvault-mcp setup --outbound --outbound-mode ilink`) instead of GUI `wxsend`. Local and loopback bridge approvals/iLink senders are managed via CLI:
  ```bash
  chatvault-mcp send-queue status
  chatvault-mcp send-queue list
  chatvault-mcp send-queue approve <idempotency_key>
  chatvault-mcp send-queue reject <idempotency_key> --reason "..."
  chatvault-mcp send-queue pause --reason "maintenance"
  chatvault-mcp send-queue resume

  # Loopback bridge & official iLink Bot approval UX:
  chatvault-mcp send-queue bridge-status
  chatvault-mcp send-queue bridge-approvals
  chatvault-mcp send-queue bridge-approve <approval_id>   # reconciles local OutboundLedger too
  chatvault-mcp send-queue bridge-reject <approval_id> --reason "..."
  chatvault-mcp send-queue ilink-senders --status pending
  chatvault-mcp send-queue ilink-approve <sender_id> --name "Display Name"
  chatvault-mcp send-queue ilink-reject <sender_id>
  chatvault-mcp send-queue review                         # interactive loop across all pending queues
  ```
- Rules in `ReplyEngine` remain deterministic — no LLM, no unbounded chatter, and replies are deduped by `reply:<session>:<msg_id>`.

# Capability architecture

The local core owns the operation record. A transport can report what it accepted. A history reader can corroborate a local message. Neither can infer that the recipient saw it. Keep these claims separate across CLI, MCP, rules and the future desktop UI.

## Component boundaries

```text
CLI  /  MCP stdio and SSE  /  local rules           REST reads
          |                                              |
          +------ local policy and read scope -----------+
          |                                              |
    operation ledger                               history and media
          |                                              |
    single-use claim ----> selected adapter        local corroboration
          |                      |                       |
          +-- attempt receipt <--+-----------------------+
```

- **Python core, current.** [Reader](../src/wechat_mcp/db/reader.py) supplies the selected snapshot. [Media](../src/wechat_mcp/db/media.py) exposes local resources. [Privacy](../src/wechat_mcp/privacy_scope.py) constrains reads. No desktop adapter is required to query existing local data.
- **Operations, current.** [Send policy](../src/wechat_mcp/send_policy.py) checks the action. The [ledger](../src/wechat_mcp/reply/ledger.py) owns claims, quotas and evidence. [Dispatch](../src/wechat_mcp/reply/dispatch.py) is shared by single sends and automatic replies. [Transport](../src/wechat_mcp/reply/transport.py) interprets the adapter envelope through [receipt rules](../src/wechat_mcp/reply/receipts.py). [Reconciliation](../src/wechat_mcp/reply/reconcile.py) never dispatches.
- **Swift companion, proposed P2.** A separate user-controlled app would expose only capabilities verified for a supported build. Keep its lifecycle independent of the client and read service. No installed plugin, daemon or client change is a P1 prerequisite.
- **Streamable HTTP, proposed P2.** Put a versioned MCP transport ahead of the same application methods. Retain stdio and SSE clients. Keep the REST read surface separate. Validate origin, authentication and session ownership before accepting requests.

## Current operation model

An operation represents one intent. An attempt represents one durable authorization to cross the adapter boundary. A reference to an incoming message and an identifier for the resulting outgoing message have different meanings.

| Field | Owner | Meaning |
| --- | --- | --- |
| `idempotency_key` | Caller | Stable public lookup key within a ledger. The MCP caller must supply one |
| `operation_id` | Core | Random stable identity assigned when first recorded. Also supplied as an HTTP idempotency header |
| `request_hash` | Core | Exact digest of version, configured account scope, target, text, draft mode and reference fields. Separate normalized body hash serves rate policy |
| `account_scope` | Core | Digest of configured actor, or empty if unknown. This is an isolation check, never a login credential |
| `source_msg_id`, `source_server_id`, `reply_to` | Inbound reader and rule | Source row identity, optional source server identity and requested quote. A local number cannot establish a native quote |
| `attempt_id` | Ledger | Unique claim. Each recorded dispatch can consume it once |
| `dispatch_at`, `lease_until` | Ledger | Dispatch reservation time and expiry. An active claim blocks a concurrent worker |
| `receipt` | Core | Bounded adapter state, phase, reason and optional external IDs. The outbound `server_id` is distinct from an adapter operation ID |
| `confirmed_at`, `proof_server_id` | Core | Timestamp and exact local evidence. Only one operation per account and target may claim that outbound ID |

The existing SQLite ledger remains the data store. Additive columns and indexes are installed in one write transaction. Older rows keep their keys, bodies, timestamps and states, except expired sends that need quarantine. They receive a stable operation ID. Missing historical attempts, account bindings and proofs are never invented. Keep an unbound legacy ledger separate from new account-specific work. [Explicit binding](REPLY.md#migrating-an-existing-ledger) requires a matching selected profile and destination and leaves the operation subject to fresh approval.

### Transaction sequence

1. Normalize and validate input. Keep an unconfigured or demo send disabled. Check an existing key before a new send. A change to the request conflicts with the existing operation.
2. Within `BEGIN IMMEDIATE`, inspect approval, pause, target, content, timing, quota and deduplication policy. A local approval hold does not invoke the adapter.
3. Reserve the operation as `sending` and add the attempt in one commit. Immediately before the transport call, consume the matching attempt for the exact request. No network or helper work runs inside SQLite transactions.
4. Record the result and update attempts and queue counters atomically. If the final commit fails, try only to record uncertainty. If storage remains unavailable, report the gap. The original claim still prevents another dispatch and will expire to `unknown`.
5. Inspect by key. Reconciliation can bind explicit, matched local proof without adding a send attempt. The original adapter state remains available in the receipt.

A linked bridge decision needs its own claim before submission. New holds bind the account and a digest of the bridge endpoint. Older holds with no recorded endpoint cannot be checked against a historical URL. A timeout or malformed reply cannot reopen that approval. A bridge-only decision without a matching local record has no local replay protection. The CLI still supports this explicit external workflow and must not retry it automatically.

### Transitions and invariants

| State | Evidence | Permitted next action |
| --- | --- | --- |
| `pending`, `unwired` | Local work only | Apply policy and claim one eligible item |
| `awaiting_approval` | Local gate or bridge hold | Only the corresponding decision path can release it |
| `sending` | Durable reservation | Consume once, record outcome, or expire to `unknown` |
| `staged` | Draft confirmation | No delivery claim or automatic promotion |
| `submitted` | Adapter accepted work | Hold for evidence. Never reclaim on a timer |
| `unknown` | Possible side effect, lack of reliable evidence | Hold for evidence. Never automatically retry |
| `sent` | Legacy success, explicit adapter acknowledgement or corroborated local message | Read evidence independently. Keep the adapter acknowledgement distinct from local proof |
| `failed` | Explicit rejection or known failure | A fresh, deliberate request with the same identity must pass the guards again |
| `rejected` | Operator or adapter explicitly declined | Stop. Preserve the rejection |

Only queued work is eligible for automatic flush. Count potentially effective sends against quota and duplicate protection even while the outcome is uncertain. Keep drafts outside completed send counts. An uncertain write, no receipt, no history and a failed search are all insufficient grounds for another dispatch. A late reply is associated with the expired attempt as secondary evidence. The quarantine remains in place unless separate proof succeeds. The model does not provide distributed exactly-once delivery.

### Evidence and privacy

The local ledger already contains plaintext targets and message bodies. Protect its directory and database. Keep payloads out of attempt history and MCP receipt projections. Match only the active configured actor and permitted session. A successful local observation requires an exact positive outbound server ID, matching sender, target, text, message type and a plausible timestamp. Text-only matches can be useful to an operator, including multiple matches, without proving identity. The current text check cannot independently verify quoted content. No operation exposes recipient read status.

## Proposed companion contract

| Exchange | Request and expected outcome |
| --- | --- |
| Negotiate | Version, supported operations, platform, build and limits. Disable unknown or mismatched versions |
| Discover | List opt-in instances with opaque handles, actor identity, login generation, readiness and last observation time. Never transfer account credentials |
| Resolve | Bind one actor, instance, generation, conversation and optional message reference. Return none or ambiguous explicitly |
| Authorize | Bind the approved action, preview digest, time limit, destination and attachment identity. Re-evaluate on account change or revocation |
| Execute | Carry operation ID, attempt ID and the resolved reference. Reject changed identity or content before side effects |
| Observe | Return structured evidence, job progress and cancellation status. A cancellation after dispatch still requires reconciliation |

Prefer a same-user authenticated local channel, explicit capability grants and bounded messages. Keep adapter credentials out of arguments, logs and receipts. Put media under a private job directory and pass handles with provenance and expiry. On restart, invalidate live handles and reconcile durable records without recreating effects. A failed handshake, stale scope or absent readback should degrade only the affected capability.

Each new action needs its own postcondition. For example, a note edit must preserve attachment identity and a group change needs a member-level readback. A generic accepted response cannot satisfy either.

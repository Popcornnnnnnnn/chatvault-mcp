# Capability architecture

The local core owns the operation record. A transport can report what it accepted. A history reader can corroborate a local message. Neither can infer that the recipient saw it. Keep these claims separate across CLI, MCP, rules and the independent desktop UI.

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
- **Swift Companion, P2.** An optional [native process](../companion/Sources/WeChatCompanion/main.swift) reads explicitly published observations for one account. The [connection manager](../src/wechat_mcp/companion/manager.py) validates the current policy and selects an exact instance. There is no connection to a live WeChat client.
- **Streamable HTTP, P2.** The [HTTP adapter](../src/wechat_mcp/mcp/http.py) wraps FastMCP with a strict loopback address, exact Host and Origin checks, a private token and per-principal session ownership. It serves a scoped profile or a limited synthetic demo. The standard stdio and legacy SSE registries remain separate.

## Connection lifecycle

The owner chooses a [private profile](COMPANION.md). The server pins the directory identity, account digest, source kind and expected publisher build. Only the local owner CLI can change grants or replace the HTTP token. The scoped server starts with an allowlist of nine tools. Two optional read methods add session summaries and counts. It reuses account-bound reader methods without exposing the standard registry's global queries, prompts, aliases or write tools.

1. **Connect.** Python starts the explicitly selected owner-controlled executable with inherited pipes and an open profile directory descriptor. The helper opens only `instances.json` relative to that descriptor. It has no socket or user account discovery. The request limit is 4 KiB and the response limit is 512 KiB.
2. **Negotiate.** `hello` carries supported protocol versions, an account digest and a single-use request ID. The reply identifies protocol 1, macOS, discovery and event capabilities, a response bound and a process nonce. The parent validates these before requesting inventory. Every subsequent request checks its own ID and the same nonce. Failure closes the child. The next eligible read can renegotiate after a short delay.
3. **Discover.** Each profile has one manager. The child filters observations to the negotiated account. Python independently checks schema, account, expected build, freshness, login generation, enabled state and grants. A cached inventory may be shared for one second while the child runs and the file identity, size, timestamps, permissions and owner stay unchanged. Policy and freshness are checked on every observation.
4. **Resolve.** Require an exact conversation, the requested permission and one eligible instance. A local pin or an explicit selection may remove ambiguity. An HMAC handle includes the process lifetime, grant revision, account, instance, login generation, conversation and capability. New process, new login or changed authorization invalidates the handle.
5. **Observe.** Notifications carry only a URI. The durable cursor scopes a sequence to the account, policy revision, instance, generation and conversation. It survives a process restart within that scope. Each session owns its subscription task and checks its resources against one inventory per poll. After waiting on a slow receiver, the task refreshes the remaining heads individually. Temporary pipe loss suppresses hints until safe recovery. An authorization change or new login ends the old subscription. Cursor gaps require explicit recovery.
6. **Degrade.** Snapshot reads require their own matching account binding, granted conversation and current policy before and after the read. They remain available during a helper outage. A profile failure, disabled account or missing permission cannot enable a broader registry. Shutdown closes only this process's reader and child.

Local publisher observations are trusted input for discovery. A real login, client readiness and an externally observable effect remain separate evidence requirements. Version matching is a necessary check for a registration. It cannot validate desktop support.

## Current operation model

An operation represents one intent. An attempt represents one durable authorization to cross the adapter boundary. A reference to an incoming message and an identifier for the resulting outgoing message have different meanings.

| Field | Owner | Meaning |
| --- | --- | --- |
| `idempotency_key` | Caller | Stable public lookup key within a ledger. The MCP caller must supply one |
| `operation_id` | Core | Random stable identity assigned when first recorded. Also supplied as an HTTP idempotency header |
| `request_hash` | Core | Exact digest of version, configured account scope, target, text, draft mode, reference fields and any connection stamp. A separate normalized body hash serves rate policy |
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
| `sending` | Durable reservation | Consume once, record outcome, or expire to `unknown`. Only a worker stopped before calling the adapter may defer a still-valid queue claim |
| `staged` | Draft confirmation | No delivery claim or automatic promotion |
| `submitted` | Adapter accepted work | Hold for evidence. Never reclaim on a timer |
| `unknown` | Possible side effect, lack of reliable evidence | Hold for evidence. Never automatically retry |
| `sent` | Legacy success, explicit adapter acknowledgement or corroborated local message | Read evidence independently. Keep the adapter acknowledgement distinct from local proof |
| `failed` | Explicit rejection or known failure | A fresh, deliberate request with the same identity must pass the guards again |
| `rejected` | Operator or adapter declined, or the original grant was revoked | Stop. Preserve the rejection |

Only queued work is eligible for automatic flush. Count potentially effective sends against quota and duplicate protection even while the outcome is uncertain. Keep drafts outside completed send counts. An uncertain write, no receipt, no history and a failed search are all insufficient grounds for another dispatch. A late reply is associated with the expired attempt as secondary evidence. The quarantine remains in place unless separate proof succeeds. The model does not provide distributed exactly-once delivery.

### Evidence and privacy

The local ledger already contains plaintext targets and message bodies. Protect its directory and database. Keep payloads out of attempt history and MCP receipt projections. Match only the active configured actor and permitted session. A successful local observation requires an exact positive outbound server ID, matching sender, target, text, message type and a plausible timestamp. Text-only matches can be useful to an operator, including multiple matches, without proving identity. A separate [text-quote check](REPLY.md#operation-receipts) additionally resolves the parent record and validates the quote structure. No operation exposes recipient read status.

## Targeted reads and synthetic actions

The [query engine](../src/wechat_mcp/db/reader.py) orders by creation time, sort sequence, local ID, server ID and shard tag. Context boundaries compare the complete tuple. Search merges the sorted shard streams before applying its scan limit. Sender lookups use file numbers, even if the first file is missing or numbering is sparse. Filtered counts group by shard and local sender ID before applying privacy rules, with no body decoding or offset loop. An exact parent lookup refuses conflicting records and known shard gaps. Scoped reads retain a decimal string form of the server ID so JSON clients can select the intended row without integer rounding.

The [action sandbox](MESSAGE_ACTIONS.md) uses an additional, explicitly enabled stdio tool set. It accepts one typed intent at a time. Only a freshly initialized synthetic workspace can supply both stores. The executable still understands discovery only. There is no operation that promotes a synthetic record into the real queue.

1. **Preview.** Bind the request to the owner, profile, instance, generation, exact conversation, authorization revision and applicable source, roster, read head or file. Keep the request hash distinct from the expected result hash. Reserve a caller key and return a confirmation of that specific preview.
2. **Claim.** Use a private [operation store](../src/wechat_mcp/messaging/ledger.py) and a single SQLite write transaction. An existing attempt cannot be claimed again. A preview lasts five minutes. Lease expiry or a backwards clock quarantines an active claim.
3. **Revalidate.** Reopen the local inputs. Check author, exact membership and file identity where applicable. Do not select a different actor, chat, parent or lookalike attachment. Recheck scope before the private fixture transaction commits. An explicit rollback closes the operation as rejected.
4. **Observe.** A separate [fixture store](../src/wechat_mcp/messaging/fixture.py) contains the modeled messages, drafts, read markers, recalls and favorites. Reopen it, recompute attachment digests and compare the persisted fields with the expected result. Only matching evidence establishes `simulated` or `staged`. No result establishes a native effect.
5. **Recover.** If receipt storage fails after fixture commit, the original reservation survives. On expiry it becomes `unknown`. Reconciliation reads the original operation's effect without calling the action again. The receipt retains the initial uncertainty and the latest readback result and time. Read permission can record this evidence but cannot apply an action. Revoked access withholds results until the owner permits access again.

Each profile uses one private directory. Both databases carry a scope and role binding. Protect the synthetic fixture database as it contains the exercise inputs. The separate receipt store omits raw bodies, filenames, lookup keys and attachments.

## Private media jobs

[Media jobs](MEDIA_JOBS.md) use the same profile, instance, generation, conversation and snapshot checks as targeted reads. The login is selected explicitly. Read and media grants are both required. Global search intersects the selected login's rooms with the profile and applies privacy to records before matching text. A favorite with no attributable permitted origin is omitted. The plain history and compatibility catalogs stay separate.

- [Source views](../src/wechat_mcp/media_jobs/source.py) filter authors and quoted material. A keyset cursor uses creation time, sort sequence, local ID, server ID and shard. Ambiguous page boundaries stop an export. Names from untrusted data never select an output path.
- [The job store](../src/wechat_mcp/media_jobs/store.py) uses private SQLite transactions. A worker computes one batch outside the transaction, compares its step and scope with the durable row and checks the deadline again at publication. Concurrent readers can compute the same batch. Only the current position can commit. No native effects can occur in this worker.
- [The synthetic publisher](../src/wechat_mcp/media_jobs/publisher.py) requires an exact source, size, digest and variant. Single-use owner approvals and rule versions are separate. A successful cache entry points at the verified job output. The cache key includes the target and, for notes, the revision and index. Each automatic job competes for the rule budget inside the commit. Eligibility is rechecked after a pause.
- [Job commands](../src/wechat_mcp/media_jobs/service.py) release bytes only for published jobs. Completed and partial receipts distinguish successful artifacts from item failures. Cancellation, timeout and job-level failure discard staged data. Only a local owner save can materialize a directory. No standard send ledger, action receipt or native operation accepts a media job ID.

The worker has no permanent process. Restart resumes by key or job ID after a fresh route check. A disconnected helper can degrade to counts and cancellation only. The profile must still match a fresh local registration, login, grants and bound snapshot. This path cannot mint a route or fetch artifacts. Owner saves stage only the known filenames under a directory with a recorded device and inode. Retrying a copy refuses substituted directories and publishes only after a complete scope and byte check. The current design allows local batch recomputation because all writes are transactional and private. Any future client transfer needs its own dispatch fencing, independently observed destination bytes and an explicit uncertainty policy.

## Social workspace

[Access](../src/wechat_mcp/social/scope.py) reuses the selected login and snapshot lock. The allowed set starts with the intersection of the account’s registered conversations and local policy. The reader removes excluded and ambiguous identities before matching, counting and expanding nested references. Group aliases get an additional check. [Local projections](../src/wechat_mcp/social/local.py) read directory metadata and only the collection requested. A read cannot initialize a synthetic database.

The [shared catalog](../src/wechat_mcp/social/api.py) binds individual method signatures to the CLI and optional stdio server. The picker and local ZIP destination remain CLI-only. Read-only registered profiles have no action methods. Only a newly initialized social demo can also bind [Actions](../src/wechat_mcp/social/actions.py). Message actions, media jobs, social receipts and deliverable operations have separate storage and IDs. A simulated post is visible in the private social view only.

1. **Review.** Build a [plan](../src/wechat_mcp/social/plan.py) from the current fixture, original login, full request and expected change. Include the resolved audience, roles, current contact or note, selected files and message references as applicable. Bind a confirmation to this review for 120 seconds.
2. **Reserve.** Under the profile store lock, check the fingerprint, approval and scope, then persist one reservation in `unknown`. A different key cannot reserve a second uncertain friend request to the same person.
3. **Apply.** Only the reservation holder can rebuild and compare the plan. Update the fixture and evidence references together in one SQLite transaction. Every changed fixture advances its revision. Recheck permission inputs and expiry before commit. A wholly skipped batch records outcomes without advancing the fixture.
4. **Read back.** Reopen the records, independently check affected objects, slots, message and history evidence, and compare the resulting digest. An unconfirmed record has no successful item claims. An explicit reconciliation never invokes the mutation path. [D18](DECISIONS.md#d18--resolve-only-provable-local-rollbacks) specifies the sole rollback proof.

[The archive builder](../src/wechat_mcp/social/archive.py) validates a local ZIP against an ordered manifest. A random handle is valid for one server and one current scope, with a monotonic expiry. A new archive replaces it. The owner can also save a fresh ZIP under a private generated name. No filesystem destination, arbitrary input path, URL, native action or network adapter is available through the social tool registry.

## Contract evolution beyond read-only discovery

| Exchange | Request and expected outcome |
| --- | --- |
| Negotiate | Extend the existing version and capability negotiation for independently verified client builds |
| Discover | Require live evidence for each opt-in instance, actor, login generation and observation. Never transfer account credentials |
| Resolve | Extend the exact conversation binding with a verified source message reference. Report missing or ambiguous matches |
| Authorize | Bind the approved action, preview digest, time limit, destination and attachment identity. Re-evaluate on account change or revocation |
| Execute | Carry operation ID, attempt ID and the resolved reference. Reject changed identity or content before side effects |
| Observe | Return structured evidence, job progress and cancellation status. A cancellation after dispatch still requires reconciliation |

Prefer a same-user authenticated local channel, explicit capability grants and bounded messages. Keep adapter credentials out of arguments, logs and receipts. Put media under a private job directory and pass handles with provenance and expiry. On restart, invalidate live handles and reconcile durable records without recreating effects. A failed handshake, stale scope or absent readback should degrade only the affected capability.

Each new action needs its own postcondition. For example, a note edit must preserve attachment identity and a group change needs a member-level readback. A generic accepted response cannot satisfy either.

## Desktop workspace

The optional [SwiftUI application](../desktop/Sources/WeChatDesk/Application.swift) uses a private stdin/stdout exchange with the [owner CLI](../src/wechat_mcp/desk/window.py). Its parent owns the profiles and chooses both executables explicitly. Each request identifies an opaque profile selection. The parent supplies the bound login and rejects an additional login in the arguments. A window stamp identifies the current grant, actor, snapshot and settings revision. It is checked inside the same transaction as the requested operation. A second in-memory selection ID on the UI side drops replies that outlive a lock or selection change. Only the [eight read methods](../src/wechat_mcp/desk/api.py) enter the optional stdio catalog.

[Store](../src/wechat_mcp/desk/store.py) checks the original database identity, policy, event permissions and published generation on each access. A write takes an immediate SQLite transaction under the private file lock. Grants separate visibility. Login-bound salted identifiers preserve duplicate suppression across grant changes. Settings and retention start disabled on a registered profile. A registered observation can update only local records. The private synthetic effect table is available only to demos.

[Review](../src/wechat_mcp/desk/owner.py) binds the exact typed intent to its revision, selected identities, roster and asset evidence, affected pending operations and deletion set. The database keeps digests for the plan, intent and single-use approval value. [Intake](../src/wechat_mcp/desk/activity.py) records an event and commits the winning decision, cursor, schedule and optional synthetic parts together. Sources, alerts and payment evidence share this transaction boundary. Removing an archived item also removes dependent content, retaining consumed keys.

[Rehearsals](../src/wechat_mcp/desk/operations.py) reserve the next ordinal and mark it uncertain before any effect. A separate transaction checks grants and records one local effect under the matching attempt. Readback reconstructs the expected evidence from the destination, part, stored payload and bytes. Only a match permits progress. Receipt reads do not start work. These operations have no route into the outbound ledger, command helper or HTTP transport.

The [window guide](DESKTOP.md) describes the independent native views, manual browser handoff and fixture player. No timer runs rules. A periodic access check only protects the active view.

## Project maintenance and build evidence

[Owner controls](../src/wechat_mcp/maintenance/window.py) run in the Python parent. The application child receives descriptive capabilities on its existing pipe. The parent enforces policy again on every request. Startup reads the package metadata, tests an in-memory index and checks the selected workspace's owner row, current policy and helper registration. The [CLI](MAINTENANCE.md) can also check both executable build reports. A version match never grants a capability.

[Release comparison](../src/wechat_mcp/maintenance/releases.py) has three sources. A cache read or supplied JSON needs no network. An explicitly permitted request uses a fixed project endpoint. Only a successful request can persist a new checked timestamp. The [cleanup path](../src/wechat_mcp/maintenance/cache.py) limits the review to known generated files. Its approval digest binds the kind, sizes, content, filesystem identities, time window and caller scope. It does not rely on a cache directory being empty or disposable.

[Build verification](../tools/offline_kit.py) uses a separate temporary home and an environment populated from the locked dependencies. A [wheel probe](../tools/kit_runtime.py) checks operation evidence, two local registrations, simultaneous SDK sessions and the offscreen desktop. The [file checker](../tools/kit_contents.py) reads back the four artifacts against the independently retained report digest. It runs no program in a supplied kit. The report has no code path to change runtime permissions, enable live work or authorize a release.

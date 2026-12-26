# Engineering decisions

## D01 — Independent components

Keep the read stack useful without a GUI. An optional macOS companion can supply supported client interactions after version-specific evaluation. A single in-client implementation would couple offline search, history and exports to client upgrades. Revisit the adapter choice if a supported interface provides stable object identifiers and independently observable outcomes.

## D02 — Durable intent and single-use dispatch

Use SQLite WAL with `synchronous=FULL` for the outbound ledger. Reserve under [BEGIN IMMEDIATE](https://www.sqlite.org/lang_transaction.html) before the external call. The [SQLite synchronous settings](https://www.sqlite.org/pragma.html#pragma_synchronous) describe the durability and latency trade-off. Extra local commits are acceptable for bounded outbound work. Write latency, lock contention and recovery after process termination are separate from protection against physical storage failure.

Keep existing operation keys indefinitely under the current ledger retention policy. Expiring deduplication keys solely to match a reference product could permit old work to run again. Revisit only with explicit retention, tombstone and restore semantics. Rolling back an application version against a ledger containing new states is unsafe. Stop dispatch first, preserve a consistent backup and resolve held operations before any downgrade. Never restore a stale database and resume sending automatically.

## D03 — Preserve the v1 response while exposing evidence

Retain the caller's key, tool names, argument shapes, legacy `status=ok` send responses and `sent` ledger label. Distinguish an adapter assertion from corroboration using the receipt and confirmation flag. Expose `submitted` and `unknown` separately. Keep authorized and dispatching as transactional checks and timestamps, and local confirmation as evidence. This avoids making old clients treat every phase as a new terminal status.

## D04 — Favor omission over duplicate effects

A crash can occur between recording intent and making a call, or between an effect and recording its result. Recovery cannot always tell these apart. Hold the record in `unknown` after lease expiry even if this delays a message that was never submitted. An initial connection refusal or explicit rejection is different. A transport error following a possible dispatch, including an HTTP error or nonzero helper exit, is held. A user can retry a known failure after policy checks. Never generate a new key to clear an uncertain result.

## D05 — Correlate, then confirm

A matching message body can appear twice or come from a manual send. Require an outbound server ID supplied by the adapter and independently visible in the correct local history. Do not trust an inbound parent ID, opaque adapter ID, generic message ID, stale entry or a previous `sent` flag. This leaves more unconfirmed operations on legacy adapters and avoids false proof.

## D06 — Account and reference boundaries

A configured identity is the strongest scope the local core can assert today. Bind it to requests and fail closed across account changes. A future companion must additionally prove the live instance and login generation. The local HTTP quote contract is opt-in for adapter tests only. The profile can select among registered instances. Native quoting, remote downloads and desktop launch control remain unavailable.

## D07 — Keep account discovery separate from client access

Use a small Swift executable launched over private inherited pipes, plus a Python manager with one profile per process. The helper consumes a bounded local registration. This makes the connection lifecycle independently testable, including logout and a changed login generation, without a client modification or a running account. A publisher can still be wrong. Require independent evidence for any future client action. Treat a publishable build label and an observed login as claims by the publisher.

## D08 — Separate authorization, routing and cursor lifetimes

Require an exact account digest, private owner-controlled profile, revision and conversation allowlist. Scope the optional MCP server to nine methods and a single event resource template. A query must pass both the profile's grant and the existing reader's restrictions. A native route needs a fresh matching instance as well.

A handle expires on process replacement. A processing cursor may survive replacement within the same account, policy revision, login generation, conversation and instance. Returning to the wrong scope produces an explicit gap. Treat notification hints as disposable. On transient interruption, retry only observation. Drop the subscription on loss of permission or identity.

## D09 — Recheck an existing reply adapter at the boundary

Rule matching alone cannot authorize dispatch. Both read and write grants are required to enqueue a profile-bound intent. Include the profile and revision stamp in its request digest while preserving the original digest for ordinary work. An unavailable profile holds the item. A known revocation records a rejection. Traverse the initial queue in stable pages so older held items cannot exhaust the delivery budget. Recheck after the durable claim and before calling the adapter. Once the adapter has been called, the P1 uncertainty rules apply.

## D10 — Authenticate the local HTTP transport separately

Use the [Streamable HTTP specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) and the [request cancellation protocol](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation). Require the session-owner support in the project's locked Python MCP SDK. Authenticate GET, POST and DELETE with a dedicated owner-only credential. Strip the incoming Authorization header from the application context. Bind the SDK principal to the current credential. A rotation requires reinitialization and closes idle streams. Drain the matching GET before the SDK tears down its session.

Loopback remains a deployment constraint. Do not run these endpoints on a public interface. A local token can authorize every permitted read for its profile. Clients with a shared token act as one owner. Rotation retires the old SDK session lifespans, including sessions without an active GET. Otherwise a full set of idle sessions could block the owner for five minutes after rotation. Keep credentials separate from the REST API and never place them in client configuration examples. Deprecated legacy SSE also binds to loopback and requires Bearer auth by default (unless explicitly started with `--insecure-no-auth`).

## D11 — Keep rehearsals separate from deliverable work

The action sandbox uses a dedicated pair of private stores. Sharing a deliverable table with the real queue would make a future worker capable of mistaking an exercise for authorized work. The simulator has no sender, bridge URL or external transport. It models the same one-claim and uncertainty rules, while preserving separate outcome labels and IDs. An accepted preview cannot authorize any action outside that synthetic workspace.

## D12 — Require two records for a text quote

A matching reply body does not identify its parent. Require both a unique outgoing record and a unique source record, with exact reference fields and sender checks. Preserve unsupported formats as unconfirmed. A malformed or skipped shard weakens the evidence and must block exact lookup. Retain numeric IDs for existing readers and expose decimal strings for exact selection in scoped JSON clients.

## D13 — Keep multi-account routing independent of application launch

Two independent registrations may share contact IDs and message bodies. The owner selects one instance and login generation within one profile. A second MCP process can use another profile or contend for the same operation without launching a desktop client. Forced extra client launches remain outside the plan. See [the phase map](ROADMAP.md#multiple-accounts-and-client-launches).

## D14 — Commit one local media batch at a time

Keep a position, item metadata and private staged bytes in one durable store. A worker reads a bounded page outside the write transaction. It must still own the current step and have matching scope and source metadata when publishing. A late worker can repeat a local read but cannot publish over cancellation. A scheduled daemon would add lifetime, login and startup behavior that this worker does not require. Revisit worker scheduling if there is an approved long-lived event source.

## D15 — Separate a local media result from an acquisition

An existing cache entry, a verified fixture copy and a client-confirmed remote transfer have different evidence. Bind owner approval to the complete missing-item request and consume it in the same transaction that creates the job. Evaluate type limits independently for note media. Restrict the publisher to synthetic profiles and keep real adapters disabled. Only a supported native transfer with its own permission and independently verifiable postcondition can change this decision.

## D16 — Keep export destinations under local owner control

Use generated names, per-block checksums and a full digest for each published file. Return bounded ranges to the authorized profile. The owner can separately save a checked directory without overwriting prior exports. Conversation and sender exclusions run before matching and rendering. Raw attachments can contain private information. Revocation cannot erase copies the owner already saved.

## D17 — Separate social projections from synthetic changes

Use the same profile and login selection for read-only snapshots, the picker and the demo. A synthetic-only registry, an explicit simulation flag, the current write grant and a matching confirmation are all required to apply a change. Keep the original snapshots and the outbound ledger untouched. Store materialized changes under the demo and reload those objects before accepting a result. The archive handle is short-lived and local to one server. Keep filesystem selection in the owner CLI.

## D18 — Resolve only provable local rollbacks

The social fixture and operation outcome commit together. A worker must reserve before that commit. If the worker disappears, the key stays consumed. After expiry, explicit reconciliation may prove that nothing committed by checking the exact pre-commit fixture revision and content digest and the absence of any outcome. Mark the reservation rejected under the same SQLite writer lock so a delayed worker cannot act. One exception handles an unrelated edit during an interrupted friendship request. Each changing commit records the before and after fixture digests including revisions. Follow the unique sequence of verified changes under the same scope, excluding any request for this person. Only a continuous sequence from the reserved digest to the current one proves that all intervening changes belong to other operations. Missing or unverified steps leave the reservation uncertain. A worker that encounters a known rejection during its own transaction has a separate direct rollback path. A committed operation can be confirmed only by reading back its effect. Never transfer this inference to the outbound ledger or any remote action.

## D19 — Resolve complete audiences before approval

Expand explicit people and labels to one visible set of eligible friends. A missing permission, hidden label member, changed roster or out-of-set mention blocks the change. Keep each affected identity, the destination and the retention choice in the approval. A pending invitation records a request only. Batches retain individual results, including skipped members. Profile display text never acts as an identifier.

## D20 — Keep desktop ownership out of the MCP read registry

The owner chooses a private workspace and trusted executables. Only eight read methods are registered over stdio. Settings, unmasked amounts, observations and rehearsals remain local. A selected window checks its snapshot stamp on each action and discards replies after lock or account switch. This keeps the existing connection tools and standard send policy independent.

## D21 — Commit one decision per observation and one effect per part

Collapse callbacks by login, chat and stable event identity. Preserve priority order and advance the selected peer cursor in the same transaction. A synthetic rehearsal reserves before applying and verifies each part before permitting the next. Leave missing evidence uncertain. Invalidate affected pending work on a rule or forwarding policy change so restoring settings cannot revive old authority.

## D22 — Separate observation from conclusions

A missing snapshot, a recall notice and retained content describe different evidence. A packet arrival carries no amount. A sum requires a distinct proof, a received outcome and integer minor units. A departure requires two ordered, complete rosters. Keep these distinctions in the private history and default to masked displays. External alerts, client modifications and financial actions remain outside the desktop surface.

## D23 — Confirm only reproducible project files

A project cache directory can also contain user material. Select exact entries and verify their contents, provenance, ownership and link counts. Only the active OCR build with its generation receipt and a validated release record qualify. The window binds approval to the current process, login and view. A 120-second preview limits the time between inspection and confirmation. Recheck identity after moving each item to private staging. Preserve conflicts and report an incomplete cleanup. Never use recursive deletion on a user cache.

## D24 — Keep maintenance under local owner control

Use the CLI and the desktop owner pipe. The MCP tool catalogs have no maintenance methods. A desktop check requires an explicit launch option, a second confirmation and permission from the Python parent. The helper and the window have no network role. Offline comparisons never become evidence of a live check. Unknown release records remain protected from automatic refresh.

## D25 — Require evidence from the packaged build

Start with a clean Git commit. Compare the extracted source package and wheel to tracked inputs. Test the actual wheel in a temporary environment and compile both Swift targets from the verified source package. Compare two exact synthetic registrations after restart. Keep only aggregate outcomes and actor aliases in the report. An independent digest check can detect changed bytes. Client support, system installation and public distribution each require their own decision.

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

A configured identity is the strongest scope the local core can assert today. Bind it to requests and fail closed across account changes. A future companion must additionally prove the live instance and login generation. The local HTTP quote contract is opt-in for adapter tests only. No operator-facing native quote, download or multi-instance support is enabled by this work.

## D07 — Keep account discovery separate from client access

Use a small Swift executable launched over private inherited pipes, plus a Python manager with one profile per process. The helper consumes a bounded local registration. This makes the connection lifecycle independently testable, including logout and a changed login generation, without a client modification or a running account. A publisher can still be wrong. Require independent evidence for any future client action. Treat a publishable build label and an observed login as claims by the publisher.

## D08 — Separate authorization, routing and cursor lifetimes

Require an exact account digest, private owner-controlled profile, revision and conversation allowlist. Scope the optional MCP server to nine methods and a single event resource template. A query must pass both the profile's grant and the existing reader's restrictions. A native route needs a fresh matching instance as well.

A handle expires on process replacement. A processing cursor may survive replacement within the same account, policy revision, login generation, conversation and instance. Returning to the wrong scope produces an explicit gap. Treat notification hints as disposable. On transient interruption, retry only observation. Drop the subscription on loss of permission or identity.

## D09 — Recheck an existing reply adapter at the boundary

Rule matching alone cannot authorize dispatch. Both read and write grants are required to enqueue a profile-bound intent. Include the profile and revision stamp in its request digest while preserving the original digest for ordinary work. An unavailable profile holds the item. A known revocation records a rejection. Traverse the initial queue in stable pages so older held items cannot exhaust the delivery budget. Recheck after the durable claim and before calling the adapter. Once the adapter has been called, the P1 uncertainty rules apply.

## D10 — Authenticate the local HTTP transport separately

Use the [Streamable HTTP specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) and the [request cancellation protocol](https://modelcontextprotocol.io/specification/2025-11-25/basic/utilities/cancellation). Require the session-owner support in the project's locked Python MCP SDK. Authenticate GET, POST and DELETE with a dedicated owner-only credential. Strip the incoming Authorization header from the application context. Bind the SDK principal to the current credential. A rotation requires reinitialization and closes idle streams. Drain the matching GET before the SDK tears down its session.

Loopback remains a deployment constraint. Do not run these endpoints on a public interface. A local token can authorize every permitted read for its profile. Clients with a shared token act as one owner. Rotation retires the old SDK session lifespans, including sessions without an active GET. Otherwise a full set of idle sessions could block the owner for five minutes after rotation. Keep credentials separate from the REST API and never place them in client configuration examples. The legacy SSE endpoint remains unauthenticated and is limited to loopback.

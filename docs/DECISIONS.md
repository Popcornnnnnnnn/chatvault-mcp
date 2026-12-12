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

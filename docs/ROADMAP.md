# Independent WeChat capabilities

Keep existing local history, media and search available without a desktop integration. Phases 0 through 2 use synthetic accounts and local fixtures. Their acceptance covers no real client session, outbound delivery, installation or distribution.

- [Inventory](FEATURE_MATRIX.md) maps the public reference to independent outcomes.
- [Feasibility](FEASIBILITY.md) separates local evidence from unanswered client questions.
- [Architecture](ARCHITECTURE.md) defines component ownership and failure semantics.
- [Decisions](DECISIONS.md) records trade-offs and when to revisit them.
- [Acceptance](ACCEPTANCE.md) gives the checks and failure criteria.
- [Progress](PROGRESS.md) records completed work, limitations and the next decision.
- [Connection guide](COMPANION.md) covers the optional native helper, private profiles, permissions and event recovery.

| Phase | Deliverable | Exit criterion |
| --- | --- | --- |
| P0 | Public baseline, implementation boundaries, feasibility probes | Every capability has an owner phase or explicit boundary, a prerequisite and a test. Identify what offline data cannot prove |
| P1 | Shared operation ledger and evidence-aware reconciliation | No automatic replay of uncertain effects under concurrency, exceptions or restart. Existing interfaces still work |
| P2 | Optional macOS companion and connection manager | Prove separate account scopes and revocation, version negotiation and read-only degradation on authorized test instances |
| P3 | Targeted messaging and message actions | Prove native reference identity on duplicate text, exact target verification, stage vs send, and per-action receipts |
| P4 | Media jobs, export, budgets and cancellation | Prove authorized acquisition with variant, freshness, size and provenance. Verify timeout and cancellation without partial success |
| P5 | Contacts, groups, Moments and notes | Per-operation authorization, preconditions and readback. Block stale edits and make partial results visible |
| P6 | Independent desktop views, rules and alerts | Inspect plans before enabling them. Verify accessibility, localized UI, per-account isolation, quiet periods and no loops |
| P7 | Maintenance, packaging and compatibility | Repeat offline and separately authorized client probes per build. Require distinct installation and distribution sign-off |

P2 exercises read-only discovery on explicitly registered test instances. Future client actions need separate authorization and reliable live evidence for the exact account, conversation and message. Do not work around a blocked capability by sending to a display name, changing the client or silently switching accounts. P3 and P4 share targeting and permission checks. P5 depends on those checks and durable individual results. P7 regression work starts with P1.

## How to continue

Pick a matrix ID, specify its expected outcome and the smallest failing test. Record the exact evidence level, failures, fallback and remaining gate in the progress log. Re-run the relevant acceptance checks on the new candidate. Any build claim needs its own evidence. Future work requires a separate scope decision.

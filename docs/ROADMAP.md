# Independent WeChat capabilities

Keep existing local history, media and search available without a desktop integration. Phases 0 through 7 use synthetic accounts and local fixtures for acceptance. A separate native gate remains open. No offline result proves a real client session, outbound delivery, installation or distribution.

- [Inventory](FEATURE_MATRIX.md) maps the public reference to independent outcomes.
- [Feasibility](FEASIBILITY.md) separates local evidence from unanswered client questions.
- [Architecture](ARCHITECTURE.md) defines component ownership and failure semantics.
- [Decisions](DECISIONS.md) records trade-offs and when to revisit them.
- [Acceptance](ACCEPTANCE.md) gives the checks and failure criteria.
- [Progress](PROGRESS.md) records completed work, limitations and the next decision.
- [Connection guide](COMPANION.md) covers the optional native helper, private profiles, permissions and event recovery.
- [Message actions](MESSAGE_ACTIONS.md) covers local reads, synthetic operations, confirmation and recovery.
- [Media jobs](MEDIA_JOBS.md) covers offline exports, deadlines, private output and synthetic acquisition limits.
- [Desktop workspace](DESKTOP.md) covers account selection, reviewed rules, private alerts and the optional read-only tools.
- [Project maintenance](MAINTENANCE.md) covers release checks, startup diagnostics, cache review and per-build offline verification.
- [Social workspace](SOCIAL.md) covers local directory and content reads, the interactive picker, private Moments exports and synthetic changes.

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

P2 exercises read-only discovery on explicitly registered test instances. Future client actions need separate authorization and reliable live evidence for the exact account, conversation and message. Do not work around a blocked capability by sending to a display name, changing the client or silently switching accounts. P3 and P4 share targeting and permission checks. P5 reuses the same profile and login checks, with durable operation and per-member outcomes. The [P7 offline gate](ACCEPTANCE.md#p7--maintenance-and-packaging) reopens an uncertain P1 receipt after cleanup and checks the installed wheel against two synthetic registrations. Live client, system installation and distribution decisions remain independent.

## Multiple accounts and client launches

Two accounts may use the same conversation ID. Two instances may also claim the same account. Treat these as separate cases. The project accepts explicit observations of independently started instances. **Forcing a second desktop client to launch is outside the plan** (SYS07). No phase clones the app, patches it or overrides its launch policy.

| Phase | Responsibility |
| --- | --- |
| P0–P1 | Define the launch boundary and bind ledger activity to a configured actor |
| P2 | Discover already registered instances. Separate profiles, grants, credentials and event cursors. Refuse ambiguous routes |
| P3 | Bind reviewed actions to the selected profile, instance, login generation, conversation and source. Test both overlapping profiles and two MCP workers on one profile |
| P4 | Isolate job stores, asset evidence, owner approvals and rules by profile, exact conversation, instance and generation. Recheck the scope before releasing bytes |
| P5 | Bind social reads, archive access, approvals and receipts to one profile and login. Verify that independent workers cannot exchange confirmations |
| P6 | Select one of up to eight private workspaces by instance, account tag and generation. The selector never launches a WeChat client |
| P7 | Recheck both synthetic profiles after restart. Reject crossed login handles and prove that revoking one leaves the other ready. Revalidate separately authorized combinations by build. Two synthetic servers do not establish that a particular client supports concurrent logins |

### Native Mac feasibility check

[Window observation](COMPANION.md#native-window-check) distinguishes applications, standard windows and dialogs for the original client. The [offline trial](PROGRESS.md#native-window-trials-on-2026-12-13) verified a second window after restart. A separate [connected trial](PROGRESS.md#connected-mac-window-check) observed two main windows after owner-managed login. The [two-account MCP check](PROGRESS.md#two-account-mcp-read-check) verified account metadata and read routing with temporary registrations. Reading actual conversations from both accounts remains unverified. No shipping command creates another client instance.

Require an independently supported login entry on the same desktop, two persistent native windows and separately verifiable actors before routing. Preserve the first login. If the second window disappears or the accounts cannot be distinguished, stop. Any further launch or message test requires separate authorization.

### Remaining two-account checks

| Outcome | Verification and boundary |
| --- | --- |
| Independent session totals | [Both sources passed](PROGRESS.md#two-account-live-read-sync-and-send-bridge-readiness) with verified snapshots and bidirectional `snapshot_mismatch` refusal |
| Durable second login | Signature-verified durable copy prepared; verify post-restart login survival and stale-handle rejection on the next deliberate restart of the second client |
| Everyday read-only access | [Passed](PROGRESS.md#two-account-live-read-sync-and-send-bridge-readiness): second named MCP entry added alongside the existing entry, concurrent 38-tool reads and independent disable/re-enable verified |
| Incoming messages | [Passed](PROGRESS.md#two-account-live-read-sync-and-send-bridge-readiness): both accounts receive live inbound updates over isolated `kqueue` sync and official iLink `getupdates`, with cursor deduplication across reconnects and decrypted snapshot readback |
| Outgoing messages | [Passed over official iLink Bot](PROGRESS.md#two-account-live-read-sync-and-send-bridge-readiness) for both accounts without focus stealing (`state=sent`, duplicate-key deduplication, bidirectional cross-account allowlist refusal, and local decrypted arrival proof). Arbitrary friend/group native sends remain outside iLink scope |
| Additional actions | Verify quote references, attachments and account-specific automation individually. Keep unsupported actions disabled. Installation and publication remain separate decisions |

## How to continue

Pick a matrix ID, specify its expected outcome and the smallest failing test. Record the exact evidence level, failures, fallback and remaining gate in the progress log. Re-run the relevant acceptance checks on the new candidate. Any build claim needs its own evidence. Future work requires a separate scope decision.

# Capability project status

## Phase 0 — offline baseline established

The [inventory](FEATURE_MATRIX.md) groups the public 2.18.0 surface into 103 independently testable outcomes across 12 domains. The pre-project assessment found 7 existing local paths, 35 partial equivalents, 54 gaps and 7 explicit boundaries. These counts describe scope. Client compatibility needs separate validation. All 38 core tool names are mapped, including the three unsupported tool stubs. The 10 compatibility aliases remain available.

The [feasibility assessment](FEASIBILITY.md) records the account, message and media experiments. Synthetic examples distinguish local and server message IDs, demonstrate scope rejection after account changes, and show cache disappearance and return. A real client action, reliable quote selection and remote media acquisition still require separate evaluation.

## Phase 1 — operation receipts passed offline acceptance

Reproduced the incorrect success classification, self-certification of old sent rows and automatic re-claim of expired sends with synthetic input. Added stable operation identity, per-attempt evidence, single-use dispatch, conservative recovery, scoped approvals, separate submitted and unknown states and independent local history corroboration.

The [operator guide](REPLY.md#operation-receipts) describes changed response semantics and recovery. The [architecture](ARCHITECTURE.md) records ownership, transactions and evidence. See [decisions](DECISIONS.md) for the implications of legacy rows, storage outages and downgrades.

### Evidence

- The [receipt tests](../tests/test_operation_receipts.py) exercise concurrency, crash recovery, SQL failure, migration, account and reference checks, approval decisions and local history.
- The [stdio test](../tests/test_receipt_stdio.py) starts two independent MCP sessions per case around a synthetic HTTP adapter. Each of three cases produced one fixture POST in total. A submitted response with a matching outbound server ID could be corroborated. The explicit unknown response and the lost acknowledgement each remained unknown despite identical local text.
- The [acceptance runbook](ACCEPTANCE.md) covers the isolated integration map, package imports and blank-home checks. The test and evidence environments are disposable. No customer history, account credentials or raw receipts belong here.

### Acceptance record — 2026-12-12

| Check | Observed result | Limit |
| --- | --- | --- |
| Baseline | 711 tests passed in the restricted environment. The separate debugger syntax case passed against the system `true` executable | No attachment to an application |
| Final suite | 844 tests passed on macOS and Python 3.13.15. Ruff and whitespace checks passed | The existing Starlette TestClient warning about `httpx` remains |
| Contract | 26,880 combinations of HTTP status, state, adapter status, retcode, delivery, phase and draft mode checked. Contradictory helper and bridge decisions tested separately | Explicit failures still rely on an adapter truthfully reporting that it failed |
| Process contention | Eight workers made 512 claims across 16 unique keys. Exactly 16 attempts, all closed as unknown. SQLite integrity check passed | Synthetic adapter. No distributed exactly-once guarantee |
| Integration | All eight isolated checks passed across doctor, realtime sync, REST, MCP, hybrid search, open loops, triggers and media extraction. All three temporary processes stopped | Synthetic snapshots and loopback services only |
| Runtime support | Dispatch, restart, deduplication and local confirmation smoke checks passed under Python 3.10–3.14 | Only 3.13 ran the full suite |
| Packaging | Offline source and wheel builds passed. Receipt modules imported from the wheel. The CLI version and JSON doctor smoke checks left an empty home unchanged | Temporary environment reused existing project dependencies. The offline cache lacked FastAPI for a cold install |

Two independent static reviews covered selected outbound files. The first identified ambiguous failures, deferred queue items, migration and approval risks. The follow-up found no reproducible critical or high-severity problem in its snapshot. Regression tests also cover missing local ledgers, late responses, failed persistence, contradictory helper output and HTTP 202 approval responses. The reviews do not certify an external adapter or the final working tree.

Upgrade behavior is deliberately conservative. Unbound queued rows stay visible for manual binding and reapproval. Existing bridge holds without a recorded endpoint cannot prove historical endpoint identity. Remote-only decisions rely on the bridge for deduplication. A legacy adapter success remains an assertion by that adapter, and recipient delivery remains unknown.

## Phase 2 — read-only connections

The [Companion](COMPANION.md) runs as an optional macOS process. Python remains the owner of profile policy, routing, snapshot reads and the operation ledger. The Swift process accepts a negotiated discovery request and reads a private registration. It has no client control, network listener or send instruction. The nine-tool profile exposes only permitted data. Standard stdio and legacy SSE keep the existing 48/38 tool profiles.

### What passed on synthetic instances

| Outcome | Observation | Remaining limit |
| --- | --- | --- |
| READ01 | Duplicate names produced stable candidates. A page of size one remained ambiguous. Revoking a conversation or excluding it by privacy policy removed it before ranking | The name lookup resolves local records only |
| SYS02 | An SDK client initialized, cancelled an event wait and reconnected. Oversized requests returned 413. A 33rd session returned 503. After credential rotation the owner could open 32 fresh sessions immediately | One token represents one owner. Legacy SSE is loopback-only and has no token authentication |
| SYS03 | A client launched directly from the printed stdio entry. Status distinguished missing helpers, unsupported versions, stale observations and policy loss | HTTP placeholder expansion depends on the client |
| SYS04 | The native binary negotiated version 1, refused an unsupported version, rejected the wrong process nonce and exposed inactive instances as ineligible | Connected and logged-in states are publisher observations |
| SYS05 | Two simultaneous services used the same conversation ID with different synthetic content. Swapped credentials, cursors and snapshots failed. Disabling one profile left the other usable | The owner must supply correctly labelled data and protect the private directory |
| SYS06 | Two matches required explicit selection. A new generation invalidated the old handle. A stopped child could reconnect with a fresh handle. Local reads remained available during the outage | No desktop login detection or build compatibility was established |
| SYS09 | Replaying a cursor returned the next event or a gap. Subscription setup racing with session shutdown left no background worker. Recovery prompted a fresh read. Revocation during a slow notification suppressed the next hint | Hints can coalesce. The publisher must maintain the retained event tail |
| SYS11 | The queue checked access on ingestion, claim and dispatch. A page of 101 obsolete items could not block a new item. A temporary outage before an adapter call deferred the intent. Expiry kept it quarantined. Revocation stopped it | The checks restrict an existing adapter. They grant no native capability and cannot undo an external effect |

The [acceptance runbook](ACCEPTANCE.md#p2--connection-profiles) connects the matrix to the tests. The [contract check](../tests/companion/test_contract.py) compares the actual P2 inventory with the acceptance table and the scoped tool registry with the published reference.

### Acceptance record — 2026-12-13

- **Scope.** All eight P2 rows have offline evidence, including READ01. The original 103-item baseline remains intact. The scoped registry has nine tools and one resource template. The default profiles still have 48 and 38 tools.
- **Runtime.** On macOS, all 946 tests passed on Python 3.13.15. All 102 P2 tests also passed separately under Python 3.10, 3.11, 3.12, 3.13 and 3.14. Both the full suite and the version checks treated warnings as errors. Only 3.13 ran the full suite.
- **Integration.** All eight existing isolated drivers passed. Authentication, cancellation, concurrent sessions and revocation also ran through real stdio, SSE and Streamable HTTP processes against synthetic data. The two-server test checked distinct content for the same conversation ID.
- **Packaging.** Built a source distribution and a wheel locally. Installed the locked runtime dependencies and wheel offline in a clean environment. All 35 packages passed the dependency check. The optimized Swift build from the source archive compiled with warnings treated as errors. The packaged CLI's printed stdio entry completed discovery, lookup, a local read and a revocation check. No installed service, source checkout import or real account was required.
- **Failure recovery.** Checks reproduced and corrected stale queue pages, interrupted authorization checks, subscription cleanup races, a legacy SSE startup error, leaked HTTP session capacity after token rotation and a one-candidate page concealing ambiguity. Three additional rotations with concurrent GET streams and long-running event requests ended without forwarding a later event. SQLite fixtures now close their connections explicitly. The development lock selects a compatible TestClient dependency for Python 3.10.

Two independent static reviews examined selected connection, queue and transport files. The follow-up identified a temporary policy outage that could reject a queued reply, as well as idle sessions occupying the entire capacity after rotation. Both cases were reproduced with synthetic data and covered by regression tests. The token writer already used atomic replacement. The demo allowlist now checks the registered tools directly. These reviews covered selected snapshots. The runtime checks cover the subsequent fixes.

The experiment verified registration semantics and local control paths. No desktop process was inspected or modified. No real client build, native message selection, media download, recipient delivery or production deployment was tested.

## Phase 3 — targeted messages and synthetic actions

**The offline gate passed. Native client acceptance remains open.** [All 13 P3 rows](ACCEPTANCE.md#p3--targeted-messages) have behavioral coverage. The four read outcomes use the project reader. The nine write outcomes use a private, opt-in [action sandbox](MESSAGE_ACTIONS.md). No client action, delivery or build compatibility follows from these results.

### What changed

| Scope | Offline observation |
| --- | --- |
| READ02 | The scoped session list matched the snapshot's unread counts, previews and timestamps. Exclusions were applied before paging |
| READ03–04 | Equal timestamps and local IDs across 12 shards produced stable pages and context. A 14-shard sparse fixture also agreed with an independent sort. A skipped or conflicting shard blocked unique selection. Privacy-aware counts read sender buckets without fetching bodies |
| READ08 | Compact summaries preserved the selected ID and classified shared content, including music, Channels, quoted messages and merged forwards. Malformed input remained bounded |
| MSG02–04 | Two accounts used identical chat IDs and duplicate text. Only the explicitly selected parent and account were eligible. Mentions used stable member IDs. Removing a member after preview blocked the change |
| MSG05–07 | The fixture verified target, file identity, size, basic container structure and stored bytes. Changing an attachment or removing the exact sticker stopped the operation. No codec, upload or native media proof was claimed |
| MSG09–11 | A read marker affected only its selected conversation and head. The recall exercise refused other authors and expired items. Favorites retained the source ID and reported missing resources |
| MSG01 regression | Staging, simulated completion, an uncertain result and a known rejection remain distinct. No draft became a sent row |

The [quote-proof tests](../tests/messaging/test_quote_proof.py) exercised ordinary ledger reconciliation independently of the simulator. A positive text-quote result needed two unique local records. Changing one of the parent, member, room, text, timestamp or source revision prevented confirmation. Recipient delivery remained unknown.

### Acceptance record — 2026-12-13

- **Regression.** The starting commit passed 946 tests. The final suite passed 1,097 tests on Python 3.13.15. All 151 [P3 tests](../tests/messaging/test_contract.py) passed on each of Python 3.10–3.14. Warnings were treated as errors. The full suite ran only on 3.13.
- **Isolation.** [Independent SDK processes](../tests/messaging/test_action_stdio.py) could not exchange confirmations across profiles. Twelve requests from two MCP workers sharing one profile produced one modeled change. A worker exited before and after fixture commit in separate runs. Both attempts stayed quarantined until inspection, and only the committed result could be corroborated. No action ran twice.
- **Scale.** A disposable 120,000-row history across 12 shards with one excluded sender and a type filter returned 48,000 matches. The reader used two grouped queries and 24 sender visibility decisions. SQL tracing found no body columns or offset paging in that count.
- **Compatibility.** The existing isolated integration map passed all eight checks. The standard 48/38 and default scoped nine-tool catalogs remain intact. Explicit scoped reads expose 11 tools. Only the synthetic stdio exercise exposes 16. A profile with action files served over authenticated HTTP remained read-only.
- **Packaging.** The wheel installed offline in a fresh environment with 35 compatible packages. All 98 installed Python modules matched the checkout. The Swift executable built from the source distribution with warnings treated as errors. The printed client entry exercised scoped reads, preview, simulated quote, restart, receipt lookup, reconciliation and revocation without an installed service.

Two independent static reviews covered selected snapshots of the new code. The first identified uncertainty after known rollbacks, privacy and pagination edge cases. The follow-up flagged group prefixes and the cost of paged privacy counts. Reproductions led to explicit rollback handling, bounded error responses, exact author-prefix checks and SQL aggregation. Further regression cases cover grant changes during a transaction, backwards clock movement, sparse shard identities and cross-revision quote evidence. The reviews do not certify the final checkout or any live build.

### Multiple accounts

P2 isolates registered profiles. P3 checked concurrent targeting and receipts. [The roadmap](ROADMAP.md#multiple-accounts-and-client-launches) keeps forced launches outside the plan. Phase 3 used no second WeChat client.

## Phase 4 — private media and export jobs

**The offline gate passed for [all 14 outcomes](ACCEPTANCE.md#p4--media-jobs).** Six local behaviors and eight client-dependent contracts have separate evidence. The latter use an explicitly enabled synthetic publisher. Registered profiles can search and export an authorized local snapshot. No client download, transcript source, sticker inventory, shared note or live build was verified.

### What changed

- The [operator guide](MEDIA_JOBS.md) covers scoped search, three transcript formats, media selection, verified WAV files, note revisions, animated stickers, bounded rule scans and owner-controlled saving. The normal 48/38 tools and nine-tool connection profile remain unchanged. Opting in adds the message reads and ten media tools over stdio.
- Each batch checks its saved position inside a SQLite transaction. Only one worker can advance it. The worker rechecks the snapshot, input identity, current permissions, quota and deadline before publication. A paused job can resume. Cancellation is final and clears staged bytes. Partial receipts identify failed batch items. An explicit rule cycle can advance eligible items together. No scheduled process runs.
- The shared reader aligns mixed shard layouts by column name. Explicit original selection no longer returns a thumbnail or standard fallback. Voice lookup requires a verifiable conversation mapping. Legacy stores without that mapping report unavailable.

### Acceptance record — 2026-12-13

- **Regression.** The starting commit passed 1,097 tests. The full Python 3.13 suite passed 1,174 tests with warnings treated as errors. The [77 P4 tests](../tests/media_jobs) passed with installed wheels on Python 3.10–3.14, also treating warnings as errors. The [inventory check](../tests/media_jobs/test_contract.py) compares the six L and eight C rows with their behavioral tests. The stdio tests check all ten opt-in names.
- **Recovery.** Two independent stdio processes exercised overlapping accounts and the same job after restart. Eight concurrent CLI starts followed by eight runs returned a single job, output and verified cache entry. No permit or staged page remained. SQLite passed its integrity check. A seeded run interleaved 1,440 operations across 120 jobs. Only complete outputs were readable after contention, and cancelling the remaining work cleared all staged pages. Exiting during a large write recovered the hot journal. Exiting just after commit preserved exactly one batch.
- **Provenance and privacy.** Substituting bytes immediately before commit prevented publication. A corrupted cache failed independent readback. A revoked policy removed incomplete work. Excluded authors disappeared before matching, counting or scanning. Changing an acquisition rule cancelled old requests. A low-space pause preserved progress. Two workers could not overspend the same rule budget.
- **Media and scale.** The SILK sample produced 3,200 mono frames at 16 kHz (200 ms). A clean installation without the optional decoder returned an explicit unavailable outcome. The installed wheel also decoded the sample using the existing pilk 0.2.4 module. The offline cache had no compatible binary wheel for that optional extra. ImageIO decoded both frames of the exported GIF. A 1,504-item sticker job reported every item, including a deliberate gap. Thirteen synthetic shards produced 36,012 exported rows and all 72 expected search hits. Separate cursor tests cover 15 sparse shards and ambiguous boundaries.
- **Integration and packaging.** The eight isolated project checks passed. The one doctor warning indicated the sandbox intentionally hid the client app. All three fixture processes stopped and the run directory was removed. The source distribution built an optimized Swift helper with warnings treated as errors. All 113 installed Python modules matched the checkout and 35 runtime packages passed the dependency check. From a blank home, the printed client entry exercised scope, 21 tools, restart, authorization, save, cancellation, missing codec and revocation. The home remained empty.

The first independent static review identified conditional voice binding and raised questions about interrupted work, read locks, counts and null sorting. Reproductions led to stricter voice binding, prompt disposal of invalidated work and a read-only path for current receipts. Quote redaction preserves visible reply counts, and SQL cursor comparison uses the same null normalization as ordering. A terminal key intentionally retains its original result. A new acquisition attempt needs both a new key and current approval.

A second independent static review covered the revised transaction, chunking, cache and routing code. The proposed failure after a successful directory rename did not reproduce on any of the five Python versions. A separate crash before rename did leave a private staging directory. Owner save now recovers only its own recorded directory and refuses a replacement. A fresh matching registration and snapshot permit progress and cancellation during a temporary outage. Reconnecting after cancellation never resumed copying. These are local checks. Neither review certifies a live client.

### Environment limits

Source runs on Python 3.10, 3.11, 3.12 and 3.14 passed 1,173 tests each. The only skip in each run was the optional SILK round trip, which passed on 3.13. Python 3.14 reported one existing ctypes layout deprecation outside the media changes. Treating that warning as an error stops full-suite collection on 3.14. The normal full-suite run preserved the warning. No changes were made to the client inspection module.

Run the full repository suite against the source tree. A separate experiment running all repository tests against a standalone wheel on Python 3.10–3.12 failed the existing doctor test that expects a checkout-relative agent skill. The source distribution includes that file. The wheel packages the Python modules without the checkout's skill directory. The same test passed from source without changing its assertion. The P4 tools have separate installed-wheel checks.

## Phase 5 — contacts, groups, Moments and notes

The [social guide](SOCIAL.md) covers the new optional tools and owner commands. The [acceptance table](ACCEPTANCE.md#p5--social-workspace) covers ten local rows, the terminal picker, 21 synthetic change rows and one mixed code and rename row. Native client acceptance remains open.

### What changed

- The optional registered view reads allowed directory records, group roles, attributed favorites, local timeline entries and mapped attachments. The picker presents same-name contacts separately in Chinese and English. The scoped reader removes excluded contacts, group aliases and hidden reply ancestry before display.
- The CLI can save a verified Moments ZIP. Stdio offers a time-limited handle for the latest archive. Receipts distinguish a requested page limit from missing media and incomplete metadata. The sample group code contains inert text and cannot admit a member.
- A demo initialized with `--with-social` can rehearse 28 kinds of change. Each preview binds the actor, exact identities, revision, changed fields and applicable authority, audience, history or attachment evidence. The synthetic ledger reserves one attempt, checks the stored effect and retains mixed outcomes. It cannot dispatch through a send adapter.

### Acceptance record — 2026-12-13

- **Coverage.** The [coverage check](../tests/social/test_contract.py) maps all 33 P5 entries to behavioral tests and the [acceptance table](ACCEPTANCE.md#p5--social-workspace). It checks the guide against the 18 optional tools and 28 change kinds. The original 103 inventory rows remain unchanged. The [social guide](SOCIAL.md) distinguishes the demo from registered snapshots.
- **Regression.** The starting tree passed 1,174 tests. On the acceptance build, the Python 3.13 run passed 1,270 with warnings treated as errors. The [96 social tests](../tests/social) also passed from installed wheels on Python 3.10 through 3.14 with the same warning policy. The standard 48 and 38 tool catalogs and the nine default connection tools remain available.
- **Account and action checks.** [Independent stdio workers](../tests/social/test_stdio.py) with overlapping identities refused each other’s confirmations. Two workers on one profile raced 56 confirmations across all 28 change kinds. Each key recorded one attempt. After restart, all 25 simulated results and three mixed batches matched. Nine selected photos retained their order. The fixture advanced exactly 28 revisions and SQLite reported no integrity errors. An installed-wheel run without development dependencies repeated the two-worker exercise with a single photo and left its blank home empty.
- **Visibility.** A separate run interleaved 60 reviewed post selections with 60 label changes. In that run, 29 posts retained the exact confirmed recipients and 31 stale requests were rejected. All 120 repeat calls preserved the original result. These counts depend on scheduling. The invariant is zero unapproved additions and zero repeated effects.
- **Recovery.** [Process exits](../tests/social/test_recovery.py) after reservation, during a write and after commit never replayed an effect. [Evidence checks](../tests/social/test_evidence.py) rejected changed content under the same message ID and a same-size history with a different row. Traversal continued through 500 hidden rows. In a separate exercise, 64 verified intervening changes allowed an expired friendship reservation to be closed, with a delayed worker denied. A same-revision edit outside the verified sequence kept a separate reservation in `unknown`.
- **Packaging and integration.** The wheel and source archive matched all 131 Python package sources. The archive also contained the companion source, guides and social tests. A release-mode Swift build from that archive passed with warnings as errors. The five demo command blocks ran with the installed CLI, a reviewed synthetic confirmation and an isolated home. The operating system rejected nested sandboxes, so SwiftPM used the project test setting for its inner build while the outer offline sandbox stayed in place. The system QR decoder independently read the inert sample text. All eight isolated project checks passed. The doctor warning reflects the intentionally hidden client application. All three fixture processes stopped and the temporary run directory was removed.

### Review and remaining limits

Two independent static reviews covered the scoped projections, synthetic transactions, evidence, CLI and stdio boundaries. The underlying route filter already checked excluded IDs. Added tests cover missing contacts and duplicate identities, group aliases, ambiguous comments, malformed optional fields, label privacy and a contact with 130 affected labels. An extra CLI check showed that a label could also be hidden indirectly when every member was excluded. Creation and rename now check the entire visible name catalog before comparing any candidate. Membership changes on other fully visible labels still work. The local reader now parses only the requested collection alongside directory metadata. Changed or missing evidence remains visible in receipts.

Full source runs on Python 3.10, 3.11, 3.12 and 3.14 each passed 1,269 tests and skipped the optional SILK round trip. The offline dependency cache lacked `pilk` for those interpreters. The round trip passed on 3.13. Python 3.14 reported the existing ctypes layout deprecation outside this work. As in P4, the 3.14 full run retained the warning. All P5 tests on 3.14 passed with warnings treated as errors.

All registered snapshots used generated data. These checks establish no live relationship, membership, client-side setting, remote post audience, note synchronization or client build compatibility. No WeChat client was started or changed. No real account was used, no messages were sent and no build was deployed or published.

## Phase 6 — desktop workspace, rules and alerts

[Desktop guide](DESKTOP.md) · [25 acceptance cases](ACCEPTANCE.md#p6--desktop-workspace) · [Decision record](DECISIONS.md#d20--keep-desktop-ownership-out-of-the-mcp-read-registry)

The independent macOS app supports English and Chinese, a selector for up to eight local profiles and a lockable owner view. It uses the same reviewed operations as `companion desk`. The eight optional `wechat_desktop_*` stdio tools expose reads only. Existing catalogs, the outbound queue and older reply settings remain separate.

### What changed

- **Rules.** Test a selected rule while it is disabled. Review the plan before activation. Shared edits, an independent clone or split, exact priority, exclusions, trigger combinations, per-chat cursors and timing all have explicit local behavior. A rehearsal advances manually. Its terminal evidence is a verified fixture effect.
- **History.** Local observations distinguish a missing snapshot, a recall tip and retained content. A roster comparison requires adjacent complete observations. Alerts and redacted decisions stay inside the workspace. A payment arrival leaves the outcome unknown. Only evidence-backed receipts with amounts contribute to per-currency totals.
- **Views.** Preview appearance, templates, navigation, badges and pinned placement. Hide only explicitly classified posts. The local players check the exact demo clip. The link router records a normalized domain only on request. Its readers display supplied text and the default-browser handoff is manual.

### Acceptance record — 2026-12-13

- **Coverage.** The [contract test](../tests/desk/test_contract.py) ties the original 25 rows to executable cases, documents all 19 reviewed change kinds and checks the eight-tool catalog. The 103 original inventory rows remained byte-identical. Eight P6 rows are local, twelve concern the interface, three use synthetic effects, one combines an interface with a synthetic effect and one retains an explicit client boundary.
- **Regression.** The starting tree passed 1,270 Python tests. The implementation at `adee073` passed 1,327 on Python 3.13. The registered-roster regression at `ca87cdd` raised the total to 1,328 with warnings treated as errors. The [58 desktop cases](../tests/desk) passed with warnings treated as errors from installed wheels on Python 3.10, 3.11, 3.12, 3.13 and 3.14. All five installations passed dependency checks.
- **Window.** Both Swift executables built in release mode from the source archive. The [eight Swift tests](../desktop/Tests/WeChatDeskTests) passed. The [offscreen check](../desktop/Sources/WeChatDesk/Verification.swift) rendered 26 views across two demo logins, including ten pages in each language. It invoked 20 menu actions and used each localized lock button’s accessibility action. Account switching and revocation cleared sensitive views. A separate run verified different chat and Moments mute states and decoded a frame from each player. The clip has no audio track.
- **Owner round trip.** A temporary driver used the window's Swift model and inherited pipes with a runtime-only wheel, a compiled companion and two fresh synthetic profiles. It tested a disabled rule, confirmed activation, processed a combined event twice, advanced the text and file once each, refused a cross-account receipt, confirmed an appearance edit, checked masks, locked and reopened. Both private databases passed integrity checks. The guide’s four command blocks also ran with the isolated installation and left its home directory empty.
- **Concurrency and recovery.** Four independent worker processes confirmed the same synthetic plan and submitted 96 observations for 24 unique events. They created 24 decisions, 12 selections of each candidate and 36 verified parts. Replaying all 24 events after clearing decisions added no effects. [Interruption tests](../tests/desk/test_operations.py) stopped a test worker before or after the fixture commit. Missing or inconsistent proof stayed uncertain. A hot rollback journal recovered on the first read.
- **Review.** Two independent static reviews found no blocking issue. Additional [regressions](../tests/desk/test_guards.py) cover stale windows, confirmation expiry during commit, grant changes, re-enabling after disable, denied template echoes, unsafe rendered text, clock windows and explicit cleanup across grants. A separate [registered-copy check](../tests/desk/test_surfaces.py) reopened the reader between observations and rejected changed rosters at a fixed or declining sequence.
- **Integration and packaging.** All eight isolated verification groups passed. The diagnostic's strict check exited successfully with the client intentionally unavailable. All three owned fixture processes stopped and their temporary run directory was removed. Packaging verified 152 Python sources and the original silent fixture in both artifacts, along with the Swift sources, tests and guides in the source distribution. The isolated build disabled nested Swift subprocess sandboxes while retaining the outer offline sandbox.

### Review limits

Additional full source runs of the implementation on Python 3.10, 3.11, 3.12 and 3.14 each passed 1,326 tests and skipped one optional SILK round trip because the offline cache lacked `pilk`. That round trip passed on 3.13. The full 3.14 run retained the pre-existing ctypes layout warning outside the workspace code. An additional Python 3.15 environment could not resolve the pinned `cryptography` wheel offline.

These results cover generated snapshots and local simulations. No WeChat app was opened or altered, no real account or chat was used, no message or system alert was sent, no payment was made or claimed and nothing was installed into a client or published. Human VoiceOver use, audible playback, native action support, delivery and real-build compatibility remain unverified.

## Phase 7 — project maintenance and offline builds

**[UI07](ACCEPTANCE.md#p7--maintenance-and-packaging) passed offline acceptance.** The [maintenance guide](MAINTENANCE.md) covers the owner CLI, the bilingual desktop and the [local development kit](MAINTENANCE.md#verify-a-local-build). The 103 original matrix rows are unchanged. No MCP tool can clear these caches, refresh a release or authorize a client action.

### What changed

- The local startup report distinguishes package metadata drift, missing prerequisites, a disabled policy and an incorrect login generation. The window can show a blocked startup without displaying the workspace. An existing editable environment reported older metadata. The freshly built wheel reported matching package and component versions.
- A release comparison reads the local cache or a supplied record. Only an explicit online check can refresh it from the maintenance surface. The desktop requires the launch option and a second choice. The Python owner process enforces CI and opt-out policy. Tests used an in-memory HTTPS double. No public request was made.
- Cleanup previews are valid for 120 seconds and name one exact release cache or a current compiled OCR helper with a matching generation receipt. Confirming a different selection, replacing the file, revoking access or switching accounts blocks the old plan. Unrecognized data stays in place.
- The [offline verifier](../tools/offline_kit.py) checks a clean committed tree, source distribution, wheel, Swift programs and installed behavior. The report records a synthetic build and scope for each observation. The separate readback command never executes the supplied kit.

### Acceptance record — 2026-12-13

- **Regression.** The starting tree at `7144f75` passed 1,328 tests. The implementation at `4c6746c` passed 1,398 on each of Python 3.10.21, 3.11.16, 3.12.13, 3.13.15 and 3.14.10 on macOS 27.3 arm64. No cases were skipped. SQLCipher operated only on generated fixtures. Cached source matching the locked `pilk` digest enabled the optional SILK round trip in each temporary environment.
- **Packaging.** All five interpreters completed the independent build and installed-wheel probes. Python 3.10 exercised recovery from a missing offline parser index using a separate build environment. All 160 Python package files and the silent fixture matched the commit in both archives. The same wheel passed 141 targeted tests per interpreter. Substituting an artifact, adding a file or altering the scope or evidence failed the integrity checks.
- **Isolation.** Simultaneous SDK sessions used overlapping fixture conversations. The default, desktop, sandbox and combined catalogs contained 9, 17, 44 and 52 tools. The exact registrations survived restart. Both sides refused the wrong account and login generation. Revoking one side left the other available.
- **Recovery.** The release cleanup probe preserved an `unknown` ledger entry and its single attempt. Reopening the ledger did not permit a new claim. A separate private-home run compiled the actual project OCR helper, cleared the two reviewed files, preserved a sibling fixture, rebuilt the helper and rejected the old review.
- **Window.** Thirteen Swift tests passed. The native check rendered 32 nonuniform views, including six maintenance views across Chinese and English. It checked 20 menu routes, observed two successful lock presses and decoded the silent Moments fixture. A private test driver also exercised the blocked startup, bilingual inventory, review, confirmation and lock against disposable data. Ordinary `--verify-ui` never reads owner caches or confirms cleanup.
- **Review.** Two independent static reviews informed tests for interrupted receipt publication, unknown records, version drift, disabled windows and incomplete build evidence. The original five-field release record remains readable. Tests confirmed that the Python parent enforces the update policy even when the child receives no update environment variables.
- **Integration.** All eight isolated groups passed. The only doctor warning was the intentionally unavailable WeChat application. The three owned fixture processes stopped and their run directory was removed. Swift checks ran inside the outer offline sandbox.

### Limits

Python 3.14 retained a pre-existing ctypes layout deprecation warning in a legacy module. Python 3.15.2 parsed the changed Python files, but the offline cache lacked compatible locked dependencies including `zstandard` and `pydantic-core`. No 3.15 runtime claim follows. The checks establish no Windows, Intel Mac, human VoiceOver, live GitHub or real client compatibility.

The planned offline stages through P7 used no real WeChat account, process, message, credential or service. No client was launched or modified, no message was sent and nothing was published during those stages.

## Native Mac window check

**Dual login remains unverified.** On 2026-12-13 an owner-authorized observation of the original Tencent-signed Mac client (4.2.1, build 270604) found one application with one standard window and one dialog. One separately authorized system launch request briefly produced two registrations at approximately 0.3 seconds. By approximately one second only the original application remained. No independent login window persisted. These observations do not establish the cause or describe other builds.

The new [read-only window status command](COMPANION.md#native-window-check) and its isolated MCP tool observed the same signed application and window classes. Neither reads window content, exports account identities nor starts the client. The one-time launch experiment is separate from the product. No login, logout, message action, client modification or change to system permissions was performed by the project.

## Same-desktop isolation

**Local isolation checks passed on 2026-12-13. Native dual login remains unverified.** An unlaunched test copy of build 270604 retained the original application identifier, designated requirement and application group. Its executable was a separate file. The copy was removed. The original client was left in place. No account data was inspected to infer a login from those facts.

In a separate experiment with project-owned sample programs, two identical sandbox identities used the same container even with different launch locations and home variables. Distinct identities kept synthetic file, cache and preference markers separate across restart. A helper inheriting its parent's sandbox followed that parent. A separately launched sample service with shared storage still returned the last writer's marker. This experiment cannot certify the behavior of WeChat's extensions, services or login storage.

**Two-worker regression.** Two local MCP stdio workers exported identically named synthetic Moments files in both orders. Each run restarted both workers and reversed the order. Eight readbacks per configuration covered shared defaults, disjoint paths, and a global export override. The earlier implementation returned the wrong bytes in 4, 0 and 4 cases respectively. The updated implementation returned the requested bytes in all 24 cases and preserved the old files. The [path check](MAINTENANCE.md#compare-two-storage-configurations) still blocks the two overlapping configurations because media separation alone cannot protect shared databases, credentials or ledgers.

The [regressions](../tests/test_media_isolation.py) also exercise source replacement, conflicting existing files, concurrent publication and a mismatched reader. No tool can resume a native login or gain permission to send from the results of these tests.

## Native window trials on 2026-12-13

**The offline trial verified two native windows on the same Mac desktop.** The original Tencent-signed WeChat 4.2.1 (270604) kept its process and one standard window. A temporary, development-signed test copy of the same build reached a separate 280 × 380 standard window. WindowServer and Accessibility reported both windows on screen, neither hidden nor minimized. Only the test copy was relaunched. Its network warning was consistent with the sandbox restrictions.

Both launches of the successful copy used the same dedicated data and group containers. The first run produced a window-close event and a normal exit after about 81 seconds. The cold start reached a ready window within four seconds. Both windows remained visible at the 180-second checkpoint and the last check at 188 seconds. The test process showed one unconnected UDP socket at the sampled times. These spot checks cannot establish network behavior over the full run.

### Evidence and limits

- The original app and Dock menus exposed no explicit second-login command. The status item did not support a menu-only request. Other UI paths remain unverified.
- Four isolated test copies with no group membership exited before a ready window was observed. The three 270604 trials varied runtime capability and helper identity relationships. They recorded the same first eight crash frames. A [newer Tencent build](https://mac.weixin.qq.com/) (4.2.1.98, 270690) produced the same exception class. The downloaded app passed the Tencent signature check and declared the same app ID and group as the original.
- A fifth test used an authorized personal development signature. macOS created a separate group container. The app still requested a null group identifier and crashed. All five failures recorded `EXC_BREAKPOINT` / `SIGTRAP` within three seconds.
- In the successful 270604 trial, the test app's declared team information matched its own signing identity and [private group](https://developer.apple.com/documentation/xcode/accessing-app-group-containers). The null-group diagnostic disappeared. The test does not establish the internal cause of the crashes or verify the successful configuration on 270690.

Every copy kept App Sandbox, Hardened Runtime and library validation. No copy received network entitlements or membership in the original app's group. After cleanup, no test application was running and the newly created test containers were gone. The original process predated the experiment and the installed app passed fresh signature and file digest checks.

No account was logged in during the offline trials. No message was sent and no client was installed. The work added no launcher or new trusted signer to MCP. The shipped window check remains restricted to the original Tencent-signed application.

## Connected Mac window check

On 2026-12-13 the owner authorized a separate network test on build 270604. The original process stayed running. A new temporary test copy used its own data container and App Group. The only additional entitlement was outgoing network access. The owner handled the QR login. The test window progressed from the scan and phone confirmation prompts to a main window alongside the original.

Over three minutes, all 37 observations at five-second intervals found the same two processes with visible main windows. Separate spot checks found established TCP connections for both. Both exposed an enabled new-chat command. The check never invoked it. No QR image, account identifier, conversation or network payload was collected. Neither client was restarted after login, so session recovery remains untested.

## Two-account MCP read check

**Account metadata and route isolation passed on 2026-12-13. Reading real conversations remains unverified.** The check used two disposable [registered profiles](COMPANION.md#local-registration-contract), two Swift Companion processes and two concurrent MCP stdio clients. It left the configured MCP server and both running desktop clients unchanged.

An independent local observer checked the two running application signatures, launch identities, window state, network connections and active storage locations. Each process held files under exactly one account directory inside its own container. The account identifiers still differed after removing the storage suffix. The observer used file ownership metadata without opening the databases. The MCP servers read these observations through their registrations. The desktop clients did not authenticate the registrations.

- Each server exposed nine read tools and returned only its own account tag and instance. Crossed registration documents were rejected in both directions without changing either registration.
- Empty test conversation labels exercised routing without granting access to actual chats. All 128 concurrent requests matched the intended scope, 64 per account. Foreign instances, handles and resource reads failed. Crossed cursors returned a scope gap with no events.
- Reversing MCP startup order preserved the account mapping and invalidated previous handles. Disabling one temporary profile left the other usable. When one registration went unrefreshed for 63 seconds, its routes expired. A fresh observation restored access with a new handle.
- Without a snapshot, both readers declined content requests. With only a foreign account binding in an empty test directory, all eight requests returned `snapshot_mismatch`. No history, credentials or messages were copied into the test profiles.

## Account-bound session totals

On 2026-12-13 the [counts-only MCP tool](COMPANION.md#session-totals-for-one-account) read an existing session snapshot for the original Mac client. The sync record's device, inode, size and modification time matched the source active in that client. The test observed three snapshot versions without initiating synchronization. The clients stayed open, with one distinct active local source each.

For each version, two temporary stdio processes exposed one read-only tool each. Sixteen reads on the matching side agreed with the CLI and a separate aggregate query. The other process deliberately paired the second source with the first output. All sixteen reads and its CLI check returned `snapshot_mismatch` without totals. Both servers rejected caller-supplied account choices. Changing a temporary config stopped its own reader. No conversation names, message previews, private paths or real counts belong in this record.

The tested configuration had no independent session snapshot for the second client. Neither window exposed a usable row count or a numeric system badge. No conclusion about its unread count is possible. [Synthetic regression tests](../tests/companion/test_session_counts.py) cover two successful independent readers, unavailable and empty results, permission changes, untrusted files, writer contention and changed sources.

The full suite passed 1,470 tests with warnings treated as errors on Python 3.13. The 48 counts and window tests passed on Python 3.10–3.14. Two temporary readers using the locally built wheel verified independent synthetic totals and denied access after removing the selected configuration. No user configuration, installation or release changed.

## Independent second session source

On 2026-12-13 both original processes still held distinct session stores. Only the first source matched an existing local sync record. The second store lacked the standard plaintext SQLite header. The [owner command](COMPANION.md#session-totals-for-one-account) bound that source to a new private directory. The eleven configured storage locations were disjoint across accounts. No credential, message content or native database copy was imported.

Two launches of the second stdio reader returned the correct source file timestamp on all 16 calls and refused six caller attempts to change accounts, override configuration or refresh. Its destination stayed empty. The reader correctly reported `awaiting_snapshot` with no totals. The [tests](../tests/companion/test_session_counts.py) verified a crossed publication is rejected and a subsequent matching empty publication produces real zeros without a reader restart. That transition has only been exercised with synthetic data.

In a parallel check, the first reader returned verified local totals eight times. The second reader ran from the locally built wheel and returned `awaiting_snapshot` eight times. Neither the daily config nor the second workspace changed during these reads. The 247 companion, maintenance and sanitization tests passed on Python 3.13 with warnings as errors. The 32 count and isolation tests passed across Python 3.10–3.14.

## One-time visible list check

On 2026-12-13 a separate owner-authorized check matched the second running Mac application to its pinned session source. An in-memory observation covered only the avatar and badge strip of the selected window. Two consecutive measurements agreed. The observer used row geometry and red markers without recognizing text, saving images, scrolling or selecting a conversation.

The separate [visible list tool](TOOLS.md#visible-list-observation) returned the same bounded observation twice and refused refresh, account and capture arguments. The live client test ended before expiration. A separate synthetic stdio test confirmed the reader withheld both counts after 30 seconds. The temporary sampler was removed. There is no standing authorization or automatic publisher.

This establishes a source for visible list observations only. It cannot rule out offscreen or muted conversations. The second account still has no verified session snapshot.

## Two-account live read, sync, and send-bridge readiness

On 2026-12-13 the owner authorized advancing the second running Mac account through live local decryption, real-time sync, everyday dual MCP wiring, and send-bridge verification without stealing desktop focus via GUI clicks.

- **Non-sudo LLDB initial memory scan (`wechat-mcp keys -m lldb`).** Added an initial readable-writable region scan (`_scan_initial_memory`) to `src/wechat_mcp/crypto/lldb_keys.py` matching both raw keyspec strings and WCDB XOR-masked SQLCipher 4 `codec_ctx` headers before entering breakpoint wait. Against the live second WeChat 4.2.1 (270604) process, `wechat-mcp keys -m lldb` extracted and HMAC-verified all 19 SQLCipher databases plus two V2 DAT image keys in 14 seconds without `sudo` or restarting either desktop client.
- **Independent snapshot & real-time `kqueue` sync.** `wechat-mcp sync` decrypted all 19 databases for the second account into its isolated private directory (`0` failed). `wechat-mcp doctor` passed `overall=ok` (19/19 HMAC verified). A separate per-account LaunchAgent (`sync --watch`) started cleanly and recorded incremental live sync cycles without touching the original account's snapshot or daemon.
- **Bidirectional session totals & isolation.** `wechat-mcp companion session-counts` returned `state=observed` on both accounts with distinct totals matching their own stores, and returned `state=unavailable` (`code=snapshot_mismatch`) in both crossed directions when sources and snapshots were swapped.
- **Dual everyday MCP access.** Two concurrent `wechat-mcp mcp --core-only` stdio sessions served all 38 core tools independently for both accounts, resolving each other's conversation, reading messages/context, searching, and preserving `wechat_core_events` cursor deduplication across server reconnects. Adding and toggling the second named T3 MCP entry (`wechat-b`) left the existing `wechat` entry intact.
- **Durable copy & zero-focus send readiness.** A signature-verified durable copy of the second bundle passed `codesign --verify --deep --strict` while leaving the live session untouched. Against a local loopback `wechat-send-bridge` instance, `wechat-mcp send` proved end-to-end `OutboundLedger` dispatch, duplicate-key deduplication (single upstream send), fail-closed allowlist blocking, and MCP `wechat_core_operation_get` / `wechat_core_reconcile` readback. Official Tencent iLink Bot (`https://ilinkai.weixin.qq.com/ilink/bot/get_bot_qrcode?bot_type=3`) was verified reachable (`HTTP 200` with live QR payload) as the zero-focus-stealing background transport for WeChat 4.2+.

- **Zero-focus bidirectional live iLink send & receive (both accounts).** After the owner completed QR login for two distinct official Tencent iLink Bots, two isolated background `wechat-send-bridge` daemons (`BRIDGE_TRANSPORT=ilink`, `ILINK_POLL=1`, separate loopback ports, SQLite state stores, and per-account REST APIs) were launched with per-account allowlists. Both accounts answered `/stats` over official iLink with their own isolated local counts, cached `context_token`s, and then passed live proactive background `wechat-mcp send` deliveries (`state=sent`, `attempts=1`) with duplicate-key deduplication (no second send), bidirectional cross-account allowlist rejection, and decrypted local snapshot readback confirming arrival — all without GUI clicks or desktop focus stealing.

### Limits

- Restarting the second desktop client from the durable bundle to verify post-restart session persistence was deferred so the active logged-in window is not interrupted or forced through phone re-confirmation.
- Official iLink Bot covers 1:1 bot chat and owner commands without focus stealing; arbitrary personal friend-to-friend or group sends remain outside iLink's protocol scope.

## Native acceptance still required

Post-restart login survival for the durable second copy remains to be checked at the next deliberate restart. Native quote references, attachments, installation and distribution remain separate decisions.

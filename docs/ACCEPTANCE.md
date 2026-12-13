# Offline acceptance

These checks cover P0 through P7. They authorize no real client, account, external send, deployment or release. Run in a disposable home with no inherited credentials, no real WeChat data or configuration, and only fixture-owned loopback services. Never point a test at a daily bridge, account, client, runtime directory or ledger.

## P0 — research gates

| Gate | Reproduction | Required observation |
| --- | --- | --- |
| Inventory | Check the tagged sources in [the matrix](FEATURE_MATRIX.md) against each domain, ID and acceptance column | Every public outcome is grouped under a stable ID. Product limits and existing local alternatives stay visible |
| Account binding | `test_claim_identity_includes_scope_mode_and_reference` and `test_quote_does_not_confuse_local_id_with_source_server_id` | Changing or dropping the actor cannot reuse a scoped claim. A different account does not flush the queued work |
| Message identity | Same quote test and `test_same_text_does_not_confirm_or_expose_body` | Distinct sources sharing text remain distinct. Unsupported quote intent fails closed |
| Media | `tests/test_media.py::test_media_manager_end_to_end` | Simulate a missing cache file, recheck after its return and inspect actual source, variant and size. A missing resource does not trigger acquisition |
| Evidence limits | [Feasibility](FEASIBILITY.md) and [decisions](DECISIONS.md) | Identify what a future client experiment must independently prove, including what would stop it |

## P1 — invariants

| Gate | Fault or action | Required observation |
| --- | --- | --- |
| Adapter contract | Legacy success, explicit stage, HTTP 202, unknown state, malformed or conflicting response, command failure, dropped connection | Preserve known results. Ambiguity cannot become a successful send or an automatic retry. Run the 26,880-case envelope test and command conflict cases |
| Identity | Reuse the key with a different target, exact body, actor, draft mode or reference | No second call. Changing request identity conflicts |
| Concurrency | Competing threads, replay a dispatch token, close and reopen the process | One operation and at most one external call per claimed attempt |
| Initial persistence | Fail insertion of an attempt | The transport is never entered and no partial claim survives |
| Crash recovery | Terminate a process after claim, abandon one item mid-flush, expire an active lease | Unknown effects remain quarantined. Unclaimed neighbors can still run |
| Final persistence | Fail one commit, then keep storage unavailable | Retry receipt storage only. A durable claim remains when the final result cannot be saved |
| Approvals | Pause, decline, approve, time out or return an unexpected ID | No direct resend of bridge holds. Decisions on linked holds cannot be submitted twice |
| Local evidence | Older matches, another sender, identical texts, wrong server ID, missing scope, excluded session, time skew and duplicate proofs | Only an exact allowed match can set local confirmation. No extra attempts, quota or delivery claims |
| Migration | Open an old SQLite file twice with pending, sent, active, expired and held rows | Stable IDs and preserved history. Quarantine expired claims. Require explicit account and target binding for eligible unbound rows, then a fresh approval. Never fabricate previous proof |
| Public API | Restart a real FastMCP stdio subprocess with a synthetic HTTP adapter for submitted, unknown and dropped responses | Same key and operation ID, exactly one fixture POST per case. Only the matching outbound ID permits independent confirmation |
| Compatibility | Existing policy, stage, queue, approval, rate, privacy and disabled-mode tests plus integration map | Existing 48/38 tool profiles and unconfigured zero-write behavior remain intact |

The fault-injection cases live in [operation tests](../tests/test_operation_receipts.py). The [stdio test](../tests/test_receipt_stdio.py) creates an isolated server on an OS-assigned loopback port, uses fixture data only and shuts it down after the test. The [bridge tests](../tests/test_bridge_client_and_queue.py) use synthetic local responses.

## P2 — connection profiles

The [profile and queue tests](../tests/companion/test_connections.py), [SDK transport tests](../tests/companion/test_transports.py) and [subscription tests](../tests/companion/test_subscriptions.py) cover the following gates. The two-account test runs two independent server processes with separate Swift children. The synthetic snapshots share the same conversation ID and contain different markers.

| Matrix | Reproduction | Required observation |
| --- | --- | --- |
| READ01 | Create two contacts with the same name. Request one candidate, then revoke one conversation and apply the privacy filter | Ties remain ambiguous despite pagination. Only permitted stable identifiers are returned. Exact IDs distinguish the two contacts |
| SYS02 | Initialize with the SDK, cancel an in-flight event wait, reconnect, fill all 32 session slots, rotate the token and issue DELETE | The session stays usable after cancellation. Rotation releases the old slots. Wrong origin, host, token and credential changes are rejected. No session IDs in server logs |
| SYS03 | Launch the printed stdio configuration from a clean home. Try missing, unreadable and invalid profile options | No secret in the snippet. No fallback to a daily account. Distinguish missing helper, permission loss and incompatible version |
| SYS04 | Start the Swift executable with a private directory descriptor. Exercise the handshake, wrong boot ID, unsupported version, inactive entries and an oversized frame | Accept only protocol 1, account-scoped observations and bounded frames. No write command |
| SYS05 | Read the same session ID on two profiles. Exchange credentials and cursors. Revoke one profile and inspect both snapshots and logs | Only the owning marker is returned. Disabling one account leaves the other available. Swapped snapshots fail before a read |
| SYS06 | Make two instances eligible, select one explicitly, then change login generation and interrupt the child process | No implicit switch. Old handles expire. Same-login cursors survive reconnection. Snapshot reads remain available during a companion outage |
| SYS09 | Publish consecutive events and a trimmed tail. Close a subscriber during setup, unsubscribe, interrupt and recover, then revoke during a slow notification | Resume at the next event or surface a gap. No orphan subscriber or stale hint. A revoked stream cannot silently follow a new login |
| SYS11 | Withhold write, change policy before and after claim, interrupt a policy read and expire a lease. Queue 101 obsolete intents before one permitted item. Revoke media separately | No write without permission. Only a current, unexpired preflight can defer. No automatic release on regrant or queue starvation. Permitted history reads continue |

## P3 — targeted messages

The four read checks exercise the actual reader. The nine write checks exercise the [action sandbox](MESSAGE_ACTIONS.md) only. They cannot establish native client support. The separate live gate below remains open.

| ID | Offline test | Required observation |
| --- | --- | --- |
| READ02 | Compare the allowed session page against a fixture session table, then revoke one chat | Unread count, preview and last activity agree. Hidden rows do not affect pagination |
| READ03 | Put equal timestamps, sort sequences and local IDs in 12 shards. Page in both directions and read a context. Try empty intervals and an unreadable shard | All IDs appear in order. An empty interval counts zero. Sparse file numbers preserve author identity. Incomplete or duplicate references fail closed |
| READ04 | Combine keyword, conversation, sender, message type and inclusive time filters | Excluded contacts and nonmatching rows never appear. Filtered counts agree across shards and never load message bodies |
| READ08 | Read cards, locations, links, apps, music, Channels, quotes, forwarded bundles and malformed input | Stable message and parent identifiers survive compact formatting. Unknown structures get a bounded fallback |
| MSG02 | Quote the second of two identical messages on each of two synthetic profiles. Change the parent in independent local evidence | Only the chosen parent can pass. No downgrade to plain text. A different target, author or parent cannot confirm |
| MSG03 | Quote the same parent with an image and video. Change the persisted attachment | Verify the selected source and the stored bytes separately. Incomplete evidence stays unknown |
| MSG04 | Mention one of two equally named group members in plain text and a reply, then remove that member after preview | Only the exact member ID is eligible. Refresh membership before applying |
| MSG05 | Apply PNG and MP4 fixtures. Try an audio-only container and mismatched media | Recheck the allowed local file and verify the stored media against the selected conversation |
| MSG06 | Delete, link, replace, edit or enlarge the selected file after preview | Reject before persisting any simulated message |
| MSG07 | Remove a saved sticker but keep identical bytes under another name | Require the exact saved item |
| MSG09 | Mark one conversation read and separately advance its source snapshot | The second conversation stays unchanged. The new head invalidates the prior operation |
| MSG10 | Recall one of two matching outgoing messages, try another author and expire the selected item | Only the selected, eligible synthetic message changes |
| MSG11 | Favorite an exact local reference with missing attachment bytes | Read back the correct favorite and the resource gap. Do not fetch or claim the missing data |

Keep MSG01's stage and submission semantics. Verify one operation survives concurrent MCP processes, a worker exit before or after fixture commit, lost acknowledgements and reopen. Confirm that profile changes cannot release a previous preview. Normal tools, HTTP transports and registered profiles must never expose the simulator.

### Native acceptance still required

Only a separately authorized, supported integration could prove actual login identity, exact native quote selection, native attachments, member resolution, draft placement or a client-side mutation. Require a distinct observation for each outcome. Reject ambiguous targeting, missing evidence and unsupported builds. Never substitute a simulator receipt for any of these checks.

## P4 — media jobs

Run [the media tests](../tests/media_jobs) against private, generated profiles. The six L rows cover local behavior. For the eight C rows, the private publisher supplies deterministic evidence for the implementation contract. A client acquisition, saved collection or transcript needs separate native acceptance.

| ID | Exercise | Required result |
| --- | --- | --- |
| SYS10 | Race two workers, cancel with work in flight, disconnect the helper, interrupt a paged transcript and a file save, reopen the store | One committed batch per position. Restart continues or returns a terminal receipt. Cancellation and expiry leave no published or staged files |
| READ06 | Query text, an attachment name and a favorite across permitted rooms. Exclude the sender and narrow the profile | Every hit retains source identifiers. Suppressed items cannot affect returned pages |
| READ07 | Parse TXT, JSONL and Markdown with tied timestamps, multiline text, private strings and optional media | Preserve the same chronological order, redact private fields and distinguish unavailable media from present bytes |
| MED01 | Select normal, thumbnail, preview and original with missing or undersized HD candidates | Report the actual variant. Never certify a fallback as an original |
| MED02 | Export a cached file and a video container | Compare unchanged bytes, size and SHA-256 with independent fixture expectations |
| MED03 | Inspect a missing original or attachment, authorize its exact request once, reopen the new cache entry | Missing authority or stale identity fails. Only the authorized matching bytes become readable |
| MED04 | Delay arrival, expire or cancel the job, change the source before commit | No publication after cancellation, timeout, changed message, mismatched bytes or late replacement |
| MED05 | Assign distinct individual and group limits, constrain free space and race two budget consumers | Apply per-type rules and total budget. Retry paused work only while the original rule still permits it |
| MED06 | Read a 200 ms synthetic voice as a WAV artifact and disable the decoder | Check 3,200 mono frames at 16 kHz. Report an unavailable codec without an artifact |
| MED07 | Read supplied, locally produced and absent transcripts | Retain separate origins and avoid implicit transcription |
| MED08 | Page a large sticker library and inspect a duplicate, missing item and animated preview | Mark duplicate content across pages. Keep missing bytes distinct from a usable preview |
| MED09 | Export one, selected or all stickers. Corrupt or truncate a GIF | Verify frame data, preserve animation and report failures by item |
| MED10 | Export a note and selected attachments, change the revision, supply ambiguous names or lengths | Bind the document, revision and item index. Refuse ambiguous or inconsistent hints |
| MED11 | Give a note image and video different limits. Change disk or grant conditions between items | Evaluate each item independently and recheck the rule before committing bytes |

### Native acceptance still required

A supported adapter would need an independently observed new artifact with an exact actor, login, message or note revision, variant and byte proof. The live client must corroborate transcript and sticker origins and cancellation behavior. Keep native download tools unavailable until then. A fixture cache hit or a local HD filename cannot satisfy this gate.

## P5 — social workspace

The [social guide](SOCIAL.md) lists the read surface and the synthetic changes. The [coverage check](../tests/social/test_contract.py) ties the 33 IDs below to behavioral tests. L covers local projections, U covers the terminal picker, and W and C/W cover private rehearsals only.

| ID | Offline exercise | Evidence required |
| --- | --- | --- |
| READ05 | Query typed and untyped directories | Separate people, groups, official and service accounts. Report unsupported sections explicitly |
| MSG08 | Share a card with a friend and a group | Bind the contact and destination separately. Reject a changed recipient |
| MSG12 | Pin and unpin a group message | Verify role and exact message. Reject another room’s ID and changed content |
| PPL01 | Search and page homonyms in Chinese and English | Require a row choice and recheck the page. Keep empty groups and missing fields distinct |
| PPL02 | Look up optional and sensitive fields | Return only requested, observed details. Keep phone and email out of default responses |
| PPL03 | Page visible labels and members | Count distinct visible IDs, including empty labels. Respect exclusions before counting |
| PPL04 | Create, rename and remove a label | Reject equivalent names and stale deletion. Verify the final absence |
| PPL05 | Add or remove members, including a 100-person batch | Refuse duplicates and 101 entries. Preserve mixed and fully skipped outcomes |
| PPL06 | Set and clear one remark | Verify the chosen identity and re-read the edited field |
| PPL07 | Toggle chat-only and both Moments directions separately | Read back each policy and verify the others remain unchanged |
| PPL08 | Star, unstar, block and unblock | Check each revision, conflict and visibility change |
| PPL09 | Inspect incoming requests and accept one | Check subject, request, revision and expiry again at commit |
| PPL10 | Rehearse a direct or group-based request | Confirm exact greeting and roster. Block a second key while an outcome remains uncertain |
| PPL11 | Remove a friend with an explicit history choice | Check friendship, updated labels and a separately computed history digest |
| GRP01 | Search members by name, ID, alias and pinyin | Preserve owner, admin, member and unknown roles. Filter aliases before paging |
| GRP02 | Find shared groups with a non-friend | Require both members on the visible roster, then narrow the allowlist |
| GRP03 | Invite or remove a mixed batch | Confirm the member set. Keep invitations pending and protect owners and self |
| GRP04 | Read a sample code and rename a group | Require membership and media access. Reject expired samples and re-read the group name |
| GRP05 | Edit a plain announcement | Refuse a rich announcement and a stale revision |
| GRP06 | Change join approval and personal preferences | Repeat the role check. Preserve unrelated values and update the personal alias |
| GRP07 | Leave an ordinary group | Protect the owner. Remove membership and independently verify retained history |
| MOM01 | Read a timeline and an album | Identify the account, snapshot age and gaps. Apply the author filter before paging |
| MOM02 | Read post details and media slots | Keep missing metadata distinct. Restrict location, like identities and entire reply chains |
| MOM03 | Export by time or count with optional media | Check the manifest, ZIP entries, byte digests, incomplete items and revoked handle |
| MOM04 | Like and unlike | Verify the actor’s membership and keep all other likes |
| MOM05 | Comment and reply | Bind a visible parent and author. Stop if the parent disappears |
| MOM06 | Rehearse text, photos and a video | Confirm resolved audience, labels and mentions. Refuse substitutions and mixed media |
| MOM07 | Delete an owned post | Reject another author. Re-read absence and return the original receipt on replay |
| NOTE01 | Combine favorite text, kind and label filters | Return only the intersection of visible results |
| NOTE02 | Read a note with ordered slots | Preserve missing entries and reject a stale revision when reading bytes |
| NOTE03 | Create a note, then edit the text | Retain file order and hashes. Stop if content or an attachment changed |
| NOTE04 | Delete a note after an intervening edit | Reject the old confirmation and verify absence following fresh approval |
| NOTE05 | Share one note with one friend | Check both identities and revision. Reject a group, multiple recipients or substitution |

[Recovery tests](../tests/social/test_recovery.py) race independent connections and exit at three points around a commit. A reservation alone proves no success. Confirm only by reconstructing the expected state after commit. After expiry and in the absence of an outcome, require the original unchanged fixture or, for a friendship request, a continuous series of verified unrelated changes covering every intervening revision. Keep incomplete or conflicting evidence in `unknown`. The same key is never applied a second time.

[Stdio checks](../tests/social/test_stdio.py) start isolated workers from the generated configuration. Race two confirmations for each of the 28 change kinds. Require one attempt, ordered readback of nine generated photos and identical receipts after restart. Verify that the default profile still lists nine tools, read-only tools work on a generated registered copy, two accounts cannot exchange confirmations, the older catalogs work alongside the new one, and no MCP tool accepts a save path.

### Native acceptance still required

The QR image carries inert fixture text. All relationship changes, card and note sharing, pins, group edits, interactions and post publication stop at private fixture records. Until an exact client, identity, role, recipient set, user decision and independent readback can be established for each action, keep native capabilities unavailable. The desktop surface has its own P6 checks.

## P6 — desktop workspace

The [desktop guide](DESKTOP.md) describes the two-account run and the owner review path. The [coverage test](../tests/desk/test_contract.py) binds each of the 25 frozen entries to a behavioral case. Local and user-interface cases cover this project's private workspace. W cases end at a synthetic receipt. X remains excluded.

| ID | Exercise | Pass condition |
| --- | --- | --- |
| MSG13 | Repeat text or voice in place and forward voice | Show both identities and the representation. Reject changed content, a substitute file and a different repeat target |
| GRP08 | Take two complete rosters, then introduce a gap, rollback or ambiguous order | Emit one local alert per departed visible member, support a custom message and profile lookup, and establish a new baseline after a gap |
| GRP09 | Swap roles and change both badge colors | Show the current roles in text even with badges off |
| AUTO01 | Apply DM, group, default, sender and peer rules | Exclusions, ownership and automated origins win. Each account has its own configuration and cursor |
| AUTO02 | Share, clone, split, enable, reorder, remove and undo | Shared edits propagate. Copies diverge. The visible priority order determines the first match. Re-enabling cannot reopen prior work |
| AUTO03 | Supply text, individual and group mentions and taps with overlapping callbacks | One event yields at most one operation and one decision. Reusing an ID for different content fails |
| AUTO04 | Exercise every match mode, exclusions, Unicode, keyword combinations and invalid expressions | Reject invalid rules and stop on unavailable matching. Shell syntax and unapproved template fields never execute |
| AUTO05 | Rotate independent peer cursors and randomly choose among enabled candidates | Skip disabled items and preserve positions across restart. Dry runs leave positions unchanged |
| AUTO06 | Interleave three workers and interrupt an ordered two-part rehearsal | Verify one fixture effect per part. Hold the first uncertain part and inspect existing evidence only |
| AUTO07 | Apply a peer override, random delay, midnight and daylight transitions | Check occurrence, intake, due time and execution. Enforce per-peer spacing and skip outside the permitted hours |
| AUTO08 | Search and filter, then clear selected decisions | Exclude message text. Keep consumed event identities and rehearsal receipts isolated by login |
| REC01 | Observe self and peer messages, recall tips and disappearance | Distinguish retained evidence, a lone tip and a missing snapshot. Never reconstruct from a later message |
| REC02 | Exercise all 16 kinds independently | Retain only selected kinds. Keep unknown types distinct and prevent their forwarding |
| REC03 | Deny a conversation or sender and replace the grant | Purge disallowed content and dependent drafts. Do not echo a denied source. Unreadable policy blocks collection |
| REC04 | Mask, hide, unhide, expire and delete | Hidden content and related notices stay out of normal results. Restore only under current scope. Honor badge, color, template and hint choices |
| REC05 | Inspect a recall alert and open the profile | Only the owner sees the visible subject. Locking clears the displayed content, reader and review |
| REC06 | Forward retained content by source, target and type | Validate all three again. Keep links, videos, channels, quotes and bundles distinct |
| PAY01 | Record arrivals and outcomes for packets and transfers | Keep missing outcomes unknown and amounts masked by default. No claim, payment, transfer or system notification |
| PAY02 | Combine title and text templates, chat overrides, exclusions, quiet hours, account pause and forwarding | Apply the effective scope and account pause. Only a separately confirmed amount-free demo reminder may be rehearsed |
| PAY03 | Receive two currencies, duplicate evidence and selective deletion | Require a documented receipt and integer minor units for each sum. Never reuse a retired transaction or proof |
| UI01 | Switch English and Chinese, themes, prefix, menu and sender templates | Preview, review and reset appearance. Long and missing display names keep their exact identities. Verify menu actions and accessible lock controls |
| UI02 | Change avatar style, time labels and pin placement | Apply to the workspace after confirmation. Preserve other settings on appearance reset |
| UI03 | Toggle Search, Games, Channels and Mini programs | Update only the local sidebar and discovery filters. No client changes or external launches |
| UI04 | Label posts and choose different chat and Moments mute preferences | Preserve unclassified items. Decode a silent demo clip in each local player and inspect its initial mute state independently |
| UI06 | Import, enable and disable exact domains for articles and sites | Reject invalid links. Distinguish browser handoff, local text in a side panel and a separate reader. Count only explicit selections and store no URL path or query |

Run the [window checks](DESKTOP.md#verify-the-window) in a private temporary directory. The Swift tests cover late replies, revoked views, activation review and numeric types. Use two accounts with overlapping contact IDs and verify that stale controls, login generations and confirmation values cannot cross between them. Screen-reader usability, native actions, a real message source, remote sites and client compatibility require separate evidence.

## Local account isolation

Run [the two-worker checks](../tests/test_media_isolation.py) and [configuration comparisons](../tests/maintenance/test_isolation.py) with a private temporary home. Start two stdio workers using synthetic accounts with identical media names. Repeat after restarting in reverse order. Check actual bytes and the stability of prior results, including when both workers inherit the same export override. A missing source cannot cause a search for another account. A changed file or directory after filtering must not be exported.

For the optional [storage check](MAINTENANCE.md#compare-two-storage-configurations), explicit disjoint paths pass. Shared defaults, conflicting overrides, nested locations, existing aliases and inputs that change during validation must stop a strict check. Check that the command neither creates stores nor prints paths or account identifiers. This proves local behavior only. Native dual login requires separate evidence.

## P7 — maintenance and packaging

| ID | Local owner outcome | Required observation |
| --- | --- | --- |
| UI07 | Inspect versions, compare a release, diagnose startup and review cleanup in the CLI and the bilingual desktop | A blank home remains blank. Distinguish a stale record, malformed input, failed check, metadata warning and blocked registration. Only exact, fresh approvals clear eligible files. Preserve the operation ledger and user assets. |

Use the [maintenance guide](MAINTENANCE.md) and [offline checks](../tests/maintenance). The frozen matrix assigns one product outcome to P7. The build checks also exercise earlier contracts.

| Gate | Reproduction | Required observation |
| --- | --- | --- |
| Local checks | Use no profile, then a desktop demo. Try a mismatched version, disabled policy, stale generation and wrong store | Report only the requested scope. Fail strict checks on any warning. Leave existing registrations, configurations and journals intact. Never substitute another login |
| Release source | Compare supplied JSON, cached records and an in-memory HTTPS double. Deny the request in CI, offline mode and offscreen verification | The fixed project URL, draft flag, stable version and length must validate. Reject redirects and never install. Preserve an unrecognized record and suppress its background refresh |
| Cache identity | Review once, replace the file, race two confirmations, switch windows, revoke access, interrupt publication and rebuild | Reject links, custom cleanup roots, stale plans and unmarked helpers. Confirm only the reviewed files. Reopen an unchanged `unknown` operation and its one attempt without dispatch |
| Build inputs | Build from a clean Git commit. Check source members against Git, verify the wheel against the extracted sources and test both Swift components | No ignored files. Both CLI entry points, receipt imports, package metadata, project versions and protocol reports agree. Use only the temporary wheel environment |
| Two registrations | Load the same logical contact on two generated accounts. Reopen both and compare the exact registrations. Test four SDK catalogs and revoke one profile | Catalogs contain 9, 17, 44 and 52 tools with the expected combinations. No maintenance tools. Reject both crossed identities and stale generations. The other profile stays ready |
| Native window | Use only demo inputs with `--verify-ui` | Check 32 rendered windows across two languages, six maintenance views, contrast, menu routing, real lock control activations and a decodable silent sample. No clipboard, user cache, approval or live alert required |
| Readback | Retain the printed report digest separately. Change a file, add an extra member, drop an observation or change a gate in a synthetic kit | Reject all altered kits. A successful check verifies the local bytes. Keep native client support unverified and installation and distribution unauthorized |

## Native window observation

Keep the [window check](COMPANION.md#native-window-check) outside the offline kit's live scope. Use [synthetic Swift observations](../desktop/Tests/WeChatDeskTests/WindowSurveyTests.swift) and a [fake desktop on the real MCP protocol](../tests/companion/test_window_status.py) in automated tests. A main window plus a dialog must remain one instance. Missing permissions must omit window totals. A disappearing process, a reused process ID with a new launch time or changed window counts must prevent a stable report.

Only on an explicitly authorized desktop, compare the owner CLI and the isolated one-tool MCP response. Neither source can mark an account logged in, change a registration or confirm receipt. A future dual-login check needs separate evidence of both signed-in actors, simultaneous operation on the same desktop and correct routing after account changes. Preserve any failed observation. Do not retry launches, request a login or send test messages as part of this check.

## Runbook

Use a pre-provisioned test environment with the project and development dependencies. Run commands from the checkout root. The full suite includes a debugger syntax test targeting the system `true` executable on macOS. It must never be pointed at the client.

```sh
python -m pytest -q -W error tests/companion
python -m pytest -q -W error tests/messaging
python -m pytest -q -W error tests/media_jobs
python -m pytest -q -W error tests/social
python -m pytest -q -W error tests/desk
python -m pytest -q -W error tests/maintenance
python -m pytest -q tests/test_operation_receipts.py tests/test_receipt_stdio.py
python -m pytest -q tests/test_send.py tests/test_send_policy.py tests/test_reply_pipeline.py tests/test_bridge_client_and_queue.py tests/test_mcp_tools.py tests/test_media.py
python -m pytest -q -W error tests
uvx --offline ruff check src tests tools
git diff --check
uv lock --offline --check
python -m tools.offline_kit build
```

On macOS the P2 suite builds the local dependency-free Swift package under the pytest scratch directory. It uses temporary owner-only profiles and OS-assigned loopback ports. The [quick start](COMPANION.md#try-it-without-a-wechat-account) also covers a separate optimized build. With the helper absent, check a local conversation and verify that instance discovery remains unavailable. Native cases require the macOS toolchain. A platform skip is never acceptance for that platform.

On macOS, follow the [project verification map](../.agents/skills/verify-wechat-mcp/features/README.md) in isolated mode. Run `launch`, `doctor`, `drive --feature all` and `cleanup` with one unique run ID, including cleanup on failure. Keep the separate host audit disabled. Confirm the ephemeral processes stopped, and keep only scrubbed proof outside the checkout. For packaging, verify all receipt modules load from the built wheel and the CLI leaves a blank home empty. The macOS kit check needs a clean Git checkout. The source archive carries the local Swift programs, tests, guides, build scripts and dependency lock. Rechecking a saved kit needs only the [readback command](MAINTENANCE.md#verify-a-local-build).

## What a pass means

A pass validates synthetic data paths and local state transitions. It cannot prove client compatibility, native quoting, remote download, downstream idempotency, power-loss tolerance, visibility to a recipient or authorization for any further action.

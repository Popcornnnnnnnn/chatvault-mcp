# Offline acceptance

These checks cover P0 through P2. They authorize no real client, account, external send, deployment or release. Run in a disposable home with no inherited credentials, no real WeChat data or configuration, and only fixture-owned loopback services. Never point a test at a daily bridge, account, client, runtime directory or ledger.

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

## Runbook

Use a pre-provisioned test environment with the project and development dependencies. Run commands from the checkout root. The full suite includes a debugger syntax test targeting the system `true` executable on macOS. It must never be pointed at the client.

```sh
python -m pytest -q -W error tests/companion
python -m pytest -q tests/test_operation_receipts.py tests/test_receipt_stdio.py
python -m pytest -q tests/test_send.py tests/test_send_policy.py tests/test_reply_pipeline.py tests/test_bridge_client_and_queue.py tests/test_mcp_tools.py tests/test_media.py
python -m pytest -q -W error tests
uvx --offline ruff check src tests
git diff --check
uv build --offline --out-dir "$(mktemp -d)"
```

On macOS the P2 suite builds the local dependency-free Swift package under the pytest scratch directory. It uses temporary owner-only profiles and OS-assigned loopback ports. The [quick start](COMPANION.md#try-it-without-a-wechat-account) also covers a separate optimized build. With the helper absent, check a local conversation and verify that instance discovery remains unavailable. Native cases require the macOS toolchain. A platform skip is never acceptance for that platform.

On macOS, follow the [project verification map](../.agents/skills/verify-wechat-mcp/features/README.md) in isolated mode. Run `launch`, `doctor`, `drive --feature all` and `cleanup` with one unique run ID, including cleanup on failure. Keep the separate host audit disabled. Confirm the ephemeral processes stopped, and keep only scrubbed proof outside the checkout. For packaging, verify all receipt modules load from the built wheel and the CLI leaves a blank home empty.

## What a pass means

A pass validates synthetic data paths and local state transitions. It cannot prove client compatibility, native quoting, remote download, downstream idempotency, power-loss tolerance, visibility to a recipient or authorization for any further action.

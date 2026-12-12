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

## Next decision

P2 starts with capability discovery for an authorized test profile, plus a read-only connection prototype. Require exact account, instance, login generation and conversation evidence before enabling any write. Keep existing local reads usable without a companion. A new project phase, client testing, publication and installation each need their own scope. No native integration, client change, account action or release is included in P0/P1.

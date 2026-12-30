# Local workflow runner

Use `chatvault-mcp workflow` to review order changes before exporting them to JSONL or CSV. Only **execute** can publish an export. Messages can propose, revise or cancel a change. They cannot approve one. No model, network service, webhook, send queue or live account is needed.

## Try the synthetic examples

From the repository root with the CLI installed, use a fresh, private directory. The example needs a POSIX shell. On Windows, pass the same group options directly before each command.

```sh
work=$(mktemp -d)
run_workflow() {
  chatvault-mcp workflow --rules docs/workflow/rules.json --workspace "$work" "$@"
}
run_workflow evaluate --input docs/workflow/events.jsonl --dry-run
run_workflow evaluate --input docs/workflow/events.jsonl
run_workflow list
```

The [events](workflow/events.jsonl) follow two [rules](workflow/rules.json).

* A buyer asks for yesterday's quantity, a color change and a new quote. A correction replaces 500 with 600. The first proposal closes as `failed` with reason `superseded`. The second retains both evidence references and changes blue to black, 300 to 600 and quote version 3 to 4.
* A planner changes a packing quantity from 40 to 80. Only messages containing `PK-02` from the configured sender and session match this rule.

Copy the **preview** IDs from `list`. Review the diff and proposed destination before using the separate approval and execution commands.

```sh
order='prop-480c51f79a65fe5e10f8c1a3'
packing='prop-567be635e96c7a88c33c7342'
run_workflow show "$order"
run_workflow dry-run "$order"
run_workflow approve "$order" --approver ops_owner
run_workflow execute "$order"
run_workflow execute "$order"
cat "$work/orders.jsonl"  # one row, revision 2

run_workflow dry-run "$packing"
run_workflow reject "$packing" --approver reviewer_b
```

To exercise CSV in a fresh workspace, use `approve` followed by `execute` for the packing ID in place of the rejection. The output is `packing.csv`. A rejected ID stays closed, including after input replay. All successful commands print JSON. Errors exit nonzero.

## Review pending changes

Use `review` for a bounded, read-only view of pending previews and approvals before deciding. It shows each proposal's before/after values and field changes, destination adapter, target and output file, expected and resulting revision, evidence references, and whether it is a compensation or an ordinary change. Stale rows, export mismatches and multiple pending proposals for the same adapter and target are flagged; proposals competing for one row can each become stale after another executes. `--limit` defaults to 20 and accepts 1–100. The result reports `total` and `truncated`. For each visible row with competing proposals, `row_conflicts` counts all contenders but lists only IDs in the result. A proposal is marked `fresh` only if no conflict was detected in this snapshot. An interrupted export blocks other changes until recovery. Review never writes the ledger, exports or locks and grants no approval.

```sh
run_workflow review
run_workflow review --limit 1
```

## Reverse an applied change

After the order example, run `compensate` with the **applied** ID. It saves a new preview with the exact inverse diff. Review the new ID before approving it.

```sh
run_workflow compensate "$order"
undo='prop-7b3e6e3cfaace166e85b0f25'
run_workflow dry-run "$undo"
run_workflow approve "$undo" --approver reviewer_b
run_workflow execute "$undo"
run_workflow show "$order"
```

The original approval does not carry over. Execution appends revision 3 with the original values (300, blue, quote version 3). Revision 2, its receipt, message evidence and approval history remain intact. The new proposal's `operation` evidence points to the original ID and proposal digest. Messages cannot revise or cancel a compensation. Use `reject` to close it.

The target must still match the applied revision and all its fields, and the export must match the ledger. The runner checks at proposal creation, approval, dry-run and execution. A later revision fails even if the values have changed back. Reject any stale preview or approval and review the latest change separately. Repeating `compensate` returns the same decision for an applied or rejected compensation. Retrying `execute` never appends another copy.

## Configure and evaluate

Pass `--rules FILE` and optionally `--workspace DIR` **before** the subcommand. The default workspace is `.chatvault-workflow` beside the rules. Use a dedicated directory per account and ruleset. ChatVault restricts directory and file permissions on POSIX. Keep rules, inputs and workspace outside version control.

* `approvers` is a nonempty allowlist of local reviewer labels. `min_confidence` defaults to 0.6. A reviewer label is self-declared. Restrict OS access to trusted operators. Anyone who can edit the workspace can change its contents.
* `adapters` maps names to objects with `type` equal to `jsonl` or `csv`. Names use 2–64 lowercase letters, digits, hyphens or underscores, starting with a letter or digit. The runner owns `<name>.<type>` under the workspace. No arbitrary paths or executable plug-ins are loaded.
* Each rule has a unique `target`, an `adapter` name, exact `session` and `sender` IDs, optional case-sensitive `contains`, and an `initial` order snapshot at revision 1. All matching rules run. Include routing text in corrections and cancellations too. Use non-sensitive labels for targets and reviewers.
* Provide integer `quantity` (1–1,000,000). Optional fields are `color`, `size`, `unit_price`, `quote_status` and `quote_version`. The deterministic Chinese parser supports quantity, color and requote changes. Set both quote fields to enable requotes. `yesterday_quantity` supplies a fixed reference for “昨天的数量”. No calendar lookup occurs. Review ambiguous or negated language manually.
* Changed rules are refused against an existing ledger. Restore the original rules to finish pending work, or start a separate workspace with the correct opening balances. Deduplication applies within one workspace.

### JSON or JSONL

Use `evaluate --input FILE` for a UTF-8 object, array or one object per line. Provide stable string IDs and nonempty text. An optional `timestamp` is Unix seconds. The runner processes **file order**, so supply oldest first. These explicit inputs are caller-selected and do not consult archive hide-lists.

```json
{"message_id":"m4","session":"sample-sales","sender":"buyer_a","text":"数量改成750"}
```

Repeated matching events with the same target, session and message ID return the stored decision. Changed evidence for an existing ID aborts evaluation. Invalid input or a policy violation aborts the whole batch without committing any proposals. `evaluate --dry-run` simulates the batch without creating or updating the workspace.

### Existing decrypted archive

Use an explicit decrypted directory containing message shards. The optional global `--config` selects ChatVault privacy settings. The command reads existing data without syncing or decrypting anything.

```sh
chatvault-mcp --config archive.json workflow --rules rules.json --workspace review-workspace \
  evaluate --db-dir decrypted --since 1796083200 --until 1796169599 --dry-run
```

`--since` is required. Both bounds are inclusive Unix seconds. Only text messages from configured sessions are considered, in chronological order per session. ChatVault applies session and sender exclusions before matching. Messages lacking a resolved sender, content or stable identifier are skipped. The scan accepts at most 1,000 text messages per session before privacy filtering. Narrow the window if it overflows. Use one stable archive per workspace. Moving messages between shards or reimporting with new local IDs can change their identity.

## Decisions and recovery

* `review` reports pending previews and approvals with freshness and conflicts without approving or writing anything. `show ID` includes before/after values, diff, evidence hashes, approval, audit and receipt. The ledger stores business fields and hashed message, session and sender references. Original message bodies are omitted. Hashes can be linkable. Protect the ledger and exports as sensitive business data.
* `dry-run ID` checks preconditions and previews a pending row without approving or writing it. `approve` accepts a preview. `reject` closes a preview or revokes an unexecuted approval. A correction also invalidates an earlier approval and requires fresh review. A cancellation closes the prior proposal. A `needs_clarification` notice cannot execute and leaves any earlier pending change in place. Reject that change if it should be withdrawn.
* `execute ID` checks approval, policy, expected revision, before values and the previous export. Each row contains the proposal ID, target, resulting revision and full new state. CSV has a header and the union of fields configured for that adapter. Later changes use the last applied state. Re-executing an applied ID returns its receipt without rewriting the export.
* Writers share a workspace lock. The runner saves an execution marker in `ledger.json` before atomically replacing the export. If interrupted, find `interrupted: true` in `list` and retry **the same ID**. It can finish from the exact previous file or acknowledge the exact new file. Other mutations wait for recovery. If an export diverges, preserve the files and reconcile against a trusted backup. Never edit the ledger or delete the lock to force a retry.
* This is a small local queue. The ledger and exports are read and rewritten as whole files. Avoid external writers. Compensation only appends a local correction. It cannot reverse downstream actions taken from an earlier export. Future ERP, Excel, Calendar or MCP integrations should implement the [adapter contract](../src/chatvault_mcp/workflow/adapters.py) with destination-specific idempotency and reconciliation. The local file recovery check only applies to these byte-for-byte exports.

See the [original spike](WORKFLOW_SPIKE.md) for parser examples and the in-memory rollback model.

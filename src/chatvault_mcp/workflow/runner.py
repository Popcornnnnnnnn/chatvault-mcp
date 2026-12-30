# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Durable approval queue for a single local workflow workspace."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Iterable, Iterator, Literal

from pydantic import BaseModel, ConfigDict

from chatvault_mcp.private_files import cross_process_file_lock, private_output, reject_path_symlinks
from chatvault_mcp.workflow.adapters import AdapterError, ConflictError
from chatvault_mcp.workflow.files import FileAdapter
from chatvault_mcp.workflow.ledger import (
    AuditEvent,
    ExecutionLedger,
    ExecutionState,
    LedgerError,
    LedgerRecord,
    record_projection,
)
from chatvault_mcp.workflow.model import ActionProposal, seal_proposal
from chatvault_mcp.workflow.parser import ProposalBook, message_evidence
from chatvault_mcp.workflow.policy import PolicyError, WorkflowPolicy
from chatvault_mcp.workflow.sources import Event, Rules, digest


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    rules_hash: str
    records: tuple[LedgerRecord, ...] = ()
    audit: tuple[AuditEvent, ...] = ()
    executing: str | None = None


@contextmanager
def workspace(directory: Path, rules: Rules, *, write: bool) -> Iterator[Runner]:
    """Serialize mutations. Read-only commands use the last atomically published snapshot."""
    path = reject_path_symlinks(directory / "ledger.json")
    if (
        write
        and not path.exists()
        and path.parent.exists()
        and any(p.name not in {".ledger.json.lock", "ledger.json"} for p in path.parent.iterdir())
    ):
        raise LedgerError("Choose an empty dedicated workflow directory.")
    with cross_process_file_lock(path) if write else nullcontext():
        reject_path_symlinks(path)
        binding = digest(rules.model_dump())
        stored = Snapshot.model_validate_json(path.read_bytes()) if path.exists() else Snapshot(rules_hash=binding)
        if stored.rules_hash != binding:
            raise LedgerError("Rules changed. Restore the original rules or use a new workspace.")
        runner = Runner(path, rules, stored)
        yield runner
        if write:
            runner.save()


class Runner:
    def __init__(self, path: Path, rules: Rules, stored: Snapshot):
        self.path = path
        self.rules = rules
        self.stored = stored
        policy = WorkflowPolicy(
            allowed_adapters=frozenset(rules.adapters),
            allowed_approvers=frozenset(rules.approvers),
            min_confidence=rules.min_confidence,
        )
        self.adapters = {}
        self.by_id = {record.idempotency_key: record for record in stored.records}
        applied = [event.key for event in stored.audit if event.event == "applied"]
        if len(set(applied)) != len(applied) or set(applied) != {
            key for key, record in self.by_id.items() if record.state == ExecutionState.APPLIED
        }:
            raise LedgerError("Invalid execution history.")
        for name, spec in rules.adapters.items():
            initial = {r.target: r.initial for r in rules.rules if r.adapter == name}
            history = [self.by_id[key].proposal for key in applied if self.by_id[key].proposal.adapter == name]
            self.adapters[name] = FileAdapter(name, path.parent / f"{name}.{spec.type}", initial, history)
        self.ledger = ExecutionLedger(policy=policy, adapters=self.adapters, records=stored.records, audit=stored.audit)
        latest = {e.key: e.state for e in stored.audit}
        approvals = {(e.key, e.actor) for e in stored.audit if e.event == "approved"}
        for key, record in self.by_id.items():
            proposal = record.proposal
            if key != proposal.proposal_id or proposal.adapter not in self.adapters:
                raise LedgerError("Invalid proposal identity.")
            source = proposal.evidence[0]
            if source.kind == "operation" and proposal != self._compensation(source.ref_id):
                raise LedgerError("Invalid compensation binding.")
            if record.state in (ExecutionState.APPROVED, ExecutionState.APPLIED):
                policy.validate_approver(record.approver)
                if (key, record.approver) not in approvals:
                    raise LedgerError("Missing approval history.")
            if latest.get(key) != record.state.value:
                raise LedgerError("Ledger does not match audit history.")

    def save(self) -> None:
        records, audit = self.ledger.snapshot()
        if not self.stored.executing and len(audit) == len(self.stored.audit):
            return
        self.stored.records, self.stored.audit = records, audit
        with private_output(self.path) as output:
            output.write(self.stored.model_dump_json().encode("utf-8"))

    def _check_idle(self, resume: str | None = None) -> None:
        if self.stored.executing is not None and self.stored.executing != resume:
            raise LedgerError("Interrupted execution. Run list, then execute the interrupted proposal first.")

    def evaluate(self, events: Iterable[Event]) -> dict:
        self._check_idle()
        seen = {
            r.proposal.evidence[0].ref_id: r for r in self.by_id.values() if r.proposal.evidence[0].kind == "message"
        }
        book = ProposalBook(
            record.proposal
            for record in seen.values()
            if record.state in (ExecutionState.PREVIEW, ExecutionState.APPROVED)
        )
        matched = {}
        scanned = duplicates = 0
        for event in events:
            scanned += 1
            for rule in self.rules.rules:
                if not rule.matches(event):
                    continue
                message = event.message(rule.target)
                record = seen.get(message.message_id)
                if record is not None:
                    if record.proposal.evidence[0] != message_evidence(message):
                        raise LedgerError("Message ID reused with different evidence.")
                    duplicates += 1
                else:
                    current = self.adapters[rule.adapter].read(rule.target)
                    result = book.ingest(
                        message,
                        adapter=rule.adapter,
                        target=rule.target,
                        current_fields=current.fields,
                        revision=current.revision,
                        yesterday_orders=[{"quantity": rule.yesterday_quantity}] if rule.yesterday_quantity else (),
                    )
                    proposal = result.proposal
                    for old in result.superseded:
                        self.ledger.mark_superseded(old.proposal_id, by=proposal.proposal_id)
                    if proposal.status == "preview":
                        record = self.ledger.preview(proposal, proposal.proposal_id)
                    else:
                        record = self.ledger.notice(proposal)
                    seen[message.message_id] = record
                    self.by_id[proposal.proposal_id] = record
                matched[record.idempotency_key] = record
        return {
            "scanned": scanned,
            "duplicates": duplicates,
            "proposals": [self.summary(r) for r in matched.values()],
        }

    def summary(self, record: LedgerRecord) -> dict:
        view = record_projection(record)
        keys = ("proposal_id", "state", "reason", "adapter", "target", "summary")
        return {**{k: view[k] for k in keys}, "interrupted": record.idempotency_key == self.stored.executing}

    def review(self, *, limit: int = 20) -> dict:
        """Return a bounded, read-only review of pending previews and approvals."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise LedgerError("Review limit must be between 1 and 100.")
        pending = [
            record
            for record in self.by_id.values()
            if record.state in (ExecutionState.PREVIEW, ExecutionState.APPROVED)
        ]
        rows: dict[tuple[str, str], list[str]] = {}
        for record in pending:
            proposal = record.proposal
            rows.setdefault((proposal.adapter, proposal.target), []).append(record.idempotency_key)
        row_conflicts = [
            {"adapter": adapter, "target": target, "proposal_ids": ids}
            for (adapter, target), ids in rows.items()
            if len(ids) > 1
        ]
        items = []
        for record in pending[:limit]:
            proposal = record.proposal
            view = record_projection(record)
            adapter = self.adapters[proposal.adapter]
            is_compensation = proposal.evidence[0].kind == "operation"
            conflicts: list[str] = []
            freshness = "fresh"
            try:
                self.ledger.policy.validate_proposal(proposal)
            except PolicyError:
                conflicts.append("policy_invalid")
                freshness = "invalid"
            current = adapter.read(proposal.target)
            if (
                current.revision != proposal.preconditions.expected_revision
                or current.fields != proposal.pre_state
            ):
                conflicts.append("stale")
                freshness = "stale"
            try:
                adapter.check(proposal, recovering=self.stored.executing == record.idempotency_key)
            except ConflictError as exc:
                if "stale" in str(exc):
                    if "stale" not in conflicts:
                        conflicts.append("stale")
                    if freshness == "fresh":
                        freshness = "stale"
                else:
                    conflicts.append("export_conflict")
                    freshness = "conflict"
            except AdapterError:
                conflicts.append("adapter_conflict")
                freshness = "conflict"
            same_row = [
                key
                for key in rows[proposal.adapter, proposal.target]
                if key != record.idempotency_key
            ]
            if same_row:
                conflicts.append("same_row")
            output = adapter.path.name
            items.append(
                {
                    **view,
                    "kind": "compensation" if is_compensation else "ordinary",
                    "compensation": is_compensation,
                    "destination": {
                        "adapter": proposal.adapter,
                        "target": proposal.target,
                        "output": output,
                    },
                    "output": output,
                    "revision": proposal.preconditions.expected_revision + 1,
                    "expected_revision": proposal.preconditions.expected_revision,
                    "changes": view["diff"],
                    "before": view["pre_state"],
                    "after": view["post_state"],
                    "fresh": freshness == "fresh" and "same_row" not in conflicts,
                    "freshness": freshness,
                    "conflicts": conflicts,
                    "same_row_proposals": same_row,
                }
            )
        return {
            "limit": limit,
            "total": len(pending),
            "truncated": len(pending) > len(items),
            "proposals": items,
            "row_conflicts": row_conflicts,
        }

    def show(self, key: str) -> dict:
        record = self.by_id.get(key)
        if record is None:
            raise LedgerError("Unknown proposal.")
        view = record_projection(record)
        if record.reason == "superseded":
            replacement = next((r for r in self.by_id.values() if r.proposal.supersedes == key), None)
            if replacement is not None:
                view.update(
                    proposal_status="superseded", superseded_by=replacement.idempotency_key, requires_confirmation=False
                )
        return {
            **view,
            "output": self.adapters[record.proposal.adapter].path.name,
            "interrupted": key == self.stored.executing,
            "audit": [e for e in self.ledger.audit_log() if e["proposal_id"] == key],
        }

    def _compensation(self, key: str) -> ActionProposal:
        record = self.by_id.get(key)
        if (
            record is None
            or record.state != ExecutionState.APPLIED
            or record.receipt.get("adapter") != record.proposal.adapter
        ):
            raise LedgerError("Compensation requires an applied proposal with a matching receipt.")
        original = record.proposal
        return seal_proposal(
            {
                "intent": original.intent,
                "adapter": original.adapter,
                "target": original.target,
                "summary": f"Compensate {key} on {original.target}",
                "preconditions": {
                    "expected_revision": original.preconditions.expected_revision + 1,
                    "expected_fields": original.post_state,
                },
                "pre_state": original.post_state,
                "post_state": original.pre_state,
                "diff": [{"field": c.field, "before": c.after, "after": c.before} for c in original.diff],
                "evidence": [{"kind": "operation", "ref_id": key, "sha256": record.request_hash}],
                "confidence": original.confidence,
            }
        )

    def compensate(self, key: str) -> dict:
        self._check_idle()
        proposal = self._compensation(key)
        existing = self.by_id.get(proposal.proposal_id)
        if existing is None or existing.state in (ExecutionState.PREVIEW, ExecutionState.APPROVED):
            self.adapters[proposal.adapter].check(proposal, recovering=False)
        self.by_id[proposal.proposal_id] = self.ledger.preview(proposal, proposal.proposal_id)
        return self.show(proposal.proposal_id)

    def decide(self, key: str, actor: str, *, reject: bool) -> dict:
        self._check_idle()
        if reject:
            self.ledger.reject(key, actor)
        else:
            record = self.by_id.get(key)
            if (
                record
                and record.state in (ExecutionState.PREVIEW, ExecutionState.APPROVED)
                and record.proposal.evidence[0].kind == "operation"
            ):
                self.adapters[record.proposal.adapter].check(record.proposal, recovering=False)
            self.ledger.approve(key, actor)
        return self.show(key)

    def execute(self, key: str, *, dry_run: bool) -> dict:
        self._check_idle(resume=key)
        record = self.by_id.get(key)
        if record is None:
            raise LedgerError("Unknown proposal.")
        if record.state == ExecutionState.APPLIED:
            return self.show(key)
        if record.state != ExecutionState.APPROVED and not (dry_run and record.state == ExecutionState.PREVIEW):
            raise LedgerError(f"Cannot execute from {record.state.value}. Explicit approval required.")
        proposal = record.proposal
        self.ledger.policy.validate_proposal(proposal)
        adapter = self.adapters[proposal.adapter]
        adapter.check(proposal, recovering=self.stored.executing == key)
        if dry_run:
            return {**self.show(key), "would_write": adapter.row(proposal)}
        # Save intent before publication. If the process dies, only this key may
        # resume, and only against the exact old or already-published export.
        self.stored.executing = key
        self.save()
        result = self.ledger.apply(key)
        if result.state != ExecutionState.APPLIED:
            raise LedgerError("Export unconfirmed. Check the output and retry execute with the same ID.")
        self.stored.executing = None
        return self.show(key)

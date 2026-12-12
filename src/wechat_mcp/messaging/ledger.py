# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Action reservations isolated from the deliverable queue and every real transport."""

from __future__ import annotations

import hmac
import secrets
import sqlite3
import time
from typing import Any

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.messaging.model import Intent, Plan, Target, digest
from wechat_mcp.messaging.workspace import Workspace

PREVIEW_TTL = 300
LEASE = 30


def confirmation(row: sqlite3.Row) -> str:
    return digest("confirm-simulation.v1", row["operation_id"], row["request_hash"], row["plan_hash"])


def projection(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "operation_id": row["operation_id"],
        "action": row["action"],
        "state": row["state"],
        "attempts": int(row["attempt_id"] is not None),
        "retry_unknown": False,
        "receipt": {
            "reason": row["reason"],
            "initial_uncertainty": row["uncertainty"],
            "last_observation": row["observation"],
            "checked_at": row["checked"],
            "fixture_verified": row["verified"] is not None,
            "simulated_message_id": row["result_id"],
            "missing_resources": bool(row["missing_resources"]) if row["missing_resources"] is not None else None,
        },
    }


class ActionLedger:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace

    def _lookup(self, db: sqlite3.Connection, target: Target, key: str) -> sqlite3.Row | None:
        key_hash = digest(self.workspace.profile.scope_id, key)
        row = db.execute("SELECT * FROM operations WHERE key_hash=?", (key_hash,)).fetchone()
        if row is None:
            return None
        if row["target_hash"] != digest(target.session, target.instance, target.generation):
            raise ConnectionProblem("operation_not_found")
        elapsed = time.time() - row["started"] if row["state"] == "applying" else None
        if elapsed is not None and not 0 <= elapsed < LEASE:
            db.execute(
                """UPDATE operations SET state='unknown', reason='lease_expired',
                       uncertainty='lease_expired', finished=? WHERE key_hash=? AND state='applying'""",
                (time.time(), key_hash),
            )
            row = db.execute("SELECT * FROM operations WHERE key_hash=?", (key_hash,)).fetchone()
        return row

    def get(self, target: Target, key: str) -> sqlite3.Row | None:
        with self.workspace.open("operations", write=True) as db:
            return self._lookup(db, target, key)

    @staticmethod
    def match(intent: Intent, row: sqlite3.Row) -> None:
        if row["request_hash"] != intent.fingerprint():
            raise ConnectionProblem("intent_conflict")

    def preview(self, plan: Plan) -> sqlite3.Row:
        item = plan.intent
        with self.workspace.open("operations", write=True) as db:
            row = self._lookup(db, item, item.idempotency_key)
            if row is not None:
                self.match(item, row)
                if row["state"] == "previewed" and row["plan_hash"] != plan.fingerprint():
                    raise ConnectionProblem("stale_preview")
                return row
            db.execute(
                """INSERT INTO operations (operation_id,key_hash,target_hash,request_hash,plan_hash,
                         proof_hash,stream,action,draft,state,reason,created)
                         VALUES (?,?,?,?,?,?,?,?,?,'previewed','review_required',?)""",
                (
                    secrets.token_hex(16),
                    digest(self.workspace.profile.scope_id, item.idempotency_key),
                    digest(item.session, item.instance, item.generation),
                    item.fingerprint(),
                    plan.fingerprint(),
                    digest(plan.expected()),
                    plan.stream,
                    item.action,
                    item.draft_only,
                    time.time(),
                ),
            )
            return self._lookup(db, item, item.idempotency_key)

    def claim(self, intent: Intent, token: str) -> tuple[sqlite3.Row, bool]:
        """Only the caller winning this transaction can reach the synthetic client."""
        with self.workspace.open("operations", write=True) as db:
            row = self._lookup(db, intent, intent.idempotency_key)
            if row is None:
                raise ConnectionProblem("preview_required")
            self.match(intent, row)
            if not hmac.compare_digest(confirmation(row), token):
                raise ConnectionProblem("wrong_confirmation")
            if row["state"] != "previewed":
                return row, False
            now = time.time()
            expired = not 0 <= now - row["created"] < PREVIEW_TTL
            if expired:
                db.execute(
                    "UPDATE operations SET state='rejected',reason='preview_expired',finished=? WHERE operation_id=?",
                    (now, row["operation_id"]),
                )
            else:
                db.execute(
                    """UPDATE operations SET state='applying', reason='in_flight',attempt_id=?,started=?
                              WHERE operation_id=? AND state='previewed'""",
                    (secrets.token_hex(16), now, row["operation_id"]),
                )
            return self._lookup(db, intent, intent.idempotency_key), not expired

    def finish(
        self,
        claimed: sqlite3.Row,
        reason: str,
        *,
        proof: tuple[str, str | None, bool] | None = None,
        rejected: bool = False,
    ) -> sqlite3.Row:
        """A verified readback can resolve uncertainty. An adapter response alone never does."""
        if rejected and proof is not None:
            raise ConnectionProblem("conflicting_outcome")
        with self.workspace.open("operations", write=True) as db:
            row = db.execute("SELECT * FROM operations WHERE operation_id=?", (claimed["operation_id"],)).fetchone()
            if not row or row["attempt_id"] != claimed["attempt_id"] or not row["attempt_id"]:
                raise ConnectionProblem("stale_attempt")
            if row["state"] not in ("applying", "unknown"):
                return row
            state = "rejected" if rejected else "unknown"
            result_id = missing = verified = None
            now = time.time()
            if proof is not None:
                if hmac.compare_digest(proof[0], row["proof_hash"]):
                    state = "staged" if row["draft"] else "simulated"
                    reason = "fixture_readback"
                    verified = now
                    result_id, missing = proof[1:]
                else:
                    reason = "evidence_mismatch"
            if proof is not None or reason == "not_observed":
                db.execute(
                    "UPDATE operations SET observation=?, checked=? WHERE operation_id=?",
                    (reason, now, row["operation_id"]),
                )
            if row["state"] == "unknown" and verified is None:
                # Retain the cause of uncertainty separately from the most recent observation.
                return db.execute("SELECT * FROM operations WHERE operation_id=?", (row["operation_id"],)).fetchone()
            db.execute(
                """UPDATE operations SET state=?,reason=?,finished=?,verified=?,result_id=?,missing_resources=?,
                          uncertainty=COALESCE(uncertainty,?)
                          WHERE operation_id=? AND attempt_id=?""",
                (
                    state,
                    reason,
                    now,
                    verified,
                    result_id,
                    missing,
                    reason if state == "unknown" else None,
                    row["operation_id"],
                    row["attempt_id"],
                ),
            )
            return db.execute("SELECT * FROM operations WHERE operation_id=?", (row["operation_id"],)).fetchone()

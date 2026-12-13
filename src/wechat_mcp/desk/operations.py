# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One explicit rehearsal step per ordered part. Reservations are never reclaimed."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3

from wechat_mcp.companion.profile import ConnectionProblem, Identifier
from wechat_mcp.desk.parts import content
from wechat_mcp.desk.store import Session, Store, encoded
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.messaging.model import digest
from wechat_mcp.social.scope import require


def grant(ctx: Session, action: str, source: str, sender: str, destination: str) -> str:
    ctx.peer(source, sender)
    ctx.target(destination)
    inputs = []
    for identity in sorted({source, sender, destination, ctx.actor}):
        item = ctx.person(identity)
        inputs.append(item.model_dump())
        if item.kind == "group":
            inputs.append(ctx.view.group(identity).model_dump())
    if action == "rule":
        inputs.extend([ctx.config.schedule.model_dump(), ctx.config.book.model_dump()])
    elif action == "forward_payment":
        inputs.append(ctx.config.payments.model_dump())
    else:
        inputs.append(ctx.config.recalls.model_dump())
    return digest(ctx.scope, action, inputs)


def _proof(id_: str, position: int, destination: str, kind: str, payload: str, raw: bytes) -> str:
    return digest(id_, position, destination, kind, payload, hashlib.sha256(raw).hexdigest())


def queue(
    ctx: Session,
    key: str,
    action: str,
    source: str,
    sender: str,
    destination: str,
    ref: str,
    due: int,
    parts: list[dict],
    binding: str | None = None,
) -> str:
    require(ctx.demo and parts, "synthetic_profile_required")
    op = "desk-" + ctx.key("operation", key)[:32]
    stamp = grant(ctx, action, source, sender, destination)
    ctx.db.execute(
        """INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            op,
            ctx.scope,
            ctx.revision,
            action,
            source,
            sender,
            destination,
            ref,
            binding,
            stamp,
            due,
            ctx.now,
            int(any(p["asset"] for p in parts)),
            "queued",
            "awaiting_step",
            len(parts),
        ),
    )
    for n, item in enumerate(parts):
        body = encoded(item)
        expected = _proof(op, n, destination, item["kind"], body, content(ctx, item))
        ctx.db.execute("INSERT INTO parts VALUES(?,?,?,?,?,'pending',NULL)", (op, n, item["kind"], body, expected))
    return op


def lookup(ctx: Session, op: str):
    row = ctx.db.execute("SELECT * FROM operations WHERE id=? AND scope=?", (op, ctx.scope)).fetchone()
    require(
        row and ctx.visible(row["source"], row["sender"]) and ctx.visible(row["destination"]), "operation_unavailable"
    )
    return row


def receipt(ctx: Session, op: str) -> dict:
    row = lookup(ctx, op)
    parts = ctx.db.execute("SELECT position,kind,state FROM parts WHERE operation=? ORDER BY position", (op,))
    return {
        "operation_id": op,
        "action": row["action"],
        "state": row["state"],
        "due_at": row["due"],
        "reason": "stale_grant" if not row["grant_hash"] and row["reason"] == "reserved" else row["reason"],
        "parts": [dict(r) for r in parts],
        "retry_unknown": False,
        "fixture_verified": row["state"] == "simulated",
        "destination": row["destination"],
    }


def affected(ctx: Session, actions: set[str], refs: set[str]) -> list[tuple]:
    """Bind collateral effects to the preview, including partial and uncertain operations."""
    if not actions and not refs:
        return []
    rows = ctx.db.execute(
        "SELECT id,scope,action,ref,state,reason,grant_hash FROM operations WHERE state!='retired' ORDER BY id"
    )
    return [
        (r["id"], r["state"], r["reason"], r["grant_hash"])
        for r in rows
        if r["ref"] in refs
        or (
            r["scope"] == ctx.scope
            and r["action"] in actions
            and r["state"] in ("queued", "unknown")
            and r["grant_hash"]
        )
    ]


def invalidate(ctx: Session, changes: list[tuple]) -> None:
    # Re-enabling a rule cannot make an old reservation valid again. A committed
    # effect can still be corroborated, but no further part may be applied.
    for op, state, _, _ in changes:
        if state == "unknown":
            ctx.db.execute("UPDATE operations SET grant_hash=NULL WHERE id=? AND state='unknown'", (op,))
        elif state == "queued":
            ctx.db.execute(
                "UPDATE operations SET state='blocked',reason='stale_grant',grant_hash=NULL WHERE id=? AND state='queued'",
                (op,),
            )
            ctx.db.execute("UPDATE parts SET state='blocked' WHERE operation=? AND state='pending'", (op,))


def cancel_content(ctx: Session, ref: str) -> None:
    # Forget dependent bytes and drafts. Keep the consumed key and ordinal / state evidence.
    for row in ctx.db.execute("SELECT id FROM operations WHERE ref=?", (ref,)).fetchall():
        op = row["id"]
        ctx.db.execute("DELETE FROM effects WHERE operation=?", (op,))
        ctx.db.execute(
            """UPDATE parts SET payload=NULL,expected=NULL,
            state=CASE WHEN state='pending' THEN 'blocked' ELSE state END WHERE operation=?""",
            (op,),
        )
        ctx.db.execute("UPDATE operations SET state='retired',reason='source_deleted' WHERE id=?", (op,))


class Operations:
    def __init__(self, store: Store):
        self.store = store

    @staticmethod
    def _check(ctx, row):
        require(ctx.demo, "synthetic_profile_required")
        require(ctx.now >= row["due"], "not_due")
        if row["media"]:
            require(ctx.view.scope.media, "media_required")
        require(
            row["grant_hash"] == grant(ctx, row["action"], row["source"], row["sender"], row["destination"]),
            "stale_grant",
        )
        from wechat_mcp.desk.activity import validate_source

        validate_source(ctx, row)

    def _reserve(self, login, op):
        with self.store.open(login, write=True, media=None) as ctx:
            row = lookup(ctx, op)
            if row["state"] != "queued" or ctx.now < row["due"]:
                return None, receipt(ctx, op)
            part = require(
                ctx.db.execute(
                    """SELECT * FROM parts WHERE operation=? AND state!='simulated'
                             ORDER BY position LIMIT 1""",
                    (op,),
                ).fetchone(),
                "incomplete_operation",
            )
            require(part["state"] == "pending", "incomplete_operation")
            try:
                self._check(ctx, row)
                content(ctx, json.loads(part["payload"]))
            except ConnectionProblem as exc:
                ctx.db.execute("UPDATE operations SET state='blocked',reason=? WHERE id=?", (exc.code, op))
                ctx.db.execute("UPDATE parts SET state='blocked' WHERE operation=? AND state='pending'", (op,))
                return None, receipt(ctx, op)
            claim = secrets.token_hex(16)
            ctx.db.execute(
                "UPDATE parts SET state='unknown',attempt=? WHERE operation=? AND position=?",
                (claim, op, part["position"]),
            )
            ctx.db.execute("UPDATE operations SET state='unknown',reason='reserved' WHERE id=?", (op,))
            return claim, receipt(ctx, op)

    def _apply(self, login, op, claim):
        with self.store.open(login, write=True, media=None) as ctx:
            row = lookup(ctx, op)
            require(row["state"] == "unknown" and row["reason"] == "reserved", "claim_lost")
            self._check(ctx, row)
            part = require(
                ctx.db.execute(
                    "SELECT * FROM parts WHERE operation=? AND attempt=? AND state='unknown'", (op, claim)
                ).fetchone(),
                "claim_lost",
            )
            raw = content(ctx, json.loads(part["payload"]))
            require(
                _proof(op, part["position"], row["destination"], part["kind"], part["payload"], raw)
                == part["expected"],
                "part_changed",
            )
            ctx.db.execute(
                "INSERT INTO effects VALUES(?,?,?,?,?,?,?)",
                (op, part["position"], claim, row["destination"], part["kind"], part["payload"], raw),
            )
            ctx.db.execute("UPDATE operations SET reason='awaiting_readback' WHERE id=?", (op,))

    @staticmethod
    def _verify(ctx, row):
        op = row["id"]
        part = ctx.db.execute("SELECT * FROM parts WHERE operation=? AND state='unknown'", (op,)).fetchone()
        if not part:
            return
        effect = ctx.db.execute(
            "SELECT * FROM effects WHERE operation=? AND position=?", (op, part["position"])
        ).fetchone()
        if not effect:
            return
        actual = _proof(
            op, effect["position"], effect["destination"], effect["kind"], effect["payload"], effect["content"]
        )
        if part["attempt"] != effect["attempt"] or part["expected"] != actual:
            ctx.db.execute("UPDATE operations SET reason='evidence_mismatch' WHERE id=?", (op,))
            return
        ctx.db.execute("UPDATE parts SET state='simulated' WHERE operation=? AND position=?", (op, part["position"]))
        if part["position"] + 1 == row["count"]:
            state, reason = "simulated", "readback_verified"
        elif not row["grant_hash"]:
            state, reason = "blocked", "stale_grant"
            ctx.db.execute("UPDATE parts SET state='blocked' WHERE operation=? AND state='pending'", (op,))
        else:
            state, reason = "queued", "part_verified"
        ctx.db.execute("UPDATE operations SET state=?,reason=? WHERE id=?", (state, reason, op))

    def get(self, login: Login, operation_id: Identifier, reconcile: bool = False) -> dict:
        with self.store.open(login, write=reconcile, media=None if reconcile else False) as ctx:
            row = lookup(ctx, operation_id)
            if reconcile and row["state"] == "unknown":
                require(ctx.demo and (not row["media"] or ctx.view.scope.media), "permission_denied")
                self._verify(ctx, row)
            return receipt(ctx, operation_id)

    def advance(self, login: Login, operation_id: Identifier, steps: int = 1) -> dict:
        require(type(steps) is int and 1 <= steps <= 8, "invalid_steps")
        for _ in range(steps):
            claim, result = self._reserve(login, operation_id)
            if not claim:
                return result
            try:
                self._apply(login, operation_id, claim)
                result = self.get(login, operation_id, reconcile=True)
            except (ConnectionProblem, sqlite3.Error, OSError, ValueError, LookupError):
                # Failure after reservation never grants another attempt. Recheck scope before disclosure.
                return self.get(login, operation_id)
            if result["state"] != "queued":
                break
        return result

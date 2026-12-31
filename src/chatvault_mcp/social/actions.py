# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Single-use confirmation and readback for reviewed social changes."""

from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.media_jobs.model import Login
from chatvault_mcp.messaging.model import Key, digest
from chatvault_mcp.social.command import configured_command, dispatch
from chatvault_mcp.social.intents import Approval, Request
from chatvault_mcp.social.plan import Plan, observe
from chatvault_mcp.social.scope import Access, require

TTL = 120


def _confirmation(row: sqlite3.Row) -> str:
    return digest("social-review.v1", row["id"], row["scope"], row["fingerprint"], row["plan"])


def _command_effect(outcomes: dict) -> bool:
    effect = outcomes.get("interaction") or outcomes.get("publication") or {}
    return isinstance(effect, dict) and effect.get("adapter") == "command"


def _receipt(row: sqlite3.Row) -> dict:
    outcomes = json.loads(row["outcomes"]) if row["outcomes"] else {}
    proof = outcomes if row["verified"] is not None else {}
    command = {}
    if row["reason"] == "command_unknown" or _command_effect(outcomes):
        command = {
            "adapter": "command",
            "external_dispatch": True if row["state"] == "dispatched" else None,
            "native_verified": proof.get("native_verified") is True,
        }
    expired = row["state"] == "previewed" and not _within_window(row)
    return {
        "operation_id": row["id"],
        "action": row["action"],
        "state": "expired" if expired else row["state"],
        "reason": "preview_expired" if expired else row["reason"],
        **({"expires_at": row["created"] + TTL} if row["state"] == "previewed" else {}),
        "retry_unknown": False,
        "attempts": int(row["applied"] is not None),
        "fixture_verified": row["verified"] is not None,
        "rollback_verified": row["state"] == "rejected"
        and row["reason"] in ("fixture_unchanged", "other_changes_verified"),
        "verified_at": row["verified"],
        "result_id": proof.get("result_id"),
        **command,
        **({"interaction": proof["interaction"]} if "interaction" in proof else {}),
        **({"publication": proof["publication"]} if "publication" in proof else {}),
        "items": proof.get("items", []),
        "history_preserved": bool(proof.get("history")),
    }


def _lookup(db, key: str, request: Request | None = None):
    row = db.execute("SELECT * FROM operations WHERE key_hash=?", (digest(key),)).fetchone()
    if row and request and request.fingerprint() != row["fingerprint"]:
        raise ConnectionProblem("intent_conflict")
    return row


def _within_window(row: sqlite3.Row) -> bool:
    return 0 <= time.time() - row["created"] < TTL


def _fresh(row: sqlite3.Row) -> None:
    require(_within_window(row), "preview_expired")


def _fixture_stamp(db: sqlite3.Connection) -> str:
    row = require(db.execute("SELECT revision,payload FROM fixture WHERE id=1").fetchone(), "fixture_missing")
    return digest(row["revision"], row["payload"])


def _rollback_proof(db: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """Only a fixture-only reservation can be disproved by local evidence."""
    if row["reason"] != "reserved" or row["outcomes"] is not None or time.time() < row["created"] + TTL:
        return None
    current = _fixture_stamp(db)
    if current == row["reserved_fixture"]:
        return "fixture_unchanged"
    if row["pending_subject"] is None:
        return None
    # An unrelated edit must not strand a friend request forever. Account for every revision
    # from reservation to now. Each edge needs its own committed outcome and verified readback.
    proof = db.execute(
        """WITH RECURSIVE chain(stamp) AS (
              SELECT ?
              UNION
              SELECT op.committed_fixture FROM operations op JOIN chain ON op.prior_fixture=chain.stamp
              WHERE op.scope=? AND op.id!=? AND op.pending_subject IS NOT ?
                AND op.state IN ('simulated','partial','dispatched') AND op.verified IS NOT NULL
                AND op.outcomes IS NOT NULL AND op.committed_fixture IS NOT NULL
           ) SELECT 1 FROM chain WHERE stamp=? LIMIT 1""",
        (row["reserved_fixture"], row["scope"], row["id"], row["pending_subject"], current),
    ).fetchone()
    return "other_changes_verified" if proof else None


def _prepare(plan: Plan) -> list[str] | None:
    from chatvault_mcp.social.groups import group_change
    from chatvault_mcp.social.people import people_change
    from chatvault_mcp.social.publishing import content_change

    if plan.change.kind.startswith("group_"):
        group_change(plan)
    elif plan.change.kind.startswith(("post_", "note_")):
        content_change(plan)
    else:
        people_change(plan)
    require(plan.records, "empty_change")
    if plan.request.moments_adapter == "command":
        argv = configured_command()
        scope = plan.before.scope
        plan.facts.update(account=scope.access.profile.tag(scope.account), command_fingerprint=digest(argv))
        return argv
    return None


class Actions:
    def __init__(self, access: Access):
        if not access.sandbox or not access.workspace:
            raise ConnectionProblem("social_sandbox_required")
        self.access = access
        self.store = access.workspace

    def preview(self, request: Request) -> dict:
        key = request.idempotency_key
        with (
            self.access.open(request.login, media=request.media, write=True) as scope,
            self.store.open(request.login, write=True) as db,
        ):
            row = _lookup(db, key, request)
            if row:
                require(row["scope"] == scope.identity, "scope_changed")
                if row["state"] != "previewed":
                    return _receipt(row)
                _fresh(row)
            operation = row["id"] if row else "soc-" + secrets.token_hex(16)
            created = row["created"] if row else time.time()
            plan = Plan(scope.load(db), request, operation, int(created))
            _prepare(plan)
            fingerprint, binding, expected = plan.hashes()
            if row:
                require(row["plan"] == fingerprint, "stale_preview")
            else:
                db.execute(
                    """INSERT INTO operations(id,key_hash,action,scope,media,fingerprint,plan,approval,
                        expected,created,state,reason) VALUES(?,?,?,?,?,?,?,?,?,?,'previewed','review_required')""",
                    (
                        operation,
                        digest(key),
                        request.change.kind,
                        scope.identity,
                        int(request.media),
                        request.fingerprint(),
                        fingerprint,
                        binding,
                        expected,
                        created,
                    ),
                )
                row = _lookup(db, key)
            scope.validate()
            _fresh(row)
            return {
                **_receipt(row),
                "confirmation": _confirmation(row),
                "preview": plan.preview(),
            }

    def _reserve(self, request: Request, approval: Approval) -> tuple[bool, sqlite3.Row]:
        key = request.idempotency_key
        with (
            self.access.open(request.login, media=request.media, write=True) as scope,
            self.store.open(request.login, write=True) as db,
        ):
            row = require(_lookup(db, key, request), "preview_required")
            require(row["scope"] == scope.identity, "scope_changed")
            require(
                approval.approved
                and hmac.compare_digest(approval.confirmation, _confirmation(row))
                and hmac.compare_digest(approval.binding(), row["approval"]),
                "wrong_confirmation",
            )
            if row["state"] != "previewed":
                return False, row
            _fresh(row)
            # Persist quarantine before handing the work to this process. No other process may apply it.
            pending = None
            if request.change.kind == "friend_request":
                pending = digest(self.store.profile.scope_id, request.change.subject)
                other = db.execute(
                    "SELECT 1 FROM operations WHERE state='unknown' AND pending_subject=?", (pending,)
                ).fetchone()
                require(not other, "pending_submission")
            # A crash after a UI click can leave the fixture untouched. Never infer rollback for this claim.
            reason = "command_unknown" if request.moments_adapter == "command" else "reserved"
            db.execute(
                """UPDATE operations SET state='unknown',reason=?,applied=?,pending_subject=?,
                   reserved_fixture=? WHERE id=?""",
                (reason, time.time(), pending, _fixture_stamp(db), row["id"]),
            )
            scope.validate()
            return True, _lookup(db, key)

    @contextmanager
    def _validated_claim(self, request: Request, claim: sqlite3.Row):
        with self.access.open(request.login, media=request.media, write=True) as scope:
            require(scope.identity == claim["scope"], "scope_changed")
            with self.store.open(request.login, write=True) as db:
                current = _lookup(db, request.idempotency_key, request)
                require(
                    current
                    and current["id"] == claim["id"]
                    and current["reason"] == claim["reason"]
                    and current["reason"] in ("reserved", "command_unknown")
                    and current["state"] == "unknown"
                    and current["outcomes"] is None,
                    "claim_lost",
                )
                _fresh(current)
                plan = Plan(scope.load(db), request, current["id"], int(current["created"]))
                argv = _prepare(plan)
                fingerprint, binding, expected = plan.hashes()
                require(
                    (fingerprint, binding, expected) == (claim["plan"], claim["approval"], claim["expected"]),
                    "stale_preview",
                )
                if argv:
                    scope.validate()
                    _fresh(current)
                yield db, scope, plan, argv

    def _apply(self, request: Request, claim: sqlite3.Row) -> None:
        started = False
        try:
            with self._validated_claim(request, claim) as (db, scope, plan, argv):
                evidence = plan.evidence()
                if argv:
                    started = True
                    verified = dispatch(argv, plan)
                    if verified is None:
                        return
                    # Keep the acknowledgement separate from the previewed fixture digest.
                    evidence["native_verified"] = verified
                # A fully skipped batch still needs item evidence but must not invalidate a snapshot.
                prior = committed = None
                if plan.data != plan.before.data:
                    prior = _fixture_stamp(db)
                    self.store.replace(db, plan.before.revision, plan.data)
                    committed = _fixture_stamp(db)
                db.execute(
                    """UPDATE operations SET reason='awaiting_readback',outcomes=?,
                       prior_fixture=?,committed_fixture=? WHERE id=?""",
                    (json.dumps(evidence, separators=(",", ":")), prior, committed, claim["id"]),
                )
                _fresh(claim)
                if request.change.kind == "friend_accept":
                    require(time.time() < plan.facts["expires"], "request_expired")
                scope.validate()
        except ConnectionProblem:
            # Scope or storage can change while the helper runs or during transaction cleanup.
            if not started:
                raise

    def _verify(self, scope, db, row) -> None:
        if row["outcomes"] is None:
            # Fence any delayed worker under the same exclusive writer lock.
            if reason := _rollback_proof(db, row):
                db.execute("UPDATE operations SET state='rejected',reason=? WHERE id=?", (reason, row["id"]))
            return
        evidence = json.loads(row["outcomes"])
        native = evidence.pop("native_verified", None)
        command = _command_effect(evidence)
        if command != isinstance(native, bool):
            db.execute("UPDATE operations SET reason='evidence_mismatch' WHERE id=?", (row["id"],))
            return
        view = scope.load(db)
        try:
            actual = observe(view, evidence)
            if not hmac.compare_digest(row["expected"], actual):
                db.execute("UPDATE operations SET reason='evidence_mismatch' WHERE id=?", (row["id"],))
                return
            if "interaction" in evidence:
                from chatvault_mcp.social.publishing import verify_interaction

                verify_interaction(view, evidence["interaction"])
            if "publication" in evidence:
                from chatvault_mcp.social.publishing import verify_publication

                verify_publication(view, evidence["publication"])
        except ConnectionProblem:
            db.execute("UPDATE operations SET reason='evidence_unavailable' WHERE id=?", (row["id"],))
            return
        results = [i["changed"] for i in evidence["items"]]
        state, reason = ("dispatched" if command else "simulated"), "readback_verified"
        if results and not all(results):
            state = "partial" if any(results) else "rejected"
            reason = "item_outcomes"
        db.execute(
            "UPDATE operations SET state=?,reason=?,verified=? WHERE id=?", (state, reason, time.time(), row["id"])
        )

    def get(self, login: Login, idempotency_key: Key, reconcile: bool = False) -> dict:
        self.access.profile.policy().check("read")
        with self.store.open(login) as db:
            original = require(_lookup(db, idempotency_key), "operation_unavailable")
        with self.access.open(login, media=bool(original["media"]), write=reconcile) as scope:
            require(scope.identity == original["scope"], "scope_changed")
            with self.store.open(login, write=reconcile) as db:
                row = require(_lookup(db, idempotency_key), "operation_unavailable")
                require(row["id"] == original["id"] and row["scope"] == scope.identity, "scope_changed")
                if reconcile and row["state"] == "unknown":
                    self._verify(scope, db, row)
                    row = _lookup(db, idempotency_key)
                scope.validate()
                return _receipt(row)

    def simulate(self, request: Request, approval: Approval) -> dict:
        winner, row = self._reserve(request, approval)
        if not winner:
            return _receipt(row)
        try:
            self._apply(request, row)
        except ConnectionProblem as exc:
            # Only a proven rollback can become a rejection. A committed change always has outcomes.
            with self.store.open(request.login, write=True) as db:
                db.execute(
                    """UPDATE operations SET state='rejected',reason=?
                              WHERE id=? AND state='unknown' AND outcomes IS NULL""",
                    (exc.code, row["id"]),
                )
        except (sqlite3.Error, OSError, ValueError, LookupError):
            return _receipt(row)
        try:
            return self.get(request.login, request.idempotency_key, reconcile=True)
        except ConnectionProblem:
            if request.moments_adapter != "command":
                raise
            # A revoked scope can prevent readback even after an external action.
            return _receipt(row)
        except (sqlite3.Error, OSError, ValueError, LookupError):
            return _receipt(row)

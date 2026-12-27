# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Preview, revalidate and observe synthetic message actions. Never select a send transport."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.reader import binding_message
from chatvault_mcp.mcp.connection import Snapshot
from chatvault_mcp.messaging import fixture
from chatvault_mcp.messaging.assets import read_asset
from chatvault_mcp.messaging.ledger import LEASE, PREVIEW_TTL, ActionLedger, confirmation, projection
from chatvault_mcp.messaging.model import MEDIA, Intent, Plan, Target, digest
from chatvault_mcp.messaging.workspace import Workspace

RECALL_WINDOW = 120  # Synthetic policy only. No desktop compatibility claim.


def envelope(**fields: Any) -> dict[str, Any]:
    return {
        "schema": "wechat.sandbox.action.v1",
        "simulation": True,
        "live": False,
        "external_dispatch": False,
        "native_verified": False,
        "delivery": "not_applicable",
        **fields,
    }


class ActionSandbox:
    def __init__(self, manager: ConnectionManager, snapshot: Snapshot):
        if snapshot.profile is not manager.profile:
            raise ConnectionProblem("profile_mismatch")
        self.manager = manager
        self.profile = manager.profile
        self.snapshot = snapshot
        self.workspace = Workspace(self.profile)
        self.ledger = ActionLedger(self.workspace)

    def _scope(self, target: Target, *, write: bool, media: bool = False) -> tuple[str, str]:
        policy = self.profile.policy()
        policy.check("read", target.session)
        if write:
            policy.check("write", target.session)
        route = self.manager.resolve(
            target.session, "media" if media else "read", instance=target.instance, generation=target.generation
        )
        if policy != self.profile.policy():
            raise ConnectionProblem("policy_changed")
        stream = digest(self.profile.scope_id, target.instance, target.generation, target.session)
        # An intervening event can invalidate a read marker even if the visible
        # preview text and last timestamp stayed the same.
        head = route.room.head if isinstance(target, Intent) and target.action == "mark_read" else None
        return stream, digest(route.stream, policy.model_dump(), sorted(route.instance.grants), head)

    def _read(self, name: str, session: str | None, **args: Any) -> dict[str, Any]:
        result = self.snapshot.call(name, session, **args)
        if result.get("error_type") or result.get("excluded"):
            raise ConnectionProblem("snapshot_unavailable")
        return result

    def _session(self, target: Target) -> dict[str, Any]:
        rows = self._read("sessions", None, limit=128)["sessions"]
        matched = [r for r in rows if r["username"] == target.session]
        if len(matched) != 1:
            raise ConnectionProblem("target_unavailable")
        return matched[0]

    def _read_head(self, session: dict[str, Any]) -> str:
        latest = self._read("messages", session["username"], limit=1, latest=True, compact=False)
        return digest(session, latest["total"], [binding_message(m) for m in latest["messages"]])

    def _roster(self, target: Target) -> dict[str, str]:
        members = self._read("group_members", target.session, limit=1000)
        if members.get("unresolved_count") or members.get("has_more"):
            raise ConnectionProblem("incomplete_roster")
        result = {}
        for member in members["members"]:
            user = member["username"]
            if not user or user in result:
                raise ConnectionProblem("ambiguous_member")
            result[user] = member["display_name"]
        if self.workspace.actor not in result:
            raise ConnectionProblem("not_a_member")
        return result

    def _source(self, db: sqlite3.Connection, item: Intent, stream: str) -> tuple[str, bool]:
        source = item.source_id
        assert source
        if fixture.modified(db, stream, source, "recall"):
            raise ConnectionProblem("source_recalled")
        if item.action == "favorite" and fixture.modified(db, stream, source, "favorite"):
            raise ConnectionProblem("already_favorited")
        missing = False
        if source.startswith("sim-"):
            msg = fixture.message(db, stream, source)
            if not msg or msg["session"] != item.session:
                raise ConnectionProblem("source_unavailable")
            author, created = msg["sender"], msg["created"]
            if msg["kind"] in MEDIA:
                self._scope(item, write=True, media=True)
                missing = not msg["checksum"]
        else:
            ctx = self._read("context", item.session, server_id=source, before=0, after=0, compact=False)
            if ctx.get("ambiguous"):
                raise ConnectionProblem("ambiguous_source")
            if not ctx.get("found") or len(ctx["messages"]) != 1:
                raise ConnectionProblem("source_unavailable")
            msg = ctx["messages"][0]
            if (
                not msg.get("is_anchor")
                or msg["server_id_str"] != source
                or ctx["session"] != item.session
                or msg["type"] == 10002
            ):
                raise ConnectionProblem("source_unavailable")
            msg = binding_message(msg)
            author, created = msg["sender_wxid"], msg["create_time"]
            is_file = msg["type"] == 49 and (
                msg["sub_type"] == 6 or format_message_for_agent(msg["content"], 49, msg["sub_type"])["kind"] == "file"
            )
            if item.action == "favorite" and (msg["type"] in (3, 34, 43, 47) or is_file):
                self._scope(item, write=True, media=True)
                media = self._read("media_status", item.session, source_server_id=source)
                missing = not media.get("media_bytes_available")
        if not author or author.isdigit() or type(created) not in (float, int) or not created > 0:
            raise ConnectionProblem("source_unavailable")
        if item.action == "recall":
            if author != self.workspace.actor:
                raise ConnectionProblem("not_outgoing")
            if not 0 <= time.time() - created <= RECALL_WINDOW:
                raise ConnectionProblem("recall_window_closed")
        return digest(stream, msg), missing

    def _prepare(self, db: sqlite3.Connection, item: Intent) -> Plan:
        wants_media = item.action in MEDIA
        scope = self._scope(item, write=True, media=wants_media)
        stream, grant = scope
        session = self._session(item)
        if item.mentions and not session["is_group"]:
            raise ConnectionProblem("group_required")
        roster_hash = None
        if item.mentions:
            roster = self._roster(item)
            if any(person not in roster or person == self.workspace.actor for person in item.mentions):
                raise ConnectionProblem("member_unavailable")
            roster_hash = digest(roster)
        source_hash, missing = self._source(db, item, stream) if item.source_id else (None, False)
        head = self._read_head(session) if item.action == "mark_read" else None
        asset = read_asset(self.workspace.root, item)
        if self._scope(item, write=True, media=wants_media) != scope:
            raise ConnectionProblem("scope_changed")
        return Plan(item, stream, grant, self.profile.account, source_hash, roster_hash, head, asset, missing)

    def state(self, target: Target) -> dict[str, Any]:
        scope = self._scope(target, write=False)
        session = self._session(target)
        try:
            self._scope(target, write=False, media=True)
            media = True
        except ConnectionProblem:
            media = False
        with self.workspace.open("fixture") as db:
            state = fixture.view(db, scope[0], self._read_head(session), session["unread_count"], media=media)
        members = self._roster(target) if session["is_group"] else {}
        for message in state["items"]:
            message["mentions"] = [user for user in message["mentions"] if user in members]
        if self._scope(target, write=False) != scope:
            raise ConnectionProblem("scope_changed")
        return envelope(**state, members=members, session=target.session)

    def preview(self, intent: Intent) -> dict[str, Any]:
        policy = self.profile.policy()
        policy.check("read", intent.session)
        existing = self.ledger.get(intent, intent.idempotency_key)
        if existing is not None and existing["state"] != "previewed":
            if self.profile.policy() != policy:
                raise ConnectionProblem("policy_changed")
            self.ledger.match(intent, existing)
            return envelope(**projection(existing))
        with self.workspace.open("fixture") as db:
            plan = self._prepare(db, intent)
        row = self.ledger.preview(plan)
        if self.profile.policy() != policy:
            raise ConnectionProblem("policy_changed")
        if row["state"] != "previewed":
            return envelope(**projection(row))
        return envelope(
            **projection(row),
            confirmation=confirmation(row),
            expires_at=row["created"] + PREVIEW_TTL,
            preview={
                "account": self.profile.tag(self.profile.account),
                "session": intent.session,
                "instance": intent.instance,
                "generation": intent.generation,
                "source_id": intent.source_id,
                "draft_only": intent.draft_only,
                "mentions": intent.mentions,
                "body_length": len(intent.body),
                "asset": plan.asset.summary() if plan.asset else None,
                "missing_resources": plan.missing_resources,
            },
        )

    def _observe(self, row: sqlite3.Row) -> sqlite3.Row:
        with self.workspace.open("fixture") as db:
            proof = fixture.readback(db, row["operation_id"], row["action"])
        return self.ledger.finish(row, "not_observed", proof=proof)

    def get(self, target: Target, key: str, *, reconcile: bool = False) -> dict[str, Any]:
        policy = self.profile.policy()
        policy.check("read", target.session)
        row = self.ledger.get(target, key)
        if not row:
            raise ConnectionProblem("operation_not_found")
        if reconcile and row["state"] == "unknown":
            if self._scope(target, write=False, media=row["action"] in MEDIA)[0] != row["stream"]:
                raise ConnectionProblem("scope_changed")
            row = self._observe(row)
        if self.profile.policy() != policy:
            raise ConnectionProblem("policy_changed")
        return envelope(**projection(row))

    def simulate(self, intent: Intent, token: str) -> dict[str, Any]:
        policy = self.profile.policy()
        policy.check("read", intent.session)
        row, won = self.ledger.claim(intent, token)
        if not won:
            if self.profile.policy() != policy:
                raise ConnectionProblem("policy_changed")
            return envelope(**projection(row))
        started = False
        try:
            with self.workspace.open("fixture", write=True) as db:
                plan = self._prepare(db, intent)
                if plan.fingerprint() != row["plan_hash"]:
                    raise ConnectionProblem("stale_preview")
                now = time.time()
                if not 0 <= now - row["started"] < LEASE:
                    raise ConnectionProblem("expired_attempt")
                started = True
                try:
                    fixture.apply(db, row["operation_id"], self.workspace.actor, plan, now)
                    # This transaction is still reversible. Do not commit across a
                    # policy change, logout or revoked instance grant during the write.
                    if self._scope(intent, write=True, media=intent.action in MEDIA) != (plan.stream, plan.grant_hash):
                        raise ConnectionProblem("scope_changed")
                    if not 0 <= time.time() - row["started"] < LEASE:
                        raise ConnectionProblem("expired_attempt")
                except (ConnectionProblem, sqlite3.Error, OSError, TypeError, ValueError, LookupError) as exc:
                    if not db.in_transaction:
                        raise
                    db.rollback()
                    started = False
                    if isinstance(exc, ConnectionProblem):
                        raise
                    raise ConnectionProblem("fixture_rolled_back") from None
            saved = self._observe(row)
        except (ConnectionProblem, sqlite3.Error, OSError, TypeError, ValueError, LookupError) as exc:
            code = exc.code if isinstance(exc, ConnectionProblem) else "fixture_unavailable"
            try:
                saved = self.ledger.finish(row, code, rejected=not started)
            except (ConnectionProblem, sqlite3.Error, OSError):
                # A durable reservation still exists. No storage failure authorizes replay.
                return envelope(
                    operation_id=row["operation_id"],
                    state="unknown",
                    retry_unknown=False,
                    receipt={"reason": "persistence_failed", "fixture_verified": False},
                )
        self.profile.policy().check("read", intent.session)
        return envelope(**projection(saved))

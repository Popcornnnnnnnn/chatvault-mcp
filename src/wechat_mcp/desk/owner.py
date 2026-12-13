# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One-use, scope-bound confirmation of configuration, cleanup and synthetic changes."""

from __future__ import annotations

import hmac
import json
import secrets

from wechat_mcp.desk import activity, alerts, archive, operations
from wechat_mcp.desk.changes import Approval, Cleanup, Hide, Intent, Relay, edit_settings
from wechat_mcp.desk.parts import output
from wechat_mcp.desk.settings import Settings
from wechat_mcp.desk.store import Session, encoded
from wechat_mcp.messaging.model import digest
from wechat_mcp.social.scope import require

TTL = 120


def validate(ctx: Session, settings: Settings) -> dict:
    """Only a changed section needs new authority. Pin its identities and representation to the plan."""
    current = ctx.config
    ids = set()
    assets = {}
    if settings.appearance.pinned != current.appearance.pinned:
        ids.update(settings.appearance.pinned)
    if settings.departures != current.departures:
        ids.update(settings.departures.exclude)
    if settings.schedule != current.schedule:
        ids.update(settings.schedule.exclude)
        for peer in settings.schedule.peers:
            ctx.peer(peer)
            ids.add(peer)
    if settings.book != current.book:
        before = {b.id: b for b in current.book.rows}
        for binding in settings.book.rows:
            recipe = settings.book.recipes[binding.recipe]
            if before.get(binding.id) == binding and current.book.recipes.get(binding.recipe) == recipe:
                continue
            ids.update(binding.exclude)
            for peer in binding.peers:
                require(binding.scope in ("all", ctx.peer(peer)), "wrong_scope")
                ids.add(peer)
                if binding.enabled and ctx.demo:
                    ctx.target(peer)
            if binding.enabled and not binding.peers:
                ids.update(ctx.view.allowed.intersection(ctx.view.data.contacts))
            if binding.enabled or recipe != current.book.recipes.get(binding.recipe):
                for candidate in recipe.candidates:
                    if candidate.enabled:
                        for part in candidate.parts:
                            if part.asset:
                                assets[part.asset] = output(ctx, part.kind, asset=part.asset)
    if settings.recalls != current.recalls:
        ids.update(settings.recalls.allow + settings.recalls.deny)
        for item in settings.recalls.forwards:
            require(ctx.demo and set(item.kinds) <= set(settings.recalls.kinds), "forward_denied")
            ctx.peer(item.source)
            ctx.target(item.destination)
            ids.update((item.source, item.destination))
    if settings.payments != current.payments:
        payments = settings.payments
        ids.update(payments.allow + payments.deny)
        for peer in payments.overrides:
            ctx.peer(peer)
            ids.add(peer)
        for item in (payments.default, payments.dm, payments.group, *payments.overrides.values()):
            if item and item.destination:
                require(ctx.demo, "synthetic_profile_required")
                ctx.target(item.destination)
                ids.add(item.destination)
    identifiers = sorted(ids)
    contacts = [{"id": k, "display": ctx.name(k), "revision": ctx.person(k).revision} for k in identifiers]
    groups = [ctx.view.data.groups[k].model_dump() for k in identifiers if k in ctx.view.data.groups]
    return {"identities": contacts, "assets": list(assets.values()), "membership": ctx.key(groups)}


def targets(ctx: Session, change: Cleanup) -> tuple[str, list[dict]]:
    table = {"recalls": "archive", "payments": "payments", "departures": "alerts", "decisions": "decisions"}[
        change.collection
    ]
    if change.peer:
        ctx.person(change.peer)
    records = []
    # Only an explicit whole-account request includes prior policy epochs.
    for row in ctx.db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
        if not change.all_epochs and row["scope"] != ctx.scope:
            continue
        if table == "alerts" and row["topic"] != "departure":
            continue
        if change.peer and row["peer"] != change.peer:
            continue
        if change.record and (row["scope"] != ctx.scope or row["id"] != change.record):
            continue
        if change.record and not (archive.allowed(ctx, row) if table == "archive" else alerts.can_show(ctx, row)):
            continue
        records.append(dict(row))
    require(not change.record or records, "record_unavailable")
    return table, records


def _project(ctx: Session, intent: Intent, *, apply=False) -> tuple[dict, dict]:
    require(intent.revision == ctx.revision, "stale_revision")
    change = intent.change
    details = {"kind": change.kind, "revision": ctx.revision, "actor": ctx.actor, "login": ctx.login.model_dump()}
    result = {"state": "applied", "revision": ctx.revision}
    if isinstance(change, Cleanup):
        table, records = targets(ctx, change)
        dependencies = operations.affected(
            ctx, set(), {r["id"] for r in records} if table in ("archive", "payments") else set()
        )
        details.update(
            count=len(records), affected_operations=len(dependencies), fingerprint=ctx.key(records, dependencies)
        )
        if apply:
            for row in records:
                if table in ("archive", "payments"):
                    archive.forget(ctx, table, row["id"])
                elif table == "decisions":
                    ctx.db.execute("DELETE FROM decisions WHERE seq=?", (row["seq"],))
                else:
                    ctx.db.execute("DELETE FROM alerts WHERE id=?", (row["id"],))
            result["removed"] = len(records)
    elif isinstance(change, Hide):
        row = archive.read(ctx, change.record, include_hidden=True)
        require(row["state"] != "observed", "not_a_recall")
        require((row["hidden_until"] > ctx.now) == (change.kind == "unhide"), "visibility_changed")
        details.update(record=change.record, fingerprint=ctx.key(dict(row)))
        if apply:
            until = ctx.now + change.seconds if change.kind == "hide" else 0
            ctx.db.execute("UPDATE archive SET hidden_until=? WHERE id=?", (until, change.record))
            result["hidden_until"] = until
    elif isinstance(change, Relay):
        plan = activity.relay(ctx, change)
        item = plan["part"]
        details.update(
            source=change.source,
            source_name=ctx.name(change.source),
            destination=change.destination,
            destination_name=ctx.name(change.destination),
            representation=item["kind"],
            size=item.get("size"),
            fingerprint=ctx.key(plan),
        )
        if apply:
            result["operation_id"] = operations.queue(
                ctx,
                ctx.key("intent", intent.key),
                change.kind,
                change.source,
                plan["sender"],
                change.destination,
                change.record,
                ctx.now,
                [item],
                plan["snapshot"],
            )
            result["state"] = "queued"
    else:
        updated = edit_settings(ctx.config, change)
        require(updated != ctx.config, "unchanged")
        details.update(validate(ctx, updated))
        # Show sharing and priority explicitly. The full settings are available to the owner only.
        details.update(settings=updated.model_dump(), active=[b.id for b in updated.book.rows if b.enabled])
        purge = []
        if updated.recalls != ctx.config.recalls or updated.payments != ctx.config.payments:
            for table, policy in (("archive", updated.recalls), ("payments", updated.payments)):
                for row in ctx.db.execute(f"SELECT * FROM {table} WHERE scope=?", (ctx.scope,)):
                    args = (row["peer"], row["sender"], row["kind"])
                    if not (policy.permits(*args, ctx.actor) if table == "archive" else policy.permits(*args)):
                        purge.append((table, row["id"], ctx.key(dict(row))))
        affected_actions = set()
        if updated.book != ctx.config.book or updated.schedule != ctx.config.schedule:
            affected_actions.add("rule")
        if updated.recalls != ctx.config.recalls:
            affected_actions.update(("repeat", "forward_voice", "forward_recall"))
        if updated.payments != ctx.config.payments:
            affected_actions.add("forward_payment")
        affected = operations.affected(ctx, affected_actions, {key for _, key, _ in purge})
        details.update(purge_count=len(purge), affected_operations=len(affected), fingerprint=ctx.key(purge, affected))
        if apply:
            operations.invalidate(ctx, affected)
            for table, key, _ in purge:
                archive.forget(ctx, table, key)
            if updated.departures != ctx.config.departures:
                ctx.db.execute("DELETE FROM rosters WHERE scope=?", (ctx.scope,))
            ctx.db.execute(
                "INSERT OR REPLACE INTO configs VALUES(?,?,?)", (ctx.scope, ctx.revision + 1, updated.model_dump_json())
            )
            result["revision"] = ctx.revision + 1
    return details, result


def review(ctx: Session, intent: Intent) -> dict:
    key = ctx.key("review", intent.key)
    require(
        not ctx.db.execute("SELECT 1 FROM reviews WHERE key=? AND result IS NOT NULL", (key,)).fetchone(),
        "key_consumed",
    )
    details, _ = _project(ctx, intent)
    token = secrets.token_hex(32)
    existing = ctx.db.execute("SELECT intent FROM reviews WHERE key=?", (key,)).fetchone()
    require(not existing or existing["intent"] == ctx.key(intent.model_dump()), "intent_conflict")
    ctx.db.execute("DELETE FROM reviews WHERE result IS NULL AND created<=?", (ctx.now - TTL,))
    ctx.db.execute(
        "INSERT OR REPLACE INTO reviews VALUES(?,?,?,?,?,?,NULL)",
        (key, ctx.scope, ctx.key(intent.model_dump()), ctx.key(details), digest(token), ctx.now),
    )
    return {
        "state": "previewed",
        "intent": intent.model_dump(),
        "plan": details,
        "expires_at": ctx.now + TTL,
        "confirmation": token,
    }


def confirm(ctx: Session, intent: Intent, approval: Approval) -> dict:
    key = ctx.key("review", intent.key)
    row = require(ctx.db.execute("SELECT * FROM reviews WHERE key=?", (key,)).fetchone(), "preview_required")
    require(row["scope"] == ctx.scope and row["intent"] == ctx.key(intent.model_dump()), "stale_preview")
    require(
        approval.approved and hmac.compare_digest(row["token"], digest(approval.confirmation)), "wrong_confirmation"
    )
    if row["result"]:
        return json.loads(row["result"])
    require(0 <= ctx.now - row["created"] < TTL, "preview_expired")
    # All mutations and this final comparison share a single rollback boundary.
    details, result = _project(ctx, intent, apply=True)
    require(hmac.compare_digest(ctx.key(details), row["plan"]), "stale_preview")
    require(ctx.now <= int(ctx.clock()) < row["created"] + TTL, "preview_expired")
    ctx.db.execute("UPDATE reviews SET result=? WHERE key=?", (encoded(result), key))
    return result

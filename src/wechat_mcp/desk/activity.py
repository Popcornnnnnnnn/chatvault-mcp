# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Local intake and explicit forward plans. No path invokes a remote service."""

from __future__ import annotations

import json

from wechat_mcp.desk import alerts, archive, automation
from wechat_mcp.desk.changes import Relay
from wechat_mcp.desk.events import Message, Observation, Payment
from wechat_mcp.desk.parts import output
from wechat_mcp.desk.store import Session, encoded
from wechat_mcp.social.scope import require


def observe(ctx: Session, event: Observation) -> dict:
    peer_kind = ctx.peer(event.peer, event.sender)
    require(event.occurred <= ctx.now + 5, "future_signal")
    key = ctx.key("event", event.peer, event.event_id)
    payload = event.model_dump()
    if isinstance(event, Message):
        # Extra delivery callbacks for a trigger cannot activate a second rule.
        payload.pop("triggers")
    fingerprint = ctx.key("observation", payload)
    seen = ctx.db.execute("SELECT * FROM seen WHERE key=?", (key,)).fetchone()
    if seen:
        require(seen["scope"] == ctx.scope, "scope_changed")
        require(seen["fingerprint"] == fingerprint, "event_conflict")
        result = json.loads(seen["result"])
        if "record" in result and ctx.db.execute("SELECT 1 FROM retired WHERE id=?", (result["record"],)).fetchone():
            result.pop("record")
            result["record_removed"] = True
        return {**result, "duplicate": True}
    result = {}
    if isinstance(event, Payment):
        ref = alerts.payment(ctx, event)
    else:
        ref = archive.retain(ctx, event)
        if isinstance(event, Message):
            result = automation.decide(ctx, event, peer_kind, key, commit=True)
            automation.record(ctx, event, result)
    if not result:
        result["status"] = "recorded" if ref else "ignored"
    if ref:
        result["record"] = ref
    ctx.db.execute("INSERT INTO seen VALUES(?,?,?,?)", (key, ctx.scope, fingerprint, encoded(result)))
    return {**result, "duplicate": False}


def relay(ctx: Session, change: Relay) -> dict:
    require(ctx.demo, "synthetic_profile_required")
    ctx.target(change.destination)
    if change.kind == "forward_payment":
        row = ctx.db.execute("SELECT * FROM payments WHERE id=? AND scope=?", (change.record, ctx.scope)).fetchone()
        require(row and alerts.can_show(ctx, row) and row["peer"] == change.source, "record_unavailable")
        options = ctx.config.payments.options(row["peer"])
        require(
            change.destination == options.destination
            and change.representation == "payment_notice"
            and change.destination != change.source,
            "forward_denied",
        )
        require(alerts.alert_allowed(ctx, row["peer"], ctx.now), "alerts_paused")
        text = options.body.format(
            sender=ctx.name(row["sender"]), peer=ctx.name(row["peer"]), kind=row["kind"], outcome=row["outcome"]
        )
        part = output(ctx, "payment_notice", text)
    else:
        row = archive.read(ctx, change.record)
        require(row["peer"] == change.source and change.representation == row["kind"], "representation_mismatch")
        if change.kind == "forward_recall":
            require(
                row["state"] == "retained"
                and any(
                    g.source == change.source and g.destination == change.destination and row["kind"] in g.kinds
                    for g in ctx.config.recalls.forwards
                ),
                "forward_denied",
            )
        else:
            require(row["state"] == "observed", "source_unavailable")
            if change.kind == "repeat":
                require(change.source == change.destination, "repeat_in_place")
            else:
                require(row["kind"] == "voice" and change.source != change.destination, "voice_required")
        part = archive.content(ctx, row)
    return {
        "sender": row["sender"],
        "part": part,
        "source": row["peer"],
        "destination": change.destination,
        "record": change.record,
        "snapshot": ctx.key(dict(row)),
    }


def validate_source(ctx: Session, row) -> None:
    if row["action"] == "rule":
        binding = next((r for r in ctx.config.book.rows if r.id == row["binding"] and r.enabled), None)
        require(
            binding and automation.in_window(ctx, ctx.config.book.recipes[binding.recipe], ctx.now), "outside_window"
        )
        return
    part = ctx.db.execute("SELECT * FROM parts WHERE operation=? AND position=0", (row["id"],)).fetchone()
    change = Relay(
        kind=row["action"],
        source=row["source"],
        destination=row["destination"],
        record=row["ref"],
        representation=part["kind"],
    )
    plan = relay(ctx, change)
    require(
        plan["sender"] == row["sender"]
        and encoded(plan["part"]) == part["payload"]
        and plan["snapshot"] == row["binding"],
        "source_changed",
    )

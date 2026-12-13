# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""The archive retains only previously authorized observations. A disappearance alone proves no recall."""

from __future__ import annotations

from wechat_mcp.desk.events import Message, Recall
from wechat_mcp.desk.operations import cancel_content
from wechat_mcp.desk.parts import MEDIA, output
from wechat_mcp.desk.store import Session
from wechat_mcp.social.scope import require


def allowed(ctx, row) -> bool:
    return ctx.visible(row["peer"], row["sender"]) and ctx.config.recalls.permits(
        row["peer"], row["sender"], row["kind"], ctx.actor
    )


def retain(ctx: Session, event: Message | Recall) -> str | None:
    policy = ctx.config.recalls
    if not policy.permits(event.peer, event.sender, event.kind, ctx.actor):
        return None
    original = event.event_id if isinstance(event, Message) else event.original_id
    key = ctx.key("archive", event.peer, original)
    if ctx.db.execute("SELECT 1 FROM retired WHERE id=?", (key,)).fetchone():
        return None
    prior = ctx.db.execute("SELECT * FROM archive WHERE id=?", (key,)).fetchone()
    if prior:
        require(
            prior["scope"] == ctx.scope and prior["sender"] == event.sender and prior["kind"] == event.kind,
            "source_conflict",
        )
    if isinstance(event, Message):
        if prior:  # No reconstruction after a tip.
            return key
        signature = output(ctx, event.kind, event.text, event.asset)["sha256"] if event.asset else None
        ctx.db.execute(
            "INSERT INTO archive VALUES(?,?,?,?,?,?,'observed',?,?,?,0)",
            (key, ctx.scope, event.peer, event.sender, event.kind, event.occurred, event.text, event.asset, signature),
        )
        return key
    tip = event.event == "recall"
    if prior:
        if prior["state"] in ("retained", "notice_only") or not tip and prior["state"] == "missing_snapshot":
            return key
        require(event.occurred >= prior["at"], "stale_signal")
        state = ("retained" if prior["body"] is not None else "notice_only") if tip else "missing_snapshot"
        ctx.db.execute("UPDATE archive SET state=?,at=? WHERE id=?", (state, event.occurred, key))
    else:
        state = "notice_only" if tip else "missing_snapshot"
        ctx.db.execute(
            "INSERT INTO archive VALUES(?,?,?,?,?,?,?,NULL,NULL,NULL,0)",
            (key, ctx.scope, event.peer, event.sender, event.kind, event.occurred, state),
        )
    if tip and policy.notify:
        from wechat_mcp.desk.alerts import notify

        notify(ctx, "recall", key, event.peer, event.sender, event.occurred)
    return key


def read(ctx: Session, key: str, *, include_hidden: bool = False):
    row = ctx.db.execute("SELECT * FROM archive WHERE id=? AND scope=?", (key, ctx.scope)).fetchone()
    require(row and allowed(ctx, row) and (include_hidden or row["hidden_until"] <= ctx.now), "record_unavailable")
    return row


def present(ctx, row, *, owner: bool, include_hidden=False):
    hidden = row["hidden_until"] > ctx.now
    if not allowed(ctx, row) or hidden and not include_hidden:
        return None
    if hidden:
        return {"id": row["id"], "state": "hidden", "until": row["hidden_until"]}
    result = {k: row[k] for k in ("id", "peer", "sender", "kind", "at", "state")}
    result["own"] = row["sender"] == ctx.actor
    result["local_copy"] = bool(row["body"] or row["asset"])
    result["has_content"] = row["state"] in ("observed", "retained") and bool(row["body"] or row["asset"])
    result["attachment"] = bool(row["asset"])
    if owner:
        skin = ctx.config.appearance
        result["display"] = skin.sender_template.format(sender=ctx.name(row["sender"]), peer=ctx.name(row["peer"]))
        if not ctx.config.recalls.mask and result["has_content"]:
            result["text"] = row["body"]
    return result


def listing(ctx: Session, *, inbox=False, owner=False, include_hidden=False, limit=100, offset=0):
    require(type(limit) is int and type(offset) is int and 1 <= limit <= 100 and offset >= 0, "invalid_page")
    items = []
    total = 0
    for row in ctx.db.execute("SELECT * FROM archive WHERE scope=? ORDER BY at DESC,id", (ctx.scope,)):
        if (row["state"] == "observed") != inbox:
            continue
        item = present(ctx, row, owner=owner, include_hidden=include_hidden)
        if item is not None:
            if offset <= total < offset + limit:
                items.append(item)
            total += 1
    return {"items": items, "total": total, "offset": offset, "has_more": offset + len(items) < total}


def forget(ctx: Session, table: str, key: str) -> None:
    require(table in ("archive", "payments"), "unknown_collection")
    cancel_content(ctx, key)
    ctx.db.execute("DELETE FROM alerts WHERE ref=?", (key,))
    ctx.db.execute("INSERT OR IGNORE INTO retired VALUES(?)", (key,))
    if table == "payments":
        ctx.db.execute(
            "INSERT OR IGNORE INTO retired SELECT proof FROM payments WHERE id=? AND proof IS NOT NULL", (key,)
        )
    ctx.db.execute(f"DELETE FROM {table} WHERE id=?", (key,))


def content(ctx: Session, row):
    require(row["body"] is not None and row["state"] in ("observed", "retained"), "content_unavailable")
    if row["kind"] in MEDIA:
        require(row["asset"] and row["signature"], "representation_unavailable")
    item = output(ctx, row["kind"], row["body"], row["asset"])
    require(item.get("sha256") == row["signature"], "asset_changed")
    return item

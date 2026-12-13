# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One decision and one per-peer cursor advance for a combined inbound observation."""

from __future__ import annotations

from string import Formatter

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.desk.events import Message
from wechat_mcp.desk.operations import queue
from wechat_mcp.desk.parts import output
from wechat_mcp.desk.rules import PeerOverride, Recipe
from wechat_mcp.desk.store import Session
from wechat_mcp.desk.timing import due_at
from wechat_mcp.social.scope import require


def in_window(ctx: Session, recipe: Recipe, instant: int) -> bool:
    defaults = ctx.config.schedule
    return all(not window or window.contains(instant, defaults.timezone) for window in (defaults.window, recipe.window))


def decide(ctx: Session, event: Message, kind: str, key: str, *, commit: bool = False) -> dict:
    schedule = ctx.config.schedule
    peer = schedule.peers.get(event.peer, PeerOverride())
    if event.sender == ctx.actor or event.origin != "incoming":
        return {"status": "skipped", "reason": "loop_prevented"}
    if not peer.enabled or set(schedule.exclude).intersection((event.peer, event.sender)):
        return {"status": "skipped", "reason": "excluded"}
    for binding, recipe in ctx.config.book.eligible(event, kind):
        state = ctx.db.execute(
            "SELECT candidate FROM cursors WHERE scope=? AND peer=? AND recipe=?", (ctx.scope, event.peer, recipe.id)
        ).fetchone()
        selected = recipe.choose(state["candidate"] if state else None, int(ctx.key(key, "choice"), 16))
        if selected is None:
            continue
        info = {"rule": binding.id, "candidate": selected.id}
        if not in_window(ctx, recipe, event.occurred) or not in_window(ctx, recipe, ctx.now):
            return {**info, "status": "skipped", "reason": "outside_window"}
        clock = ctx.db.execute("SELECT * FROM clocks WHERE scope=? AND peer=?", (ctx.scope, event.peer)).fetchone()
        if clock and ctx.now < clock["observed"]:
            return {**info, "status": "skipped", "reason": "clock_regression"}
        delay = peer.delay or recipe.delay or schedule.delay
        interval = next(v for v in (peer.interval, recipe.interval, schedule.interval) if v is not None)
        try:
            due = due_at(
                ctx.now,
                delay,
                int(ctx.key(key, "delay"), 16),
                clock["due"] if clock else None,
                interval,
                recipe.window,
                schedule.timezone,
            )
            require(in_window(ctx, recipe, due), "outside_window")
            if ctx.demo:
                ctx.target(event.peer)
            if (
                commit
                and ctx.demo
                and any(field == "text" for part in selected.parts for _, field, _, _ in Formatter().parse(part.text))
            ):
                retained = ctx.db.execute(
                    "SELECT state FROM archive WHERE id=? AND scope=?",
                    (ctx.key("archive", event.peer, event.event_id), ctx.scope),
                ).fetchone()
                require(retained and retained["state"] == "observed", "source_not_retained")
            parts = []
            for part in selected.parts:
                text = part.text.format(
                    sender=ctx.name(event.sender), peer=ctx.name(event.peer), kind=event.kind, text=event.text
                )
                parts.append(output(ctx, part.kind, text, part.asset))
        except ConnectionProblem as exc:
            return {**info, "status": "skipped", "reason": exc.code}
        info.update(due_at=due, parts=[p["kind"] for p in parts], status="preview", reason="matched")
        if not commit:
            return {**info, "preview": parts}
        if ctx.demo:
            op = queue(
                ctx,
                key,
                "rule",
                event.peer,
                event.sender,
                event.peer,
                ctx.key("archive", event.peer, event.event_id),
                due,
                parts,
                binding.id,
            )
            info.update(status="queued", operation_id=op)
        else:
            info.update(status="local_only")
        ctx.db.execute(
            "INSERT OR REPLACE INTO cursors VALUES(?,?,?,?)", (ctx.scope, event.peer, recipe.id, selected.id)
        )
        ctx.db.execute("INSERT OR REPLACE INTO clocks VALUES(?,?,?,?)", (ctx.scope, event.peer, ctx.now, due))
        return info
    return {"status": "skipped", "reason": "no_match"}


def record(ctx: Session, event: Message, result: dict) -> None:
    ctx.db.execute(
        """INSERT INTO decisions(scope,at,peer,sender,rule,status,reason,operation)
                   VALUES(?,?,?,?,?,?,?,?)""",
        (
            ctx.scope,
            ctx.now,
            event.peer,
            event.sender,
            result.get("rule"),
            result["status"],
            result["reason"],
            result.get("operation_id"),
        ),
    )


def history(
    ctx: Session, query: str = "", status: str | None = None, peer: str | None = None, offset: int = 0, limit: int = 50
) -> dict:
    require(offset >= 0 and 1 <= limit <= 100 and len(query) <= 128, "invalid_filter")
    items = []
    total = 0
    for row in ctx.db.execute(
        """SELECT d.seq,d.at,d.peer,d.sender,d.rule,d.reason,d.operation,
                            COALESCE(o.state,d.status) AS status FROM decisions d
                            LEFT JOIN operations o ON o.id=d.operation AND o.scope=d.scope
                            WHERE d.scope=? ORDER BY d.seq DESC""",
        (ctx.scope,),
    ):
        if not ctx.visible(row["peer"], row["sender"]):
            continue
        if (peer and peer != row["peer"]) or (status and status != row["status"]):
            continue
        if query and not any(query.casefold() in str(value).casefold() for value in row if value is not None):
            continue
        if offset <= total < offset + limit:
            items.append(dict(row))
        total += 1
    return {"items": items, "total": total, "offset": offset, "has_more": offset + len(items) < total}

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Private in-window notices. Never schedule system notifications or financial actions."""

from __future__ import annotations

import json

from wechat_mcp.desk import archive
from wechat_mcp.desk.events import Payment
from wechat_mcp.desk.store import Session, encoded
from wechat_mcp.social.scope import require


def notify(ctx: Session, topic: str, ref: str, peer: str, sender: str, at: int) -> None:
    ctx.db.execute(
        "INSERT OR IGNORE INTO alerts VALUES(?,?,?,?,?,?,?)",
        (ctx.key("notice", topic, ref), ctx.scope, topic, ref, peer, sender, at),
    )


def can_show(ctx, row) -> bool:
    return ctx.visible(row["peer"], row["sender"]) and ctx.config.payments.permits(
        row["peer"], row["sender"], row["kind"]
    )


def alert_allowed(ctx, peer, when) -> bool:
    policy = ctx.config.payments
    return when >= policy.pause_until and policy.options(peer).audible(when, ctx.config.schedule.timezone)


def payment(ctx: Session, event: Payment) -> str | None:
    policy = ctx.config.payments
    if not policy.permits(event.peer, event.sender, event.kind):
        return None
    key = ctx.key("payment", event.transaction_id)
    if ctx.db.execute("SELECT 1 FROM retired WHERE id=?", (key,)).fetchone():
        return None
    prior = ctx.db.execute("SELECT * FROM payments WHERE id=?", (key,)).fetchone()
    if prior:
        require(
            prior["scope"] == ctx.scope
            and all(getattr(event, k) == prior[k] for k in ("peer", "sender", "kind", "currency")),
            "transaction_conflict",
        )
    proof = ctx.key("evidence", event.evidence_id) if event.outcome != "unknown" else None
    if prior and prior["outcome"] != "unknown":
        if event.outcome != "unknown":
            require(
                (event.outcome, event.amount_minor, proof) == (prior["outcome"], prior["amount"], prior["proof"]),
                "outcome_conflict",
            )
        return key
    if prior and event.outcome == "unknown":
        return key
    if proof:
        require(
            not ctx.db.execute(
                """SELECT 1 FROM payments WHERE proof=?
                UNION ALL SELECT 1 FROM retired WHERE id=?""",
                (proof, proof),
            ).fetchone(),
            "duplicate_evidence",
        )
    if prior:
        require(event.occurred >= prior["at"], "stale_signal")
        ctx.db.execute(
            "UPDATE payments SET updated=?,outcome=?,amount=?,proof=? WHERE id=?",
            (event.occurred, event.outcome, event.amount_minor, proof, key),
        )
    else:
        ctx.db.execute(
            "INSERT INTO payments VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                ctx.scope,
                event.peer,
                event.sender,
                event.kind,
                event.occurred,
                event.occurred,
                event.outcome,
                event.amount_minor,
                event.currency,
                proof,
            ),
        )
    if alert_allowed(ctx, event.peer, event.occurred) and alert_allowed(ctx, event.peer, ctx.now):
        notify(ctx, event.event, key, event.peer, event.sender, event.occurred)
    return key


def payments(ctx: Session, *, reveal: bool = False, peer: str | None = None, offset: int = 0, limit: int = 50) -> dict:
    require(type(limit) is int and type(offset) is int and 1 <= limit <= 100 and offset >= 0, "invalid_page")
    items = []
    total = 0
    counts = {}
    amounts = {}
    for row in ctx.db.execute("SELECT * FROM payments WHERE scope=? ORDER BY updated DESC,id", (ctx.scope,)):
        if peer and row["peer"] != peer or not can_show(ctx, row):
            continue
        outcome = row["outcome"]
        counts[outcome] = counts.get(outcome, 0) + 1
        verified = row["proof"] is not None and outcome == "received" and row["amount"] is not None
        if reveal and verified:
            amounts[row["currency"]] = amounts.get(row["currency"], 0) + row["amount"]
        if offset <= total < offset + limit:
            item = {k: row[k] for k in ("id", "peer", "sender", "kind", "at", "updated", "outcome")}
            item["documented"] = row["proof"] is not None
            if reveal and verified:
                item.update(amount_minor=row["amount"], currency=row["currency"])
            items.append(item)
        total += 1
    result = {
        "items": items,
        "counts": counts,
        "total": total,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }
    if reveal:
        result["totals_minor"] = amounts
    return result


def refresh_group(ctx: Session, peer: str) -> dict:
    group = ctx.view.group(peer, active=False)
    policy = ctx.config.departures
    prior = ctx.db.execute("SELECT * FROM rosters WHERE scope=? AND peer=?", (ctx.scope, peer)).fetchone()
    members = ctx.view.visible_members(group)
    # Registered group revisions are content hashes. Only the publisher's per-room
    # sequence provides ordering there. Demo groups have an actual edit counter.
    sequence = group.revision if ctx.demo else ctx.heads.get(peer, -1)
    complete = (
        policy.enabled
        and peer not in policy.exclude
        and group.complete
        and not group.left
        and ctx.actor in members
        and group.owner in members
        and len(members) == len(group.members)
        and members <= set(ctx.view.data.contacts)
        and sequence >= 0
    )
    if prior and sequence < prior["revision"]:
        complete = False
    departed = []
    if complete and prior and prior["roster"] is not None:
        names = set(json.loads(prior["roster"]))
        if sequence == prior["revision"] and names != members:
            complete = False
        else:
            departed = sorted(names - members)
    ctx.db.execute(
        "INSERT OR REPLACE INTO rosters VALUES(?,?,?,?)",
        (
            ctx.scope,
            peer,
            encoded(sorted(members)) if complete else None,
            max(sequence, prior["revision"] if prior else -1),
        ),
    )
    notices = 0
    for sender in departed:
        if sender in ctx.view.allowed and sender in ctx.view.data.contacts and sender not in policy.exclude:
            ref = ctx.key("departure", peer, sender, sequence, prior["revision"])
            notify(ctx, "departure", ref, peer, sender, ctx.now)
            notices += 1
    return {"complete": complete, "notices": notices, "baseline": complete and (not prior or prior["roster"] is None)}


def _notice(ctx, row):
    topic = row["topic"]
    peer, sender = row["peer"], row["sender"]
    if sender not in ctx.view.allowed or sender not in ctx.view.data.contacts or not ctx.visible(peer):
        return None
    tokens = {}
    if topic == "recall":
        origin = ctx.db.execute("SELECT * FROM archive WHERE id=? AND scope=?", (row["ref"], ctx.scope)).fetchone()
        if (
            not origin
            or not archive.allowed(ctx, origin)
            or origin["hidden_until"] > ctx.now
            or not ctx.config.recalls.notify
        ):
            return None
        tokens = {"kind": origin["kind"]}
        title = "recall"
        body = ctx.config.recalls.notice.format(sender=ctx.name(sender), peer=ctx.name(peer), kind=origin["kind"])
    elif topic == "departure":
        config = ctx.config.departures
        if not config.enabled or {sender, peer}.intersection(config.exclude):
            return None
        title = "departure"
        body = config.notice.format(sender=ctx.name(sender), peer=ctx.name(peer))
    else:
        origin = ctx.db.execute("SELECT * FROM payments WHERE id=? AND scope=?", (row["ref"], ctx.scope)).fetchone()
        if not origin or not can_show(ctx, origin):
            return None
        prefs = ctx.config.payments.options(peer)
        tokens = {"kind": origin["kind"], "outcome": origin["outcome"] if topic == "outcome" else "unknown"}
        title = prefs.title
        body = prefs.body.format(
            sender=ctx.name(sender),
            peer=ctx.name(peer),
            kind=origin["kind"],
            outcome=origin["outcome"] if topic == "outcome" else "unknown",
        )
    return {
        "id": row["id"],
        "topic": topic,
        "at": row["at"],
        "ref": row["ref"],
        "profile": sender,
        "peer": peer,
        "title": title,
        "body": body,
        "tokens": tokens,
    }


def notices(ctx: Session, *, locked: bool = True, limit: int = 50) -> dict:
    require(1 <= limit <= 100, "invalid_limit")
    items = []
    for row in ctx.db.execute("SELECT * FROM alerts WHERE scope=? ORDER BY at DESC,id", (ctx.scope,)):
        item = _notice(ctx, row)
        if item:
            items.append({"private": True} if locked else item)
        if len(items) == limit:
            break
    return {"items": items, "locked": locked}

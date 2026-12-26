# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Local owner projections. An open window explicitly requests these richer views."""

from __future__ import annotations

from chatvault_mcp.desk import alerts, archive, automation, operations
from chatvault_mcp.desk.store import Session
from chatvault_mcp.social.directory import summary
from chatvault_mcp.social.feed import brief, selected


def groups(ctx: Session) -> list[dict]:
    result = []
    skin = ctx.config.appearance
    for room in ctx.view.data.groups.values():
        if room.id not in ctx.view.allowed or room.left:
            continue
        visible = ctx.view.visible_members(room)
        roster = []
        for member in room.members:
            if member.id not in visible or member.id not in ctx.view.data.contacts:
                continue
            record = {"id": member.id, "display": member.alias or ctx.name(member.id), "role": member.role}
            if skin.badges and member.role in ("owner", "admin"):
                record["color"] = getattr(skin, member.role)
            roster.append(record)
        result.append(
            {
                "id": room.id,
                "name": room.name,
                "members": roster,
                "revision": room.revision,
                "complete": bool(
                    room.complete
                    and len(roster) == len(room.members)
                    and ctx.actor in visible
                    and room.owner in visible
                ),
            }
        )
    return result


def stories(ctx: Session) -> list[dict]:
    view = ctx.view if ctx.demo else ctx.view.scope.load(None, "timeline")
    skin = ctx.config.appearance
    items = []
    for post in selected(view, None, 0, None):
        kind = skin.classifications.get(post.id, "unknown")
        if (kind == "ad" and skin.hide_ads) or (kind == "enterprise" and skin.hide_enterprise):
            continue
        items.append(
            {**brief(post, view), "classification": kind, "video": any(asset.kind == "video" for asset in post.media)}
        )
        if len(items) == 50:
            break
    return items


def dashboard(ctx: Session) -> dict:
    skin = ctx.config.appearance
    login = ctx.login.model_dump()
    name = ctx.name(ctx.actor)
    contact_rows = []
    for person in ctx.view.data.contacts.values():
        if person.id in ctx.view.allowed and person.kind in ("person", "group") and person.id != ctx.actor:
            contact_rows.append({**summary(person), "joined": ctx.visible(person.id)})
    inbox = archive.listing(ctx, inbox=True, owner=True)["items"]
    for item in inbox:
        item["pinned"] = item["peer"] in skin.pinned
    if skin.pins != "inline":
        inbox.sort(key=lambda item: item["pinned"], reverse=skin.pins == "top")
    transfers = []
    for row in ctx.db.execute("SELECT * FROM operations WHERE scope=? ORDER BY rowid DESC LIMIT 100", (ctx.scope,)):
        if ctx.visible(row["source"], row["sender"]) and ctx.visible(row["destination"]):
            transfers.append(operations.receipt(ctx, row["id"]))
    visits = {row["host"]: row["count"] for row in ctx.db.execute("SELECT * FROM visits WHERE scope=?", (ctx.scope,))}
    return {
        "view_stamp": ctx.view_stamp,
        "actor": ctx.actor,
        "name": name,
        "login": login,
        "revision": ctx.revision,
        "account": ctx.view.scope.access.profile.tag(ctx.view.scope.account),
        "menu": skin.menu_template.format(title=skin.menu_title, prefix=skin.status_prefix, account=name),
        "settings": ctx.config.model_dump(),
        "contacts": contact_rows,
        "groups": groups(ctx),
        "inbox": inbox,
        "recalls": archive.listing(ctx, owner=True, include_hidden=True)["items"],
        "notices": alerts.notices(ctx, locked=False)["items"],
        "payments": alerts.payments(ctx),
        "visits": visits,
        "stories": stories(ctx),
        "decisions": automation.history(ctx),
        "operations": transfers,
    }

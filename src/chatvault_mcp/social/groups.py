# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Group rehearsals bind privilege to one exact current roster."""

from __future__ import annotations

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.db.reader import binding_message
from chatvault_mcp.messaging.model import digest
from chatvault_mcp.social.plan import Plan
from chatvault_mcp.social.scope import require


def _members(plan: Plan, group, role: str) -> None:
    change = plan.change
    members = {member.id: member for member in group.members}
    invited = group.invited.copy()
    hidden = set(members) - plan.before.visible_members(group)
    require(not hidden.intersection(change.members), "contact_unavailable")
    plan.affected = change.members
    for who in change.members:
        person = plan.before.contact(who)
        plan.watch("contacts", who)
        if change.kind == "group_invite":
            if who in members:
                reason = "already_member"
            elif who in invited:
                reason = "already_invited"
            elif not person.friend or person.blocked is not False or person.kind != "person":
                reason = "ineligible"
            else:
                invited.append(who)
                reason = "invitation_pending"
        elif who not in members:
            reason = "not_member"
        elif (
            who == plan.actor
            or members[who].role in ("owner", "unknown")
            or members[who].role == "admin"
            and role != "owner"
        ):
            reason = "protected"
        else:
            del members[who]
            reason = "removed"
        plan.outcomes.append({"id": who, "reason": reason, "changed": reason in ("removed", "invitation_pending")})
    if any(row["changed"] for row in plan.outcomes):
        plan.put("groups", group.changed(members=list(members.values()), invited=invited))


def group_change(plan: Plan) -> None:
    cmd = plan.change
    group = plan.select("groups", plan.before.group(plan.subject))
    require(group.complete and group.owner, "ownership_unavailable")
    actor = next((m for m in group.members if m.id == plan.actor), None)
    require(actor and actor.role != "unknown" and actor.id in plan.before.visible_members(group), "membership_required")
    personal = cmd.kind in ("group_leave", "group_nickname") or (
        cmd.kind == "group_setting" and cmd.setting != "approval"
    )
    if not personal:
        require(actor.role in ("owner", "admin"), "role_required")
    plan.facts["role"] = actor.role
    if cmd.kind in ("group_invite", "group_remove"):
        _members(plan, group, actor.role)
    elif cmd.kind in ("group_pin", "group_unpin"):
        plan.anchor = (group.id, cmd.message_id)
        msg = plan.before.scope.view.exact(*plan.anchor)
        require(msg["type"] != 10002, "source_unavailable")
        plan.facts["message_fingerprint"] = digest(binding_message(msg))
        plan.facts["message_time"] = msg["create_time"]
        pins = group.pins.copy()
        require((cmd.message_id in pins) == (cmd.kind == "group_unpin"), "pin_state_changed")
        if cmd.kind == "group_pin":
            pins.append(cmd.message_id)
        else:
            pins.remove(cmd.message_id)
        plan.put("groups", group.changed(pins=pins))
    elif cmd.kind == "group_rename":
        require(group.name != cmd.name, "unchanged")
        contact = plan.before.contact(group.id)
        plan.put("contacts", contact.changed(name=cmd.name))
        plan.put("groups", group.changed(name=cmd.name))
    elif cmd.kind == "group_announcement":
        require(group.rich is False and group.announcement is not None, "rich_announcement_protected")
        require(cmd.text != group.announcement, "unchanged")
        plan.put("groups", group.changed(announcement=cmd.text))
    elif cmd.kind == "group_setting":
        old = getattr(group, cmd.setting)
        require(old is not None and old != cmd.enabled, "setting_unavailable_or_unchanged")
        plan.facts["previous"] = old
        plan.put("groups", group.changed(**{cmd.setting: cmd.enabled}))
    elif cmd.kind == "group_nickname":
        require(len(cmd.text) <= 64 and "\n" not in cmd.text and cmd.text != group.nickname, "invalid_nickname")
        members = [m.model_copy(update={"alias": cmd.text}) if m.id == actor.id else m for m in group.members]
        edited = group.changed(nickname=cmd.text, members=members)
        require(actor.id in plan.before.visible_members(edited), "visibility_changed")
        plan.put("groups", edited)
    elif cmd.kind == "group_leave":
        require(actor.role != "owner" and group.owner != plan.actor, "owner_cannot_leave")
        plan.retain(group.id)
        plan.put("groups", group.changed(left=True, members=[m for m in group.members if m.id != plan.actor]))
    else:
        raise ConnectionProblem("unknown_action")

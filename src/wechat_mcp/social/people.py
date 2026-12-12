# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Synthetic contact and label effects. Each member receives an individual outcome."""

from __future__ import annotations

import time

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.privacy import redact_sensitive
from wechat_mcp.social.directory import normalize
from wechat_mcp.social.plan import Plan
from wechat_mcp.social.records import Event, Tag
from wechat_mcp.social.scope import require


def destination(plan: Plan, *, group_allowed: bool):
    target = plan.change.destination
    require(target != plan.subject, "same_destination")
    contact = plan.before.contact(target)
    if contact.kind == "group":
        require(group_allowed, "friend_required")
        group = plan.before.group(target)
        require(group.complete and plan.actor in plan.before.visible_members(group), "membership_required")
        plan.watch("groups", group.id)
    else:
        plan.before.contact(target, friend=True)
    plan.watch("contacts", target)
    plan.destination = contact.id
    plan.facts["destination_name"] = contact.display


def submission(plan: Plan, revision: int, *, group=None, greeting=""):
    event = Event(
        id=plan.new_id,
        kind=plan.change.kind,
        subject=plan.subject,
        destination=plan.destination,
        subject_revision=revision,
        group=group,
        greeting=greeting,
    )
    plan.put("events", event)
    plan.result_id = event.id
    plan.facts["effect"] = "synthetic_submission_only"


def _tag(plan: Plan) -> None:
    change = plan.change
    view = plan.before
    if change.kind in ("tag_create", "tag_rename"):
        require(not view.scope.view.privacy.is_excluded("", tags=[change.name]), "tag_unavailable")
        # Global uniqueness needs every name. Checking a candidate first would disclose
        # a hidden label through the difference between rejection and a valid preview.
        names = {normalize(view.tag(key).name) for key in view.data.tags}
        require(normalize(change.name) not in names, "tag_name_conflict")
    if change.kind == "tag_create":
        plan.put("tags", Tag(id=plan.new_id, name=change.name, members=[]))
        plan.result_id = plan.new_id
        return
    tag = plan.select("tags", view.tag(plan.subject, complete=True))
    if change.kind == "tag_rename":
        plan.put("tags", tag.changed(name=change.name))
        return
    if change.kind == "tag_delete":
        plan.affected = tag.members
        plan.remove("tags", tag.id)
        return
    require(change.kind in ("tag_add", "tag_remove"), "unknown_action")
    members = tag.members.copy()
    plan.affected = change.members
    for who in change.members:
        person = view.contact(who)
        plan.watch("contacts", who)
        if change.kind == "tag_add":
            if who in members:
                state = "already_member"
            elif who == plan.actor or person.kind != "person" or not person.friend or person.blocked is not False:
                state = "ineligible"
            else:
                members.append(who)
                state = "added"
        elif who not in members:
            state = "not_member"
        else:
            members.remove(who)
            state = "removed"
        plan.outcomes.append({"id": who, "reason": state, "changed": state in ("added", "removed")})
    if members != tag.members:
        plan.put("tags", tag.changed(members=members))


def people_change(plan: Plan) -> None:
    change = plan.change
    if change.kind.startswith("tag_"):
        _tag(plan)
        return
    view = plan.before
    person = plan.select("contacts", view.contact(plan.subject))
    require(person.kind == "person" and person.id != plan.actor, "person_required")
    if change.kind in ("friend_accept", "friend_request"):
        require(person.friend is False and person.blocked is False, "not_eligible")
        if change.kind == "friend_accept":
            incoming = view.data.requests.get(change.request_id)
            require(incoming and incoming.subject == person.id and not incoming.accepted, "request_unavailable")
            require(incoming.revision == change.request_revision, "revision_changed")
            require(time.time() < incoming.expires, "request_expired")
            plan.facts.update(expires=incoming.expires, greeting=redact_sensitive(incoming.greeting))
            plan.put("requests", incoming.changed(accepted=True))
            plan.put("contacts", person.changed(friend=True))
        else:
            require(change.greeting.strip(), "empty_greeting")
            require(
                not any(e.kind == "friend_request" and e.subject == person.id for e in view.data.events.values()),
                "already_requested",
            )
            if change.group:
                group = view.group(change.group)
                require(
                    group.complete and {plan.actor, person.id} <= view.visible_members(group), "membership_required"
                )
                plan.watch("groups", group.id)
                plan.facts["via_group"] = group.name
            plan.destination = person.id
            submission(plan, person.revision, group=change.group, greeting=change.greeting)
        return
    require(person.friend is True, "friend_required")
    if change.kind == "contact_remark":
        require(len(change.text) <= 128 and "\n" not in change.text, "invalid_remark")
        require(person.remark != change.text, "unchanged")
        plan.put("contacts", person.changed(remark=change.text))
    elif change.kind == "contact_setting":
        old = getattr(person, change.setting)
        require(old is not None and old != change.enabled, "setting_unavailable_or_unchanged")
        plan.facts["previous"] = old
        plan.put("contacts", person.changed(**{change.setting: change.enabled}))
    elif change.kind == "friend_delete":
        plan.retain(person.id)
        for tag in view.data.tags.values():
            if person.id in tag.members:
                view.tag(tag.id, complete=True)
                plan.affected.append(tag.id)
                plan.put("tags", tag.changed(members=[who for who in tag.members if who != person.id]))
        plan.put("contacts", person.changed(friend=False))
    elif change.kind == "contact_card":
        require(person.blocked is False, "contact_unavailable")
        destination(plan, group_allowed=True)
        submission(plan, person.revision)
    else:
        raise ConnectionProblem("unknown_action")

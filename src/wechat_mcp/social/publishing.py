# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Synthetic-only personal post interactions, exact audience planning and note revisions."""

from __future__ import annotations

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.social.feed import comments, describe_assets, read_asset, visible_note, visible_post
from wechat_mcp.social.people import destination, submission
from wechat_mcp.social.plan import Plan
from wechat_mcp.social.records import Comment, Favorite, Post
from wechat_mcp.social.scope import require


def _assets(plan: Plan):
    selected = []
    for key in plan.change.assets:
        item = require(plan.before.data.assets.get(key), "asset_unavailable")
        read_asset(plan.before, item)
        plan.watch("assets", key)
        selected.append(item)
    plan.facts["assets"] = [a.model_dump() for a in selected]
    return selected


def _publish(plan: Plan) -> None:
    cmd = plan.change
    view = plan.before
    selection = set(cmd.people)
    labels = []
    for key in cmd.labels:
        tag = view.tag(key, complete=True)
        plan.watch("tags", key)
        labels.append({"id": key, "name": tag.name, "revision": tag.revision})
        selection.update(tag.members)
    if cmd.audience == "friends":
        for person in view.data.contacts.values():
            if person.kind != "person" or person.id == plan.actor or person.friend is False:
                continue
            restrictions = (person.blocked, person.chat_only, person.hide_my_moments)
            require(person.friend is True and None not in restrictions, "incomplete_audience")
            if not any(restrictions):
                selection.add(person.id)
    if cmd.audience != "self":
        require(selection and selection <= view.allowed, "incomplete_audience")
        require(plan.actor not in selection, "self_not_recipient")
    for person_id in sorted(selection):
        person = view.contact(person_id, friend=True)
        require(person.chat_only is False and person.hide_my_moments is False, "audience_unavailable")
        plan.watch("contacts", person_id)
    require(set(cmd.mentions) <= selection, "mention_outside_audience")
    assets = _assets(plan)
    require(
        all(a.kind == "image" for a in assets) or (len(assets) == 1 and assets[0].kind == "video"), "invalid_media_set"
    )
    plan.affected = sorted(selection)
    plan.facts.update(
        labels=labels,
        audience=cmd.audience,
        mentions=cmd.mentions,
        recipients=[{"id": who, "display": view.contact(who).display} for who in sorted(selection)],
    )
    post = Post(
        id=plan.new_id,
        author=plan.actor,
        created=plan.created,
        text=cmd.text,
        media=assets,
        comments=[],
        likes=[],
        audience=cmd.audience,
        recipients=plan.affected,
        labels=cmd.labels,
        mentions=cmd.mentions,
    )
    plan.put("posts", post)
    plan.result_id = post.id


def _post(plan: Plan) -> None:
    cmd = plan.change
    post = plan.select("posts", visible_post(plan.before, plan.subject))
    plan.facts.update(author=post.author, created=post.created, post_text=post.text)
    if cmd.kind == "post_like":
        require(post.likes is not None, "likes_unobserved")
        likes = post.likes.copy()
        require((plan.actor in likes) != cmd.enabled, "unchanged")
        if cmd.enabled:
            likes.append(plan.actor)
        else:
            likes.remove(plan.actor)
        plan.put("posts", post.changed(likes=likes))
    elif cmd.kind == "post_comment":
        require(cmd.text.strip(), "empty_comment")
        require(post.comments is not None, "comments_unobserved")
        if cmd.parent:
            visible = comments(plan.before, post)
            parent = next((row for row in visible if row["id"] == cmd.parent), None)
            require(parent, "comment_unavailable")
            plan.facts["reply_to"] = parent
            plan.destination = parent["author"]
        added = Comment(id=plan.new_id, author=plan.actor, text=cmd.text, parent=cmd.parent)
        plan.put("posts", post.changed(comments=[*post.comments, added]))
        plan.result_id = added.id
    elif cmd.kind == "post_delete":
        require(post.author == plan.actor, "not_owner")
        plan.remove("posts", post.id)
    else:
        raise ConnectionProblem("unknown_action")


def _note(plan: Plan) -> None:
    cmd = plan.change
    if cmd.kind == "note_create":
        note = Favorite(
            id=plan.new_id,
            kind="note",
            title=cmd.title,
            text=cmd.text,
            origin=plan.actor,
            author=plan.actor,
            updated=plan.created,
            attachments=_assets(plan),
        )
        plan.put("favorites", note)
        plan.result_id = note.id
        return
    note = plan.select("favorites", visible_note(plan.before, plan.subject))
    require(note.author == plan.actor, "not_owner")
    plan.facts["attachments"] = describe_assets(plan.before, note.attachments)
    if cmd.kind == "note_edit":
        require((note.text, note.title) != (cmd.text, cmd.title), "unchanged")
        plan.put("favorites", note.changed(text=cmd.text, title=cmd.title, updated=plan.created))
    elif cmd.kind == "note_delete":
        plan.remove("favorites", note.id)
    elif cmd.kind == "note_share":
        destination(plan, group_allowed=False)
        submission(plan, note.revision)
    else:
        raise ConnectionProblem("unknown_action")


def content_change(plan: Plan) -> None:
    if plan.change.kind == "post_publish":
        _publish(plan)
    elif plan.change.kind.startswith("post_"):
        _post(plan)
    else:
        _note(plan)

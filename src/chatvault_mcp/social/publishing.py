# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Personal post interactions, exact audience planning and note revisions."""

from __future__ import annotations

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.social.feed import comments, describe_assets, details, read_asset, visible_note, visible_post
from chatvault_mcp.social.people import destination, submission
from chatvault_mcp.social.plan import Plan
from chatvault_mcp.social.records import Comment, Favorite, Post
from chatvault_mcp.social.scope import Visible, require


def _assets(plan: Plan):
    selected = []
    for key in plan.change.assets:
        item = require(plan.before.data.assets.get(key), "asset_unavailable")
        read_asset(plan.before, item)
        plan.watch("assets", key)
        selected.append(item)
    plan.facts["assets"] = [a.model_dump() for a in selected]
    return selected


def _friends(view: Visible) -> set[str]:
    # Missing or unclassified contacts cannot silently narrow an all-friends review.
    require(
        view.scope.view.rooms <= view.data.contacts.keys()
        and not view.data.ambiguous
        and "directory_unavailable" not in view.data.gaps,
        "incomplete_audience",
    )
    eligible = set()
    for person in view.data.contacts.values():
        require(person.kind != "unknown", "incomplete_audience")
        if person.kind != "person" or person.id == view.actor or person.friend is False:
            continue
        restrictions = (person.blocked, person.chat_only, person.hide_my_moments)
        require(person.friend is True and None not in restrictions, "incomplete_audience")
        if not any(restrictions):
            eligible.add(person.id)
    return eligible


def _publication(post: Post, adapter: str) -> dict:
    return {
        "adapter": adapter,
        "action": "publish",
        "post_id": post.id,
        "revision": post.revision,
        "audience": post.audience,
        "recipient_count": len(post.recipients),
        "media_count": len(post.media),
    }


def verify_publication(view: Visible, effect: dict) -> None:
    """The stored post digest alone cannot prove the scoped reader still sees the audience."""
    post = visible_post(view, effect["post_id"])
    require(post.author == view.actor and _publication(post, effect["adapter"]) == effect, "publication_unverified")
    current = details(view, post, check_media=False)
    require(
        current["audience_observed"]
        and current["recipients"] == post.recipients
        and current["labels"] == post.labels
        and current["mentions"] == post.mentions,
        "incomplete_audience",
    )
    if post.audience == "friends":
        require(sorted(_friends(view)) == post.recipients, "incomplete_audience")


def _summary(plan: Plan, description: str) -> str:
    if plan.request.moments_adapter == "command":
        return f"{description} via an external command that can change WeChat."
    return f"{description} in the synthetic fixture."


def _publish(plan: Plan) -> None:
    cmd = plan.change
    view = plan.before
    require(plan.new_id not in view.data.posts, "post_id_conflict")
    selection = set(cmd.people)
    labels = []
    for key in cmd.labels:
        tag = view.tag(key, complete=True)
        plan.watch("tags", key)
        labels.append({"id": key, "name": tag.name, "revision": tag.revision})
        selection.update(tag.members)
    if cmd.audience == "friends":
        selection.update(_friends(view))
    if cmd.audience != "self":
        require(selection and selection <= view.allowed, "incomplete_audience")
        require(plan.actor not in selection, "self_not_recipient")
    for person_id in sorted(selection):
        person = view.contact(person_id, friend=True)
        require(person.chat_only is False and person.hide_my_moments is False, "audience_unavailable")
        plan.watch("contacts", person_id)
    require(set(cmd.mentions) <= selection, "mention_outside_audience")
    assets = _assets(plan)
    legacy_video = not plan.request.moments_adapter and len(assets) == 1 and assets[0].kind == "video"
    require(legacy_video or all(a.kind == "image" for a in assets), "invalid_media_set")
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
    if plan.request.moments_adapter:
        plan.watch("contacts", plan.actor)
        account = view.scope.access.profile.tag(view.scope.account)
        plan.publication = _publication(post, plan.request.moments_adapter)
        plan.facts.update(
            author=post.author,
            account=account,
            post_text=post.text,
            audience_observed=post.audience is not None,
            summary=_summary(
                plan,
                f"Publish as {post.author} (account {account}) to {post.audience} "
                f"({len(post.recipients)} other recipients)",
            ),
            expected=plan.publication,
        )


def _interaction(plan: Plan, post: Post) -> None:
    """Project the local adapter effect on the private plan. Only Actions can commit it."""
    cmd = plan.change
    if cmd.kind == "post_like":
        require(post.likes is not None, "likes_unobserved")
        likes = post.likes.copy()
        require(likes.count(plan.actor) <= 1, "ambiguous_like")
        require((plan.actor in likes) != cmd.enabled, "unchanged")
        if cmd.enabled:
            likes.append(plan.actor)
        else:
            likes.remove(plan.actor)
        updated = post.changed(likes=likes)
        action = "like" if cmd.enabled else "unlike"
        effect = {"liked": cmd.enabled}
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
        updated = post.changed(comments=[*post.comments, added])
        plan.result_id = added.id
        action = "reply" if cmd.parent else "comment"
        effect = {"comment_id": added.id, "parent": cmd.parent}
    else:
        raise ConnectionProblem("unknown_action")
    plan.put("posts", updated)
    if plan.request.moments_adapter:
        plan.interaction = {
            "adapter": plan.request.moments_adapter,
            "action": action,
            "post_id": post.id,
            "revision": updated.revision,
            **effect,
        }
        target = f"post {post.id} by {post.author} (revision {post.revision})"
        if action == "reply":
            target = f"comment {cmd.parent} by {plan.destination} on {target}"
        verb = {"like": "Like", "unlike": "Unlike", "comment": "Comment on", "reply": "Reply to"}[action]
        plan.facts.update(
            summary=_summary(plan, f"{verb} {target} as {plan.actor}"), expected=plan.interaction
        )


def verify_interaction(view: Visible, effect: dict) -> None:
    """Check the visible actor effect in addition to the full stored post digest."""
    post = visible_post(view, effect["post_id"])
    require(post.revision == effect["revision"], "revision_changed")
    if "liked" in effect:
        require(post.likes is not None and post.likes.count(view.actor) == int(effect["liked"]), "like_unverified")
    else:
        added = next((c for c in comments(view, post) or [] if c["id"] == effect["comment_id"]), None)
        require(added and added["author"] == view.actor and added["parent"] == effect["parent"], "comment_unverified")


def _post(plan: Plan) -> None:
    post = plan.select("posts", visible_post(plan.before, plan.subject))
    plan.facts.update(author=post.author, created=post.created, post_text=redact_sensitive(post.text))
    if plan.change.kind == "post_delete":
        require(post.author == plan.actor, "not_owner")
        plan.remove("posts", post.id)
    else:
        _interaction(plan, post)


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

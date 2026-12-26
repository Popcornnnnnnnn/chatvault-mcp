# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Scoped local timeline, favorites and exact attachment reads."""

from __future__ import annotations

import base64
import hashlib
import time
from typing import Literal

from chatvault_mcp.companion.profile import ConnectionProblem, checked_directory, private_bytes
from chatvault_mcp.db.media_crypto import MAX_MEDIA_BYTES, sniff_plain_image_format
from chatvault_mcp.media_jobs.gif import frames
from chatvault_mcp.media_jobs.model import MAX_READ, Login
from chatvault_mcp.messaging.assets import media_type
from chatvault_mcp.messaging.model import digest
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.social.directory import label_rows, matches, page
from chatvault_mcp.social.records import Attachment, Comment, Favorite, Post
from chatvault_mcp.social.scope import Access, Visible, require


def read_asset(view: Visible, asset: Attachment) -> tuple[bytes, str]:
    require(view.scope.media, "permission_denied")
    require(asset.sha256 and asset.size, "media_unmapped")
    require(0 < asset.size <= MAX_MEDIA_BYTES, "media_too_large")
    require(view.scope.folder.is_dir(), "media_missing")
    path = checked_directory(view.scope.folder) / asset.sha256
    if not path.exists():
        raise ConnectionProblem("media_missing")
    view.scope.view.watch(path)
    data = private_bytes(path, MAX_MEDIA_BYTES)
    require(len(data) == asset.size and hashlib.sha256(data).hexdigest() == asset.sha256, "media_changed")
    extension = "bin"
    if asset.kind == "image":
        fmt = sniff_plain_image_format(data)
        if fmt == "GIF":
            frames(data)
            extension = "gif"
        else:
            require(fmt in ("PNG", "JPEG"), "unsupported_image")
            extension = fmt.lower()
            media_type("image", "image." + extension, data)
    elif asset.kind == "video":
        media_type("video", "clip.mp4", data)
        extension = "mp4"
    else:
        require(asset.kind == "file", "unsupported_media")
    return data, extension


def describe_assets(view: Visible, items: list[Attachment], *, check: bool = True) -> list[dict]:
    result = []
    for index, asset in enumerate(items):
        info = {
            "index": index,
            "name": redact_sensitive(asset.name),
            "kind": asset.kind,
            "variant": asset.variant,
            "size": asset.size,
            "status": "not_checked",
        }
        if check and view.scope.media:
            try:
                read_asset(view, asset)
                info.update(status="available", sha256=asset.sha256)
            except ConnectionProblem as exc:
                info["status"] = exc.code
        result.append(info)
    return result


def can_see(view: Visible, post: Post) -> bool:
    if post.author not in view.allowed:
        return False
    if post.author == view.actor:
        return True
    person = view.data.contacts.get(post.author)
    if person and (person.chat_only or person.hide_their_moments or person.blocked):
        return False
    if post.audience == "self":
        return False
    return post.audience != "selected" or view.actor in post.recipients


def visible_post(view: Visible, post_id: str) -> Post:
    post = view.data.posts.get(post_id)
    require(post and can_see(view, post), "post_unavailable")
    return post


def visible_note(view: Visible, note_id: str) -> Favorite:
    note = view.data.favorites.get(note_id)
    require(
        note
        and note.kind == "note"
        and note.origin in view.allowed
        and (not note.author or note.author in view.allowed),
        "note_unavailable",
    )
    return note


def comments(view: Visible, post: Post) -> list[dict] | None:
    if post.comments is None:
        return None
    # A visible reply must have a visible, unambiguous ancestry. Suppress cycles and orphans.
    rows = {c.id: c for c in post.comments}
    visible = {}
    for c in post.comments:
        path = set()
        cursor = c.id
        while cursor and cursor not in visible and cursor not in path:
            path.add(cursor)
            node = rows.get(cursor)
            if not node or node.author not in view.allowed:
                break
            cursor = node.parent
        include = not cursor or visible.get(cursor, False)
        visible.update(dict.fromkeys(path, include))
    return [
        {"id": c.id, "author": c.author, "text": redact_sensitive(c.text), "parent": c.parent}
        for c in post.comments
        if visible[c.id]
    ]


def visible_revision(view: Visible, post: Post) -> int:
    """Compute public revision from visible post content only (synthetic uses monotonic revision)."""
    if view.scope.access.synthetic:
        return post.revision
    vis_likes = None if post.likes is None else [a for a in post.likes if a in view.allowed]
    vis_comments_dicts = comments(view, post)
    vis_comments = (
        None
        if vis_comments_dicts is None
        else [
            Comment(id=c["id"], author=c["author"], text=c["text"], parent=c["parent"])
            for c in vis_comments_dicts
        ]
    )
    visible_labels = {row["id"] for row in label_rows(view)} if post.labels else set()
    projected = post.model_copy(
        update={
            "revision": 0,
            "likes": vis_likes,
            "comments": vis_comments,
            "recipients": [a for a in post.recipients if a in view.allowed],
            "mentions": [a for a in post.mentions if a in view.allowed],
            "labels": [key for key in post.labels if key in visible_labels],
        }
    )
    return int(digest(projected.model_dump())[:13], 16) + 1


def brief(post: Post, view: Visible | None = None) -> dict:
    return {
        "id": post.id,
        "author": post.author,
        "revision": visible_revision(view, post) if view is not None else post.revision,
        "created": post.created,
        "text": redact_sensitive(post.text),
        "media_count": len(post.media),
    }


def details(view: Visible, post: Post, location: bool = False, *, check_media: bool = True) -> dict:
    result = {
        **brief(post, view),
        "likes": None if post.likes is None else [a for a in post.likes if a in view.allowed],
        "comments": comments(view, post),
        "media": describe_assets(view, post.media, check=check_media),
        "audience": post.audience,
        "audience_observed": post.audience is not None,
    }
    if location:
        result["location"] = redact_sensitive(post.location) if post.location else None
    if view.actor and post.author == view.actor:
        result["recipients"] = [a for a in post.recipients if a in view.allowed]
        result["mentions"] = [a for a in post.mentions if a in view.allowed]
        visible_labels = {row["id"] for row in label_rows(view)} if post.labels else set()
        result["labels"] = [key for key in post.labels if key in visible_labels]
    return result


def selected(view: Visible, author: str | None, since: int, until: int | None) -> list[Post]:
    require(since >= 0 and (until is None or until >= since), "invalid_time_window")
    if author is not None:
        require(author in view.allowed, "author_unavailable")
    result = [
        post
        for post in view.data.posts.values()
        if (author is None or post.author == author)
        and since <= post.created
        and (until is None or post.created <= until)
        and can_see(view, post)
    ]
    return sorted(result, key=lambda item: (item.created, item.id), reverse=True)


def coverage(view: Visible) -> dict:
    profile = view.scope.access.profile
    observed = view.data.observed
    gaps = [g for g in view.data.gaps if "timeline" in g or g == "synthetic_sample"]
    age = int(time.time()) - observed if observed is not None else None
    if age is not None and age < 0:
        age = None
        gaps.append("clock_skew")
    return {
        "account": profile.tag(profile.account),
        "observed_at": observed,
        "snapshot_age_seconds": age,
        "complete": False,
        "gaps": gaps,
    }


class Feed:
    def __init__(self, access: Access):
        self.access = access

    def assets(self, login: Login) -> dict:
        with self.access.read(login, media=True) as view:
            view.check_actor()
            assets = view.data.assets
            descriptions = describe_assets(view, list(assets.values()))
            return {"items": [{"id": key, **item} for key, item in zip(assets, descriptions, strict=True)]}

    def timeline(
        self,
        login: Login,
        author: str | None = None,
        since: int = 0,
        until: int | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict:
        with self.access.read(login, section="timeline") as view:
            posts = selected(view, author, since, until)
            return {**page([brief(p, view) for p in posts], offset, limit), **coverage(view), "album": author}

    def post(self, login: Login, post_id: str, include_location: bool = False, check_media: bool = False) -> dict:
        with self.access.read(login, media=check_media, section="timeline") as view:
            return {**details(view, visible_post(view, post_id), include_location), **coverage(view)}

    def favorites(
        self,
        login: Login,
        query: str = "",
        kind: str | None = None,
        label: str | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict:
        with self.access.read(login, section="favorites") as view:
            rows = []
            for f in view.data.favorites.values():
                if f.origin not in view.allowed or (f.author and f.author not in view.allowed):
                    continue
                if (kind is not None and f.kind != kind) or (label is not None and label not in f.labels):
                    continue
                if not matches(query, f.text, f.title, *f.labels):
                    continue
                rows.append(
                    {
                        "id": f.id,
                        "revision": f.revision,
                        "kind": f.kind,
                        "title": redact_sensitive(f.title),
                        "text": redact_sensitive(f.text),
                        "updated": f.updated,
                        "labels": f.labels,
                    }
                )
            return {
                **page(sorted(rows, key=lambda row: (row["updated"], row["id"]), reverse=True), offset, limit),
                "gaps": [g for g in view.data.gaps if "favorites" in g],
            }

    def note(self, login: Login, note_id: str, check_media: bool = False) -> dict:
        with self.access.read(login, media=check_media, section="favorites") as view:
            note = visible_note(view, note_id)
            return {
                "id": note.id,
                "revision": note.revision,
                "title": redact_sensitive(note.title),
                "text": redact_sensitive(note.text),
                "labels": note.labels,
                "updated": note.updated,
                "attachments": describe_assets(view, note.attachments),
            }

    def attachment(
        self,
        login: Login,
        source: Literal["post", "note"],
        source_id: str,
        revision: int,
        index: int,
        offset: int = 0,
        limit: int = MAX_READ,
    ) -> dict:
        require(offset >= 0 and 1 <= limit <= MAX_READ, "invalid_range")
        with self.access.read(login, media=True, section="timeline" if source == "post" else "favorites") as view:
            if source == "post":
                row = visible_post(view, source_id)
                assets = row.media
                current_revision = visible_revision(view, row)
            elif source == "note":
                row = visible_note(view, source_id)
                assets = row.attachments
                current_revision = row.revision
            else:
                raise ConnectionProblem("invalid_source")
            require(current_revision == revision, "revision_changed")
            require(0 <= index < len(assets), "item_unavailable")
            data, ext = read_asset(view, assets[index])
            require(offset <= len(data), "invalid_range")
            block = data[offset : offset + limit]
            end = offset + len(block)
            return {
                "format": ext,
                "revision": current_revision,
                "index": index,
                "kind": assets[index].kind,
                "variant": assets[index].variant,
                "sha256": assets[index].sha256,
                "size": len(data),
                "offset": offset,
                "next_offset": end if end < len(data) else None,
                "base64": base64.b64encode(block).decode("ascii"),
            }

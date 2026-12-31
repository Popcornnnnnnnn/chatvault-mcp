# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Shared allowlist for the local CLI and optional stdio tools."""

from __future__ import annotations

from collections.abc import Callable

from chatvault_mcp.social.archive import Archives
from chatvault_mcp.social.directory import Directory
from chatvault_mcp.social.feed import Feed
from chatvault_mcp.social.scope import Access

READ = {
    "search": "Search exact IDs, names, aliases or pinyin. Inspect typed sections before selecting a row.",
    "profile": "Look up one visible identity. Optional fields such as phone and email require explicit selection.",
    "tags": "List visible labels, or pass a tag ID to page distinct visible members.",
    "group": "Read group details and page the visible roster by ID, alias, name or pinyin.",
    "shared": "List visible groups shared with one person, even if they are not a friend.",
    "timeline": "Page a local Moments snapshot, optionally restricted to one author and inclusive Unix seconds.",
    "post": "Read one post, visible interactions and attachment slots. Location and media checks are opt-in.",
    "favorites": "Search visible favorites by text, kind and label.",
    "note": "Read one local note, including its revision and ordered attachment slots.",
    "attachment": "Read a range of an exact post or note attachment, with revision, index and SHA-256.",
}
ARCHIVE = {
    "archive": "Build a private Moments ZIP in memory. Replaces the previous handle. No remote retrieval.",
    "archive_read": "Read a range from the last ZIP on this server. The handle expires after 120 seconds.",
}
DEMO = {
    "requests": "Page synthetic incoming requests and check expiry before a rehearsal.",
    "group_code": "Read an expiring synthetic sample PNG. It cannot join a group.",
    "assets": "List verified synthetic asset IDs available for note and post rehearsals.",
}
ACTIONS = {
    "preview": (
        "Preview without dispatch. Set request.moments_adapter to synthetic for post_like or "
        "post_comment with the exact post ID and revision, or post_publish with text, an explicit audience "
        "(self, friends or selected) and optional demo image IDs in assets. Review the author and recipients. "
        "The command adapter can act on WeChat after approval."
    ),
    "simulate": "Apply once with approval. Moments adapter command runs an external helper that can change WeChat.",
    "operation_get": "Read one receipt by key. Reconcile checks stored evidence and never replays.",
}


def methods(access: Access, *, cli: bool = False) -> dict[str, Callable]:
    directory, feed, archives = Directory(access), Feed(access), Archives(access)
    result = {
        "search": directory.search,
        "profile": directory.profile,
        "tags": directory.tags,
        "group": directory.group,
        "shared": directory.shared,
        "timeline": feed.timeline,
        "post": feed.post,
        "favorites": feed.favorites,
        "note": feed.note,
        "attachment": feed.attachment,
    }
    if cli:
        result["save"] = archives.save
    else:
        result.update(archive=archives.export, archive_read=archives.read)
    if access.synthetic:
        result.update(requests=directory.requests, group_code=directory.group_code, assets=feed.assets)
    if access.sandbox:
        from chatvault_mcp.social.actions import Actions

        actions = Actions(access)
        result.update(preview=actions.preview, simulate=actions.simulate, operation_get=actions.get)
    return result


def envelope(access: Access, result: dict) -> dict:
    return {
        "state": "ok",
        **result,
        "schema": "wechat.social.v1",
        "source": "synthetic" if access.synthetic else "local_snapshot",
        "synthetic": access.synthetic,
        "native_verified": result.get("native_verified", False),
        "live": False,
        "network_used": False,
        "external_dispatch": result.get("external_dispatch", False),
        "delivery": "not_applicable",
    }

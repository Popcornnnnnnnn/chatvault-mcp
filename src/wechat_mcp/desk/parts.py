# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Exact fixture representations. A voice is never converted into a generic file."""

from __future__ import annotations

import hashlib

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.desk.events import safe_text
from wechat_mcp.desk.store import Session
from wechat_mcp.social.feed import read_asset
from wechat_mcp.social.scope import require

MEDIA = {"voice", "image", "file", "video", "sticker"}


def read(ctx: Session, kind: str, key: str) -> bytes:
    require(ctx.demo and ctx.view.scope.media, "media_required")
    if kind == "voice" and key == "voice":
        from wechat_mcp.desk.demo import voice

        return voice()
    if kind == "sticker" and key == "animation":
        from wechat_mcp.media_jobs.demo import _two_frames

        return _two_frames()
    item = ctx.view.data.assets.get(key)
    require(item and item.kind == kind, "representation_unavailable")
    raw, _ = read_asset(ctx.view, item)
    return raw


def output(ctx: Session, kind: str, text: str = "", asset: str | None = None) -> dict:
    require(kind != "unknown", "representation_unavailable")
    # A safe template and an ordinary observation can still expand to a private identifier.
    try:
        safe_text(text)
    except ValueError:
        raise ConnectionProblem("unsafe_rendered_text") from None
    result = {"kind": kind, "text": text, "asset": asset}
    if kind in MEDIA:
        require(asset, "representation_unavailable")
        raw = read(ctx, kind, asset)
        result.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    else:
        require(text.strip() and len(text) <= 8192 and not asset, "representation_unavailable")
    return result


def content(ctx: Session, item: dict) -> bytes:
    if not item["asset"]:
        return item["text"].encode()
    raw = read(ctx, item["kind"], item["asset"])
    require(len(raw) == item["size"] and hashlib.sha256(raw).hexdigest() == item["sha256"], "asset_changed")
    return raw

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""A bounded Moments ZIP. The owner can save it locally, stdio clients get a short-lived range handle."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import threading
import time
import zipfile
from dataclasses import dataclass, field

from pydantic import Field

from wechat_mcp.companion.profile import ConnectionProblem, ConversationID, StrictRecord, checked_directory
from wechat_mcp.media_jobs.model import MAX_JOB_BYTES, MAX_READ, Login
from wechat_mcp.messaging.model import digest
from wechat_mcp.private_files import private_output
from wechat_mcp.social.feed import coverage, details, read_asset, selected
from wechat_mcp.social.scope import Access, Visible, require

HANDLE_TTL = 120


class Selection(StrictRecord):
    login: Login
    author: ConversationID | None = None
    since: int = Field(default=0, ge=0)
    until: int | None = Field(default=None, ge=0)
    limit: int = Field(default=50, ge=1, le=500)
    include_media: bool = False
    include_location: bool = False


def _scope(view: Visible) -> str:
    return digest(view.scope.identity, view.scope.view.revision, view.scope.timeline, view.revision)


@dataclass(frozen=True)
class Archive:
    handle: str
    scope: str
    login: Login
    media: bool
    count: int
    missing: int
    has_more: bool
    gaps: list[str]
    sha256: str
    data: bytes = field(repr=False)

    def receipt(self) -> dict:
        return {
            "state": "partial" if self.missing or "incomplete_timeline" in self.gaps else "completed",
            "has_more": self.has_more,
            "gaps": self.gaps,
            "posts": self.count,
            "missing": self.missing,
            "sha256": self.sha256,
            "size": len(self.data),
        }


def build(view: Visible, selection: Selection) -> Archive:
    require("timeline_unavailable" not in view.data.gaps, "timeline_unavailable")
    entries = selected(view, selection.author, selection.since, selection.until)
    buffer = io.BytesIO()
    missing = 0
    manifest = {
        "schema": "wechat.social.archive.v1",
        "source": "synthetic" if view.scope.access.synthetic else "local_snapshot",
        **coverage(view),
        "selection": selection.model_dump(exclude={"login"}),
        "posts": [],
        "has_more": len(entries) > selection.limit,
    }
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for seq, post in enumerate(entries[: selection.limit]):
            item = details(view, post, selection.include_location, check_media=False)
            if selection.include_media:
                for index, (asset, entry) in enumerate(zip(post.media, item["media"], strict=True)):
                    try:
                        raw, ext = read_asset(view, asset)
                    except ConnectionProblem as exc:
                        entry["status"] = exc.code
                        missing += 1
                        continue
                    entry.update(status="available", sha256=asset.sha256)
                    require(buffer.tell() + len(raw) <= MAX_JOB_BYTES, "archive_too_large")
                    name = f"media/{seq:04d}-{index:04d}.{ext}"
                    archive.writestr(zipfile.ZipInfo(name), raw)
                    entry["path"] = name
            manifest["posts"].append(item)
        document = json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode()
        require(buffer.tell() + len(document) <= MAX_JOB_BYTES, "archive_too_large")
        archive.writestr(zipfile.ZipInfo("manifest.json"), document)
    raw = buffer.getvalue()
    require(len(raw) <= MAX_JOB_BYTES, "archive_too_large")
    with zipfile.ZipFile(io.BytesIO(raw)) as saved:
        require(saved.testzip() is None and saved.read("manifest.json") == document, "archive_invalid")
        for post in manifest["posts"]:
            for item in post["media"]:
                if "path" in item:
                    data = saved.read(item["path"])
                    require(
                        len(data) == item["size"] and hashlib.sha256(data).hexdigest() == item["sha256"],
                        "archive_invalid",
                    )
    return Archive(
        secrets.token_hex(24),
        _scope(view),
        selection.login,
        selection.include_media,
        len(manifest["posts"]),
        missing,
        manifest["has_more"],
        manifest["gaps"],
        hashlib.sha256(raw).hexdigest(),
        raw,
    )


class Archives:
    def __init__(self, access: Access):
        self.access = access
        self._current: Archive | None = None
        self._deadline = 0.0
        self._lock = threading.Lock()

    def export(self, selection: Selection) -> dict:
        with self._lock:
            with self.access.read(selection.login, media=selection.include_media, section="timeline") as view:
                result = build(view, selection)
            self._current = result
            self._deadline = time.monotonic() + HANDLE_TTL
            return {**result.receipt(), "handle": result.handle, "expires_in": HANDLE_TTL}

    def _check_expiry(self) -> None:
        if self._current and time.monotonic() >= self._deadline:
            self._current = None
            raise ConnectionProblem("archive_expired")

    def read(self, login: Login, handle: str, offset: int = 0, limit: int = MAX_READ) -> dict:
        require(offset >= 0 and 1 <= limit <= MAX_READ, "invalid_range")
        with self._lock:
            self._check_expiry()
            current = self._current
            require(
                current and current.login == login and secrets.compare_digest(handle.encode(), current.handle.encode()),
                "archive_unavailable",
            )
            with self.access.read(login, media=current.media) as view:
                require(_scope(view) == current.scope, "scope_changed")
                require(offset <= len(current.data), "invalid_range")
                chunk = current.data[offset : offset + limit]
                end = offset + len(chunk)
                result = {
                    **current.receipt(),
                    "base64": base64.b64encode(chunk).decode("ascii"),
                    "offset": offset,
                    "next_offset": end if end < len(current.data) else None,
                }
            self._check_expiry()
            return result

    def save(self, selection: Selection) -> dict:
        """A local owner operation. No arbitrary paths or overwrites."""
        root = self.access.profile.root / "social-exports"
        with self.access.read(selection.login, media=selection.include_media, section="timeline") as view:
            result = build(view, selection)
        root.mkdir(mode=0o700, exist_ok=True)
        path = checked_directory(root) / ("moments-" + secrets.token_hex(12) + ".zip")
        with (
            private_output(path, replace=False) as out,
            self.access.read(selection.login, media=selection.include_media) as view,
        ):
            require(_scope(view) == result.scope, "scope_changed")
            out.write(result.data)
        return {**result.receipt(), "path": str(path)}

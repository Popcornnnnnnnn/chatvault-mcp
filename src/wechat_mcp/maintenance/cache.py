# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Review and clear one exact set of reproducible files. Never traverse a cache tree."""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from wechat_mcp import __version__, update
from wechat_mcp.maintenance import releases, storage
from wechat_mcp.maintenance.common import MaintenanceError, document, encoded, require
from wechat_mcp.maintenance.storage import Entry

KINDS = ("release", "vision")
TTL = 120
MAX_HELPER = 16 * 1024 * 1024


def _path(kind: str) -> Path:
    if kind == "release":
        expected = Path.home() / ".config" / "wechat-mcp" / "update-check.json"
        # The CLI's optional custom update location never grants permission to delete there.
        require(expected == update.default_cache_path(), "protected")
        return expected
    require(kind == "vision", "unknown_cache")
    from wechat_mcp.db.multimodal_index import VisionOCRBackend

    return VisionOCRBackend()._cache_binary_path()


def _receipt(name: str) -> str:
    return f".{name}.receipt.json"


def _proof(entry: Entry) -> dict:
    return {
        "schema": "wechat.vision-cache.v1",
        "source": entry.name,
        "sha256": entry.sha256,
        "bytes": entry.size,
        "device": entry.device,
        "inode": entry.inode,
        "modified": entry.modified,
    }


def install_vision(compiled: Path, target: Path) -> None:
    """The only place that marks a freshly compiled default helper as disposable."""
    require(target == _path("vision"), "protected")
    with storage.directory(target.parent, exclusive=True) as fd:
        name = target.name
        with storage.directory(compiled.parent) as source:
            entry = replace(storage.read(source, compiled.name, MAX_HELPER)[0], name=name)
        require(entry.mode & 0o100, "protected")
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise MaintenanceError("cache_changed")
        key = _receipt(name)
        try:
            prior, data = storage.read(fd, key)
            old = document(data)
            require(
                old.keys() == _proof(entry).keys()
                and old["schema"] == "wechat.vision-cache.v1"
                and old["source"] == name
                and isinstance(old["sha256"], str)
                and len(old["sha256"]) == 64
                and all(c in "0123456789abcdef" for c in old["sha256"])
                and all(type(old[k]) is int for k in ("bytes", "device", "inode", "modified"))
                and encoded(old) == data,
                "protected",
            )
        except FileNotFoundError:
            prior = None
        # Publish the receipt first. A crash can leave a receipt without a helper,
        # which the next build can replace. An unmarked existing helper stays protected.
        storage.publish(fd, key, encoded(_proof(entry)), prior)
        os.link(compiled, name, dst_dir_fd=fd, follow_symlinks=False)
        compiled.unlink()
        require(storage.read(fd, name, MAX_HELPER)[0].content_identity() == entry.content_identity(), "cache_changed")


def _files(fd: int, name: str, kind: str) -> tuple[Entry, ...]:
    if kind == "release":
        entry, raw = storage.read(fd, name)
        releases.validate_cache(raw)
        return (entry,)
    helper = storage.read(fd, name, MAX_HELPER)[0]
    try:
        receipt, raw = storage.read(fd, _receipt(name))
    except FileNotFoundError:
        raise MaintenanceError("protected") from None
    require(helper.mode & 0o100 and raw == encoded(_proof(helper)), "protected")
    return helper, receipt


@contextmanager
def _snapshot(kind: str, *, exclusive: bool = False) -> Iterator[tuple[int, tuple[Entry, ...]]]:
    with ExitStack() as stack:
        try:
            path = _path(kind)
            fd = stack.enter_context(storage.directory(path.parent, exclusive=exclusive))
            selected = _files(fd, path.name, kind)
        except FileNotFoundError:
            raise MaintenanceError("missing") from None
        except (OSError, ValueError, RuntimeError):
            raise MaintenanceError("protected") from None
        try:
            yield fd, selected
        except OSError:
            raise MaintenanceError("cleanup_incomplete" if exclusive else "protected") from None


def _count(entries: tuple[Entry, ...]) -> dict:
    return {"bytes": sum(e.size for e in entries), "files": len(entries)}


def inspect(kind: str) -> dict:
    try:
        with _snapshot(kind) as (_, items):
            return {"kind": kind, "state": "ready", **_count(items)}
    except MaintenanceError as exc:
        state = exc.code if exc.code in ("missing", "busy", "unsupported") else "protected"
        return {"kind": kind, "state": state, "files": 0, "bytes": 0}


def inventory() -> list[dict]:
    return [inspect(kind) for kind in KINDS]


def _plan(kind: str, fd: int, items: tuple[Entry, ...], scope: str, now: int) -> dict:
    parent = os.fstat(fd)
    data = {"kind": kind, **_count(items), "created": now, "expires_at": now + TTL}
    identity = [__version__, scope, os.geteuid(), parent.st_dev, parent.st_ino, data, [asdict(item) for item in items]]
    return {**data, "fingerprint": hashlib.sha256(encoded(identity)).hexdigest()}


def review(kind: str, *, scope: str = "cli", now: int | None = None) -> dict:
    with _snapshot(kind) as (fd, items):
        return _plan(kind, fd, items, scope, int(time.time()) if now is None else now)


def clear(plan: dict, *, approved: bool, scope: str = "cli", now: int | None = None) -> dict:
    require(approved is True, "confirmation_required")
    require(isinstance(plan, dict) and plan.get("kind") in KINDS, "invalid_plan")
    kind = plan["kind"]
    created = plan.get("created")
    require(type(created) is int, "invalid_plan")
    try:
        with _snapshot(kind, exclusive=True) as (fd, items):
            current = _plan(kind, fd, items, scope, created)
            require(hmac.compare_digest(encoded(plan), encoded(current)), "cache_changed")
            moment = int(time.time()) if now is None else now
            require(created <= moment < current["expires_at"], "confirmation_expired")
            storage.retire(fd, items)
            for item in items:
                try:
                    os.stat(item.name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise MaintenanceError("cleanup_incomplete")
            return {"state": "cleared", "kind": kind, **_count(items)}
    except MaintenanceError as exc:
        if exc.code in ("missing", "protected", "invalid_cache", "invalid_document", "invalid_release"):
            raise MaintenanceError("cache_changed") from None
        raise


def discard_failed_vision(path: Path, original: os.stat_result, *, custom: bool) -> None:
    """Keep a replacement intact if an OCR subprocess failed while another worker rebuilt its helper."""
    try:
        with storage.directory(path.parent, exclusive=True) as fd:
            if custom:
                entries = (storage.read(fd, path.name, MAX_HELPER)[0],)
            else:
                require(path == _path("vision"), "protected")
                entries = _files(fd, path.name, "vision")
            item = entries[0]
            if (item.device, item.inode, item.changed) == (original.st_dev, original.st_ino, original.st_ctime_ns):
                storage.retire(fd, entries)
    except (MaintenanceError, OSError):
        # An unavailable helper always falls back to Swift. Cleanup is best effort.
        return

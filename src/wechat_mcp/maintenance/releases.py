# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Compare stable project releases. A failed refresh never becomes a current-version result."""

from __future__ import annotations

import http.client
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Literal

from wechat_mcp import __version__, update
from wechat_mcp.maintenance import storage
from wechat_mcp.maintenance.common import MaintenanceError, document, encoded, require
from wechat_mcp.private_files import reject_path_symlinks

PROJECT = f"https://github.com/{update.REPO}"
API_PATH = f"/repos/{update.REPO}/releases/latest"
MAX_RESPONSE = 512 * 1024
STABLE = re.compile(r"v?(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
CACHE_KEYS = {"tag_name", "latest_version", "checked_at", "release_url", "wheel_url"}


def _tag(value: object) -> str:
    if not isinstance(value, str) or not STABLE.fullmatch(value):
        raise MaintenanceError("invalid_release")
    return value


def _link(tag: str) -> str:
    return f"{PROJECT}/releases/tag/{tag}"


def validate_cache(data: bytes) -> dict:
    """Accept only the release record written for this repository. Never follow a URL from it."""
    obj = document(data)
    require(obj.keys() == CACHE_KEYS, "invalid_cache")
    tag = _tag(obj["tag_name"])
    checked = obj["checked_at"]
    require(type(checked) in (float, int) and 0 < checked < 253402300800 and math.isfinite(checked), "invalid_cache")
    require(obj["latest_version"] == tag.removeprefix("v") and obj["release_url"] == _link(tag), "invalid_cache")
    wheel = obj["wheel_url"]
    if wheel is not None:
        prefix = f"{PROJECT}/releases/download/{tag}/"
        require(
            isinstance(wheel, str)
            and wheel.startswith(prefix)
            and re.fullmatch(r"(?:(?:popcornnn_)?wechat_mcp)-[A-Za-z0-9._+-]{1,200}\.whl", wheel[len(prefix) :]),
            "invalid_cache",
        )
    return obj


def online_allowed() -> bool:
    return not (os.environ.get("CI") or update._is_truthy(os.environ.get(update.ENV_DISABLE)))


def fetch() -> dict:
    """One bounded request with no redirects, custom URL, credentials or installer."""
    require(online_allowed(), "updates_disabled")
    connection = http.client.HTTPSConnection("api.github.com", timeout=5)
    try:
        connection.request(
            "GET",
            API_PATH,
            headers={"Accept": "application/vnd.github+json", "User-Agent": f"wechat-mcp/{__version__}"},
        )
        response = connection.getresponse()
        require(response.status == 200, "update_unavailable")
        return document(response.read(MAX_RESPONSE + 1), MAX_RESPONSE)
    finally:
        connection.close()


def capture(path: Path) -> bytes:
    if os.name == "posix":
        with storage.directory(path.parent) as fd:
            return storage.read(fd, path.name)[1]
    # On other platforms preserve the existing CLI cache reader. Cleanup remains unavailable.
    reject_path_symlinks(path)
    info = path.lstat()
    require(info.st_nlink == 1 and path.is_file() and 0 < info.st_size <= storage.MAX_DATA, "protected")
    with path.open("rb") as stream:
        return stream.read(storage.MAX_DATA + 1)


def background_due(path: Path) -> bool:
    """Only refresh missing or recognized stale records. A protected file cannot be updated."""
    if not online_allowed():
        return False
    try:
        value = validate_cache(capture(path))
    except FileNotFoundError:
        return True
    except (OSError, ValueError, MaintenanceError):
        return False
    return time.time() - value["checked_at"] >= update.CHECK_INTERVAL_SECONDS


def save(path: Path, payload: dict) -> bool:
    """Keep public metadata separate from profiles, receipts and unrelated files."""
    try:
        data = encoded(payload)
        validate_cache(data)
        reject_path_symlinks(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            with storage.directory(path.parent, exclusive=True) as fd:
                try:
                    prior, old = storage.read(fd, path.name)
                    validate_cache(old)
                except FileNotFoundError:
                    prior = None
                storage.publish(fd, path.name, data, prior)
                return storage.read(fd, path.name)[1] == data
        if path.exists():
            validate_cache(capture(path))
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            temp = Path(tmp) / "release"
            temp.write_bytes(data)
            os.replace(temp, path)
        return capture(path) == data
    except (MaintenanceError, OSError, TypeError, ValueError, OverflowError):
        return False


def _compare(tag: str) -> dict:
    latest = _tag(tag).removeprefix("v")
    require(update._parse_version(__version__) is not None, "invalid_local_version")
    state = (
        "available"
        if update.is_newer_version(latest, __version__)
        else ("ahead" if update.is_newer_version(__version__, latest) else "current")
    )
    return {"latest": latest, "state": state, "update_available": state == "available"}


def cached(now: int | None = None) -> dict:
    moment = int(time.time()) if now is None else now
    base = {"source": "cache", "current": __version__, "update_available": None, "network_used": False}
    try:
        data = validate_cache(capture(update.default_cache_path()))
    except FileNotFoundError:
        return {**base, "state": "not_checked"}
    except (OSError, MaintenanceError, ValueError):
        return {**base, "state": "invalid_cache"}
    stamp = int(data["checked_at"])
    base.update(checked_at=stamp, latest=data["latest_version"])
    if moment < stamp or moment - stamp >= update.CHECK_INTERVAL_SECONDS:
        return {**base, "state": "stale"}
    return {**base, **_compare(data["tag_name"])}


def check(source: Literal["cache", "supplied", "github"] = "cache", *, release: dict | None = None) -> dict:
    """A supplied document is a dry comparison, never persisted as an online check."""
    require((source == "supplied") == (release is not None), "invalid_request")
    if source == "cache":
        return cached()
    require(source in ("supplied", "github"), "invalid_request")
    if source == "github":
        require(online_allowed(), "updates_disabled")
        try:
            release = fetch()
        except (OSError, ValueError, http.client.HTTPException, MaintenanceError):
            raise MaintenanceError("update_unavailable") from None
    require(isinstance(release, dict), "invalid_release")
    tag = _tag(release.get("tag_name"))
    require(release.get("draft") is False and release.get("prerelease") is False, "invalid_release")
    require(release.get("html_url") == _link(tag), "wrong_project")
    result = {
        **_compare(tag),
        "current": __version__,
        "source": source,
        "network_used": source == "github",
        "cached": False,
    }
    if source == "github":
        stamp = int(time.time())
        result.update(
            checked_at=stamp,
            cached=save(
                update.default_cache_path(),
                {
                    "checked_at": stamp,
                    "latest_version": result["latest"],
                    "tag_name": tag,
                    "release_url": _link(tag),
                    "wheel_url": None,
                },
            ),
        )
    return result

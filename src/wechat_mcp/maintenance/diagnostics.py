# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Startup checks for this package and explicitly selected project components only."""

from __future__ import annotations

import os
import platform
import re
import selectors
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from importlib import metadata
from pathlib import Path

from wechat_mcp import __version__, update
from wechat_mcp.companion.client import PROTOCOL, executable_path
from wechat_mcp.companion.database import file_id
from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.companion.profile import ConnectionProblem, Profile, checked_directory
from wechat_mcp.maintenance.common import MaintenanceError, document, require
from wechat_mcp.media_jobs.model import Login

DIST = "popcornnn-wechat-mcp"
DESKTOP_PROTOCOL = 1
SCHEMA = "wechat.maintenance.v1"
PRODUCTS = {"wechat-companion": PROTOCOL, "wechat-desk": DESKTOP_PROTOCOL}


def _installed() -> str | None:
    try:
        value = metadata.version(DIST)
    except (metadata.PackageNotFoundError, OSError, ValueError):
        return None
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}(?:\.?(?:dev|a|b|rc)[0-9]+)?", value)
        else None
    )


def about() -> dict:
    method = update.detect_install_method()
    if method == "source" and {"site-packages", "dist-packages"}.intersection(Path(__file__).parts):
        method = "environment"
    return {
        "schema": SCHEMA,
        "product": "WeChat MCP",
        "distribution": DIST,
        "version": __version__,
        "installed_version": _installed(),
        "method": method,
        "license": "GPL-3.0-or-later",
        "repository": update.REPO,
        "system": platform.system(),
        "system_version": platform.mac_ver()[0] if sys.platform == "darwin" else platform.release().split("-")[0],
        "architecture": platform.machine(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "companion_protocol": PROTOCOL,
        "desktop_protocol": DESKTOP_PROTOCOL,
        "native_verified": False,
        "external_dispatch": False,
    }


def component_report(source: Path, *, window_status: bool = False, timeout: float = 5) -> bytes:
    # This is the same owner trust boundary as companion desktop. Do not pass a
    # profile, HOME or credentials. Bound both output and elapsed time.
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        [str(source), "--window-status" if window_status else "--build-info"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd="/",
        env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
    ) as process:
        try:
            data = bytearray()
            with selectors.DefaultSelector() as events:
                events.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    require(remaining > 0 and events.select(remaining), "component_unavailable")
                    part = os.read(process.stdout.fileno(), 4097 - len(data))
                    if not part:
                        break
                    data.extend(part)
                    require(len(data) <= 4096, "invalid_document")
            require(process.wait(timeout=max(0, deadline - time.monotonic())) == 0, "component_unavailable")
            return bytes(data)
        finally:
            if process.poll() is None:
                process.kill()


def component(binary: Path, product: str) -> dict:
    """Inspect a trusted local executable selected by the owner, with no profile attached."""
    source = executable_path(binary)
    require(source.name == product and product in PRODUCTS, "unexpected_binary")
    before = source.stat()
    data = document(component_report(source), 4096)
    require(data.get("product") == product, "wrong_product")
    require(data.get("version") == __version__, "version_mismatch")
    require(data.get("protocol") == str(PRODUCTS[product]), "unsupported_protocol")
    after = executable_path(source).stat()
    require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns, "component_changed")
    return {"version": __version__, "protocol": PRODUCTS[product]}


def _store_stamp(path: Path) -> tuple:
    identity = file_id(path)
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise MaintenanceError("store_busy")
    info = path.lstat()
    require((info.st_dev, info.st_ino) == identity, "store_changed")
    return identity, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _binding(profile: Profile) -> Login:
    """Read only the desktop ownership row. Leave recovery and schema changes to the owner tool."""
    folder = checked_directory(profile.root / "desktop")
    path = folder / "desk.sqlite"
    identity = _store_stamp(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        required = {
            "owner",
            "configs",
            "reviews",
            "seen",
            "operations",
            "parts",
            "effects",
            "decisions",
            "cursors",
            "clocks",
            "archive",
            "payments",
            "retired",
            "alerts",
            "rosters",
            "visits",
        }
        params = ",".join("?" for _ in required)
        tables = db.execute(
            f"SELECT count(DISTINCT name) FROM sqlite_schema WHERE type='table' AND name IN ({params})", tuple(required)
        )
        require(tables.fetchone()[0] == len(required), "invalid_store")
        row = db.execute("SELECT binding,login,version FROM owner WHERE id=1").fetchone()
        require(bool(row) and row[0] == profile.scope_id, "wrong_workspace")
        require(row[2] == 1, "unsupported_store")
        login = Login.model_validate_json(row[1])
    require(_store_stamp(path) == identity, "store_changed")
    return login


def _profile(manager: ConnectionManager, login: Login | None = None) -> dict:
    profile = manager.profile
    policy = profile.policy()
    policy.check("read")
    policy.check("events")
    bound = _binding(profile)
    require(login is None or login == bound, "wrong_login")
    status = manager.status()
    require(status["snapshot"] == "available", "snapshot_unavailable")
    if status["protocol"] != PROTOCOL:
        raise MaintenanceError(status["state"] if status["state"] != "ready" else "unsupported_protocol")
    # Another ready registration, even for the same account, cannot replace the bound one.
    item = next((item for item in status["instances"] if item["id"] == bound.instance), None)
    require(bool(item) and item["generation"] == bound.generation, "wrong_login")
    if item["state"] != "ready":
        raise MaintenanceError(item["state"])
    require({"events", "read"} <= set(item["grants"]), "permission_denied")
    require(profile.policy() == policy, "policy_changed")
    return {"source": policy.source, "protocol": PROTOCOL, "bound": True}


def diagnose(
    *,
    profile: Path | None = None,
    companion: Path | None = None,
    app: Path | None = None,
    manager: ConnectionManager | None = None,
    login: Login | None = None,
) -> dict:
    """An offline startup check is separate from verification of a particular client."""
    info = about()
    checks = []

    def add(key: str, code: str = "ok", **details):
        checks.append({"id": key, "code": code, **details})

    def probe(key, action):
        try:
            details = action()
        except (ConnectionProblem, MaintenanceError) as exc:
            add(key, exc.code)
        except (OSError, sqlite3.Error, ValueError, TypeError, LookupError, subprocess.SubprocessError, RecursionError):
            add(key, "unavailable")
        else:
            add(key, **details)

    def sqlite_check():
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE sample USING fts5(word, tokenize='trigram')")
            db.execute("INSERT INTO sample VALUES('workspace')")
            require(
                db.execute("SELECT count(*) FROM sample WHERE sample MATCH 'space'").fetchone() == (1,),
                "fts_unavailable",
            )
        return {}

    def profile_check():
        if manager is not None:
            return _profile(manager, login)
        if profile is None or companion is None:
            raise MaintenanceError("companion_required")
        with closing(ConnectionManager(Profile(profile), executable_path(companion))) as opened:
            return _profile(opened)

    add("python", "ok" if sys.version_info >= (3, 10) else "unsupported_runtime")
    add(
        "package",
        "ok"
        if info["version"] == info["installed_version"]
        else ("version_mismatch" if info["installed_version"] else "metadata_missing"),
    )
    probe("search", sqlite_check)
    if companion is not None:
        probe("companion", lambda: component(companion, "wechat-companion"))
    if app is not None:
        probe("desktop", lambda: component(app, "wechat-desk"))
    if profile is not None or manager is not None:
        if any(c["id"] == "companion" and c["code"] != "ok" for c in checks):
            add("workspace", "companion_required")
        else:
            probe("workspace", profile_check)

    errors = [c for c in checks if c["code"] != "ok"]
    return {
        "schema": SCHEMA,
        "state": "ready" if not errors else ("warning" if all(c["id"] == "package" for c in errors) else "blocked"),
        "about": info,
        "checks": checks,
        "native_verified": False,
        "network_used": False,
        "external_dispatch": False,
        "client_accessed": False,
    }

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Explicit, private fixture state. Missing or replaced stores never initialize on use."""

from __future__ import annotations

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from wechat_mcp.companion.database import file_id, transaction
from wechat_mcp.companion.profile import ConnectionProblem, Profile, checked_directory, read_json
from wechat_mcp.private_files import private_output
from wechat_mcp.reply.receipts import account_scope

_OPERATIONS = """
CREATE TABLE operations (
    operation_id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE, target_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL, plan_hash TEXT NOT NULL, proof_hash TEXT NOT NULL,
    stream TEXT NOT NULL, action TEXT NOT NULL, draft INTEGER NOT NULL,
    state TEXT NOT NULL, reason TEXT NOT NULL, created REAL NOT NULL,
    attempt_id TEXT UNIQUE, started REAL, finished REAL, verified REAL,
    result_id TEXT, missing_resources INTEGER, observation TEXT, checked REAL, uncertainty TEXT
);
"""
_FIXTURE = """
CREATE TABLE messages (
    operation_id TEXT PRIMARY KEY, stream TEXT NOT NULL, session TEXT NOT NULL, sender TEXT NOT NULL,
    message_id TEXT NOT NULL UNIQUE, created REAL NOT NULL, draft INTEGER NOT NULL,
    kind TEXT NOT NULL, text TEXT NOT NULL, parent_id TEXT, parent_hash TEXT, mentions TEXT NOT NULL,
    asset_name TEXT, asset_data BLOB
);
CREATE TABLE reads (
    operation_id TEXT PRIMARY KEY, stream TEXT NOT NULL, session TEXT NOT NULL, head TEXT NOT NULL,
    unread INTEGER NOT NULL, actor TEXT NOT NULL
);
CREATE TABLE recalls (
    operation_id TEXT PRIMARY KEY, stream TEXT NOT NULL, session TEXT NOT NULL,
    source_id TEXT NOT NULL, source_hash TEXT NOT NULL, actor TEXT NOT NULL, UNIQUE(stream,source_id)
);
CREATE TABLE favorites (
    operation_id TEXT PRIMARY KEY, stream TEXT NOT NULL, session TEXT NOT NULL, source_id TEXT NOT NULL,
    source_hash TEXT NOT NULL, missing_resources INTEGER NOT NULL, actor TEXT NOT NULL, UNIQUE(stream,source_id)
);
"""
_STORES = {"operations": _OPERATIONS, "fixture": _FIXTURE}


def synthetic_actor(profile: Profile) -> str:
    if profile.policy().source != "synthetic":
        raise ConnectionProblem("synthetic_profile_required")
    marker = read_json(profile.snapshot() / ".demo-ready.json")
    actor = marker.get("wxid")
    if (
        marker.get("schema") != "wechat.core.demo.v1"
        or not isinstance(actor, str)
        or not actor.startswith("wxid_test_")
        or account_scope(actor) != profile.account
    ):
        raise ConnectionProblem("wrong_demo_owner")
    return actor


def initialize_workspace(profile: Profile) -> None:
    """Only called at the owner's request when creating a new synthetic profile."""
    from wechat_mcp.demo import _make_demo_png

    synthetic_actor(profile)
    root = profile.root / "action-sandbox"
    root.mkdir(mode=0o700)
    for name in ("assets", "stickers"):
        (root / name).mkdir(mode=0o700)
    for name, content in (
        ("assets/sample.png", _make_demo_png()),
        ("assets/note.txt", b"offline demo\n"),
        ("stickers/example.png", _make_demo_png(16, 16)),
    ):
        with private_output(root / name, replace=False) as output:
            output.write(content)
    for name, schema in _STORES.items():
        path = root / (name + ".sqlite")
        with private_output(path, replace=False):
            pass
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript(schema)
            db.execute("CREATE TABLE owner (scope TEXT PRIMARY KEY, role TEXT NOT NULL)")
            db.execute("INSERT INTO owner VALUES (?,?)", (profile.scope_id, name))
    profile.update(grants=["read", "events", "media", "write"])


class Workspace:
    """Separate receipt and fixture databases. Never use a default path or a live queue."""

    def __init__(self, profile: Profile):
        self.profile = profile
        self.actor = synthetic_actor(profile)
        self.root = checked_directory(profile.root / "action-sandbox")
        self._identity = self._directory_id()
        try:
            self._files = {name: file_id(self.root / (name + ".sqlite")) for name in _STORES}
        except OSError:
            raise ConnectionProblem("missing_sandbox_store") from None
        for name in _STORES:
            with self.open(name):
                pass

    def _directory_id(self) -> tuple[int, int]:
        info = checked_directory(self.root).stat()
        return info.st_dev, info.st_ino

    def check(self) -> None:
        if self._directory_id() != self._identity or synthetic_actor(self.profile) != self.actor:
            raise ConnectionProblem("sandbox_changed")

    @contextmanager
    def open(self, name: str, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.check()
        path = self.root / (name + ".sqlite")
        with transaction(path, self._files[name], write=write) as db:
            row = db.execute("SELECT scope,role FROM owner").fetchall()
            if len(row) != 1 or tuple(row[0]) != (self.profile.scope_id, name):
                raise ConnectionProblem("sandbox_owner_mismatch")
            yield db

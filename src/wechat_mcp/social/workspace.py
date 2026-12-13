# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Private, explicit fixture state. Only the synthetic workspace has write operations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager

from wechat_mcp.companion.client import MAX_REGISTRY, Registration, publish_registration
from wechat_mcp.companion.database import file_id, transaction
from wechat_mcp.companion.profile import ConnectionProblem, Profile, checked_directory, private_bytes
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.messaging.workspace import synthetic_actor
from wechat_mcp.private_files import private_output
from wechat_mcp.social.records import Data

_SCHEMA = """
CREATE TABLE owner(scope TEXT PRIMARY KEY, instance TEXT, generation INTEGER, version INTEGER);
CREATE TABLE fixture(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, payload TEXT NOT NULL);
CREATE TABLE operations(
    id TEXT PRIMARY KEY, key_hash TEXT UNIQUE NOT NULL,
    action TEXT NOT NULL, scope TEXT NOT NULL, media INTEGER NOT NULL, fingerprint TEXT NOT NULL,
    plan TEXT NOT NULL, approval TEXT NOT NULL, expected TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL,
    reason TEXT NOT NULL, applied REAL, verified REAL, outcomes TEXT, pending_subject TEXT, reserved_fixture TEXT,
    prior_fixture TEXT UNIQUE, committed_fixture TEXT
);
CREATE UNIQUE INDEX one_pending_request ON operations(pending_subject) WHERE state='unknown';
"""


def initialize(profile: Profile, *, clip: bytes | None = None) -> None:
    """Called only by init-demo on a new directory, with explicit owner opt-in."""
    from wechat_mcp.social.demo import seed

    actor = synthetic_actor(profile)
    state = Registration.decode(private_bytes(profile.root / "instances.json", MAX_REGISTRY))
    if len(state.instances) != 1 or state.instances[0].account != profile.account:
        raise ConnectionProblem("wrong_demo_owner")
    item = state.instances[0]
    root = profile.root / "social"
    root.mkdir(mode=0o700)
    (root / "assets").mkdir(mode=0o700)
    seed_data = seed(actor, root / "assets", clip=clip)
    db_path = root / "social.sqlite"
    with private_output(db_path, replace=False):
        pass
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.executescript(_SCHEMA)
        db.execute("INSERT INTO owner VALUES(?,?,?,1)", (profile.scope_id, item.id, item.generation))
        db.execute("INSERT INTO fixture VALUES(1,1,?)", (seed_data.model_dump_json(),))
    registry = state.model_dump()
    rooms = registry["instances"][0]["conversations"]
    existing = {r["id"] for r in rooms}
    for who in seed_data.contacts:
        if who not in existing:
            rooms.append({"id": who, "head": 0, "events": []})
    publish_registration(profile, json.dumps(registry).encode())
    profile.update(conversations=[r["id"] for r in rooms], grants=["read", "media", "events", "write"])


class Workspace:
    def __init__(self, profile: Profile):
        self.profile = profile
        self.actor = synthetic_actor(profile)
        self.root = checked_directory(profile.root / "social")
        self.path = self.root / "social.sqlite"
        self.identity = file_id(self.path)
        with self.open():
            pass

    @contextmanager
    def open(self, login: Login | None = None, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self.actor != synthetic_actor(self.profile):
            raise ConnectionProblem("wrong_demo_owner")
        with transaction(self.path, self.identity, write=write) as db:
            owners = db.execute("SELECT scope,instance,generation,version FROM owner").fetchall()
            if len(owners) != 1 or owners[0]["scope"] != self.profile.scope_id or owners[0]["version"] != 1:
                raise ConnectionProblem("social_owner_mismatch")
            if login and (login.instance, login.generation) != (owners[0]["instance"], owners[0]["generation"]):
                raise ConnectionProblem("social_login_changed")
            yield db

    @staticmethod
    def read(db: sqlite3.Connection) -> tuple[int, Data]:
        row = db.execute("SELECT revision,payload FROM fixture WHERE id=1").fetchone()
        if not row:
            raise ConnectionProblem("fixture_missing")
        try:
            return row["revision"], Data.model_validate_json(row["payload"])
        except (ValueError, RecursionError):
            raise ConnectionProblem("invalid_fixture") from None

    @staticmethod
    def replace(db: sqlite3.Connection, revision: int, data: Data) -> None:
        data = Data.model_validate(data.model_dump())
        if (
            db.execute(
                "UPDATE fixture SET revision=revision+1,payload=? WHERE id=1 AND revision=?",
                (data.model_dump_json(), revision),
            ).rowcount
            != 1
        ):
            raise ConnectionProblem("fixture_changed")

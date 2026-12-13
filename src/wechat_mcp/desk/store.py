# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Private data for one explicitly initialized login. No table here is an outbound queue."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from wechat_mcp.companion.client import MAX_REGISTRY, Instance, Registration
from wechat_mcp.companion.database import file_id, transaction
from wechat_mcp.companion.profile import ConnectionProblem, Profile, checked_directory, private_bytes
from wechat_mcp.desk.settings import Settings
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.messaging.model import digest
from wechat_mcp.private_files import private_output
from wechat_mcp.social.scope import Access, Visible, require

_SCHEMA = """
CREATE TABLE owner(id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT,login TEXT,version INTEGER,salt TEXT);
CREATE TABLE configs(scope TEXT PRIMARY KEY,revision INTEGER,body TEXT);
CREATE TABLE reviews(key TEXT PRIMARY KEY,scope TEXT,intent TEXT,plan TEXT,token TEXT,created INTEGER,result TEXT);
CREATE TABLE seen(key TEXT PRIMARY KEY,scope TEXT,fingerprint TEXT,result TEXT);
CREATE TABLE cursors(scope TEXT,peer TEXT,recipe TEXT,candidate TEXT,PRIMARY KEY(scope,peer,recipe));
CREATE TABLE clocks(scope TEXT,peer TEXT,observed INTEGER,due INTEGER,PRIMARY KEY(scope,peer));
CREATE TABLE decisions(seq INTEGER PRIMARY KEY AUTOINCREMENT,scope TEXT,at INTEGER,peer TEXT,sender TEXT,
    rule TEXT,status TEXT,reason TEXT,operation TEXT);
CREATE INDEX decisions_scope ON decisions(scope,seq);
CREATE TABLE operations(id TEXT PRIMARY KEY,scope TEXT,revision INTEGER,action TEXT,source TEXT,sender TEXT,
    destination TEXT,ref TEXT,binding TEXT,grant_hash TEXT,due INTEGER,created INTEGER,media INTEGER,state TEXT,reason TEXT,count INTEGER);
CREATE TABLE parts(operation TEXT,position INTEGER,kind TEXT,payload TEXT,expected TEXT,state TEXT,attempt TEXT,
    PRIMARY KEY(operation,position));
CREATE TABLE effects(operation TEXT,position INTEGER,attempt TEXT,destination TEXT,kind TEXT,payload TEXT,content BLOB,
    PRIMARY KEY(operation,position));
CREATE TABLE archive(id TEXT PRIMARY KEY,scope TEXT,peer TEXT,sender TEXT,kind TEXT,at INTEGER,
    state TEXT,body TEXT,asset TEXT,signature TEXT,hidden_until INTEGER);
CREATE TABLE payments(id TEXT PRIMARY KEY,scope TEXT,peer TEXT,sender TEXT,kind TEXT,at INTEGER,updated INTEGER,
    outcome TEXT,amount INTEGER,currency TEXT,proof TEXT UNIQUE);
CREATE TABLE retired(id TEXT PRIMARY KEY);
CREATE TABLE alerts(id TEXT PRIMARY KEY,scope TEXT,topic TEXT,ref TEXT,peer TEXT,sender TEXT,at INTEGER);
CREATE TABLE rosters(scope TEXT,peer TEXT,roster TEXT,revision INTEGER,PRIMARY KEY(scope,peer));
CREATE TABLE visits(scope TEXT,host TEXT,count INTEGER,PRIMARY KEY(scope,host));
"""


def encoded(data) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def initialize(profile: Profile, login: Login | None = None) -> None:
    registry = Registration.decode(private_bytes(profile.root / "instances.json", MAX_REGISTRY))
    candidates = [
        i
        for i in registry.instances
        if i.account == profile.account and (not login or (login.instance, login.generation) == (i.id, i.generation))
    ]
    require(len(candidates) == 1, "select_exact_login")
    item = candidates[0]
    login = Login(instance=item.id, generation=item.generation)
    folder = profile.root / "desktop"
    folder.mkdir(mode=0o700)
    path = folder / "desk.sqlite"
    with private_output(path, replace=False):
        pass
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.executescript(_SCHEMA)
        db.execute(
            "INSERT INTO owner VALUES(1,?,?,1,?)", (profile.scope_id, login.model_dump_json(), secrets.token_hex(32))
        )


@dataclass
class Session:
    db: sqlite3.Connection
    view: Visible
    config: Settings
    revision: int
    salt: str
    actor: str
    now: int
    heads: dict[str, int]
    clock: Callable[[], float]

    @property
    def scope(self):
        return self.view.scope.identity

    @property
    def demo(self):
        return self.view.scope.access.synthetic

    @property
    def login(self):
        return self.view.scope.login

    def key(self, *values: object) -> str:
        # Independent of a transient grant. Purging a view cannot revive an event.
        return digest("desk.v1", self.salt, self.login.model_dump(), *values)

    @property
    def view_stamp(self) -> str:
        """A window must still be looking at this grant, directory and settings."""
        return self.key(
            "window",
            self.scope,
            self.actor,
            self.revision,
            self.view.revision,
            self.view.scope.view.revision,
            self.view.scope.timeline,
        )

    def person(self, key: str):
        return self.view.contact(key)

    def peer(self, key: str, sender: str | None = None) -> str:
        contact = self.person(key)
        if sender:
            self.person(sender)
        if contact.kind == "group" and key.endswith("@chatroom"):
            group = self.view.group(key)
            members = self.view.visible_members(group)
            require(
                group.complete and self.actor in members and (sender is None or sender in members),
                "membership_required",
            )
            return "group"
        require(contact.kind == "person" and key != self.actor and not key.endswith("@chatroom"), "invalid_peer")
        require(sender is None or sender in (key, self.actor), "wrong_sender")
        return "dm"

    def visible(self, peer: str, sender: str | None = None) -> bool:
        try:
            self.peer(peer, sender)
            return True
        except ConnectionProblem:
            return False

    def target(self, key: str):
        if self.peer(key) == "dm":
            self.view.contact(key, friend=True)

    def name(self, key: str) -> str:
        return self.person(key).display


class Store:
    def __init__(self, access: Access, clock=time.time):
        self._view: ContextVar[str | None] = ContextVar("desktop_view", default=None)
        self.access = access
        self.clock = clock
        self.profile = access.profile
        folder = checked_directory(self.profile.root / "desktop")
        self.path = folder / "desk.sqlite"
        self.identity = file_id(self.path)
        with transaction(self.path, self.identity) as db:
            self.login = Login.model_validate_json(self._owner(db)["login"])
        self.id = digest("desk-profile", self.profile.scope_id, self.login.model_dump())[:24]

    @contextmanager
    def from_view(self, stamp: str | None):
        token = self._view.set(stamp)
        try:
            yield
        finally:
            self._view.reset(token)

    def _owner(self, db):
        row = db.execute("SELECT * FROM owner WHERE id=1").fetchone()
        require(row and row["binding"] == self.profile.scope_id and row["version"] == 1, "wrong_workspace")
        return row

    def _instance(self, login: Login) -> Instance:
        registry = Registration.decode(private_bytes(self.profile.root / "instances.json", MAX_REGISTRY))
        current = next(
            (
                row
                for row in registry.instances
                if row.id == login.instance
                and row.generation == login.generation
                and row.account == self.profile.account
            ),
            None,
        )
        return require(current, "permission_denied")

    @contextmanager
    def open(self, login: Login, *, write=False, media: bool | None = False) -> Iterator[Session]:
        require(login == self.login, "wrong_login")
        if media is None:
            grants = self.profile.policy().grants
            media = "media" in grants and "media" in self._instance(login).grants
        with self.access.open(login, media=media) as scope, ExitStack() as stack:
            self.profile.policy().check("events")
            # The registry must grant events too. Re-read at the owner file identity watched by Scope.
            instance = self._instance(login)
            require("events" in instance.grants, "permission_denied")
            if write and self.access.synthetic:
                self.profile.policy().check("write")
            social = stack.enter_context(self.access.workspace.open(login)) if self.access.workspace else None
            view = scope.load(social, "groups")
            actor = view.check_actor() if self.access.synthetic else view.actor
            require(actor and actor in view.allowed and actor in view.data.contacts, "actor_unavailable")
            db = stack.enter_context(transaction(self.path, self.identity, write=write))
            owner = self._owner(db)
            require(Login.model_validate_json(owner["login"]) == login, "wrong_login")
            row = db.execute("SELECT * FROM configs WHERE scope=?", (scope.identity,)).fetchone()
            if row:
                config = Settings.model_validate_json(row["body"])
                revision = row["revision"]
            else:
                from wechat_mcp.desk.demo import defaults

                # A replacement policy cannot silently turn old collectors back on.
                existing = db.execute("SELECT 1 FROM configs LIMIT 1").fetchone()
                config = defaults(view) if self.access.synthetic and not existing else Settings()
                revision = 1
            heads = {room.id: room.head for room in instance.conversations}
            ctx = Session(db, view, config, revision, owner["salt"], actor, int(self.clock()), heads, self.clock)
            expected = self._view.get()
            require(expected is None or expected == ctx.view_stamp, "view_changed")
            yield ctx
            scope.validate()

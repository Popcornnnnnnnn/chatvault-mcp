# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Bind every view and rehearsal to the selected login, profile, grants and privacy policy."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.media_jobs.source import Sources, View
from wechat_mcp.messaging.model import digest
from wechat_mcp.privacy_scope import is_session_excluded
from wechat_mcp.reply.receipts import account_scope
from wechat_mcp.social import local
from wechat_mcp.social.records import Contact, Data, Group, Tag
from wechat_mcp.social.workspace import Workspace


def _timeline_stamp(db: Path) -> str:
    stamps = []
    for ending in ("", "-wal", "-journal"):
        try:
            entry = (db / "sns" / ("sns.db" + ending)).lstat()
        except FileNotFoundError:
            stamps.append(None)
        else:
            stamps.append((entry.st_dev, entry.st_ino, entry.st_size, entry.st_ctime_ns, entry.st_mtime_ns))
    return digest(stamps)


def require(value, code: str):
    if not value:
        raise ConnectionProblem(code)
    return value


class Access:
    def __init__(self, sources: Sources, *, sandbox: bool = False):
        self.sources = sources
        self.profile = sources.profile
        self.synthetic = self.profile.policy().source == "synthetic"
        if sandbox and not self.synthetic:
            raise ConnectionProblem("synthetic_profile_required")
        self.workspace = Workspace(self.profile) if self.synthetic else None
        self.sandbox = sandbox

    @contextmanager
    def open(self, login: Login, *, media: bool = False, write: bool = False) -> Iterator[Scope]:
        if write and not self.sandbox:
            raise ConnectionProblem("social_sandbox_required")
        policy = self.profile.policy()
        if write:
            policy.check("write")

        def routes():
            return self.sources.manager.login_routes(login.instance, login.generation, media=media)

        before = routes()
        if not before:
            raise ConnectionProblem("permission_denied")
        with self.sources.snapshot.scoped_reader(None, media=media) as (reader, privacy, base):
            view = View(reader, privacy, base, before)
            for path in ("policy.json", "instances.json", "snapshot/decrypted/binding.json"):
                view.watch(self.profile.root / path)
            expiry = min(r.instance.observed_at + policy.max_age for r in before.values())
            scope = Scope(self, login, view, media, expiry)
            if policy != self.profile.policy():
                raise ConnectionProblem("policy_changed")
            yield scope
            scope.validate()
        if {s: r.handle for s, r in before.items()} != {s: r.handle for s, r in routes().items()}:
            raise ConnectionProblem("scope_changed")

    @contextmanager
    def read(self, login: Login, *, section: local.Section = "directory", media: bool = False) -> Iterator[Visible]:
        with self.open(login, media=media) as scope:
            if self.workspace:
                with self.workspace.open(login) as db:
                    yield scope.load(db)
            else:
                yield scope.load(None, section)


class Scope:
    def __init__(self, access: Access, login: Login, view: View, media: bool, expiry: int):
        self.access = access
        self.view = view
        self.login = login
        self.media = media
        self.expiry = expiry
        self.account = access.profile.account
        self.identity = digest(access.profile.scope_id, login.model_dump(), view.scope)
        self.database = Path(view.reader.db_dir)
        self.timeline = _timeline_stamp(self.database)
        self.folder = access.workspace.root / "assets" if access.workspace else self.database.parent / "social-media"

    def validate(self) -> None:
        self.view.validate()
        if int(time.time()) > self.expiry:
            raise ConnectionProblem("stale_registration")
        if self.timeline != _timeline_stamp(self.database):
            raise ConnectionProblem("snapshot_changed")

    def load(self, db: sqlite3.Connection | None, section: local.Section = "directory") -> Visible:
        if db is None:
            if self.access.workspace:
                raise ConnectionProblem("fixture_missing")
            revision, data = 0, local.snapshot(self.view, section)
        else:
            revision, data = Workspace.read(db)
        return Visible(self, revision, data)


class Visible:
    """Decide visibility before sorting, matching, counting or returning nested objects."""

    def __init__(self, scope: Scope, revision: int, data: Data):
        self.scope, self.revision, self.data = scope, revision, data
        self.actor = next((k for k in scope.view.rooms if account_scope(k) == scope.account), None)
        # View.rooms already tests each ID before looking up any optional contact details.
        self.allowed = scope.view.rooms.difference(data.ambiguous)
        if not scope.view.privacy.is_empty:
            require("directory_unavailable" not in data.gaps, "directory_unavailable")
            # No alias, remark or label exclusion can be established from a missing contact.
            self.allowed.intersection_update(data.contacts)
        for key, record in data.contacts.items():
            if key in self.allowed and is_session_excluded(
                scope.view.privacy,
                key,
                scope.view.meta,
                extra_nick=record.name,
                extra_alias=record.alias,
                extra_remark=record.remark,
                extra_display=record.display,
                extra_tags=[t.name for t in data.tags.values() if key in t.members],
                is_group=record.kind == "group",
            ):
                self.allowed.remove(key)
        if not self.allowed:
            raise ConnectionProblem("permission_denied")

    def contact(self, who: str, *, friend: bool = False) -> Contact:
        record = self.data.contacts.get(who)
        require(who in self.allowed and record, "contact_unavailable")
        if friend:
            require(
                record.kind == "person" and record.friend is True and record.blocked is False and who != self.actor,
                "friend_required",
            )
        return record

    def group(self, key: str, *, active: bool = True) -> Group:
        group = self.data.groups.get(key)
        require(key in self.allowed and group and (not active or not group.left), "group_unavailable")
        return group

    def visible_members(self, group: Group) -> set[str]:
        view = self.scope.view
        return {
            m.id
            for m in group.members
            if m.id in self.allowed
            and not is_session_excluded(view.privacy, m.id, view.meta, extra_alias=m.alias, is_group=False)
        }

    def tag(self, key: str, *, complete: bool = False) -> Tag:
        tag = require(self.data.tags.get(key), "tag_unavailable")
        require(not self.scope.view.privacy.is_excluded("", tags=[tag.name]), "tag_unavailable")
        if complete:
            require(set(tag.members) <= self.allowed, "incomplete_tag")
        elif tag.members:
            require(any(m in self.allowed for m in tag.members), "tag_unavailable")
        return tag

    def check_actor(self) -> str:
        actor = self.actor
        workspace = self.scope.access.workspace
        require(workspace, "synthetic_profile_required")
        require(
            actor
            and actor == workspace.actor
            and actor in self.allowed
            and actor in self.data.contacts
            and self.data.contacts[actor].kind == "person",
            "actor_unavailable",
        )
        return actor

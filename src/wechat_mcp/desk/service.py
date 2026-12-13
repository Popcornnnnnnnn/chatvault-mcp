# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One login per private workspace. Only local owners can write, reveal or rehearse."""

from __future__ import annotations

import base64
from dataclasses import replace
from typing import Literal

from wechat_mcp.companion.profile import ConversationID, Identifier
from wechat_mcp.desk import activity, alerts, archive, automation, demo, owner
from wechat_mcp.desk.changes import Approval, Intent
from wechat_mcp.desk.events import Message, Observation
from wechat_mcp.desk.operations import Operations
from wechat_mcp.desk.routing import PageKind
from wechat_mcp.desk.rules import Book
from wechat_mcp.desk.store import Store
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.social.scope import require


class Desk:
    def __init__(self, store: Store):
        self.store = store
        self.operations = Operations(store)

    def status(self, login: Login) -> dict:
        with self.store.open(login) as ctx:
            return {
                "revision": ctx.revision,
                "rules": len(ctx.config.book.rows),
                "enabled": sum(b.enabled for b in ctx.config.book.rows),
                "login": login.model_dump(),
                "account": self.store.profile.tag(self.store.profile.account),
                "source": "synthetic" if ctx.demo else "owner_supplied",
            }

    def evaluate(self, login: Login, message: Message) -> dict:
        with self.store.open(login, media=None) as ctx:
            kind = ctx.peer(message.peer, message.sender)
            return automation.decide(ctx, message, kind, ctx.key("event", message.peer, message.event_id))

    def try_rule(self, login: Login, message: Message, row: Identifier) -> dict:
        """Preview the chosen binding in isolation, including before its first activation."""
        with self.store.open(login, media=None) as ctx:
            kind = ctx.peer(message.peer, message.sender)
            book = ctx.config.book
            selected = require(next((entry for entry in book.rows if entry.id == row), None), "rule_unavailable")
            trial = Book(
                rows=[selected.model_copy(update={"enabled": True})],
                recipes={selected.recipe: book.recipes[selected.recipe]},
            )
            view = replace(ctx, config=ctx.config.model_copy(update={"book": trial}))
            return automation.decide(view, message, kind, ctx.key("event", message.peer, message.event_id))

    def decisions(
        self,
        login: Login,
        query: str = "",
        status: str | None = None,
        peer: ConversationID | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict:
        with self.store.open(login) as ctx:
            return automation.history(ctx, query, status, peer, offset, limit)

    def recalls(self, login: Login, offset: int = 0, limit: int = 50) -> dict:
        with self.store.open(login) as ctx:
            return archive.listing(ctx, offset=offset, limit=limit)

    def payments(self, login: Login, peer: ConversationID | None = None, offset: int = 0, limit: int = 50) -> dict:
        with self.store.open(login) as ctx:
            return alerts.payments(ctx, peer=peer, offset=offset, limit=limit)

    def notices(self, login: Login, limit: int = 50) -> dict:
        with self.store.open(login) as ctx:
            return alerts.notices(ctx, limit=limit)

    def receipt(self, login: Login, operation_id: Identifier) -> dict:
        return self.operations.get(login, operation_id)

    def route(self, login: Login, url: str, kind: PageKind) -> dict:
        with self.store.open(login) as ctx:
            return ctx.config.routes.choose(url, kind)

    def visit(self, login: Login, url: str, kind: PageKind) -> dict:
        with self.store.open(login, write=True) as ctx:
            result = ctx.config.routes.choose(url, kind)
            ctx.db.execute(
                """INSERT INTO visits VALUES(?,?,1)
                ON CONFLICT(scope,host) DO UPDATE SET count=count+1""",
                (ctx.scope, result["host"]),
            )
            return result

    def review(self, login: Login, intent: Intent) -> dict:
        with self.store.open(login, write=True, media=None) as ctx:
            return owner.review(ctx, intent)

    def confirm(self, login: Login, intent: Intent, approval: Approval) -> dict:
        with self.store.open(login, write=True, media=None) as ctx:
            return owner.confirm(ctx, intent, approval)

    def observe(self, login: Login, observation: Observation) -> dict:
        with self.store.open(login, write=True, media=None) as ctx:
            return activity.observe(ctx, observation)

    def refresh(self, login: Login, peer: ConversationID) -> dict:
        with self.store.open(login, write=True) as ctx:
            return alerts.refresh_group(ctx, peer)

    def examples(self, login: Login) -> dict:
        with self.store.open(login, write=True, media=None) as ctx:
            require(ctx.demo, "synthetic_profile_required")
            at = ctx.view.data.observed or ctx.now
            items = [activity.observe(ctx, e) for e in demo.samples(at, ctx.actor)]
            return {"new": sum(not item["duplicate"] for item in items), "total": len(items)}

    def settings(self, login: Login) -> dict:
        with self.store.open(login) as ctx:
            return {"settings": ctx.config.model_dump(), "revision": ctx.revision}

    def reveal(self, login: Login, peer: ConversationID | None = None, offset: int = 0, limit: int = 50) -> dict:
        with self.store.open(login) as ctx:
            return alerts.payments(ctx, peer=peer, offset=offset, limit=limit, reveal=True)

    def video(self, login: Login, area: Literal["chat", "moments"], record: ConversationID) -> dict:
        """Only the built-in movie may reach the local player, after exact content readback."""
        from wechat_mcp.desk.dashboard import stories
        from wechat_mcp.desk.parts import content
        from wechat_mcp.social.feed import read_asset

        with self.store.open(login, media=True) as ctx:
            require(ctx.demo, "synthetic_profile_required")
            if area == "chat":
                row = archive.read(ctx, record)
                require(not ctx.config.recalls.mask and row["kind"] == "video", "content_unavailable")
                raw = content(ctx, archive.content(ctx, row))
                muted = ctx.config.appearance.mute_chat
            else:
                require(any(post["id"] == record and post["video"] for post in stories(ctx)), "content_unavailable")
                post = ctx.view.data.posts[record]
                asset = next(item for item in post.media if item.kind == "video")
                raw, _ = read_asset(ctx.view, asset)
                muted = ctx.config.appearance.mute_moments
            require(raw == demo.preview_clip(), "preview_unavailable")
            return {"area": area, "muted": muted, "base64": base64.b64encode(raw).decode("ascii")}

    def dashboard(self, login: Login) -> dict:
        with self.store.open(login) as ctx:
            from wechat_mcp.desk.dashboard import dashboard

            return dashboard(ctx)

    def profile(self, login: Login, contact_id: ConversationID) -> dict:
        with self.store.open(login) as ctx:
            from wechat_mcp.social.directory import summary

            return summary(ctx.person(contact_id))


def envelope(desk: Desk, result: dict) -> dict:
    return {
        "state": "ok",
        **result,
        "schema": "wechat.desktop.v1",
        "synthetic": desk.store.access.synthetic,
        "native_verified": False,
        "external_dispatch": False,
        "delivery": "not_applicable",
        "network_used": False,
        "live": False,
    }

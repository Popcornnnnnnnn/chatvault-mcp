# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Per-login preferences. Collectors, destinations and rule bindings are opt-in."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from wechat_mcp.companion.profile import ConversationID, StrictRecord
from wechat_mcp.desk.events import Kind, MoneyKind, Title, distinct, safe_text
from wechat_mcp.desk.routing import Routes
from wechat_mcp.desk.rules import Book, People, Schedule, template
from wechat_mcp.desk.timing import Window

Tone = Literal["jade", "blue", "violet", "amber", "rose", "slate"]
Navigation = Literal["search", "games", "channels", "programs"]


class Appearance(StrictRecord):
    language: Literal["zh", "en", "system"] = "system"
    theme: Literal["system", "light", "dark"] = "system"
    menu_title: Title = "WeChat MCP"
    status_prefix: str = Field(default="", max_length=24)
    avatar: Literal["circle", "rounded", "square"] = "rounded"
    timestamps: bool = True
    pins: Literal["top", "bottom", "inline"] = "top"
    navigation: list[Navigation] = Field(
        default_factory=lambda: ["search", "channels", "programs", "games"], max_length=4
    )
    pinned: People = Field(default_factory=list)
    classifications: dict[ConversationID, Literal["ad", "enterprise"]] = Field(default_factory=dict, max_length=500)
    hide_ads: bool = False
    hide_enterprise: bool = False
    mute_chat: bool = True
    mute_moments: bool = True
    owner: Tone = "amber"
    admin: Tone = "blue"
    recall_color: Tone = "violet"
    badges: bool = True
    hints: bool = True
    sender_template: str = "{sender}"
    menu_template: str = "{prefix}{title}"

    @model_validator(mode="after")
    def valid(self):
        distinct(self.navigation)
        distinct(self.pinned)
        for text in (self.menu_title, self.status_prefix, self.menu_template, self.sender_template):
            if "\n" in text or "\t" in text:
                raise ValueError("Use a single line")
            safe_text(text)
        template(self.sender_template, {"sender", "peer"})
        template(self.menu_template, {"prefix", "title", "account"})
        if "{title}" not in self.menu_template or "{sender}" not in self.sender_template:
            raise ValueError("A template must identify its subject")
        return self


class Gate(StrictRecord):
    enabled: bool = False
    direct: bool = True
    groups: bool = True
    allow: People = Field(default_factory=list)
    deny: People = Field(default_factory=list)

    @model_validator(mode="after")
    def valid(self):
        distinct(self.allow)
        distinct(self.deny)
        return self

    def accepts(self, peer: str, sender: str) -> bool:
        category = self.groups if peer.endswith("@chatroom") else self.direct
        return (
            self.enabled
            and category
            and (not self.allow or peer in self.allow)
            and not {peer, sender}.intersection(self.deny)
        )


class ForwardGrant(StrictRecord):
    source: ConversationID
    destination: ConversationID
    kinds: list[Kind] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def valid(self):
        distinct(self.kinds)
        if self.source == self.destination or "unknown" in self.kinds:
            raise ValueError("Invalid forwarding scope")
        return self


class RecallPolicy(Gate):
    kinds: list[Kind] = Field(default_factory=list, max_length=16)
    own: bool = True
    others: bool = True
    mask: bool = True
    notify: bool = True
    notice: str = "{sender} · {kind}"
    forwards: list[ForwardGrant] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def valid_recall(self):
        distinct(self.kinds)
        template(self.notice)
        distinct([(g.source, g.destination) for g in self.forwards])
        return self

    def permits(self, peer: str, sender: str, kind: str, actor: str) -> bool:
        return self.accepts(peer, sender) and kind in self.kinds and (self.own if sender == actor else self.others)


class AlertOptions(StrictRecord):
    enabled: bool = True
    title: Title = "Activity"
    body: str = "{kind} · {outcome}"
    quiet: Window | None = None
    pause_until: int = Field(default=0, ge=0, le=253402214400)
    destination: ConversationID | None = None

    @model_validator(mode="after")
    def valid(self):
        safe_text(self.title)
        template(self.body, {"peer", "sender", "kind", "outcome"})
        return self

    def audible(self, now: int, tz: str) -> bool:
        return self.enabled and now >= self.pause_until and not (self.quiet and self.quiet.contains(now, tz))


class PaymentPolicy(Gate):
    pause_until: int = Field(default=0, ge=0, le=253402214400)
    kinds: list[MoneyKind] = Field(default_factory=lambda: ["packet", "transfer"], max_length=2)
    default: AlertOptions = Field(default_factory=AlertOptions)
    dm: AlertOptions | None = None
    group: AlertOptions | None = None
    overrides: dict[ConversationID, AlertOptions] = Field(default_factory=dict, max_length=128)

    @model_validator(mode="after")
    def valid_payment(self):
        distinct(self.kinds)
        return self

    def options(self, peer: str) -> AlertOptions:
        category = self.group if peer.endswith("@chatroom") else self.dm
        return self.overrides.get(peer) or category or self.default

    def permits(self, peer: str, sender: str, kind: str) -> bool:
        return self.accepts(peer, sender) and kind in self.kinds and self.options(peer).enabled


class GroupPolicy(StrictRecord):
    enabled: bool = False
    notice: str = "{sender} · {peer}"
    exclude: People = Field(default_factory=list)

    @model_validator(mode="after")
    def valid(self):
        distinct(self.exclude)
        template(self.notice, {"sender", "peer"})
        return self


class Settings(StrictRecord):
    appearance: Appearance = Field(default_factory=Appearance)
    book: Book = Field(default_factory=Book)
    schedule: Schedule = Field(default_factory=Schedule)
    recalls: RecallPolicy = Field(default_factory=RecallPolicy)
    payments: PaymentPolicy = Field(default_factory=PaymentPolicy)
    departures: GroupPolicy = Field(default_factory=GroupPolicy)
    routes: Routes = Field(default_factory=Routes)

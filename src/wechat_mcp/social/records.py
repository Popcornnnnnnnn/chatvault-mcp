# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Minimal typed social records. Identifiers stay strings across all transport boundaries."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from wechat_mcp.companion.profile import ConversationID, Identifier, Positive, StrictRecord

Category = Literal["person", "group", "official", "service", "unknown"]
Role = Literal["owner", "admin", "member", "unknown"]
Audience = Literal["self", "selected", "friends"]
SHA = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Entity(StrictRecord):
    id: ConversationID
    revision: Positive = 1

    def changed(self, **updates):
        return type(self).model_validate({**self.model_dump(), **updates, "revision": self.revision + 1})


class Contact(Entity):
    kind: Category
    name: str
    alias: str = ""
    remark: str = ""
    pinyin: str = ""
    region: str = ""
    gender: str = ""
    phone: str = Field(default="", repr=False)
    email: str = Field(default="", repr=False)
    friend: bool | None = None
    starred: bool | None = None
    blocked: bool | None = None
    chat_only: bool | None = None
    hide_my_moments: bool | None = None
    hide_their_moments: bool | None = None

    @property
    def display(self) -> str:
        return self.remark or self.name or self.alias or self.id


class Tag(Entity):
    name: str
    members: list[ConversationID]


class Member(StrictRecord):
    id: ConversationID
    role: Role
    alias: str = ""
    pinyin: str = ""


class Group(Entity):
    name: str
    members: list[Member]
    complete: bool = True
    owner: ConversationID | None = None
    announcement: str | None = None
    rich: bool | None = None
    approval: bool | None = None
    muted: bool | None = None
    save_to_contacts: bool | None = None
    show_names: bool | None = None
    nickname: str = ""
    pins: list[str] = Field(default_factory=list)
    invited: list[ConversationID] = Field(default_factory=list)
    left: bool = False
    qr_expires: int | None = None


class Incoming(Entity):
    subject: ConversationID
    expires: int
    greeting: str
    accepted: bool = False


class Attachment(StrictRecord):
    name: str
    kind: Literal["image", "video", "file", "unknown"]
    size: int | None = Field(default=None, ge=0)
    sha256: SHA | None = None
    variant: Literal["original", "standard", "thumbnail", "unknown"] = "unknown"


class Comment(StrictRecord):
    id: Identifier
    author: ConversationID
    text: str
    parent: Identifier | None = None


class Post(Entity):
    author: ConversationID
    created: int = Field(ge=0)
    text: str
    location: str | None = None
    media: list[Attachment] = Field(default_factory=list)
    likes: list[ConversationID] | None = None
    comments: list[Comment] | None = None
    audience: Audience | None = None
    recipients: list[ConversationID] = Field(default_factory=list)
    labels: list[ConversationID] = Field(default_factory=list)
    mentions: list[ConversationID] = Field(default_factory=list)

    @model_validator(mode="after")
    def distinct_comments(self) -> Post:
        if self.comments and len(self.comments) != len({c.id for c in self.comments}):
            raise ValueError("Duplicate comment identity")
        return self


class Favorite(Entity):
    origin: ConversationID
    author: ConversationID | None = None
    kind: str
    title: str
    text: str
    updated: int
    labels: list[str] = Field(default_factory=list)
    attachments: list[Attachment] = Field(default_factory=list)


class Event(Entity):
    """Fixture evidence of a submission. It never enters an outbound transport."""

    kind: Literal["contact_card", "note_share", "friend_request"]
    subject: ConversationID
    destination: ConversationID
    subject_revision: Positive | None = None
    group: ConversationID | None = None
    greeting: str = ""


class Data(StrictRecord):
    contacts: dict[ConversationID, Contact] = Field(default_factory=dict)
    tags: dict[ConversationID, Tag] = Field(default_factory=dict)
    groups: dict[ConversationID, Group] = Field(default_factory=dict)
    requests: dict[ConversationID, Incoming] = Field(default_factory=dict)
    posts: dict[ConversationID, Post] = Field(default_factory=dict)
    favorites: dict[ConversationID, Favorite] = Field(default_factory=dict)
    events: dict[ConversationID, Event] = Field(default_factory=dict)
    assets: dict[Identifier, Attachment] = Field(default_factory=dict)
    supported: list[Category] = Field(default_factory=list)
    ambiguous: list[ConversationID] = Field(default_factory=list)
    observed: int | None = None
    gaps: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent(self) -> Data:
        for rows in (self.contacts, self.tags, self.groups, self.requests, self.posts, self.favorites, self.events):
            if any(k != row.id for k, row in rows.items()):
                raise ValueError("Inconsistent record identity")
        for tag in self.tags.values():
            if len(tag.members) != len(set(tag.members)):
                raise ValueError("Duplicate tag identity")
        for group in self.groups.values():
            ids = [m.id for m in group.members]
            if len(ids) != len(set(ids)):
                raise ValueError("Duplicate group identity")
            owners = [m.id for m in group.members if m.role == "owner"]
            if group.complete and owners != ([group.owner] if group.owner else []):
                raise ValueError("Inconsistent owner")
        return self

# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Strict, disjoint requests for reviewed social changes."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator, model_validator

from chatvault_mcp.companion.profile import ConversationID, Identifier, Positive, StrictRecord
from chatvault_mcp.media_jobs.model import Login
from chatvault_mcp.messaging.model import Confirmation, Key, digest
from chatvault_mcp.reply.receipts import server_id
from chatvault_mcp.social.records import Audience

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Body = Annotated[str, StringConstraints(max_length=8192)]
Members = Annotated[list[ConversationID], Field(max_length=100)]
# A contact can have more labels than the login's conversation limit.
# 1,024 generated label IDs and the rest of an approval fit the 64 KiB owner input.
MAX_AFFECTED = 1024


class Change(StrictRecord):
    @model_validator(mode="after")
    def distinct(self):
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, list) and len(set(value)) != len(value):
                raise ValueError("Duplicate selection")
            if isinstance(value, str) and "\x00" in value:
                raise ValueError("Invalid text")
        return self


class Subject(Change):
    subject: ConversationID
    revision: Positive


class NewTag(Change):
    kind: Literal["tag_create"]
    name: Name


class Rename(Subject):
    kind: Literal["tag_rename", "group_rename"]
    name: Name


class Batch(Subject):
    kind: Literal["tag_add", "tag_remove", "group_invite", "group_remove"]
    members: list[ConversationID] = Field(min_length=1, max_length=100)


class Erase(Subject):
    kind: Literal["tag_delete", "post_delete", "note_delete"]


class TextEdit(Subject):
    kind: Literal["contact_remark", "group_announcement", "group_nickname"]
    text: Body


class Switch(Subject):
    kind: Literal["contact_setting"]
    setting: Literal["chat_only", "hide_my_moments", "hide_their_moments", "starred", "blocked"]
    enabled: bool


class GroupSwitch(Subject):
    kind: Literal["group_setting"]
    setting: Literal["approval", "muted", "save_to_contacts", "show_names"]
    enabled: bool


class Accept(Subject):
    kind: Literal["friend_accept"]
    request_id: Identifier
    request_revision: Positive


class Friendship(Subject):
    kind: Literal["friend_request"]
    greeting: str = Field(min_length=1, max_length=300)
    group: ConversationID | None = None


class Retain(Subject):
    kind: Literal["friend_delete", "group_leave"]
    retain_history: bool

    @field_validator("retain_history")
    @classmethod
    def retention(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Retention required")
        return value


class Pin(Subject):
    kind: Literal["group_pin", "group_unpin"]
    message_id: str

    @field_validator("message_id")
    @classmethod
    def exact_id(cls, value: str) -> str:
        if server_id(value) != value:
            raise ValueError("Choose one server ID")
        return value


class Share(Subject):
    kind: Literal["contact_card", "note_share"]
    destination: ConversationID


class Like(Subject):
    kind: Literal["post_like"]
    enabled: bool


class CommentOnPost(Subject):
    kind: Literal["post_comment"]
    text: str = Field(min_length=1, max_length=2000)
    parent: Identifier | None = None


class Publish(Change):
    kind: Literal["post_publish"]
    text: Body = ""
    assets: list[Identifier] = Field(default_factory=list, max_length=9)
    audience: Audience
    people: Members = Field(default_factory=list)
    labels: list[ConversationID] = Field(default_factory=list, max_length=32)
    mentions: Members = Field(default_factory=list)

    @model_validator(mode="after")
    def visibility(self):
        if (self.audience == "selected") != bool(self.people or self.labels):
            raise ValueError("Specify a complete audience")
        if not self.text.strip() and not self.assets:
            raise ValueError("Content required")
        if self.audience == "self" and self.mentions:
            raise ValueError("A private post cannot mention others")
        return self


class NewNote(Change):
    kind: Literal["note_create"]
    title: Name
    text: Body
    assets: list[Identifier] = Field(default_factory=list, max_length=32)


class EditNote(Subject):
    kind: Literal["note_edit"]
    title: Name
    text: Body


Proposal = Annotated[
    NewTag
    | Rename
    | Batch
    | Erase
    | TextEdit
    | Switch
    | GroupSwitch
    | Accept
    | Friendship
    | Retain
    | Pin
    | Share
    | Like
    | CommentOnPost
    | Publish
    | NewNote
    | EditNote,
    Field(discriminator="kind"),
]


class Request(StrictRecord):
    login: Login
    idempotency_key: Key
    change: Proposal
    moments_adapter: Literal["synthetic", "command"] | None = None

    @model_validator(mode="after")
    def moments_only(self):
        if self.moments_adapter is not None and not isinstance(self.change, (Like, CommentOnPost, Publish)):
            raise ValueError("The Moments adapter only accepts post_like, post_comment and post_publish")
        return self

    @property
    def media(self) -> bool:
        return bool(getattr(self.change, "assets", [])) or self.change.kind in ("note_edit", "note_share")

    def fingerprint(self) -> str:
        # Keep existing keys and in-flight reviews valid when the adapter is omitted.
        fields = self.model_dump()
        if self.moments_adapter is None:
            del fields["moments_adapter"]
        return digest("social-change.v1", fields)


class Approval(StrictRecord):
    confirmation: Confirmation
    approved: bool
    subject: ConversationID
    destination: ConversationID | None = None
    affected: list[ConversationID] = Field(default_factory=list, max_length=MAX_AFFECTED)
    retain_history: bool = False

    def binding(self) -> str:
        return digest(self.model_dump(exclude={"approved", "confirmation"}))

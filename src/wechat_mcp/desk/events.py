# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Explicit observations. An event identifier identifies one occurrence, not one trigger."""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints, field_validator, model_validator

from wechat_mcp.companion.profile import ConversationID, Identifier, StrictRecord
from wechat_mcp.privacy import redact_sensitive

Text = Annotated[str, StringConstraints(max_length=4096)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)]
Kind = Literal[
    "text",
    "image",
    "voice",
    "sticker",
    "video",
    "location",
    "card",
    "applet",
    "tap",
    "music",
    "file",
    "bundle",
    "quote",
    "link",
    "channel",
    "unknown",
]
KINDS = get_args(Kind)
Trigger = Literal["text", "mention", "all", "tap"]
PeerKind = Literal["dm", "group"]
MoneyKind = Literal["packet", "transfer"]
Outcome = Literal["unknown", "received", "returned", "expired"]
Epoch = Annotated[int, Field(ge=1, le=253402214400)]


def safe_text(value: str) -> str:
    if value != redact_sensitive(value) or any(not c.isprintable() and c not in "\t\n" for c in value):
        raise ValueError("Unreviewable text")
    return value


def distinct(values):
    if len(values) != len(set(values)):
        raise ValueError("Repeated choice")
    return values


class Signal(StrictRecord):
    event_id: Identifier
    peer: ConversationID
    sender: ConversationID
    occurred: Epoch


class Message(Signal):
    event: Literal["message"] = "message"
    kind: Kind = "text"
    text: Text = ""
    asset: Identifier | None = None
    triggers: list[Trigger] = Field(default_factory=list, max_length=4)
    origin: Literal["incoming", "self", "automated", "desk"] = "incoming"

    @field_validator("triggers")
    @classmethod
    def unique(cls, value):
        return sorted(distinct(value))

    @model_validator(mode="after")
    def check_content(self):
        safe_text(self.text)
        if self.kind == "text" and not self.text.strip():
            raise ValueError("Empty text")
        if self.asset and self.kind not in ("file", "video", "image", "voice", "sticker"):
            raise ValueError("Incorrect representation")
        if "tap" in self.triggers and self.kind != "tap":
            raise ValueError("A tap needs a tap observation")
        if "text" in self.triggers and not self.text:
            raise ValueError("Missing text")
        return self

    @property
    def signals(self) -> set[str]:
        flags = set(self.triggers)
        if self.kind == "tap":
            flags.add("tap")
        if self.text:
            flags.add("text")
        return flags


class Recall(Signal):
    event: Literal["recall", "missing"]
    original_id: Identifier
    kind: Kind


class Payment(Signal):
    event: Literal["arrival", "outcome"]
    transaction_id: Identifier
    kind: MoneyKind
    outcome: Outcome = "unknown"
    amount_minor: int | None = Field(default=None, gt=0, le=10**12)
    currency: Literal["CNY", "HKD", "USD"] = "CNY"
    evidence_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_outcome(self):
        if self.event == "arrival" and self.outcome != "unknown":
            raise ValueError("Arrival is not settlement")
        if self.outcome != "unknown" and not self.evidence_id:
            raise ValueError("A conclusion needs transaction evidence")
        if self.amount_minor is not None and self.outcome != "received":
            raise ValueError("Only a documented receipt can have an amount")
        return self


Observation = Annotated[Message | Recall | Payment, Field(discriminator="event")]

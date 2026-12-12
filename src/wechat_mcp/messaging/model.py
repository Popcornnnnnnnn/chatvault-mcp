# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One action per intent. IDs in this API always cross JSON boundaries as strings."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, model_validator

from wechat_mcp.companion.profile import ConversationID, Identifier, Positive, StrictRecord
from wechat_mcp.reply.receipts import server_id

Action = Literal["text", "reply", "image", "video", "file", "sticker", "mark_read", "recall", "favorite"]
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.:-]{1,128}$")]
Source = Annotated[str, StringConstraints(pattern=r"^([1-9][0-9]{0,18}|sim-[a-f0-9]{32})$")]
Confirmation = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
MEDIA = frozenset({"image", "video", "file", "sticker"})
MUTATIONS = frozenset({"mark_read", "recall", "favorite"})


def digest(*values: object) -> str:
    data = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


class Target(StrictRecord):
    session: ConversationID
    instance: Identifier
    generation: Positive


class Intent(Target):
    idempotency_key: Key
    action: Action
    source_id: Source | None = None
    body: str = Field(default="", max_length=4096, repr=False)
    mentions: list[ConversationID] = Field(default_factory=list, max_length=32)
    asset: Identifier | None = None
    draft_only: bool = False

    @model_validator(mode="after")
    def validate_action(self) -> Intent:
        kind = self.action
        if self.source_id:
            if not self.source_id.startswith("sim-") and not server_id(self.source_id):
                raise ValueError("Invalid server ID")
            if kind not in ("reply", "image", "video", "recall", "favorite"):
                raise ValueError("This action cannot quote or modify a source")
        elif kind in ("reply", "recall", "favorite"):
            raise ValueError("Exact source ID required")
        if kind in ("text", "reply"):
            if not self.body.strip() or "\x00" in self.body:
                raise ValueError("Nonempty text required")
        elif self.body:
            raise ValueError("Unexpected text")
        if self.mentions and (
            kind not in ("text", "reply")
            or not self.session.endswith("@chatroom")
            or len(set(self.mentions)) != len(self.mentions)
        ):
            raise ValueError("Select distinct members of a group text or reply")
        if (kind in MEDIA) != bool(self.asset):
            raise ValueError("Unexpected or missing asset")
        if kind in MUTATIONS and self.draft_only:
            raise ValueError("Only composed messages can be staged")
        return self

    def fingerprint(self) -> str:
        return digest("message-intent.v1", self.model_dump())


@dataclass(frozen=True)
class Asset:
    name: str
    media_type: str
    identity: tuple[int, ...]
    data: bytes = field(repr=False)

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def summary(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.media_type, "size": len(self.data), "sha256": self.checksum}


@dataclass(frozen=True)
class Plan:
    intent: Intent
    stream: str
    grant_hash: str
    actor_hash: str
    source_hash: str | None = None
    roster_hash: str | None = None
    read_head: str | None = None
    asset: Asset | None = None
    missing_resources: bool = False

    def fingerprint(self) -> str:
        return digest(
            self.intent.fingerprint(),
            self.stream,
            self.grant_hash,
            self.source_hash,
            self.roster_hash,
            self.read_head,
            self.asset.identity if self.asset else None,
            self.asset.checksum if self.asset else None,
            self.missing_resources,
        )

    def expected(self) -> dict[str, Any]:
        """Describe the expected state independently of the fixture's write response."""
        item = self.intent
        return {
            "stream": self.stream,
            "target": item.session,
            "action": item.action,
            "author": self.actor_hash,
            "draft": item.draft_only,
            "source": item.source_id,
            "source_hash": self.source_hash,
            "body": digest(item.body),
            "mentions": item.mentions,
            "asset": self.asset.summary() if self.asset else None,
            "read_head": self.read_head,
            "missing_resources": self.missing_resources,
        }

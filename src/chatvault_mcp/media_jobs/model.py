# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""A job can select identifiers from its bound profile, never a path or URL."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints, field_validator, model_validator

from chatvault_mcp.companion.profile import ConnectionProblem, Identifier, Positive, StrictRecord
from chatvault_mcp.db.media_crypto import MAX_MEDIA_BYTES
from chatvault_mcp.messaging.model import Key, Target
from chatvault_mcp.reply.receipts import server_id

JobID = Annotated[str, StringConstraints(pattern=r"^media-[0-9a-f]{32}$")]
Variant = Literal["default", "preview", "thumbnail", "normal", "original"]
Method = Literal["chat", "media", "wav", "stickers", "chat_stickers", "note", "acquire"]
Inventory = Literal["saved", "chat"]
Document = Literal["txt", "jsonl", "md"]
MediaKind = Literal["image", "video", "file"]
Limit = Annotated[int, Field(ge=0, le=MAX_MEDIA_BYTES)]
MAX_JOB_BYTES = 128 * 1024 * 1024
RESERVE = 16 * 1024 * 1024
MAX_READ = 256 * 1024


class Login(StrictRecord):
    instance: Identifier
    generation: Positive


class Reference(StrictRecord):
    source_id: str
    revision: Positive | None = None
    index: int | None = Field(default=None, ge=0, le=9999)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    size: Positive | None = None

    @field_validator("source_id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if not value or server_id(value) != value:
            raise ValueError("Expected a canonical decimal server ID")
        return value

    @model_validator(mode="after")
    def exact_item(self) -> Reference:
        if self.revision is None and any(v is not None for v in (self.index, self.name, self.size)):
            raise ValueError("A note item requires a revision")
        if self.index is None and (self.size is not None or self.name is not None):
            raise ValueError("A note item requires an index")
        return self

    def check_item(self, items: list[tuple[str, int | None]]) -> None:
        if self.index is None or self.index >= len(items):
            raise ConnectionProblem("invalid_item")
        if self.name is not None or self.size is not None:
            hits = [
                i
                for i, (name, size) in enumerate(items)
                if (self.name is None or name == self.name) and (self.size is None or size == self.size)
            ]
            if hits != [self.index]:
                raise ConnectionProblem("ambiguous_item" if len(hits) > 1 else "item_mismatch")


class Request(StrictRecord):
    target: Target
    idempotency_key: Key
    method: Method
    reference: Reference | None = None
    variant: Variant = "default"
    format: Document | None = None
    include_media: bool = False
    stickers: list[Identifier] | Literal["all"] | None = None
    timeout_seconds: int = Field(default=600, ge=1, le=86400)

    @model_validator(mode="after")
    def selection(self) -> Request:
        if (self.method in ("media", "wav", "acquire", "note")) != (self.reference is not None):
            raise ValueError("Unexpected or missing message reference")
        if self.reference:
            if self.method == "note" and self.reference.revision is None:
                raise ValueError("Select the advertised note revision")
            if (
                self.reference.revision is not None
                and self.method != "note"
                and (self.method != "acquire" or self.reference.index is None)
            ):
                raise ValueError("Unexpected or incomplete note reference")
        if self.method != "media" and self.variant != "default":
            raise ValueError("Select a variant for a media export only")
        if self.method != "chat" and (self.format or self.include_media):
            raise ValueError("Format and media options require a transcript")
        if (self.method in ("stickers", "chat_stickers")) != (self.stickers is not None):
            raise ValueError("Select stickers explicitly")
        if isinstance(self.stickers, list) and (
            not 1 <= len(self.stickers) <= 500 or len(set(self.stickers)) != len(self.stickers)
        ):
            raise ValueError("Select up to 500 distinct sticker IDs")
        if (
            self.method == "chat_stickers"
            and isinstance(self.stickers, list)
            and not all(map(server_id, self.stickers))
        ):
            raise ValueError("Select sticker message IDs")
        return self


class Rule(StrictRecord):
    """Owner-controlled acquisition ceiling for a specific login and chat. Zero means off."""

    target: Target
    image: Limit = 0
    video: Limit = 0
    file: Limit = 0
    note_image: Limit = 0
    note_video: Limit = 0
    budget: int = Field(default=MAX_JOB_BYTES, ge=0, le=2**40)
    reserve: int = Field(default=RESERVE, ge=RESERVE, le=2**50)

    def admits(self, kind: MediaKind, size: int, *, note: bool) -> bool:
        if note and kind == "file":
            return False
        return 0 < size <= getattr(self, ("note_" if note else "") + kind)


@dataclass(frozen=True)
class Output:
    name: str
    info: dict[str, Any]
    data: bytes | None = field(default=None, repr=False)

    @property
    def sha256(self) -> str | None:
        return hashlib.sha256(self.data).hexdigest() if self.data is not None else None

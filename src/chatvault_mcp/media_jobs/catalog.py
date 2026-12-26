# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Typed synthetic publisher. Descriptors contain no URLs, external paths or executable commands."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from chatvault_mcp.bridge_client import response_object
from chatvault_mcp.companion.profile import (
    ConnectionProblem,
    ConversationID,
    Identifier,
    Positive,
    Profile,
    StrictRecord,
    checked_directory,
    private_bytes,
)
from chatvault_mcp.db.media_crypto import MAX_MEDIA_BYTES
from chatvault_mcp.db.reader import binding_message, legacy_binding_messages
from chatvault_mcp.media_jobs.model import MediaKind, Reference
from chatvault_mcp.messaging.assets import media_type
from chatvault_mcp.messaging.model import digest
from chatvault_mcp.messaging.workspace import synthetic_actor

SHA = Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Blob(StrictRecord):
    name: str = Field(min_length=1, max_length=255)
    kind: MediaKind
    size: int = Field(gt=0, le=MAX_MEDIA_BYTES)
    sha256: SHA

    @model_validator(mode="after")
    def safe_type(self) -> Blob:
        extensions = {"image": (".png", ".jpeg", ".jpg", ".gif"), "video": (".mp4",)}
        if self.kind in extensions and not self.name.lower().endswith(extensions[self.kind]):
            raise ValueError("Unsupported format")
        if any(c in self.name for c in ("/", "\\", "\x00")):
            raise ValueError("Expected a display name")
        return self

    def identity(self, folder: Path) -> tuple | None:
        path = checked_directory(folder) / self.sha256
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if path.is_symlink() or not path.is_file() or info.st_nlink != 1:
            raise ConnectionProblem("unsafe_asset")
        return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)

    def read(self, folder: Path) -> bytes:
        before = self.identity(folder)
        if not before:
            raise ConnectionProblem("asset_missing")
        raw = private_bytes(folder / self.sha256, self.size)
        if self.identity(folder) != before or len(raw) != self.size or hashlib.sha256(raw).hexdigest() != self.sha256:
            raise ConnectionProblem("asset_changed")
        if self.name.lower().endswith(".gif") and self.kind == "image":
            from chatvault_mcp.media_jobs.gif import frames

            frames(raw)
        else:
            media_type(self.kind, self.name, raw)
        return raw


class Sticker(StrictRecord):
    session: ConversationID
    id: Identifier
    asset: Blob


class BoundMessage(StrictRecord):
    session: ConversationID
    source_id: str
    fingerprint: SHA

    def check(self, message: dict) -> None:
        if self.session != message["session"] or self.fingerprint not in (
            _fingerprint_bound(variant) for variant in legacy_binding_messages(message)
        ):
            raise ConnectionProblem("source_changed")


def _fingerprint_bound(message: dict) -> str:
    return digest(
        message["session"],
        str(message["server_id"]),
        message["type"],
        message["create_time"],
        message["sender_wxid"],
        message["content"],
    )


def fingerprint(message: dict) -> str:
    return _fingerprint_bound(binding_message(message))


class Note(BoundMessage):
    revision: Positive
    title: str = Field(max_length=512)
    body: str = Field(max_length=65536)
    items: list[Blob] = Field(max_length=1000)

    def item(self, ref: Reference) -> Blob:
        if ref.source_id != self.source_id or ref.revision != self.revision:
            raise ConnectionProblem("stale_note")
        if ref.index is None or ref.index >= len(self.items):
            raise ConnectionProblem("invalid_item")
        blob = self.items[ref.index]
        if ref.name is not None or ref.size is not None:
            hits = [
                i
                for i, value in enumerate(self.items)
                if (ref.name is None or value.name == ref.name) and (ref.size is None or value.size == ref.size)
            ]
            if hits != [ref.index]:
                raise ConnectionProblem("ambiguous_item" if len(hits) > 1 else "item_mismatch")
        return blob


class Offer(BoundMessage):
    asset: Blob


class Transcript(BoundMessage):
    origin: Literal["client", "local"]
    text: str = Field(min_length=1, max_length=65536)


class Catalog(StrictRecord):
    owner: str
    offers: list[Offer] = Field(max_length=1000)
    notes: list[Note] = Field(max_length=1000)
    stickers: list[Sticker] = Field(max_length=10000)
    transcripts: list[Transcript] = Field(max_length=1000)

    @model_validator(mode="after")
    def distinct(self) -> Catalog:
        keys = [(row.session, row.source_id) for row in [*self.offers, *self.notes, *self.transcripts]]
        stickers = [(row.session, row.id) for row in self.stickers]
        if len(keys) != len(set(keys)) or len(stickers) != len(set(stickers)):
            raise ValueError("Conflicting fixture identifiers")
        if any(row.asset.kind != "image" for row in self.stickers):
            raise ValueError("Invalid sticker")
        return self

    def find(self, session: str, source_id: str) -> BoundMessage | None:
        return next(
            (
                r
                for r in (*self.offers, *self.notes, *self.transcripts)
                if r.session == session and r.source_id == source_id
            ),
            None,
        )

    def candidates(self, session: str):
        for row in self.offers:
            if row.session == session:
                yield Reference(source_id=row.source_id), row.asset
        for note in self.notes:
            if note.session == session:
                for index, blob in enumerate(note.items):
                    yield Reference(source_id=note.source_id, revision=note.revision, index=index), blob

    @classmethod
    def read(cls, profile: Profile, root: Path) -> Catalog:
        synthetic_actor(profile)
        try:
            data = private_bytes(root / "catalog.json", 4 * 1024 * 1024)
            value = cls.model_validate(json.loads(data, object_pairs_hook=response_object))
        except (ValueError, RecursionError):
            raise ConnectionProblem("invalid_catalog") from None
        if value.owner != profile.scope_id:
            raise ConnectionProblem("wrong_catalog_owner")
        return value

# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Plan a change on a private copy. Reconstruct evidence from stored objects on a separate read."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from chatvault_mcp.db.reader import binding_message
from chatvault_mcp.messaging.model import digest
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.social.feed import describe_assets, read_asset
from chatvault_mcp.social.intents import MAX_AFFECTED, Request
from chatvault_mcp.social.records import Data
from chatvault_mcp.social.scope import Visible, require

_TABLES = {"contacts", "groups", "requests", "events", "posts", "favorites", "tags", "assets"}


def history(view: Visible, session: str) -> dict:
    """Prove an immutable snapshot and the exact visible row sequence, including empty history."""
    result = hashlib.sha256()
    cursor = None
    count = 0
    size = 500
    source = view.scope.view
    # Filtered pages can be empty. Bound traversal by the raw snapshot count and
    # reject repeated or regressing positions even when a whole page is hidden.
    maximum = max(1, (source.reader.count_messages(session) + size - 1) // size)
    for _ in range(maximum):
        previous = cursor
        rows, cursor = source.page(session, cursor, size)
        for row in rows:
            result.update(digest(binding_message(row)).encode())
        count += len(rows)
        if cursor is None:
            break
        require(previous is None or cursor > previous, "incomplete_history")
    require(cursor is None and count == source.count(session), "incomplete_history")
    return {"count": count, "proof": digest(source.revision, result.hexdigest())}


def observe(view: Visible, evidence: dict) -> str:
    """The operation row is a lookup recipe. The proof comes from the independent fixture and history."""
    values = []
    for table, identifier in evidence["records"]:
        require(table in _TABLES, "invalid_evidence")
        entity = getattr(view.data, table).get(identifier)
        values.append(entity.model_dump() if entity else None)
        if table == "assets":
            require(entity, "asset_missing")
            raw, _ = read_asset(view, entity)
            values.append(hashlib.sha256(raw).hexdigest())
        if table == "favorites" and entity and evidence["check_attachments"]:
            values.append(describe_assets(view, entity.attachments))
    if evidence.get("history"):
        values.append(history(view, evidence["history"]))
    if evidence.get("anchor"):
        values.append(binding_message(view.scope.view.exact(*evidence["anchor"])))
    return digest(view.check_actor(), evidence, values)


@dataclass
class Plan:
    before: Visible
    request: Request
    operation_id: str
    created: int
    data: Data = field(init=False)
    facts: dict = field(default_factory=dict)
    records: set[tuple[str, str]] = field(default_factory=set)
    outcomes: list[dict] = field(default_factory=list)
    affected: list[str] = field(default_factory=list)
    destination: str | None = None
    result_id: str | None = None
    interaction: dict | None = None
    publication: dict | None = None
    retained: str | None = None
    anchor: tuple[str, str] | None = None

    def __post_init__(self):
        self.data = self.before.data.model_copy(deep=True)
        self.actor = self.before.check_actor()
        self.change = self.request.change
        self.subject = getattr(self.change, "subject", self.new_id)
        for key in ("text", "title", "greeting", "name"):
            text = getattr(self.change, key, "")
            require(
                redact_sensitive(text) == text and all(c in "\n\t" or c.isprintable() for c in text),
                "unreviewable_text",
            )

    @property
    def new_id(self) -> str:
        return self.operation_id.replace("soc-", "item-", 1)

    def select(self, table: str, record):
        require(record is not None, "object_unavailable")
        require(record.revision == self.change.revision, "revision_changed")
        self.records.add((table, record.id))
        if table == "contacts":
            self.facts["subject_name"] = record.display
        elif table in ("groups", "tags"):
            self.facts["subject_name"] = record.name
        elif table == "favorites":
            self.facts["subject_name"] = record.title
        return record

    def watch(self, table: str, key: str) -> None:
        require(table in _TABLES and key in getattr(self.before.data, table), "object_unavailable")
        self.records.add((table, key))

    def put(self, table: str, record) -> None:
        self.records.add((table, record.id))
        getattr(self.data, table)[record.id] = record

    def remove(self, table: str, key: str) -> None:
        self.records.add((table, key))
        del getattr(self.data, table)[key]

    def retain(self, session: str) -> None:
        self.retained = session
        self.facts["history_count"] = history(self.before, session)["count"]

    def evidence(self) -> dict:
        return {
            "records": [list(row) for row in sorted(self.records)],
            "history": self.retained,
            "anchor": list(self.anchor) if self.anchor else None,
            "items": self.outcomes,
            "result_id": self.result_id,
            **({"interaction": self.interaction} if self.interaction else {}),
            **({"publication": self.publication} if self.publication else {}),
            "check_attachments": self.change.kind in ("note_edit", "note_share", "note_create"),
        }

    def binding(self) -> dict:
        return {
            "subject": self.subject,
            "destination": self.destination,
            "affected": self.affected,
            "retain_history": bool(self.retained),
        }

    def preview(self) -> dict:
        return {
            "actor": self.actor,
            "login": self.request.login.model_dump(),
            "change": self.change.model_dump(),
            "confirm": self.binding(),
            "details": self.facts,
            "items": self.outcomes,
        }

    def hashes(self) -> tuple[str, str, str]:
        require(len(self.affected) <= MAX_AFFECTED, "too_many_affected")
        projected = Visible(self.before.scope, self.before.revision, self.data)
        require(projected.allowed == self.before.allowed, "visibility_changed")
        evidence = self.evidence()
        expected = observe(projected, evidence)
        checked = observe(self.before, evidence)
        fingerprint = digest(self.request.fingerprint(), self.before.scope.identity, self.preview(), checked, expected)
        return fingerprint, digest(self.binding()), expected

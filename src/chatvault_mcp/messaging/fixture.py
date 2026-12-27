# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Synthetic client state. The snapshot, real queue and native client remain untouched."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from typing import Any

from chatvault_mcp.messaging.assets import media_type
from chatvault_mcp.messaging.model import MEDIA, Plan, digest
from chatvault_mcp.reply.receipts import account_scope

# Queries refer only to fixed fixture tables. IDs originating in these tables
# use a separate namespace and cannot be mistaken for server-issued IDs.
_TABLE = {"favorite": "favorites", "mark_read": "reads", "recall": "recalls"}


def message(db: sqlite3.Connection, stream: str, source: str) -> dict[str, Any] | None:
    row = db.execute("SELECT * FROM messages WHERE stream=? AND message_id=? AND draft=0", (stream, source)).fetchone()
    if not row:
        return None
    result = dict(row)
    data = result.pop("asset_data")
    result["checksum"] = hashlib.sha256(data).hexdigest() if data is not None else None
    return result


def modified(db: sqlite3.Connection, stream: str, source: str, kind: str) -> bool:
    table = _TABLE[kind]
    return db.execute(f"SELECT 1 FROM {table} WHERE stream=? AND source_id=?", (stream, source)).fetchone() is not None


def apply(db: sqlite3.Connection, operation: str, actor: str, plan: Plan, now: float) -> None:
    """Commit the modeled change independently of the operation ledger. No acknowledgement payload."""
    item = plan.intent
    action = item.action
    key = (operation, plan.stream, item.session)
    if action == "mark_read":
        db.execute("INSERT INTO reads VALUES (?,?,?,?,0,?)", (*key, plan.read_head, actor))
    elif action == "recall":
        db.execute("INSERT INTO recalls VALUES (?,?,?,?,?,?)", (*key, item.source_id, plan.source_hash, actor))
    elif action == "favorite":
        db.execute(
            "INSERT INTO favorites VALUES (?,?,?,?,?,?,?)",
            (*key, item.source_id, plan.source_hash, plan.missing_resources, actor),
        )
    else:
        db.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                *key,
                actor,
                "sim-" + secrets.token_hex(16),
                now,
                item.draft_only,
                action,
                item.body,
                item.source_id,
                plan.source_hash,
                json.dumps(item.mentions),
                item.asset,
                plan.asset.data if plan.asset else None,
            ),
        )


def readback(db: sqlite3.Connection, operation: str, action: str) -> tuple[str, str | None, bool] | None:
    """Reconstruct evidence from persisted fields, never from a submitted request or return code."""
    table = _TABLE.get(action, "messages")
    row = db.execute(f"SELECT * FROM {table} WHERE operation_id=?", (operation,)).fetchone()
    if not row:
        return None
    source = source_hash = asset = head = result_id = None
    draft = missing = False
    body = ""
    mentions = []
    if table == "messages":
        action = row["kind"]
        actor = row["sender"]
        result_id = row["message_id"]
        if not isinstance(result_id, str) or not re.fullmatch(r"sim-[a-f0-9]{32}", result_id):
            return None
        draft = bool(row["draft"])
        source, source_hash = row["parent_id"], row["parent_hash"]
        body = row["text"]
        mentions = json.loads(row["mentions"])
        name, data = row["asset_name"], row["asset_data"]
        if action in MEDIA:
            if not data or not name:
                return None
            asset = {
                "name": name,
                "type": media_type(action, name, data),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        elif name is not None or data is not None:
            return None
    else:
        actor = row["actor"]
        if action == "mark_read":
            if row["unread"] != 0:
                return None
            head = row["head"]
        else:
            source, source_hash = row["source_id"], row["source_hash"]
            if action == "favorite":
                missing = bool(row["missing_resources"])
    proof = {
        "stream": row["stream"],
        "target": row["session"],
        "action": action,
        "author": account_scope(actor),
        "draft": draft,
        "source": source,
        "source_hash": source_hash,
        "body": digest(body),
        "mentions": mentions,
        "asset": asset,
        "read_head": head,
        "missing_resources": missing,
    }
    return digest(proof), result_id, missing


def view(db: sqlite3.Connection, stream: str, head: str, unread: int, *, media: bool) -> dict[str, Any]:
    """Return bounded synthetic changes without exposing local paths, message bodies or media bytes."""
    read = db.execute(
        "SELECT unread FROM reads WHERE stream=? AND head=? ORDER BY rowid DESC LIMIT 1", (stream, head)
    ).fetchone()
    items = []
    for row in db.execute(
        """SELECT m.message_id,m.kind,m.draft,m.parent_id,m.mentions,m.asset_name,
            EXISTS(SELECT 1 FROM recalls r WHERE r.stream=m.stream AND r.source_id=m.message_id) AS recalled
           FROM messages m WHERE m.stream=? ORDER BY m.rowid DESC LIMIT 100""",
        (stream,),
    ):
        items.append(
            {
                "id": row["message_id"],
                "kind": row["kind"],
                "draft": bool(row["draft"]),
                "parent_id": row["parent_id"],
                "mentions": json.loads(row["mentions"]),
                "asset": row["asset_name"] if media else None,
                "recalled": bool(row["recalled"]),
            }
        )
    recalls = [
        row[0]
        for row in db.execute("SELECT source_id FROM recalls WHERE stream=? ORDER BY rowid DESC LIMIT 100", (stream,))
    ]
    favorites = [
        {"source_id": row[0], "missing_resources": bool(row[1]) if media else None}
        for row in db.execute(
            "SELECT source_id,missing_resources FROM favorites WHERE stream=? ORDER BY rowid DESC LIMIT 100", (stream,)
        )
    ]
    return {"unread_count": read[0] if read else unread, "items": items, "recalls": recalls, "favorites": favorites}

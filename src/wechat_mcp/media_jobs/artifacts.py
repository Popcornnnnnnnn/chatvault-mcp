# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Chunked private outputs. An MCP range reads and validates at most two adjacent blocks."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Iterable, Iterator

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.media_jobs.model import MAX_READ, Output

SCHEMA = """
CREATE TABLE files (
    job TEXT NOT NULL, name TEXT NOT NULL, info TEXT NOT NULL, size INTEGER NOT NULL,
    sha256 TEXT, PRIMARY KEY(job, name)
);
CREATE TABLE blocks (
    job TEXT NOT NULL, name TEXT NOT NULL, position INTEGER NOT NULL, sha256 BLOB NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY(job, name, position)
);
"""


def _blocks(parts: Iterable[bytes]) -> Iterator[bytes]:
    buffer = bytearray()
    for part in parts:
        rest = memoryview(part)
        while rest:
            take = min(MAX_READ - len(buffer), len(rest))
            buffer.extend(rest[:take])
            rest = rest[take:]
            if len(buffer) == MAX_READ:
                yield bytes(buffer)
                buffer.clear()
    if buffer:
        yield bytes(buffer)


def insert(db: sqlite3.Connection, job: str, output: Output, parts: Iterable[bytes] | None = None) -> None:
    size = 0
    checksum = None
    if parts is not None or output.data is not None:
        full = hashlib.sha256()
        for block in _blocks(parts if parts is not None else (output.data,)):
            full.update(block)
            db.execute(
                "INSERT INTO blocks VALUES(?,?,?,?,?)", (job, output.name, size, hashlib.sha256(block).digest(), block)
            )
            size += len(block)
        checksum = full.hexdigest()
    db.execute("INSERT INTO files VALUES(?,?,?,?,?)", (job, output.name, json.dumps(output.info), size, checksum))


def published(db: sqlite3.Connection, job: str, name: str) -> sqlite3.Row:
    row = db.execute(
        """SELECT f.* FROM files f JOIN jobs j ON f.job=j.id
        WHERE f.job=? AND f.name=? AND j.state IN ('completed','partial') AND f.sha256 IS NOT NULL""",
        (job, name),
    ).fetchone()
    if row is None:
        raise ConnectionProblem("artifact_unavailable")
    return row


def stream(db: sqlite3.Connection, row: sqlite3.Row, start: int = 0, stop: int | None = None) -> Iterator[bytes]:
    """Verify both block integrity and the whole digest on a complete read, including an empty file."""
    end = row["size"] if stop is None else min(stop, row["size"])
    if not 0 <= start <= end:
        raise ConnectionProblem("invalid_range")
    full = hashlib.sha256() if start == 0 and end == row["size"] else None
    next_pos = start
    rows = db.execute(
        """SELECT position,sha256,data FROM blocks
           WHERE job=? AND name=? AND position>=? AND position<? ORDER BY position""",
        (row["job"], row["name"], start // MAX_READ * MAX_READ, end),
    )
    for position, checksum, block in rows:
        if (
            position != next_pos // MAX_READ * MAX_READ
            or len(block) != min(MAX_READ, row["size"] - position)
            or hashlib.sha256(block).digest() != checksum
        ):
            raise ConnectionProblem("artifact_changed")
        if full:
            full.update(block)
        yield block[next_pos - position : end - position]
        next_pos = min(end, position + len(block))
    if next_pos != end or (full and full.hexdigest() != row["sha256"]):
        raise ConnectionProblem("artifact_changed")


def verified(db: sqlite3.Connection, row: sqlite3.Row) -> Output:
    return Output(row["name"], json.loads(row["info"]), b"".join(stream(db, row)))

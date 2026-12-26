# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Shared cursor validation for local readers and MCP."""


class InvalidCursor(ValueError):
    """A malformed or incompatible page token. Messages must never echo the token."""


def parse_snapshot_cursor(cursor: str | int) -> int:
    if isinstance(cursor, str):
        try:
            value = int(cursor.strip().removeprefix("cursor_"))
        except ValueError as exc:
            raise InvalidCursor("Invalid cursor format; use next_cursor from the previous page") from exc
    elif type(cursor) is int:
        value = cursor
    else:
        raise InvalidCursor(f"Invalid cursor type: {type(cursor).__name__}")
    if value < 0:
        raise InvalidCursor("Cursor offset must be non-negative")
    if value > 2**63 - 1:
        raise InvalidCursor("Cursor offset exceeds the snapshot range")
    return value

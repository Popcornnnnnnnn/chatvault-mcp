# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Bounded reads of optional Weixin packed message fields."""
from __future__ import annotations

import sqlite3

from chatvault_mcp.db.decompress import MAX_CONTENT_BYTES, clean_content, truncate_utf8_bytes

_MAX_PACKED_BYTES = 65536


def voice_column(db: sqlite3.Connection, table: str) -> str:
    """Attached views align the optional column. Only overflow tables need a schema probe."""
    if not table.startswith('"v_') and not any(
        row[1].lower() == "packed_info_data" for row in db.execute(f"PRAGMA table_info({table})")
    ):
        return "NULL"
    return (
        "CASE WHEN (local_type & 4294967295) = 34 AND typeof(packed_info_data) = 'blob' "
        f"AND length(packed_info_data) <= {_MAX_PACKED_BYTES} THEN packed_info_data END"
    )


def _protobuf_bytes(data: bytes, field: int) -> bytes:
    """Read a single length-delimited field, validating the entire enclosing message."""
    pos = 0

    def varint() -> int:
        nonlocal pos
        value = 0
        for shift in range(0, 64, 7):
            byte = data[pos]
            pos += 1
            if (shift == 63 and byte > 1) or (shift and byte == 0):
                raise ValueError
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError

    result = None
    while pos < len(data):
        number, wire = divmod(varint(), 8)
        if not 0 < number < 2**29 or (number == field and (wire != 2 or result is not None)):
            raise ValueError
        if wire == 0:
            varint()
        elif wire in (1, 5):
            pos += 8 if wire == 1 else 4
        elif wire == 2:
            length = varint()
            if number == field:
                result = data[pos:pos + length]
            pos += length
        else:
            raise ValueError
    if pos != len(data) or result is None:
        raise ValueError
    return result


def extract_voice_transcript(data: object, max_bytes: int = MAX_CONTENT_BYTES) -> str | None:
    """Read cached voice text (5.2), rejecting ambiguous, malformed or oversized messages."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or memoryview(data).nbytes > _MAX_PACKED_BYTES:
        return None
    try:
        raw = _protobuf_bytes(_protobuf_bytes(bytes(data), 5), 2)
        text = clean_content(raw.decode("utf-8")).strip()
    except (ValueError, IndexError):
        return None
    return truncate_utf8_bytes(text, max_bytes) or None

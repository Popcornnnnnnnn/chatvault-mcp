# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Bounded GIF frame verification. Do not rewrite, flatten or render the supplied bytes."""

from __future__ import annotations

import struct

from wechat_mcp.companion.profile import ConnectionProblem


def _require(condition: bool) -> None:
    if not condition:
        raise ConnectionProblem("invalid_gif")


def _pixels(data: bytearray, bits: int, expected: int, colors: int) -> None:
    """Validate the LZW code stream using sequence lengths instead of expanding frames."""
    _require(2 <= bits <= 8)
    clear = 1 << bits
    lengths = [1] * clear + [0, 0]
    width, previous, offset, count = bits + 1, 0, 0, 0
    while offset + width <= len(data) * 8:
        byte = offset // 8
        code = (int.from_bytes(data[byte : byte + 3], "little") >> (offset % 8)) & ((1 << width) - 1)
        offset += width
        if code == clear:
            del lengths[clear + 2 :]
            width, previous = bits + 1, 0
            continue
        if code == clear + 1:
            _require(count == expected)
            return
        _require(code >= clear or code < colors)
        if code == len(lengths):
            _require(previous > 0)
            length = previous + 1
        else:
            _require(code < len(lengths))
            length = lengths[code]
        count += length
        _require(count <= expected)
        if previous and len(lengths) < 4096:
            lengths.append(previous + 1)
            if len(lengths) == 1 << width and width < 12:
                width += 1
        previous = length
    raise ConnectionProblem("invalid_gif")


def frames(data: bytes) -> int:
    _require(len(data) >= 14 and data[:6] in (b"GIF87a", b"GIF89a") and len(data) <= 8 * 1024 * 1024)
    width, height, flags = struct.unpack_from("<HHB", data, 6)
    palette = 2 << (flags & 7) if flags & 128 else 0
    pos = 13 + palette * 3
    count = total = 0

    def take(size: int) -> bytes:
        nonlocal pos
        _require(pos + size <= len(data))
        pos += size
        return data[pos - size : pos]

    def blocks() -> bytearray:
        result = bytearray()
        while size := take(1)[0]:
            result.extend(take(size))
        return result

    while pos < len(data):
        marker = take(1)
        if marker == b";":
            _require(count > 0 and pos == len(data))
            return count
        if marker == b"!":
            take(1)
            blocks()
            continue
        _require(marker == b",")
        x, y, w, h, local = struct.unpack("<HHHHB", take(9))
        total += w * h
        _require(w * h > 0 and x + w <= width and y + h <= height and total <= 16_777_216 and count < 1000)
        colors = palette
        if local & 128:
            colors = 2 << (local & 7)
            take(colors * 3)
        bits = take(1)[0]
        _pixels(blocks(), bits, w * h, colors)
        count += 1
    raise ConnectionProblem("invalid_gif")

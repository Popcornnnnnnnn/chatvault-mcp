# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Read only bounded, owner-selected files from a synthetic profile's asset directories."""

from __future__ import annotations

import os
import stat
import struct
import zlib
from pathlib import Path

from wechat_mcp.companion.profile import ConnectionProblem, checked_directory, private_bytes
from wechat_mcp.messaging.model import Asset, Intent

MAX_BYTES = 8 * 1024 * 1024


def _identity(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
        or info.st_size <= 0
    ):
        raise ConnectionProblem("asset_unavailable")
    if info.st_size > MAX_BYTES:
        raise ConnectionProblem("asset_too_large")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _png(data: bytes) -> bool:
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    image = False
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + size + 12
        if end > len(data) or zlib.crc32(data[offset + 4 : end - 4]) != int.from_bytes(data[end - 4 : end], "big"):
            return False
        if offset == 8 and (kind != b"IHDR" or size != 13 or not all(struct.unpack_from(">II", data, offset + 8))):
            return False
        if kind == b"IEND":
            return size == 0 and image and end == len(data)
        image |= kind == b"IDAT" and size > 0
        offset = end
    return False


def _jpeg(data: bytes) -> bool:
    """Require a dimensioned frame and a scan with data, not just magic bytes."""
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return False
    offset = 2
    frame = False
    while offset + 4 < len(data):
        if data[offset] != 0xFF:
            return False
        kind = data[offset + 1]
        size = int.from_bytes(data[offset + 2 : offset + 4], "big")
        end = offset + size + 2
        if size < 2 or end > len(data) - 2:
            return False
        if kind in (0xC0, 0xC2):
            if size < 11 or not all(struct.unpack_from(">HH", data, offset + 5)):
                return False
            frame = True
        elif kind == 0xDA:
            return frame and size >= 8 and end < len(data) - 2
        offset = end
    return False


def _boxes(data: memoryview):
    while data:
        if len(data) < 8:
            raise ConnectionProblem("invalid_video")
        size, kind = struct.unpack_from(">I4s", data)
        # AVAssetWriter can use an extended header even for a tiny offline clip.
        header = 8
        if size == 1:
            header = 16
            if len(data) < header:
                raise ConnectionProblem("invalid_video")
            size = struct.unpack_from(">Q", data, 8)[0]
        if not header <= size <= len(data):
            raise ConnectionProblem("invalid_video")
        yield kind, data[header:size]
        data = data[size:]


def _video(data: bytes) -> bool:
    # Small, non-fragmented ISO BMFF fixtures only. This checks the container
    # and track class, and makes no claim about codec support or playability.
    if data[4:8] != b"ftyp":
        return False
    video = payload = declared = False
    for kind, box in _boxes(memoryview(data)):
        if kind == b"ftyp" and len(box) >= 8:
            declared = True
        if kind == b"mdat" and box:
            payload = True
        if kind == b"moov":
            for track, child in _boxes(box):
                if track != b"trak":
                    continue
                for media, parts in _boxes(child):
                    if media == b"mdia":
                        video |= any(tag == b"hdlr" and value[8:12] == b"vide" for tag, value in _boxes(parts))
    return video and declared and payload


def media_type(kind: str, name: str, data: bytes) -> str:
    suffix = Path(name).suffix.lower()
    if kind == "file":
        return "application/octet-stream"
    if kind in ("image", "sticker") and suffix == ".png" and _png(data):
        return "image/png"
    if kind == "image" and suffix in (".jpg", ".jpeg") and _jpeg(data):
        return "image/jpeg"
    if kind == "video" and suffix == ".mp4" and _video(data):
        return "video/mp4"
    raise ConnectionProblem("asset_type_mismatch")


def read_asset(root: Path, intent: Intent) -> Asset | None:
    if not intent.asset:
        return None
    name = intent.asset
    if Path(name).name != name or name in (".", "..") or "\\" in name:
        raise ConnectionProblem("invalid_asset")
    try:
        folder = checked_directory(root / ("stickers" if intent.action == "sticker" else "assets"))
        path = folder / name
        state = _identity(path)
        data = private_bytes(path, MAX_BYTES)
        if state != _identity(path) or state[2] != len(data):
            raise ConnectionProblem("asset_changed")
    except OSError:
        raise ConnectionProblem("asset_unavailable") from None
    return Asset(name, media_type(intent.action, name, data), state, data)

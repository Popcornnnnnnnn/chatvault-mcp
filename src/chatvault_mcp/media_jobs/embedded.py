# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Read only record blocks and sticker references from privacy-filtered messages."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from xml.parsers.expat import ExpatError

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES, safe_xml_fromstring
from chatvault_mcp.db.favorites import _parse_record_items
from chatvault_mcp.db.media_crypto import MAX_MEDIA_BYTES, MediaDecodeError, sniff_plain_image_format
from chatvault_mcp.db.message_format import strip_group_sender_prefix
from chatvault_mcp.media_jobs.gif import frames
from chatvault_mcp.media_jobs.model import MAX_READ, Output, Reference
from chatvault_mcp.media_jobs.source import View
from chatvault_mcp.media_jobs.store import Batch, Job
from chatvault_mcp.messaging.assets import MAX_BYTES, media_type
from chatvault_mcp.messaging.model import digest
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.reply.receipts import server_id


def _xml(text: str) -> ET.Element | None:
    try:
        return safe_xml_fromstring(strip_group_sender_prefix(text).strip(), max_bytes=MAX_MESSAGE_XML_BYTES)
    except (ValueError, ET.ParseError, ExpatError, RecursionError):
        return None


def _read(view: View, msg: dict, kind: str, checksum: str, size: int | None, *, preview: bool = False) -> bytes:
    limit = MAX_BYTES if kind == "image" and msg["type"] == 47 else MAX_MEDIA_BYTES
    try:
        candidate = view.media._embedded_candidate(msg, kind, checksum, size, limit)
        if not candidate:
            raise ConnectionProblem("asset_missing")
        if preview and candidate["size"] > MAX_READ:
            raise ConnectionProblem("preview_too_large")
        view.watch(candidate["_path"])
        return view.media._read_resource_bytes(candidate, limit)
    except (MediaDecodeError, OSError):
        raise ConnectionProblem("unverified_asset") from None


def _image(data: bytes) -> tuple[str, int]:
    fmt = (sniff_plain_image_format(data) or "").lower()
    if fmt == "gif":
        return fmt, frames(data)
    media_type("image", "image." + fmt, data)
    return fmt, 1


@dataclass(frozen=True)
class SharedNote:
    message: dict
    revision: int
    title: str
    body: str
    items: list[dict]

    @classmethod
    def parse(cls, msg: dict, ref: Reference) -> SharedNote | None:
        if msg["type"] != 49:
            return None
        root = _xml(msg["content"])
        if root is None or root.tag not in ("msg", "appmsg"):
            return None
        app = root if root.tag == "appmsg" else root.find("appmsg")
        if app is None or app.findtext("type", "").strip() != "24":
            return None
        records = app.findall("recorditem")
        if len(records) != 1 or len(app.findall("type")) != 1 or len(root.findall("appmsg")) > 1:
            raise ConnectionProblem("note_unavailable")
        record = records[0]
        text = (record.text or "").strip()
        if text and not len(record):
            inner = _xml(text)
        elif not text and len(record) == 1 and not (record[0].tail or "").strip():
            inner = record[0]
        else:
            raise ConnectionProblem("note_unavailable")
        if inner is None or inner.tag not in ("recordinfo", "favitem") or len(inner.findall("datalist")) != 1:
            raise ConnectionProblem("note_unavailable")
        blocks = inner.find("datalist")
        if (
            not 1 <= len(blocks) <= 1000
            or blocks.get("count", str(len(blocks))).strip() != str(len(blocks))
            or len(inner.findall(".//dataitem")) != len(blocks)
        ):
            raise ConnectionProblem("invalid_note")
        for block in blocks:
            if block.tag != "dataitem" or not block.get("datatype", "").strip():
                raise ConnectionProblem("invalid_note")
            if any(len(block.findall(tag)) > 1 for tag in ("datatitle", "fullsize", "fullmd5")):
                raise ConnectionProblem("ambiguous_item")
        # Only expose display fields. Never use links, paths or nested XML as locators.
        body, items = [], []
        for index, item in enumerate(_parse_record_items(inner)):
            if item["data_type"] == "1":
                body.append(redact_sensitive(item["description"] or item["title"]))
                continue
            kind = {"2": "image", "4": "video", "8": "file"}.get(item["data_type"], "unsupported")
            size = item.get("file_size")
            if (
                not size
                or not 0 < size <= MAX_MEDIA_BYTES
                or not re.fullmatch("[0-9]{1,10}", blocks[index].findtext("fullsize", "").strip())
            ):
                size = None
            items.append(
                {
                    "index": len(items),
                    "block_index": index,
                    "kind": kind,
                    "name": redact_sensitive(item["title"])[:255],
                    "size": size,
                    "checksum": item["full_md5"].lower(),
                }
            )
        # JSON-safe revision for clients. The job separately pins the full snapshot.
        identity = digest(msg["session"], ref.source_id, msg["sender_wxid"], msg["create_time"], msg["content"])
        revision = int(identity[:13], 16) + 1
        if ref.revision is not None and revision != ref.revision:
            raise ConnectionProblem("stale_note")
        if ref.index is not None:
            ref.check_item([(item["name"], item["size"]) for item in items])
        title = redact_sensitive(app.findtext("title", ""))[:512]
        document = "\n".join(body)
        if len(document) > 65536:
            raise ConnectionProblem("note_too_large")
        return cls(msg, revision, title, document, items)

    def info(self, ref: Reference) -> dict:
        return {
            "kind": "note",
            "source": "local_snapshot",
            "source_id": ref.source_id,
            "revision": self.revision,
            "title": self.title,
            "body": self.body,
            "can_acquire": False,
            "items": [
                {k: v for k, v in item.items() if k != "checksum"}
                for item in self.items
                if ref.index is None or item["index"] == ref.index
            ],
        }

    def attachment(self, view: View, ref: Reference) -> Output:
        item = self.items[ref.index]
        kind = item["kind"]
        if kind == "unsupported":
            raise ConnectionProblem("unsupported_item")
        if not item["size"]:
            raise ConnectionProblem("unverified_asset")
        data = _read(view, self.message, kind, item["checksum"], item["size"])
        ext = "bin"
        if kind == "image":
            ext, _ = _image(data)
        if kind == "video":
            media_type("video", "video.mp4", data)
            ext = "mp4"
        return Output(
            f"item-{ref.index:04d}.{ext}",
            {
                "source": "local_cache",
                "source_id": ref.source_id,
                "revision": self.revision,
                "index": ref.index,
                "kind": kind,
                "content_verified": True,
            },
            data,
        )


def _sticker_ref(message: dict) -> tuple[str, int | None]:
    root = _xml(message["content"])
    if root is None or root.tag not in ("msg", "emoji"):
        return "", None
    nodes = [root] if root.tag == "emoji" else root.findall("emoji")
    if len(nodes) != 1:
        return "", None
    checksum = nodes[0].get("md5", "").strip().lower()
    length = nodes[0].get("len")
    if not re.fullmatch("[0-9a-f]{32}", checksum) or (length is not None and not re.fullmatch("[0-9]{1,9}", length)):
        return "", None
    return checksum, int(length) if length else None


def sticker_page(view: View, room: str, cursor: tuple | None, size: int) -> tuple[list[dict], tuple | None]:
    messages, cursor = view.page(room, cursor, size, message_type=47)
    return [msg for msg in messages if server_id(msg["server_id"])], cursor


def inventory(view: View, room: str, offset: int, limit: int) -> dict:
    total, cursor, page, known = 0, None, [], {}
    while True:
        messages, cursor = sticker_page(view, room, cursor, 256)
        for msg in messages:
            if total < offset + limit:
                sid = str(msg["server_id"])
                checksum, size = _sticker_ref(msg)
                previous = known.get(checksum)
                if checksum:
                    known.setdefault(checksum, sid)
                if total >= offset:
                    row = {"id": sid, "same_reference_as": previous, "size": size}
                    try:
                        asset = view.media._embedded_candidate(msg, "image", checksum, size, MAX_BYTES)
                        row["cache_candidate"] = asset is not None
                        if asset:
                            row["size"] = asset["size"]
                    except MediaDecodeError:
                        row.update(cache_candidate=False, error="unverified_asset")
                    page.append(row)
            total += 1
        if cursor is None:
            break
    return {
        "inventory": "chat",
        "stickers": page,
        "total": total,
        "offset": offset,
        "has_more": offset + len(page) < total,
    }


def sticker(view: View, room: str, sid: str, seq: int, *, preview: bool = False) -> Output:
    if not server_id(sid):
        raise ConnectionProblem("sticker_unavailable")
    msg = view.exact(room, sid)
    if msg["type"] != 47:
        raise ConnectionProblem("sticker_unavailable")
    data = _read(view, msg, "image", *_sticker_ref(msg), preview=preview)
    fmt, count = _image(data)
    return Output(
        f"sticker-{seq:05d}.{fmt}",
        {
            "source": "local_cache",
            "sticker_id": sid,
            "format": fmt,
            "frames": count,
            "animated": count > 1,
            "content_verified": True,
        },
        data,
    )


def sticker_batch(view: View, job: Job) -> Batch:
    room, selection = job.request.target.session, job.request.stickers
    if digest(view.revision, selection) != job.plan.pin:
        raise ConnectionProblem("snapshot_changed")
    if selection == "all":
        messages, cursor = sticker_page(view, room, job.cursor, 8)
        ids = [str(msg["server_id"]) for msg in messages]
        last = cursor is None
    else:
        ids = selection[job.done : job.done + 8]
        last, cursor = job.done + len(ids) == len(selection), None
    outputs = []
    for seq, sid in enumerate(ids, job.done):
        try:
            output = sticker(view, room, sid, seq)
        except ConnectionProblem as exc:
            output = Output(f"sticker-{seq:05d}", {"sticker_id": sid, "error": exc.code})
        outputs.append(output)
    return Batch(len(ids), last, tuple(outputs), cursor)

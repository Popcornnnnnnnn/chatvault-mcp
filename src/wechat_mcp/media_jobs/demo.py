# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Seed only the owner's fresh synthetic profile. No remote client or live file discovery."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from wechat_mcp.companion.profile import Profile, write_json
from wechat_mcp.db.reader import HistoryReader
from wechat_mcp.db.shards import md5_table
from wechat_mcp.demo import _build_demo_config, _make_demo_png
from wechat_mcp.media_jobs.catalog import Blob, Catalog, Note, Offer, Sticker, Transcript, fingerprint
from wechat_mcp.messaging.workspace import synthetic_actor
from wechat_mcp.private_files import private_output


def _clip(label: bytes) -> bytes:
    def box(kind: bytes, data: bytes) -> bytes:
        return (len(data) + 8).to_bytes(4, "big") + kind + data

    handler = box(b"hdlr", bytes(8) + b"vide")
    return box(b"ftyp", b"isom\0\0\0\0") + box(b"moov", box(b"trak", box(b"mdia", handler))) + box(b"mdat", label)


def _two_frames() -> bytes:
    header = b"GIF89a\1\0\1\0\x80\0\0\0\0\0\xff\xff\xff"
    frame = b"!\xf9\4\0\x0a\0\0\0,\0\0\0\0\1\0\1\0\0\2\2"
    return header + frame + b"\x44\1\0" + frame + b"\x4c\1\0;"


def _put(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with private_output(path, replace=False) as out:
        out.write(data)


def publish_demo(profile: Profile, root: Path) -> None:
    synthetic_actor(profile)
    snap = profile.snapshot()
    db = snap / "decrypted"
    base = _build_demo_config(snap).wechat_base_dir
    assert base is not None
    now = int(time.time()) - 1200
    alice, team = "wxid_alice", "demo_team@chatroom"
    library, inbox = root / "library", root / "inbox"
    library.mkdir(mode=0o700)
    inbox.mkdir(mode=0o700)

    def blob(name, kind, data, folder=inbox):
        asset = Blob(name=name, kind=kind, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        if folder is not None:
            _put(folder / asset.sha256, data)
        return asset

    def message(kind: str, name: str, data: bytes) -> str:
        checksum = hashlib.md5(data).hexdigest()
        if kind == "image":
            return f'<msg><img md5="{checksum}" hdlength="{len(data)}" /></msg>'
        if kind == "video":
            return f'<msg><videomsg md5="{checksum}" length="{len(data)}" /></msg>'
        return (
            f"<msg><appmsg><title>{name}</title><type>6</type><appattach><totallen>{len(data)}</totallen>"
            f"<md5>{checksum}</md5></appattach></appmsg></msg>"
        )

    sources = [
        (alice, 5300, "file", "Checklist.txt", b"local offline checklist\n"),
        (alice, 5301, "video", "clip.mp4", _clip(b"local")),
        (alice, 5302, "image", "full.png", _make_demo_png(48, 48)),
        (alice, 5303, "file", "report.txt", b"published separately\n"),
        (alice, 5304, "video", "sample.mp4", _clip(b"inbox")),
        (team, 5401, "image", "team.png", _make_demo_png(32, 32)),
    ]
    messages = [
        (room, sid, {"file": 49, "video": 43, "image": 3}[kind], message(kind, name, data))
        for room, sid, kind, name, data in sources
    ]
    messages += [
        (alice, 5305, 49, "<msg><appmsg><title>Project note</title><type>24</type></appmsg></msg>"),
        (alice, 5310, 34, '<msg><voicemsg voicelength="500" /></msg>'),
        (alice, 5311, 34, '<msg><voicemsg voicelength="400" /></msg>'),
    ]
    with closing(sqlite3.connect(db / "message/message_0.db")) as conn, conn:
        for pos, (session, sid, kind, content) in enumerate(messages, start=20):
            conn.execute(
                f'INSERT INTO "{md5_table(session)}" VALUES(?,?,?,?,1,?,2,?,?,NULL,0,0)',
                (pos, sid, kind, pos, now + pos, "", content),
            )

    with closing(sqlite3.connect(db / "hardlink/hardlink.db")) as conn, conn:
        month = conn.execute("SELECT username FROM dir2id WHERE rowid=2").fetchone()[0]
        for _, _, kind, name, data in sources[:2]:
            _put(base / "msg" / kind / month / name, data)
            conn.execute(
                f"INSERT INTO {kind}_hardlink_info_v4 VALUES(?,?,?,2,0,1)",
                (hashlib.md5(data).hexdigest(), name, len(data)),
            )
        key = hashlib.md5(sources[2][-1]).hexdigest()
        folder = base / "msg/attach" / hashlib.md5(alice.encode()).hexdigest() / month / "Img"
        for suffix, size in [("_t", 8), ("", 16)]:
            name, raw = key + suffix + ".dat", _make_demo_png(size, size)
            _put(folder / name, raw)
            conn.execute("INSERT INTO image_hardlink_info_v4 VALUES(?,?,?,1,2,2)", (key, name, len(raw)))

    with closing(HistoryReader(db)) as reader:

        def bound(room, sid):
            record = reader.get_message_by_server_id(room, str(sid))
            assert record is not None
            return dict(session=room, source_id=str(sid), fingerprint=fingerprint(record))

        offers = [
            Offer(**bound(room, sid), asset=blob(name, kind, data)) for room, sid, kind, name, data in sources[2:]
        ]
        notes = [
            Note(
                **bound(alice, 5305),
                revision=1,
                title="Project note",
                body="Offline agenda",
                items=[
                    blob("draft.txt", "file", b"draft v1", library),
                    blob("photo.png", "image", _make_demo_png(24, 24)),
                    blob("clip.mp4", "video", _clip(b"note")),
                    blob("draft.txt", "file", b"draft v2", library),
                ],
            )
        ]
        transcripts = [
            Transcript(**bound(alice, 5002), origin="client", text="Client-supplied example"),
            Transcript(**bound(alice, 5310), origin="local", text="Local example"),
        ]
    icon = blob("tile.png", "image", _make_demo_png(12, 12), library)
    stickers = [
        Sticker(id=item, session=alice, asset=asset)
        for item, asset in [
            ("tile", icon),
            ("blink", blob("blink.gif", "image", _two_frames(), library)),
            ("copy", icon),
            ("absent", blob("absent.png", "image", _make_demo_png(9, 9), None)),
        ]
    ]
    spec = Catalog(owner=profile.scope_id, offers=offers, notes=notes, stickers=stickers, transcripts=transcripts)
    write_json(root / "catalog.json", spec.model_dump())

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Generated contacts, relationship facts, posts and notes for a private synthetic login."""

from __future__ import annotations

import hashlib
import struct
import time
import zlib
from pathlib import Path

from wechat_mcp.demo import _make_demo_png, _png_chunk
from wechat_mcp.media_jobs.demo import _clip
from wechat_mcp.private_files import private_output
from wechat_mcp.social.records import Attachment, Comment, Contact, Data, Favorite, Group, Incoming, Member, Post, Tag

ALICE = "wxid_alice"
BOB = "wxid_bob"
GUEST = "wxid_test_social_guest"
PEER = "wxid_test_social_peer"
TEAM = "demo_team@chatroom"
OWNED = "demo_owned@chatroom"
EMPTY = "demo_empty@chatroom"


def sample_code() -> bytes:
    """QR test vector for the inert text 'offline:demo_team'. It contains no join link."""
    modules = (
        "111111100100001111111",
        "100000101001101000001",
        "101110100001101011101",
        "101110101111101011101",
        "101110100010001011101",
        "100000101001101000001",
        "111111101010101111111",
        "000000000100100000000",
        "111110111101110101010",
        "101110011101001011101",
        "010010110011101100010",
        "011110010011010001111",
        "100101110001001000011",
        "000000001101110111101",
        "111111101111100000010",
        "100000100111010111110",
        "101110101001001010000",
        "101110101010010111010",
        "101110101101110000100",
        "100000101101110001100",
        "111111101101001110010",
    )
    border = "0" * 29
    rows = [border] * 4 + ["0000" + row + "0000" for row in modules] + [border] * 4
    raw = b"".join((b"\0" + b"".join((b"\0" if v == "1" else b"\xff") * 8 for v in row)) * 8 for row in rows)
    head = struct.pack(">IIBBBBB", 232, 232, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", head)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


def seed(actor: str, folder: Path, *, clip: bytes | None = None) -> Data:
    now = int(time.time())
    data = Data(supported=["person", "group", "official", "service"], observed=now, gaps=["synthetic_sample"])
    for who, name, alias, pinyin, friend in [
        (actor, "Demo User", "me", "", False),
        (ALICE, "Alice", "alice_pm", "", True),
        (BOB, "Bob", "bob_eng", "", True),
        (PEER, "Alice", "sample_peer", "", True),
        (GUEST, "测试访客", "visitor", "ceshifangke", False),
        ("wxid_test_social_pending", "Pending", "pending", "", False),
        ("wxid_test_social_expired", "Expired", "expired", "", False),
        ("wxid_test_social_other", "Test Contact", "other", "", False),
    ]:
        data.contacts[who] = Contact(
            id=who,
            name=name,
            kind="person",
            alias=alias,
            pinyin=pinyin,
            friend=friend,
            region="Demo Region" if who == ALICE else "",
            gender="unspecified" if who == ALICE else "",
            email="example@example.invalid" if who == ALICE else "",
            phone="demo-phone" if who == ALICE else "",
            starred=False,
            blocked=False,
            chat_only=False,
            hide_my_moments=False,
            hide_their_moments=False,
        )
    for kind in ("official", "service"):
        code = "demo_" + kind
        data.contacts[code] = Contact(id=code, kind=kind, name=f"Demo {kind}")
    for room, name, owner, members in [
        (
            TEAM,
            "Launch Squad",
            ALICE,
            [
                Member(id=actor, role="admin"),
                Member(id=ALICE, role="owner"),
                Member(id=BOB, role="member"),
                Member(id=GUEST, role="member", alias="Guest", pinyin="ceshifangke"),
            ],
        ),
        (
            OWNED,
            "Owner Sandbox",
            actor,
            [
                Member(id=actor, role="owner"),
                Member(id=ALICE, role="admin"),
                Member(id=GUEST, role="member", alias="Visitor"),
            ],
        ),
        (EMPTY, "Empty Group", None, []),
    ]:
        data.contacts[room] = Contact(id=room, name=name, kind="group")
        data.groups[room] = Group(
            id=room,
            name=name,
            owner=owner,
            members=members,
            announcement="Release planning" if room == TEAM else "Formatted fixture",
            rich=room == OWNED,
            approval=False,
            muted=False,
            save_to_contacts=False,
            show_names=True,
            qr_expires=now + 300 if room == TEAM else None,
        )
    data.tags["tag-work"] = Tag(id="tag-work", name="Work", members=[ALICE, BOB])
    data.tags["tag-empty"] = Tag(id="tag-empty", name="Unused", members=[])
    for kind, seconds in [("pending", 600), ("expired", -1)]:
        rid = "request-" + kind
        data.requests[rid] = Incoming(
            id=rid, subject="wxid_test_social_" + kind, expires=now + seconds, greeting="Hello from the demo"
        )

    def asset(name, kind, content, present=True):
        sha = hashlib.sha256(content).hexdigest()
        if present:
            with private_output(folder / sha, replace=False) as f:
                f.write(content)
        return Attachment(name=name, kind=kind, sha256=sha, size=len(content), variant="original")

    photo = asset("tile.png", "image", _make_demo_png(32, 32))
    video = asset("clip.mp4", "video", clip or _clip(b"synthetic-social"))
    missing = asset("missing.png", "image", _make_demo_png(8, 8), False)
    note_file = asset("checklist.txt", "file", b"offline attachment\n")
    data.assets.update({"photo": photo, "video": video, "file": note_file})
    for index in range(2, 10):
        data.assets[f"photo-{index}"] = asset(f"tile-{index}.png", "image", _make_demo_png(32 + index, 32))
    data.posts["8001"] = Post(
        id="8001",
        author=ALICE,
        created=now - 6000,
        text="Demo release planning",
        likes=[BOB],
        location="Sample cafe",
        media=[photo, missing],
        comments=[
            Comment(id="comment-one", author=BOB, text="Ready?"),
            Comment(id="comment-two", author=ALICE, text="Yes", parent="comment-one"),
        ],
    )
    data.posts["8002"] = Post(
        id="8002",
        author=actor,
        created=now - 4000,
        text="Video review",
        media=[video],
        likes=[],
        comments=[],
        audience="selected",
        recipients=[ALICE, BOB],
    )
    data.posts["8003"] = Post(id="8003", author=BOB, created=now - 1000, text="No interaction data")
    data.favorites["9001"] = Favorite(
        id="9001",
        kind="link",
        origin=ALICE,
        author=ALICE,
        title="Checklist",
        text="Release planning",
        updated=now - 7000,
        labels=["work"],
    )
    data.favorites["9003"] = Favorite(
        id="9003",
        kind="note",
        origin=actor,
        author=actor,
        title="Offline agenda",
        text="Keep the attachments",
        updated=now - 2000,
        labels=["work", "notes"],
        attachments=[note_file, photo, missing],
    )
    return Data.model_validate(data.model_dump())

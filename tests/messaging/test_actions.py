# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One synthetic action, one operation, one independently observable result."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing

import pytest
from pydantic import ValidationError

from wechat_mcp.companion.profile import ConnectionProblem, read_json, write_json
from wechat_mcp.db.shards import md5_table
from wechat_mcp.messaging.assets import MAX_BYTES
from wechat_mcp.messaging.model import Intent, Target
from wechat_mcp.messaging.sandbox import RECALL_WINDOW

ALICE = "wxid_alice"
BOB = "wxid_bob"
GROUP = "demo_team@chatroom"
ADDRESS = dict(instance="demo-alpha", generation=1)
ROOM = Target(session=ALICE, **ADDRESS)


def intent(action="text", key="action", session=ALICE, **fields):
    if action in ("text", "reply"):
        fields.setdefault("body", "synthetic body")
    return Intent(action=action, idempotency_key=key, session=session, **ADDRESS, **fields)


def apply(service, item):
    first = service.preview(item)
    assert first["state"] == "previewed" and first["attempts"] == 0
    result = service.simulate(item, first["confirmation"])
    assert result["operation_id"] == first["operation_id"] and result["attempts"] == 1
    assert result["receipt"]["fixture_verified"] and result["simulation"] and not result["external_dispatch"]
    assert result["state"] == ("staged" if item.draft_only else "simulated")
    assert result == service.get(item, item.idempotency_key, reconcile=True)
    assert result == service.simulate(item, first["confirmation"])
    return result


def box(name, content):
    return (8 + len(content)).to_bytes(4, "big") + name + content


def clip(track=b"vide"):
    # Fixed ISO BMFF container fixture, no decoder or real video required.
    handler = box(b"hdlr", b"\0" * 8 + track)
    return box(b"ftyp", b"isom\0\0\0\0") + box(b"moov", box(b"trak", box(b"mdia", handler))) + box(b"mdat", b"sample")


def change_source(profile, statement):
    with closing(sqlite3.connect(profile.snapshot() / "decrypted/message/message_0.db")) as db, db:
        db.execute(statement.replace("TABLE_NAME", md5_table(ALICE)))


def change_instance(profile, **fields):
    path = profile.root / "instances.json"
    doc = read_json(path)
    doc["instances"][0].update(fields)
    write_json(path, doc, replace=True)


@pytest.mark.parametrize(
    "kind,fields",
    [
        ("text", {"body": " "}),
        ("text", {"body": "x" * 4097}),
        ("text", {"mentions": [ALICE]}),
        ("reply", {}),
        ("reply", {"source_id": 1}),
        ("reply", {"source_id": "0"}),
        ("reply", {"source_id": "01"}),
        ("reply", {"source_id": "9223372036854775808"}),
        ("reply", {"source_id": True}),
        ("text", {"source_id": "501"}),
        ("image", {}),
        ("image", {"asset": "../../other.png"}),
        ("image", {"asset": "file.jpg", "body": "caption"}),
        ("file", {"asset": "one", "source_id": "1"}),
        ("sticker", {"asset": "one", "source_id": "1"}),
        ("mark_read", {"draft_only": True}),
        ("favorite", {"body": "extra", "source_id": "1"}),
        ("recall", {}),
        ("text", {"unrecognized": "data"}),
        ("text", {"session": GROUP, "mentions": [BOB, BOB]}),
        ("native", {}),
    ],
)
def test_invalid_request_shapes_are_rejected(kind, fields):
    with pytest.raises(ValidationError):
        intent(kind, **fields)


def test_stage_is_separate_from_completion_and_not_a_valid_source(sandbox):
    draft = intent(draft_only=True)
    first = apply(sandbox, draft)
    assert sandbox.state(ROOM)["items"][0]["draft"]
    with pytest.raises(ConnectionProblem, match="intent_conflict"):
        sandbox.preview(intent())
    with pytest.raises(ConnectionProblem, match="source_unavailable"):
        sandbox.preview(intent("reply", "refer", source_id=first["receipt"]["simulated_message_id"]))
    assert len(sandbox.state(ROOM)["items"]) == 1


@pytest.mark.parametrize(
    "kind,asset,source",
    [
        ("image", "sample.png", None),
        ("image", "sample.png", "5000"),
        ("video", "clip.mp4", None),
        ("video", "clip.mp4", "5000"),
        ("file", "note.txt", None),
        ("sticker", "example.png", None),
    ],
)
def test_media_and_reference_have_independent_identities(sandbox, kind, asset, source):
    if kind == "video":
        path = sandbox.workspace.root / "assets" / asset
        path.write_bytes(clip())
        path.chmod(0o600)
    request = intent(kind, asset=asset, source_id=source)
    preview = sandbox.preview(request)["preview"]
    assert preview["asset"]["name"] == asset and len(preview["asset"]["sha256"]) == 64
    result = apply(sandbox, request)
    item = sandbox.state(ROOM)["items"][0]
    assert item["kind"] == kind and item["asset"] == asset and item["parent_id"] == source
    assert item["id"] == result["receipt"]["simulated_message_id"]
    assert str(sandbox.workspace.root) not in json.dumps(result)


@pytest.mark.parametrize("change", ["replace", "same_inode", "deleted", "oversized", "permissions", "symlink", "link"])
def test_asset_rechecked_after_preview(sandbox, change):
    request = intent("file", asset="note.txt")
    preview = sandbox.preview(request)
    path = sandbox.workspace.root / "assets" / request.asset
    if change == "replace":
        data = path.read_bytes()
        path.rename(path.with_suffix(".old"))
        path.write_bytes(data)
        path.chmod(0o600)
    elif change == "same_inode":
        path.write_bytes(b"different text")
    elif change == "deleted":
        path.unlink()
    elif change == "oversized":
        with path.open("wb") as f:
            f.truncate(MAX_BYTES + 1)
    elif change == "permissions":
        path.chmod(0o644)
    elif change == "link":
        os.link(path, path.with_suffix(".other"))
    else:
        path.symlink_to(path.rename(path.with_suffix(".other")))
    result = sandbox.simulate(request, preview["confirmation"])
    assert result["state"] == "rejected" and not result["receipt"]["fixture_verified"]
    assert not sandbox.state(ROOM)["items"]


@pytest.mark.parametrize(
    "name,kind,payload",
    [
        ("bad.mp4", "video", clip(b"soun")),
        ("bad.mp4", "video", b"\x00\x00\x00\x20ftypbad"),
        ("bad.png", "image", b"not a picture"),
        ("bad.jpg", "image", b"\xff\xd8\xff\xd9"),
        ("bad.png", "image", clip()),
        ("empty", "file", b""),
    ],
)
def test_invalid_attachment_type(sandbox, name, kind, payload):
    path = sandbox.workspace.root / "assets" / name
    path.write_bytes(payload)
    path.chmod(0o600)
    with pytest.raises(ConnectionProblem):
        sandbox.preview(intent(kind, asset=name))


def test_sticker_never_substitutes_identical_bytes(sandbox):
    request = intent("sticker", asset="example.png")
    preview = sandbox.preview(request)
    path = sandbox.workspace.root / "stickers/example.png"
    path.rename(path.with_name("lookalike.png"))
    assert sandbox.simulate(request, preview["confirmation"])["state"] == "rejected"
    assert not sandbox.state(ROOM)["items"]


def test_mark_read_is_source_bound_and_never_changes_raw_snapshot(sandbox):
    second = Target(session=BOB, **ADDRESS)
    with closing(sqlite3.connect(sandbox.profile.snapshot() / "decrypted/session/session.db")) as db, db:
        db.execute("UPDATE SessionTable SET unread_count=2 WHERE username=?", (BOB,))
    assert sandbox.state(ROOM)["unread_count"] == 1 and sandbox.state(second)["unread_count"] == 2
    apply(sandbox, intent("mark_read"))
    assert sandbox.state(ROOM)["unread_count"] == 0 and sandbox.state(second)["unread_count"] == 2
    raw = {r["username"]: r["unread_count"] for r in sandbox.snapshot.call("sessions", None)["sessions"]}
    assert raw[ALICE] == 1 and raw[BOB] == 2
    request = intent("mark_read", "second")
    preview = sandbox.preview(request)
    with closing(sqlite3.connect(sandbox.profile.snapshot() / "decrypted/session/session.db")) as db, db:
        db.execute("UPDATE SessionTable SET unread_count=5,last_timestamp=last_timestamp+10 WHERE username=?", (ALICE,))
    assert sandbox.simulate(request, preview["confirmation"])["state"] == "rejected"
    assert sandbox.state(ROOM)["unread_count"] == 5


def test_recall_selected_outgoing_only_and_enforce_expiry(sandbox):
    with pytest.raises(ConnectionProblem, match="not_outgoing"):
        sandbox.preview(intent("recall", "incoming", source_id="5000"))
    with pytest.raises(ConnectionProblem, match="recall_window_closed"):
        sandbox.preview(intent("recall", "old", source_id="5004"))
    outgoing = [apply(sandbox, intent(key=str(i)))["receipt"]["simulated_message_id"] for i in (1, 2)]
    apply(sandbox, intent("recall", "chosen", source_id=outgoing[1]))
    view = sandbox.state(ROOM)
    assert view["recalls"] == [outgoing[1]]
    assert {m["id"]: m["recalled"] for m in view["items"]} == {outgoing[0]: False, outgoing[1]: True}
    with pytest.raises(ConnectionProblem, match="source_recalled"):
        sandbox.preview(intent("favorite", "gone", source_id=outgoing[1]))
    request = intent("recall", "late", source_id=outgoing[0])
    preview = sandbox.preview(request)
    with sandbox.workspace.open("fixture", write=True) as db:
        db.execute("UPDATE messages SET created=? WHERE message_id=?", (time.time() - RECALL_WINDOW - 1, outgoing[0]))
    assert sandbox.simulate(request, preview["confirmation"])["receipt"]["reason"] == "recall_window_closed"


def test_favorite_reports_missing_local_resources(sandbox):
    for path in sandbox.profile.snapshot().rglob("*.dat"):
        path.unlink()
    result = apply(sandbox, intent("favorite", source_id="5001"))
    assert result["receipt"]["missing_resources"] is True
    assert sandbox.state(ROOM)["favorites"] == [{"source_id": "5001", "missing_resources": True}]
    with pytest.raises(ConnectionProblem, match="already_favorited"):
        sandbox.preview(intent("favorite", "another", source_id="5001"))


@pytest.mark.parametrize("reply", [True, False])
def test_mention_exact_ids_refreshed_on_apply(sandbox, reply):
    contact = sandbox.profile.snapshot() / "decrypted/contact/contact.db"
    with closing(sqlite3.connect(contact)) as db, db:
        db.execute("UPDATE contact SET nick_name='Twin',remark='Twin' WHERE id IN (2,3)")
    item = intent("reply" if reply else "text", session=GROUP, source_id="5101" if reply else None, mentions=[BOB])
    members = sandbox.state(item)["members"]
    assert members[ALICE] == members[BOB] == "Twin"
    with pytest.raises(ConnectionProblem, match="member_unavailable"):
        sandbox.preview(intent("text", "label", session=GROUP, mentions=["Twin"]))
    apply(sandbox, item)
    assert sandbox.state(item)["items"][0]["mentions"] == [BOB]
    again = intent("text", "next", session=GROUP, mentions=[BOB])
    preview = sandbox.preview(again)
    with closing(sqlite3.connect(contact)) as db, db:
        db.execute("DELETE FROM chatroom_member WHERE member_id=3")
    assert sandbox.simulate(again, preview["confirmation"])["receipt"]["reason"] == "member_unavailable"
    assert len(sandbox.state(item)["items"]) == 1


@pytest.mark.parametrize(
    "change", ["generation", "disabled", "disconnected", "grant", "policy", "source", "ambiguous", "deleted"]
)
def test_bound_reference_never_falls_back_after_preview(sandbox, change):
    request = intent("reply", source_id="5000")
    preview = sandbox.preview(request)
    if change == "generation":
        change_instance(sandbox.profile, generation=2)
    elif change == "disabled":
        change_instance(sandbox.profile, enabled=False)
    elif change == "disconnected":
        change_instance(sandbox.profile, connected=False)
    elif change == "grant":
        sandbox.profile.update(grants=["read"])
    elif change == "policy":
        sandbox.profile.update(conversations=[ALICE])
    elif change == "source":
        change_source(sandbox.profile, 'UPDATE "TABLE_NAME" SET message_content="changed" WHERE server_id=5000')
    elif change == "ambiguous":
        change_source(sandbox.profile, 'INSERT INTO "TABLE_NAME" SELECT * FROM "TABLE_NAME" WHERE server_id=5000')
    elif change == "deleted":
        change_source(sandbox.profile, 'DELETE FROM "TABLE_NAME" WHERE server_id=5000')
    result = sandbox.simulate(request, preview["confirmation"])
    assert result["state"] == "rejected"
    with sandbox.workspace.open("fixture") as db:
        assert not db.execute("SELECT * FROM messages").fetchall()
    assert sandbox.get(ROOM, request.idempotency_key) == result


def test_retained_state_redacts_media_and_departed_mentions(sandbox):
    apply(sandbox, intent("image", asset="sample.png"))
    assert sandbox.state(ROOM)["items"][0]["asset"] == "sample.png"
    change_instance(sandbox.profile, grants=["read", "events"])
    assert sandbox.state(ROOM)["items"][0]["asset"] is None
    with pytest.raises(ConnectionProblem):
        sandbox.preview(intent("image", "without_media", asset="sample.png"))
    msg = intent("text", "mention", session=GROUP, mentions=[BOB])
    apply(sandbox, msg)
    with closing(sqlite3.connect(sandbox.profile.snapshot() / "decrypted/contact/contact.db")) as db, db:
        db.execute("DELETE FROM chatroom_member WHERE member_id=3")
    state = sandbox.state(msg)
    assert state["items"][0]["mentions"] == [] and BOB not in state["members"]


def test_event_advance_refuses_stale_read_marker(sandbox):
    item = intent("mark_read")
    first = sandbox.preview(item)
    path = sandbox.profile.root / "instances.json"
    doc = read_json(path)
    room = next(entry for entry in doc["instances"][0]["conversations"] if entry["id"] == ALICE)
    room["head"] += 1
    room["events"].append({"seq": room["head"], "kind": "messages_changed"})
    write_json(path, doc, replace=True)
    assert sandbox.simulate(item, first["confirmation"])["state"] == "rejected"
    assert sandbox.state(ROOM)["unread_count"] == 1

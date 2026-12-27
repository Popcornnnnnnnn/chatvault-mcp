# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import base64
import hashlib
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from html import escape
from pathlib import Path

import pytest

from chatvault_mcp.companion.profile import ConnectionProblem, Profile, initialize_registered
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.demo import _build_demo_config, _make_demo_png
from chatvault_mcp.media_jobs.demo import _clip, _two_frames
from chatvault_mcp.media_jobs.model import Reference
from chatvault_mcp.media_jobs.service import Jobs
from chatvault_mcp.media_jobs.store import initialize
from chatvault_mcp.messaging.workspace import synthetic_actor
from tests.companion.test_connections import publish, rows
from tests.media_jobs.conftest import connect
from tests.media_jobs.test_exports import collect, start
from tests.media_jobs.test_stdio import cli, entry, invoke
from tests.messaging.test_action_stdio import client

GIF = _two_frames()
FILE = b"local offline checklist\n"


def md5(data):
    return hashlib.md5(data).hexdigest()


def shared_note(text="Agenda", *, direct=False):
    def block(kind, name, data):
        return (
            f'<dataitem datatype="{kind}"><datatitle>{name}</datatitle>'
            f"<fullmd5>{md5(data)}</fullmd5><fullsize>{len(data)}</fullsize>"
            "<cdn_dataurl>private-locator</cdn_dataurl></dataitem>"
        )

    body = (
        '<recordinfo><datalist count="6">'
        f'<dataitem datatype="1"><datadesc>{text}</datadesc></dataitem>'
        + block(8, "Checklist.txt", FILE)
        + block(8, "Checklist.txt", b"!" * len(FILE))
        + block(2, "animation.gif", GIF)
        + block(5, "Link", b"no")
        + block(4, "clip.mp4", _clip(b"local"))
        + "</datalist></recordinfo>"
    )
    return (
        "<msg><appmsg><type>24</type><title>Review</title><recorditem>"
        + (body if direct else escape(body))
        + "</recorditem></appmsg></msg>"
    )


def seed(snapshot, base, room):
    db = snapshot / "decrypted"
    with closing(sqlite3.connect(db / "hardlink/hardlink.db")) as conn, conn:
        month = conn.execute("SELECT username FROM dir2id WHERE rowid=2").fetchone()[0]
        folder = base / "msg/attach" / hashlib.md5(room.encode()).hexdigest() / month / "Img"
        folder.mkdir(parents=True, exist_ok=True)
        for data in (GIF, GIF[:-1]):
            name = md5(data) + ".dat"
            (folder / name).write_bytes(data)
            conn.execute("INSERT INTO image_hardlink_info_v4 VALUES(?,?,?,1,2,2)", (md5(data), name, len(data)))
    with closing(sqlite3.connect(db / "message/message_0.db")) as conn, conn:
        messages = [(49, shared_note()), (49, shared_note(direct=True))]
        for data in (GIF, b"missing", GIF, GIF[:-1], *([GIF] * 6)):
            messages.append((47, f'<msg><emoji md5="{md5(data)}" len="{len(data)}" cdnurl="private-locator"/></msg>'))
        conn.executemany(
            f'INSERT INTO "{md5_table(room)}" VALUES(?,?,?,?,1,1800000000,2,"",?,NULL,0,0)',
            [(100 + n, 8000 + n, kind, n, body) for n, (kind, body) in enumerate(messages)],
        )
    return folder / (md5(GIF) + ".dat")


@pytest.fixture
def registered(jobs, profile, tmp_path, target, binary):
    selected = profile.policy()
    owner = initialize_registered(tmp_path / "registered", synthetic_actor(profile), selected.build)
    owner.update(enabled=True, grants=selected.grants, conversations=selected.conversations)
    publish(owner, *rows(profile))
    snapshot = owner.root / "snapshot"
    shutil.copytree(profile.snapshot() / "decrypted", snapshot / "decrypted")
    shutil.copytree(_build_demo_config(profile.snapshot()).wechat_base_dir / "msg", snapshot / "media/msg")
    path = seed(snapshot, snapshot / "media", target.session)
    initialize(owner)
    with connect(owner, binary) as source:
        yield Jobs(source), snapshot, path


def test_registered_note_document_and_exact_items(registered, target):
    jobs, snapshot, _ = registered
    info = jobs.inspect(target, Reference(source_id="8000"))
    assert not jobs.synthetic and info["source"] == "local_snapshot" and info["body"] == "Agenda"
    assert jobs.inspect(target, Reference(source_id="8001"))["items"] == info["items"]
    assert [i["block_index"] for i in info["items"]] == [1, 2, 3, 4, 5]
    assert "private-locator" not in str(info) and md5(FILE) not in str(info)
    ref = Reference(source_id="8000", revision=info["revision"])
    for field in ({"name": "Checklist.txt"}, {"size": len(FILE)}):
        with pytest.raises(ConnectionProblem, match="ambiguous_item"):
            jobs.inspect(target, ref.model_copy(update={"index": 0, **field}))
    job = start(jobs, target, "note", reference=ref)
    result = jobs.run(job, 10)
    assert result["state"] == "partial"
    assert json.loads(collect(jobs, job, "note.json")) == info
    assert collect(jobs, job, "item-0000.bin") == FILE
    assert collect(jobs, job, "item-0002.gif") == GIF
    assert collect(jobs, job, "item-0004.mp4") == _clip(b"local")
    assert [(i["index"], i["error"]) for i in result["items"] if "error" in i] == [
        (1, "asset_missing"),
        (3, "unsupported_item"),
    ]
    single = start(jobs, target, "note", key="single", reference=ref.model_copy(update={"index": 2}))
    assert jobs.run(single)["state"] == "completed"
    assert collect(jobs, single, "item-0002.gif") == GIF
    pending = start(jobs, target, "note", key="pending", reference=ref)
    assert jobs.run(pending)["processed"] == 1
    with closing(sqlite3.connect(snapshot / "decrypted/message/message_0.db")) as conn, conn:
        conn.execute(
            f'UPDATE "{md5_table(target.session)}" SET message_content=? WHERE server_id=8000',
            (shared_note("Changed"),),
        )
    result = jobs.run(pending)
    assert result["reason"] == "stale_note" and not result["published_bytes"] and not result["items"]


def test_registered_stickers_page_preview_resume_and_exact_bytes(registered, target):
    jobs, _, path = registered
    with pytest.raises(ConnectionProblem, match="synthetic_profile_required"):
        jobs.stickers(target)
    page = jobs.stickers(target, 2, 1, inventory="chat")
    assert page["total"] == 10 and page["has_more"]
    assert page["stickers"] == [{"id": "8004", "size": len(GIF), "cache_candidate": True, "same_reference_as": "8002"}]
    preview = jobs.preview(target, "8002", inventory="chat")
    assert preview["frames"] == 2 and base64.b64decode(preview["base64"]) == GIF
    job = start(jobs, target, "chat_stickers", stickers="all")
    assert jobs.run(job)["processed"] == 8
    result = jobs.run(job)
    assert result["state"] == "partial" and result["processed"] == 10
    assert [(i["sticker_id"], i["error"]) for i in result["items"] if "error" in i] == [
        ("8003", "asset_missing"),
        ("8005", "invalid_gif"),
    ]
    assert collect(jobs, job, "sticker-00009.gif") == GIF
    job = start(jobs, target, "chat_stickers", key="selected", stickers=["8004", "8000", "8002"])
    assert [i["sticker_id"] for i in jobs.run(job)["items"]] == ["8004", "8000", "8002"]
    path.write_bytes(b"!" * len(GIF))
    with pytest.raises(ConnectionProblem, match="unverified_asset"):
        jobs.preview(target, "8002", inventory="chat")
    path.unlink()
    path.symlink_to(path.parent / (md5(GIF[:-1]) + ".dat"))
    with pytest.raises(ConnectionProblem, match="asset_missing"):
        jobs.preview(target, "8002", inventory="chat")


def test_preview_limit_and_sticker_scope(registered, target):
    jobs, snapshot, path = registered
    data = _make_demo_png(300, 300)
    name = md5(data) + ".dat"
    (path.parent / name).write_bytes(data)
    with closing(sqlite3.connect(snapshot / "decrypted/hardlink/hardlink.db")) as db, db:
        db.execute("INSERT INTO image_hardlink_info_v4 VALUES(?,?,?,1,2,2)", (md5(data), name, len(data)))
    with closing(sqlite3.connect(snapshot / "decrypted/message/message_0.db")) as db, db:
        db.execute(
            f'UPDATE "{md5_table(target.session)}" SET message_content=? WHERE server_id=8002',
            (f'<msg><emoji md5="{md5(data)}"/></msg>',),
        )
    with pytest.raises(ConnectionProblem, match="preview_too_large"):
        jobs.preview(target, "8002", inventory="chat")
    job = start(jobs, target, "chat_stickers", stickers=["8002"])
    result = jobs.run(job)
    assert result["state"] == "completed" and result["items"][0]["format"] == "png"
    assert jobs.store.file(job, "sticker-00000.png").data == data
    # An index pointing at another room must not supply even identical bytes.
    folder = path.parents[2]
    folder.rename(folder.with_name("another-room"))
    with closing(sqlite3.connect(snapshot / "decrypted/hardlink/hardlink.db")) as db, db:
        db.execute("UPDATE dir2id SET username='another-room' WHERE rowid=1")
    with pytest.raises(ConnectionProblem, match="asset_missing"):
        jobs.preview(target, "8004", inventory="chat")


def test_hidden_block_and_ambiguous_note_cannot_export(registered, target, monkeypatch):
    jobs, snapshot, _ = registered
    message = shared_note(direct=True)
    duplicate = message.replace("<fullsize>", "<fullsize>1</fullsize><fullsize>", 1)
    hidden = shared_note("hidden").replace(
        "&lt;datadesc&gt;", escape("<dataitemsource><fromusr>blocked</fromusr></dataitemsource><datadesc>"), 1
    )
    with closing(sqlite3.connect(snapshot / "decrypted/message/message_0.db")) as db, db:
        db.executemany(
            f'UPDATE "{md5_table(target.session)}" SET message_content=? WHERE server_id=?',
            [(duplicate, 8000), (hidden, 8001)],
        )
    with pytest.raises(ConnectionProblem, match="ambiguous_item"):
        jobs.inspect(target, Reference(source_id="8000"))
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "blocked")
    with pytest.raises(ConnectionProblem, match="note_unavailable"):
        start(jobs, target, "note", reference=Reference(source_id="8001", revision=1))


def test_excluded_senders_cannot_enter_inventory_or_note_exports(jobs, profile, target, monkeypatch):
    team = target.model_copy(update={"session": "demo_team@chatroom"})
    seed(profile.snapshot(), _build_demo_config(profile.snapshot()).wechat_base_dir, team.session)
    assert jobs.stickers(team, inventory="chat")["total"] == 10
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", target.session)
    assert jobs.stickers(team, inventory="chat")["total"] == 0
    with pytest.raises(ConnectionProblem, match="source_unavailable"):
        jobs.inspect(team, Reference(source_id="8000"))
    with pytest.raises(ConnectionProblem, match="source_unavailable"):
        jobs.preview(team, "8002", inventory="chat")
    job = start(jobs, team, "chat_stickers", stickers=["8002"])
    result = jobs.run(job)
    assert result["state"] == "failed" and not result["published_bytes"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Subprocess CLI requires the macOS Companion")
async def test_chat_inventory_and_shared_note_over_cli_and_stdio(tmp_path, binary, target):
    root = tmp_path / "alpha"
    params = entry(root, binary)
    snapshot = Profile(root).snapshot()
    seed(snapshot, _build_demo_config(snapshot).wechat_base_dir, target.session)
    args = ["companion", "media-job", "--profile", root, "--companion", binary]
    request = {"target": target.model_dump(), "inventory": "chat"}
    inventory = cli(*args, "stickers", payload=request)
    assert inventory["total"] == 10
    async with client(params) as sdk:
        assert (await invoke(sdk, "stickers", **request))["stickers"] == inventory["stickers"]
        assert (await invoke(sdk, "sticker_preview", **request, sticker_id="8002"))["frames"] == 2
        info = await invoke(sdk, "info", target=target.model_dump(), reference={"source_id": "8000"})
        assert info["kind"] == "note"
        job = await invoke(
            sdk,
            "job_start",
            request={
                "target": target.model_dump(),
                "method": "note",
                "idempotency_key": "one",
                "reference": {"source_id": "8000", "revision": info["revision"], "index": 0},
            },
        )
    assert cli(*args, "run", payload={"job_id": job["job_id"]})["state"] == "completed"
    result = cli(*args, "save", payload={"job_id": job["job_id"]})
    assert (Path(result["directory"]) / "item-0000.bin").read_bytes() == FILE

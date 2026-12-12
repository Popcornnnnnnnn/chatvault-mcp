# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import base64
import hashlib
import io
import json
import sqlite3
import wave
from contextlib import closing
from pathlib import Path

import pytest

from tests.media_jobs.conftest import connect
from tests.media_jobs.test_sources import add_rows
from wechat_mcp.companion.profile import ConnectionProblem, write_json
from wechat_mcp.db import media_crypto
from wechat_mcp.db.shards import md5_table
from wechat_mcp.demo import _make_demo_png
from wechat_mcp.media_jobs.catalog import Catalog
from wechat_mcp.media_jobs.demo import _clip, _two_frames
from wechat_mcp.media_jobs.gif import frames
from wechat_mcp.media_jobs.model import Reference, Request
from wechat_mcp.media_jobs.service import Jobs


def start(jobs, target, method, *, key=None, sid=None, **kwargs):
    if sid:
        kwargs["reference"] = Reference(source_id=sid)
    req = Request(target=target, method=method, idempotency_key=key or method, **kwargs)
    return jobs.start(req)["job_id"]


def collect(jobs, job_id, name):
    data = bytearray()
    while True:
        result = jobs.read(job_id, name, len(data), limit=1024)
        data += base64.b64decode(result["base64"], validate=True)
        if result["next_offset"] is None:
            break
        assert result["next_offset"] == len(data)
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["size"] == len(data)
    return bytes(data)


@pytest.mark.parametrize("fmt", ["txt", "jsonl", "md"])
def test_three_transcript_formats_order_missing_policy_and_atomic_save(jobs, target, profile, tmp_path, fmt):
    table = md5_table(target.session)
    with closing(sqlite3.connect(profile.snapshot() / "decrypted/message/message_0.db")) as db, db:
        db.execute(
            f'UPDATE "{table}" SET message_content=? WHERE server_id=5000',
            ("line1\n# fake heading\twxid_private_user\n/Users/test_user/report",),
        )
    job_id = start(jobs, target, "chat", include_media=True, format=fmt)
    result = jobs.run(job_id)
    assert result["state"] == "running" and result["processed"] == 8
    assert result["items"] == [] and result["published_bytes"] == 0
    with pytest.raises(ConnectionProblem, match="not_published"):
        jobs.save(job_id)
    result = jobs.run(job_id)
    assert result["state"] == "partial" and result["processed"] == result["total"] == 12
    assert {x["source_id"] for x in result["items"] if x.get("error") == "asset_missing"} >= {"5303", "5304"}
    raw = collect(jobs, job_id, "chat." + fmt)
    text = raw.decode()
    assert "wxid_private_user" not in text and "/Users/test_user" not in text
    assert "line1" in text and "asset_missing" in text and "media-00000005.bin" in text
    if fmt == "jsonl":
        lines = list(map(json.loads, text.splitlines()))
        ids = [line["source_id"] for line in lines]
        assert lines[6]["media"]["variant"] == "standard"
        assert lines[7]["media"] == {"error": "asset_missing"}
        assert "\n# fake heading\t" in lines[0]["text"]
    elif fmt == "txt":
        ids = [line.split("\t")[1] for line in text.splitlines()]
        assert all(len(line.split("\t")) == 6 for line in text.splitlines())
        assert r"\n# fake heading\t" in text
    else:
        ids = [line.split(" · ")[1] for line in text.splitlines() if line.startswith("## ")]
        assert "\n# fake heading" not in text
        assert "[Attachment](media-00000005.bin)" in text
    assert ids == ["5000", "5001", "5002", "5004", "5300", "5301", "5302", "5303", "5304", "5305", "5310", "5311"]
    save = jobs.save(job_id)
    directory = Path(save["directory"])
    assert directory.parent == jobs.store.root and directory.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in directory.iterdir())
    assert (directory / ("chat." + fmt)).read_bytes() == raw
    assert (directory / "media-00000005.bin").read_bytes() == b"local offline checklist\n"
    with pytest.raises(ConnectionProblem, match="destination_exists"):
        jobs.save(job_id)


def test_restart_resume_then_cancel_another_export(jobs, target, profile, binary):
    add_rows(profile, 302)
    first = start(jobs, target, "chat")
    assert jobs.run(first)["processed"] == 128
    with connect(profile, binary) as sources:
        new = Jobs(sources)
        assert new.get(first)["processed"] == 128
        assert new.run(first, 8)["state"] == "completed"
        lines = collect(new, first, "chat.jsonl").splitlines()
        assert len(lines) == 314
        assert [json.loads(line)["source_id"] for line in lines[12:]] == list(map(str, range(8000, 8302)))
        second = start(new, target, "chat", key="cancel", format="txt")
        assert new.run(second)["state"] == "running"
    assert jobs.cancel(second)["state"] == "cancelled"
    with connect(profile, binary) as sources:
        reopened = Jobs(sources)
        assert reopened.get(second)["items"] == []
        assert reopened.run(second, 10)["state"] == "cancelled"
        with pytest.raises(ConnectionProblem, match="artifact_unavailable"):
            reopened.read(second, "chat.txt")
        assert not (jobs.store.root / second).exists()


@pytest.mark.parametrize(
    "sid,variant,expected",
    [
        ("5300", "default", b"local offline checklist\n"),
        ("5301", "default", _clip(b"local")),
        ("5302", "preview", _make_demo_png(8, 8)),
        ("5302", "thumbnail", _make_demo_png(8, 8)),
        ("5302", "normal", _make_demo_png(16, 16)),
    ],
)
def test_cached_bytes_digest_and_actual_variant(jobs, target, sid, variant, expected):
    job = start(jobs, target, "media", sid=sid, variant=variant)
    receipt = jobs.run(job)
    assert receipt["state"] == "completed"
    output = receipt["items"][0]
    assert output["size"] == len(expected) and output["source"] == "local_cache"
    assert output["sha256"] == hashlib.sha256(expected).hexdigest() and not output["original_verified"]
    assert collect(jobs, job, output["name"]) == expected
    if sid == "5302":
        with pytest.raises(ConnectionProblem, match="asset_missing"):
            start(jobs, target, "media", sid=sid, variant="original", key="full")


def test_voice_transcript_provenance_wav_and_decoder_absence(jobs, target, monkeypatch):
    for sid, expected in [("5002", "client"), ("5310", "local"), ("5311", "absent")]:
        res = jobs.inspect(target, Reference(source_id=sid))["transcript"]
        assert res["origin"] == expected and bool(res["text"]) == (expected != "absent")
    if media_crypto.pilk is not None:
        job = start(jobs, target, "wav", sid="5002")
        out = jobs.run(job)
        assert out["state"] == "completed"
        assert out["items"][0]["duration_ms"] == 200.0
        with wave.open(io.BytesIO(collect(jobs, job, "voice.wav"))) as wav:
            assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth(), wav.getnframes()) == (16000, 1, 2, 3200)
    monkeypatch.setattr(media_crypto, "pilk", None)
    job = start(jobs, target, "wav", sid="5002", key="missing")
    result = jobs.run(job)
    assert result["state"] == "failed" and result["reason"] == "codec_unavailable" and not result["items"]


def test_large_inventory_paging_duplicates_missing_and_animated_export(jobs, profile, target):
    root = jobs.store.root
    catalog = Catalog.read(profile, root)
    catalog.stickers.extend(catalog.stickers[0].model_copy(update={"id": f"more-{n}"}) for n in range(1500))
    write_json(root / "catalog.json", catalog.model_dump(), replace=True)
    page = jobs.stickers(target, offset=1499, limit=20)
    assert page["total"] == 1504 and not page["has_more"] and len(page["stickers"]) == 5
    assert all(row["duplicate_of"] == "tile" for row in page["stickers"])
    first = jobs.stickers(target, limit=4)
    assert first["has_more"] and not first["stickers"][3]["present"]
    preview = jobs.preview(target, "blink")
    assert base64.b64decode(preview["base64"]) == _two_frames()
    assert preview["animated"] and preview["frames"] == 2


@pytest.mark.parametrize(
    "choice,expected",
    [(["blink"], ["blink"]), (["copy", "tile"], ["copy", "tile"]), ("all", ["tile", "blink", "copy", "absent"])],
)
def test_sticker_batch_selection_and_per_item_failures(jobs, target, choice, expected):
    job = start(jobs, target, "stickers", stickers=choice)
    result = jobs.run(job)
    assert result["state"] == ("partial" if choice == "all" else "completed")
    assert [item["sticker_id"] for item in result["items"]] == expected
    for item in result["items"]:
        if item["sticker_id"] == "absent":
            assert item["error"] == "asset_missing" and not item["available"]
        elif item["sticker_id"] == "blink":
            assert item["animated"] and item["frames"] == 2
            assert collect(jobs, job, item["name"]) == _two_frames()
        else:
            assert collect(jobs, job, item["name"]) == _make_demo_png(12, 12)
    assert len(jobs.get(job, limit=1)["items"]) == 1
    assert jobs.get(job, limit=1)["has_more"] == (len(expected) > 1)


@pytest.mark.parametrize(
    "data", [_two_frames()[:-1], _two_frames()[:-4] + b"\xff\xff\0;", _two_frames() + b"junk", b"GIF89a"]
)
def test_truncated_or_undecodable_gif_never_reports_frames(data):
    with pytest.raises(ConnectionProblem, match="invalid_gif"):
        frames(data)


def test_note_document_exact_revision_and_slot(jobs, target, profile):
    ref = Reference(source_id="5305", revision=1)
    info = jobs.inspect(target, ref)
    assert info["body"] == "Offline agenda"
    assert [row["index"] for row in info["items"]] == [0, 1, 2, 3]
    for args, code in [
        ({"name": "draft.txt"}, "ambiguous_item"),
        ({"size": 8}, "ambiguous_item"),
        ({"name": "elsewhere.txt"}, "item_mismatch"),
        ({"size": 100}, "item_mismatch"),
        ({"revision": 2}, "stale_note"),
        ({"index": 9}, "invalid_item"),
    ]:
        with pytest.raises(ConnectionProblem, match=code):
            jobs.inspect(target, ref.model_copy(update={"index": 0, **args}))
    job = start(jobs, target, "note", reference=ref)
    result = jobs.run(job, 5)
    assert result["state"] == "partial" and result["processed"] == 5
    assert json.loads(collect(jobs, job, "note.json")) == info
    assert collect(jobs, job, "item-0000.bin") == b"draft v1"
    assert collect(jobs, job, "item-0003.bin") == b"draft v2"
    assert [r["index"] for r in result["items"] if r.get("error")] == [1, 2]
    single = start(jobs, target, "note", key="single", reference=ref.model_copy(update={"index": 3}))
    assert jobs.run(single)["state"] == "completed"
    assert collect(jobs, single, "item-0003.bin") == b"draft v2"
    stale = start(jobs, target, "note", key="changed", reference=ref)
    assert jobs.run(stale)["state"] == "running"
    root = jobs.store.root
    catalog = Catalog.read(profile, root).model_dump()
    catalog["notes"][0]["revision"] += 1
    write_json(root / "catalog.json", catalog, replace=True)
    status = jobs.run(stale)
    assert status["state"] == "failed" and status["reason"] == "stale_note" and not status["items"]

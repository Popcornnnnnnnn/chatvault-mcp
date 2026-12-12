# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from wechat_mcp.db.media import MediaManager
from wechat_mcp.db.media_crypto import MediaDecodeError
from wechat_mcp.demo import _make_demo_png


def test_image_variants_never_promote_an_available_fallback(tmp_path):
    samples = {_name: _make_demo_png(size, size) for _name, size in [("_t", 8), ("", 16), ("_h", 32)]}
    md5 = "b" * 32
    session = "alpha"
    content = f'<msg><img md5="{md5}" hdlength="{len(samples["_h"])}" length="{len(samples[""])}" /></msg>'
    msg = {"type": 3, "content": content, "create_time": 1700000000}
    reader = SimpleNamespace(get_message_by_server_id=lambda *_: msg)
    mgr = MediaManager(reader, wechat_base_dir=tmp_path, media_export_dir=tmp_path / "output")
    folder = tmp_path / "msg/attach" / hashlib.md5(session.encode()).hexdigest() / "2023-11/Img"
    folder.mkdir(parents=True)
    for suffix in ("_t", ""):
        (folder / f"{md5}{suffix}.dat").write_bytes(samples[suffix])
    with pytest.raises(FileNotFoundError):
        mgr.export_media("original", session, "1")
    for request, variant in [
        ("normal", "standard"),
        ("thumbnail", "thumb"),
        ("preview", "thumb"),
        ("default", "standard"),
    ]:
        result = mgr.export_media(request, session, "1")
        assert result["variant"] == variant and not result["original_verified"]
    hd = folder / f"{md5}_h.dat"
    hd.write_bytes(samples["_t"])
    with pytest.raises(MediaDecodeError):
        mgr.export_media("original", session, "1")
    hd.write_bytes(samples["_h"])
    result = mgr.export_media("original", session, "1")
    assert result["variant"] == "hd" and not result["original_verified"]
    assert Path(result["exported_path"]).read_bytes() == samples["_h"]
    assert result["sha256"] == hashlib.sha256(samples["_h"]).hexdigest()
    assert mgr.media_status(session, "1")["primary_variant"] == "hd"


def test_voice_read_stays_in_the_selected_conversation(tmp_path):
    db_path = tmp_path / "message/media_0.db"
    db_path.parent.mkdir()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript("""
        CREATE TABLE Name2Id(user_name TEXT);
        INSERT INTO Name2Id VALUES ('other'), ('alpha');
        CREATE TABLE VoiceInfo(chat_name_id,create_time,local_id,svr_id,voice_data,data_index);
        INSERT INTO VoiceInfo VALUES (1,7,12,91,x'1111','0'), (2,7,12,92,x'2222','0'),(2,7,12,91,x'3333','0');
        """)
    reader = SimpleNamespace(
        db_dir=tmp_path,
        get_message_by_server_id=lambda *_: {
            "type": 34,
            "server_id": 91,
            "local_id": 12,
            "create_time": 7,
        },
    )
    mgr = MediaManager(reader, media_export_dir=tmp_path / "output")
    result = mgr.export_media("default", "alpha", "91")
    assert Path(result["exported_path"]).read_bytes() == b"33"


@pytest.mark.parametrize("voice_id", [0, 91])
def test_legacy_unbound_voice_rows_never_fall_back_to_other_chats(tmp_path, voice_id):
    db_path = tmp_path / "message/media_0.db"
    db_path.parent.mkdir()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE VoiceInfo(chat_name_id,create_time,local_id,svr_id,voice_data,data_index)")
        db.execute("INSERT INTO VoiceInfo VALUES(88,7,12,?,x'1111','0')", (voice_id,))
    reader = SimpleNamespace(
        db_dir=tmp_path,
        get_message_by_server_id=lambda *_: {
            "type": 34,
            "server_id": 91,
            "local_id": 12,
            "create_time": 7,
        },
    )
    manager = MediaManager(reader, media_export_dir=tmp_path / "out")
    assert not manager.media_status("alpha", "91")["media_bytes_available"]
    with pytest.raises(FileNotFoundError):
        manager.export_media("default", "alpha", "91")
    assert not (tmp_path / "out").exists()

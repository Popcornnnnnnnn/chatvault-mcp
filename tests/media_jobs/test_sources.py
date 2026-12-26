# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import sqlite3
from contextlib import closing

import pytest

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.media_jobs.model import Login

LOGIN = Login(instance="demo-alpha", generation=1)


def add_rows(profile, count=1):
    table = md5_table("wxid_alice")
    path = profile.snapshot() / "decrypted/message/message_0.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            f'INSERT INTO "{table}" VALUES(?,?,49,99,1,1800000000,2,"",?,NULL,0,0)',
            (
                (i + 50, i + 8000, f"<msg><appmsg><type>6</type><title>checklist-{i}.txt</title></appmsg></msg>")
                for i in range(count)
            ),
        )


def test_global_search_scopes_sources_before_paging(sources, profile, monkeypatch):
    add_rows(profile)
    hits = sources.search(LOGIN, "checklist")["results"]
    assert {h["source"] for h in hits} == {"chat", "file", "favorite"}
    assert hits[0]["source_id"] == "8000"
    assert next(h["favorite_id"] for h in hits if h["source"] == "favorite") == "9001"
    assert sources.search(LOGIN, "checklist", 1, 1)["results"] == hits[1:2]
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "wxid_alice")
    assert sources.search(LOGIN, "checklist")["results"] == []
    monkeypatch.delenv("WECHAT_EXCLUDED_CONTACTS")
    profile.update(conversations=["wxid_bob"])
    assert sources.search(LOGIN, "checklist") == {"results": [], "count": 0, "has_more": False, "offset": 0}
    with pytest.raises(ConnectionProblem, match="stale_login"):
        sources.search(Login(instance="demo-alpha", generation=2), "ok")


def test_exact_and_filter_changed_while_reading(sources, profile, target):
    with pytest.raises(ConnectionProblem, match="policy_changed"):
        with sources.open(target) as v:
            assert v.exact(target.session, "5002")["type"] == 34
            profile.update(grants=["read"])
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        with sources.open(target):
            pytest.fail("Revoked grant")


def test_tied_time_pages_have_no_gaps(sources, profile, target):
    add_rows(profile, 307)
    with sources.open(target) as v:
        page = []
        cursor = None
        while True:
            rows, cursor = v.page(target.session, cursor, 50)
            page.extend(msg["server_id"] for msg in rows)
            if not cursor:
                break
        assert page == [5000, 5001, 5002, 5004, *range(8000, 8307)]
        assert v.count(target.session) == len(page)


def test_export_cursor_keeps_sparse_overflow_shards_and_rejects_unordered_ties(tmp_path):
    from tests.messaging.test_history import CHAT, STAMP, TABLE, shard
    from chatvault_mcp.db.reader import HistoryReader

    for n in range(15):
        shard(tmp_path, n * 3 + 2, [(1, 9014 - n, 1, 1, 1, STAMP, "same time")])
    with HistoryReader(tmp_path) as reader:
        assert reader.shards.get_overflow_tables()[TABLE]
        result = []
        cursor = None
        while True:
            page, cursor = reader.export_page(CHAT, cursor, 3)
            result.extend(row["server_id"] for row in page)
            if not cursor:
                break
        assert result == list(range(9000, 9015))

    duplicate = (1, 1, 1, 1, 1, STAMP - 1, "tied")
    shard(tmp_path, 80, [duplicate, duplicate])
    with HistoryReader(tmp_path) as reader:
        with pytest.raises(sqlite3.DatabaseError, match="Ambiguous export position"):
            reader.export_page(CHAT, None, 1)


def test_mixed_optional_columns_and_null_sort_values_maintain_cursor_order(tmp_path):
    from tests.messaging.test_history import CHAT, STAMP, TABLE, shard
    from chatvault_mcp.db.reader import HistoryReader

    for index in (1, 2):
        shard(tmp_path, index, [(index, 100 + index, 1, None, 1, STAMP, f"text-{index}")])
    with closing(sqlite3.connect(tmp_path / "message/message_2.db")) as db, db:
        db.execute(f'ALTER TABLE "{TABLE}" ADD COLUMN WCDB_CT_source INTEGER')
    with HistoryReader(tmp_path) as reader:
        first, cursor = reader.export_page(CHAT, None, 1)
        second, end = reader.export_page(CHAT, cursor, 1)
        assert end is None and first[0]["content"] == "text-1" and second[0]["content"] == "text-2"
        assert reader.count_messages(CHAT) == 2
        assert reader.get_message_by_server_id(CHAT, "102")["content"] == "text-2"


def test_v090_source_fingerprints_survive_display_normalization(tmp_path):
    import json
    import zlib
    from types import SimpleNamespace

    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.db.reader import binding_message
    from chatvault_mcp.mcp.server import create_mcp_server
    from chatvault_mcp.mcp.spotlighting import apply_spotlighting
    from chatvault_mcp.media_jobs.catalog import Blob, Offer, fingerprint
    from chatvault_mcp.reports.obsidian_sync import _message_canonical_id
    from chatvault_mcp.media_jobs.source import View
    from chatvault_mcp.privacy import PrivacyPolicy
    from tests.messaging.test_history import CHAT, STAMP, TABLE, shard

    # Frozen using v0.9.0 HistoryReader and catalog.fingerprint, before display normalization.
    video_key = "5753c10f62aa44e5974994367482cc58bf8ef5123f5e856d4b7cc5343cd27495"
    voice_key = "77400f9acc2e50ca61c41916799dff3ad14fc9e8c6f0168f08212364108018bb"
    video = '<msg><videomsg fromusername="fixture-second"/></msg>\0\0'
    voice = "<msg><voicemsg/></msg>\0"
    shard(tmp_path, 0, [(1, 701, 43, 1, 1, STAMP, video), (2, 702, 34, 2, 2, STAMP, voice)])
    path = tmp_path / "message/message_0.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE Name2Id SET user_name='' WHERE rowid=1")
        db.execute(f'UPDATE "{TABLE}" SET compress_content=?,message_content=NULL WHERE local_id=2',
                   (zlib.compress(voice.encode()),))
    (tmp_path / "binding.json").write_text("{}")
    routes = {CHAT: SimpleNamespace(stream="chat", instance=SimpleNamespace(grants=[]))}
    offer = Offer(session=CHAT, source_id="701", fingerprint=video_key,
                  asset=Blob(name="example.mp4", size=10, kind="video", sha256="a" * 64))
    with HistoryReader(tmp_path) as reader:
        view = View(reader, PrivacyPolicy(), None, routes)
        row = view.exact(CHAT, "701")
        assert row["sender_wxid"] == "fixture-second" and row["content"] == video.rstrip("\0")
        assert "\\u0000" not in json.dumps(row)
        offer.check(row)
        server = create_mcp_server(reader=reader)
        for name, args, legacy, watermark in [
            ("context", dict(server_id=701, before=0, after=0), video, "h:59ad90f59042ac39"),
            ("messages", dict(latest=True, limit=1), voice, "h:204a2239f4b395a3"),
        ]:
            response = server.call_tool_sync(
                "wechat_core_" + name, dict(session=CHAT, compact=False, include_recalls=False, **args)
            )
            current = response["messages"][0]
            expected = dict(current, content=legacy)
            if name == "context":
                expected.update(sender="", sender_wxid="")
            assert binding_message(current) == expected
            assert _message_canonical_id(dict(current, server_id=0, local_id=0)) == watermark
        wrapped = apply_spotlighting(row, enabled=True, mode="delimited")
        assert wrapped["content"] != row["content"]
        assert binding_message(wrapped)["sender_wxid"] == ""
        assert binding_message(wrapped)["content"] == wrapped["content"] + "\0\0"
        assert fingerprint(view.exact(CHAT, "702")) == voice_key
        assert [fingerprint(m) for m in view.page(CHAT, None)[0]] == [video_key, voice_key]
        hidden = View(reader, PrivacyPolicy(excluded_contacts=("fixture-second",)), None, routes)
        with pytest.raises(ConnectionProblem, match="source_unavailable"):
            hidden.exact(CHAT, "701")
        assert hidden.page(CHAT, None)[0] == []
        with pytest.raises(ConnectionProblem, match="source_changed"):
            offer.check(dict(row, content="edited"))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f'UPDATE "{TABLE}" SET message_content=? WHERE local_id=1', (video[:-1],))
        with pytest.raises(ConnectionProblem, match="source_changed"):
            offer.check(view.exact(CHAT, "701"))

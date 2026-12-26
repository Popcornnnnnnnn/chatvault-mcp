# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Synthetic regression tests for SQL ground-truth audit fixes across MCP query tools."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import random
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.watcher.recall import RecallArchive


def _call_tool(server: Any, name: str, **kwargs: Any) -> Dict[str, Any]:
    fn = server._tool_manager._tools[name].fn
    res = fn(**kwargs)
    if asyncio.iscoroutine(res):
        return asyncio.run(res)
    return res


def _make_config(db_dir: Path, recall_path: Optional[Path] = None) -> Config:
    return Config(
        db_dir=db_dir,
        wechat_base_dir=db_dir,
        keys_file=db_dir / "keys.json",
        decrypted_dir=db_dir,
        decoded_image_dir=db_dir / "decoded",
        runtime_dir=db_dir / "runtime",
        wxid="wxid_owner",
        recall_archive_path=recall_path,
    )


def _init_msg_shard(
    shard_path: Path,
    *,
    timestamp_row: int,
    name2id: List[Tuple[int, str]],
    tables: Dict[str, List[Tuple[int, int, int, int, int, int, str]]],
) -> None:
    """Create one decrypted message shard.

    Each row tuple: (local_id, server_id, local_type, sort_seq, real_sender_id, create_time, content).
    """
    shard_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(shard_path)) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INTEGER);")
        db.execute("INSERT INTO TimeStamp VALUES (?);", (timestamp_row,))
        db.execute("CREATE TABLE Name2Id(user_name TEXT);")
        for rid, uname in name2id:
            db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (?, ?);", (rid, uname))
        for session, rows in tables.items():
            tname = md5_table(session)
            db.execute(
                f"""
                CREATE TABLE "{tname}" (
                    local_id INTEGER PRIMARY KEY,
                    server_id INTEGER,
                    local_type INTEGER,
                    sort_seq INTEGER,
                    real_sender_id INTEGER,
                    create_time INTEGER,
                    status INTEGER,
                    source TEXT,
                    message_content TEXT,
                    compress_content BLOB,
                    WCDB_CT_message_content INTEGER
                );
                """
            )
            for lid, sid, ltype, sseq, rsid, ctime, content in rows:
                db.execute(
                    f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?, 2, "", ?, NULL, 0);',
                    (lid, sid, ltype, sseq, rsid, ctime, content),
                )


def _init_contact_db(
    db_dir: Path,
    contacts: List[Tuple[int, str, str, str, str]],
) -> None:
    contact_db = db_dir / "contact" / "contact.db"
    contact_db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(contact_db)) as db, db:
        db.execute(
            "CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT, alias TEXT);"
        )
        for cid, uname, nick, remark, alias in contacts:
            db.execute("INSERT INTO contact VALUES (?, ?, ?, ?, ?);", (cid, uname, nick, remark, alias))


def _init_session_db(
    db_dir: Path,
    sessions: List[Tuple[str, int, int, str, int, str]],
) -> None:
    session_db = db_dir / "session" / "session.db"
    session_db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(session_db)) as db, db:
        db.execute(
            """
            CREATE TABLE SessionTable(
                username TEXT PRIMARY KEY,
                type INTEGER,
                unread_count INTEGER,
                summary TEXT,
                last_timestamp INTEGER,
                last_msg_sender TEXT
            );
            """
        )
        for row in sessions:
            db.execute("INSERT INTO SessionTable VALUES (?, ?, ?, ?, ?, ?);", row)


def test_stats_from_to_use_actual_message_create_time_span(tmp_path: Path) -> None:
    """Bug 1: get_stats() must report actual MIN/MAX message create_time, not stale shard TimeStamp metadata."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(db_dir, [(1, "wxid_alice", "Alice", "", "")])
    _init_session_db(db_dir, [("wxid_alice", 1, 0, "hi", 1750000500, "wxid_alice")])
    # Shard TimeStamp rows intentionally differ from actual message create_time span
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1600000000,
        name2id=[(1, "wxid_alice")],
        tables={"wxid_alice": [(1, 1001, 1, 1, 1, 1700000100, "early")]},
    )
    _init_msg_shard(
        db_dir / "message" / "message_1.db",
        timestamp_row=1740000000,
        name2id=[(1, "wxid_alice")],
        tables={"wxid_alice": [(1, 1002, 1, 1, 1, 1750000500, "latest")]},
    )

    reader = HistoryReader(db_dir)
    try:
        stats = reader.get_stats()
        assert stats["messages"] == 2
        assert stats["from"] == 1700000100
        assert stats["to"] == 1750000500
    finally:
        reader.close()


def test_sessions_query_does_not_match_scrubbed_hidden_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug 2: wechat_core_sessions(query=...) must not match a visible group via a scrubbed excluded sender's summary."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_hidden", "HiddenUser", "", ""),
            (2, "room_alpha@chatroom", "Project Alpha", "", ""),
        ],
    )
    _init_session_db(
        db_dir,
        [
            ("room_alpha@chatroom", 2, 1, "HiddenUser: top_secret_codename_42", 1760000100, "wxid_hidden"),
        ],
    )
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_hidden")],
        tables={"room_alpha@chatroom": [(1, 2001, 1, 1, 1, 1760000100, "top_secret_codename_42")]},
    )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hidden")
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        res = _call_tool(server, "wechat_core_sessions", query="top_secret_codename_42", limit=50)
        assert res["sessions"] == []

        # Querying by the visible group's own name still finds it, with summary scrubbed
        res_name = _call_tool(server, "wechat_core_sessions", query="Project Alpha", limit=50)
        assert [s["username"] for s in res_name["sessions"]] == ["room_alpha@chatroom"]
        assert "summary" not in res_name["sessions"][0]
    finally:
        reader.close()


def test_context_around_time_anchor_index_with_multiple_zero_server_ids(tmp_path: Path) -> None:
    """Bug 3: wechat_core_context(around_time=...) must honor is_anchor when earlier rows also have server_id=0."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(db_dir, [(1, "wxid_alice", "Alice", "", "")])
    _init_session_db(db_dir, [("wxid_alice", 1, 0, "ok", 1760000500, "wxid_alice")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_alice")],
        tables={
            "wxid_alice": [
                (1, 0, 10000, 1, 1, 1760000100, "earlier system notice with server_id=0"),
                (2, 5001, 1, 2, 1, 1760000200, "normal message"),
                (3, 0, 10000, 3, 1, 1760000300, "target system notice with server_id=0"),
                (4, 5002, 1, 4, 1, 1760000400, "after message"),
            ]
        },
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        res = _call_tool(
            server,
            "wechat_core_context",
            session="wxid_alice",
            around_time=1760000300,
            before=5,
            after=5,
            compact=False,
            include_recalls=False,
        )
        assert res["found"] is True
        assert res["anchor_index"] == 2
        assert res["before_count"] == 2
        assert res["after_count"] == 1
        assert res["messages"][res["anchor_index"]]["local_id"] == 3
        assert res["messages"][res["anchor_index"]].get("is_anchor") is True
    finally:
        reader.close()


def test_messages_max_chars_with_suppressed_revoke_tip_no_duplicate_on_next_page(tmp_path: Path) -> None:
    """Bug 4: max_chars cursor advancement must count suppressed DB revoke-tip rows to prevent duplicates."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    _init_contact_db(db_dir, [(1, "wxid_alice", "Alice", "", "")])
    _init_session_db(db_dir, [("wxid_alice", 1, 0, "msg", 1760000500, "wxid_alice")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_alice")],
        tables={
            "wxid_alice": [
                (1, 9101, 1, 1, 1, 1760000100, "A" * 200),
                # DB offset 1: revoke tip for server_id 9101 -> suppressed by merge_recalls_inline
                (
                    2,
                    9102,
                    10002,
                    2,
                    1,
                    1760000150,
                    "<sysmsg type='revokemsg'><revokemsg><newmsgid>9101</newmsgid><replacemsg>recalled</replacemsg></revokemsg></sysmsg>",
                ),
                (3, 9103, 1, 3, 1, 1760000200, "B" * 200),
                (4, 9104, 1, 4, 1, 1760000300, "C" * 200),
                (5, 9105, 1, 5, 1, 1760000400, "D" * 200),
            ]
        },
    )
    archive = RecallArchive(db_dir, archive_path=recall_path)
    archive._persist_recall(
        {
            "server_id": 9101,
            "session": "wxid_alice",
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "content": "A" * 200,
            "recalled_at": 1760000150,
            "source": "tip",
            "seq": 1,
            "created_at": 1760000100,
            "detected_at": 1760000155,
        }
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(
            config=_make_config(db_dir, recall_path=recall_path),
            reader=reader,
            recall_archive=archive,
            spotlighting=False,
        )
        # Page through all messages with tight max_chars so page 1 includes [9101, 9103] (with tip 9102 suppressed in between)
        seen_sids: List[int] = []
        cursor = None
        for _ in range(10):
            res = _call_tool(
                server,
                "wechat_core_messages",
                session="wxid_alice",
                limit=10,
                cursor=cursor,
                order="asc",
                max_chars=1100,
                include_recalls=True,
            )
            seen_sids.extend(m["server_id"] for m in res["messages"])
            if not res["has_more"]:
                break
            cursor = res["next_cursor"]
            assert cursor is not None

        assert seen_sids == [9101, 9103, 9104, 9105]
    finally:
        reader.close()


def test_messages_latest_max_chars_omitted_sets_has_more_true(tmp_path: Path) -> None:
    """Bug 5: latest=True truncated by max_chars with omitted_count > 0 must report has_more=True."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(db_dir, [(1, "wxid_alice", "Alice", "", "")])
    _init_session_db(db_dir, [("wxid_alice", 1, 0, "msg", 1760000400, "wxid_alice")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_alice")],
        tables={
            "wxid_alice": [
                (i, 7000 + i, 1, i, 1, 1760000000 + i * 10, f"payload-{i}-" + "X" * 200)
                for i in range(1, 7)
            ]
        },
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        res = _call_tool(
            server,
            "wechat_core_messages",
            session="wxid_alice",
            limit=50,
            latest=True,
            max_chars=500,
            include_recalls=False,
        )
        assert res["truncated"] is True
        assert res["omitted_count"] > 0
        assert res["has_more"] is True
    finally:
        reader.close()


def test_messages_latest_honors_offset_and_deep_privacy_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug 6: latest=True must honor offset under privacy/exclude_noise and scan past >200 hidden tail rows."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_visible", "Visible", "", ""),
            (2, "wxid_hidden", "Hidden", "", ""),
            (3, "room_beta@chatroom", "Beta Group", "", ""),
        ],
    )
    _init_session_db(db_dir, [("room_beta@chatroom", 2, 0, "msg", 1760005000, "wxid_hidden")])
    # 20 visible messages followed by 210 hidden messages at the tail
    rows: List[Tuple[int, int, int, int, int, int, str]] = []
    for i in range(1, 21):
        rows.append((i, 8000 + i, 1, i, 1, 1760000000 + i, f"visible substantive message {i}"))
    for j in range(1, 211):
        lid = 20 + j
        rows.append((lid, 8000 + lid, 1, lid, 2, 1760001000 + j, f"hidden message {j}"))
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_visible"), (2, "wxid_hidden")],
        tables={"room_beta@chatroom": rows},
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)

        # 1) Under exclude_noise=True (no privacy), latest=True with offset=5 must differ from offset=0
        r_en0 = _call_tool(
            server,
            "wechat_core_messages",
            session="room_beta@chatroom",
            limit=3,
            offset=0,
            latest=True,
            order="desc",
            exclude_noise=True,
            include_recalls=False,
        )
        r_en5 = _call_tool(
            server,
            "wechat_core_messages",
            session="room_beta@chatroom",
            limit=3,
            offset=5,
            latest=True,
            order="desc",
            exclude_noise=True,
            include_recalls=False,
        )
        assert [m["server_id"] for m in r_en0["messages"]] == [8230, 8229, 8228]
        assert [m["server_id"] for m in r_en5["messages"]] == [8225, 8224, 8223]

        # 2) Under privacy excluding wxid_hidden (210 tail rows > 200 single-batch cap!),
        #    latest=True must still scan past the 210 hidden rows and return the latest visible messages!
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hidden")
        r_priv0 = _call_tool(
            server,
            "wechat_core_messages",
            session="room_beta@chatroom",
            limit=3,
            offset=0,
            latest=True,
            order="asc",
            include_recalls=False,
        )
        assert [m["server_id"] for m in r_priv0["messages"]] == [8018, 8019, 8020]
        assert r_priv0["has_more"] is True

        # 3) Under privacy, latest=True with offset=3 must return the 3 visible messages before [8018..8020]
        r_priv3 = _call_tool(
            server,
            "wechat_core_messages",
            session="room_beta@chatroom",
            limit=3,
            offset=3,
            latest=True,
            order="asc",
            include_recalls=False,
        )
        assert [m["server_id"] for m in r_priv3["messages"]] == [8015, 8016, 8017]
    finally:
        reader.close()


def test_timeline_no_duplicate_session_when_session_absent_from_contact_and_name2id(
    tmp_path: Path,
) -> None:
    """Bug 7: TimelineReader must map session.db usernames to Msg_<md5> so tables aren't scanned twice."""
    db_dir = tmp_path / "decrypted"
    # contact.db and Name2Id do NOT contain 'gh_service_only' (only SessionTable + Msg_<md5> table do!)
    _init_contact_db(db_dir, [(1, "wxid_other", "Other", "", "")])
    _init_session_db(db_dir, [("gh_service_only", 1, 0, "hello", 1760000100, "")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_other")],
        tables={"gh_service_only": [(1, 6001, 1, 1, 0, 1760000100, "announcement")]},
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        res = _call_tool(
            server,
            "wechat_core_timeline",
            since=1760000000,
            until=1760000200,
            limit=50,
            include_recalls=False,
        )
        assert res["count"] == 1
        assert [m["session"] for m in res["messages"]] == ["gh_service_only"]
    finally:
        reader.close()


def test_unread_preview_refills_visible_messages_when_tail_is_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bonus fix: wechat_core_unread refills up to preview_messages visible messages when tail rows are hidden."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_visible", "Visible", "", ""),
            (2, "wxid_hidden", "Hidden", "", ""),
            (3, "room_unread@chatroom", "Unread Group", "", ""),
        ],
    )
    _init_session_db(
        db_dir,
        [("room_unread@chatroom", 2, 5, "Visible: hello", 1760000600, "wxid_visible")],
    )
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_visible"), (2, "wxid_hidden")],
        tables={
            "room_unread@chatroom": [
                (1, 3001, 1, 1, 1, 1760000100, "visible 1"),
                (2, 3002, 1, 2, 1, 1760000200, "visible 2"),
                (3, 3003, 1, 3, 2, 1760000300, "hidden 1"),
                (4, 3004, 1, 4, 2, 1760000400, "hidden 2"),
                (5, 3005, 1, 5, 2, 1760000500, "hidden 3"),
            ]
        },
    )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hidden")
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        res = _call_tool(server, "wechat_core_unread", limit=10, preview_messages=2, compact=False)
        assert len(res["unread_sessions"]) == 1
        rec = res["unread_sessions"][0]["recent_messages"]
        assert [m["server_id"] for m in rec] == [3001, 3002]
    finally:
        reader.close()


def test_r1_sessions_placeholder_query_cannot_probe_hidden_summaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: searching placeholder characters ('已隐藏'/'隐藏') must not leak which groups have hidden summaries."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_hidden", "HiddenUser", "", ""),
            (2, "wxid_visible", "VisibleUser", "", ""),
            (3, "room_redacted@chatroom", "Alpha Team", "", ""),
            (4, "room_literal@chatroom", "Beta Team", "", ""),
        ],
    )
    _init_session_db(
        db_dir,
        [
            ("room_redacted@chatroom", 2, 1, "HiddenUser: secret_keyword_xyz", 1760000200, "wxid_hidden"),
            ("room_literal@chatroom", 2, 0, "VisibleUser: 讨论已隐藏功能的方案", 1760000100, "wxid_visible"),
        ],
    )
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_hidden"), (2, "wxid_visible")],
        tables={
            "room_redacted@chatroom": [(1, 101, 1, 1, 1, 1760000200, "secret_keyword_xyz")],
            "room_literal@chatroom": [(1, 102, 1, 1, 2, 1760000100, "讨论已隐藏功能的方案")],
        },
    )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hidden")
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        # Searching placeholder text matches ONLY the genuinely visible summary, NOT the redacted one
        r_ph = _call_tool(server, "wechat_core_sessions", query="已隐藏", limit=1)
        assert [s["username"] for s in r_ph["sessions"]] == ["room_literal@chatroom"]
        assert r_ph["has_more"] is False

        # Searching secret text from hidden summary returns empty and has_more=False
        r_sec = _call_tool(server, "wechat_core_sessions", query="secret_keyword_xyz", limit=10)
        assert r_sec["sessions"] == []
        assert r_sec["has_more"] is False
    finally:
        reader.close()


def test_r5_stats_privacy_scoped_and_omits_when_uncomputable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5: under privacy policy, stats counts only visible scope and omits uncomputable fields."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_vis", "Visible", "", ""),
            (2, "wxid_hid", "Hidden", "", ""),
            (3, "room_vis@chatroom", "Visible Room", "", ""),
            (4, "room_hid@chatroom", "Hidden Room", "", ""),
        ],
    )
    _init_session_db(
        db_dir,
        [
            ("wxid_vis", 1, 0, "ok", 1760000200, "wxid_vis"),
            ("wxid_hid", 1, 0, "sec", 1760000900, "wxid_hid"),
            ("room_vis@chatroom", 2, 0, "ok", 1760000500, "wxid_vis"),
            ("room_hid@chatroom", 2, 0, "sec", 1760000999, "wxid_hid"),
        ],
    )
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1750000000,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={
            "wxid_vis": [(1, 101, 1, 1, 1, 1760000200, "v1")],
            "wxid_hid": [(1, 102, 1, 1, 2, 1760000900, "h1")],
            "room_vis@chatroom": [
                (1, 201, 1, 1, 1, 1760000300, "rv1"),
                (2, 202, 1, 2, 2, 1760000800, "rh1_hidden_sender"),
            ],
            "room_hid@chatroom": [(1, 301, 1, 1, 1, 1760000050, "in_hidden_group")],
        },
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        # 1) Unfiltered stats unchanged
        raw = _call_tool(server, "wechat_core_stats")
        assert raw["chats"] == 4
        assert raw["messages"] == 5
        assert raw["contacts"] == 4
        assert raw["from"] == 1760000050
        assert raw["to"] == 1760000900
        assert "privacy_scoped" not in raw

        # 2) Privacy active: excludes wxid_hid and room_hid@chatroom -> ONLY 2 visible chats, 2 visible msgs, [200..300]
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
        monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", "room_hid@chatroom")
        scoped = _call_tool(server, "wechat_core_stats")
        assert scoped["privacy_scoped"] is True
        assert scoped["chats"] == 2
        assert scoped["contacts"] == 2
        assert scoped["messages"] == 2
        assert scoped["from"] == 1760000200
        assert scoped["to"] == 1760000300

        # 3) All messages hidden -> omit from/to (do NOT leak shard TimeStamp!)
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_vis,wxid_hid")
        monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", "room_vis@chatroom,room_hid@chatroom")
        empty_sc = _call_tool(server, "wechat_core_stats")
        assert empty_sc["privacy_scoped"] is True
        assert empty_sc["messages"] == 0
        assert "from" not in empty_sc
        assert "to" not in empty_sc
        assert empty_sc["time_span_omitted"] is True
    finally:
        reader.close()

    # 4) Non-HistoryReader mock under privacy policy omits uncomputable message count & time span
    class _StubReader:
        def get_stats(self) -> Dict[str, Any]:
            return {"chats": 99, "messages": 9999, "contacts": 50, "from": 1700000000, "to": 1790000000, "shard_count": 1}

        def list_chats(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
            rows = [{"username": "wxid_vis", "display_name": "Vis"}, {"username": "wxid_hid", "display_name": "Hid"}]
            return rows[offset : offset + limit]

        def list_contacts(self, query: str = "", limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
            rows = [{"username": "wxid_vis", "nick_name": "Vis"}, {"username": "wxid_hid", "nick_name": "Hid"}]
            return rows[offset : offset + limit]

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
    monkeypatch.delenv("CHATVAULT_EXCLUDED_GROUPS", raising=False)
    stub_srv = create_mcp_server(reader=_StubReader(), spotlighting=False)  # type: ignore[arg-type]
    stub_st = _call_tool(stub_srv, "wechat_core_stats")
    assert stub_st["privacy_scoped"] is True
    assert stub_st["chats"] == 1
    assert stub_st["contacts"] == 1
    assert stub_st["messages_omitted"] is True
    assert stub_st["time_span_omitted"] is True
    assert "messages" not in stub_st
    assert "from" not in stub_st
    assert "to" not in stub_st


def test_r6_unread_preview_batched_refill_and_scan_limit_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6: unread preview refills in batches past hidden tail and flags preview_scan_limit_reached at cap."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_vis", "Vis", "", ""),
            (2, "wxid_hid", "Hid", "", ""),
            (3, "room_refill@chatroom", "Refill Group", "", ""),
            (4, "room_capped@chatroom", "Capped Group", "", ""),
        ],
    )
    _init_session_db(
        db_dir,
        [
            ("room_refill@chatroom", 2, 5, "Vis: hello", 1760005000, "wxid_vis"),
            ("room_capped@chatroom", 2, 9, "Vis: hello", 1760004000, "wxid_vis"),
        ],
    )
    # room_refill: 2 visible + 250 hidden tail (within 1000-row cap -> fully refilled!)
    refill_rows = [
        (1, 4001, 1, 1, 1, 1760000001, "vis-older-1"),
        (2, 4002, 1, 2, 1, 1760000002, "vis-older-2"),
    ] + [(2 + i, 4002 + i, 1, 2 + i, 2, 1760000100 + i, f"hid-{i}") for i in range(1, 251)]
    # room_capped: 2 visible + 1,100 hidden tail (exceeds 1000-row cap -> explicitly flagged!)
    capped_rows = [
        (1, 5001, 1, 1, 1, 1760000001, "deep-vis-1"),
        (2, 5002, 1, 2, 1, 1760000002, "deep-vis-2"),
    ] + [(2 + i, 5002 + i, 1, 2 + i, 2, 1760000100 + i, f"hid-{i}") for i in range(1, 1101)]

    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={"room_refill@chatroom": refill_rows, "room_capped@chatroom": capped_rows},
    )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        res = _call_tool(server, "wechat_core_unread", limit=10, preview_messages=2, compact=False)
        by_u = {s["username"]: s for s in res["unread_sessions"]}
        assert [m["server_id"] for m in by_u["room_refill@chatroom"]["recent_messages"]] == [4001, 4002]
        assert not by_u["room_refill@chatroom"].get("preview_scan_limit_reached")

        assert by_u["room_capped@chatroom"]["recent_messages"] == []
        assert by_u["room_capped@chatroom"]["preview_truncated"] is True
        assert by_u["room_capped@chatroom"]["preview_scan_limit_reached"] is True
        assert res["preview_scan_limit_reached"] is True
    finally:
        reader.close()


def test_unified_messages_legacy_cursors_and_5000_hidden_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unified cursor accepts legacy cursor_N/numeric/offset, rejects mismatched direction, and drains 5,000 hidden rows."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    session = "room_5k@chatroom"
    _init_contact_db(
        db_dir,
        [(1, "wxid_vis", "Vis", "", ""), (2, "wxid_hid", "Hid", "", ""), (3, session, "5K", "", "")],
    )
    _init_session_db(db_dir, [(session, 2, 0, "msg", 1760009000, "wxid_vis")])
    rows: List[Tuple[int, int, int, int, int, int, str]] = []
    # 5,000 consecutive hidden rows at the very start, followed by 5 visible rows
    for i in range(1, 5001):
        rows.append((i, 10000 + i, 1, i, 2, 1760000000 + i, f"hidden-{i}"))
    for j in range(1, 6):
        lid = 5000 + j
        rows.append((lid, 10000 + lid, 1, lid, 1, 1760006000 + j, f"visible-{j}"))
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={session: rows},
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    arch._persist_recall(
        {
            "server_id": 99001,
            "session": session,
            "sender": "Vis",
            "sender_wxid": "wxid_vis",
            "content": "visible-recall-in-gap",
            "recalled_at": 1760002505,
            "source": "diff",
            "seq": 1,
            "created_at": 1760002500,
            "detected_at": 1760002506,
        }
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(
            config=_make_config(db_dir, recall_path=recall_path),
            reader=reader,
            recall_archive=arch,
            spotlighting=False,
        )
        # 1) offset works & returns mc1_; legacy cursor_N, numeric string, and int are rejected uniformly
        r_off = _call_tool(server, "wechat_core_messages", session=session, limit=2, offset=5001, include_recalls=False)
        assert [m["server_id"] for m in r_off["messages"]] == [15002, 15003]
        assert str(r_off["next_cursor"]).startswith("mc1_")

        for bad_cur in ("cursor_5001", "5001", 5001):
            err_leg = _call_tool(
                server,
                "wechat_core_messages",
                session=session,
                limit=2,
                cursor=bad_cur,
                include_recalls=False,
            )
            assert err_leg["schema"] == "wechat.core.error.v1"
            assert err_leg["message"] == "Invalid cursor format; omit cursor to restart pagination."

        # Direction mismatch rejected with same unified short error
        err_dir = _call_tool(
            server,
            "wechat_core_messages",
            session=session,
            limit=2,
            order="desc",
            cursor=r_off["next_cursor"],
            include_recalls=False,
        )
        assert err_dir["schema"] == "wechat.core.error.v1"
        assert err_dir["message"] == "Invalid cursor format; omit cursor to restart pagination."

        # 2) 5,000 consecutive hidden rows under privacy: returns empty page + scan_limit_reached + advancing cursor
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
        p1 = _call_tool(server, "wechat_core_messages", session=session, limit=3, order="asc", include_recalls=True)
        assert p1["messages"] == []
        assert p1["has_more"] is True
        assert p1["scan_limit_reached"] is True
        assert str(p1["next_cursor"]).startswith("mc1_")

        seen_sids: List[int] = []
        seen_cursors = {p1["next_cursor"]}
        cur = p1["next_cursor"]
        for _ in range(15):
            pn = _call_tool(server, "wechat_core_messages", session=session, limit=3, order="asc", cursor=cur, include_recalls=True)
            seen_sids.extend(m["server_id"] for m in pn["messages"])
            if not pn["has_more"]:
                assert pn["next_cursor"] is None
                break
            assert pn["next_cursor"] not in seen_cursors
            seen_cursors.add(pn["next_cursor"])
            cur = pn["next_cursor"]
        else:
            pytest.fail("Did not terminate in finite pages over 5,000 hidden messages")

        assert seen_sids == [99001, 15001, 15002, 15003, 15004, 15005]
    finally:
        reader.close()


def test_unified_messages_fixed_seed_combinatorial_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fast fixed-seed combinatorial pagination proof across shards, ties, recalls, privacy, noise, and max_chars."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    session = "room_matrix@chatroom"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_alice", "Alice", "", ""),
            (2, "wxid_bob", "Bob", "", ""),
            (3, "wxid_hid", "Hidden", "", ""),
            (4, session, "Matrix Room", "", ""),
        ],
    )
    _init_session_db(db_dir, [(session, 2, 0, "hi", 1760000200, "wxid_alice")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_alice"), (2, "wxid_bob"), (3, "wxid_hid")],
        tables={
            session: [
                # Same second T=100, inverted sort_seq vs local_id
                (1, 1001, 1, 300, 1, 1760000100, "s0-ss300-" + "A" * 80),
                (2, 1002, 1, 100, 2, 1760000100, "s0-ss100-" + "B" * 80),
                (3, 1003, 1, 200, 3, 1760000100, "s0-hid-" + "H" * 80),
                (4, 1004, 47, 400, 1, 1760000100, "<msg><emoji/></msg>"),
                (5, 1005, 1, 10, 1, 1760000110, "surviving-recalled-" + "S" * 80),
                (6, 1006, 10002, 10, 2, 1760000120, "<sysmsg type='revokemsg'><revokemsg><newmsgid>1006</newmsgid><replacemsg>recalled</replacemsg></revokemsg></sysmsg>"),
                (7, 1007, 10002, 10, 1, 1760000130, "<sysmsg type='revokemsg'><revokemsg><newmsgid>9001</newmsgid><replacemsg>recalled</replacemsg></revokemsg></sysmsg>"),
            ]
        },
    )
    _init_msg_shard(
        db_dir / "message" / "message_1.db",
        timestamp_row=1760000000,
        name2id=[(1, "wxid_bob"), (2, "wxid_alice"), (3, "wxid_hid")],
        tables={
            session: [
                # Cross-shard same (T=100, sort_seq=200, local_id=1) tie
                (1, 2001, 1, 200, 2, 1760000100, "s1-ss200-" + "C" * 80),
                (2, 2002, 10002, 10, 1, 1760000135, "<sysmsg type='revokemsg'><revokemsg><newmsgid>1005</newmsgid><replacemsg>recalled</replacemsg></revokemsg></sysmsg>"),
                (3, 2003, 1, 10, 1, 1760000150, "收到"),
                (4, 2004, 1, 20, 3, 1760000160, "s1-hid-" + "Z" * 80),
                (5, 2005, 1, 10, 2, 1760000180, "s1-tail-" + "K" * 160),
            ]
        },
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    for rec in (
        {"server_id": 9001, "session": session, "sender": "Alice", "sender_wxid": "wxid_alice", "content": "deleted-tip-T100-" + "R" * 80, "recalled_at": 1760000130, "source": "tip", "seq": 200, "created_at": 1760000100, "detected_at": 1760000131},
        {"server_id": 9002, "session": session, "sender": "Bob", "sender_wxid": "wxid_bob", "content": "deleted-diff-T100-" + "Q" * 80, "recalled_at": 1760000132, "source": "diff", "seq": 200, "created_at": 1760000100, "detected_at": 1760000133},
        {"server_id": 1005, "session": session, "sender": "Alice", "sender_wxid": "wxid_alice", "content": "surviving-recalled-" + "S" * 80, "recalled_at": 1760000135, "source": "tip", "seq": 5, "created_at": 1760000110, "detected_at": 1760000136},
        {"server_id": 1006, "session": session, "sender": "Bob", "sender_wxid": "wxid_bob", "content": "inplace-restored-" + "P" * 80, "recalled_at": 1760000121, "source": "tip", "seq": 6, "created_at": 1760000120, "detected_at": 1760000122},
    ):
        arch._persist_recall(rec)

    rng = random.Random(42)
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(
            config=_make_config(db_dir, recall_path=recall_path),
            reader=reader,
            recall_archive=arch,
            spotlighting=False,
        )

        def _id(m: Dict[str, Any]) -> Tuple[str, int, int]:
            return (str(m.get("shard") or ""), int(m.get("local_id") or 0), int(m.get("server_id") or 0))

        # 64 fixed-seed combinations spanning every axis
        for order, latest, inc_rec, ex_noise, priv in itertools.product(
            ["asc", "desc"], [False, True], [False, True], [False, True], [None, "wxid_hid"]
        ):
            if priv:
                monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", priv)
            else:
                monkeypatch.delenv("CHATVAULT_EXCLUDED_CONTACTS", raising=False)

            compact = rng.choice([False, True])
            lim = rng.choice([1, 2, 3, 5])
            mc = rng.choice([None, 450, 900])
            init_off = rng.choice([0, 0, 2])

            base = _call_tool(
                server,
                "wechat_core_messages",
                session=session,
                order=order,
                latest=latest,
                limit=500,
                include_recalls=inc_rec,
                compact=compact,
                exclude_noise=ex_noise,
            )
            assert base["has_more"] is False
            base_msgs = list(reversed(base["messages"])) if (latest and order == "asc") else list(base["messages"])
            exp_ids = [_id(m) for m in base_msgs][init_off:]
            base_noise = int(base.get("filtered_noise_count", 0))

            got_msgs: List[Dict[str, Any]] = []
            noise_sum = 0
            cur: Any = None
            off = init_off
            seen_cursors = set()
            for _ in range(40):
                kw: Dict[str, Any] = {
                    "session": session,
                    "order": order,
                    "latest": latest,
                    "limit": lim,
                    "include_recalls": inc_rec,
                    "compact": compact,
                    "exclude_noise": ex_noise,
                }
                if mc is not None:
                    kw["max_chars"] = mc
                if cur is not None:
                    kw["cursor"] = cur
                elif off > 0:
                    kw["offset"] = off
                r = _call_tool(server, "wechat_core_messages", **kw)
                batch = list(reversed(r["messages"])) if (latest and order == "asc") else list(r["messages"])
                got_msgs.extend(batch)
                if ex_noise:
                    noise_sum += int(r.get("filtered_noise_count", 0))
                if not r["has_more"]:
                    assert r["next_cursor"] is None
                    break
                nxt = r["next_cursor"]
                assert isinstance(nxt, str) and nxt.startswith("mc1_") and nxt not in seen_cursors
                seen_cursors.add(nxt)
                cur = nxt
                off = 0
            else:
                pytest.fail("Pagination did not terminate")

            assert [_id(m) for m in got_msgs] == exp_ids
            if priv:
                assert all(m.get("sender_wxid") != priv for m in got_msgs)
            if ex_noise and init_off == 0:
                assert noise_sum == base_noise
    finally:
        reader.close()


def test_b1_hidden_sender_recall_blocked_across_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B1: real_sender_id=0 ('0') and conflicting DB sender must never restore hidden sender's recall body."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    session = "room_b1@chatroom"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_vis", "Vis", "", ""),
            (2, "wxid_hid", "Hid", "", ""),
        ],
    )
    _init_session_db(
        db_dir,
        [(session, 2, 0, "hi", 1760000010, "wxid_vis")],
    )
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000010,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={
            session: [
                (1, 1001, 1, 1, 1, 1760000001, "anchor-msg"),
                # DB revoke row with real_sender_id=0 (resolves to "0")
                (2, 1002, 10002, 2, 0, 1760000002, "revoke-stub-zero"),
                # DB revoke row attributed to visible sender wxid_vis, conflicting with hidden archive wxid_hid
                (3, 1003, 10002, 3, 1, 1760000003, "revoke-stub-conflict"),
            ]
        },
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    for sid, ts, body in (
        (1002, 1760000002, "SECRET_RECALLED_ZERO"),
        (1003, 1760000003, "SECRET_RECALLED_CONFLICT"),
    ):
        arch._persist_recall(
            {
                "server_id": sid,
                "session": session,
                "sender": "Hid",
                "sender_wxid": "wxid_hid",
                "content": body,
                "recalled_at": ts + 1,
                "source": "tip",
                "seq": sid,
                "created_at": ts,
                "detected_at": ts + 2,
            }
        )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(
            config=_make_config(db_dir, recall_path=recall_path),
            reader=reader,
            recall_archive=arch,
            spotlighting=False,
        )
        msg_res = _call_tool(server, "wechat_core_messages", session=session, include_recalls=True)
        ctx_res = _call_tool(
            server, "wechat_core_context", session=session, server_id=1001, before=5, after=5, include_recalls=True
        )
        thr_res = _call_tool(server, "wechat_core_threads", session=session, include_recalls=True)
        tl_res = _call_tool(server, "wechat_core_timeline", include_recalls=True)

        for label, payload in (
            ("messages", msg_res),
            ("context", ctx_res),
            ("threads", thr_res),
            ("timeline", tl_res),
        ):
            blob = json.dumps(payload, ensure_ascii=False)
            assert "SECRET_RECALLED_ZERO" not in blob, f"{label} leaked real_sender_id=0 recall"
            assert "SECRET_RECALLED_CONFLICT" not in blob, f"{label} leaked conflicting-sender recall"
    finally:
        reader.close()


def test_b2_sessions_placeholder_literal_and_past_5000_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2: literal '[已隐藏]' summary from hidden sender is unsearchable; matches past 5,000 rows are reachable."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(
        db_dir,
        [(1, "wxid_vis", "Vis", "", ""), (2, "wxid_hid", "Hid", "", "")],
    )
    sess_rows = [("room_lit@chatroom", 2, 1, "[已隐藏]", 9000, "wxid_hid")]
    for i in range(1, 5002):
        sess_rows.append(
            (f"room_{i}@chatroom", 2, 0, "targetmatch" if i == 1 else "", i, "wxid_vis")
        )
    _init_session_db(db_dir, sess_rows)

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        for q in ("隐", "已隐藏"):
            res_q = _call_tool(server, "wechat_core_sessions", query=q, limit=10)
            assert res_q["total"] == 0
            assert res_q["sessions"] == []

        p0 = _call_tool(server, "wechat_core_sessions", query="targetmatch", offset=0, limit=2)
        assert p0["total"] == 1
        assert p0["has_more"] is False
        assert p0["sessions"][0]["username"] == "room_1@chatroom"

        p1 = _call_tool(server, "wechat_core_sessions", query="targetmatch", offset=1, limit=2)
        assert p1["total"] == 0
        assert p1["has_more"] is False
    finally:
        reader.close()


def test_b3_same_second_cross_shard_order_matches_090(tmp_path: Path) -> None:
    """B3: DB same-second order preserves 0.9.0 (local_id -> server_id -> shard) across shards."""
    db_dir = tmp_path / "decrypted"
    session = "room_b3@chatroom"
    _init_contact_db(db_dir, [(1, "wxid_u", "U", "", "")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=100,
        name2id=[(1, "wxid_u")],
        tables={session: [(2, 2, 1, 1, 1, 100, "from-shard-0")]},
    )
    _init_msg_shard(
        db_dir / "message" / "message_1.db",
        timestamp_row=100,
        name2id=[(1, "wxid_u")],
        tables={session: [(1, 1, 1, 1, 1, 100, "from-shard-1")]},
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        legacy_first = reader.get_messages(session, limit=1)["messages"][0]["local_id"]
        p1 = _call_tool(server, "wechat_core_messages", session=session, limit=1, include_recalls=False)
        p2 = _call_tool(
            server, "wechat_core_messages", session=session, limit=1, cursor=p1["next_cursor"], include_recalls=False
        )
        assert p1["messages"][0]["local_id"] == legacy_first == 1
        assert p2["messages"][0]["local_id"] == 2
        assert p2["has_more"] is False
    finally:
        reader.close()


def test_b4_same_second_targetless_revoke_tips_one_to_one_cross_page(tmp_path: Path) -> None:
    """B4: Two targetless revoke tips at the same second with one archive recall suppress exactly one tip across all pages."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    session = "room_b4@chatroom"
    _init_contact_db(
        db_dir,
        [(1, "wxid_u", "U", "", ""), (2, "wxid_w", "W", "", "")],
    )
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=15,
        name2id=[(1, "wxid_u"), (2, "wxid_w")],
        tables={
            session: [
                (1, 1, 1, 1, 1, 10, "msg-1"),
                (2, 2, 10002, 2, 1, 12, "recalled-row"),
                (3, 3, 10002, 3, 2, 14, "tip-first"),
                (4, 4, 10002, 4, 2, 14, "tip-second"),
            ]
        },
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    arch._persist_recall(
        {
            "server_id": 2,
            "session": session,
            "sender": "U",
            "sender_wxid": "wxid_u",
            "content": "restored-body",
            "recalled_at": 14,
            "source": "tip",
            "seq": 2,
            "created_at": 12,
            "detected_at": 15,
        }
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(
            config=_make_config(db_dir, recall_path=recall_path),
            reader=reader,
            recall_archive=arch,
            spotlighting=False,
        )
        full_asc = _call_tool(server, "wechat_core_messages", session=session, order="asc", limit=20)
        full_desc = _call_tool(server, "wechat_core_messages", session=session, order="desc", limit=20)
        no_rec = _call_tool(server, "wechat_core_messages", session=session, include_recalls=False, limit=20)
        assert no_rec["count"] == 4
        assert full_asc["count"] == 3
        assert [m["local_id"] for m in full_asc["messages"]] == [1, 2, 4]
        assert [m["local_id"] for m in full_desc["messages"]] == [4, 2, 1]

        # Page by limit=1 in both directions and verify identical retained tip
        for direction, exp in (("asc", [1, 2, 4]), ("desc", [4, 2, 1])):
            got: List[int] = []
            cur = None
            for _ in range(10):
                kw: Dict[str, Any] = {"session": session, "order": direction, "limit": 1}
                if cur is not None:
                    kw["cursor"] = cur
                r = _call_tool(server, "wechat_core_messages", **kw)
                got.extend(m["local_id"] for m in r["messages"])
                if not r["has_more"]:
                    break
                cur = r["next_cursor"]
            assert got == exp
    finally:
        reader.close()


def test_b5_encrypted_cursor_opacity_aad_and_oob_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B5+P2: AES-GCM cursor hides internal keys, binds session/filters via AAD, rejects oversize, and computes exact OOB total."""
    db_dir = tmp_path / "decrypted"
    a, b = "room_a@chatroom", "room_b@chatroom"
    _init_contact_db(
        db_dir,
        [(1, "wxid_u", "U", "", ""), (2, "wxid_hid", "Hid", "", "")],
    )
    b_rows = [(i, i, 1, i, 2, 1000 + i, f"hid-{i}") for i in range(1, 2005)]
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=5000,
        name2id=[(1, "wxid_u"), (2, "wxid_hid")],
        tables={
            a: [(1, 1, 1, 1, 1, 100, "a1"), (2, 2, 1, 2, 1, 101, "a2")],
            b: b_rows,
        },
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        p1 = _call_tool(server, "wechat_core_messages", session=a, limit=1, include_recalls=False)
        tok = p1["next_cursor"]
        assert isinstance(tok, str) and tok.startswith("mc1_")

        expected_err = "Invalid cursor format; omit cursor to restart pagination."
        # Cross-session, cross-filter, padded, oversized, and legacy cursors all produce one short error
        bad_calls = [
            {"session": b, "cursor": tok, "include_recalls": False},
            {"session": a, "cursor": tok, "order": "desc", "include_recalls": False},
            {"session": a, "cursor": tok, "since": 1, "include_recalls": False},
            {"session": a, "cursor": tok, "type_": 1, "include_recalls": False},
            {"session": a, "cursor": tok, "include_recalls": True},
            {"session": a, "cursor": tok, "exclude_noise": True, "include_recalls": False},
            {"session": a, "cursor": tok + "=" * 65536, "include_recalls": False},
            {"session": a, "cursor": "mc1_" + "A" * 600, "include_recalls": False},
        ]
        for kw in bad_calls:
            err = _call_tool(server, "wechat_core_messages", **kw)
            assert err["schema"] == "wechat.core.error.v1"
            assert err["message"] == expected_err

        # Hidden-window cursor must be encrypted (not JSON-decodable) and OOB offset across windows -> exact total=0
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
        y = _call_tool(server, "wechat_core_messages", session=b, latest=True, offset=15)
        assert y["count"] == 0
        assert y["scan_limit_reached"] is True
        raw_cur = y["next_cursor"]
        with pytest.raises(Exception):
            json.loads(base64.urlsafe_b64decode(raw_cur[4:] + "===").decode("utf-8"))

        z = _call_tool(server, "wechat_core_messages", session=b, latest=True, cursor=raw_cur)
        assert z["has_more"] is False
        assert z["total"] == 0
        assert z.get("total_is_exact", True) is True
    finally:
        reader.close()


@pytest.mark.parametrize("rule", ["wxid_v", "dup"])
def test_b6_stats_homonym_parity_and_invalid_timestamp_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    """B6+P3: stats shares sender homonym visibility with messages and distinguishes invalid-timestamp omissions."""
    db_dir = tmp_path / "decrypted"
    g = "room_b6@chatroom"
    _init_contact_db(
        db_dir,
        [
            (1, "wxid_u", "dup", "", ""),
            (2, "wxid_v", "dup", "", ""),
            (3, "wxid_w", "W", "", ""),
        ],
    )
    _init_session_db(
        db_dir,
        [(g, 2, 0, "hi", 10, "wxid_w")],
    )
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=200,
        name2id=[(1, "wxid_u"), (2, "wxid_v"), (3, "wxid_w")],
        tables={
            g: [
                (1, 1, 1, 1, 1, 0, "from-homonym-u-zero-ts"),
                (2, 2, 1, 2, 2, 101, "from-excluded-v"),
                (3, 3, 1, 3, 3, 0, "from-visible-w-zero-ts"),
            ]
        },
    )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", rule)
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        msgs = _call_tool(server, "wechat_core_messages", session=g, include_recalls=False)
        st = _call_tool(server, "wechat_core_stats")
        assert {m["server_id"] for m in msgs["messages"]} == ({1, 3} if rule == "wxid_v" else {3})
        assert st["messages"] == msgs["count"]
        assert st.get("time_span_omitted") is True
        assert "timestamp" in str(st.get("note") or "").lower()
    finally:
        reader.close()


def test_c1_cli_obsidian_incremental_with_recalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1: real CLI `export obsidian --incremental` succeeds with archived recalls both with and without hide list."""
    from click.testing import CliRunner
    from chatvault_mcp.cli import main as cli_main

    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    grp = "room_c1@chatroom"
    _init_contact_db(db_dir, [(1, "wxid_vis", "Alice", "", ""), (2, "wxid_hid", "Bob", "", "")])
    _init_session_db(db_dir, [(grp, 2, 0, "hi", 1760000020, "wxid_vis")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000020,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={grp: [(1, 101, 1, 1, 1, 1760000010, "hi"), (2, 102, 10002, 2, 1, 1760000015, "rev")]},
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    arch._persist_recall(
        {
            "server_id": 102, "session": grp, "sender": "Alice", "sender_wxid": "wxid_vis",
            "content": "RESTORED_C1_BODY", "recalled_at": 1760000016, "source": "tip",
            "seq": 2, "created_at": 1760000015, "detected_at": 1760000017,
        }
    )
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"wxid": "wxid_me", "db_dir": str(db_dir), "decrypted_dir": str(db_dir), "recall_archive_path": str(recall_path)}))

    runner = CliRunner()
    for tag, excl in (("nopriv", ""), ("priv", "wxid_hid")):
        if excl:
            monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", excl)
        else:
            monkeypatch.delenv("CHATVAULT_EXCLUDED_CONTACTS", raising=False)
        out_dir = tmp_path / f"obs_{tag}"
        res = runner.invoke(
            cli_main,
            ["export", "obsidian", "--incremental", "--db-dir", str(db_dir), "--config", str(cfg_file), "-o", str(out_dir), "--days", "3650"],
        )
        assert res.exit_code == 0, res.output
        md_text = "\n".join(f.read_text() for f in out_dir.rglob("*.md"))
        assert "RESTORED_C1_BODY" in md_text


def test_c2_c3_unified_recall_identity_across_all_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2+C3: nickname-backfilled recalls restore cleanly; hidden DB rows and unverifiable group recalls never leak across MCP, REST, and CLI."""
    from click.testing import CliRunner
    from fastapi.testclient import TestClient
    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.cli import main as cli_main

    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    grp, dm = "room_c23@chatroom", "wxid_vis"
    _init_contact_db(db_dir, [(1, "wxid_vis", "Alice", "", ""), (2, "wxid_hid", "SecretBob", "", ""), (3, grp, "GroupC23", "", "")])
    _init_session_db(db_dir, [(grp, 2, 0, "ok", 1760000100, "wxid_vis"), (dm, 1, 0, "ok", 1760000090, "wxid_vis")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000100,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={
            grp: [
                (1, 1001, 1, 1, 1, 1760000010, "anchor"),
                (2, 1002, 10002, 2, 1, 1760000020, "rev-c2"),
                (3, 1003, 10002, 3, 2, 1760000030, "rev-c3-hid"),
                (4, 1004, 10002, 4, 0, 1760000040, '"GhostNick" 撤回了一条消息'),
            ],
            dm: [
                (1, 2001, 1, 1, 1, 1760000010, "dm-anchor"),
                (2, 2002, 10002, 2, 0, 1760000020, "dm-rev"),
            ],
        },
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    for rec in (
        # C2: nickname backfilled into sender_wxid when sender_wxid is empty
        {"server_id": 1002, "session": grp, "sender": "Alice", "sender_wxid": "", "content": "VIS_C2_BODY", "recalled_at": 1760000021, "source": "tip", "seq": 2, "created_at": 1760000020, "detected_at": 1760000022},
        # C3-hidden: blank archive sender, raw DB row owned by wxid_hid
        {"server_id": 1003, "session": grp, "sender": "", "sender_wxid": "", "content": "HID_C3_BODY", "recalled_at": 1760000031, "source": "tip", "seq": 3, "created_at": 1760000030, "detected_at": 1760000032},
        # C3-unverifiable-group: real_sender_id=0 + unknown nickname 'GhostNick'
        {"server_id": 1004, "session": grp, "sender": "GhostNick", "sender_wxid": "", "content": "UNVER_GRP_BODY", "recalled_at": 1760000041, "source": "tip", "seq": 4, "created_at": 1760000040, "detected_at": 1760000042},
        # C3-DM: blank sender in visible DM -> restores under active hide list
        {"server_id": 2002, "session": dm, "sender": "", "sender_wxid": "", "content": "VIS_DM_BODY", "recalled_at": 1760000021, "source": "tip", "seq": 2, "created_at": 1760000020, "detected_at": 1760000022},
    ):
        arch._persist_recall(rec)

    cfg = _make_config(db_dir, recall_path=recall_path)
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"wxid": "wxid_owner", "db_dir": str(db_dir), "decrypted_dir": str(db_dir), "recall_archive_path": str(recall_path)}))

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader, recall_archive=arch, spotlighting=False)
        # Empty hide list: all bodies restore (0.9.0 parity)
        monkeypatch.delenv("CHATVAULT_EXCLUDED_CONTACTS", raising=False)
        no_priv = json.dumps(_call_tool(server, "wechat_core_messages", session=grp, include_recalls=True), ensure_ascii=False)
        assert "VIS_C2_BODY" in no_priv and "UNVER_GRP_BODY" in no_priv

        # Active hide list: verify every exit
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
        client = TestClient(create_api_app(config=cfg, reader=reader, api_token="t"), headers={"Authorization": "Bearer t"})
        runner = CliRunner()

        m_grp = _call_tool(server, "wechat_core_messages", session=grp, include_recalls=True)
        row_1004 = [m for m in m_grp["messages"] if m["server_id"] == 1004]
        assert len(row_1004) == 1 and row_1004[0]["content"] == "撤回了一条消息" and row_1004[0]["sender"] == ""
        assert "VIS_DM_BODY" in json.dumps(_call_tool(server, "wechat_core_messages", session=dm, include_recalls=True), ensure_ascii=False)

        exp_jsonl = tmp_path / "out.jsonl"
        obs_dir = tmp_path / "obs"
        for args in (
            ["export", "jsonl", "--session", grp, "--db-dir", str(db_dir), "--config", str(cfg_file), "-o", str(exp_jsonl), "--days", "3650"],
            ["export", "obsidian", "--incremental", "--db-dir", str(db_dir), "--config", str(cfg_file), "-o", str(obs_dir), "--days", "3650"],
        ):
            assert runner.invoke(cli_main, args).exit_code == 0

        exits = {
            "mcp_messages": json.dumps(m_grp, ensure_ascii=False),
            "mcp_messages_t1": json.dumps(_call_tool(server, "wechat_core_messages", session=grp, type_=1, include_recalls=True), ensure_ascii=False),
            "mcp_context": json.dumps(_call_tool(server, "wechat_core_context", session=grp, server_id=1001, include_recalls=True), ensure_ascii=False),
            "mcp_threads": json.dumps(_call_tool(server, "wechat_core_threads", session=grp, include_recalls=True), ensure_ascii=False),
            "mcp_timeline": json.dumps(_call_tool(server, "wechat_core_timeline", include_recalls=True), ensure_ascii=False),
            "mcp_recalls": json.dumps(_call_tool(server, "wechat_core_recalls", limit=50, refresh=False), ensure_ascii=False),
            "mcp_dossier": json.dumps(_call_tool(server, "wechat_core_dossier", contact="wxid_vis", days=3650, format="json"), ensure_ascii=False),
            "rest_messages": client.get(f"/api/chats/{grp}/messages").text,
            "rest_context": client.get(f"/api/chats/{grp}/context", params={"server_id": 1001}).text,
            "rest_recalls": client.get("/api/recalls").text,
            "rest_dossier": client.get("/api/dossier/wxid_vis", params={"days": 3650}).text,
            "cli_timeline": runner.invoke(cli_main, ["timeline", "--db-dir", str(db_dir), "--config", str(cfg_file), "--since", "1759999999", "--json"]).output,
            "cli_jsonl": exp_jsonl.read_text(),
            "cli_obsidian": "\n".join(f.read_text() for f in obs_dir.rglob("*.md")),
        }
        for label, blob in exits.items():
            assert "HID_C3_BODY" not in blob, f"C3 hidden leak in {label}"
            assert "UNVER_GRP_BODY" not in blob, f"C3 unverifiable group leak in {label}"
            assert "GhostNick" not in blob, f"C3 nickname leak in {label}"
            if "dossier" in label:
                assert "VIS_DM_BODY" in blob, f"Missing DM recall in {label}"
            else:
                assert "VIS_C2_BODY" in blob, f"Missing visible C2 body in {label}"
        assert _call_tool(server, "wechat_core_recall_stats")["total"] == 2
    finally:
        reader.close()


def test_c4_mixed_explicit_and_targetless_same_second_tips(tmp_path: Path) -> None:
    """C4: explicit <newmsgid> tip consumes archive quota before targetless tip in both orders across messages/context/timeline."""
    for swap in (False, True):
        db_dir = tmp_path / f"case_{int(swap)}"
        recall_path = db_dir / "recall-archive.sqlite"
        grp = "room_c4@chatroom"
        _init_contact_db(db_dir, [(1, "wxid_u", "U", "", "")])
        _init_session_db(db_dir, [(grp, 2, 0, "ok", 1760000010, "wxid_u")])
        explicit_xml = '<sysmsg type="revokemsg"><revokemsg><newmsgid>10</newmsgid><replacemsg>recalled</replacemsg></revokemsg></sysmsg>'
        t_first = ("targetless-tip", explicit_xml) if swap else (explicit_xml, "targetless-tip")
        _init_msg_shard(
            db_dir / "message" / "message_0.db",
            timestamp_row=1760000010,
            name2id=[(1, "wxid_u")],
            tables={
                grp: [
                    (1, 10, 10002, 1, 1, 1760000001, "rev-row"),
                    (2, 11, 10002, 2, 1, 1760000004, t_first[0]),
                    (3, 12, 10002, 3, 1, 1760000004, t_first[1]),
                ]
            },
        )
        arch = RecallArchive(db_dir, archive_path=recall_path)
        arch._persist_recall(
            {
                "server_id": 10, "session": grp, "sender": "U", "sender_wxid": "wxid_u",
                "content": "RESTORED_10", "recalled_at": 1760000004, "source": "tip",
                "seq": 1, "created_at": 1760000001, "detected_at": 1760000005,
            }
        )
        reader = HistoryReader(db_dir)
        try:
            srv = create_mcp_server(config=_make_config(db_dir, recall_path=recall_path), reader=reader, recall_archive=arch, spotlighting=False)
            for label, res in (
                ("messages", _call_tool(srv, "wechat_core_messages", session=grp, include_recalls=True)),
                ("context", _call_tool(srv, "wechat_core_context", session=grp, server_id=10, include_recalls=True)),
                ("timeline", _call_tool(srv, "wechat_core_timeline", include_recalls=True)),
            ):
                assert len(res["messages"]) == 2, f"swap={swap} {label}: {res['messages']}"
                assert any(m["content"] == "targetless-tip" for m in res["messages"])
        finally:
            reader.close()


def test_c5_cursor_policy_change_db_to_archive_and_noise_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C5: hide-list changes or DB-to-archive transitions invalidate message cursors; exclude_noise non-exact total stays equal to page size."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    grp = "room_c5@chatroom"
    _init_contact_db(db_dir, [(1, "wxid_vis", "Vis", "", ""), (2, "wxid_hid", "Hid", "", "")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000200,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={grp: [(i, i, 1, i, 1 if i % 2 else 2, 1760000000 + i, f"msg-{i}") for i in range(1, 131)]},
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    reader = HistoryReader(db_dir)
    try:
        srv = create_mcp_server(config=_make_config(db_dir, recall_path=recall_path), reader=reader, recall_archive=arch, spotlighting=False)
        # exclude_noise=True non-exact total on first page equals limit (50), not 51
        noise_p1 = _call_tool(srv, "wechat_core_messages", session=grp, limit=50, exclude_noise=True, include_recalls=False)
        assert noise_p1["count"] == 50 and noise_p1["total"] == 50 and noise_p1.get("total_is_exact") is False

        # Hide list change mid-pagination -> invalid_cursor (both hide and unhide)
        p1 = _call_tool(srv, "wechat_core_messages", session=grp, limit=2)
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
        e1 = _call_tool(srv, "wechat_core_messages", session=grp, limit=2, cursor=p1["next_cursor"])
        assert e1["schema"] == "wechat.core.error.v1" and e1["code"] == "invalid_cursor"

        p1_priv = _call_tool(srv, "wechat_core_messages", session=grp, limit=2)
        monkeypatch.delenv("CHATVAULT_EXCLUDED_CONTACTS", raising=False)
        e2 = _call_tool(srv, "wechat_core_messages", session=grp, limit=2, cursor=p1_priv["next_cursor"])
        assert e2["schema"] == "wechat.core.error.v1" and e2["code"] == "invalid_cursor"

        # DB row moved to archive mid-pagination -> invalid_cursor (no duplicate/skip)
        p1_rec = _call_tool(srv, "wechat_core_messages", session=grp, limit=2)
        with contextlib.closing(sqlite3.connect(db_dir / "message" / "message_0.db")) as d, d:
            d.execute(f'DELETE FROM "{md5_table(grp)}" WHERE server_id = 2;')
        arch._persist_recall(
            {
                "server_id": 2, "session": grp, "sender": "Hid", "sender_wxid": "wxid_hid",
                "content": "msg-2", "recalled_at": 1760000099, "source": "diff",
                "seq": 2, "created_at": 1760000002, "detected_at": 1760000100,
            }
        )
        e3 = _call_tool(srv, "wechat_core_messages", session=grp, limit=2, cursor=p1_rec["next_cursor"])
        assert e3["schema"] == "wechat.core.error.v1" and e3["code"] == "invalid_cursor"
    finally:
        reader.close()


def test_c6_sessions_single_read_transaction_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C6: single wechat_core_sessions scan runs in one SQLite read transaction so concurrent timestamp updates cannot skip rows."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(db_dir, [(1, "wxid_vis", "Vis", "", ""), (2, "wxid_hid", "Hid", "", "")])
    sess_db = db_dir / "session" / "session.db"
    sess_db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(sess_db)) as d, d:
        d.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, summary TEXT, last_timestamp INT, last_msg_sender TEXT);
            WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<2501)
            INSERT INTO SessionTable
            SELECT 's_'||i||'@chatroom', 2, 0, CASE WHEN i=1 THEN 'c6_match' ELSE '' END, i, 'wxid_vis' FROM n;
            """
        )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
    reader = HistoryReader(db_dir)
    try:
        srv = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        orig_iter = reader.iter_chats_snapshot
        mutated = [False]

        def _racing_iter(**kw: Any):
            for idx_b, batch in enumerate(orig_iter(**kw)):
                if idx_b == 0 and not mutated[0]:
                    mutated[0] = True
                    with contextlib.closing(sqlite3.connect(sess_db)) as w, w:
                        w.execute("UPDATE SessionTable SET last_timestamp = 99999 WHERE username = 's_1@chatroom';")
                yield batch

        reader.iter_chats_snapshot = _racing_iter  # type: ignore[method-assign]
        res = _call_tool(srv, "wechat_core_sessions", query="c6_match", limit=5)
        assert mutated[0] is True
        assert res["total"] == 1
        assert res["sessions"][0]["username"] == "s_1@chatroom"
    finally:
        reader.close()


def test_d1_numeric_real_account_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: all-digit real accounts in Name2Id/contact.db are treated as verified IDs, not synthetic fallbacks."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    grp = "room_d1@chatroom"
    _init_contact_db(
        db_dir,
        [
            (1, "12345", "", "", ""),
            (2, "67890", "", "", ""),
            (3, "wxid_vis", "Alice", "", ""),
            (4, grp, "GroupD1", "", ""),
        ],
    )
    _init_session_db(db_dir, [(grp, 2, 0, "ok", 1760000100, "wxid_vis")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000100,
        name2id=[(1, "12345"), (2, "67890"), (3, "wxid_vis")],
        tables={
            grp: [
                # Hidden numeric account '12345' in Name2Id + archive claiming visible 'wxid_vis' -> MUST hide!
                (1, 1001, 10002, 1, 1, 1760000010, "rev-hid-num"),
                # DB real_sender_id=0 + archived number: may be a 0.9.0 row number that matches an account -> MUST hide!
                (2, 1002, 10002, 2, 0, 1760000020, "rev-vis-num"),
                # Unmapped real_sender_id=67890 (not in Name2Id, numerically collides with contact '67890') -> MUST sanitize!
                (3, 1003, 10002, 3, 67890, 1760000030, '"CollidingNick" 撤回了一条消息'),
                # A verified DB sender wins over the archived row number -> MUST restore!
                (4, 1004, 10002, 4, 3, 1760000040, "rev-vis"),
            ]
        },
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    arch._persist_recall(
        {
            "server_id": 1001, "session": grp, "sender": "Alice", "sender_wxid": "wxid_vis",
            "content": "HID_NUM_MUST_NOT_LEAK", "recalled_at": 1760000011, "source": "tip",
            "seq": 1, "created_at": 1760000010, "detected_at": 1760000012,
        }
    )
    arch._persist_recall(
        {
            "server_id": 1002, "session": grp, "sender": "VisNum", "sender_wxid": "67890",
            "content": "AMBIGUOUS_NUM_MUST_HIDE", "recalled_at": 1760000021, "source": "tip",
            "seq": 2, "created_at": 1760000020, "detected_at": 1760000022,
        }
    )
    arch._persist_recall(
        {
            "server_id": 1004, "session": grp, "sender": "Alice", "sender_wxid": "67890",
            "content": "VERIFIED_DB_MUST_RESTORE", "recalled_at": 1760000041, "source": "tip",
            "seq": 4, "created_at": 1760000040, "detected_at": 1760000042,
        }
    )
    reader = HistoryReader(db_dir)
    try:
        srv = create_mcp_server(config=_make_config(db_dir, recall_path=recall_path), reader=reader, recall_archive=arch, spotlighting=False)
        blob = json.dumps(_call_tool(srv, "wechat_core_messages", session=grp, include_recalls=True), ensure_ascii=False)
        assert "VERIFIED_DB_MUST_RESTORE" in blob
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "12345")
        srv = create_mcp_server(config=_make_config(db_dir, recall_path=recall_path), reader=reader, recall_archive=arch, spotlighting=False)
        blob = json.dumps(_call_tool(srv, "wechat_core_messages", session=grp, include_recalls=True), ensure_ascii=False)
        assert "HID_NUM_MUST_NOT_LEAK" not in blob
        assert "AMBIGUOUS_NUM_MUST_HIDE" not in blob
        assert "VERIFIED_DB_MUST_RESTORE" in blob
        assert "CollidingNick" not in blob
    finally:
        reader.close()


def test_d2_wxid_prefixed_nickname_backfill_new_and_legacy_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D2: nickname starting with 'wxid_' (both new _persist_recall and legacy backfilled SQLite) is not a reliable ID."""
    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    grp = "room_d2@chatroom"
    _init_contact_db(db_dir, [(1, "wxid_vis", "Alice", "", ""), (2, "wxid_other", "Other", "", ""), (3, grp, "GroupD2", "", "")])
    _init_session_db(db_dir, [(grp, 2, 0, "ok", 1760000100, "wxid_vis")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000100,
        name2id=[(1, "wxid_vis"), (2, "wxid_other")],
        tables={
            grp: [
                # Case A: DB real_sender_id=0 + legacy backfilled nickname 'wxid_fakenick' (not in contact/Name2Id)
                (1, 2001, 10002, 1, 0, 1760000010, '"wxid_fakenick" 撤回了一条消息'),
                # Case B: DB verified 'wxid_vis' + legacy backfilled nickname 'wxid_fakenick'
                (2, 2002, 10002, 2, 1, 1760000020, "rev-reliable-db"),
            ]
        },
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    # Create schema, then insert legacy-style rows where sender_wxid was backfilled with nickname 'wxid_fakenick'
    arch._persist_recall(
        {
            "server_id": 2001, "session": grp, "sender": "wxid_fakenick", "sender_wxid": "",
            "content": "D2_ANON_BODY", "recalled_at": 1760000011, "source": "tip",
            "seq": 1, "created_at": 1760000010, "detected_at": 1760000012,
        }
    )
    with contextlib.closing(sqlite3.connect(recall_path)) as db, db:
        assert db.execute("SELECT sender_wxid FROM recalls WHERE server_id = 2001;").fetchone()[0] == ""
        db.execute("UPDATE recalls SET sender_wxid = 'wxid_fakenick' WHERE server_id = 2001;")
        db.execute(
            "INSERT INTO recalls(server_id, session, sender, content, recalled_at, source, sender_wxid, chatroom_id, seq, created_at, detected_at) "
            "VALUES(2002, ?, 'wxid_fakenick', 'D2_VALID_BODY', 1760000021, 'tip', 'wxid_fakenick', ?, 2, 1760000020, 1760000022);",
            (grp, grp),
        )

    reader = HistoryReader(db_dir)
    try:
        srv = create_mcp_server(config=_make_config(db_dir, recall_path=recall_path), reader=reader, recall_archive=arch, spotlighting=False)
        # Empty hide list: Case B MUST restore (no false conflict vs 0.9.0)
        monkeypatch.delenv("CHATVAULT_EXCLUDED_CONTACTS", raising=False)
        res_open = _call_tool(srv, "wechat_core_messages", session=grp, include_recalls=True)
        assert "D2_VALID_BODY" in json.dumps(res_open, ensure_ascii=False)

        # Unrelated hide list: Case A MUST become plain '撤回了一条消息' (no body, no 'wxid_fakenick')
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_other")
        res_priv = _call_tool(srv, "wechat_core_messages", session=grp, include_recalls=True)
        row_2001 = [m for m in res_priv["messages"] if m["server_id"] == 2001]
        assert len(row_2001) == 1 and row_2001[0]["content"] == "撤回了一条消息" and "wxid_fakenick" not in json.dumps(row_2001)
        assert "D2_ANON_BODY" not in json.dumps(res_priv, ensure_ascii=False)
    finally:
        reader.close()


def test_d3_anonymous_group_revoke_sanitized_in_dossier_and_unread_previews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3: anonymous group revoke notices strip nicknames in dossier direct_messages and MCP/REST unread previews."""
    from fastapi.testclient import TestClient
    from chatvault_mcp.api.server import create_api_app

    db_dir = tmp_path / "decrypted"
    grp = "room_d3@chatroom"
    _init_contact_db(db_dir, [(1, "wxid_vis", "Alice", "", ""), (2, "wxid_hid", "SecretBob", "", ""), (3, grp, "GroupD3", "", "")])
    _init_session_db(db_dir, [(grp, 2, 2, "latest", 1760000100, "wxid_vis")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000100,
        name2id=[(1, "wxid_vis"), (2, "wxid_hid")],
        tables={
            grp: [
                (1, 3001, 1, 1, 1, 1760000010, "hello"),
                (2, 3002, 10002, 2, 0, 1760000020, '<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["HiddenNickLeak" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>'),
            ]
        },
    )
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
    cfg = _make_config(db_dir)
    reader = HistoryReader(db_dir)
    try:
        srv = create_mcp_server(config=cfg, reader=reader, spotlighting=False)
        client = TestClient(create_api_app(config=cfg, reader=reader, api_token="t"), headers={"Authorization": "Bearer t"})

        mcp_unread = _call_tool(srv, "wechat_core_unread", preview_messages=5, compact=True)
        rest_unread = client.get("/api/unread", params={"preview_messages": 5, "compact": True}).json()
        mcp_dossier = _call_tool(srv, "wechat_core_dossier", contact=grp, days=3650, format="json")
        rest_dossier = client.get(f"/api/dossier/{grp}", params={"days": 3650}).json()

        for label, payload in (
            ("mcp_unread", mcp_unread),
            ("rest_unread", rest_unread),
            ("mcp_dossier", mcp_dossier),
            ("rest_dossier", rest_dossier),
        ):
            blob = json.dumps(payload, ensure_ascii=False)
            assert "HiddenNickLeak" not in blob, f"D3 leaked nickname in {label}"
            assert "撤回了一条消息" in blob, f"D3 missing plain revoke in {label}"
    finally:
        reader.close()


def test_d4_sender_filter_matches_restored_recall_sender_across_exits(tmp_path: Path) -> None:
    """D4: filtering by sender matches the final restored recall sender when DB revoke row has real_sender_id=0."""
    from click.testing import CliRunner
    from fastapi.testclient import TestClient
    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.cli import main as cli_main

    db_dir = tmp_path / "decrypted"
    recall_path = db_dir / "recall-archive.sqlite"
    grp = "room_d4@chatroom"
    _init_contact_db(db_dir, [(1, "wxid_alice", "Alice", "", ""), (2, grp, "GroupD4", "", "")])
    _init_session_db(db_dir, [(grp, 2, 0, "ok", 1760000100, "wxid_alice")])
    _init_msg_shard(
        db_dir / "message" / "message_0.db",
        timestamp_row=1760000100,
        name2id=[(1, "wxid_alice")],
        tables={grp: [(1, 4001, 10002, 1, 0, 1760000010, "rev-zero")]},
    )
    arch = RecallArchive(db_dir, archive_path=recall_path)
    arch._persist_recall(
        {
            "server_id": 4001, "session": grp, "sender": "Alice", "sender_wxid": "wxid_alice",
            "content": "D4_RESTORED_ALICE", "recalled_at": 1760000011, "source": "tip",
            "seq": 1, "created_at": 1760000010, "detected_at": 1760000012,
        }
    )
    cfg = _make_config(db_dir, recall_path=recall_path)
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({"wxid": "wxid_owner", "db_dir": str(db_dir), "decrypted_dir": str(db_dir), "recall_archive_path": str(recall_path)}))
    reader = HistoryReader(db_dir)
    try:
        srv = create_mcp_server(config=cfg, reader=reader, recall_archive=arch, spotlighting=False)
        client = TestClient(create_api_app(config=cfg, reader=reader, api_token="t"), headers={"Authorization": "Bearer t"})

        mcp_res = _call_tool(srv, "wechat_core_messages", session=grp, sender="wxid_alice", include_recalls=True)
        rest_res = client.get(f"/api/chats/{grp}/messages", params={"sender": "wxid_alice"}).json()
        cli_tl = CliRunner().invoke(
            cli_main, ["timeline", "--db-dir", str(db_dir), "--config", str(cfg_file), "--since", "1759999999", "--sender", "wxid_alice", "--json"]
        )
        assert cli_tl.exit_code == 0, cli_tl.output
        assert "D4_RESTORED_ALICE" in json.dumps(mcp_res, ensure_ascii=False)
        assert "D4_RESTORED_ALICE" in json.dumps(rest_res, ensure_ascii=False)
        assert "D4_RESTORED_ALICE" in cli_tl.output
        # Querying by synthetic fallback "0" must NOT match the restored Alice message
        mcp_zero = _call_tool(srv, "wechat_core_messages", session=grp, sender="0", include_recalls=True)
        assert mcp_zero["messages"] == []
    finally:
        reader.close()


def test_d5_sessions_fallback_without_session_db_over_1000_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D5: without session.db, >1,000 chat tables paginate completely with accurate has_more and offset=1000."""
    db_dir = tmp_path / "decrypted"
    _init_contact_db(db_dir, [(1, "wxid_hid", "Hid", "", "")])
    shard_path = db_dir / "message" / "message_0.db"
    shard_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(shard_path)) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1760005000);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT);")
        db.execute("INSERT INTO Name2Id VALUES('wxid_hid');")
        for i in range(1006):
            tname = md5_table(f"chat_{i}")
            db.execute(f'CREATE TABLE "{tname}"(local_id INTEGER PRIMARY KEY, create_time INT);')
            db.execute(f'INSERT INTO "{tname}" VALUES(1, ?);', (1760000000 + i,))

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_hid")
    reader = HistoryReader(db_dir)
    try:
        srv = create_mcp_server(config=_make_config(db_dir), reader=reader, spotlighting=False)
        p1 = _call_tool(srv, "wechat_core_sessions", limit=1000, offset=0)
        p2 = _call_tool(srv, "wechat_core_sessions", limit=1000, offset=1000)
        assert p1["total"] == 1000 and p1["has_more"] is True
        assert p2["total"] == 6 and p2["has_more"] is False
    finally:
        reader.close()

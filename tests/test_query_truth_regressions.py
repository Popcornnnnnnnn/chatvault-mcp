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
import contextlib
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
        assert res_name["sessions"][0]["summary"] == "[已隐藏]"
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
        [("room_unread@chatroom", 2, 5, "Hidden: secret", 1760000500, "wxid_hidden")],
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

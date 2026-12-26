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

"""Tests for group reply-thread reconstruction (<refermsg>), noise filtering, and MCP/REST/CLI surfaces."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Tuple

from click.testing import CliRunner
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main as cli_main
from chatvault_mcp.db.message_format import (
    extract_reply_to_server_id,
    format_message_for_agent,
    normalize_server_id_str,
)
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.db.threads import (
    classify_noise_reason,
    is_noise_message,
    reconstruct_threads,
)
from chatvault_mcp.mcp.metadata import READ_ONLY_LOCAL, TOOL_ANNOTATIONS
from chatvault_mcp.mcp.server import TOOL_REQUIRED, create_mcp_server
from chatvault_mcp.privacy import PrivacyPolicy
from tests.conftest import TEST_API_TOKEN, authenticated_api_client

# 64-bit server IDs exceeding IEEE-754 Number.MAX_SAFE_INTEGER (9007199254740991)
SID_OUT_OF_WINDOW = 8765432109876543001
SID_T1_ROOT = 8765432109876543101
SID_T1_REPLY1 = 8765432109876543102
SID_T1_REPLY2 = 8765432109876543103
SID_T2_ROOT = 8765432109876543201
SID_T2_REPLY1 = 8765432109876543202
SID_EXT_REPLY1 = 8765432109876543301
SID_EXT_REPLY2 = 8765432109876543302
SID_EXT_REPLY3 = 8765432109876543303
SID_HIDDEN_ROOT = 8765432109876543901
SID_REPLY_TO_HIDDEN = 8765432109876543902


def _quote_xml(
    title: str,
    *,
    svrid: int | str,
    quoted_content: str,
    displayname: str = "Alice",
    fromusr: str = "1001@chatroom",
    chatusr: str = "wxid_alice",
    q_type: int = 1,
    prefix_sender: str = "",
) -> str:
    xml = (
        f"<msg><appmsg><title>{title}</title><type>57</type>"
        f"<refermsg><type>{q_type}</type><svrid>{svrid}</svrid>"
        f"<fromusr>{fromusr}</fromusr><chatusr>{chatusr}</chatusr>"
        f"<displayname>{displayname}</displayname>"
        f"<content>{quoted_content}</content></refermsg></appmsg></msg>"
    )
    return f"{prefix_sender}:\n{xml}" if prefix_sender else xml


def _red_packet_xml(memo: str = "恭喜发财", app_type: int = 2001) -> str:
    return (
        f"<msg><appmsg><type>{app_type}</type>"
        f"<wcpayinfo><pay_memo>{memo}</pay_memo></wcpayinfo></appmsg></msg>"
    )


def _build_group_db(
    tmp_path: Path,
    *,
    room_id: str = "1001@chatroom",
    rows: List[Tuple[int, int, int, int, int, int, str]],
) -> Path:
    """Create a synthetic decrypted storage directory with contacts, session, and message shard.

    Each tuple in *rows* is ``(local_id, server_id, local_type, sort_seq, sender_id, create_time, content)``.
    Sender IDs: 1=wxid_alice, 2=wxid_bob, 3=wxid_charlie, 4=wxid_test_hidden.
    """
    db_dir = tmp_path / "decrypted"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute(
            "CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT, tags TEXT);"
        )
        db.execute(
            "INSERT INTO contact VALUES(1, 'wxid_alice', 'alice_a', 'Alice', 'Alice', '');"
        )
        db.execute(
            "INSERT INTO contact VALUES(2, 'wxid_bob', 'bob_a', 'Bob', 'Bob', '');"
        )
        db.execute(
            "INSERT INTO contact VALUES(3, 'wxid_charlie', 'charlie_a', 'Charlie', 'Charlie', '');"
        )
        db.execute(
            "INSERT INTO contact VALUES(4, 'wxid_test_hidden', 'hidden_a', 'Secret Member', 'Secret Member', 'private');"
        )
        db.execute(
            "INSERT INTO contact VALUES(5, ?, '', 'Eng Group', 'Eng Group', '');",
            (room_id,),
        )
        db.commit()

    last_ts = max((r[5] for r in rows), default=1710000000)
    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as db, db:
        db.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        db.execute(
            "INSERT INTO SessionTable VALUES(?, 2, 0, 'Latest group update', ?, 'wxid_alice');",
            (room_id, last_ts),
        )
        db.commit()

    tname = md5_table(room_id)
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1709990000);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(2, 'wxid_bob', 0);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(3, 'wxid_charlie', 0);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(4, 'wxid_test_hidden', 0);")
        db.execute(
            f"""
            CREATE TABLE "{tname}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
            """
        )
        for lid, sid, ltype, seq, sender_id, ts, content in rows:
            db.execute(
                f'INSERT INTO "{tname}" VALUES(?, ?, ?, ?, ?, ?, 2, "", ?, NULL, 0, 0);',
                (lid, sid, ltype, seq, sender_id, ts, content),
            )
        db.commit()

    return db_dir


# ---------------------------------------------------------------------------
# 1. XML <refermsg> normalization & 64-bit precision
# ---------------------------------------------------------------------------


def test_normalize_server_id_str_and_refermsg_64bit_precision() -> None:
    large = "8765432109876543211"
    assert normalize_server_id_str(int(large)) == large
    assert normalize_server_id_str(f"  00{large}  ") == large
    assert normalize_server_id_str(0) is None
    assert normalize_server_id_str(-5) is None
    assert normalize_server_id_str(True) is None
    assert normalize_server_id_str("not-a-number") is None

    xml = _quote_xml(
        "Ship it today",
        svrid=large,
        quoted_content="Ready for release?",
        displayname="Alice",
        fromusr="1001@chatroom",
        chatusr="wxid_alice",
        prefix_sender="wxid_bob",
    )
    assert extract_reply_to_server_id(xml, sender_wxid="wxid_bob") == large

    fmt = format_message_for_agent(xml, 49, 57, sender_wxid="wxid_bob")
    assert fmt["kind"] == "quote_reply"
    assert fmt["reply_to_server_id"] == large
    assert fmt["quoted"]["server_id_str"] == large
    assert fmt["quoted"]["server_id"] == int(large)
    assert fmt["quoted"]["sender_wxid"] == "wxid_alice"


def test_reader_attaches_reply_to_server_id_preserving_compact_false_default(tmp_path: Path) -> None:
    xml = _quote_xml(
        "Sounds good",
        svrid=SID_T1_ROOT,
        quoted_content="Deploy at 5pm?",
        prefix_sender="wxid_bob",
    )
    db_dir = _build_group_db(
        tmp_path,
        rows=[
            (1, SID_T1_ROOT, 1, 1, 1, 1710000100, "Deploy at 5pm?"),
            (2, SID_T1_REPLY1, 49, 2, 2, 1710000120, xml),
        ],
    )
    with HistoryReader(db_dir) as reader:
        raw_res = reader.get_messages("1001@chatroom", compact=False)
        msgs = raw_res["messages"]
        assert "reply_to_server_id" not in msgs[0]
        assert msgs[1]["reply_to_server_id"] == str(SID_T1_ROOT)
        # compact=False keeps raw XML content unchanged
        assert "<refermsg>" in msgs[1]["content"]
        assert "quoted" not in msgs[1]

        compact_res = reader.get_messages("1001@chatroom", compact=True)
        c_msgs = compact_res["messages"]
        assert c_msgs[1]["reply_to_server_id"] == str(SID_T1_ROOT)
        assert c_msgs[1]["quoted"]["server_id_str"] == str(SID_T1_ROOT)
        assert "[回复 Alice: Deploy at 5pm?] Sounds good" == c_msgs[1]["content"]


# ---------------------------------------------------------------------------
# 2. Noise classification unit tests
# ---------------------------------------------------------------------------


def test_noise_classification_conservative_rules() -> None:
    # Noise cases
    assert classify_noise_reason({"type": 47, "content": "<msg><emoji/></msg>"}) == "sticker"
    assert classify_noise_reason({"type": 10000, "content": "Alice invited Bob"}) == "system_notice"
    assert classify_noise_reason({"type": 10002, "content": "<sysmsg/>"}) == "system_notice"
    assert (
        classify_noise_reason({"type": 49, "sub_type": 2001, "content": _red_packet_xml()})
        == "red_packet_or_transfer"
    )
    assert (
        classify_noise_reason({"type": 49, "content": _red_packet_xml(app_type=2000)})
        == "red_packet_or_transfer"
    )
    assert (
        classify_noise_reason({"type": 49, "content_kind": "transfer_or_red_packet", "content": "[转账/红包]"})
        == "red_packet_or_transfer"
    )

    for ack in ("+1", "收到", "好的！", "ok", "LGTM", "👍", "👍👍", "[强]", "[玫瑰][强]", "wxid_bob:\n收到"):
        assert is_noise_message({"type": 1, "content": ack}) is True, f"Expected noise for {ack!r}"
        assert is_noise_message({"type": 1, "content": ack}, include_acks=False) is False

    # Substantive content MUST NEVER be dropped
    substantive = [
        {"type": 1, "content": "好的，明天下午3点评审架构"},
        {"type": 1, "content": "ok?"},
        {"type": 1, "content": "收到，请看 https://example.com/spec"},
        {"type": 1, "content": "@Alice 收到"},
        {"type": 1, "content": "我们需要修复数据库死锁问题"},
        {"type": 3, "content": "[图片 800x600]", "content_kind": "image"},
        {"type": 49, "sub_type": 6, "content": "[文件] report.pdf", "content_kind": "file"},
        {
            "type": 49,
            "sub_type": 57,
            "content": _quote_xml("+1", svrid=SID_T1_ROOT, quoted_content="Ship?"),
            "reply_to_server_id": str(SID_T1_ROOT),
        },
        # Restored recalls must never be dropped as noise
        {"type": 10002, "content": "Original recalled message", "restored_from_recall": True},
    ]
    for msg in substantive:
        assert is_noise_message(msg) is False, f"Substantive message misclassified as noise: {msg}"


# ---------------------------------------------------------------------------
# 3. Union-Find reply chains, out-of-window parents, interleaved topics, cycles
# ---------------------------------------------------------------------------


def test_reconstruct_threads_multihop_interleaved_and_out_of_window() -> None:
    messages: List[Dict[str, Any]] = [
        # Interleaved Topic 1 (3-hop chain) and Topic 2 (2-hop chain)
        {
            "local_id": 1,
            "server_id": SID_T1_ROOT,
            "type": 1,
            "create_time": 1710000100,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "content": "Topic 1: database migration plan",
        },
        {
            "local_id": 2,
            "server_id": SID_T2_ROOT,
            "type": 1,
            "create_time": 1710000105,
            "sender": "Bob",
            "sender_wxid": "wxid_bob",
            "content": "Topic 2: frontend release notes",
        },
        {
            "local_id": 3,
            "server_id": SID_T1_REPLY1,
            "type": 49,
            "create_time": 1710000110,
            "sender": "Charlie",
            "sender_wxid": "wxid_charlie",
            "content": _quote_xml("Migration looks solid", svrid=SID_T1_ROOT, quoted_content="Topic 1"),
        },
        {
            "local_id": 4,
            "server_id": SID_T2_REPLY1,
            "type": 49,
            "create_time": 1710000115,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "content": _quote_xml("Updated changelog", svrid=SID_T2_ROOT, quoted_content="Topic 2"),
        },
        {
            "local_id": 5,
            "server_id": SID_T1_REPLY2,
            "type": 49,
            "create_time": 1710000120,
            "sender": "Bob",
            "sender_wxid": "wxid_bob",
            "content": _quote_xml("Running dry-run now", svrid=SID_T1_REPLY1, quoted_content="Migration looks solid"),
        },
        # Out-of-window parent with two sibling replies + a nested reply (depth=2)
        {
            "local_id": 6,
            "server_id": SID_EXT_REPLY1,
            "type": 49,
            "create_time": 1710000200,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "content": _quote_xml("First follow-up", svrid=SID_OUT_OF_WINDOW, quoted_content="Yesterday's RFC"),
        },
        {
            "local_id": 7,
            "server_id": SID_EXT_REPLY2,
            "type": 49,
            "create_time": 1710000210,
            "sender": "Bob",
            "sender_wxid": "wxid_bob",
            "content": _quote_xml("Second follow-up", svrid=SID_OUT_OF_WINDOW, quoted_content="Yesterday's RFC"),
        },
        {
            "local_id": 8,
            "server_id": SID_EXT_REPLY3,
            "type": 49,
            "create_time": 1710000220,
            "sender": "Charlie",
            "sender_wxid": "wxid_charlie",
            "content": _quote_xml("Agree with Alice", svrid=SID_EXT_REPLY1, quoted_content="First follow-up"),
        },
        # Unquoted discussion cluster (within 300s) + separate unquoted message after big gap
        {
            "local_id": 9,
            "server_id": 1009,
            "type": 1,
            "create_time": 1710001000,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "content": "Standup starting in 5 mins",
        },
        {
            "local_id": 10,
            "server_id": 1010,
            "type": 1,
            "create_time": 1710001060,
            "sender": "Bob",
            "sender_wxid": "wxid_bob",
            "content": "Joining with metrics dashboard",
        },
        {
            "local_id": 11,
            "server_id": 1011,
            "type": 1,
            "create_time": 1710005000,
            "sender": "Charlie",
            "sender_wxid": "wxid_charlie",
            "content": "Evening deployment completed cleanly",
        },
    ]

    res1 = reconstruct_threads(messages, session="1001@chatroom", time_gap_seconds=300)
    res2 = reconstruct_threads(list(reversed(messages)), session="1001@chatroom", time_gap_seconds=300)

    # Deterministic regardless of input order
    assert [t["thread_id"] for t in res1["threads"]] == [t["thread_id"] for t in res2["threads"]]
    assert res1["total_threads"] == 5

    by_root = {t["root_server_id"]: t for t in res1["threads"]}

    # Topic 1: 3-hop chain cleanly separated from interleaved Topic 2
    t1 = by_root[str(SID_T1_ROOT)]
    assert t1["kind"] == "reply_chain"
    assert t1["root_in_window"] is True
    assert t1["message_count"] == 3
    assert t1["reply_depth"] == 2
    assert t1["participants"] == ["Alice", "Charlie", "Bob"]
    assert [m["server_id_str"] for m in t1["messages"]] == [
        str(SID_T1_ROOT),
        str(SID_T1_REPLY1),
        str(SID_T1_REPLY2),
    ]

    # Topic 2: 2-hop chain
    t2 = by_root[str(SID_T2_ROOT)]
    assert t2["kind"] == "reply_chain"
    assert t2["root_in_window"] is True
    assert t2["message_count"] == 2
    assert t2["reply_depth"] == 1

    # Out-of-window parent clusters all 3 messages with root_in_window=False
    t_ext = by_root[str(SID_OUT_OF_WINDOW)]
    assert t_ext["kind"] == "reply_chain"
    assert t_ext["root_in_window"] is False
    assert t_ext["message_count"] == 3
    assert t_ext["reply_depth"] == 2
    assert set(t_ext["participants"]) == {"Alice", "Bob", "Charlie"}

    # Time-window unquoted clusters
    t_standup = by_root["1009"]
    assert t_standup["kind"] == "time_window"
    assert t_standup["message_count"] == 2
    t_evening = by_root["1011"]
    assert t_evening["kind"] == "time_window"
    assert t_evening["message_count"] == 1

    # Activity sort puts largest threads first
    res_act = reconstruct_threads(messages, session="1001@chatroom", sort_by="activity")
    assert res_act["threads"][0]["message_count"] == 3

    # Disabling time_gap_seconds splits unquoted messages into singletons
    res_no_gap = reconstruct_threads(messages, session="1001@chatroom", time_gap_seconds=0)
    assert res_no_gap["total_threads"] == 6


def test_reconstruct_threads_cycle_safety() -> None:
    cyclic = [
        {
            "local_id": 1,
            "server_id": 5001,
            "type": 49,
            "create_time": 1710000100,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "content": "A",
            "reply_to_server_id": "5002",
        },
        {
            "local_id": 2,
            "server_id": 5002,
            "type": 49,
            "create_time": 1710000105,
            "sender": "Bob",
            "sender_wxid": "wxid_bob",
            "content": "B",
            "reply_to_server_id": "5001",
        },
    ]
    res = reconstruct_threads(cyclic, session="1001@chatroom")
    assert res["thread_count"] == 1
    assert res["threads"][0]["message_count"] == 2


# ---------------------------------------------------------------------------
# 4. Pagination + exclude_noise across MCP messages, timeline, and REST
# ---------------------------------------------------------------------------


def test_exclude_noise_pagination_fullness_and_counts_mcp_rest_timeline(tmp_path: Path) -> None:
    """Interleaved 6 signal + 6 noise messages must fill requested page sizes accurately."""
    rows = [
        (1, 2001, 47, 1, 1, 1710000010, "<msg><emoji/></msg>"),  # noise 1: sticker
        (2, 2002, 1, 2, 1, 1710000020, "Signal message one"),
        (3, 2003, 10000, 3, 1, 1710000030, "Alice invited Bob to the group"),  # noise 2: system
        (4, 2004, 1, 4, 2, 1710000040, "Signal message two"),
        (5, 2005, 1, 5, 3, 1710000050, "+1"),  # noise 3: ack
        (6, 2006, 1, 6, 1, 1710000060, "Signal message three"),
        (7, 2007, 49, 7, 2, 1710000070, _red_packet_xml("新年快乐")),  # noise 4: red packet
        (8, 2008, 1, 8, 2, 1710000080, "Signal message four"),
        (9, 2009, 1, 9, 3, 1710000090, "收到"),  # noise 5: ack
        (10, 2010, 1, 10, 3, 1710000100, "Signal message five"),
        (11, 2011, 1, 11, 1, 1710000110, "[强]"),  # noise 6: WeChat emoji ack
        (12, 2012, 1, 12, 1, 1710000120, "Signal message six"),
        # Trailing burst of 4 stickers to stress latest=True
        (13, 2013, 47, 13, 2, 1710000130, "<msg><emoji/></msg>"),  # noise 7
        (14, 2014, 47, 14, 3, 1710000140, "<msg><emoji/></msg>"),  # noise 8
        (15, 2015, 1, 15, 2, 1710000150, "👍"),  # noise 9
        (16, 2016, 10000, 16, 1, 1710000160, "Bob changed group name"),  # noise 10
    ]
    db_dir = _build_group_db(tmp_path, rows=rows)

    with HistoryReader(db_dir) as reader:
        mcp = create_mcp_server(reader=reader)

        # Default exclude_noise=False returns raw page untouched
        raw_p1 = mcp.call_tool_sync("wechat_core_messages", {"session": "1001@chatroom", "limit": 4})
        assert raw_p1["count"] == 4
        assert "filtered_noise_count" not in raw_p1

        # MCP cursor pagination with exclude_noise=True preserves full limit=3 per page
        p1 = mcp.call_tool_sync(
            "wechat_core_messages",
            {"session": "1001@chatroom", "limit": 3, "exclude_noise": True},
        )
        assert p1["count"] == 3
        assert p1["has_more"] is True
        assert isinstance(p1["next_cursor"], str) and p1["next_cursor"].startswith("mc1_")
        assert [m["content"] for m in p1["messages"]] == [
            "Signal message one",
            "Signal message two",
            "Signal message three",
        ]
        assert p1["filtered_noise_count"] == p1["filtered_count"] == 3

        p2 = mcp.call_tool_sync(
            "wechat_core_messages",
            {
                "session": "1001@chatroom",
                "limit": 3,
                "cursor": p1["next_cursor"],
                "exclude_noise": True,
            },
        )
        assert p2["count"] == 3
        assert p2["has_more"] is False
        assert p2["next_cursor"] is None
        assert [m["content"] for m in p2["messages"]] == [
            "Signal message four",
            "Signal message five",
            "Signal message six",
        ]
        # Page 1 + Page 2 filtered_noise_count sums to exact total noise (10) with zero double-counting
        assert p1["filtered_noise_count"] + p2["filtered_noise_count"] == 10

        # MCP latest=True with trailing noise burst still returns full limit=3 newest signal messages
        latest_res = mcp.call_tool_sync(
            "wechat_core_messages",
            {"session": "1001@chatroom", "limit": 3, "latest": True, "order": "asc", "exclude_noise": True},
        )
        assert latest_res["count"] == 3
        assert latest_res["has_more"] is True
        assert [m["content"] for m in latest_res["messages"]] == [
            "Signal message four",
            "Signal message five",
            "Signal message six",
        ]
        assert latest_res["filtered_noise_count"] == 6  # 4 trailing + 2 between four..six

        # MCP wechat_core_timeline cursor pagination with exclude_noise=True
        tl1 = mcp.call_tool_sync(
            "wechat_core_timeline",
            {"limit": 3, "order": "desc", "exclude_noise": True},
        )
        assert tl1["count"] == 3
        assert tl1["has_more"] is True
        assert [m["content"] for m in tl1["messages"]] == [
            "Signal message six",
            "Signal message five",
            "Signal message four",
        ]
        assert tl1["filtered_noise_count"] == tl1["filtered_count"] == 6

        tl2 = mcp.call_tool_sync(
            "wechat_core_timeline",
            {"limit": 3, "order": "desc", "cursor": tl1["next_cursor"], "exclude_noise": True},
        )
        assert tl2["count"] == 3
        assert tl2["has_more"] is False
        assert [m["content"] for m in tl2["messages"]] == [
            "Signal message three",
            "Signal message two",
            "Signal message one",
        ]
        assert tl1["filtered_noise_count"] + tl2["filtered_noise_count"] == 10

        # REST GET /api/chats/{username}/messages with exclude_noise=true
        app = create_api_app(reader=reader, api_token=TEST_API_TOKEN)
        client = authenticated_api_client(app)

        r1 = client.get("/api/chats/1001@chatroom/messages?limit=3&offset=0&exclude_noise=true")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["count"] == 3
        assert d1["has_more"] is True
        assert [m["content"] for m in d1["messages"]] == [
            "Signal message one",
            "Signal message two",
            "Signal message three",
        ]

        r2 = client.get("/api/chats/1001@chatroom/messages?limit=3&offset=3&exclude_noise=true")
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["count"] == 3
        assert d2["has_more"] is False
        assert [m["content"] for m in d2["messages"]] == [
            "Signal message four",
            "Signal message five",
            "Signal message six",
        ]
        assert d1["filtered_noise_count"] + d2["filtered_noise_count"] == 10


# ---------------------------------------------------------------------------
# 5. PrivacyPolicy zero-leak enforcement on threads and quoted replies
# ---------------------------------------------------------------------------


def test_privacy_policy_zero_leak_on_excluded_sender_and_quoted_refermsg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Excluded senders must never leak via participants, root_server_id, or quoted snippets."""
    quote_of_hidden = _quote_xml(
        "I saw that update",
        svrid=SID_HIDDEN_ROOT,
        quoted_content="TOP_SECRET_BUDGET_999",
        displayname="Secret Member",
        fromusr="1001@chatroom",
        chatusr="wxid_test_hidden",
        prefix_sender="wxid_bob",
    )
    rows = [
        (1, SID_T1_ROOT, 1, 1, 1, 1710000100, "Public discussion root"),
        (
            2,
            SID_T1_REPLY1,
            49,
            2,
            2,
            1710000120,
            _quote_xml("Public reply", svrid=SID_T1_ROOT, quoted_content="Public discussion root"),
        ),
        # Excluded member message + noise from excluded member
        (3, SID_HIDDEN_ROOT, 1, 3, 4, 1710000200, "TOP_SECRET_BUDGET_999"),
        (4, 8765432109876543903, 47, 4, 4, 1710000210, "<msg><emoji/></msg>"),
        # Visible member quoting the excluded member via <chatusr>
        (5, SID_REPLY_TO_HIDDEN, 49, 5, 2, 1710000220, quote_of_hidden),
    ]
    db_dir = _build_group_db(tmp_path, rows=rows)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_test_hidden")

    # Unit check: PrivacyPolicy scrubs chatusr-based <refermsg> and pops reply_to_server_id
    policy = PrivacyPolicy(excluded_contacts=("wxid_test_hidden",))
    scrubbed = policy.filter_message(
        {
            "session": "1001@chatroom",
            "sender": "Bob",
            "sender_wxid": "wxid_bob",
            "content": quote_of_hidden,
            "reply_to_server_id": str(SID_HIDDEN_ROOT),
        }
    )
    assert scrubbed is not None
    assert "reply_to_server_id" not in scrubbed
    assert "TOP_SECRET_BUDGET_999" not in scrubbed["content"]
    assert "<refermsg/>" in scrubbed["content"]

    with HistoryReader(db_dir) as reader:
        mcp = create_mcp_server(reader=reader)
        res = mcp.call_tool_sync(
            "wechat_core_threads",
            {"session": "1001@chatroom", "exclude_noise": True},
        )
        serialized = json.dumps(res, ensure_ascii=False)

        assert "wxid_test_hidden" not in serialized
        assert "Secret Member" not in serialized
        assert "TOP_SECRET_BUDGET_999" not in serialized
        assert str(SID_HIDDEN_ROOT) not in serialized
        # Excluded sender's sticker must NOT be counted as filtered noise
        assert res["filtered_noise_count"] == 0

        # Bob's visible message survives with redacted quote prefix and no leaked parent link
        all_msgs = [m for t in res["threads"] for m in t["messages"]]
        bob_msg = next(m for m in all_msgs if m["server_id_str"] == str(SID_REPLY_TO_HIDDEN))
        assert "reply_to_server_id" not in bob_msg
        assert "quoted" not in bob_msg

        # Excluded group session returns excluded=True on both MCP and REST
        monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", "1001@chatroom")
        excl_mcp = mcp.call_tool_sync("wechat_core_threads", {"session": "1001@chatroom"})
        assert excl_mcp["excluded"] is True
        assert excl_mcp["threads"] == []

        app = create_api_app(reader=reader, api_token=TEST_API_TOKEN)
        client = authenticated_api_client(app)
        excl_rest = client.get("/api/chats/1001@chatroom/threads")
        assert excl_rest.status_code == 200
        assert excl_rest.json()["excluded"] is True
        assert excl_rest.json()["threads"] == []


# ---------------------------------------------------------------------------
# 6. MCP tool contract, REST /threads, and CLI `threads` command
# ---------------------------------------------------------------------------


def test_mcp_rest_and_cli_threads_end_to_end(tmp_path: Path) -> None:
    assert TOOL_ANNOTATIONS["wechat_core_threads"] == READ_ONLY_LOCAL
    assert TOOL_REQUIRED["wechat_core_threads"] == ["session"]

    rows = [
        (1, SID_T1_ROOT, 1, 1, 1, 1710000100, "Launch checklist review"),
        (2, 3002, 47, 2, 2, 1710000105, "<msg><emoji/></msg>"),
        (
            3,
            SID_T1_REPLY1,
            49,
            3,
            2,
            1710000120,
            _quote_xml("Checklist verified", svrid=SID_T1_ROOT, quoted_content="Launch checklist review"),
        ),
        (4, 3004, 1, 4, 3, 1710000130, "收到"),
        (5, SID_T2_ROOT, 1, 5, 3, 1710000500, "New incident triage"),
    ]
    db_dir = _build_group_db(tmp_path, rows=rows)

    with HistoryReader(db_dir) as reader:
        # MCP
        mcp = create_mcp_server(reader=reader)
        mcp_res = mcp.call_tool_sync(
            "wechat_core_threads",
            {"session": "1001@chatroom", "exclude_noise": True, "limit": 10},
        )
        assert mcp_res["schema"] == "wechat.core.v1"
        assert mcp_res["filtered_noise_count"] == 2
        assert mcp_res["thread_count"] == 2
        assert mcp_res["threads"][0]["root_server_id"] == str(SID_T2_ROOT)  # most recent first
        assert mcp_res["threads"][1]["root_server_id"] == str(SID_T1_ROOT)
        assert mcp_res["threads"][1]["reply_depth"] == 1

        # REST
        app = create_api_app(reader=reader, api_token=TEST_API_TOKEN)
        client = authenticated_api_client(app)
        rest_res = client.get("/api/chats/1001@chatroom/threads?exclude_noise=true&limit=10")
        assert rest_res.status_code == 200
        rest_data = rest_res.json()
        assert rest_data["thread_count"] == 2
        assert rest_data["filtered_noise_count"] == 2
        assert rest_data["threads"][1]["thread_id"] == mcp_res["threads"][1]["thread_id"]

    # CLI JSON + human-readable text + --since filter
    runner = CliRunner()
    cli_json = runner.invoke(
        cli_main,
        [
            "threads",
            "1001@chatroom",
            "--db-dir",
            str(db_dir),
            "--since",
            "1710000000",
            "--limit",
            "5",
            "--exclude-noise",
            "--json",
        ],
    )
    assert cli_json.exit_code == 0, cli_json.output
    parsed = json.loads(cli_json.output)
    assert parsed["thread_count"] == 2
    assert parsed["filtered_noise_count"] == 2
    assert parsed["threads"][1]["root_server_id"] == str(SID_T1_ROOT)

    cli_text = runner.invoke(
        cli_main,
        [
            "threads",
            "Eng Group",
            "--db-dir",
            str(db_dir),
            "--exclude-noise",
        ],
    )
    assert cli_text.exit_code == 0, cli_text.output
    assert "Launch checklist review" in cli_text.output
    assert "filtered_noise=2" in cli_text.output

    # CLI timeline --exclude-noise
    tl_cli = runner.invoke(
        cli_main,
        ["timeline", "--db-dir", str(db_dir), "--exclude-noise", "--json"],
    )
    assert tl_cli.exit_code == 0, tl_cli.output
    tl_parsed = json.loads(tl_cli.output)
    assert tl_parsed["count"] == 3
    assert tl_parsed["filtered_noise_count"] == 2


def test_nested_refermsg_zero_leak_across_raw_xml_and_compact_formatting() -> None:
    """3-level nested <refermsg> (C -> B -> excluded A) must never leak A in raw XML or compact mode."""
    import html as _html

    from chatvault_mcp.db.message_format import format_message_for_agent
    from chatvault_mcp.privacy import PrivacyPolicy

    policy = PrivacyPolicy(excluded_contacts=("wxid_hidden_a",))
    meta_map = {
        "wxid_hidden_a": {"username": "wxid_hidden_a", "display_name": "SecretAlice", "nick_name": "SecretAlice"},
        "wxid_visible_b": {"username": "wxid_visible_b", "display_name": "Bob", "nick_name": "Bob"},
        "wxid_visible_c": {"username": "wxid_visible_c", "display_name": "Carol", "nick_name": "Carol"},
    }
    name_index = policy.build_name_meta_index(meta_map)

    # Inner quote: B quoting excluded A
    inner_b_xml = (
        "<msg><appmsg><type>57</type><title>Bob reply</title>"
        "<refermsg><type>1</type><svrid>9001</svrid>"
        "<fromusr>1001@chatroom</fromusr><chatusr>wxid_hidden_a</chatusr>"
        "<displayname>SecretAlice</displayname>"
        "<content>TOP_SECRET_A_PAYLOAD</content></refermsg></appmsg></msg>"
    )
    # Outer quote: C quoting B (WeChat sets refermsg <type>49</type> for quoted appmsg and HTML-escapes inner XML)
    outer_c_escaped = (
        "<msg><appmsg><type>57</type><title>Carol followup</title>"
        "<refermsg><type>49</type><svrid>9002</svrid>"
        "<fromusr>1001@chatroom</fromusr><chatusr>wxid_visible_b</chatusr>"
        "<displayname>Bob</displayname>"
        f"<content>{_html.escape(inner_b_xml)}</content></refermsg></appmsg></msg>"
    )

    # 1. Raw XML (compact=False) must scrub the entire <refermsg> block and reply_to_server_id
    scrubbed_raw = policy.filter_message(
        {
            "session": "1001@chatroom",
            "sender": "wxid_visible_c",
            "content": outer_c_escaped,
            "reply_to_server_id": "9002",
        },
        session_meta_map=meta_map,
        _name_index=name_index,
    )
    assert scrubbed_raw is not None
    assert "<refermsg/>" in scrubbed_raw["content"]
    assert "TOP_SECRET_A_PAYLOAD" not in scrubbed_raw["content"]
    assert "SecretAlice" not in scrubbed_raw["content"]
    assert "wxid_hidden_a" not in scrubbed_raw["content"]
    assert "reply_to_server_id" not in scrubbed_raw
    assert "Carol followup" in scrubbed_raw["content"]

    # 2. Double-escaped 3-level nested <refermsg> (&amp;lt;refermsg&amp;gt;) also scrubbed
    double_escaped = (
        "<msg><appmsg><type>57</type><title>Dave followup</title>"
        "<refermsg><type>57</type><svrid>9003</svrid>"
        "<fromusr>1001@chatroom</fromusr><chatusr>wxid_visible_c</chatusr>"
        "<displayname>Carol</displayname>"
        f"<content>{_html.escape(_html.escape(inner_b_xml))}</content></refermsg></appmsg></msg>"
    )
    scrubbed_double = policy.filter_message(
        {"session": "1001@chatroom", "sender": "wxid_visible_c", "content": double_escaped},
        session_meta_map=meta_map,
        _name_index=name_index,
    )
    assert scrubbed_double is not None
    assert "<refermsg/>" in scrubbed_double["content"]
    assert "TOP_SECRET_A_PAYLOAD" not in scrubbed_double["content"]
    assert "wxid_hidden_a" not in scrubbed_double["content"]

    # 3. Literal (unescaped) nested <refermsg> blocks are matched completely via balanced tags
    literal_nested = (
        "<msg><appmsg><type>57</type><title>Literal followup</title>"
        "<refermsg><chatusr>wxid_visible_b</chatusr><displayname>Bob</displayname>"
        "<content><refermsg><chatusr>wxid_hidden_a</chatusr><displayname>SecretAlice</displayname>"
        "<content>TOP_SECRET_A_PAYLOAD</content></refermsg>Bob text</content>"
        "</refermsg></appmsg></msg>"
    )
    scrubbed_literal = policy.filter_message(
        {"session": "1001@chatroom", "sender": "wxid_visible_c", "content": literal_nested},
        session_meta_map=meta_map,
        _name_index=name_index,
    )
    assert scrubbed_literal is not None
    assert scrubbed_literal["content"].count("<refermsg/>") == 1
    assert "</refermsg>" not in scrubbed_literal["content"]
    assert "TOP_SECRET_A_PAYLOAD" not in scrubbed_literal["content"]
    assert "SecretAlice" not in scrubbed_literal["content"]

    # 4. Compact formatting (depth >= 1) never re-inlines grand-quoted A's text into C's summary
    fmt = format_message_for_agent(outer_c_escaped, 49, 57)
    assert "TOP_SECRET_A_PAYLOAD" not in fmt["text"]
    assert "SecretAlice" not in fmt["text"]
    assert "Bob reply" in fmt["text"]
    assert "Carol followup" in fmt["text"]
    assert "TOP_SECRET_A_PAYLOAD" not in fmt["quoted"]["content"]

    # 5. Pre-formatted compact string containing nested [回复 SecretAlice: ...] is also scrubbed
    scrubbed_pre = policy.filter_message(
        {
            "session": "1001@chatroom",
            "sender": "wxid_visible_c",
            "content": "[回复 Bob: [回复 SecretAlice: TOP_SECRET_A_PAYLOAD] Bob reply] Carol followup",
            "quoted": {
                "sender": "Bob",
                "sender_wxid": "wxid_visible_b",
                "content": "[回复 SecretAlice: TOP_SECRET_A_PAYLOAD] Bob reply",
            },
        },
        session_meta_map=meta_map,
        _name_index=name_index,
    )
    assert scrubbed_pre is not None
    assert "quoted" not in scrubbed_pre
    assert "TOP_SECRET_A_PAYLOAD" not in scrubbed_pre["content"]
    assert "SecretAlice" not in scrubbed_pre["content"]
    assert "Carol followup" in scrubbed_pre["content"]

    # 6. Non-excluded 3-level nested quote remains intact
    inner_safe = inner_b_xml.replace("wxid_hidden_a", "wxid_visible_c").replace("SecretAlice", "Carol")
    outer_safe = (
        "<msg><appmsg><type>57</type><title>Safe followup</title>"
        "<refermsg><type>57</type><svrid>9005</svrid>"
        "<fromusr>1001@chatroom</fromusr><chatusr>wxid_visible_b</chatusr>"
        "<displayname>Bob</displayname>"
        f"<content>{_html.escape(inner_safe)}</content></refermsg></appmsg></msg>"
    )
    kept_safe = policy.filter_message(
        {"session": "1001@chatroom", "sender": "wxid_visible_c", "content": outer_safe},
        session_meta_map=meta_map,
        _name_index=name_index,
    )
    assert kept_safe is not None
    assert "<refermsg/>" not in kept_safe["content"]
    assert "Safe followup" in kept_safe["content"]

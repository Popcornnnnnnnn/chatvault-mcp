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

"""Behavior tests for silent in-place anti-recall restoration across MCP, REST, CLI, and exporters."""
from __future__ import annotations

import asyncio
import contextlib
import csv
import json
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from click.testing import CliRunner
import pytest

from tests.conftest import TEST_API_TOKEN, authenticated_api_client
from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main
from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.reports.exporters import (
    _STANDARD_CSV_COLUMNS,
    export_obsidian_markdown,
    export_offline_html_transcript,
    export_safe_csv,
)
from chatvault_mcp.watcher.recall import RecallArchive
from chatvault_mcp.watcher.recall_merge import (
    RecalledRecord,
    load_recalls_readonly,
    merge_recalls_inline,
)


def _call_mcp_tool(server: Any, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    async def _run() -> Dict[str, Any]:
        result = await server.call_tool(name, args)
        blocks = result[0] if isinstance(result, tuple) else result
        return json.loads(blocks[0].text)

    return asyncio.run(_run())


def _create_decrypted_fixture(
    tmp_path: Path,
    *,
    sessions: Dict[str, List[Tuple[int, int, int, int, int, str]]],
    contacts: Optional[List[Tuple[int, str, str, str, str, str]]] = None,
    recalls: Optional[List[Tuple[Any, ...]]] = None,
    excluded_contacts: Optional[List[str]] = None,
) -> Tuple[Path, Config]:
    """Create minimal decrypted SQLite databases (contact, session, message, optional recall archive)."""
    db_dir = tmp_path / "decrypted"
    for sub in ("contact", "session", "message"):
        (db_dir / sub).mkdir(parents=True, exist_ok=True)

    contact_rows = contacts or [
        (1, "wxid_alice", "alice_a", "Alice Remark", "Alice", "work"),
        (2, "wxid_bob", "bob_a", "Bob Remark", "Bob", "work"),
        (3, "wxid_test_hidden", "hidden_a", "Secret Contact", "Hidden", "private"),
        (4, "wxid_me", "me_a", "Me", "Me", ""),
        (5, "team_ops@chatroom", "", "Ops Group", "Ops Group", "work"),
    ]
    with contextlib.closing(sqlite3.connect(db_dir / "contact" / "contact.db")) as db:
        db.execute(
            "CREATE TABLE contact("
            "id INTEGER PRIMARY KEY, username TEXT UNIQUE, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT);"
        )
        db.executemany("INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?);", contact_rows)
        db.commit()

    with contextlib.closing(sqlite3.connect(db_dir / "session" / "session.db")) as db:
        db.execute(
            "CREATE TABLE SessionTable("
            "username TEXT PRIMARY KEY, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        for uname, rows in sessions.items():
            last_ts = max((r[4] for r in rows), default=1760000000)
            is_grp = 2 if uname.endswith("@chatroom") else 1
            db.execute(
                "INSERT INTO SessionTable VALUES(?, ?, 0, 'summary', ?, ?);",
                (uname, is_grp, last_ts, uname),
            )
        db.commit()

    with contextlib.closing(sqlite3.connect(db_dir / "message" / "message_0.db")) as db:
        db.execute("CREATE TABLE Name2Id(rowid INTEGER PRIMARY KEY, user_name TEXT);")
        for cid, uname, *_ in contact_rows:
            db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(?, ?);", (cid, uname))
        for uname, rows in sessions.items():
            tname = md5_table(uname)
            db.execute(
                f'CREATE TABLE "{tname}"('
                "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
                "sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, "
                "status INTEGER, source TEXT, message_content TEXT, compress_content BLOB, "
                "WCDB_CT_message_content INTEGER);"
            )
            for local_id, server_id, local_type, sender_id, create_time, content in rows:
                db.execute(
                    f'INSERT INTO "{tname}" VALUES(?, ?, ?, ?, ?, ?, 2, "", ?, NULL, 0);',
                    (local_id, server_id, local_type, create_time * 1000, sender_id, create_time, content),
                )
        db.commit()

    if recalls is not None:
        archive_path = db_dir / "recall-archive.sqlite"
        with contextlib.closing(sqlite3.connect(archive_path)) as db:
            db.execute(
                """
                CREATE TABLE recalls(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id INTEGER UNIQUE,
                    session TEXT NOT NULL,
                    sender TEXT,
                    content TEXT,
                    recalled_at INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    media_path TEXT,
                    sender_wxid TEXT,
                    chatroom_id TEXT,
                    seq INTEGER,
                    created_at INTEGER,
                    detected_at INTEGER
                );
                """
            )
            db.execute("CREATE TABLE processed_tips(tip_server_id INTEGER PRIMARY KEY);")
            db.executemany(
                "INSERT INTO recalls("
                "server_id, session, sender, content, recalled_at, source, "
                "media_path, sender_wxid, chatroom_id, seq, created_at, detected_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
                recalls,
            )
            db.commit()

    cfg = Config(
        wechat_base_dir=tmp_path,
        db_dir=db_dir,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=db_dir,
        decoded_image_dir=tmp_path / "decoded_images",
        wxid="wxid_me",
        runtime_dir=tmp_path / "runtime",
        excluded_contacts=excluded_contacts or [],
    )
    return db_dir, cfg


def test_signal1_tip_restores_deleted_message_in_place_and_suppresses_tip() -> None:
    """Signal 1 tip with newmsgid restores deleted original at its true timestamp and drops redundant tip."""
    messages = [
        {"local_id": 1, "server_id": 1001, "type": 1, "create_time": 1760000100, "sender": "Alice", "sender_wxid": "wxid_alice", "content": "First message"},
        {"local_id": 3, "server_id": 1003, "type": 1, "create_time": 1760000300, "sender": "Bob", "sender_wxid": "wxid_bob", "content": "Third message"},
        {
            "local_id": 4,
            "server_id": 1004,
            "type": 10002,
            "create_time": 1760000350,
            "sender": "",
            "sender_wxid": "",
            "content": '<sysmsg type="revokemsg"><revokemsg><session>wxid_alice</session><newmsgid>1002</newmsgid><replacemsg><![CDATA["Alice" recalled a message]]></replacemsg></revokemsg></sysmsg>',
        },
    ]
    recalls = [
        RecalledRecord(
            server_id=1002,
            session="wxid_alice",
            sender="Alice",
            sender_wxid="wxid_alice",
            content="Secret second message",
            created_at=1760000200,
            recalled_at=1760000350,
            source="tip",
            seq=2,
        )
    ]

    merged = merge_recalls_inline(messages, recalls, session="wxid_alice", order="asc")
    assert [m["server_id"] for m in merged] == [1001, 1002, 1003]
    assert [m["content"] for m in merged] == [
        "First message",
        "Secret second message",
        "Third message",
    ]
    restored = merged[1]
    assert restored["recalled"] is True
    assert restored["restored_from_recall"] is True
    assert restored["recalled_at"] == 1760000350
    assert restored["recall_source"] == "tip"
    assert restored["create_time"] == 1760000200


def test_signal1_inplace_overwritten_row_and_surviving_original_row() -> None:
    """In-place overwritten type=10002 row restores body + recall_notice; intact row annotates without duplicate."""
    revoke_xml = '<sysmsg type="revokemsg"><revokemsg><newmsgid>2001</newmsgid><replacemsg><![CDATA["Alice" recalled a message]]></replacemsg></revokemsg></sysmsg>'
    messages = [
        {
            "local_id": 1,
            "server_id": 2001,
            "type": 10002,
            "type_name": "撤回",
            "create_time": 1760000100,
            "sender": "",
            "sender_wxid": "",
            "content": revoke_xml,
        },
        {
            "local_id": 2,
            "server_id": 2002,
            "type": 1,
            "type_name": "文本",
            "create_time": 1760000200,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "content": "Still intact body",
        },
    ]
    recalls = [
        RecalledRecord(
            server_id=2001,
            session="wxid_alice",
            sender="Alice",
            sender_wxid="wxid_alice",
            content="Restored overwritten text",
            created_at=1760000100,
            recalled_at=1760000150,
            source="tip",
            seq=1,
        ),
        RecalledRecord(
            server_id=2002,
            session="wxid_alice",
            sender="Alice",
            sender_wxid="wxid_alice",
            content="Still intact body",
            created_at=1760000200,
            recalled_at=1760000250,
            source="tip",
            seq=2,
        ),
    ]

    merged = merge_recalls_inline(messages, recalls, session="wxid_alice", order="asc")
    assert len(merged) == 2
    first = merged[0]
    assert first["content"] == "Restored overwritten text"
    assert first["recall_notice"] == revoke_xml
    assert first["recalled"] is True
    assert first["restored_from_recall"] is True
    assert first["type"] == 1
    assert first["sender"] == "Alice"
    assert first["sender_wxid"] == "wxid_alice"

    second = merged[1]
    assert second["content"] == "Still intact body"
    assert second["recalled"] is True
    assert second.get("restored_from_recall") is None


def test_signal2_vanished_diff_and_context_window_bounds(tmp_path: Path) -> None:
    """Signal 2 vanished diff restores in-window recalls at original spot and omits out-of-window recalls."""
    db_dir, cfg = _create_decrypted_fixture(
        tmp_path,
        sessions={
            "wxid_alice": [
                (1, 3001, 1, 1, 1760000100, "Msg 1"),
                (2, 3002, 1, 1, 1760000200, "Msg 2"),
                (4, 3004, 1, 4, 1760000400, "Msg 4 anchor"),
                (5, 3005, 1, 1, 1760000500, "Msg 5"),
                (6, 3006, 1, 4, 1760000600, "Msg 6"),
            ]
        },
        recalls=[
            # Inside context window [1760000200, 1760000500]
            (3003, "wxid_alice", "Alice", "Vanished mid message", 1760000410, "diff", None, "wxid_alice", None, 3, 1760000300, 1760000410),
            # Outside context window (too early)
            (2999, "wxid_alice", "Alice", "Too early vanished", 1760000060, "diff", None, "wxid_alice", None, 0, 1760000050, 1760000060),
            # Outside context window (too late)
            (3999, "wxid_alice", "Alice", "Too late vanished", 1760000950, "diff", None, "wxid_alice", None, 9, 1760000900, 1760000950),
        ],
    )
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        ctx = _call_mcp_tool(
            server,
            "wechat_core_context",
            {"session": "wxid_alice", "server_id": 3004, "before": 1, "after": 1},
        )
        assert ctx["found"] is True
        assert [m["server_id"] for m in ctx["messages"]] == [3002, 3003, 3004, 3005]
        assert ctx["anchor_index"] == 2
        assert ctx["before_count"] == 2
        assert ctx["after_count"] == 1
        assert ctx["messages"][1]["content"] == "Vanished mid message"
        assert ctx["messages"][1]["recalled"] is True

        # include_recalls=False returns raw DB rows only
        ctx_raw = _call_mcp_tool(
            server,
            "wechat_core_context",
            {
                "session": "wxid_alice",
                "server_id": 3004,
                "before": 1,
                "after": 1,
                "include_recalls": False,
            },
        )
        assert [m["server_id"] for m in ctx_raw["messages"]] == [3002, 3004, 3005]
        assert ctx_raw["anchor_index"] == 1

        # REST /api/chats/{username}/context matches MCP behavior
        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        with authenticated_api_client(app) as client:
            r_ctx = client.get("/api/chats/wxid_alice/context?server_id=3004&before=1&after=1")
            assert r_ctx.status_code == 200
            body = r_ctx.json()
            assert [m["server_id"] for m in body["messages"]] == [3002, 3003, 3004, 3005]
            assert body["anchor_index"] == 2
            assert body["before_count"] == 2
            assert body["after_count"] == 1

            r_ctx_off = client.get(
                "/api/chats/wxid_alice/context?server_id=3004&before=1&after=1&include_recalls=false"
            )
            assert r_ctx_off.status_code == 200
            assert [m["server_id"] for m in r_ctx_off.json()["messages"]] == [3002, 3004, 3005]
    finally:
        reader.shards.close()


def test_fail_closed_privacy_policy_blocks_excluded_recalls_everywhere(tmp_path: Path) -> None:
    """Recalls from excluded sessions or excluded group members never leak in MCP, REST, or CLI exports."""
    db_dir, cfg = _create_decrypted_fixture(
        tmp_path,
        sessions={
            "wxid_alice": [
                (1, 4001, 1, 1, 1760000100, "Alice hello"),
                (3, 4003, 1, 4, 1760000300, "Me reply"),
            ],
            "wxid_test_hidden": [
                (1, 4101, 1, 3, 1760000150, "Hidden DM msg"),
            ],
            "team_ops@chatroom": [
                (1, 4201, 1, 1, 1760000120, "Alice in group"),
                (3, 4203, 1, 2, 1760000320, "Bob in group"),
            ],
        },
        recalls=[
            # Visible DM recall
            (4002, "wxid_alice", "Alice", "Visible recalled DM", 1760000250, "diff", None, "wxid_alice", None, 2, 1760000200, 1760000250),
            # Excluded DM session recall
            (4102, "wxid_test_hidden", "Hidden", "TOP_SECRET_DM_RECALL", 1760000260, "diff", None, "wxid_test_hidden", None, 2, 1760000210, 1760000260),
            # Excluded sender inside visible group chat
            (4202, "team_ops@chatroom", "Hidden", "TOP_SECRET_GROUP_RECALL", 1760000270, "diff", None, "wxid_test_hidden", "team_ops@chatroom", 2, 1760000220, 1760000270),
        ],
        excluded_contacts=["wxid_test_hidden"],
    )
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "decrypted_dir": str(db_dir),
                "wxid": "wxid_me",
                "excluded_contacts": ["wxid_test_hidden"],
            }
        ),
        encoding="utf-8",
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader)

        # 1. MCP wechat_core_messages: excluded DM returns empty; visible group drops excluded sender recall
        hidden_dm = _call_mcp_tool(server, "wechat_core_messages", {"session": "wxid_test_hidden"})
        assert hidden_dm["excluded"] is True
        assert hidden_dm["messages"] == []

        grp_msgs = _call_mcp_tool(server, "wechat_core_messages", {"session": "team_ops@chatroom"})
        assert all("TOP_SECRET_GROUP_RECALL" not in str(m.get("content")) for m in grp_msgs["messages"])
        assert [m["server_id"] for m in grp_msgs["messages"]] == [4201, 4203]

        alice_msgs = _call_mcp_tool(server, "wechat_core_messages", {"session": "wxid_alice"})
        assert [m["server_id"] for m in alice_msgs["messages"]] == [4001, 4002, 4003]

        # 2. MCP wechat_core_context: visible group context excludes hidden sender recall
        grp_ctx = _call_mcp_tool(
            server,
            "wechat_core_context",
            {"session": "team_ops@chatroom", "server_id": 4201, "before": 5, "after": 5},
        )
        assert all("TOP_SECRET_GROUP_RECALL" not in str(m.get("content")) for m in grp_ctx["messages"])

        # 3. MCP wechat_core_timeline: includes Alice's recall, drops both hidden recalls
        tl_res = _call_mcp_tool(server, "wechat_core_timeline", {"order": "asc", "limit": 50})
        tl_contents = [m["content"] for m in tl_res["messages"]]
        assert "Visible recalled DM" in tl_contents
        assert "TOP_SECRET_DM_RECALL" not in tl_contents
        assert "TOP_SECRET_GROUP_RECALL" not in tl_contents

        # 4. REST /api/chats/{username}/messages
        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        with authenticated_api_client(app) as client:
            r_hidden = client.get("/api/chats/wxid_test_hidden/messages")
            assert r_hidden.status_code == 200
            assert r_hidden.json()["messages"] == []

            r_grp = client.get("/api/chats/team_ops@chatroom/messages")
            assert r_grp.status_code == 200
            assert [m["server_id"] for m in r_grp.json()["messages"]] == [4201, 4203]

            r_alice = client.get("/api/chats/wxid_alice/messages")
            assert r_alice.status_code == 200
            assert [m["server_id"] for m in r_alice.json()["messages"]] == [4001, 4002, 4003]
    finally:
        reader.shards.close()

    # 5. CLI export (JSONL) enforces privacy on recalls too
    runner = CliRunner()
    out_jsonl = tmp_path / "export.jsonl"
    res = runner.invoke(
        main,
        [
            "export",
            "jsonl",
            "--db-dir",
            str(db_dir),
            "-c",
            str(cfg_file),
            "-o",
            str(out_jsonl),
        ],
    )
    assert res.exit_code == 0, res.output
    raw_jsonl = out_jsonl.read_text(encoding="utf-8")
    assert "Visible recalled DM" in raw_jsonl
    assert "TOP_SECRET_DM_RECALL" not in raw_jsonl
    assert "TOP_SECRET_GROUP_RECALL" not in raw_jsonl


def test_zero_write_invariant_and_symlink_rejection(tmp_path: Path) -> None:
    """Missing recall-archive.sqlite is never created by reads/exports; symlinks are rejected."""
    db_dir, cfg = _create_decrypted_fixture(
        tmp_path,
        sessions={
            "wxid_alice": [
                (1, 5001, 1, 1, 1760000100, "Hello"),
                (2, 5002, 1, 4, 1760000200, "World"),
            ]
        },
        recalls=None,
    )
    archive_path = db_dir / "recall-archive.sqlite"
    assert not archive_path.exists()

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        _call_mcp_tool(server, "wechat_core_messages", {"session": "wxid_alice"})
        _call_mcp_tool(server, "wechat_core_context", {"session": "wxid_alice", "server_id": 5001})
        _call_mcp_tool(server, "wechat_core_timeline", {"limit": 20})

        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        with authenticated_api_client(app) as client:
            assert client.get("/api/chats/wxid_alice/messages").status_code == 200
            assert client.get("/api/chats/wxid_alice/context?server_id=5001").status_code == 200
    finally:
        reader.shards.close()

    runner = CliRunner()
    out_jsonl = tmp_path / "zero_write.jsonl"
    res = runner.invoke(
        main,
        ["export", "jsonl", "--db-dir", str(db_dir), "-o", str(out_jsonl)],
    )
    assert res.exit_code == 0, res.output
    assert not archive_path.exists()

    # Symlink rejection (both valid target and dangling symlink)
    real_target = tmp_path / "target.sqlite"
    real_target.write_bytes(b"")
    valid_link = tmp_path / "valid_link.sqlite"
    valid_link.symlink_to(real_target)
    with pytest.raises(sqlite3.OperationalError, match="Symlinked recall archive"):
        load_recalls_readonly(valid_link)

    dangling_link = tmp_path / "dangling_link.sqlite"
    dangling_link.symlink_to(tmp_path / "does_not_exist.sqlite")
    with pytest.raises(sqlite3.OperationalError, match="Symlinked recall archive"):
        load_recalls_readonly(dangling_link)


def test_legacy_recall_schema_without_created_at_loads_cleanly(tmp_path: Path) -> None:
    """Legacy recall-archive.sqlite lacking created_at falls back cleanly to recalled_at."""
    legacy_path = tmp_path / "legacy-recall.sqlite"
    with contextlib.closing(sqlite3.connect(legacy_path)) as db:
        db.execute(
            """
            CREATE TABLE recalls(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER UNIQUE,
                session TEXT NOT NULL,
                sender TEXT,
                content TEXT,
                recalled_at INTEGER NOT NULL,
                source TEXT NOT NULL
            );
            """
        )
        db.execute(
            "INSERT INTO recalls(server_id, session, sender, content, recalled_at, source) "
            "VALUES(9001, 'wxid_alice', 'Alice', 'Legacy recalled text', 1760000500, 'tip');"
        )
        db.commit()

    records = load_recalls_readonly(legacy_path, session="wxid_alice")
    assert len(records) == 1
    assert records[0].server_id == 9001
    assert records[0].original_time == 1760000500
    assert records[0].content == "Legacy recalled text"


def test_include_recalls_false_and_cli_no_include_recalls_disable_merge(tmp_path: Path) -> None:
    """include_recalls=False and --no-include-recalls return raw DB rows without merging recalls."""
    tip_xml = '<sysmsg type="revokemsg"><revokemsg><session>wxid_alice</session><newmsgid>6002</newmsgid><replacemsg><![CDATA["Alice" recalled a message]]></replacemsg></revokemsg></sysmsg>'
    db_dir, cfg = _create_decrypted_fixture(
        tmp_path,
        sessions={
            "wxid_alice": [
                (1, 6001, 1, 1, 1760000100, "Before"),
                (3, 6003, 1, 4, 1760000300, "After"),
                (4, 6004, 10002, 1, 1760000350, tip_xml),
            ]
        },
        recalls=[
            (6002, "wxid_alice", "Alice", "Restored middle", 1760000350, "tip", None, "wxid_alice", None, 2, 1760000200, 1760000350),
        ],
    )

    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        # Default restores in-place and drops tip
        res_on = _call_mcp_tool(server, "wechat_core_messages", {"session": "wxid_alice"})
        assert [m["server_id"] for m in res_on["messages"]] == [6001, 6002, 6003]

        # include_recalls=False returns raw DB rows including tip
        res_off = _call_mcp_tool(
            server, "wechat_core_messages", {"session": "wxid_alice", "include_recalls": False}
        )
        assert [m["server_id"] for m in res_off["messages"]] == [6001, 6003, 6004]

        tl_off = _call_mcp_tool(
            server, "wechat_core_timeline", {"order": "asc", "include_recalls": False}
        )
        assert [m["server_id"] for m in tl_off["messages"]] == [6001, 6003, 6004]

        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        with authenticated_api_client(app) as client:
            r_off = client.get("/api/chats/wxid_alice/messages?include_recalls=false")
            assert r_off.status_code == 200
            assert [m["server_id"] for m in r_off.json()["messages"]] == [6001, 6003, 6004]
    finally:
        reader.shards.close()

    runner = CliRunner()
    # CLI timeline --no-include-recalls
    tl_cli = runner.invoke(
        main,
        ["timeline", "--db-dir", str(db_dir), "--order", "asc", "--no-include-recalls", "--json"],
    )
    assert tl_cli.exit_code == 0, tl_cli.output
    assert [m["server_id"] for m in json.loads(tl_cli.output)["messages"]] == [6001, 6003, 6004]

    # CLI export --no-include-recalls
    out_off = tmp_path / "raw.jsonl"
    exp_off = runner.invoke(
        main,
        ["export", "jsonl", "--db-dir", str(db_dir), "--no-include-recalls", "-o", str(out_off)],
    )
    assert exp_off.exit_code == 0, exp_off.output
    exported_ids = [json.loads(line)["server_id"] for line in out_off.read_text(encoding="utf-8").splitlines()]
    assert exported_ids == [6001, 6003, 6004]


def test_exporters_render_recalled_in_place_and_cli_redact_scrubs_pii(tmp_path: Path) -> None:
    """Obsidian, HTML, and CSV render restored recalls chronologically with badges; --redact scrubs PII."""
    # Use a 19-digit WeChat server_id to verify redaction does not break <newmsgid> matching
    big_sid = 8234567890123456789
    tip_xml = (
        f'<sysmsg type="revokemsg"><revokemsg><session>wxid_alice</session>'
        f"<newmsgid>{big_sid}</newmsgid>"
        f'<replacemsg><![CDATA["Alice" recalled a message]]></replacemsg>'
        "</revokemsg></sysmsg>"
    )
    db_dir, _ = _create_decrypted_fixture(
        tmp_path,
        sessions={
            "wxid_alice": [
                (1, 7001, 1, 1, 1760000100, "First line"),
                (3, 7003, 1, 4, 1760000300, "Third line"),
                (4, 7004, 10002, 1, 1760000350, tip_xml),
            ]
        },
        recalls=[
            (
                big_sid,
                "wxid_alice",
                "Alice",
                "Call me at 13800138000 or alice@example.com right away",
                1760000350,
                "tip",
                None,
                "wxid_alice",
                None,
                2,
                1760000200,
                1760000350,
            ),
        ],
    )

    runner = CliRunner()

    # 1. CLI Obsidian export with --redact
    vault_dir = tmp_path / "vault"
    res_obs = runner.invoke(
        main,
        [
            "export",
            "obsidian",
            "--db-dir",
            str(db_dir),
            "--session",
            "wxid_alice",
            "--redact",
            "-o",
            str(vault_dir),
        ],
    )
    assert res_obs.exit_code == 0, res_obs.output
    md_files = list(vault_dir.glob("*.md"))
    assert len(md_files) == 1
    md_text = md_files[0].read_text(encoding="utf-8")
    assert "*(recalled)*" in md_text
    assert "13800138000" not in md_text
    assert "alice@example.com" not in md_text
    assert md_text.index("First line") < md_text.index("*(recalled)*") < md_text.index("Third line")
    assert "revokemsg" not in md_text

    # 2. CLI HTML export with --redact
    html_out = tmp_path / "transcript.html"
    res_html = runner.invoke(
        main,
        [
            "export",
            "html",
            "--db-dir",
            str(db_dir),
            "--session",
            "wxid_alice",
            "--redact",
            "-o",
            str(html_out),
        ],
    )
    assert res_html.exit_code == 0, res_html.output
    html_text = html_out.read_text(encoding="utf-8")
    assert 'class="recalled-badge">Recalled</span>' in html_text
    assert "msg-row other recalled" in html_text
    assert "13800138000" not in html_text
    assert "alice@example.com" not in html_text
    assert (
        html_text.index("First line")
        < html_text.index('<span class="recalled-badge">Recalled</span>')
        < html_text.index("Third line")
    )

    # 3. Direct exporter unit verification (Obsidian, HTML, CSV standard columns)
    direct_msgs = [
        {"local_id": 1, "server_id": 1, "session": "wxid_alice", "create_time": 1760000100, "sender": "Alice", "content": "Early"},
        {"local_id": 2, "server_id": 2, "session": "wxid_alice", "create_time": 1760000200, "sender": "Alice", "content": "Withdrawn note", "recalled": True},
        {"local_id": 3, "server_id": 3, "session": "wxid_alice", "create_time": 1760000300, "sender": "Me", "content": "Late"},
    ]
    obs_res = export_obsidian_markdown("Alice", direct_msgs, tmp_path / "direct_vault")
    obs_text = Path(obs_res["path"]).read_text(encoding="utf-8")
    assert "[[Alice]] *(recalled)*: Withdrawn note" in obs_text
    assert obs_text.index("Early") < obs_text.index("Withdrawn note") < obs_text.index("Late")

    html_direct = export_offline_html_transcript("Alice", direct_msgs, tmp_path / "direct.html")
    html_direct_text = html_direct.read_text(encoding="utf-8")
    assert ".msg-row.recalled .bubble" in html_direct_text
    assert '<span class="recalled-badge">Recalled</span>' in html_direct_text

    csv_path = export_safe_csv(direct_msgs, tmp_path / "direct.csv")
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader_csv = csv.DictReader(fh)
        assert tuple(reader_csv.fieldnames[: len(_STANDARD_CSV_COLUMNS)]) == _STANDARD_CSV_COLUMNS
        rows = list(reader_csv)
    assert rows[0]["content"] == "Early"
    assert rows[1]["content"] == "[Recalled] Withdrawn note"
    assert rows[2]["content"] == "Late"


def test_pagination_half_open_bounds_preserve_gap_and_dedupe_boundary_recalls(tmp_path: Path) -> None:
    """R1 & R2 regression: recalls in page gaps appear once, boundary ties never duplicate, and timeline never drops real rows."""
    db_dir, cfg = _create_decrypted_fixture(
        tmp_path,
        sessions={
            "wxid_alice": [
                (1, 8001, 1, 1, 1760000100, "Page1 msg"),
                (2, 8002, 1, 4, 1760000200, "Page2 msg"),
                (3, 8003, 1, 1, 1760000300, "Page3 msg"),
            ]
        },
        recalls=[
            # Exact boundary tie with Page 1 tail (t=100)
            (8100, "wxid_alice", "Alice", "Boundary recall", 1760000105, "diff", None, "wxid_alice", None, 1, 1760000100, 1760000105),
            # Gap recall strictly between Page 1 (t=100) and Page 2 (t=200)
            (8150, "wxid_alice", "Alice", "Gap recall", 1760000155, "diff", None, "wxid_alice", None, 2, 1760000150, 1760000155),
        ],
    )
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader)

        # 1. MCP wechat_core_messages ascending pagination (limit=1)
        seen_asc: list[int] = []
        cursor = None
        for _ in range(5):
            args = {"session": "wxid_alice", "limit": 1, "order": "asc"}
            if cursor:
                args["cursor"] = cursor
            page = _call_mcp_tool(server, "wechat_core_messages", args)
            seen_asc.extend(m["server_id"] for m in page["messages"])
            cursor = page.get("next_cursor")
            if not page.get("has_more"):
                break
        assert seen_asc.count(8100) == 1
        assert seen_asc.count(8150) == 1
        assert [sid for sid in seen_asc if sid in (8001, 8002, 8003)] == [8001, 8002, 8003]

        # 2. MCP wechat_core_timeline ascending pagination (limit=1) keeps all real messages & gap recall
        tl_seen: list[int] = []
        tl_cursor = None
        for _ in range(5):
            args = {"limit": 1, "order": "asc"}
            if tl_cursor:
                args["cursor"] = tl_cursor
            page = _call_mcp_tool(server, "wechat_core_timeline", args)
            tl_seen.extend(m["server_id"] for m in page["messages"])
            tl_cursor = page.get("next_cursor")
            if not page.get("has_more"):
                break
        assert tl_seen.count(8100) == 1
        assert tl_seen.count(8150) == 1
        assert [sid for sid in tl_seen if sid in (8001, 8002, 8003)] == [8001, 8002, 8003]

        # 3. REST /api/chats/wxid_alice/messages pagination (limit=1)
        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        with authenticated_api_client(app) as client:
            rest_seen: list[int] = []
            for off in range(3):
                r = client.get(f"/api/chats/wxid_alice/messages?limit=1&offset={off}&order=asc")
                assert r.status_code == 200
                rest_seen.extend(m["server_id"] for m in r.json()["messages"])
            assert rest_seen.count(8100) == 1
            assert rest_seen.count(8150) == 1
            assert [sid for sid in rest_seen if sid in (8001, 8002, 8003)] == [8001, 8002, 8003]
    finally:
        reader.shards.close()


def test_max_chars_truncation_cursor_excludes_restored_recall_rows(tmp_path: Path) -> None:
    """R3 regression: max_chars cursor advances only by DB-backed rows so real messages are never skipped."""
    db_dir, cfg = _create_decrypted_fixture(
        tmp_path,
        sessions={
            "wxid_alice": [
                (1, 9001, 1, 1, 1760000100, "A" * 300),
                (2, 9002, 1, 4, 1760000200, "B" * 300),
                (3, 9003, 1, 1, 1760000300, "C" * 300),
            ]
        },
        recalls=[
            (9150, "wxid_alice", "Alice", "R" * 300, 1760000155, "diff", None, "wxid_alice", None, 2, 1760000150, 1760000155),
        ],
    )
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        # Budget fits msg 9001 (DB) + recalled 9150 (restored) -> 2 returned items, only 1 DB row consumed!
        p1 = _call_mcp_tool(
            server,
            "wechat_core_messages",
            {"session": "wxid_alice", "limit": 10, "order": "asc", "max_chars": 1350},
        )
        assert p1.get("truncated") is True
        assert [m["server_id"] for m in p1["messages"]] == [9001, 9150]
        assert isinstance(p1["next_cursor"], str) and p1["next_cursor"].startswith("mc1_")

        p2 = _call_mcp_tool(
            server,
            "wechat_core_messages",
            {"session": "wxid_alice", "limit": 10, "order": "asc", "cursor": p1["next_cursor"]},
        )
        assert [m["server_id"] for m in p2["messages"]] == [9002, 9003]

        # Edge case: restored recall precedes the first DB row [9050, 9001, 9002, 9003] and tight budget fits only 9050.
        # Unified keyset cursor stops at 9050 and next page continues cleanly at [9001, 9150, 9002, 9003].
        arch = RecallArchive(db_dir, archive_path=db_dir / "recall-archive.sqlite")
        arch._persist_recall(
            {
                "server_id": 9050,
                "session": "wxid_alice",
                "sender": "Alice",
                "sender_wxid": "wxid_alice",
                "content": "E" * 300,
                "recalled_at": 1760000055,
                "created_at": 1760000050,
                "detected_at": 1760000055,
                "source": "diff",
                "seq": 0,
            }
        )
        tight = _call_mcp_tool(
            server,
            "wechat_core_messages",
            {"session": "wxid_alice", "limit": 10, "order": "asc", "max_chars": 300},
        )
        assert [m["server_id"] for m in tight["messages"]] == [9050]
        assert tight["truncated"] is True
        assert tight["has_more"] is True
        assert isinstance(tight["next_cursor"], str) and tight["next_cursor"].startswith("mc1_")

        next_page = _call_mcp_tool(
            server,
            "wechat_core_messages",
            {"session": "wxid_alice", "limit": 10, "order": "asc", "cursor": tight["next_cursor"]},
        )
        assert [m["server_id"] for m in next_page["messages"]] == [9001, 9150, 9002, 9003]
    finally:
        reader.shards.close()

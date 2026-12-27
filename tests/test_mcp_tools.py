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

"""Unit tests for FastMCP server tool surface, parameter validation, error envelopes, and legacy parity."""
from __future__ import annotations

import contextlib
import asyncio
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent, ListToolsResult, TextContent

import pytest

from chatvault_mcp import __version__
from chatvault_mcp.config import Config, WeChatConfigError
from chatvault_mcp.config import load_config
from chatvault_mcp.crypto.sync import SyncManager
from chatvault_mcp.db import media_crypto
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.errors import ERROR_SCHEMA, redact_sensitive, safe_error
from chatvault_mcp.mcp.push import EventPush
from chatvault_mcp.mcp.server import TOOL_REQUIRED, create_mcp_server
from chatvault_mcp.reply.ledger import OutboundLedger
from chatvault_mcp.watcher.journal import EventJournal


def test_mcp_startup_with_send_fallback_config_is_zero_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blank HOME + no WeChat account must not create the default decrypted/recall files."""
    home = tmp_path / "blank_home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("WECHAT_DECRYPTED_DIR", raising=False)
    monkeypatch.delenv("WECHAT_RUNTIME_DIR", raising=False)

    def no_accounts():
        raise WeChatConfigError("No WeChat accounts found")

    monkeypatch.setattr("chatvault_mcp.mcp.server.load_config", no_accounts)
    server = create_mcp_server(core_only=True)

    share_dir = home / ".local" / "share" / "chatvault-mcp"
    assert not share_dir.exists()
    assert server.recall_archive is not None


@pytest.mark.parametrize("legacy_directory_exists", [False, True])
def test_mcp_startup_without_config_does_not_create_recall_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_directory_exists: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    legacy = tmp_path / "decrypted"
    if legacy_directory_exists:
        legacy.mkdir()

    def missing_config():
        raise ValueError("No WeChat configuration")

    monkeypatch.setattr("chatvault_mcp.mcp.server.load_service_config", lambda: None)
    monkeypatch.setattr("chatvault_mcp.mcp.server.load_config", missing_config)
    server = create_mcp_server()

    assert not (legacy / "recall-archive.sqlite").exists()
    assert legacy.exists() == legacy_directory_exists
    assert server.recall_archive is None


@pytest.fixture
def test_reader(tmp_path: Path) -> HistoryReader:
    """Fixture providing a HistoryReader on synthetic data."""
    db_storage = tmp_path / "db_storage"
    msg_dir = db_storage / "message"
    contact_dir = db_storage / "contact"
    session_dir = db_storage / "session"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
        db.execute("INSERT INTO contact VALUES(1, 'wxid_test1', 'alias1', 'Remark1', 'Nick1');")
        db.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as db, db:
        db.execute("CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, summary TEXT, last_timestamp INT, last_msg_sender TEXT);")
        db.execute("INSERT INTO SessionTable VALUES('wxid_test1', 1, 0, 'hello', 1700000000, 'wxid_test1');")
        db.commit()

    tname = md5_table("wxid_test1")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1700000000);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_test1', 0);")
        db.execute(f"""
            CREATE TABLE "{tname}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
        """)
        db.execute(f'INSERT INTO "{tname}" VALUES(1, 101, 1, 10, 1, 1700000000, 2, "", "Test message content", NULL, 0, 0);')
        db.commit()

    return HistoryReader(db_storage)


@pytest.mark.parametrize("demo", [False, True])
def test_read_only_refresh_keeps_reader_sync_except_demo(test_reader: HistoryReader, demo):
    calls = []
    test_reader.syncer = lambda: calls.append(True)
    server = create_mcp_server(reader=test_reader, read_only=True, demo_mode=demo)
    for name in ("sessions", "favorites", "moments", "moments_search"):
        args = {"refresh": True}
        if name == "moments_search":
            args["query"] = "test"
        result = server.call_tool_sync("wechat_core_" + name, args)
        assert result.get("schema") != ERROR_SCHEMA
    assert len(calls) == (0 if demo else 4)


@pytest.mark.parametrize("demo", [False, True])
def test_read_only_recalls_scan_except_demo(test_reader: HistoryReader, demo):
    server = create_mcp_server(reader=test_reader, read_only=True, demo_mode=demo)
    archive = server.recall_archive.archive_path
    assert not archive.exists()
    result = server.call_tool_sync("wechat_core_recalls", {"session": "synthetic"})
    assert result["recalls"] == []
    assert archive.exists() is not demo


def _ledger_files(path):
    return {p.name: (hashlib.sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns) for p in path.parent.iterdir()}


@pytest.mark.parametrize("locked", [False, True])
def test_clean_wal_read_does_not_create_sidecars(tmp_path, test_reader, locked):
    path = tmp_path / "queue" / "outbound.sqlite"
    ledger = OutboundLedger(path)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO outbound_ledger(idempotency_key,target,body,state,created_at,updated_at) "
                   "VALUES ('existing','synthetic','','sending',1,2)")
    server = create_mcp_server(reader=test_reader, read_only=True, outbound_ledger=ledger)
    before = _ledger_files(path)
    assert len(before) == 1
    if locked:
        path.parent.chmod(0o500)
    try:
        assert server.call_tool_sync("wechat_core_health")["queue"]["inferred_unknown"] == 1
        result = server.call_tool_sync("wechat_core_operation_get", {"idempotency_key": "existing"})
        assert result["status"] == "unknown" and result["attempts"] == 0
        assert _ledger_files(path) == before
    finally:
        path.parent.chmod(0o700)


@pytest.mark.parametrize("interrupted", [False, True])
def test_immutable_read_retries_once_when_writer_starts(tmp_path, monkeypatch, interrupted):
    path = tmp_path / "queue" / "outbound.sqlite"
    OutboundLedger(path)
    inspector = OutboundLedger.open_read_only(path)
    connect = sqlite3.connect
    modes = []
    with contextlib.ExitStack() as stack:

        def connect_with_writer(database, **kwargs):
            modes.append("immutable=1" in database)
            if len(modes) == 1:
                writer = stack.enter_context(contextlib.closing(connect(path)))
                with writer:
                    writer.execute("UPDATE queue_state SET paused=1")
                if interrupted:
                    raise sqlite3.DatabaseError("synthetic interruption")
            return connect(database, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", connect_with_writer)
        assert inspector.queue_state()["paused"]
        assert modes == [True, False]


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="POSIX directory permissions")
def test_unreadable_wal_preserves_health_without_stale_counts(tmp_path, test_reader):
    source = tmp_path / "source" / "outbound.sqlite"
    OutboundLedger(source)
    path = tmp_path / "locked" / "outbound.sqlite"
    path.parent.mkdir()
    with contextlib.closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("UPDATE queue_state SET paused=1")
        writer.commit()
        for suffix in ("", "-wal"):
            Path(str(path) + suffix).write_bytes(Path(str(source) + suffix).read_bytes())
    before = _ledger_files(path)
    path.parent.chmod(0o500)
    try:
        server = create_mcp_server(reader=test_reader, read_only=True, outbound_ledger=OutboundLedger(path, read_only=True))
        health = server.call_tool_sync("wechat_core_health")
        assert health["status"] == "ok" and health["queue"]["available"] is False
        assert "WAL" in health["queue"]["hint"] and "sending" not in health["queue"]
        result = server.call_tool_sync("wechat_core_operation_get", {"idempotency_key": "absent"})
        assert result["schema"] == ERROR_SCHEMA and "WAL" in result["message"]
        assert str(path) not in str(result) and _ledger_files(path) == before
    finally:
        path.parent.chmod(0o700)


def test_nonempty_legacy_ledger_is_not_migrated(tmp_path, test_reader):
    path = tmp_path / "queue" / "legacy.sqlite"
    path.parent.mkdir()
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE outbound_ledger(idempotency_key TEXT PRIMARY KEY, state TEXT, target TEXT, "
                   "attempts INTEGER, updated_at REAL)")
        db.executemany("INSERT INTO outbound_ledger VALUES(?, ?, 'synthetic', 2, ?)",
                       [("old", "sending", 1), ("live", "sending", 2**40), ("queued", "pending", 1)])
    before = _ledger_files(path)
    server = create_mcp_server(reader=test_reader, read_only=True, outbound_ledger=OutboundLedger(path, read_only=True))
    queue = server.call_tool_sync("wechat_core_health")["queue"]
    assert (queue["inferred_unknown"], queue["unknown"], queue["sending"], queue["unbound"]) == (1, 1, 1, 1)
    record = server.call_tool_sync("wechat_core_operation_get", {"idempotency_key": "old"})
    assert record["status"] == "unknown" and record["inference_persisted"] is False
    assert record["attempts"] == 2 and record["attempt_history"] == [] and record["operation_id"] is None
    assert _ledger_files(path) == before


def test_sender_filter_hint_is_neutral(test_reader, monkeypatch):
    known = test_reader.list_chats()[0]["username"]
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "filtered")
    server = create_mcp_server(reader=test_reader)
    result = server.call_tool_sync("wechat_core_search", {"query": "test", "session": known, "sender": "filtered"})
    assert result["excluded"] and not result["results"]
    assert "filter" in result["hint"] and "hidden" not in result["hint"] and "session ID" not in result["hint"]


@pytest.mark.parametrize("injected", [False, True])
def test_read_only_ledger_infers_expiry_without_recovery(tmp_path, monkeypatch, test_reader, injected):
    path = tmp_path / "ledger.sqlite"
    monkeypatch.setenv("CHATVAULT_SEND_LEDGER", str(path))
    ledger = OutboundLedger(path)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO outbound_ledger(idempotency_key,target,body,state,created_at,updated_at,lease_until,attempts) "
            "VALUES (?, 'synthetic', '', 'sending', 1, 2, ?, 3)",
            [("expired", 2**40), ("active", 2**40)],
        )
    server = create_mcp_server(reader=test_reader, read_only=True, outbound_ledger=ledger if injected else None)
    # An open WAL must stay visible. Ignoring the WAL would misclassify this lease.
    with contextlib.closing(sqlite3.connect(path)) as writer:
        writer.execute("UPDATE outbound_ledger SET lease_until=NULL WHERE idempotency_key='expired'")
        writer.commit()
        queue = server.call_tool_sync("wechat_core_health")["queue"]
        record = server.call_tool_sync("wechat_core_operation_get", {"idempotency_key": "expired"})
        assert record["attempts"] == 3 and record["status"] == "unknown"
        assert writer.execute("SELECT COUNT(*) FROM outbound_ledger WHERE state='sending'").fetchone()[0] == 2
    assert (queue["sending"], queue["unknown"], queue["consecutive_failures"]) == (1, 1, 0)
    assert queue["inferred_unknown"] == 1 and queue["inference_persisted"] is False
    assert queue["inference_reason"] == "lease_expired"
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE outbound_ledger SET lease_until=3 WHERE idempotency_key='expired'")
    for key in ("expired", "active"):
        record = server.call_tool_sync("wechat_core_operation_get", {"idempotency_key": key})
        assert record["attempts"] == 3
        if key == "expired":
            assert record["status"] == record["state"] == "unknown"
            assert record["inference_reason"] == "lease_expired" and record["inference_persisted"] is False
        else:
            assert record["status"] == "sending" and "inference_reason" not in record
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT state, attempts FROM outbound_ledger").fetchall() == [("sending", 3)] * 2
    # A writable reader still performs the original durable recovery.
    assert ledger.get("expired")["attempts"] == 4
    assert ledger.get("expired")["state"] == "unknown"


def test_read_only_ledger_rejects_writes_at_sqlite_level(tmp_path):
    path = tmp_path / "ledger.sqlite"
    OutboundLedger(path)
    inspector = OutboundLedger.open_read_only(path)
    with inspector._open_conn() as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM outbound_ledger")
    with pytest.raises(PermissionError):
        inspector.recover_expired()


@pytest.mark.parametrize("empty", ["missing", "zero", "sqlite", "legacy", "current"])
def test_read_only_ledger_does_not_create_or_migrate(tmp_path, monkeypatch, test_reader, empty):
    path = tmp_path / "ledger.sqlite"
    monkeypatch.setenv("CHATVAULT_SEND_LEDGER", str(path))
    if empty == "zero":
        path.touch(mode=0o600)
    if empty == "current":
        OutboundLedger(path).set_paused(True)
    if empty in ("sqlite", "legacy"):
        with contextlib.closing(sqlite3.connect(path)) as db:
            if empty == "legacy":
                db.execute("CREATE TABLE outbound_ledger(idempotency_key TEXT PRIMARY KEY, state TEXT)")
            else:
                db.execute("VACUUM")
        path.chmod(0o600)
    before = path.read_bytes() if path.exists() else None
    server = create_mcp_server(reader=test_reader, read_only=True)
    queue = server.call_tool_sync("wechat_core_health")["queue"]
    assert queue["unknown"] == 0 and queue["paused"] is (empty == "current")
    assert server.call_tool_sync("wechat_core_operation_get", {"idempotency_key": "missing"})["status"] == "not_found"
    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("name, args", [
    ("messages", {"since": 2**35}), ("threads", {"since": 2**35}),
    ("context", {"server_id": 999}), ("search", {"query": "no-match"}),
])
def test_empty_session_diagnostics_and_privacy(test_reader, monkeypatch, name, args):
    known = test_reader.list_chats()[0]["username"]
    tool = "wechat_core_" + name
    server = create_mcp_server(reader=test_reader)
    assert server.call_tool_sync(tool, {"session": known, **args})["session_found"] is True
    absent = server.call_tool_sync(tool, {"session": "absent", **args})
    assert absent["session_found"] is False and "resolve_session" in absent["hint"]
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", known)
    hidden = create_mcp_server(reader=test_reader).call_tool_sync(tool, {"session": known, **args})
    assert hidden["excluded"] is True and hidden["session_found"] is False
    assert hidden["hint"] == absent["hint"]


def test_contact_alone_is_not_a_local_session(test_reader):
    with contextlib.closing(sqlite3.connect(test_reader.contact_db)) as db, db:
        db.execute("INSERT INTO contact VALUES(2, 'contact_only', '', '', '')")
    server = create_mcp_server(reader=test_reader)
    result = server.call_tool_sync("wechat_messages", {"username": "contact_only"})
    assert not result["session_found"] and not result["messages"]


def test_blank_query_does_not_reveal_hidden_session(test_reader, monkeypatch):
    known = test_reader.list_chats()[0]["username"]
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", known)
    server = create_mcp_server(reader=test_reader, spotlighting=False)

    def empty(session):
        return server.call_tool_sync("wechat_core_search", {"query": "", "session": session})

    assert empty(known)["session_found"] is False
    assert empty(known) == {**empty("absent"), "session": known}


def test_events_without_journal_are_not_an_empty_poll(test_reader):
    result = create_mcp_server(reader=test_reader).call_tool_sync("wechat_core_events", {"group": "test", "cursor": "3"})
    assert result["available"] is False and result["reason"] == "journal_not_configured"
    assert result["hint"] and result["events"] == [] and result["next_cursor"] == "3"

    journal = EventJournal(test_reader.db_dir / "events.sqlite")
    server = create_mcp_server(reader=test_reader, journal=journal)
    empty = server.call_tool_sync("wechat_core_events", {"group": "test"})
    assert empty["available"] is True and empty["events"] == [] and "reason" not in empty


def test_blank_session_is_not_a_global_search(test_reader):
    server = create_mcp_server(reader=test_reader)
    result = server.call_tool_sync("wechat_core_search", {"query": "test", "session": ""})
    assert result["session_found"] is False and result["results"] == []


async def test_wire_argument_hints_fit_catalog_budget(test_reader):
    tools = await create_mcp_server(reader=test_reader).list_tools()
    assert all(t.description and t.inputSchema["additionalProperties"] is False for t in tools)
    params = {t.name: t.inputSchema["properties"] for t in tools}
    assert params["wechat_core_messages"]["order"]["enum"] == ["asc", "desc"]
    assert params["wechat_core_threads"]["sort_by"]["enum"] == ["recency", "activity"]
    assert params["wechat_core_dossier"]["format"]["enum"] == ["markdown", "json"]
    for key in ("cursor", "offset", "latest", "order", "refresh", "enrich_media", "session"):
        assert params["wechat_core_messages"][key]["description"]
    assert params["wechat_core_send_text"]["idempotency_key"]["description"]
    assert "decimal" in params["wechat_core_events"]["cursor"]["description"]
    payload = ListToolsResult(tools=tools).model_dump_json(by_alias=True, exclude_none=True)
    assert len(payload.encode()) <= 33760 * 1.10  # compact UTF-8 tools/list result at wave/batch-3


def test_removed_tools_cannot_run_via_sync_lookup(test_reader):
    server = create_mcp_server(reader=test_reader)
    for name in ("wechat_core_sessions", "wechat_core_search_all"):
        server.remove_tool(name)
        assert name not in server.allowed_tools and name not in server.TOOL_REQUIRED
        assert server.call_tool_sync(name, {"query": "test"})["error_type"] == "ToolNotFound"


@pytest.mark.parametrize("filtered", [False, True])
def test_contact_page_uses_effective_bounds_and_visible_lookahead(test_reader, monkeypatch, filtered):
    if filtered:
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "hidden")
    with contextlib.closing(sqlite3.connect(test_reader.contact_db)) as db, db:
        db.execute("INSERT INTO contact VALUES(2, 'hidden', '', '', '')")
    server = create_mcp_server(reader=test_reader)
    for name in ("wechat_core_contacts", "wechat_contacts"):
        page = server.call_tool_sync(name, {"limit": 0, "offset": -1})
        assert page["limit"] == page["total"] == 1 and page["offset"] == 0
        assert page["has_more"] is (not filtered)
        last = server.call_tool_sync(name, {"limit": 1, "offset": 0 if filtered else 1})
        assert last["total"] == 1 and not last["has_more"]
        assert server.call_tool_sync(name, {"limit": 1001})["limit"] == 1000


@pytest.mark.parametrize("size", [1000, 1001])
def test_full_page_needs_another_row_for_continuation(test_reader, monkeypatch, size):
    rows = [{"username": f"demo_{i}", "content": "match"} for i in range(size)]

    def fetch(*args, limit, offset, **kwargs):
        assert 1 <= limit <= 1000
        return rows[offset:offset + limit]

    for method in ("list_chats", "list_contacts", "search_messages"):
        monkeypatch.setattr(test_reader, method, fetch)
    server = create_mcp_server(reader=test_reader, spotlighting=False)
    for name, args in (
        ("sessions", {}), ("contacts", {}), ("search", {"session": "demo", "query": "match"}),
        ("search_all", {"query": "match"}),
    ):
        page = server.call_tool_sync("wechat_core_" + name, {**args, "limit": 1000})
        assert page["has_more"] is (size > 1000)
        if "query" in args:
            assert page["next_cursor"] == ("cursor_1000" if size > 1000 else None)


async def test_prompt_arguments_and_errors_hide_input_values(test_reader, caplog):
    server = create_mcp_server(reader=test_reader)
    for prompt in await server.list_prompts():
        assert all(arg.description for arg in prompt.arguments)
    with pytest.raises(ValueError, match="prompts/list") as error:
        await server.get_prompt("group_digest", {"group": "demo", "limit": "synthetic-input"})
    assert "synthetic-input" not in str(error.value) + caplog.text


async def test_filtered_triage_prompt_only_suggests_available_tools(test_reader):
    for preset in ("minimal", "search", "read"):
        server = create_mcp_server(reader=test_reader, toolsets=preset)
        prompt = await server.get_prompt("open_loops_triage")
        text = prompt.messages[0].content.text
        assert "do NOT send" in text
        for name in ("wechat_core_unread", "wechat_core_dossier"):
            assert (name in text) == (name in server.allowed_tools)


def test_filtered_instructions_match_advertised_tools(test_reader: HistoryReader):
    search = create_mcp_server(reader=test_reader, toolsets="search")
    assert "wechat_core_search_all" in search.instructions
    assert "wechat_core_unread" not in search.instructions
    assert "draft_only" not in search.instructions
    outbound = create_mcp_server(reader=test_reader, toolsets="outbound", read_only=True)
    assert "Read-only" in outbound.instructions
    assert "wechat_core_reconcile" not in outbound.instructions


@pytest.mark.asyncio
@pytest.mark.parametrize("toolsets", ["minimal", "triage", "search"])
async def test_guidance_uses_only_advertised_tools(test_reader: HistoryReader, toolsets: str):
    server = create_mcp_server(reader=test_reader, toolsets=toolsets, read_only=True, demo_mode=True)
    names = {t.name for t in await server.list_tools()}
    assert set(re.findall(r"\bwechat_\w+", server.instructions)) <= names
    assert ("Alice" in server.instructions) == ({"wechat_core_resolve_session", "wechat_core_messages"} <= names)
    prompts = {
        "pre_meeting_brief": {"contact": "wxid_test1"},
        "search_multimodal_recall": {"query": "Test message"},
        "group_digest": {"group": "group1@chatroom"},
        "open_loops_triage": {},
    }
    assert {p.name for p in await server.list_prompts()} == set(prompts)
    for name, arguments in prompts.items():
        result = await server.get_prompt(name, arguments)
        guidance, _, evidence = result.messages[0].content.text.partition("\n\n")
        assert evidence, name
        references = set(re.findall(r"\bwechat_\w+", guidance))
        assert references <= names, name
        if name == "open_loops_triage":
            assert references == names & {"wechat_core_unread", "wechat_core_dossier"}
            assert "do NOT send anything automatically" in guidance


def test_all_50_tools_registered(test_reader: HistoryReader):
    """Test FastMCP server advertises exactly 50 tools (40 Core + 10 legacy aliases)."""
    server = create_mcp_server(reader=test_reader)
    tools = asyncio.run(server.list_tools())
    assert len(tools) == 50

    tool_names = set(t.name for t in tools)
    assert len(tool_names) == 50
    opt_in = {"wechat_core_moments_interactions", "wechat_core_solitaires", "wechat_core_friend_requests"}
    assert tool_names == set(TOOL_REQUIRED) - opt_in
    for name in opt_in:
        assert server.call_tool_sync(name)["error_type"] == "ToolNotFound"

    # Check key core tools
    assert "wechat_core_health" in tool_names
    assert "wechat_core_sessions" in tool_names
    assert "wechat_core_resolve_session" in tool_names
    assert "wechat_core_stats" in tool_names
    assert "wechat_core_messages" in tool_names
    assert "wechat_core_context" in tool_names
    assert "wechat_core_unread" in tool_names
    assert "wechat_core_dossier" in tool_names
    assert "wechat_core_relationships" in tool_names
    assert "wechat_core_favorites" in tool_names
    assert "wechat_core_timeline" in tool_names
    assert "wechat_core_search" in tool_names
    assert "wechat_core_search_all" in tool_names
    assert "wechat_core_contacts" in tool_names
    assert "wechat_core_events" in tool_names

    # Check legacy aliases
    assert "wechat_stats" in tool_names
    assert "wechat_chats" in tool_names
    assert "wechat_messages" in tool_names
    assert "wechat_search" in tool_names
    assert "wechat_contacts" in tool_names
    assert "wechat_sync" in tool_names


def test_tool_required_arguments_schema_compliance(test_reader: HistoryReader):
    """Verify tool parameter requirements and validation."""
    server = create_mcp_server(reader=test_reader)

    # Calling wechat_core_messages without required 'session'
    res = server.call_tool_sync("wechat_core_messages", {})
    assert res["schema"] == ERROR_SCHEMA
    assert res["error_type"] == "ValidationError"
    assert "Missing required argument: session" in res["message"]
    assert res["retry_unknown"] is False

    # Calling wechat_core_search without required 'query' or 'session'
    res_search = server.call_tool_sync("wechat_core_search", {"session": "test"})
    assert res_search["schema"] == ERROR_SCHEMA
    assert res_search["error_type"] == "ValidationError"
    assert "Missing required argument: query" in res_search["message"]

    # Calling unknown tool returns ToolNotFound
    res_unknown = server.call_tool_sync("wechat_unknown_tool_xyz", {})
    assert res_unknown["schema"] == ERROR_SCHEMA
    assert res_unknown["error_type"] == "ToolNotFound"


def test_safe_error_envelope_and_redaction():
    """Verify wechat.core.error.v1 envelope structure and sensitive data redaction."""
    err = safe_error(
        ValueError("Failed connecting to wxid_user123456789 at /Users/john_doe/secret.db"),
        error_type="ConnectionError",
    )
    assert err["schema"] == ERROR_SCHEMA
    assert err["error_type"] == "ConnectionError"
    assert err["code"] == "ConnectionError"
    assert err["retry_unknown"] is False
    assert "timestamp" in err

    # Redaction checks
    assert "wxid_user123456789" not in err["message"]
    assert "[REDACTED_WXID]" in err["message"]
    assert "/Users/john_doe" not in err["message"]
    assert "/Users/[USER]" in err["message"]


def test_legacy_aliases_parity_and_cursor_rejection(test_reader: HistoryReader):
    """Verify legacy aliases map to core equivalents and reject positive since_id."""
    server = create_mcp_server(reader=test_reader)

    # 1. Stats parity
    core_stats = server.call_tool_sync("wechat_core_stats")
    legacy_stats = server.call_tool_sync("wechat_stats")
    assert core_stats["chats"] == legacy_stats["chats"]
    assert core_stats["messages"] == legacy_stats["messages"]

    # 2. Chats / Sessions parity
    core_sessions = server.call_tool_sync("wechat_core_sessions")
    legacy_chats = server.call_tool_sync("wechat_chats")
    assert len(core_sessions["sessions"]) == len(legacy_chats["sessions"])

    # 3. Messages parity
    core_msgs = server.call_tool_sync("wechat_core_messages", {"session": "wxid_test1"})
    legacy_msgs = server.call_tool_sync("wechat_messages", {"username": "wxid_test1"})
    assert core_msgs["count"] == legacy_msgs["count"]
    assert core_msgs["messages"][0]["content"] == legacy_msgs["messages"][0]["content"]

    # 4. since_id > 0 rejection in wechat_messages
    rejected = server.call_tool_sync("wechat_messages", {"username": "wxid_test1", "since_id": 100})
    assert rejected["schema"] == ERROR_SCHEMA
    assert rejected["error_type"] == "UnsafeLegacyCursor"
    assert "not an incremental cursor" in rejected["message"]


def test_resource_push_event_subscription():
    """Test EventPush resource creation and read."""
    push = EventPush(groups=["group1@chatroom", "group2@chatroom"])
    uri = "wechat-core://events/group1%40chatroom"
    head = asyncio.run(push.read(uri))
    assert head["schema"] == "wechat.core.event-resource.v1"
    assert head["group"] == "group1@chatroom"
    assert head["state"] == "available"


def test_wechat_core_messages_cursor_pagination_advances_offset(tmp_path: Path):
    """Test cursor pagination advances offset across pages in wechat_core_messages."""
    db_storage = tmp_path / "page_storage"
    msg_dir = db_storage / "message"
    msg_dir.mkdir(parents=True)

    tname = md5_table("user_paged")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1700000000);")
        db.execute(f"""
            CREATE TABLE "{tname}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
        """)
        for i in range(1, 6):
            db.execute(
                f'INSERT INTO "{tname}" VALUES({i}, {100 + i}, 1, {i}, 1, {1700000000 + i}, 2, "", "Message {i}", NULL, 0, 0);'
            )
        db.commit()

    reader = HistoryReader(db_storage)
    server = create_mcp_server(reader=reader)

    # Page 1: limit 2
    p1 = server.call_tool_sync("wechat_core_messages", {"session": "user_paged", "limit": 2})
    assert p1["count"] == 2
    assert p1["offset"] == 0
    assert p1["has_more"] is True
    assert isinstance(p1["next_cursor"], str) and p1["next_cursor"].startswith("mc1_")
    assert [m["content"] for m in p1["messages"]] == ["Message 1", "Message 2"]

    # Page 2: with opaque keyset cursor
    p2 = server.call_tool_sync("wechat_core_messages", {"session": "user_paged", "limit": 2, "cursor": p1["next_cursor"]})
    assert p2["count"] == 2
    assert p2["offset"] == 2
    assert p2["has_more"] is True
    assert isinstance(p2["next_cursor"], str) and p2["next_cursor"].startswith("mc1_")
    assert [m["content"] for m in p2["messages"]] == ["Message 3", "Message 4"]

    # Legacy cursor_N input is rejected on wechat_core_messages; offset remains supported
    p2_legacy = server.call_tool_sync("wechat_core_messages", {"session": "user_paged", "limit": 2, "cursor": "cursor_2"})
    assert p2_legacy["schema"] == ERROR_SCHEMA
    assert "Invalid cursor format" in p2_legacy["message"]

    p2_off = server.call_tool_sync("wechat_core_messages", {"session": "user_paged", "limit": 2, "offset": 2})
    assert [m["content"] for m in p2_off["messages"]] == ["Message 3", "Message 4"]
    assert isinstance(p2_off["next_cursor"], str) and p2_off["next_cursor"].startswith("mc1_")

    # Page 3: with opaque keyset cursor
    p3 = server.call_tool_sync("wechat_core_messages", {"session": "user_paged", "limit": 2, "cursor": p2["next_cursor"]})
    assert p3["count"] == 1
    assert p3["offset"] == 4
    assert p3["has_more"] is False
    assert p3["next_cursor"] is None
    assert [m["content"] for m in p3["messages"]] == ["Message 5"]

    # Mutual exclusion check: both cursor and offset > 0
    err = server.call_tool_sync("wechat_core_messages", {"session": "user_paged", "limit": 2, "cursor": "cursor_2", "offset": 2})
    assert err["schema"] == ERROR_SCHEMA
    assert "Use either a snapshot cursor or offset, not both" in err["message"]

    reader.shards.close()


def test_safe_error_details_recursive_sanitization():
    """Test recursive sanitization of details dict inside safe_error."""
    details = {
        "user": "wxid_alice123456789",
        "nested": {
            "path": "/Users/test_user/Library/Containers/com.tencent.xinWeChat",
            "targets": ["wxid_bob987654321", "plain_text"],
        },
        "count": 42,
    }
    err = safe_error("An error occurred", details=details)
    sanitized = err["details"]

    assert sanitized["user"] == "[REDACTED_WXID]"
    assert sanitized["nested"]["path"] == "/Users/[USER]/Library/Containers/com.tencent.xinWeChat"
    assert sanitized["nested"]["targets"][0] == "[REDACTED_WXID]"
    assert sanitized["nested"]["targets"][1] == "plain_text"
    assert sanitized["count"] == 42


@pytest.mark.asyncio
async def test_stdio_reads_synced_messages_without_rest_token(
    synthetic_encrypted_wechat, tmp_path: Path,
) -> None:
    db_dir, key, _ = synthetic_encrypted_wechat
    decrypted = tmp_path / "decrypted"
    runtime = tmp_path / "runtime"
    keys = tmp_path / "keys.json"
    keys.write_text(
        json.dumps({p.relative_to(db_dir).as_posix(): key.hex() for p in db_dir.rglob("*.db")})
    )
    keys.chmod(0o644)
    settings = {
        "db_dir": str(db_dir),
        "decrypted_dir": str(decrypted),
        "keys_file": str(keys),
        "runtime_dir": str(runtime),
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(settings))

    config = load_config(
        config_file=config_file,
        db_dir=db_dir,
        decrypted_dir=decrypted,
        keys_file=keys,
    )
    sync = SyncManager(config).sync_all()
    assert sync.synced == sync.total > 0
    if sys.platform != "win32":
        assert keys.stat().st_mode & 0o777 == 0o600

    stdio_env = {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "WECHAT_DB_DIR": str(db_dir),
        "WECHAT_DECRYPTED_DIR": str(decrypted),
        "WECHAT_KEYS_FILE": str(keys),
        "WECHAT_RUNTIME_DIR": str(runtime),
    }
    if sys.platform == "win32":
        for var in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP", "USERPROFILE"):
            if var in os.environ:
                stdio_env[var] = os.environ[var]
        stdio_env["PYTHONUTF8"] = "1"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "chatvault_mcp.cli", "mcp", "--transport", "stdio", "--config", str(config_file)],
        env=stdio_env,
    )
    async with stdio_client(params) as (receive, send):
        async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=10)) as client:
            await client.initialize()
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert {"wechat_chats", "wechat_messages", "wechat_search", "wechat_sync"} <= tools

            async def call(name, arguments=None):
                result = await client.call_tool(name, arguments)
                assert not result.isError, result.content
                if result.structuredContent is not None:
                    return result.structuredContent
                assert len(result.content) == 1 and isinstance(result.content[0], TextContent)
                return json.loads(result.content[0].text)

            assert (await call("wechat_sync"))["status"] == "synced"
            assert (await call("wechat_chats"))["total"] > 0
            assert (await call("wechat_messages", {"username": "wxid_alice111111"}))["count"] > 0
            assert (await call("wechat_search", {"q": "Hello"}))["matches"] > 0

            assert not (decrypted / "recall-archive.sqlite").exists()
            await call("wechat_core_recalls", {"session": "wxid_alice111111", "refresh": True})

    assert not (runtime / "api-token").exists()
    if sys.platform != "win32":
        assert (decrypted / "recall-archive.sqlite").stat().st_mode & 0o777 == 0o600


def test_core_only_registers_40_tools(test_reader: HistoryReader):
    """create_mcp_server(core_only=True) exposes only the 40 wechat_core_* tools."""
    server = create_mcp_server(reader=test_reader, core_only=True)
    tools = asyncio.run(server.list_tools())
    assert len(tools) == 40
    assert all(t.name.startswith("wechat_core_") for t in tools)


def test_group_members_returns_real_chatroom_members(tmp_path: Path):
    """wechat_core_group_members resolves stored members and pagination from contact.db."""
    db_storage = tmp_path / "db_storage"
    contact_dir = db_storage / "contact"
    contact_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);"
        )
        db.execute("CREATE TABLE name2id(username TEXT PRIMARY KEY);")
        db.execute("CREATE TABLE chat_room(id INT PRIMARY KEY, username TEXT, owner TEXT);")
        db.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")
        db.execute("INSERT INTO contact VALUES(1, 'wxid_owner', 'a1', 'OwnerRemark', 'OwnerNick');")
        db.execute("INSERT INTO contact VALUES(2, 'wxid_member2', '', '', 'MemberTwo');")
        db.execute("INSERT INTO name2id(rowid, username) VALUES(1, 'wxid_owner'), (2, 'wxid_member2');")
        db.execute("INSERT INTO chat_room VALUES(10, 'group1@chatroom', 'wxid_owner');")
        db.execute("INSERT INTO chatroom_member VALUES(10, 1), (10, 2), (10, 999);")
        db.commit()

    server = create_mcp_server(reader=HistoryReader(db_storage))
    page1 = server.call_tool_sync(
        "wechat_core_group_members", {"group": "group1@chatroom", "limit": 2, "offset": 0}
    )
    assert page1["total"] == 3
    assert page1["unresolved_count"] == 1
    assert page1["has_more"] is True
    assert page1["members"][0]["username"] == "wxid_owner"
    assert page1["members"][0]["is_owner"] is True
    assert page1["members"][0]["display_name"] == "OwnerRemark"
    assert page1["members"][1]["display_name"] == "MemberTwo"


def test_health_queue_operation_reconcile_and_honest_unsupported_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify real health/queue/ledger integration and honest NotImplementedError on unsupported tools."""

    db_storage = tmp_path / "db_storage"
    msg_dir = db_storage / "message"
    msg_dir.mkdir(parents=True)
    tname = md5_table("filehelper")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1700000000);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_self', 0);")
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
        db.commit()

    monkeypatch.delenv("WECHAT_SEND_API", raising=False)
    monkeypatch.delenv("ONEBOT_SEND_API", raising=False)
    ledger_path = tmp_path / "runtime" / "outbound.sqlite"
    cfg = Config(
        db_dir=db_storage,
        wechat_base_dir=tmp_path,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=db_storage,
        decoded_image_dir=tmp_path / "decoded_imgs",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_self",
        media_export_dir=tmp_path / "media_export",
        audio_export_dir=tmp_path / "decoded_audio",
    )
    server = create_mcp_server(config=cfg, reader=HistoryReader(db_storage))

    # Cold health check must not create outbound.sqlite and reports disabled send scope
    health = server.call_tool_sync("wechat_core_health")
    assert health["status"] == "ok"
    assert health["db_available"] is True
    assert health["send_scope"] == "disabled"
    assert not ledger_path.exists()

    # Honest NotImplementedError instead of fake queued/completed envelopes
    for tool_name, args in (
        ("wechat_core_download_original", {"session": "filehelper", "source_server_id": "1"}),
        ("wechat_core_media_operation", {"operation_id": "op_1"}),
        (
            "wechat_core_reply_quote",
            {"body": "hi", "idempotency_key": "k", "source_server_id": "1", "target": "filehelper"},
        ),
    ):
        res = server.call_tool_sync(tool_name, args)
        assert res["schema"] == ERROR_SCHEMA
        assert res["error_type"] == "NotImplementedError"

    # Pause queue -> reflected in health -> resume -> send via mock HTTP adapter -> operation_get + reconcile
    q_paused = server.call_tool_sync("wechat_core_queue_control", {"paused": True})
    assert q_paused["paused"] is True
    assert server.call_tool_sync("wechat_core_health")["queue"]["paused"] is True

    server.call_tool_sync("wechat_core_queue_control", {"paused": False})
    monkeypatch.setenv("WECHAT_SEND_API", "http://127.0.0.1:19999/send_private_msg")

    class _Resp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return None
        def read(self, size=None):
            return b'{"status":"ok","retcode":0}'

    monkeypatch.setattr("chatvault_mcp.reply.transport._open_send", lambda req, timeout: _Resp())
    sent = server.call_tool_sync(
        "wechat_core_send_text",
        {"target": "filehelper", "body": "ping", "idempotency_key": "k_mcp_1"},
    )
    assert sent["status"] == "ok"

    op = server.call_tool_sync("wechat_core_operation_get", {"idempotency_key": "k_mcp_1"})
    assert op["status"] == "sent"
    assert op["target"] == "filehelper"

    rec = server.call_tool_sync(
        "wechat_core_reconcile", {"idempotency_key": "k_mcp_1", "confirm": True}
    )
    assert rec["status"] == "sent"
    assert rec["state_confirmed_from_local_proof"] is False


def test_mcp_media_tools_wire_to_media_manager(tmp_path: Path):
    """Verify media_status, media_inbox, media_export, and image_derive via MCP tools."""
    base_dir = tmp_path / "acct"
    db_dir = base_dir / "db_storage"
    msg_dir = db_dir / "message"
    hl_dir = db_dir / "hardlink"
    msg_dir.mkdir(parents=True)
    hl_dir.mkdir(parents=True)

    import hashlib
    session = "wxid_alice"
    chat_md5 = hashlib.md5(session.encode("utf-8")).hexdigest()
    img_dir = base_dir / "msg" / "attach" / chat_md5 / "2026-12" / "Img"
    img_dir.mkdir(parents=True)

    # Plain PNG wrapped in legacy XOR DAT
    png = b"\x89PNG\r\n\x1a\n" + (b"\x00\x00\x00\rIHDR" + b"\x00\x00\x01\x00\x00\x00\x00\x80\x08\x02\x00\x00\x00\x00\x00\x00\x00")
    xor_dat = bytes(b ^ 0x5A for b in png)
    md5 = hashlib.md5(xor_dat).hexdigest()
    (img_dir / f"{md5}.dat").write_bytes(xor_dat)

    with contextlib.closing(sqlite3.connect(hl_dir / "hardlink.db")) as hdb, hdb:
        hdb.execute("CREATE TABLE dir2id(username TEXT PRIMARY KEY);")
        hdb.execute("INSERT INTO dir2id(rowid, username) VALUES (1, ?), (2, '2026-12');", (chat_md5,))
        hdb.execute("CREATE TABLE image_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT);")
        hdb.execute("INSERT INTO image_hardlink_info_v4 VALUES (?, ?, ?, 1, 2, 2);", (md5, f"{md5}.dat", len(xor_dat)))
        hdb.commit()

    tname = md5_table(session)
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1700000000);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, ?, 0);", (session,))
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
        db.execute(
            f'INSERT INTO "{tname}" VALUES(1, 501, 3, 1, 1, 1700000000, 2, "", ?, NULL, 0, 0);',
            (f'<msg><img md5="{md5}" length="{len(xor_dat)}" /></msg>',),
        )
        db.commit()

    cfg = Config(
        db_dir=db_dir,
        wechat_base_dir=base_dir,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=db_dir,
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_self",
        media_export_dir=tmp_path / "media_export",
        audio_export_dir=tmp_path / "decoded_audio",
    )
    server = create_mcp_server(config=cfg, reader=HistoryReader(db_dir))

    st = server.call_tool_sync("wechat_core_media_status", {"group": session, "source_server_id": "501"})
    assert st["media_bytes_available"] is True
    assert st["encrypted_container"] == "dat_xor"

    exp = server.call_tool_sync(
        "wechat_core_media_export",
        {"resource_id": "default", "session": session, "source_server_id": "501"},
    )
    assert Path(exp["exported_path"]).read_bytes() == xor_dat

    drv = server.call_tool_sync(
        "wechat_core_image_derive",
        {"resource_id": "default", "session": session, "source_server_id": "501"},
    )
    assert drv["format"] == "PNG"
    assert drv["width"] == 256
    assert drv["height"] == 128
    assert Path(drv["image_path"]).read_bytes() == png


def test_redact_sensitive_linux_windows_and_bearer_tokens():
    msg = (
        "Failed at /home/test_user/db and C:\\Users\\test_user\\data "
        "with Authorization: Bearer super-secret-jwt and ?token=tok123"
    )
    redacted = redact_sensitive(msg)
    assert "/home/test_user" not in redacted
    assert "/home/[USER]" in redacted
    assert "C:\\Users\\test_user" not in redacted
    assert "C:\\Users\\[USER]" in redacted
    assert "super-secret-jwt" not in redacted
    assert "Bearer [REDACTED_TOKEN]" in redacted
    assert "tok123" not in redacted


def test_reconcile_does_not_confirm_when_self_wxid_is_empty(tmp_path: Path):
    import time

    db_storage = tmp_path / "db_storage"
    msg_dir = db_storage / "message"
    msg_dir.mkdir(parents=True)
    tname = md5_table("wxid_alice")
    now = int(time.time())
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(?);", (now,))
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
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
        # Inbound message from wxid_alice with matching text
        db.execute(
            f'INSERT INTO "{tname}" VALUES(1, 701, 1, 1, 1, ?, 2, "", "hello", NULL, 0, 0);',
            (now,),
        )
        db.commit()

    ledger_path = tmp_path / "runtime" / "outbound.sqlite"
    ledger = OutboundLedger(ledger_path)
    from chatvault_mcp.reply.models import OutboundRequest

    ledger.enqueue(OutboundRequest("k_inbound", "wxid_alice", "hello"))
    ledger.mark_failed("k_inbound", "timed out")

    cfg = Config(
        db_dir=db_storage,
        wechat_base_dir=tmp_path,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=db_storage,
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid="",
    )
    server = create_mcp_server(
        config=cfg, reader=HistoryReader(db_storage), outbound_ledger=ledger
    )
    rec = server.call_tool_sync(
        "wechat_core_reconcile", {"idempotency_key": "k_inbound", "confirm": True}
    )
    assert rec["state_confirmed_from_local_proof"] is False
    assert rec["status"] == "failed"


def test_mcp_resources_prompts_and_include_index_preserve_default_catalog(tmp_path: Path):
    """MCP Resources, Prompts, and search include_index work while preserving exact 50 tools."""
    import time
    from chatvault_mcp.db.favorites import FavoritesReader
    from chatvault_mcp.db.multimodal_index import INDEX_FILENAME, MultimodalIndex

    db_storage = tmp_path / "decrypted"
    msg_dir = db_storage / "message"
    contact_dir = db_storage / "contact"
    fav_dir = db_storage / "favorite"
    for d in (msg_dir, contact_dir, fav_dir):
        d.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice Boss', 'Alice');")
        cdb.execute("INSERT INTO contact VALUES(2, 'group1@chatroom', '', '', 'Dev Team');")
        cdb.commit()

    t_alice = md5_table("wxid_alice")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
        mdb.execute("INSERT INTO TimeStamp VALUES(?);", (now - 1000,))
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
        mdb.execute(
            f"""
            CREATE TABLE "{t_alice}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
            """
        )
        mdb.execute(
            f'INSERT INTO "{t_alice}" VALUES(1, 10, 1, 1, 1, ?, 3, "", "Design review at 3pm?", NULL, 0, 0);',
            (now - 200,),
        )
        mdb.commit()

    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as fdb, fdb:
        fdb.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT, content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT);"
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(1, 200, 5, ?, '<favitem><title>API Design RFC</title><link>https://example.com/rfc</link><fromusr>wxid_alice</fromusr></favitem>', 's1', 'wxid_alice', '', 0);",
            (now - 100,),
        )
        fdb.commit()

    cfg = Config(
        db_dir=db_storage,
        wechat_base_dir=tmp_path,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=db_storage,
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_self",
    )
    server = create_mcp_server(config=cfg, reader=HistoryReader(db_storage))

    # Tool count invariant and no unsolicited multimodal-index.sqlite on startup
    assert not (db_storage / INDEX_FILENAME).exists()

    async def _inspect() -> dict:
        tools = await server.list_tools()
        resources = await server.list_resources()
        templates = await server.list_resource_templates()
        prompts = await server.list_prompts()
        health_res = await server.read_resource("wechat-core://health")
        fav_res = await server.read_resource("wechat-core://favorites")
        fav_search_res = await server.read_resource("wechat-core://favorites/search/RFC")
        dossier_res = await server.read_resource("wechat-core://dossier/wxid_alice")
        stats_res = await server.read_resource("wechat-core://index/stats")
        prompt_brief = await server.get_prompt("pre_meeting_brief", {"contact": "Alice Boss"})
        prompt_recall = await server.get_prompt("search_multimodal_recall", {"query": "Design"})
        prompt_group = await server.get_prompt("group_digest", {"group": "group1@chatroom"})
        return {
            "tools": len(tools),
            "resources": {str(r.uri) for r in resources},
            "templates": {str(t.uriTemplate) for t in templates},
            "prompts": {p.name for p in prompts},
            "health": json.loads(health_res[0].content),
            "fav": json.loads(fav_res[0].content),
            "fav_search": json.loads(fav_search_res[0].content),
            "dossier": json.loads(dossier_res[0].content),
            "stats": json.loads(stats_res[0].content),
            "brief_text": prompt_brief.messages[0].content.text,
            "recall_text": prompt_recall.messages[0].content.text,
            "group_text": prompt_group.messages[0].content.text,
        }

    out = asyncio.run(_inspect())
    assert out["tools"] == 50
    assert "wechat-core://health" in out["resources"]
    assert "wechat-core://favorites" in out["resources"]
    assert "wechat-core://index/stats" in out["resources"]
    assert "wechat-core://dossier/{contact}" in out["templates"]
    assert "wechat-core://favorites/search/{query}" in out["templates"]
    assert {"pre_meeting_brief", "search_multimodal_recall", "group_digest"}.issubset(out["prompts"])
    assert "favorites" in out["health"]["capabilities"]
    assert out["fav"]["total"] == 1
    assert out["fav_search"]["total"] == 1
    assert out["dossier"]["found"] is True
    assert out["stats"]["exists"] is False
    assert "Design review at 3pm?" in out["brief_text"]
    assert "API Design RFC" in out["recall_text"]
    assert "Group Digest Context" in out["group_text"]
    assert not (db_storage / INDEX_FILENAME).exists()

    # Build index (Favorites + Chats) and verify search_all(include_index=True) and index/stats resource include both
    chat_reader = HistoryReader(db_storage)
    idx = MultimodalIndex(db_storage)
    idx.index_favorites(FavoritesReader(db_storage))
    chat_idx_res = idx.index_chats(chat_reader)
    assert chat_idx_res["indexed"] == 1

    async def _post_index_stats() -> dict:
        res = await server.read_resource("wechat-core://index/stats")
        return json.loads(res[0].content)

    post_stats = asyncio.run(_post_index_stats())
    assert post_stats["exists"] is True
    assert post_stats["by_kind"].get("favorite") == 1
    assert post_stats["by_kind"].get("chat") == 1

    combined = server.call_tool_sync("wechat_core_search_all", {"query": "Design", "include_index": True})
    assert combined["matches"] == 1
    assert combined["index_matches"] == 2
    assert {r["source_kind"] for r in combined["index_results"]} == {"favorite", "chat"}
    assert combined["favorite_matches"] == 1


def test_core_only_env_var_and_serve_flag_forwarding(
    tmp_path: Path, test_reader: HistoryReader, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WECHAT_MCP_CORE_ONLY env var and `serve --core-only` expose only the 40 core tools unless overridden."""
    from click.testing import CliRunner

    from chatvault_mcp.cli import main

    monkeypatch.setenv("WECHAT_MCP_CORE_ONLY", "1")
    env_core = create_mcp_server(reader=test_reader)
    env_tools = asyncio.run(env_core.list_tools())
    assert len(env_tools) == 40
    assert env_core.call_tool_sync("wechat_chats")["error_type"] == "ToolNotFound"

    explicit_full = create_mcp_server(reader=test_reader, core_only=False)
    full_tools = asyncio.run(explicit_full.list_tools())
    assert len(full_tools) == 50

    # serve --mode mcp --core-only and --mode all --core-only forward core_only=True
    monkeypatch.delenv("WECHAT_MCP_CORE_ONLY", raising=False)
    seen_core_only: list[bool] = []

    class _FakeServer:
        def __init__(self):
            from types import SimpleNamespace

            self.settings = SimpleNamespace()

        def run(self, *, transport):
            assert transport == "stdio"

        def sse_app(self):
            assert (self.settings.host, self.settings.port) == ("127.0.0.1", 8301)
            return object()

    def _fake_create(*_args, **kwargs):
        seen_core_only.append(bool(kwargs.get("core_only")))
        return _FakeServer()

    dummy_cfg = Config(
        db_dir=tmp_path / "db",
        wechat_base_dir=tmp_path / "base",
        keys_file=tmp_path / "keys.json",
        decrypted_dir=tmp_path / "dec",
        decoded_image_dir=tmp_path / "imgs",
        runtime_dir=tmp_path / "rt",
        wxid="wxid_self",
    )
    monkeypatch.setattr("chatvault_mcp.mcp.create_mcp_server", _fake_create)
    monkeypatch.setattr("chatvault_mcp.cli._load_cli_config_strict", lambda *_a, **_kw: (dummy_cfg, None))
    monkeypatch.setattr("chatvault_mcp.cli.load_config", lambda *_a, **_kw: dummy_cfg)
    monkeypatch.setattr("chatvault_mcp.api.create_api_app", lambda *_a, **_kw: object())
    monkeypatch.setattr("uvicorn.run", lambda *_a, **_kw: None)

    res_mcp = CliRunner().invoke(main, ["serve", "--mode", "mcp", "--core-only"])
    assert res_mcp.exit_code == 0, res_mcp.output
    res_all = CliRunner().invoke(main, ["serve", "--mode", "all", "--core-only"])
    assert res_all.exit_code == 0, res_all.output
    assert seen_core_only == [True, True]


def test_mcp_media_export_extract_text_and_image_return_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wechat_core_media_export(extract_text=True) and wechat_core_image_derive(return_image=True) return extracted text & native ImageContent."""
    import struct
    import zipfile

    docx_file = tmp_path / "Contract.docx"
    with zipfile.ZipFile(docx_file, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/word/2006/main">'
            "<w:body><w:p><w:r><w:t>Signed milestone deliverables</w:t></w:r></w:p></w:body></w:document>",
        )

    ihdr = struct.pack(">IIBBBBB", 160, 120, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
        + b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"
    )
    img_file = tmp_path / "small.png"
    img_file.write_bytes(png_bytes)

    class _FakeMediaMgr:
        def export_media(self, resource_id: str, session: str, source_server_id: str):
            if source_server_id == "10":
                return {
                    "schema": "wechat.core.media.export.v1",
                    "exported_path": str(docx_file),
                    "sha256": "abc",
                    "size": docx_file.stat().st_size,
                    "resource_id": resource_id,
                    "media_type": "file",
                }
            return {
                "schema": "wechat.core.media.export.v1",
                "exported_path": str(img_file),
                "sha256": "def",
                "size": len(png_bytes),
                "resource_id": resource_id,
                "media_type": "image",
            }

        def derive_image(self, resource_id: str, session: str, source_server_id: str):
            return {
                "schema": "wechat.core.media.image-derivation.v1",
                "image_path": str(img_file),
                "format": "PNG",
                "width": 160,
                "height": 120,
                "size": len(png_bytes),
                "source_container": "plain",
                "resource_id": resource_id,
            }

    class _MinReader:
        shards = None
        contact_db = None
        session_db = None
        db_dir = None

        def list_chats(self, limit=100, offset=0):
            return [{"username": "wxid_docuser", "display_name": "DocUser"}]

    monkeypatch.delenv("WECHAT_EXCLUDED_CONTACTS", raising=False)
    server = create_mcp_server(reader=_MinReader(), media_manager=_FakeMediaMgr(), core_only=True)

    async def _exercise() -> None:
        tools = await server.list_tools()
        assert len(tools) == 40

        exp_plain = server.call_tool_sync(
            "wechat_core_media_export",
            {"resource_id": "default", "session": "wxid_docuser", "source_server_id": "10"},
        )
        assert "document_text" not in exp_plain

        exp_doc = server.call_tool_sync(
            "wechat_core_media_export",
            {
                "resource_id": "default",
                "session": "wxid_docuser",
                "source_server_id": "10",
                "extract_text": True,
            },
        )
        assert exp_doc["document_text"]["status"] == "ok"
        assert "Signed milestone deliverables" in exp_doc["document_text"]["text"]

        exp_non_file = server.call_tool_sync(
            "wechat_core_media_export",
            {
                "resource_id": "default",
                "session": "wxid_docuser",
                "source_server_id": "11",
                "extract_text": True,
            },
        )
        assert exp_non_file["document_text"]["status"] == "unsupported"

        res_list = await server.call_tool(
            "wechat_core_image_derive",
            {
                "resource_id": "default",
                "session": "wxid_docuser",
                "source_server_id": "11",
                "return_image": True,
            },
        )
        assert len(res_list) == 2
        assert isinstance(res_list[0], TextContent)
        assert isinstance(res_list[1], ImageContent)
        meta = json.loads(res_list[0].text)
        assert meta["inline_image"]["mime_type"] == "image/png"
        assert meta["inline_image"]["resized"] is False
        assert res_list[1].mimeType == "image/png"

    asyncio.run(_exercise())


def test_toolsets_and_read_only_env_var_precedence(
    test_reader: HistoryReader, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CHATVAULT_MCP_TOOLSETS/READ_ONLY take precedence over WECHAT_MCP_* legacy env vars."""
    for key in (
        "CHATVAULT_MCP_CORE_ONLY",
        "WECHAT_MCP_CORE_ONLY",
        "CHATVAULT_MCP_TOOLSETS",
        "WECHAT_MCP_TOOLSETS",
        "CHATVAULT_MCP_READ_ONLY",
        "WECHAT_MCP_READ_ONLY",
    ):
        monkeypatch.delenv(key, raising=False)

    # Default backwards compatibility: 50 tools
    assert len(asyncio.run(create_mcp_server(reader=test_reader).list_tools())) == 50

    # Legacy WECHAT_MCP_TOOLSETS fallback
    monkeypatch.setenv("WECHAT_MCP_TOOLSETS", "minimal")
    srv_legacy_ts = create_mcp_server(reader=test_reader)
    assert len(asyncio.run(srv_legacy_ts.list_tools())) == 7

    # CHATVAULT_MCP_TOOLSETS overrides WECHAT_MCP_TOOLSETS
    monkeypatch.setenv("CHATVAULT_MCP_TOOLSETS", "read,search")
    srv_primary_ts = create_mcp_server(reader=test_reader)
    assert len(asyncio.run(srv_primary_ts.list_tools())) == 18

    # Legacy WECHAT_MCP_READ_ONLY=1 overrides --toolsets outbound fail-closed
    monkeypatch.setenv("WECHAT_MCP_READ_ONLY", "1")
    srv_ro_legacy = create_mcp_server(reader=test_reader, toolsets="outbound")
    ro_names = {t.name for t in asyncio.run(srv_ro_legacy.list_tools())}
    assert ro_names == {"wechat_core_operation_get"}
    assert srv_ro_legacy.call_tool_sync(
        "wechat_core_send_text",
        {"target": "wxid_test1", "body": "x", "idempotency_key": "k1"},
    )["error_type"] == "ToolNotFound"

    # CHATVAULT_MCP_READ_ONLY=0 overrides WECHAT_MCP_READ_ONLY=1
    monkeypatch.setenv("CHATVAULT_MCP_READ_ONLY", "0")
    srv_rw_primary = create_mcp_server(reader=test_reader, toolsets="outbound")
    assert len(asyncio.run(srv_rw_primary.list_tools())) == 5

    # CHATVAULT_MCP_READ_ONLY=1 overrides WECHAT_MCP_READ_ONLY=0
    monkeypatch.setenv("WECHAT_MCP_READ_ONLY", "0")
    monkeypatch.setenv("CHATVAULT_MCP_READ_ONLY", "1")
    srv_ro_primary = create_mcp_server(reader=test_reader, toolsets="all")
    assert len(asyncio.run(srv_ro_primary.list_tools())) == 37


@pytest.mark.asyncio
async def test_stdio_read_only_snapshot_and_cursors(tmp_path: Path) -> None:
    from chatvault_mcp.demo import create_demo_workspace

    workspace = create_demo_workspace(tmp_path / "demo")
    session = workspace.sample_ids["image_session"]
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "chatvault_mcp.cli", "mcp", "--demo", "--demo-dir", str(workspace.root_dir), "--read-only"],
        env={"HOME": str(tmp_path), "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
    )
    async with stdio_client(params) as streams, ClientSession(*streams, read_timeout_seconds=timedelta(seconds=15)) as client:
        init = await client.initialize()

        async def call(name, **arguments):
            response = await client.call_tool(name, arguments)
            body = json.loads(response.content[0].text)
            assert response.isError == (body.get("schema") == ERROR_SCHEMA)
            return body

        assert init.serverInfo.version == __version__
        for args in (
            {"cursor": "synthetic-input"},
            {"session": session, "limit": "synthetic-input"},
            {"session": session, "order": "synthetic-input"},
            {"session": session, "misspelled_filter": "synthetic-input"},
        ):
            error = await call("wechat_core_messages", **args)
            assert error["error_type"] == "ValidationError"
            assert "synthetic-input" not in str(error)

        first = await call("wechat_core_messages", session=session)
        assert any(row.get("restored_from_recall") for row in first["messages"])
        for name, field in (("wechat_core_messages", "session"), ("wechat_messages", "username")):
            past_end = await call(name, **{field: session}, offset=99)
            assert not past_end["messages"]
            assert not past_end["has_more"] and past_end["next_cursor"] is None
            legacy_err = await call(name, **{field: session}, cursor="cursor_99")
            assert legacy_err["schema"] == ERROR_SCHEMA
            assert "cursor" in legacy_err["message"].lower()

        bad_cursor = "测试🙂" * 1000
        for name, args in (
            ("wechat_core_messages", {"session": session}),
            ("wechat_core_search", {"session": session, "query": "test"}),
            ("wechat_core_search_all", {"query": "test"}),
            ("wechat_core_events", {"group": session}),
            ("wechat_core_timeline", {}),
            ("wechat_messages", {"username": session}),
            ("wechat_search", {"q": "test"}),
        ):
            error = await call(name, **args, cursor=bad_cursor)
            assert error["schema"] == ERROR_SCHEMA and error["code"] == "invalid_cursor"
            assert "cursor" in error["message"].lower()
            assert bad_cursor not in str(error)

        page = await call("wechat_core_messages", session=session, enrich_media="auto")
        assert page["media_enrichment"]["mode"] == "cached"
        assert "draft_only" not in init.instructions


@pytest.mark.asyncio
async def test_stdio_mcp_toolsets_and_read_only_enforcement(tmp_path: Path) -> None:
    """Real stdio ClientSession enforces --toolsets and fail-closed --read-only over MCP wire."""
    demo_dir = tmp_path / "demo_ws"
    base_env = {
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "HOME": str(tmp_path),
    }
    if sys.platform == "win32":
        for var in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP", "USERPROFILE"):
            if var in os.environ:
                base_env[var] = os.environ[var]
        base_env["PYTHONUTF8"] = "1"

    # 1. --toolsets minimal --read-only
    params_minimal = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "chatvault_mcp.cli",
            "mcp",
            "--transport",
            "stdio",
            "--demo",
            "--demo-dir",
            str(demo_dir),
            "--toolsets",
            "minimal",
            "--read-only",
        ],
        env=base_env,
    )
    async with stdio_client(params_minimal) as (receive, send):
        async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=15)) as client:
            await client.initialize()
            listed = await client.list_tools()
            names = {t.name for t in listed.tools}
            assert len(names) == 7
            assert "wechat_core_health" in names
            assert "wechat_core_send_text" not in names

            ok_res = await client.call_tool("wechat_core_health", {})
            assert not ok_res.isError

            blocked_res = await client.call_tool(
                "wechat_core_send_text",
                {"target": "wxid_alice", "body": "blocked", "idempotency_key": "k1"},
            )
            assert blocked_res.isError
            assert json.loads(blocked_res.content[0].text)["error_type"] == "ToolNotFound"

    # 2. WECHAT_MCP_READ_ONLY=1 overrides --toolsets outbound fail-closed
    params_ro_env = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "chatvault_mcp.cli",
            "mcp",
            "--transport",
            "stdio",
            "--demo",
            "--demo-dir",
            str(demo_dir),
            "--toolsets",
            "outbound",
        ],
        env={**base_env, "WECHAT_MCP_READ_ONLY": "1"},
    )
    async with stdio_client(params_ro_env) as (receive, send):
        async with ClientSession(receive, send, read_timeout_seconds=timedelta(seconds=15)) as client:
            await client.initialize()
            listed = await client.list_tools()
            assert {t.name for t in listed.tools} == {"wechat_core_operation_get"}
            blocked_send = await client.call_tool(
                "wechat_core_send_text",
                {"target": "wxid_alice", "body": "blocked", "idempotency_key": "k2"},
            )
            assert blocked_send.isError



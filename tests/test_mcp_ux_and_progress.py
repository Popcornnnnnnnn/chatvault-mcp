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

"""Behavioral tests for MCP ToolAnnotations, server instructions, progress, and cancellation."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from typing import Any

import anyio
from mcp import ClientSession
from mcp.server.fastmcp import FastMCP
from mcp.shared.message import SessionMessage
import pytest

from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.desk.api import READ as DESK_READ
from chatvault_mcp.mcp.connection import create_connection_server
from chatvault_mcp.mcp.desktop import install_desktop
from chatvault_mcp.mcp.media_jobs import install_media
from chatvault_mcp.mcp.metadata import (
    CONNECTION_SERVER_INSTRUCTIONS,
    CORE_SERVER_INSTRUCTIONS,
    EXTERNAL_ACTION,
    LOCAL_JOB_ACTION,
    LOCAL_STATE_IDEMPOTENT,
    READ_ONLY_LOCAL,
    READ_ONLY_SERVER_INSTRUCTIONS,
    TOOL_ANNOTATIONS,
    TOOLSET_PRESETS,
    TOOLSETS,
    VALID_TOOLSET_NAMES,
    is_read_only_tool,
    parse_toolsets,
    resolve_allowed_tools,
    tool_annotation_for,
)
from chatvault_mcp.mcp.progress import (
    OperationCancelledError,
    OperationMonitor,
    check_cancelled,
    report_progress,
    run_sync_with_progress,
)
from chatvault_mcp.mcp.sandbox import install_sandbox
from chatvault_mcp.mcp.server import TOOL_REQUIRED, create_mcp_server
from chatvault_mcp.mcp.social import install_social


def _build_multi_session_reader(tmp_path: Path) -> tuple[Config, HistoryReader]:
    """Create a synthetic multi-session DB + one XOR-encoded PNG for MCP tests."""
    base_dir = tmp_path / "acct"
    db_dir = base_dir / "db_storage"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    hl_dir = db_dir / "hardlink"
    for d in (msg_dir, contact_dir, session_dir, hl_dir):
        d.mkdir(parents=True, exist_ok=True)

    sessions = [
        ("wxid_alice", "Alice", "Deploy alpha checklist", 1700000300),
        ("wxid_bob", "Bob", "Deploy beta checklist", 1700000200),
        ("wxid_charlie", "Charlie", "Deploy gamma checklist", 1700000100),
    ]

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);"
        )
        for idx, (uname, nick, _, _) in enumerate(sessions, start=1):
            cdb.execute("INSERT INTO contact VALUES(?, ?, '', ?, ?);", (idx, uname, nick, nick))
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        for uname, _, text, ts in sessions:
            sdb.execute("INSERT INTO SessionTable VALUES(?, 1, 0, ?, ?, ?);", (uname, text, ts, uname))
        sdb.commit()

    # Create a tiny valid XOR-encoded PNG attached to wxid_alice server_id=501
    chat_md5 = hashlib.md5(b"wxid_alice").hexdigest()
    img_dir = base_dir / "msg" / "attach" / chat_md5 / "2026-12" / "Img"
    img_dir.mkdir(parents=True, exist_ok=True)
    png = b"\x89PNG\r\n\x1a\n" + (
        b"\x00\x00\x00\rIHDR"
        + b"\x00\x00\x00\x10\x00\x00\x00\x10\x08\x02\x00\x00\x00\x00\x00\x00\x00"
    )
    xor_dat = bytes(b ^ 0x5A for b in png)
    img_md5 = hashlib.md5(xor_dat).hexdigest()
    (img_dir / f"{img_md5}.dat").write_bytes(xor_dat)

    with contextlib.closing(sqlite3.connect(hl_dir / "hardlink.db")) as hdb, hdb:
        hdb.execute("CREATE TABLE dir2id(username TEXT PRIMARY KEY);")
        hdb.execute(
            "INSERT INTO dir2id(rowid, username) VALUES (1, ?), (2, '2026-12');",
            (chat_md5,),
        )
        hdb.execute(
            "CREATE TABLE image_hardlink_info_v4("
            "md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT);"
        )
        hdb.execute(
            "INSERT INTO image_hardlink_info_v4 VALUES (?, ?, ?, 1, 2, 2);",
            (img_md5, f"{img_md5}.dat", len(xor_dat)),
        )
        hdb.commit()

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
        mdb.execute("INSERT INTO TimeStamp VALUES(1700000300);")
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        for idx, (uname, _, _, _) in enumerate(sessions, start=1):
            mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 0);", (idx, uname))
        for idx, (uname, _, text, ts) in enumerate(sessions, start=1):
            tname = md5_table(uname)
            mdb.execute(
                f"""
                CREATE TABLE "{tname}"(
                    local_id INT, server_id INT, local_type INT, sort_seq INT,
                    real_sender_id INT, create_time INT, status INT, source TEXT,
                    message_content TEXT, compress_content TEXT,
                    WCDB_CT_message_content INT, WCDB_CT_source INT
                );
                """
            )
            mdb.execute(
                f'INSERT INTO "{tname}" VALUES(1, ?, 1, 10, ?, ?, 2, "", ?, NULL, 0, 0);',
                (100 + idx, idx, ts, text),
            )
            if uname == "wxid_alice":
                mdb.execute(
                    f'INSERT INTO "{tname}" VALUES(2, 501, 3, 20, 1, ?, 2, "", ?, NULL, 0, 0);',
                    (ts + 1, f'<msg><img md5="{img_md5}" length="{len(xor_dat)}" /></msg>'),
                )
        mdb.commit()

    cfg = Config(
        db_dir=db_dir,
        wechat_base_dir=base_dir,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=db_dir,
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_me",
        media_export_dir=tmp_path / "media_export",
        audio_export_dir=tmp_path / "decoded_audio",
    )
    return cfg, HistoryReader(db_dir)


def test_core_server_annotations_instructions_and_schema_hygiene(tmp_path: Path) -> None:
    """All explicitly selected tools carry exact ToolAnnotations, instructions, and clean schemas."""
    cfg, reader = _build_multi_session_reader(tmp_path)
    try:
        assert set(TOOL_REQUIRED.keys()).issubset(TOOL_ANNOTATIONS.keys())
        with pytest.raises(KeyError):
            tool_annotation_for("wechat_nonexistent_tool")

        full_server = create_mcp_server(config=cfg, reader=reader, core_only=False, toolsets="all")
        core_server = create_mcp_server(config=cfg, reader=reader, core_only=True, toolsets="all")

        assert full_server.instructions == CORE_SERVER_INSTRUCTIONS
        assert core_server.instructions == CORE_SERVER_INSTRUCTIONS
        for expected_phrase in (
            "wechat_core_resolve_session",
            "wechat_core_unread",
            "latest=True",
            "compact=True",
            "draft_only=True",
            "idempotency_key",
            "wechat_core_reconcile",
        ):
            assert expected_phrase in CORE_SERVER_INSTRUCTIONS

        full_tools = asyncio.run(full_server.list_tools())
        core_tools = asyncio.run(core_server.list_tools())
        assert len(full_tools) == 53
        assert len(core_tools) == 43

        by_name = {tool.name: tool for tool in full_tools}
        assert set(by_name.keys()) == set(TOOL_REQUIRED.keys())

        for tool in full_tools:
            assert tool.annotations is not None, f"{tool.name} missing annotations"
            assert tool.annotations == TOOL_ANNOTATIONS[tool.name]
            props = tool.inputSchema.get("properties", {})
            required = tool.inputSchema.get("required", [])
            assert "ctx" not in props, f"{tool.name} leaked ctx into inputSchema.properties"
            assert "ctx" not in required, f"{tool.name} leaked ctx into inputSchema.required"
            assert sorted(required) == sorted(TOOL_REQUIRED[tool.name])

        # Semantic checks on key tool categories
        for ro_name in (
            "wechat_core_health",
            "wechat_core_messages",
            "wechat_core_search_all",
            "wechat_core_dossier",
            "wechat_core_unread",
            "wechat_stats",
        ):
            ann = by_name[ro_name].annotations
            assert ann == READ_ONLY_LOCAL
            assert ann.readOnlyHint is True
            assert ann.destructiveHint is False
            assert ann.idempotentHint is True
            assert ann.openWorldHint is False

        for local_mut in (
            "wechat_core_sync_history",
            "wechat_core_refresh",
            "wechat_core_import_zip",
            "wechat_core_media_export",
            "wechat_core_audio_derive",
            "wechat_core_image_derive",
            "wechat_core_moments_cache_export",
            "wechat_core_reconcile",
            "wechat_core_queue_control",
        ):
            assert by_name[local_mut].annotations == LOCAL_STATE_IDEMPOTENT

        for ext_name in (
            "wechat_core_send_text",
            "wechat_core_reply_quote",
            "wechat_core_download_original",
        ):
            ann = by_name[ext_name].annotations
            assert ann == EXTERNAL_ACTION
            assert ann.readOnlyHint is False
            assert ann.openWorldHint is True
            assert ann.idempotentHint is False
    finally:
        reader.close()


def test_sibling_mcp_registries_have_annotations_and_instructions() -> None:
    """connection, media_jobs, sandbox, desktop, and social surfaces all carry annotations."""
    dummy_manager = SimpleNamespace(status=lambda: {}, resolve=lambda *a, **k: None, events=lambda *a, **k: {})
    dummy_snapshot = SimpleNamespace(call=lambda *a, **k: {})

    conn_minimal = create_connection_server(dummy_manager, dummy_snapshot, message_tools=False)
    conn_full = create_connection_server(dummy_manager, dummy_snapshot, message_tools=True)
    assert conn_minimal.instructions == CONNECTION_SERVER_INSTRUCTIONS
    assert conn_full.instructions == CONNECTION_SERVER_INSTRUCTIONS

    conn_tools = asyncio.run(conn_full.list_tools())
    assert len(conn_tools) == 11
    for tool in conn_tools:
        assert tool.annotations == TOOL_ANNOTATIONS[tool.name]
        assert tool.annotations == READ_ONLY_LOCAL
        assert "ctx" not in tool.inputSchema.get("properties", {})

    params = {t.name: t.inputSchema["properties"] for t in conn_tools}
    for name in ("messages", "sessions", "search", "resolve_session"):
        limit = params["wechat_core_" + name]["limit"]
        assert limit["minimum"] == 1
        assert limit["maximum"] == (100 if name == "resolve_session" else 1000)
    assert params["wechat_core_sessions"]["offset"]["minimum"] == 0
    assert params["wechat_core_events"]["wait_seconds"]["maximum"] == 30
    for key in ("before", "after"):
        field = params["wechat_core_context"][key]
        assert (field["minimum"], field["maximum"]) == (0, 100)

    # Media jobs (10 tools)
    media_server = FastMCP("test-media")
    dummy_jobs = SimpleNamespace(
        sources=SimpleNamespace(search=lambda *a: {}),
        inspect=lambda *a: {},
        stickers=lambda *a: {},
        preview=lambda *a: {},
        scan=lambda *a: {},
        start=lambda *a: {},
        run=lambda *a: {},
        get=lambda *a: {},
        cancel=lambda *a: {},
        read=lambda *a: {},
    )
    install_media(media_server, dummy_jobs)
    media_tools = {t.name: t for t in asyncio.run(media_server.list_tools())}
    assert len(media_tools) == 10
    for name, tool in media_tools.items():
        assert tool.annotations == TOOL_ANNOTATIONS[name]
    assert media_tools["wechat_media_job_start"].annotations == LOCAL_JOB_ACTION
    assert media_tools["wechat_media_job_run"].annotations == LOCAL_JOB_ACTION
    assert media_tools["wechat_media_scan"].annotations == LOCAL_JOB_ACTION
    assert media_tools["wechat_media_job_cancel"].annotations == LOCAL_STATE_IDEMPOTENT
    assert media_tools["wechat_media_job_get"].annotations == READ_ONLY_LOCAL

    # Sandbox (5 tools)
    sandbox_server = FastMCP("test-sandbox")
    dummy_sandbox = SimpleNamespace(
        state=lambda *a: {},
        preview=lambda *a: {},
        simulate=lambda *a: {},
        get=lambda *a, **k: {},
    )
    install_sandbox(sandbox_server, dummy_sandbox)
    sandbox_tools = {t.name: t for t in asyncio.run(sandbox_server.list_tools())}
    assert len(sandbox_tools) == 5
    for name, tool in sandbox_tools.items():
        assert tool.annotations == TOOL_ANNOTATIONS[name]
    assert sandbox_tools["wechat_sandbox_state"].annotations == READ_ONLY_LOCAL
    assert sandbox_tools["wechat_sandbox_simulate"].annotations == LOCAL_STATE_IDEMPOTENT

    # Desktop (8 tools, all read-only)
    desktop_server = FastMCP("test-desktop")
    dummy_desk = SimpleNamespace(**{name: (lambda **kwargs: {}) for name in DESK_READ})
    install_desktop(desktop_server, dummy_desk)
    desktop_tools = {t.name: t for t in asyncio.run(desktop_server.list_tools())}
    assert len(desktop_tools) == len(DESK_READ)
    for name, tool in desktop_tools.items():
        assert tool.annotations == READ_ONLY_LOCAL
        assert tool.annotations == TOOL_ANNOTATIONS[name]

    # Social (all 18 tools including synthetic + sandbox)
    social_server = FastMCP("test-social")
    dummy_access = SimpleNamespace(
        synthetic=True,
        sandbox=True,
        workspace=SimpleNamespace(),
        profile=SimpleNamespace(),
    )
    install_social(social_server, dummy_access)
    social_tools = {t.name: t for t in asyncio.run(social_server.list_tools())}
    assert len(social_tools) == 18
    for name, tool in social_tools.items():
        assert tool.annotations == TOOL_ANNOTATIONS[name]
    assert social_tools["wechat_social_search"].annotations == READ_ONLY_LOCAL
    assert social_tools["wechat_social_archive"].annotations == READ_ONLY_LOCAL
    assert social_tools["wechat_social_simulate"].annotations == LOCAL_STATE_IDEMPOTENT


def _assert_six_progress_tools_sync(server: FastMCP) -> None:
    sync_res = server.call_tool_sync("wechat_core_sync_history", {})
    assert not inspect.iscoroutine(sync_res)
    assert sync_res["status"] == "synced"

    search_res = server.call_tool_sync("wechat_core_search_all", {"query": "Deploy"})
    assert not inspect.iscoroutine(search_res)
    assert search_res["matches"] == 3

    dossier_res = server.call_tool_sync("wechat_core_dossier", {"contact": "wxid_alice", "days": 0})
    assert not inspect.iscoroutine(dossier_res)
    assert dossier_res["found"] is True

    image_res = server.call_tool_sync(
        "wechat_core_image_derive",
        {"resource_id": "default", "session": "wxid_alice", "source_server_id": "501"},
    )
    assert not inspect.iscoroutine(image_res)
    assert image_res["format"] == "PNG"

    audio_res = server.call_tool_sync(
        "wechat_core_audio_derive",
        {"resource_id": "default", "session": "wxid_alice", "source_server_id": "999"},
    )
    assert not inspect.iscoroutine(audio_res)
    assert isinstance(audio_res, dict)

    moments_res = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 5})
    assert not inspect.iscoroutine(moments_res)
    assert isinstance(moments_res, dict)

    # Legacy aliases that delegate to progress-enabled tools remain synchronous too
    legacy_sync = server.call_tool_sync("wechat_sync", {})
    assert not inspect.iscoroutine(legacy_sync)
    assert legacy_sync["status"] == "synced"

    legacy_search = server.call_tool_sync("wechat_search", {"q": "Deploy"})
    assert not inspect.iscoroutine(legacy_search)
    assert legacy_search["matches"] == 3


def test_call_tool_sync_works_outside_event_loop(tmp_path: Path) -> None:
    """All 6 progress-enabled tools execute synchronously via call_tool_sync outside any loop."""
    cfg, reader = _build_multi_session_reader(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        _assert_six_progress_tools_sync(server)
    finally:
        reader.close()


@pytest.mark.asyncio
async def test_call_tool_sync_works_inside_running_event_loop(tmp_path: Path) -> None:
    """call_tool_sync remains synchronous even when called inside an active asyncio event loop."""
    cfg, reader = _build_multi_session_reader(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        _assert_six_progress_tools_sync(server)

        # Direct async server.call_tool outside a JSON-RPC request also succeeds cleanly
        direct_blocks = await server.call_tool("wechat_core_search_all", {"query": "Deploy"})
        assert direct_blocks
        payload = json.loads(direct_blocks[0].text)
        assert payload["matches"] == 3
    finally:
        reader.close()


def test_operation_monitor_coalescing_and_monotonic_wire_progress() -> None:
    """OperationMonitor keeps only the latest pending update and never decreases wire progress."""
    monitor = OperationMonitor()
    assert monitor.prepare_start("start") == (0.0, None, "start")

    monitor.report(1.0, total=10.0, message="step 1")
    monitor.report(4.0, total=10.0, message="step 4")
    monitor.report(7.0, total=10.0, message="step 7")
    assert monitor.drain() == (7.0, 10.0, "step 7")
    assert monitor.drain() is None

    # Out-of-order / backward progress is clamped monotonically
    monitor.report(3.0, total=10.0, message="stale step")
    assert monitor.drain() == (7.0, 10.0, "stale step")

    assert monitor.prepare_done("done") == (10.0, 10.0, "done")


@pytest.mark.asyncio
async def test_progress_emission_with_fake_context_and_real_mcp_session(tmp_path: Path) -> None:
    """Progress notifications emit monotonically over both fake Context and real ClientSession."""
    recorded: list[tuple[float, float | None, str | None]] = []

    class FakeContext:
        async def report_progress(
            self, progress: float, total: float | None = None, message: str | None = None
        ) -> None:
            recorded.append((progress, total, message))

    def multi_step_work() -> str:
        for i in range(1, 4):
            check_cancelled()
            report_progress(i, total=3, message=f"chunk {i}/3")
        return "ok"

    result = await run_sync_with_progress(
        FakeContext(),
        multi_step_work,
        start_message="starting work",
        done_message="work complete",
    )
    assert result == "ok"
    assert len(recorded) >= 2
    assert recorded[0] == (0.0, None, "starting work")
    assert recorded[-1][2] == "work complete"
    progress_values = [item[0] for item in recorded]
    assert progress_values == sorted(progress_values)

    # Real in-memory MCP ClientSession verifying initialize instructions, annotations, and progress
    cfg, reader = _build_multi_session_reader(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        c2s_send, c2s_recv = anyio.create_memory_object_stream[SessionMessage | Exception](32)
        s2c_send, s2c_recv = anyio.create_memory_object_stream[SessionMessage | Exception](32)
        wire_progress: list[tuple[float, float | None, str | None]] = []

        async def on_progress(progress: float, total: float | None, message: str | None) -> None:
            wire_progress.append((progress, total, message))

        init_opts = server._mcp_server.create_initialization_options()

        async def run_server() -> None:
            await server._mcp_server.run(c2s_recv, s2c_send, init_opts)

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_server)
            async with ClientSession(s2c_recv, c2s_send) as client:
                init_res = await client.initialize()
                assert init_res.instructions == CORE_SERVER_INSTRUCTIONS

                listed = await client.list_tools()
                listed_map = {t.name: t for t in listed.tools}
                assert len(listed_map) == 50
                assert listed_map["wechat_core_relationships"].annotations == READ_ONLY_LOCAL
                assert listed_map["wechat_core_search_all"].annotations == READ_ONLY_LOCAL
                assert listed_map["wechat_core_send_text"].annotations == EXTERNAL_ACTION

                call_res = await client.call_tool(
                    "wechat_core_search_all",
                    {"query": "Deploy"},
                    progress_callback=on_progress,
                )
                assert not call_res.isError
                data = (
                    call_res.structuredContent
                    if call_res.structuredContent is not None
                    else json.loads(call_res.content[0].text)
                )
                assert data["matches"] == 3
                assert len(wire_progress) >= 2
                assert wire_progress[0][2] == "Searching WeChat history..."
                assert wire_progress[-1][2] == "Search complete."
                wire_vals = [p for p, _, _ in wire_progress]
                assert all(a < b for a, b in zip(wire_vals, wire_vals[1:])), wire_progress
            await c2s_send.aclose()
            await s2c_send.aclose()
            tg.cancel_scope.cancel()
    finally:
        reader.close()


@pytest.mark.asyncio
async def test_cooperative_cancellation_stops_worker_and_search_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling an in-flight async tool call signals OperationCancelledError cleanly."""
    # 1. Direct cooperative cancellation on run_sync_with_progress
    entered_step_1 = threading.Event()
    release_step_1 = threading.Event()
    worker_cancelled = threading.Event()
    completed_steps: list[int] = []

    def cancellable_worker() -> str:
        try:
            for step in range(1, 5):
                check_cancelled()
                completed_steps.append(step)
                if step == 1:
                    entered_step_1.set()
                    release_step_1.wait(timeout=5.0)
            return "finished"
        except OperationCancelledError:
            worker_cancelled.set()
            raise

    task = asyncio.create_task(
        run_sync_with_progress(None, cancellable_worker, start_message="start", done_message="done")
    )
    assert await asyncio.to_thread(entered_step_1.wait, 5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release_step_1.set()
    assert await asyncio.to_thread(worker_cancelled.wait, 5.0)
    assert completed_steps == [1]

    # 2. Cooperative cancellation between phases inside wechat_core_search_all
    from chatvault_mcp.db.multimodal_index import MultimodalIndex

    cfg, reader = _build_multi_session_reader(tmp_path)
    try:
        search_entered = threading.Event()
        allow_continue = threading.Event()
        index_called = threading.Event()
        orig_search = reader.search_messages

        def slow_search(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            search_entered.set()
            allow_continue.wait(timeout=5.0)
            return orig_search(*args, **kwargs)

        def tracked_index_search(self: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            index_called.set()
            return {"results": []}

        reader.search_messages = slow_search  # type: ignore[method-assign]
        monkeypatch.setattr(MultimodalIndex, "search", tracked_index_search)
        server = create_mcp_server(config=cfg, reader=reader)

        search_task = asyncio.create_task(
            server.call_tool("wechat_core_search_all", {"query": "Deploy", "include_index": True})
        )
        assert await asyncio.to_thread(search_entered.wait, 5.0)
        search_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await search_task
        allow_continue.set()
        await asyncio.sleep(0.05)
        assert not index_called.is_set()
    finally:
        reader.close()


def test_toolset_registry_100_percent_coverage_and_disjoint_partition() -> None:
    """Every registered tool maps to exactly one atomic toolset; presets stay in sync."""
    all_main_tools = set(TOOL_REQUIRED.keys())
    assert len(all_main_tools) == 53

    seen: set[str] = set()
    for group_name, members in TOOLSETS.items():
        assert members, f"Toolset {group_name!r} must not be empty"
        overlap = seen & members
        assert not overlap, f"Duplicate tools across atomic toolsets ({group_name}): {overlap}"
        seen.update(members)

    assert seen == all_main_tools, (
        f"Toolset registry drift: missing={all_main_tools - seen}, extra={seen - all_main_tools}"
    )

    # Exact counts per atomic toolset
    expected_group_counts = {
        "read": 15,
        "search": 3,
        "favorites": 1,
        "moments": 5,
        "recalls": 2,
        "media": 8,
        "outbound": 5,
        "admin": 4,
        "legacy": 10,
    }
    assert {k: len(v) for k, v in TOOLSETS.items()} == expected_group_counts

    # Exact counts per preset/alias
    expected_preset_counts = {
        "minimal": 7,
        "triage": 10,
        "default": 10,
        "social": 6,
        "ops": 4,
        "core": 43,
        "all": 53,
    }
    assert {k: len(v) for k, v in TOOLSET_PRESETS.items()} == expected_preset_counts
    for preset_name, members in TOOLSET_PRESETS.items():
        assert members.issubset(all_main_tools), f"Preset {preset_name!r} contains unknown tools"

    assert TOOLSET_PRESETS["default"] == TOOLSET_PRESETS["triage"]
    assert TOOLSET_PRESETS["ops"] == TOOLSETS["admin"]
    assert TOOLSET_PRESETS["social"] == (TOOLSETS["moments"] | TOOLSETS["favorites"])
    assert TOOLSET_PRESETS["all"] == all_main_tools
    assert all(name.startswith("wechat_core_") for name in TOOLSET_PRESETS["core"])
    assert VALID_TOOLSET_NAMES == (set(TOOLSETS) | set(TOOLSET_PRESETS))

    interactions = "wechat_core_moments_interactions"
    for core_only in (False, True):
        assert interactions not in resolve_allowed_tools(core_only=core_only)
        assert interactions not in resolve_allowed_tools(core_only=core_only, read_only=True)
    for preset in ("moments", "social", "core", "all"):
        assert interactions in resolve_allowed_tools(preset, read_only=True)

    # Fail-closed read-only check
    assert is_read_only_tool("wechat_core_health") is True
    assert is_read_only_tool("wechat_core_send_text") is False
    assert is_read_only_tool("wechat_core_sync_history") is False
    assert is_read_only_tool("wechat_media_job_start") is False
    assert is_read_only_tool("wechat_nonexistent_tool") is False

    # Parsing normalization and invalid errors
    assert parse_toolsets(" READ , search , read ") == ("read", "search")
    assert parse_toolsets(["minimal", "media"]) == ("minimal", "media")
    for bad in ("", "   ", ",,,", "bogus", "read,unknown_group"):
        with pytest.raises(ValueError):
            parse_toolsets(bad)


def test_toolsets_and_fail_closed_read_only_on_fastmcp_server(tmp_path: Path) -> None:
    """--toolsets cuts tools/list payload dramatically and --read-only strictly enforces readOnlyHint."""
    cfg, reader = _build_multi_session_reader(tmp_path)
    try:
        full_server = create_mcp_server(config=cfg, reader=reader, core_only=False)
        core_server = create_mcp_server(config=cfg, reader=reader, core_only=True)
        minimal_ro_server = create_mcp_server(
            config=cfg, reader=reader, toolsets="minimal", read_only=True
        )
        triage_server = create_mcp_server(config=cfg, reader=reader, toolsets="triage")
        read_search_server = create_mcp_server(config=cfg, reader=reader, toolsets="read,search")
        all_ro_server = create_mcp_server(
            config=cfg, reader=reader, toolsets="all", read_only=True
        )
        outbound_ro_server = create_mcp_server(
            config=cfg, reader=reader, toolsets="outbound", read_only=True
        )
        admin_ro_server = create_mcp_server(
            config=cfg, reader=reader, toolsets="admin", read_only=True
        )
        media_ro_server = create_mcp_server(
            config=cfg, reader=reader, toolsets="media", read_only=True
        )

        def _serialized_size(tools: list[Any]) -> int:
            return len(
                json.dumps([t.model_dump(by_alias=True, exclude_none=True) for t in tools])
            )

        full_tools = asyncio.run(full_server.list_tools())
        core_tools = asyncio.run(core_server.list_tools())
        minimal_tools = asyncio.run(minimal_ro_server.list_tools())
        triage_tools = asyncio.run(triage_server.list_tools())
        read_search_tools = asyncio.run(read_search_server.list_tools())
        all_ro_tools = asyncio.run(all_ro_server.list_tools())
        outbound_ro_tools = asyncio.run(outbound_ro_server.list_tools())
        admin_ro_tools = asyncio.run(admin_ro_server.list_tools())
        media_ro_tools = asyncio.run(media_ro_server.list_tools())

        assert len(full_tools) == 50
        assert len(core_tools) == 40

        # minimal + read-only: <= 10 tools and >= 75% serialized payload reduction vs --core-only
        assert len(minimal_tools) == 7
        assert len(minimal_tools) <= 10
        core_bytes = _serialized_size(core_tools)
        minimal_bytes = _serialized_size(minimal_tools)
        reduction_vs_core = 1.0 - (minimal_bytes / core_bytes)
        assert reduction_vs_core >= 0.75, f"Expected >=75% reduction, got {reduction_vs_core:.1%}"
        assert {t.name for t in minimal_tools}.isdisjoint(TOOLSETS["outbound"])

        # triage preset: <= 12 tools and large cut vs all
        assert len(triage_tools) == 10
        assert len(triage_tools) <= 12
        assert _serialized_size(triage_tools) < _serialized_size(full_tools) * 0.35

        # Composable read,search
        assert {t.name for t in read_search_tools} == (TOOLSETS["read"] | TOOLSETS["search"])
        assert len(read_search_tools) == 18

        # Fail-closed --read-only across all, outbound, admin, media
        assert all_ro_server.instructions == READ_ONLY_SERVER_INSTRUCTIONS
        assert full_server.instructions == CORE_SERVER_INSTRUCTIONS
        assert len(all_ro_tools) == 37
        assert all(t.annotations is not None and t.annotations.readOnlyHint is True for t in all_ro_tools)

        forbidden_writes = {
            "wechat_core_send_text",
            "wechat_core_reply_quote",
            "wechat_core_reconcile",
            "wechat_core_queue_control",
            "wechat_core_sync_history",
            "wechat_core_refresh",
            "wechat_core_import_zip",
            "wechat_core_download_original",
            "wechat_core_media_export",
            "wechat_core_audio_derive",
            "wechat_core_image_derive",
            "wechat_core_moments_image_export",
            "wechat_core_moments_cache_export",
            "wechat_sync",
            "wechat_moments_image_export",
            "wechat_moments_cache_export",
        }
        assert {t.name for t in all_ro_tools}.isdisjoint(forbidden_writes)
        assert {t.name for t in outbound_ro_tools} == {"wechat_core_operation_get"}
        assert {t.name for t in admin_ro_tools} == {"wechat_core_events"}
        assert {t.name for t in media_ro_tools} == {
            "wechat_core_media_status",
            "wechat_core_media_inbox",
            "wechat_core_media_operation",
            "wechat_core_media_retention",
        }

        # Excluded tools cannot be invoked via sync helper OR async FastMCP call_tool
        sync_blocked = all_ro_server.call_tool_sync(
            "wechat_core_send_text",
            {"target": "wxid_alice", "body": "hi", "idempotency_key": "k1"},
        )
        assert sync_blocked["error_type"] == "ToolNotFound"

        with pytest.raises(Exception):
            asyncio.run(
                all_ro_server.call_tool(
                    "wechat_core_send_text",
                    {"target": "wxid_alice", "body": "hi", "idempotency_key": "k1"},
                )
            )
        with pytest.raises(Exception):
            asyncio.run(all_ro_server.call_tool("wechat_core_sync_history", {}))

        # Preserve compact=False default on read/search tools (steady compatibility)
        by_name = {t.name: t for t in full_tools}
        for tool_name in (
            "wechat_core_messages",
            "wechat_core_search",
            "wechat_core_search_all",
        ):
            compact_prop = by_name[tool_name].inputSchema["properties"]["compact"]
            assert compact_prop.get("default") is False, f"{tool_name} compact default drifted"

        # resolve_allowed_tools respects core_only intersection and rejects 0-tool combinations
        assert len(resolve_allowed_tools("all", core_only=True)) == 43
        assert len(resolve_allowed_tools("all", core_only=True, read_only=True)) == 30
        with pytest.raises(ValueError, match="enables zero tools"):
            resolve_allowed_tools("legacy", core_only=True)
    finally:
        reader.close()


def test_mcp_read_only_env_fallback_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty CHATVAULT_MCP_* falls back to WECHAT_MCP_*, and invalid read-only values fail closed."""
    cfg, reader = _build_multi_session_reader(tmp_path)
    try:
        monkeypatch.setenv("CHATVAULT_MCP_READ_ONLY", "")
        monkeypatch.setenv("WECHAT_MCP_READ_ONLY", "1")
        monkeypatch.delenv("CHATVAULT_MCP_TOOLSETS", raising=False)
        monkeypatch.delenv("WECHAT_MCP_TOOLSETS", raising=False)
        monkeypatch.delenv("CHATVAULT_MCP_CORE_ONLY", raising=False)
        monkeypatch.delenv("WECHAT_MCP_CORE_ONLY", raising=False)

        srv = create_mcp_server(config=cfg, reader=reader)
        tools = asyncio.run(srv.list_tools())
        assert len(tools) == 34
        assert all(t.annotations is not None and t.annotations.readOnlyHint is True for t in tools)

        monkeypatch.setenv("CHATVAULT_MCP_READ_ONLY", "garbage")
        with pytest.raises(ValueError, match="Invalid CHATVAULT_MCP_READ_ONLY"):
            create_mcp_server(config=cfg, reader=reader)
    finally:
        reader.close()

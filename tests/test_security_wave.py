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

"""Regression tests for wave/security defensive hardening across all 6 audit areas."""
from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import sys
from unittest.mock import Mock
import zipfile

from fastapi.testclient import TestClient
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.companion.profile import initialize_demo
from chatvault_mcp.config import Config
from chatvault_mcp.db.doc_parser import (
    ZipSafetyError,
    extract_document_text,
    safe_xml_fromstring,
    validate_zip_entry_name,
)
from chatvault_mcp.db.dossier import DossierBuilder, _extract_media_title
from chatvault_mcp.db.favorites import FavoritesReader, _parse_fav_xml
from chatvault_mcp.db.media import MediaManager
from chatvault_mcp.db.message_format import _safe_parse_xml
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.multimodal_index import MultimodalIndex, VisionOCRBackend
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.relationships import RelationshipAnalyzer
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.importers import forward_zip
from chatvault_mcp.importers.forward_zip import ZipImportError, import_forward_zip
from chatvault_mcp.mcp.connection import Snapshot
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import (
    PrivacyMetadataError,
    SessionMetaIndex,
    filter_index_hit,
)
from chatvault_mcp.private_files import private_output
from chatvault_mcp.reply.ledger import OutboundLedger
from chatvault_mcp.reply.models import OutboundRequest
from chatvault_mcp.reports.exporters import _parse_rich_content
from chatvault_mcp.reports.obsidian_sync import sync_obsidian_vault
from chatvault_mcp.send_policy import TOXIC_FLOW_REVIEW_REASON
from chatvault_mcp.voice.calls import parse_call_record
from chatvault_mcp.voice.queries import list_call_records
from chatvault_mcp.watcher.recall import RecallArchive
from chatvault_mcp.watcher.triggers import TriggerRule, WatchTriggerEngine

_TEST_TOKEN = "test-wave-security-token-0123456789abcdef"


def _build_synthetic_db(root: Path, *, bidi_canary: bool = False) -> tuple[Config, HistoryReader]:
    """Create a minimal synthetic decrypted WeChat DB tree for security tests."""
    db_dir = root / "decrypted"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    fav_dir = db_dir / "favorite"
    for d in (msg_dir, contact_dir, session_dir, fav_dir):
        d.mkdir(parents=True, exist_ok=True)

    canary = "\u202e" if bidi_canary else ""

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact("
            "id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT, tags TEXT);"
        )
        cdb.execute(
            "INSERT INTO contact VALUES(1, 'wxid_alice', 'alice_a', ?, 'AliceNick', 'work');",
            (f"Alice{canary}",),
        )
        cdb.execute(
            "INSERT INTO contact VALUES(2, 'wxid_secret_bob', 'bob_s', 'BobSecret', 'BobNick', 'secret');"
        )
        cdb.execute(
            "INSERT INTO contact VALUES(3, 'room_team@chatroom', '', 'Team Room', 'Team Room', '');"
        )
        cdb.execute("CREATE TABLE chat_room(id INT, username TEXT, owner TEXT);")
        cdb.execute("INSERT INTO chat_room VALUES(1, 'room_team@chatroom', 'wxid_alice');")
        cdb.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")
        cdb.execute("INSERT INTO chatroom_member VALUES(1, 1);")
        cdb.execute("INSERT INTO chatroom_member VALUES(1, 2);")
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        sdb.execute(
            "INSERT INTO SessionTable VALUES('wxid_alice', 1, 1, ?, 1700000500, 'wxid_alice');",
            (f"Hello{canary} from Alice",),
        )
        sdb.execute(
            "INSERT INTO SessionTable VALUES('wxid_secret_bob', 1, 1, 'Top secret', 1700000600, 'wxid_secret_bob');"
        )
        sdb.execute(
            "INSERT INTO SessionTable VALUES('room_team@chatroom', 2, 1, 'Team msg', 1700000700, 'wxid_secret_bob');"
        )
        sdb.commit()

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
        mdb.execute("INSERT INTO TimeStamp VALUES(1700000700);")
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(2, 'wxid_secret_bob', 0);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(3, 'wxid_self', 0);")

        alice_secret = (
            "Confidential Q4 board memo: acquisition floor is 42.5M USD and escrow code ALPHA-994827-DELTA."
        )
        rows_by_session = {
            "wxid_alice": [
                (1, 1001, 1, 10, 1, 1700000400, 2, "", f"Hi{canary} urgent ping"),
                (2, 1002, 1, 20, 1, 1700000500, 2, "", alice_secret),
                (3, 1003, 50, 30, 1, 1700000550, 2, "", "<voipmsg><voipbubblemsg><msg>通话时长 01:20</msg></voipbubblemsg></voipmsg>"),
            ],
            "wxid_secret_bob": [
                (1, 2001, 1, 10, 2, 1700000600, 2, "", "urgent secret bob dm"),
                (2, 2002, 50, 20, 2, 1700000610, 2, "", "<voipmsg><voipbubblemsg><msg>未接听</msg></voipbubblemsg></voipmsg>"),
            ],
            "room_team@chatroom": [
                (1, 3001, 1, 10, 1, 1700000650, 2, "", "urgent team notice from alice"),
                (2, 3002, 1, 20, 2, 1700000700, 2, "", "urgent team notice from secret bob"),
            ],
        }
        for uname, rows in rows_by_session.items():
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
            for row in rows:
                mdb.execute(
                    f'INSERT INTO "{tname}" VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 0);',
                    row,
                )
        mdb.commit()

    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as fdb, fdb:
        fdb.execute(
            "CREATE TABLE fav_db_item("
            "local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT, "
            "content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT);"
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(1, 501, 5, 1700000500, "
            "'<favitem><title>Tagged Secret Note</title><desc>classified alpha</desc>"
            "<taglist><tag>secret</tag></taglist><fromusr>wxid_alice</fromusr></favitem>', "
            "'s1', 'wxid_alice', '', 0);"
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(2, 502, 5, 1700000510, "
            "'<favitem><title>Public Note</title><desc>classified alpha</desc>"
            "<taglist><tag>work</tag></taglist><fromusr>wxid_alice</fromusr></favitem>', "
            "'s2', 'wxid_alice', '', 0);"
        )
        fdb.commit()

    cfg = Config(
        db_dir=db_dir,
        wechat_base_dir=root,
        keys_file=root / "keys.json",
        decrypted_dir=db_dir,
        decoded_image_dir=root / "decoded_images",
        runtime_dir=root / "runtime",
        wxid="wxid_self",
        send_api_url="http://127.0.0.1:19999/send_private_msg",
        send_allowed_targets=["wxid_alice", "wxid_bob"],
        send_min_global_interval_seconds=0.0,
        send_min_target_interval_seconds=0.0,
        send_max_per_minute=50,
    )
    return cfg, HistoryReader(db_dir)


# ---------------------------------------------------------------------------
# Area 1: Privacy Filter Fail-Closed
# ---------------------------------------------------------------------------


def test_watch_trigger_engine_enforces_excluded_tags_group_senders_and_fails_closed(
    tmp_path: Path,
) -> None:
    _, reader = _build_synthetic_db(tmp_path)
    try:
        policy = PrivacyPolicy(excluded_tags=("secret",))
        rule = TriggerRule(name="urgent_rule", keywords=("urgent",), action="log", cooldown_seconds=0)
        engine = WatchTriggerEngine(
            reader,
            [rule],
            state_path=tmp_path / "trigger-state.json",
            privacy_policy=policy,
            dry_run=True,
            backfill_seconds=86400 * 365 * 20,
        )

        # Even with changed_sessions narrowed only to room_team@chatroom, Bob (excluded via contact.db tag)
        # must be suppressed while Alice's message still matches.
        res = engine.evaluate_once(changed_sessions=["room_team@chatroom"])
        senders = [ev["sender_wxid"] for ev in res["events"]]
        assert "wxid_alice" in senders
        assert "wxid_secret_bob" not in senders

        # Full scan must also hide wxid_secret_bob's DM session (excluded via contact.db tag)
        res_all = engine.evaluate_once()
        sessions = {ev["session"] for ev in res_all["events"]}
        assert "wxid_secret_bob" not in sessions
        assert "wxid_alice" in sessions

        # Fail-closed when contact.db becomes corrupted
        (tmp_path / "decrypted" / "contact" / "contact.db").write_bytes(b"not-a-sqlite-db")
        with pytest.raises(PrivacyMetadataError):
            engine.evaluate_once()
    finally:
        reader.close()


def test_timeline_dossier_relationships_and_calls_fail_closed_on_corrupt_contact_db(
    tmp_path: Path,
) -> None:
    _, reader = _build_synthetic_db(tmp_path)
    try:
        policy = PrivacyPolicy(excluded_tags=("secret",))

        # Voice call records hide tag-excluded contact before corruption
        calls = list_call_records(reader, privacy_policy=policy)
        assert [c["session"] for c in calls] == ["wxid_alice"]

        # Corrupt contact.db -> every privacy-filtered surface must fail closed
        (tmp_path / "decrypted" / "contact" / "contact.db").write_bytes(b"corrupt-sqlite")

        tl = TimelineReader(reader, privacy_policy=policy)
        with pytest.raises(PrivacyMetadataError):
            tl.query_timeline(limit=10)

        dossier = DossierBuilder(reader, privacy_policy=policy)
        with pytest.raises(PrivacyMetadataError):
            dossier.build("wxid_alice")

        rel = RelationshipAnalyzer(reader, privacy_policy=policy)
        with pytest.raises(PrivacyMetadataError):
            rel.analyze()

        with pytest.raises(PrivacyMetadataError):
            list_call_records(reader, privacy_policy=policy)
    finally:
        reader.close()


def test_relationships_fail_closed_if_contact_db_breaks_after_meta_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reader = _build_synthetic_db(tmp_path)
    try:
        policy = PrivacyPolicy(excluded_tags=("secret",))
        analyzer = RelationshipAnalyzer(reader, privacy_policy=policy)

        orig_build = SessionMetaIndex.build

        def _build_then_corrupt(*args, **kwargs):
            meta = orig_build(*args, **kwargs)
            reader.contact_db.write_bytes(b"corrupted-after-meta-index")
            return meta

        monkeypatch.setattr(
            "chatvault_mcp.db.relationships.SessionMetaIndex.build", _build_then_corrupt
        )
        with pytest.raises(PrivacyMetadataError):
            analyzer.analyze()
    finally:
        reader.close()


def test_multimodal_index_search_filters_excluded_favorite_tags(tmp_path: Path) -> None:
    cfg, reader = _build_synthetic_db(tmp_path)
    cfg.excluded_tags = ["secret"]
    try:
        idx = MultimodalIndex(cfg.decrypted_dir)
        fav_reader = FavoritesReader(cfg.decrypted_dir, reader=reader)
        idx.index_favorites(fav_reader)

        policy = PrivacyPolicy(excluded_tags=("secret",))
        hit = {
            "doc_key": "fav:1",
            "source_kind": "favorite",
            "session": "wxid_alice",
            "metadata": {"tags": ["secret"], "from_user": "wxid_alice"},
        }
        assert filter_index_hit(policy, hit, SessionMetaIndex.empty()) is None

        # Verify through REST API /api/index/search
        app = create_api_app(config=cfg, reader=reader, api_token=_TEST_TOKEN)
        client = TestClient(app, headers={"Authorization": f"Bearer {_TEST_TOKEN}"})
        res = client.get("/api/index/search?q=classified")
        assert res.status_code == 200
        titles = [r["title"] for r in res.json()["results"]]
        assert "Public Note" in titles
        assert "Tagged Secret Note" not in titles
    finally:
        reader.close()


def test_obsidian_sync_filters_nested_favorite_items_and_excluded_authors(tmp_path: Path) -> None:
    policy = PrivacyPolicy(excluded_contacts=("wxid_secret_bob",))
    vault_dir = tmp_path / "vault"
    favorites = [
        {
            "local_id": 10,
            "title": "Merged Forward Containing Secret",
            "from_user": "wxid_alice",
            "from_name": "Alice",
            "items": [{"sender_wxid": "wxid_secret_bob", "content": "hidden payload"}],
            "update_time": 1700000100,
        },
        {
            "local_id": 11,
            "title": "Author Excluded Note",
            "author": "wxid_secret_bob",
            "text": "should not export",
            "update_time": 1700000101,
        },
        {
            "local_id": 12,
            "title": "Visible Favorite Note",
            "from_user": "wxid_alice",
            "from_name": "Alice",
            "text": "allowed payload",
            "update_time": 1700000102,
        },
    ]
    res = sync_obsidian_vault(
        {},
        vault_dir,
        all_favorites=True,
        favorites=favorites,
        privacy_policy=policy,
        session_meta_map={},
    )
    assert res["favorites"]["synced"] == 1
    assert len(res["favorites"]["files"]) == 1
    assert "Visible" in Path(res["favorites"]["files"][0]).name


# ---------------------------------------------------------------------------
# Area 2: Automated ALL-MCP-Tool _wrap_untrusted Coverage
# ---------------------------------------------------------------------------


CONTENT_RETURNING_TOOLS = frozenset(
    {
        "wechat_core_sessions",
        "wechat_core_contacts",
        "wechat_core_group_members",
        "wechat_core_resolve_session",
        "wechat_core_messages",
        "wechat_core_threads",
        "wechat_core_context",
        "wechat_core_unread",
        "wechat_core_dossier",
        "wechat_core_relationships",
        "wechat_core_favorites",
        "wechat_core_timeline",
        "wechat_core_recalls",
        "wechat_core_search",
        "wechat_core_search_all",
        "wechat_core_imported_search",
        "wechat_core_moments",
        "wechat_core_moments_search",
        "wechat_core_moments_interactions",
        "wechat_core_solitaires",
        "wechat_core_friend_requests",
        "wechat_core_events",
        "wechat_core_media_status",
        "wechat_core_media_inbox",
        "wechat_core_media_retention",
        "wechat_core_media_export",
        "wechat_core_audio_derive",
        "wechat_core_image_derive",
        # Legacy aliases delegating to content tools
        "wechat_chats",
        "wechat_messages",
        "wechat_search",
        "wechat_contacts",
        "wechat_moments",
        "wechat_moments_search",
    }
)

NON_CONTENT_TOOLS = frozenset(
    {
        "wechat_core_health",
        "wechat_core_stats",
        "wechat_core_sync_history",
        "wechat_core_recall_stats",
        "wechat_core_import_zip",
        "wechat_core_moments_image_export",
        "wechat_core_moments_cache_export",
        "wechat_core_refresh",
        "wechat_core_download_original",
        "wechat_core_media_operation",
        "wechat_core_send_text",
        "wechat_core_reply_quote",
        "wechat_core_operation_get",
        "wechat_core_reconcile",
        "wechat_core_queue_control",
        # Legacy aliases delegating to non-content tools
        "wechat_stats",
        "wechat_sync",
        "wechat_moments_image_export",
        "wechat_moments_cache_export",
    }
)


def test_all_mcp_tools_spotlighting_and_error_coverage(tmp_path: Path) -> None:
    """Automatically verify every registered MCP tool is classified, Spotlighted, and safely error-wrapped."""
    cfg, reader = _build_synthetic_db(tmp_path, bidi_canary=True)
    try:
        server = create_mcp_server(config=cfg, reader=reader, core_only=False, toolsets="all")
        registered = {t.name for t in server._tool_manager.list_tools()}

        # Fail immediately if a new MCP tool is added without explicit classification here.
        assert registered == (CONTENT_RETURNING_TOOLS | NON_CONTENT_TOOLS)
        assert not (CONTENT_RETURNING_TOOLS & NON_CONTENT_TOOLS)

        # Static AST verification on server.py: every content tool (or its _sync_ handler) uses
        # safe_untrusted or _wrap_untrusted (or delegates directly to another classified content tool).
        server_src = Path(__file__).resolve().parents[1] / "src/chatvault_mcp/mcp/server.py"
        tree = ast.parse(server_src.read_text(encoding="utf-8"))
        fn_map = {
            node.name: ast.unparse(node)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for tool_name in sorted(CONTENT_RETURNING_TOOLS):
            body_src = fn_map[tool_name]
            sync_src = fn_map.get(f"_sync_{tool_name}", "")
            combined = body_src + "\n" + sync_src
            delegates = any(other in body_src for other in CONTENT_RETURNING_TOOLS if other != tool_name) or (
                f"_sync_{tool_name}" in body_src
            )
            has_wrap = ("safe_untrusted(" in combined) or ("_wrap_untrusted(" in combined)
            assert has_wrap or delegates, f"Tool {tool_name} is missing safe_untrusted/_wrap_untrusted"

        # Runtime verification across content tools (success path returns spotlighting & strips BiDi canary)
        runtime_calls: dict[str, dict] = {
            "wechat_core_sessions": {},
            "wechat_core_contacts": {},
            "wechat_core_group_members": {"group": "room_team@chatroom"},
            "wechat_core_resolve_session": {"query": "Alice"},
            "wechat_core_messages": {"session": "wxid_alice"},
            "wechat_core_threads": {"session": "room_team@chatroom"},
            "wechat_core_context": {"session": "wxid_alice", "server_id": 1001},
            "wechat_core_unread": {},
            "wechat_core_dossier": {"contact": "wxid_alice"},
            "wechat_core_relationships": {},
            "wechat_core_favorites": {},
            "wechat_core_timeline": {},
            "wechat_core_recalls": {},
            "wechat_core_search": {"session": "wxid_alice", "query": "urgent"},
            "wechat_core_search_all": {"query": "urgent"},
            "wechat_core_imported_search": {"query": "urgent"},
            "wechat_core_moments": {},
            "wechat_core_moments_search": {"query": "test"},
            "wechat_core_moments_interactions": {},
            "wechat_core_solitaires": {},
            "wechat_core_friend_requests": {},
            "wechat_core_events": {"group": "room_team@chatroom"},
            "wechat_core_media_status": {"group": "wxid_alice", "source_server_id": "1001"},
            "wechat_core_media_inbox": {},
            "wechat_core_media_retention": {},
            "wechat_chats": {},
            "wechat_messages": {"username": "wxid_alice"},
            "wechat_search": {"q": "urgent"},
            "wechat_contacts": {},
            "wechat_moments": {},
            "wechat_moments_search": {"query": "test"},
        }
        for name, args in runtime_calls.items():
            res = server.call_tool_sync(name, args)
            assert isinstance(res, dict), f"{name} did not return dict"
            assert res.get("schema") != "wechat.core.error.v1", f"{name} errored: {res}"
            assert res.get("spotlighting", {}).get("enabled") is True, f"{name} missing spotlighting"
            assert "\u202e" not in json.dumps(res, ensure_ascii=False), f"{name} leaked BiDi canary"

        # Runtime error-branch verification: missing media -> safe error envelope, no raw path/wxid
        err = server.call_tool_sync(
            "wechat_core_media_export",
            {"resource_id": "x", "session": "wxid_alice123456", "source_server_id": "999999"},
        )
        assert err["schema"] == "wechat.core.error.v1"
        assert "wxid_alice123456" not in json.dumps(err)
    finally:
        reader.close()


def test_connection_server_sessions_and_resolve_apply_spotlighting(tmp_path: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX companion profile permissions test")
    profile = initialize_demo(tmp_path / "profile", "sec")
    dec = profile.root / "snapshot" / "decrypted"
    with contextlib.closing(sqlite3.connect(dec / "session" / "session.db")) as sdb, sdb:
        sdb.execute("UPDATE SessionTable SET summary = 'Evil\u202eOverride';")
        sdb.commit()
    with contextlib.closing(sqlite3.connect(dec / "contact" / "contact.db")) as cdb, cdb:
        cdb.execute("UPDATE contact SET remark = 'Boss\u202eHidden' WHERE username = 'wxid_demo_alice';")
        cdb.commit()

    snap = Snapshot(profile)
    try:
        sess_res = snap.call("sessions", None)
        assert sess_res.get("spotlighting", {}).get("enabled") is True
        assert "\u202e" not in json.dumps(sess_res, ensure_ascii=False)

        resolve_res = snap.call("resolve_session", None, query="Boss")
        assert resolve_res.get("spotlighting", {}).get("enabled") is True
        assert "\u202e" not in json.dumps(resolve_res, ensure_ascii=False)
    finally:
        snap.close()


# ---------------------------------------------------------------------------
# Area 3: Local HTTP API Security
# ---------------------------------------------------------------------------


def test_rest_api_blocks_docs_bad_host_origin_and_redacts_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, reader = _build_synthetic_db(tmp_path)
    try:
        app = create_api_app(reader=reader, api_token=_TEST_TOKEN)
        client = TestClient(app)

        # OpenAPI / Swagger endpoints disabled (no unauthenticated schema leak)
        for path in ("/openapi.json", "/docs", "/redoc"):
            r = client.get(path)
            assert r.status_code == 404

        # DNS rebinding Host rejected with 421 + no-store
        r_host = client.get(
            "/api/stats",
            headers={"Authorization": f"Bearer {_TEST_TOKEN}", "Host": "evil.example.com"},
        )
        assert r_host.status_code == 421
        assert r_host.headers.get("cache-control") == "no-store"

        # Cross-origin Origin rejected with 403 + no-store
        r_orig = client.get(
            "/api/stats",
            headers={
                "Authorization": f"Bearer {_TEST_TOKEN}",
                "Host": "127.0.0.1:8300",
                "Origin": "https://evil.example.com",
            },
        )
        assert r_orig.status_code == 403
        assert r_orig.headers.get("cache-control") == "no-store"

        # Valid loopback Host + Origin succeeds and includes Cache-Control: no-store
        r_ok = client.get(
            "/api/stats",
            headers={
                "Authorization": f"Bearer {_TEST_TOKEN}",
                "Host": "127.0.0.1:8300",
                "Origin": "http://127.0.0.1:8300",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.headers.get("cache-control") == "no-store"

        # Strict allowed_hosts pins exact authority (rejects even testserver or other ports)
        pinned_app = create_api_app(
            reader=reader,
            api_token=_TEST_TOKEN,
            allowed_hosts=["127.0.0.1:8300"],
        )
        pinned_client = TestClient(pinned_app, headers={"Authorization": f"Bearer {_TEST_TOKEN}"})
        assert pinned_client.get("/api/stats").status_code == 421
        assert pinned_client.get("/api/stats", headers={"Host": "127.0.0.1:9999"}).status_code == 421
        assert pinned_client.get("/api/stats", headers={"Host": "127.0.0.1:8300"}).status_code == 200

        # Error redaction on 422 ValueError in /api/relationships
        monkeypatch.setattr(
            RelationshipAnalyzer,
            "analyze",
            lambda self, **kw: (_ for _ in ()).throw(
                ValueError("Bad path /Users/victim/data for wxid_secret123456")
            ),
        )
        r_422 = client.get(
            "/api/relationships",
            headers={"Authorization": f"Bearer {_TEST_TOKEN}", "Host": "127.0.0.1:8300"},
        )
        assert r_422.status_code == 422
        detail = r_422.json()["detail"]
        assert "/Users/victim" not in detail
        assert "wxid_secret123456" not in detail

        # Unhandled exception returns generic 500 without leaking paths/wxids
        monkeypatch.setattr(
            reader,
            "list_chats",
            lambda **kw: (_ for _ in ()).throw(
                RuntimeError("synthetic-private-diagnostic /Users/victim/secret wxid_secret123456")
            ),
        )
        # The ASGI server must not receive a raw exception to log after the 500.
        r_500 = client.get(
            "/api/chats",
            headers={"Authorization": f"Bearer {_TEST_TOKEN}", "Host": "127.0.0.1:8300"},
        )
        assert r_500.status_code == 500
        assert r_500.json() == {"detail": "Internal server error"}
        assert r_500.headers["cache-control"] == "no-store"
        assert "RuntimeError" in caplog.text
        assert "synthetic-private-diagnostic" not in caplog.text
    finally:
        reader.close()


def test_rest_sync_checks_origin_before_work_and_omits_private_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sync = Mock(side_effect=OSError("synthetic-private-diagnostic"))
    monkeypatch.setattr("chatvault_mcp.api.server.SyncManager.sync_all", sync)
    config, reader = _build_synthetic_db(tmp_path)
    config.db_dir = tmp_path / "source"
    authority = "127.0.0.1:8300"
    app = create_api_app(config, reader, api_token=_TEST_TOKEN, allowed_hosts=[authority])
    with reader, TestClient(app, base_url=f"http://{authority}") as client:
        client.headers["Authorization"] = f"Bearer {_TEST_TOKEN}"
        assert client.post("/api/sync", headers={"Origin": "http://127.0.0.1:8301"}).status_code == 403
        sync.assert_not_called()
        response = client.post("/api/sync", headers={"Origin": f"http://{authority}"})
        sync.assert_called_once()
        assert response.status_code == 200
        assert response.json()["status"] == "sync_failed"
        assert response.json()["log"] == ["Sync error: OSError"]
        assert "synthetic-private-diagnostic" not in caplog.text


def test_private_output_aborted_replacement_preserves_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "runtime" / "private.txt"
    with private_output(target, "w") as output:
        output.write("original")
    with pytest.raises(RuntimeError, match="cancelled"):
        with private_output(target, "w") as output:
            output.write("partial")
            if os.name == "posix":
                assert stat.S_IMODE(os.fstat(output.fileno()).st_mode) == 0o600
                assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
            raise RuntimeError("cancelled")
    assert list(target.parent.iterdir()) == [target]
    assert target.read_text(encoding="utf-8") == "original"


# ---------------------------------------------------------------------------
# Area 4: Outbound Messaging Safety Flows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_ledger_row_does_not_bypass_elicitation_or_toxic_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, reader = _build_synthetic_db(tmp_path)
    http_calls: list = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def read(self, size=None):
            return b'{"status":"ok","retcode":0}'

    monkeypatch.setattr(
        "chatvault_mcp.reply.transport._open_send",
        lambda req, timeout: http_calls.append(req) or _FakeResp(),
    )

    try:
        ledger_path = cfg.runtime_dir / "outbound.sqlite"
        ledger = OutboundLedger(ledger_path)
        leaked = "acquisition floor is 42.5M USD and escrow code ALPHA-994827-DELTA."
        assert ledger.enqueue(
            OutboundRequest(
                idempotency_key="k_pending_clean",
                target="wxid_bob",
                body="Normal queued reply",
                account_id=cfg.wxid,
            )
        )
        assert ledger.enqueue(
            OutboundRequest(
                idempotency_key="k_pending_toxic",
                target="wxid_bob",
                body=leaked,
                account_id=cfg.wxid,
            )
        )

        server = create_mcp_server(config=cfg, reader=reader, core_only=True, outbound_ledger=ledger)
        # Read wxid_alice to populate toxic-flow guard
        server.call_tool_sync("wechat_core_messages", {"session": "wxid_alice"})

        class _DecliningCtx:
            supports_elicitation = True

            def __init__(self) -> None:
                self.calls = 0

            async def elicit(self, *, message: str, schema):
                self.calls += 1

                class _Res:
                    action = "decline"
                    data = None

                return _Res()

        send_fn = server._tool_manager.get_tool("wechat_core_send_text").fn

        # 1. Pre-existing pending clean row MUST still prompt elicitation (declining cancels dispatch)
        ctx1 = _DecliningCtx()
        res_clean = await send_fn(
            target="wxid_bob",
            body="Normal queued reply",
            idempotency_key="k_pending_clean",
            ctx=ctx1,
        )
        assert ctx1.calls == 1
        assert res_clean["status"] == "cancelled_by_user"
        assert len(http_calls) == 0

        # 2. Pre-existing pending toxic row MUST still trigger toxic-flow hold with zero dispatch
        ctx2 = _DecliningCtx()
        res_toxic = await send_fn(
            target="wxid_bob",
            body=leaked,
            idempotency_key="k_pending_toxic",
            ctx=ctx2,
        )
        assert res_toxic["status"] == "awaiting_approval"
        assert res_toxic["reason_code"] == TOXIC_FLOW_REVIEW_REASON
        assert len(http_calls) == 0
    finally:
        reader.close()


# ---------------------------------------------------------------------------
# Area 5: Import and Parser Limits (XML, ZIP, Documents)
# ---------------------------------------------------------------------------


def test_xml_parsers_reject_dtd_entity_expansion_and_deep_nesting(tmp_path: Path) -> None:
    dtd_bomb = (
        '<?xml version="1.0"?>'
        "<!DOCTYPE lolz ["
        ' <!ENTITY a "0123456789012345678901234567890123456789">'
        ' <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
        ' <!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">'
        ' <!ENTITY d "&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;">'
        "]>"
        "<msg><appmsg><title>&d;</title></appmsg></msg>"
    )
    from chatvault_mcp.db import doc_parser

    max_depth = getattr(doc_parser, "MAX_XML_DEPTH", 128)
    deep_xml = ("<a>" * (max_depth + 50)) + "x" + ("</a>" * (max_depth + 50))

    with pytest.raises(ValueError, match="DTD"):
        safe_xml_fromstring(dtd_bomb)
    with pytest.raises(ValueError, match="nesting depth"):
        safe_xml_fromstring(deep_xml)
    with pytest.raises(ValueError, match="maximum allowed size"):
        safe_xml_fromstring("<a/>", max_bytes=2)

    # All chat/media/exporter XML parsers reject DTD expansion and deep nesting cleanly
    assert _safe_parse_xml(dtd_bomb) is None
    assert _safe_parse_xml(deep_xml) is None

    exp = _parse_rich_content({"content": dtd_bomb})
    assert "0123456789" * 20 not in exp["text"]
    exp_deep = _parse_rich_content({"content": deep_xml})
    assert exp_deep["merged_items"] == []

    fav_dtd = _parse_fav_xml(dtd_bomb)
    assert fav_dtd["parse_error"] is True
    assert fav_dtd["title"] == ""
    fav_deep = _parse_fav_xml(deep_xml)
    assert fav_deep["parse_error"] is True

    assert MomentsReader._parse(1, "wxid_alice", dtd_bomb) is None
    assert MomentsReader._parse(1, "wxid_alice", deep_xml) is None
    assert _extract_media_title(dtd_bomb, 49) == "file_or_link"
    assert MediaManager.parse_media_reference({"type": 49, "content": dtd_bomb})["is_media"] is False
    assert RecallArchive._parse_revoke_tip(dtd_bomb)["is_revoke"] is False
    assert parse_call_record(dtd_bomb) is None

    # OOXML docx with deeply nested XML fails cleanly instead of crashing
    deep_docx = tmp_path / "deep.docx"
    with zipfile.ZipFile(deep_docx, "w") as zf:
        zf.writestr("word/document.xml", deep_xml.encode("utf-8"))
    doc_res = extract_document_text(deep_docx)
    assert doc_res["status"] == "error"
    assert "nesting depth" in doc_res["error"]


def test_zip_entry_depth_length_and_container_size_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep_path = "/".join(["d"] * 35) + "/file.txt"
    with pytest.raises(ZipSafetyError, match="nesting depth"):
        validate_zip_entry_name(deep_path)

    long_path = "a/" + ("b" * 520) + ".txt"
    with pytest.raises(ZipSafetyError, match="maximum length"):
        validate_zip_entry_name(long_path)

    long_seg = ("x" * 260) + ".txt"
    with pytest.raises(ZipSafetyError, match="255"):
        validate_zip_entry_name(long_seg)

    zp_deep = tmp_path / "deep.zip"
    with zipfile.ZipFile(zp_deep, "w") as zf:
        zf.writestr(deep_path, b"hello")
    with pytest.raises(ZipImportError, match="nesting depth"):
        import_forward_zip(zp_deep, tmp_path / "arch.sqlite")

    zp_small = tmp_path / "small.zip"
    with zipfile.ZipFile(zp_small, "w") as zf:
        zf.writestr("chat.txt", b"2026-12-01 10:00:00 Alice: hi\n")
    monkeypatch.setattr(forward_zip, "MAX_ZIP_FILE_BYTES", 10)
    with pytest.raises(ZipImportError, match="maximum allowed size"):
        import_forward_zip(zp_small, tmp_path / "arch2.sqlite")


# ---------------------------------------------------------------------------
# Area 6: Logs, Cache, and Index Permissions & Contents
# ---------------------------------------------------------------------------


def test_trigger_archive_dir_is_private_0700_and_log_redacts_wxid(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, reader = _build_synthetic_db(tmp_path)
    try:
        arch_dir = tmp_path / "new_trigger_dir"
        arch_file = arch_dir / "events.jsonl"
        rules = [
            TriggerRule(name="arch_rule", keywords=("urgent",), action="archive_file", archive_path=str(arch_file), cooldown_seconds=0),
            TriggerRule(name="log_rule", keywords=("urgent",), action="log", cooldown_seconds=0),
        ]
        engine = WatchTriggerEngine(
            reader,
            rules,
            state_path=tmp_path / "tstate.json",
            backfill_seconds=86400 * 365 * 20,
        )
        with caplog.at_level(logging.INFO, logger="chatvault_mcp.watcher.triggers"):
            res = engine.evaluate_once(changed_sessions=["wxid_alice"])
        assert res["fired"] >= 2
        if sys.platform != "win32":
            assert stat.S_IMODE(arch_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(arch_file.stat().st_mode) == 0o600
        # Ensure raw wxid_ (6+ char suffix) never leaks into trigger log messages
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="chatvault_mcp.watcher.triggers"):
            engine._dispatch_action(
                rules[1],
                {
                    "rule": "log_rule",
                    "session_display_name": "wxid_sensitive999",
                    "sender": "wxid_sender99999",
                    "preview": "urgent check",
                },
            )
        assert caplog.records
        for rec in caplog.records:
            msg = rec.getMessage()
            assert "wxid_sensitive999" not in msg
            assert "wxid_sender99999" not in msg
            assert "[REDACTED_WXID]" in msg
    finally:
        reader.close()


def test_vision_ocr_cache_binary_is_owner_only_0700(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX file mode test")

    cache_dir = tmp_path / "ocr_cache"
    cache_dir.mkdir(mode=0o755)
    os.chmod(cache_dir, 0o755)

    fake_swiftc = tmp_path / "fake_swiftc"
    fake_swiftc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(fake_swiftc, 0o700)

    def _fake_run(cmd, **kwargs):
        out_idx = cmd.index("-o") + 1
        out_bin = Path(cmd[out_idx])
        out_bin.write_bytes(b"#!/bin/sh\necho '{}'\n")

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr("chatvault_mcp.db.multimodal_index.subprocess.run", _fake_run)
    backend = VisionOCRBackend(cache_dir=cache_dir, swiftc_bin=str(fake_swiftc))
    compiled = backend._ensure_compiled_binary()
    assert compiled is not None
    assert stat.S_IMODE(cache_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(compiled.stat().st_mode) == 0o700
    assert hashlib.sha256(compiled.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Wave review regressions (post-5580c3d CHANGES REQUESTED fixes)
# ---------------------------------------------------------------------------


def _build_merged_forward_xml(num_items: int, body_pad_bytes: int, title: str = "Team History") -> str:
    items = []
    pad = "X" * body_pad_bytes
    for i in range(1, num_items + 1):
        items.append(
            f"<dataitem>"
            f"<sourcename>Member{i}</sourcename>"
            f"<sourcetime>2026-04-01 10:{i % 60:02d}:00</sourcetime>"
            f"<datadesc>Item-{i:02d} {pad}</datadesc>"
            f"</dataitem>"
        )
    record_inner = f"<recordinfo><datalist>{''.join(items)}</datalist></recordinfo>"
    escaped = (
        record_inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    return (
        f"<msg><appmsg><type>19</type><title>{title}</title>"
        f"<recorditem>{escaped}</recorditem></appmsg></msg>"
    )


def test_exporters_handle_542kb_60_item_merged_forward_and_summarize_over_limit(
    tmp_path: Path,
) -> None:
    from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES, MAX_XML_BYTES
    from chatvault_mcp.reports.exporters import (
        export_obsidian_markdown,
        export_offline_html_transcript,
    )

    assert 542 * 1024 < MAX_MESSAGE_XML_BYTES <= MAX_XML_BYTES

    # 1. Normal ~560 KB, 60-item merged forward must export completely in both HTML and Markdown
    xml_560k = _build_merged_forward_xml(60, body_pad_bytes=9100, title="Quarterly Review")
    assert len(xml_560k.encode("utf-8")) > 542 * 1024
    assert len(xml_560k.encode("utf-8")) < MAX_MESSAGE_XML_BYTES

    parsed = _parse_rich_content({"content": xml_560k})
    assert len(parsed["merged_items"]) == 60
    assert parsed["merged_title"] == "Quarterly Review"

    msg_ok = {
        "local_id": 1,
        "server_id": 1001,
        "create_time": 1760000100,
        "sender": "Alice",
        "content": xml_560k,
        "type": 49,
    }
    md_res = export_obsidian_markdown("Alice", [msg_ok], tmp_path / "md_ok")
    md_text = Path(md_res["path"]).read_text(encoding="utf-8")
    assert "> [!quote] Merged Forward: Quarterly Review" in md_text
    assert "Item-60" in md_text
    assert "<recorditem>" not in md_text

    html_path = export_offline_html_transcript("Alice", [msg_ok], tmp_path / "ok.html")
    html_text = html_path.read_text(encoding="utf-8")
    assert "Quarterly Review" in html_text
    assert "Item-60" in html_text
    assert "&lt;recorditem&gt;" not in html_text

    # Sibling XML parsers (favorites, dossier) also handle >512 KB up to MAX_MESSAGE_XML_BYTES
    fav_560k = f"<fav><title>Big Favorite</title><desc>{'Y' * (560 * 1024)}</desc></fav>"
    fav_parsed = _parse_fav_xml(fav_560k)
    assert not fav_parsed.get("parse_error")
    assert fav_parsed["title"] == "Big Favorite"
    assert _extract_media_title(xml_560k, 49) == "Quarterly Review"

    # 2. Over MAX_MESSAGE_XML_BYTES must output readable truncated summary, NEVER raw XML
    xml_over = _build_merged_forward_xml(
        250, body_pad_bytes=9000, title="Huge Forward Archive"
    )
    assert len(xml_over.encode("utf-8")) > MAX_MESSAGE_XML_BYTES

    parsed_over = _parse_rich_content({"content": xml_over})
    assert "truncated" in parsed_over["text"].lower()
    assert "Huge Forward Archive" in parsed_over["text"]
    assert "<msg" not in parsed_over["text"]
    assert "<recorditem" not in parsed_over["text"]

    msg_over = {**msg_ok, "local_id": 2, "server_id": 1002, "content": xml_over}
    md_over = export_obsidian_markdown("Alice", [msg_over], tmp_path / "md_over")
    md_over_text = Path(md_over["path"]).read_text(encoding="utf-8")
    assert "truncated" in md_over_text.lower()
    assert "Huge Forward Archive" in md_over_text
    assert "<msg>" not in md_over_text
    assert "<recorditem>" not in md_over_text

    html_over = export_offline_html_transcript("Alice", [msg_over], tmp_path / "over.html")
    html_over_text = html_over.read_text(encoding="utf-8")
    assert "truncated" in html_over_text.lower()
    assert "Huge Forward Archive" in html_over_text
    assert "&lt;recorditem&gt;" not in html_over_text


def test_cli_privacy_metadata_error_outputs_redacted_click_exception_across_commands(
    tmp_path: Path,
) -> None:
    from click.testing import CliRunner
    from chatvault_mcp.cli import main as cli_main

    cfg, reader = _build_synthetic_db(tmp_path)
    reader.close()

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "decrypted_dir": str(cfg.decrypted_dir),
                "wxid": cfg.wxid,
                "privacy": {"excluded_tags": ["secret"]},
            }
        ),
        encoding="utf-8",
    )
    # Corrupt contact.db so PrivacyMetadataError fires fail-closed
    (cfg.decrypted_dir / "contact" / "contact.db").write_bytes(b"corrupted-contact-db")

    runner = CliRunner()
    commands = [
        ["threads", "wxid_alice", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path)],
        [
            "context",
            "wxid_alice",
            "--around-time",
            "1760000100",
            "--db-dir",
            str(cfg.decrypted_dir),
            "--config",
            str(cfg_path),
        ],
        ["dossier", "wxid_alice", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path)],
        ["timeline", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path)],
        ["calls", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path)],
        ["crm", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path)],
        ["open-loops", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path)],
    ]
    for argv in commands:
        res = runner.invoke(cli_main, argv)
        assert res.exit_code != 0, f"{argv[0]} should fail closed"
        assert res.output.strip(), f"{argv[0]} produced empty output on PrivacyMetadataError"
        assert "Privacy metadata unavailable" in res.output, f"{argv[0]} missing reason: {res.output}"
        assert "chatvault-mcp sync" in res.output, f"{argv[0]} missing next step: {res.output}"
        assert "Traceback" not in res.output
        assert str(tmp_path) not in res.output


def test_resolve_session_roundtrip_with_invisible_controls_and_ambiguity(
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "decrypted"
    (db_dir / "contact").mkdir(parents=True)
    (db_dir / "session").mkdir(parents=True)
    (db_dir / "message").mkdir(parents=True)

    contacts = [
        (1, "wxid_zwnj_001", "", "Alice\u200cChen", "Alice\u200cChen"),
        (2, "wxid_zwj_002", "", "Family\u200dLead 👨‍👩‍👧‍👦", "Family\u200dLead 👨‍👩‍👧‍👦"),
        (3, "wxid_alm_003", "", "Omar\u061cAli", "Omar\u061cAli"),
        (4, "wxid_rlm_004", "", "Nadia\u200fK", "Nadia\u200fK"),
        (5, "wxid_dup_001", "", "Same\u200cName", "Same\u200cName"),
        (6, "wxid_dup_002", "", "SameName", "SameName"),
    ]
    with sqlite3.connect(db_dir / "contact" / "contact.db") as conn:
        conn.execute(
            "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, alias TEXT, remark TEXT, nick_name TEXT, local_type INTEGER DEFAULT 1)"
        )
        conn.executemany(
            "INSERT INTO contact (id, username, alias, remark, nick_name) VALUES (?, ?, ?, ?, ?)",
            contacts,
        )
        conn.commit()
    with sqlite3.connect(db_dir / "session" / "session.db") as conn:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER, summary TEXT, last_timestamp INTEGER, last_msg_sender TEXT)"
        )
        for i, (_, uname, _, _, _) in enumerate(contacts, start=1):
            conn.execute(
                "INSERT INTO SessionTable VALUES (?, 1, 0, 'hi', ?, ?)",
                (uname, 1760000000 + i, uname),
            )
        conn.commit()
    with sqlite3.connect(db_dir / "message" / "message_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.execute("CREATE TABLE Timestamp (timestamp INTEGER)")
        conn.execute("INSERT INTO Timestamp VALUES (1760000000)")
        conn.commit()

    cfg = Config(
        wechat_base_dir=tmp_path / "wechat",
        db_dir=tmp_path / "db_storage",
        decrypted_dir=db_dir,
        keys_file=tmp_path / "keys.json",
        decoded_image_dir=tmp_path / "images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_owner_synth",
    )
    reader = HistoryReader(db_dir)
    try:
        server = create_mcp_server(config=cfg, reader=reader, spotlighting=True)
        sess_res = server.call_tool_sync("wechat_core_sessions", {"limit": 20})
        by_id = {s["username"]: s["display_name"] for s in sess_res["sessions"]}

        # Display strips U+200C, U+061C, U+200F while preserving U+200D
        assert "\u200c" not in by_id["wxid_zwnj_001"]
        assert "\u061c" not in by_id["wxid_alm_003"]
        assert "\u200f" not in by_id["wxid_rlm_004"]
        assert "\u200d" in by_id["wxid_zwj_002"]

        # Round-trip every displayed name back into wechat_core_resolve_session
        for expected_wxid in ("wxid_zwnj_001", "wxid_zwj_002", "wxid_alm_003", "wxid_rlm_004"):
            displayed = by_id[expected_wxid]
            resolved = server.call_tool_sync("wechat_core_resolve_session", {"query": displayed})
            assert resolved["found"] is True, f"Failed round-trip for {expected_wxid} ({displayed!r})"
            assert resolved["ambiguous"] is False
            assert resolved["session"] == expected_wxid

        # Same visible name collision preserves existing ambiguity rules
        amb = server.call_tool_sync("wechat_core_resolve_session", {"query": by_id["wxid_dup_001"]})
        assert amb["found"] is True
        assert amb["ambiguous"] is True
        assert amb["session"] is None
        assert {c["username"] for c in amb["candidates"]} == {"wxid_dup_001", "wxid_dup_002"}

        # Exact wxid still resolves unambiguously
        exact = server.call_tool_sync("wechat_core_resolve_session", {"query": "wxid_dup_001"})
        assert exact["found"] is True
        assert exact["ambiguous"] is False
        assert exact["session"] == "wxid_dup_001"
    finally:
        reader.close()


def test_obsidian_sync_reuses_session_meta_index_and_honors_mid_sync_policy_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}
    orig_build = PrivacyPolicy.build_name_meta_index

    def _counting_build(self, session_meta_map):
        calls["n"] += 1
        return orig_build(self, session_meta_map)

    monkeypatch.setattr(PrivacyPolicy, "build_name_meta_index", _counting_build)

    meta_map = {
        "wxid_alice": {"username": "wxid_alice", "display_name": "Alice", "tags": []},
        "wxid_secret_bob": {
            "username": "wxid_secret_bob",
            "display_name": "SecretBob",
            "tags": ["secret"],
        },
    }
    favorites = [
        {
            "local_id": i,
            "update_time": 1760000000 + i,
            "title": f"Fav {i}",
            "text": f"Note {i}",
            "from_user": "wxid_secret_bob" if i % 10 == 0 else "wxid_alice",
            "from_name": "SecretBob" if i % 10 == 0 else "Alice",
        }
        for i in range(1, 51)
    ]

    res = sync_obsidian_vault(
        {"wxid_alice": [{"local_id": 1, "server_id": 1, "create_time": 1760000001, "sender": "Alice", "sender_wxid": "wxid_alice", "content": "hello"}]},
        tmp_path / "vault1",
        all_favorites=True,
        favorites=favorites,
        privacy_policy=PrivacyPolicy(excluded_contacts=("wxid_secret_bob",)),
        session_meta_map=meta_map,
    )
    assert res["favorites"]["synced"] == 45
    assert calls["n"] <= 2, f"Expected <=2 index builds, got {calls['n']}"

    # Mid-sync policy change: policy starts empty for first 2 favorites, then excludes wxid_alice
    calls["n"] = 0
    seen_calls = {"n": 0}

    def _dynamic_policy() -> PrivacyPolicy:
        seen_calls["n"] += 1
        # Empty for initial check + favorites #1..#2, then excludes wxid_alice for favorites #3..#5
        if seen_calls["n"] <= 3:
            return PrivacyPolicy()
        return PrivacyPolicy(excluded_contacts=("wxid_alice",))

    res2 = sync_obsidian_vault(
        {},
        tmp_path / "vault2",
        all_favorites=True,
        favorites=favorites[:5],
        privacy_policy=_dynamic_policy,  # type: ignore[arg-type]
        session_meta_map=meta_map,
    )
    assert res2["favorites"]["synced"] == 2
    assert calls["n"] == 1


def test_http_api_loopback_default_port_80_and_ipv6_localhost_aliases(
    tmp_path: Path,
) -> None:
    from chatvault_mcp.api.server import loopback_allowed_hosts
    from chatvault_mcp.mcp.http import _check_host_origin
    from starlette.datastructures import Headers

    cfg, reader = _build_synthetic_db(tmp_path)
    reader.close()

    # 1. REST API on IPv4 port 80 accepts bare Host & Origin without :80
    app_80 = create_api_app(cfg, api_token=_TEST_TOKEN, allowed_hosts=loopback_allowed_hosts("127.0.0.1", 80))
    headers = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    with TestClient(app_80) as client:
        for ok_host in ("127.0.0.1", "localhost", "127.0.0.1:80", "localhost:80"):
            r = client.get("/api/stats", headers={**headers, "Host": ok_host})
            assert r.status_code == 200, f"Host {ok_host} failed on port 80: {r.status_code}"
        for ok_origin in ("http://127.0.0.1", "http://localhost", "http://127.0.0.1:80"):
            r = client.get(
                "/api/stats", headers={**headers, "Host": "127.0.0.1", "Origin": ok_origin}
            )
            assert r.status_code == 200
        for bad_host in ("evil.example", "192.168.1.5", "127.0.0.1:8080", "0.0.0.0"):
            r = client.get("/api/stats", headers={**headers, "Host": bad_host})
            assert r.status_code == 421, f"Non-allowed host {bad_host} was not 421"
        r_bad_orig = client.get(
            "/api/stats", headers={**headers, "Host": "localhost", "Origin": "http://evil.example"}
        )
        assert r_bad_orig.status_code == 403

    # 2. REST API on IPv6 ::1:8300 accepts [::1]:8300 and localhost:8300, rejects non-loopback
    app_v6 = create_api_app(cfg, api_token=_TEST_TOKEN, allowed_hosts=loopback_allowed_hosts("::1", 8300))
    with TestClient(app_v6) as client:
        for ok_host in ("[::1]:8300", "localhost:8300"):
            r = client.get("/api/stats", headers={**headers, "Host": ok_host})
            assert r.status_code == 200, f"IPv6 host {ok_host} failed: {r.status_code}"
        for bad_host in ("[::1]", "localhost", "evil.example:8300", "[fe80::1]:8300"):
            r = client.get("/api/stats", headers={**headers, "Host": bad_host})
            assert r.status_code == 421

    # 3. REST API on IPv6 ::1:80 accepts bare [::1] and localhost
    app_v6_80 = create_api_app(cfg, api_token=_TEST_TOKEN, allowed_hosts=loopback_allowed_hosts("::1", 80))
    with TestClient(app_v6_80) as client:
        for ok_host in ("[::1]", "localhost", "[::1]:80", "localhost:80"):
            r = client.get("/api/stats", headers={**headers, "Host": ok_host})
            assert r.status_code == 200

    # 4. MCP HTTP _check_host_origin also accepts bare port 80 and IPv6 localhost while rejecting evil
    assert _check_host_origin(Headers({"host": "127.0.0.1"}), "127.0.0.1:80") is None
    assert _check_host_origin(Headers({"host": "[::1]"}), "[::1]:80") is None
    assert _check_host_origin(Headers({"host": "localhost:8302"}), "[::1]:8302") is None
    assert _check_host_origin(Headers({"host": "evil.example"}), "127.0.0.1:80") == 421


def test_triggers_lookback_dedupe_legacy_upgrade_and_batched_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import chatvault_mcp.watcher.triggers as triggers_mod

    cfg, reader = _build_synthetic_db(tmp_path)
    msg_db = cfg.decrypted_dir / "message" / "message_0.db"
    alice_table = md5_table("wxid_alice")
    contact_db = cfg.decrypted_dir / "contact" / "contact.db"
    contact_backup = contact_db.read_bytes()

    def _insert_alice_msg(local_id: int, server_id: int, create_time: int, content: str) -> None:
        with sqlite3.connect(msg_db) as conn:
            conn.execute(
                f'INSERT INTO "{alice_table}" VALUES (?, ?, 1, ?, 1, ?, 2, "", ?, NULL, 0, 0)',
                (local_id, server_id, local_id * 10, create_time, content),
            )
            conn.commit()
        with sqlite3.connect(cfg.decrypted_dir / "session" / "session.db") as conn:
            conn.execute(
                "UPDATE SessionTable SET last_timestamp = MAX(last_timestamp, ?) WHERE username = 'wxid_alice'",
                (create_time,),
            )
            conn.commit()

    try:
        rule = TriggerRule(
            name="urgent",
            keywords=("ALERT",),
            sessions=("wxid_alice",),
            action="log",
            cooldown_seconds=0,
        )

        # --- Part A: Same-second late arrival (smaller server_id), out-of-order, restart & parser stability ---
        base_t = 1760001000
        monkeypatch.setattr(triggers_mod.time, "time", lambda: base_t - 300)
        state_a = tmp_path / "state_a.json"
        eng = WatchTriggerEngine(
            reader, [rule], state_path=state_a, lookback_seconds=300
        )
        assert eng.evaluate_once()["seeded"] is True

        _insert_alice_msg(101, 500, base_t, "ALERT first-in-second")
        r1 = eng.evaluate_once(changed_sessions=["wxid_alice"])
        assert [e["server_id"] for e in r1["events"]] == [500]

        # Same second, SMALLER server_id arrives late!
        _insert_alice_msg(102, 450, base_t, "ALERT late-smaller-sid")
        r2 = eng.evaluate_once(changed_sessions=["wxid_alice"])
        assert [e["server_id"] for e in r2["events"]] == [450]

        # Out-of-order earlier message within lookback window arrives!
        _insert_alice_msg(103, 440, base_t - 15, "ALERT out-of-order-earlier")
        r3 = eng.evaluate_once(changed_sessions=["wxid_alice"])
        assert [e["server_id"] for e in r3["events"]] == [440]

        # Restart + mutate content/sender display name -> dedupe key must NOT re-fire!
        with sqlite3.connect(msg_db) as conn:
            conn.execute(
                f"UPDATE {alice_table} SET message_content = 'ALERT parser-reformatted' WHERE server_id = 500"
            )
            conn.commit()
        eng_restarted = WatchTriggerEngine(
            reader, [rule], state_path=state_a, lookback_seconds=300
        )
        r4 = eng_restarted.evaluate_once(changed_sessions=["wxid_alice"])
        assert r4["fired"] == 0

        # --- Part B: Legacy v1 cursor upgrade must NOT re-fire old messages, then catches new ones ---
        state_legacy = tmp_path / "state_legacy.json"
        state_legacy.write_text(
            json.dumps(
                {
                    "cursors": {"wxid_alice": [base_t, 500]},
                    "last_fired": {},
                    "seen_keys": [],
                    "updated_at": base_t,
                }
            ),
            encoding="utf-8",
        )
        _insert_alice_msg(104, 510, base_t + 5, "ALERT after-upgrade")
        eng_up = WatchTriggerEngine(
            reader, [rule], state_path=state_legacy, lookback_seconds=300
        )
        r_up = eng_up.evaluate_once(changed_sessions=["wxid_alice"])
        # Old messages (440, 450, 500 <= legacy floor (base_t, 500)) must NOT re-fire; only 510 fires
        assert [e["server_id"] for e in r_up["events"]] == [510]

        # Now after upgrade, a late message in the same second as 510 with smaller sid DOES fire
        _insert_alice_msg(105, 505, base_t + 5, "ALERT late-after-upgrade")
        r_up2 = eng_up.evaluate_once(changed_sessions=["wxid_alice"])
        assert [e["server_id"] for e in r_up2["events"]] == [505]

        # --- Part C: Metadata outage -> >40 backlog -> recovery drains in ascending batches with 0 loss/dupes ---
        policy = PrivacyPolicy(excluded_tags=("secret",))
        monkeypatch.setattr(triggers_mod.time, "time", lambda: base_t + 6)
        state_backlog = tmp_path / "state_backlog.json"
        eng_bl = WatchTriggerEngine(
            reader,
            [rule],
            state_path=state_backlog,
            privacy_policy=policy,
            messages_per_session=40,
            lookback_seconds=300,
        )
        assert eng_bl.evaluate_once()["seeded"] is True

        # Outage: corrupt contact.db -> engine fails closed without advancing cursor
        contact_db.write_bytes(b"corrupted-during-outage")
        with pytest.raises(PrivacyMetadataError):
            eng_bl.evaluate_once(changed_sessions=["wxid_alice"])

        # 65 new messages arrive while metadata is broken
        backlog_start = base_t + 100
        expected_sids = []
        for idx in range(1, 66):
            sid = 2000 + idx
            expected_sids.append(sid)
            _insert_alice_msg(200 + idx, sid, backlog_start + idx, f"ALERT backlog-{idx:02d}")

        # Metadata recovers
        contact_db.write_bytes(contact_backup)

        b1 = eng_bl.evaluate_once(changed_sessions=["wxid_alice"])
        b2 = eng_bl.evaluate_once(changed_sessions=["wxid_alice"])
        b3 = eng_bl.evaluate_once(changed_sessions=["wxid_alice"])

        sids_b1 = [e["server_id"] for e in b1["events"]]
        sids_b2 = [e["server_id"] for e in b2["events"]]
        sids_b3 = [e["server_id"] for e in b3["events"]]

        assert len(sids_b1) == 40
        assert len(sids_b2) == 25
        assert sids_b3 == []
        assert sids_b1 + sids_b2 == expected_sids

        # --- Part D: Window pruning & state file size cap ---
        monkeypatch.setattr(triggers_mod.time, "time", lambda: backlog_start + 2001)
        _insert_alice_msg(400, 9001, backlog_start + 2000, "ALERT far-future")
        r_prune = eng_bl.evaluate_once(changed_sessions=["wxid_alice"])
        assert [e["server_id"] for e in r_prune["events"]] == [9001]
        saved = json.loads(state_backlog.read_text(encoding="utf-8"))
        # All earlier backlog keys (< far_future - 300) were pruned
        assert set(saved["sessions"]["wxid_alice"]["done"]) == {"s:9001", f"l:main:400:{backlog_start + 2000}"}

        for j in range(1, 30):
            _insert_alice_msg(500 + j, 9100 + j, backlog_start + 2001, f"ALERT cap-{j}")
        with monkeypatch.context() as pressure:
            pressure.setattr(triggers_mod, "_MAX_STATE_FILE_BYTES", 512)
            first = eng_bl.evaluate_once(changed_sessions=["wxid_alice"])
            assert first["deferred"] and state_backlog.stat().st_size <= 512
            assert eng_bl.evaluate_once(changed_sessions=["wxid_alice"])["fired"] == 0
        resumed = eng_bl.evaluate_once(changed_sessions=["wxid_alice"])
        assert [e["server_id"] for e in first["events"] + resumed["events"]] == list(range(9101, 9130))
    finally:
        reader.close()


# ---------------------------------------------------------------------------
# Re-review regressions (R1-R4 + MCP localhost alias + CLI read registry)
# ---------------------------------------------------------------------------


def test_r1_large_merged_forward_plain_and_zstd_across_cli_exports_and_mcp_cap(
    tmp_path: Path,
) -> None:
    import zstandard as zstd
    from click.testing import CliRunner

    from chatvault_mcp.cli import main as cli_main
    from chatvault_mcp.db.decompress import MAX_CONTENT_BYTES, decompress_content
    from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES
    from chatvault_mcp.reports.exporters import export_obsidian_markdown
    from chatvault_mcp.reports.obsidian_sync import load_obsidian_watermark

    assert MAX_CONTENT_BYTES == 256 * 1024
    assert MAX_MESSAGE_XML_BYTES == 2 * 1024 * 1024

    cfg, reader = _build_synthetic_db(tmp_path)
    reader.close()

    xml_plain = _build_merged_forward_xml(60, body_pad_bytes=9150, title="Plain 60-Item Forward")
    xml_zstd = _build_merged_forward_xml(60, body_pad_bytes=9150, title="Zstd 60-Item Forward")
    assert len(xml_plain.encode("utf-8")) > 556_000
    assert len(xml_zstd.encode("utf-8")) > 556_000

    compressed_zstd = zstd.ZstdCompressor().compress(xml_zstd.encode("utf-8"))
    alice_table = md5_table("wxid_alice")
    msg_db = cfg.decrypted_dir / "message" / "message_0.db"
    with sqlite3.connect(msg_db) as conn:
        conn.execute(f'DELETE FROM "{alice_table}"')
        conn.execute(
            f'INSERT INTO "{alice_table}" VALUES (10, 5001, 49, 100, 1, 1760000100, 2, "", ?, NULL, 0, 0)',
            (xml_plain,),
        )
        conn.execute(
            f'INSERT INTO "{alice_table}" VALUES (11, 5002, 49, 110, 1, 1760000200, 2, "", ?, NULL, 4, 0)',
            (compressed_zstd,),
        )
        conn.commit()
    with sqlite3.connect(cfg.decrypted_dir / "session" / "session.db") as conn:
        conn.execute(
            "UPDATE SessionTable SET last_timestamp = 1760000200 WHERE username = 'wxid_alice'"
        )
        conn.commit()

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"decrypted_dir": str(cfg.decrypted_dir), "wxid": cfg.wxid}),
        encoding="utf-8",
    )
    runner = CliRunner()

    # Path 1: CLI export html
    html_out = tmp_path / "transcript.html"
    r_html = runner.invoke(
        cli_main,
        [
            "export",
            "html",
            "--db-dir",
            str(cfg.decrypted_dir),
            "--config",
            str(cfg_path),
            "--session",
            "wxid_alice",
            "-o",
            str(html_out),
        ],
    )
    assert r_html.exit_code == 0, r_html.output
    html_text = html_out.read_text(encoding="utf-8")
    assert html_text.count('<div class="merged-item">') == 120
    assert "&lt;recorditem&gt;" not in html_text

    # Path 2: CLI export obsidian (single-session Markdown)
    md_dir = tmp_path / "md_single"
    r_md = runner.invoke(
        cli_main,
        [
            "export",
            "obsidian",
            "--db-dir",
            str(cfg.decrypted_dir),
            "--config",
            str(cfg_path),
            "--session",
            "wxid_alice",
            "-o",
            str(md_dir),
        ],
    )
    assert r_md.exit_code == 0, r_md.output
    md_files = list(md_dir.glob("*.md"))
    assert len(md_files) == 1
    md_text = md_files[0].read_text(encoding="utf-8")
    assert md_text.count("> - [2026-04-01 ") == 120
    assert "<recorditem>" not in md_text

    # Path 3: CLI export obsidian (ordinary multi-session Obsidian)
    obs_dir = tmp_path / "obs_normal"
    r_obs = runner.invoke(
        cli_main,
        [
            "export",
            "obsidian",
            "--db-dir",
            str(cfg.decrypted_dir),
            "--config",
            str(cfg_path),
            "-o",
            str(obs_dir),
        ],
    )
    assert r_obs.exit_code == 0, r_obs.output
    obs_alice = next(p for p in obs_dir.glob("*.md") if "Alice" in p.name)
    obs_text = obs_alice.read_text(encoding="utf-8")
    assert obs_text.count("> - [2026-04-01 ") == 120
    assert "<recorditem>" not in obs_text

    # Path 4: CLI export obsidian --incremental (incremental Obsidian sync + watermark stability)
    inc_dir = tmp_path / "obs_inc"
    r_inc = runner.invoke(
        cli_main,
        [
            "export",
            "obsidian",
            "--incremental",
            "--db-dir",
            str(cfg.decrypted_dir),
            "--config",
            str(cfg_path),
            "--session",
            "wxid_alice",
            "-o",
            str(inc_dir),
        ],
    )
    assert r_inc.exit_code == 0, r_inc.output
    inc_alice = next(p for p in inc_dir.glob("*.md") if "Alice" in p.name)
    inc_text = inc_alice.read_text(encoding="utf-8")
    assert inc_text.count("> - [2026-04-01 ") == 120
    assert "<recorditem>" not in inc_text
    wm = load_obsidian_watermark(inc_dir / ".chatvault-obsidian-state.json")
    assert wm["sessions"]["wxid_alice"]["last_server_id"] == 5002
    assert wm["sessions"]["wxid_alice"]["last_second_ids"] == ["s:5002"]

    # Direct Markdown exporter parity
    direct_res = export_obsidian_markdown(
        "Alice",
        [
            {"local_id": 10, "server_id": 5001, "create_time": 1760000100, "sender": "Alice", "content": xml_plain},
            {"local_id": 11, "server_id": 5002, "create_time": 1760000200, "sender": "Alice", "content": xml_zstd},
        ],
        tmp_path / "direct_md",
    )
    assert Path(direct_res["path"]).read_text(encoding="utf-8").count("> - [2026-04-01 ") == 120

    # Decompression bomb guard: >256 KiB default and >2 MiB export cap both truncate cleanly
    bomb = zstd.ZstdCompressor().compress(b"B" * (MAX_MESSAGE_XML_BYTES + 2 * 1024 * 1024))
    bomb_default = decompress_content(bomb, wc_ct=4)
    assert bomb_default.endswith("... [TRUNCATED]")
    assert len(bomb_default.encode("utf-8")) <= MAX_CONTENT_BYTES + 32
    bomb_export = decompress_content(bomb, wc_ct=4, max_bytes=MAX_MESSAGE_XML_BYTES)
    assert bomb_export.endswith("... [TRUNCATED]")
    assert len(bomb_export.encode("utf-8")) <= MAX_MESSAGE_XML_BYTES + 32

    # MCP & HTTP API inherit 256 KiB default naturally without inflating payloads to 2 MiB
    r2 = HistoryReader(cfg.decrypted_dir)
    try:
        mcp = create_mcp_server(config=cfg, reader=r2, spotlighting=True)
        mcp_res = mcp.call_tool_sync(
            "wechat_core_messages",
            {"session": "wxid_alice", "limit": 10, "compact": False},
        )
        for m in mcp_res["messages"]:
            assert len(m["content"].encode("utf-8")) <= MAX_CONTENT_BYTES + 64
            assert m["content"].endswith("... [TRUNCATED]")
        mcp_budget = mcp.call_tool_sync(
            "wechat_core_messages",
            {"session": "wxid_alice", "limit": 10, "compact": False, "max_chars": 4000},
        )
        assert len(json.dumps(mcp_budget["messages"], ensure_ascii=False)) <= 4500
    finally:
        r2.close()


def test_r2_group_sender_prefix_xml_and_oversized_title_redact_and_privacy(
    tmp_path: Path,
) -> None:
    from chatvault_mcp.reports.exporters import (
        export_obsidian_markdown,
        export_offline_html_transcript,
    )

    xml_60 = _build_merged_forward_xml(60, body_pad_bytes=200, title="Group Sync Notes")
    prefixed_msg = {
        "local_id": 1,
        "server_id": 7001,
        "create_time": 1760000100,
        "sender": "Alice",
        "sender_wxid": "wxid_alice",
        "content": f"wxid_alice:\n{xml_60}",
        "type": 49,
    }
    parsed = _parse_rich_content(prefixed_msg)
    assert len(parsed["merged_items"]) == 60
    assert "<msg" not in parsed["text"]

    md_res = export_obsidian_markdown("Team Room", [prefixed_msg], tmp_path / "grp_md")
    md_txt = Path(md_res["path"]).read_text(encoding="utf-8")
    assert md_txt.count("> - [2026-04-01 ") == 60
    assert "<recorditem>" not in md_txt
    assert "wxid_alice:\n" not in md_txt

    html_p = export_offline_html_transcript("Team Room", [prefixed_msg], tmp_path / "grp.html")
    html_txt = html_p.read_text(encoding="utf-8")
    assert html_txt.count('<div class="merged-item">') == 60
    assert "&lt;recorditem&gt;" not in html_txt

    # Oversized >2 MiB group-prefixed XML: title obeys BOTH privacy filtering and --redact
    over_excluded = (
        f"wxid_alice:\n"
        + _build_merged_forward_xml(
            250,
            body_pad_bytes=9000,
            title="BobSecret and Alice Chat History",
        )
    )
    policy = PrivacyPolicy(excluded_contacts=("wxid_secret_bob",))
    meta_map = {
        "wxid_secret_bob": {
            "username": "wxid_secret_bob",
            "display_name": "BobSecret",
            "remark": "BobSecret",
            "tags": ["secret"],
            "is_group": False,
        }
    }
    p_priv = _parse_rich_content(
        {"sender_wxid": "wxid_alice", "content": over_excluded},
        privacy_policy=policy,
        session_meta_map=meta_map,
    )
    assert "truncated" in p_priv["text"].lower()
    assert "BobSecret" not in p_priv["text"]
    assert "<msg" not in p_priv["text"]

    # Entity-encoded phone number inside oversized XML title is redacted after unescaping
    over_pii = (
        f"wxid_alice:\n"
        + _build_merged_forward_xml(
            250,
            body_pad_bytes=9000,
            title="Call 138&#49;2345678 asap",
        )
    )
    p_redact = _parse_rich_content(
        {"sender_wxid": "wxid_alice", "content": over_pii},
        redact=True,
    )
    assert "truncated" in p_redact["text"].lower()
    assert "13812345678" not in p_redact["text"]
    assert "[REDACTED_PHONE]" in p_redact["text"]
    assert "<msg" not in p_redact["text"]


def test_r3_all_cli_commands_enumerated_and_privacy_readers_fail_closed(
    tmp_path: Path,
) -> None:
    import click
    from click.testing import CliRunner

    from chatvault_mcp.cli import main as cli_main

    def _walk_commands(cmd: click.Command, prefix: str = "") -> dict[str, click.Command]:
        if isinstance(cmd, click.Group):
            found: dict[str, click.Command] = {}
            for name, sub in cmd.commands.items():
                full = f"{prefix} {name}".strip()
                found.update(_walk_commands(sub, full))
            return found
        return {prefix: cmd}

    all_cmd_map = _walk_commands(cli_main)
    all_commands = set(all_cmd_map)

    # Every local-DB reading CLI subcommand MUST enforce PrivacyPolicy & fail closed on corrupt contact.db
    privacy_read_specs: dict[str, list[str]] = {
        "archive export": [
            "archive", "export", "--session", "wxid_alice",
            "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/arch",
        ],
        "calls": ["calls", "--db-dir", "{db}", "--config", "{cfg}", "--days", "0"],
        "context": ["context", "wxid_alice", "--around-time", "1700000500", "--db-dir", "{db}", "--config", "{cfg}"],
        "crm": ["crm", "--db-dir", "{db}", "--config", "{cfg}"],
        "dossier": ["dossier", "wxid_alice", "--db-dir", "{db}", "--config", "{cfg}"],
        "export csv": ["export", "csv", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/e.csv"],
        "export html": ["export", "html", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/e.html"],
        "export jsonl": ["export", "jsonl", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/e.jsonl"],
        "export obsidian": ["export", "obsidian", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/obs"],
        "favorites": ["favorites", "--db-dir", "{db}", "--config", "{cfg}", "--json"],
        "find": ["find", "urgent", "--db-dir", "{db}", "--config", "{cfg}"],
        "graph": ["graph", "update", "--db-dir", "{db}", "--config", "{cfg}"],
        "group-digest": [
            "group-digest", "--group", "example@chatroom", "--yesterday",
            "--db-dir", "{db}", "--config", "{cfg}", "--status-file", "{out}/sync.status",
        ],
        "open-loops": ["open-loops", "--db-dir", "{db}", "--config", "{cfg}"],
        "report daily": ["report", "daily", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/daily.html"],
        "report favorites": ["report", "favorites", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/favs.html"],
        "report portrait": ["report", "portrait", "--session", "wxid_alice", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/p.html"],
        "report style": ["report", "style", "--db-dir", "{db}", "--config", "{cfg}", "-o", "{out}/s.html"],
        "resolve": ["resolve", "BobSecret", "--db-dir", "{db}", "--config", "{cfg}", "--json"],
        "threads": ["threads", "wxid_alice", "--db-dir", "{db}", "--config", "{cfg}"],
        "timeline": ["timeline", "--db-dir", "{db}", "--config", "{cfg}"],
        "workflow evaluate": [
            "--config", "{cfg}", "workflow", "--rules", "{out}/rules.json",
            "evaluate", "--db-dir", "{db}", "--since", "0", "--dry-run",
        ],
    }

    # Explicit registry of non-privacy-read / server / admin / companion / outbound commands
    non_read_commands = {
        "api",
        "archive verify",
        "call-assistant",
        "call-control approve",
        "call-control mcp",
        "call-control preview",
        "call-control status",
        "companion client-config",
        "companion desk",
        "companion desktop",
        "companion init",
        "companion init-demo",
        "companion init-desktop",
        "companion init-media",
        "companion init-session-source",
        "companion media-job",
        "companion policy",
        "companion register",
        "companion rotate-token",
        "companion session-counts",
        "companion social",
        "companion status",
        "companion visible-sessions",
        "companion window-status",
        "daemon install",
        "daemon status",
        "daemon task",
        "daemon uninstall",
        "decrypt",
        "demo",
        "doctor",
        "group-join check",
        "group-join state",
        "e2e-sync demo",
        "e2e-sync diff",
        "e2e-sync init",
        "e2e-sync pull",
        "e2e-sync push",
        "e2e-sync status",
        "import-zip",
        "index",
        "info",
        "keys",
        "maintenance about",
        "maintenance cache",
        "maintenance clear",
        "maintenance diagnose",
        "maintenance isolation",
        "maintenance preview",
        "maintenance updates",
        "mcp",
        "recall",
        "reply",
        "send",
        "send-queue approve",
        "send-queue bind",
        "send-queue bridge-approvals",
        "send-queue bridge-approve",
        "send-queue bridge-reject",
        "send-queue bridge-status",
        "send-queue ilink-approve",
        "send-queue ilink-reject",
        "send-queue ilink-senders",
        "send-queue list",
        "send-queue pause",
        "send-queue reject",
        "send-queue resume",
        "send-queue review",
        "send-queue status",
        "serve",
        "setup",
        "sync",
        "triage",  # Explicit JSONL only, no contact DB. Covered by test_local_triage.
        "triggers check",
        "upgrade",
        "vision",  # Local capture or explicit JSONL preview only. Never reads account or archive databases.
        "workflow approve",
        "workflow compensate",
        "workflow dry-run",
        "workflow execute",
        "workflow list",
        "workflow reject",
        "workflow review",
        "workflow show",
    }

    registered = set(privacy_read_specs) | non_read_commands
    unregistered = all_commands - registered
    assert not unregistered, f"Unregistered CLI command(s) missing privacy classification: {sorted(unregistered)}"

    # Automatically audit non_read_commands to prevent misclassifying a chat/favorite/moment reader
    import inspect

    forbidden_read_tokens = (
        "TimelineReader",
        "FavoritesReader",
        "MomentsReader",
        "DossierBuilder",
        "RelationshipAnalyzer",
        "OpenLoopsTracker",
        "list_call_records",
    )
    documented_non_read_exceptions: dict[str, str] = {
        "index": "Builds local private FTS5/vector index; privacy filtering runs at query time.",
        "triggers check": "Read-only watch trigger evaluator; has dedicated fail-closed privacy tests.",
    }
    for cmd_name in sorted(non_read_commands):
        cmd_obj = all_cmd_map.get(cmd_name)
        if cmd_obj is None or cmd_obj.callback is None or cmd_name in documented_non_read_exceptions:
            continue
        try:
            src_text = inspect.getsource(cmd_obj.callback)
        except OSError:
            continue
        for token in forbidden_read_tokens:
            assert token not in src_text, (
                f"CLI `{cmd_name}` is classified as non-read but references `{token}`; "
                "move it to privacy_read_specs or document the exception."
            )

    cfg, reader = _build_synthetic_db(tmp_path)
    reader.close()
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "decrypted_dir": str(cfg.decrypted_dir),
                "wxid": cfg.wxid,
                "privacy": {"excluded_tags": ["secret"]},
            }
        ),
        encoding="utf-8",
    )
    out_root = tmp_path / "outs"
    out_root.mkdir()
    rules_file = Path(__file__).resolve().parents[1] / "docs/workflow/rules.json"
    (out_root / "rules.json").write_bytes(rules_file.read_bytes())
    runner = CliRunner()

    # 1. With intact contact.db, favorites and resolve must hide excluded records
    r_fav_ok = runner.invoke(
        cli_main,
        ["favorites", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path), "--json"],
    )
    assert r_fav_ok.exit_code == 0, r_fav_ok.output
    assert "Secret favorite note" not in r_fav_ok.output
    assert "wxid_secret_bob" not in r_fav_ok.output

    r_res_ok = runner.invoke(
        cli_main,
        ["resolve", "BobSecret", "--db-dir", str(cfg.decrypted_dir), "--config", str(cfg_path), "--json"],
    )
    assert r_res_ok.exit_code == 0, r_res_ok.output
    assert json.loads(r_res_ok.output)["found"] is False

    # 2. Corrupt contact.db -> EVERY privacy-reading CLI command must fail closed with redacted ClickException
    (cfg.decrypted_dir / "contact" / "contact.db").write_bytes(b"corrupted-contact-db")
    extra_specs = {
        **privacy_read_specs,
        "export obsidian --incremental": [
            "export",
            "obsidian",
            "--incremental",
            "--all-favorites",
            "--db-dir",
            "{db}",
            "--config",
            "{cfg}",
            "-o",
            "{out}/obs_inc",
        ],
    }
    for label, template in extra_specs.items():
        if label == "archive export" and os.name != "posix":
            # Archive export requires owner-only POSIX permissions and fails before reading contact.db on Windows.
            continue
        argv = [
            tok.format(db=str(cfg.decrypted_dir), cfg=str(cfg_path), out=str(out_root))
            for tok in template
        ]
        res = runner.invoke(cli_main, argv)
        assert res.exit_code != 0, f"CLI `{label}` exited 0 on corrupt contact.db: {res.output}"
        assert res.output.strip(), f"CLI `{label}` produced empty output on PrivacyMetadataError"
        assert "Privacy metadata unavailable" in res.output, f"CLI `{label}` missing reason: {res.output}"
        assert "chatvault-mcp sync" in res.output, f"CLI `{label}` missing next step: {res.output}"
        assert "Traceback" not in res.output
        assert str(tmp_path) not in res.output


def test_r4_cli_obsidian_incremental_honors_mid_run_config_file_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    import chatvault_mcp.reports.obsidian_sync as obs_mod
    from chatvault_mcp.cli import main as cli_main

    cfg, reader = _build_synthetic_db(tmp_path)
    reader.close()

    # Add 4 Alice favorites to favorite.db
    with sqlite3.connect(cfg.decrypted_dir / "favorite" / "favorite.db") as fdb:
        for i in range(10, 14):
            fdb.execute(
                "INSERT INTO fav_db_item VALUES(?, ?, 1, ?, ?, '', 'wxid_alice', '', 0);",
                (
                    i,
                    i,
                    1700000900 + i,
                    f"<fav><title>Alice Fav {i}</title><desc>Body {i}</desc></fav>",
                ),
            )
        fdb.commit()

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "decrypted_dir": str(cfg.decrypted_dir),
                "wxid": cfg.wxid,
                "privacy": {"excluded_contacts": ["wxid_secret_bob"]},
            }
        ),
        encoding="utf-8",
    )

    # Simulate user updating config.json mid-sync right after the 1st Alice favorite is written
    orig_private_output = obs_mod.private_output
    fav_writes = {"n": 0}

    @contextlib.contextmanager
    def _mutate_config_after_first_fav(path, *args, **kwargs):
        with orig_private_output(path, *args, **kwargs) as fh:
            yield fh
        if "Favorites" in Path(path).parts and Path(path).suffix == ".md":
            fav_writes["n"] += 1
            if fav_writes["n"] == 1:
                cfg_path.write_text(
                    json.dumps(
                        {
                            "decrypted_dir": str(cfg.decrypted_dir),
                            "wxid": cfg.wxid,
                            "privacy": {"excluded_contacts": ["wxid_secret_bob", "wxid_alice"]},
                        }
                    ),
                    encoding="utf-8",
                )

    monkeypatch.setattr(obs_mod, "private_output", _mutate_config_after_first_fav)

    out_dir = tmp_path / "vault_live_policy"
    runner = CliRunner()
    res = runner.invoke(
        cli_main,
        [
            "export",
            "obsidian",
            "--incremental",
            "--all-favorites",
            "--db-dir",
            str(cfg.decrypted_dir),
            "--config",
            str(cfg_path),
            "-o",
            str(out_dir),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    # Only the 1st Alice favorite written before the mid-run config change should exist;
    # the remaining 3 Alice favorites must be blocked immediately!
    assert payload["favorites"]["synced"] == 1
    assert len(list((out_dir / "Favorites").glob("*.md"))) == 1


def test_mcp_http_127_0_0_1_accepts_localhost_alias() -> None:
    from starlette.datastructures import Headers

    from chatvault_mcp.mcp.http import _check_host_origin, _transport_security

    sec = _transport_security("127.0.0.1:8302")
    assert "127.0.0.1:8302" in sec.allowed_hosts
    assert "localhost:8302" in sec.allowed_hosts
    assert "http://localhost:8302" in sec.allowed_origins

    assert _check_host_origin(Headers({"host": "localhost:8302"}), "127.0.0.1:8302") is None
    assert (
        _check_host_origin(
            Headers({"host": "localhost:8302", "origin": "http://localhost:8302"}),
            "127.0.0.1:8302",
        )
        is None
    )
    assert _check_host_origin(Headers({"host": "evil.example:8302"}), "127.0.0.1:8302") == 421
    assert (
        _check_host_origin(
            Headers({"host": "localhost:8302", "origin": "http://evil.example:8302"}),
            "127.0.0.1:8302",
        )
        == 403
    )


def test_r9_policy_provider_reuses_canonical_config_parser_and_fails_closed(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from chatvault_mcp.privacy_scope import PolicyProvider

    cfg_file = tmp_path / "config.json"

    def _write(**kw: object) -> None:
        cfg_file.write_text(json.dumps(kw), encoding="utf-8")

    _write(privacy={"excluded_contacts": ["wxid_hidden_u"]})
    provider = PolicyProvider(config_path=cfg_file, env={})
    assert provider.get().excluded_contacts == ("wxid_hidden_u",)

    # Permission revocation on cached config must fail closed, then recover on restore
    if os.name == "posix" and os.geteuid() != 0:
        cfg_file.chmod(0)
        try:
            with pytest.raises(PrivacyMetadataError):
                provider.get()
        finally:
            cfg_file.chmod(0o600)
        assert provider.get().excluded_contacts == ("wxid_hidden_u",)

    # Unlinking an explicit config_path or an existing startup config_file BEFORE first get() fails closed
    ephemeral = tmp_path / "ephemeral.json"
    ephemeral.write_text(json.dumps({"excluded_contacts": ["wxid_hidden_u"]}), encoding="utf-8")
    p_explicit = PolicyProvider(config_path=ephemeral, env={})
    p_existing = PolicyProvider(SimpleNamespace(config_file=ephemeral), env={})
    ephemeral.unlink()
    with pytest.raises(PrivacyMetadataError):
        p_explicit.get()
    with pytest.raises(PrivacyMetadataError):
        p_existing.get()
    ephemeral.write_text(json.dumps({"excluded_contacts": ["wxid_hidden_u"]}), encoding="utf-8")
    assert p_explicit.get().excluded_contacts == ("wxid_hidden_u",)
    assert p_existing.get().excluded_contacts == ("wxid_hidden_u",)

    # Non-existent default config_file at startup still returns empty policy
    p_absent = PolicyProvider(SimpleNamespace(config_file=tmp_path / "never_created.json"), env={})
    assert p_absent.get().is_empty

    # Invalid privacy section type must fail closed with PrivacyMetadataError, never fall back to empty
    _write(privacy=1)
    with pytest.raises(PrivacyMetadataError):
        provider.get()

    # Invalid list entry type must fail closed with PrivacyMetadataError
    _write(privacy={"excluded_contacts": [123]})
    with pytest.raises(PrivacyMetadataError):
        provider.get()

    # Top-level excluded_contacts takes priority over nested privacy.excluded_contacts (matching load_config)
    _write(excluded_contacts=["wxid_hidden_u"], privacy={"excluded_contacts": []})
    assert provider.get().excluded_contacts == ("wxid_hidden_u",)

    # MCP server started before disk config edit must see updated disk policy on very first call
    cfg, reader = _build_synthetic_db(tmp_path / "mcp_live")
    _write(decrypted_dir=str(cfg.decrypted_dir), wxid=cfg.wxid, privacy={"excluded_contacts": []})
    cfg.config_file = cfg_file
    try:
        mcp = create_mcp_server(config=cfg, reader=reader)
        _write(
            decrypted_dir=str(cfg.decrypted_dir),
            wxid=cfg.wxid,
            privacy={"excluded_contacts": ["wxid_secret_bob"]},
        )
        sess_res = mcp.call_tool_sync("wechat_core_sessions", {"limit": 20})
        assert all(s["username"] != "wxid_secret_bob" for s in sess_res["sessions"])
    finally:
        reader.close()


def test_r10_v090_bound_message_compat_and_long_idless_messages_stay_distinct(tmp_path: Path) -> None:
    from chatvault_mcp.db.decompress import (
        TRUNCATED_SUFFIX,
        decompress_content,
        legacy_zstd_truncated_variant,
    )
    from chatvault_mcp.media_jobs.catalog import BoundMessage, fingerprint
    from chatvault_mcp.reports.obsidian_sync import export_obsidian_incremental

    # Multibyte UTF-8 boundary: no double truncation, exact parity + v0.9.0 zstd fast-path variant accepted
    big_mb = "a" * 262_143 + "界" * 40
    base = {
        "session": "wxid_alice",
        "server_id": 1,
        "type": 49,
        "sender_wxid": "wxid_alice",
        "create_time": 1700000700,
    }
    full_msg = {**base, "content": big_mb}
    old_canonical = {**base, "content": decompress_content(big_mb, max_bytes=262_144)}
    zstd_variant_text = legacy_zstd_truncated_variant(old_canonical["content"], 262_144)
    assert zstd_variant_text == "a" * 262_143 + "\ufffd" + TRUNCATED_SUFFIX
    old_zstd_fast = {**base, "content": zstd_variant_text}

    # 1) Canonical fingerprint matches full message (True); BoundMessage.check accepts both canonical & zstd variant
    assert fingerprint(old_canonical) == fingerprint(full_msg)
    BoundMessage(session="wxid_alice", source_id="1", fingerprint=fingerprint(old_canonical)).check(
        full_msg
    )
    BoundMessage(session="wxid_alice", source_id="1", fingerprint=fingerprint(old_zstd_fast)).check(
        full_msg
    )
    # New writes only emit canonical fingerprint (never the \ufffd variant)
    assert fingerprint(full_msg) != fingerprint(old_zstd_fast)

    # 2) Two distinct ID-less messages sharing >256 KiB prefix must NOT collapse -> (1, 1)
    distinct_vault = tmp_path / "distinct_long_vault"
    msg_a = {**base, "server_id": 0, "local_id": 0, "content": "x" * 262_144 + "a"}
    msg_b = {**base, "server_id": 0, "local_id": 0, "content": "x" * 262_144 + "b"}
    d1 = export_obsidian_incremental("wxid_alice", [msg_a], distinct_vault)
    d2 = export_obsidian_incremental("wxid_alice", [msg_a, msg_b], distinct_vault)
    assert (d1["new_message_count"], d2["new_message_count"]) == (1, 1)


def test_r11_favorites_deep_pagination_total_invariant_across_cli_mcp_and_api(
    tmp_path: Path,
) -> None:
    from click.testing import CliRunner
    from chatvault_mcp.cli import main as cli_main

    cfg, reader = _build_synthetic_db(tmp_path / "favs")
    d = cfg.decrypted_dir
    cfg_hidden = tmp_path / "config_hidden.json"
    cfg_hidden.write_text(
        json.dumps(
            {
                "decrypted_dir": str(d),
                "wxid": cfg.wxid,
                "excluded_tags": ["unused"],
            }
        ),
        encoding="utf-8",
    )
    cfg_empty = tmp_path / "config_empty.json"
    cfg_empty.write_text(
        json.dumps({"decrypted_dir": str(d), "wxid": cfg.wxid}),
        encoding="utf-8",
    )
    cfg.config_file = cfg_hidden
    cfg.excluded_tags = ["unused"]

    with sqlite3.connect(d / "favorite" / "favorite.db") as conn:
        conn.executemany(
            'INSERT INTO fav_db_item VALUES(?,?,5,?,?,"","","",0)',
            [(i, i + 500, 1700000600 + i, "<favitem/>") for i in range(3, 2502)],
        )
        conn.commit()

    runner = CliRunner()
    try:
        # CLI favorites: identical normalized results with and without hide list for edge bounds
        for lim, off, exp_lim, exp_off in (
            (-1, 0, 1, 0),
            (0, 0, 1, 0),
            (1, -1, 1, 0),
            (501, 0, 500, 0),
        ):
            r_empty = runner.invoke(
                cli_main,
                ["-c", str(cfg_empty), "favorites", "--db-dir", str(d), "--json", "--limit", str(lim), "--offset", str(off)],
            )
            r_hidden = runner.invoke(
                cli_main,
                ["-c", str(cfg_hidden), "favorites", "--db-dir", str(d), "--json", "--limit", str(lim), "--offset", str(off)],
            )
            assert r_empty.exit_code == 0 and r_hidden.exit_code == 0
            d_empty, d_hidden = json.loads(r_empty.output), json.loads(r_hidden.output)
            assert d_empty["limit"] == d_hidden["limit"] == exp_lim
            assert d_empty["offset"] == d_hidden["offset"] == exp_off
            assert len(d_empty["favorites"]) == len(d_hidden["favorites"]) == exp_lim
            assert d_empty["total"] == d_hidden["total"] == 2501

        # CLI favorites: invariant total=2501 across different limits at offset=2500
        for lim in (20, 50):
            res = runner.invoke(
                cli_main,
                [
                    "-c",
                    str(cfg_hidden),
                    "favorites",
                    "--db-dir",
                    str(d),
                    "--json",
                    "--offset",
                    "2500",
                    "--limit",
                    str(lim),
                ],
            )
            assert res.exit_code == 0, res.output
            data = json.loads(res.output)
            assert data["total"] == 2501
            assert len(data["favorites"]) == 1
            assert data["has_more"] is False

        # MCP wechat_core_favorites: invariant total=2501 & 200 cap parity with/without hide list
        mcp = create_mcp_server(config=cfg, reader=reader)
        for lim in (20, 50):
            m_res = mcp.call_tool_sync(
                "wechat_core_favorites", {"offset": 2500, "limit": lim}
            )
            assert m_res["total"] == 2501
            assert len(m_res["favorites"]) == 1
            assert m_res["has_more"] is False
        m_cap = mcp.call_tool_sync("wechat_core_favorites", {"limit": 501, "offset": -5})
        assert m_cap["limit"] == 200 and m_cap["offset"] == 0 and len(m_cap["favorites"]) == 200

        # REST /api/favorites: invariant total=2501 and 422 preserved on out-of-range query params
        app = create_api_app(cfg, reader=reader, api_token=_TEST_TOKEN)
        with TestClient(app) as client:
            for lim in (20, 50):
                a_res = client.get(
                    "/api/favorites",
                    params={"offset": 2500, "limit": lim},
                    headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
                ).json()
                assert a_res["total"] == 2501
                assert len(a_res["favorites"]) == 1
                assert a_res["has_more"] is False
            for bad_params in ({"limit": 0}, {"limit": 501}, {"offset": -1}):
                bad_resp = client.get(
                    "/api/favorites",
                    params=bad_params,
                    headers={"Authorization": f"Bearer {_TEST_TOKEN}"},
                )
                assert bad_resp.status_code == 422
    finally:
        reader.close()


def test_r13_html_export_search_hits_long_body_and_tail_merged_items_without_duplicating_body(
    tmp_path: Path,
) -> None:
    import re
    import shutil
    import subprocess

    from chatvault_mcp.reports.exporters import export_offline_html_transcript

    n1 = "NEEDLE_TAIL_AFTER_4096"
    n2 = "NEEDLE_MERGED_100TH_ITEM"
    n3 = "NEEDLE_LARGE_60TH_ITEM"

    long_body = "x" * 5000 + f" {n1}"
    xml_100 = _build_merged_forward_xml(100, body_pad_bytes=40, title="100-Item Forward").replace(
        "Item-100 ", f"Item-100 {n2} "
    )
    xml_60_big = _build_merged_forward_xml(60, body_pad_bytes=9150, title="60-Item Big Forward").replace(
        "Item-60 ", f"Item-60 {n3} "
    )
    xml_adj = (
        "<msg><appmsg><type>19</type><title>Adj</title><recorditem>"
        "&lt;recordinfo&gt;&lt;datalist&gt;"
        "&lt;dataitem&gt;&lt;sourcename&gt;FirstUser&lt;/sourcename&gt;&lt;datadesc&gt;AlphaTail&lt;/datadesc&gt;&lt;/dataitem&gt;"
        "&lt;dataitem&gt;&lt;sourcename&gt;BetaHead&lt;/sourcename&gt;&lt;datadesc&gt;SecondBody&lt;/datadesc&gt;&lt;/dataitem&gt;"
        "&lt;/datalist&gt;&lt;/recordinfo&gt;"
        "</recorditem></appmsg></msg>"
    )
    assert n2 in xml_100 and n3 in xml_60_big
    assert len(xml_60_big.encode("utf-8")) > 550_000

    out_html = export_offline_html_transcript(
        "Alice",
        [
            {"local_id": 1, "server_id": 101, "create_time": 1760000100, "sender": "Alice", "content": long_body},
            {"local_id": 2, "server_id": 102, "create_time": 1760000200, "sender": "Alice", "content": xml_100},
            {"local_id": 3, "server_id": 103, "create_time": 1760000300, "sender": "Alice", "content": xml_60_big},
            {"local_id": 4, "server_id": 123, "create_time": 1760000400, "sender": "Alice", "content": "45678"},
            {"local_id": 5, "server_id": 124, "create_time": 1760000500, "sender": "Alice", "content": xml_adj},
        ],
        tmp_path / "search_test.html",
    )
    html_text = out_html.read_text(encoding="utf-8")

    # data-search holds only short metadata, never duplicates body/merged content
    data_attrs = re.findall(r'data-search="([^"]*)"', html_text)
    assert len(data_attrs) == 5
    for attr in data_attrs:
        assert len(attr) < 200
        for needle in (n1, n2, n3, "45678", "alphatail"):
            assert needle.lower() not in attr

    # Execute actual exported applyFilters() in Node.js (verifying per-field matching + 150ms debounce)
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node runs the exported search script")
    js_probe = r"""
const fs = require('fs');
const html = fs.readFileSync(process.argv[1], 'utf8');
const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>/);
if (!scriptMatch) throw new Error('missing script');
const rows = [];
const bodyHtml = html.split('<script')[0];
const parts = bodyHtml.split('<div class="msg-row ');
for (let i = 1; i < parts.length; i++) {
  const chunk = parts[i];
  const mAttr = chunk.match(/data-search="([^"]*)"/);
  const fieldNodes = [];
  const fieldRe = /<([a-z]+)[^>]*\bdata-search-field\b[^>]*>([\s\S]*?)<\/\1>/g;
  let fm;
  while ((fm = fieldRe.exec(chunk)) !== null) {
    fieldNodes.push({ textContent: fm[2].replace(/<[^>]+>/g, '') });
  }
  const row = {
    _attr: mAttr ? mAttr[1] : '',
    textContent: chunk.replace(/<[^>]+>/g, ''),
    _hidden: false,
    classList: {
      add(c) { if (c === 'hidden') row._hidden = true; },
      remove(c) { if (c === 'hidden') row._hidden = false; },
    },
    getAttribute(k) { return k === 'data-search' ? this._attr : null; },
    querySelectorAll(sel) { return sel === '[data-search-field]' ? fieldNodes : []; },
  };
  rows.push(row);
}
const searchInput = { value: '', _cb: null, addEventListener(e, cb) { if (e === 'input') this._cb = cb; } };
const root = { _theme: 'light', getAttribute() { return this._theme; }, setAttribute(k, v) { this._theme = v; } };
const document = {
  documentElement: root,
  querySelectorAll(sel) { return sel === '.filterable-item' ? rows : []; },
  querySelector() { return null; },
  getElementById(id) { return id === 'search-input' ? searchInput : null; },
};
const window = { matchMedia: () => ({ matches: false }) };
let scheduledDelay = null;
let scheduledFn = null;
let clearCount = 0;
let nextId = 1;
const setTimeoutStub = (fn, ms) => { scheduledFn = fn; scheduledDelay = ms; return nextId++; };
const clearTimeoutStub = () => { clearCount += 1; scheduledFn = null; };
new Function('document', 'window', 'setTimeout', 'clearTimeout', scriptMatch[1])(
  document, window, setTimeoutStub, clearTimeoutStub
);
if (!searchInput._cb) throw new Error('input listener not bound');
const results = {};
for (const q of process.argv.slice(2)) {
  searchInput.value = q;
  searchInput._cb();
  if (scheduledDelay < 100 || scheduledDelay > 300) throw new Error('unexpected debounce delay: ' + scheduledDelay);
  scheduledFn();
  results[q] = rows.map(r => !r._hidden);
}
console.log(JSON.stringify({ results, clearCount, scheduledDelay }));
"""
    proc = subprocess.run(
        [
            node_bin,
            "-e",
            js_probe,
            str(out_html),
            n1,
            n2,
            n3,
            "12345678",
            "123",
            "45678",
            "AlphaTailBetaHead",
            "AlphaTail",
            "BetaHead",
            "NONEXISTENT_QUERY_XYZ",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    res = payload["results"]
    assert payload["scheduledDelay"] == 150
    assert res[n1] == [True, False, False, False, False]
    assert res[n2] == [False, True, False, False, False]
    assert res[n3] == [False, False, True, False, False]
    # Adjacent fields (msg_id #123 + body 45678) and adjacent merged items must NOT concatenate
    assert res["12345678"] == [False, False, False, False, False]
    assert res["123"] == [False, False, False, True, False]
    assert res["45678"] == [False, False, False, True, False]
    assert res["AlphaTailBetaHead"] == [False, False, False, False, False]
    assert res["AlphaTail"] == [False, False, False, False, True]
    assert res["BetaHead"] == [False, False, False, False, True]
    assert res["NONEXISTENT_QUERY_XYZ"] == [False, False, False, False, False]

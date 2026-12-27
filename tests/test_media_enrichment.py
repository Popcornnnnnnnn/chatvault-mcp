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

"""Tests for inline media enrichment (enrich_media) across MCP message, unread, context, and timeline tools."""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List

import pytest

from chatvault_mcp.config import Config
from chatvault_mcp.db.media_crypto import AudioDecoderUnavailableError, ImageKeyRequiredError
from chatvault_mcp.db.multimodal_index import INDEX_FILENAME, MultimodalIndex
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.media_enrichment import enrich_messages, summarize_enrichment
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy import redact_message


def _build_fixture_db(tmp_path: Path) -> tuple[Config, HistoryReader]:
    """Build a synthetic decrypted db_storage with Alice DM, Bob DM, and a group chat."""
    db_storage = tmp_path / "db_storage"
    msg_dir = db_storage / "message"
    contact_dir = db_storage / "contact"
    session_dir = db_storage / "session"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute(
            "CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);"
        )
        db.executemany(
            "INSERT INTO contact VALUES(?, ?, ?, ?, ?);",
            [
                (1, "wxid_alice", "alice", "Alice", "Alice"),
                (2, "wxid_bob", "bob", "Bob", "Bob"),
                (3, "wxid_secret", "secret", "Hidden Contact", "Hidden"),
                (4, "room1@chatroom", "", "Team Room", "Team Room"),
            ],
        )
        db.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as db, db:
        db.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        db.executemany(
            "INSERT INTO SessionTable VALUES(?, ?, ?, ?, ?, ?);",
            [
                ("wxid_alice", 1, 2, "[语音]", 1710000300, "wxid_alice"),
                ("wxid_bob", 1, 1, "[图片]", 1710000250, "wxid_bob"),
                ("wxid_secret", 1, 1, "[图片]", 1710000260, "wxid_secret"),
                ("room1@chatroom", 2, 0, "hello", 1710000200, "wxid_alice"),
            ],
        )
        db.commit()

    img_xml = '<msg><img md5="aabbccddeeff00112233445566778899" length="1024" hdwidth="800" hdheight="600"/></msg>'
    voice_xml = '<msg><voicemsg voicelength="5200" length="800" voicemd5="11223344556677889900aabbccddeeff"/></msg>'
    file_xml = (
        "<msg><appmsg><title>plan.txt</title><type>6</type>"
        "<appattach><totallen>256</totallen><fileext>txt</fileext><md5>deadbeef</md5></appattach>"
        "</appmsg></msg>"
    )

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1710000300);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.executemany(
            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, ?);",
            [
                (1, "wxid_alice", 0),
                (2, "wxid_bob", 0),
                (3, "wxid_secret", 0),
                (4, "room1@chatroom", 1),
            ],
        )
        for sess in ("wxid_alice", "wxid_bob", "wxid_secret", "room1@chatroom"):
            tname = md5_table(sess)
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

        # Alice DM: text (101), image (102), voice (103), uncached image (104), file (105)
        t_alice = md5_table("wxid_alice")
        db.executemany(
            f'INSERT INTO "{t_alice}" VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 0);',
            [
                (1, 101, 1, 1, 1, 1710000100, 2, "", "Plain hello text"),
                (2, 102, 3, 2, 1, 1710000150, 2, "", img_xml),
                (3, 103, 34, 3, 1, 1710000200, 2, "", voice_xml),
                (4, 104, 3, 4, 1, 1710000250, 2, "", img_xml),
                (5, 105, 49, 5, 1, 1710000300, 2, "", file_xml),
            ],
        )

        # Bob DM: image (201) + voice (202)
        t_bob = md5_table("wxid_bob")
        db.executemany(
            f'INSERT INTO "{t_bob}" VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 0);',
            [
                (1, 201, 3, 1, 2, 1710000180, 2, "", img_xml),
                (2, 202, 34, 2, 2, 1710000250, 2, "", voice_xml),
            ],
        )

        # Secret DM: image (301) — hidden when PrivacyPolicy excludes wxid_secret
        t_secret = md5_table("wxid_secret")
        db.execute(
            f'INSERT INTO "{t_secret}" VALUES(1, 301, 3, 1, 3, 1710000260, 2, "", ?, NULL, 0, 0);',
            (img_xml,),
        )

        # Group chat: Alice voice (401), Hidden Contact image (402)
        t_room = md5_table("room1@chatroom")
        db.executemany(
            f'INSERT INTO "{t_room}" VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 0);',
            [
                (1, 401, 34, 1, 1, 1710000190, 2, "", voice_xml),
                (2, 402, 3, 2, 3, 1710000200, 2, "", img_xml),
            ],
        )
        db.commit()

    cfg = Config(
        db_dir=db_storage,
        decrypted_dir=db_storage,
        keys_file=tmp_path / "keys.json",
        wechat_base_dir=tmp_path,
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_me",
    )
    return cfg, HistoryReader(db_storage)


def test_mcp_tool_schemas_expose_optional_enrich_media_and_max_enrich(tmp_path: Path):
    cfg, reader = _build_fixture_db(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        for name in (
            "wechat_core_messages",
            "wechat_core_unread",
            "wechat_core_context",
            "wechat_core_timeline",
        ):
            schema = tools[name].inputSchema
            props = schema["properties"]
            required = schema.get("required", [])
            assert "enrich_media" in props
            assert "max_enrich" in props
            assert "enrich_media" not in required
            assert "max_enrich" not in required
            assert props["enrich_media"].get("default") == "none"
            assert props["max_enrich"].get("default") == 3
    finally:
        reader.close()


def test_enrich_media_none_leaves_output_unchanged_and_rejects_invalid_mode(tmp_path: Path):
    cfg, reader = _build_fixture_db(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        msg_res = server.call_tool_sync("wechat_core_messages", {"session": "wxid_alice"})
        assert "media_enrichment" not in msg_res
        for m in msg_res["messages"]:
            assert "media_text" not in m
            assert "media_enrichment" not in m

        ctx_res = server.call_tool_sync(
            "wechat_core_context", {"session": "wxid_alice", "server_id": 102}
        )
        assert "media_enrichment" not in ctx_res
        for m in ctx_res["messages"]:
            assert "media_text" not in m
            assert "media_enrichment" not in m

        unread_res = server.call_tool_sync("wechat_core_unread", {"preview_messages": 3})
        assert "media_enrichment" not in unread_res
        for s in unread_res["unread_sessions"]:
            for m in s.get("recent_messages", []):
                assert "media_text" not in m
                assert "media_enrichment" not in m

        tl_res = server.call_tool_sync("wechat_core_timeline", {"limit": 20})
        assert "media_enrichment" not in tl_res
        for m in tl_res["messages"]:
            assert "media_text" not in m
            assert "media_enrichment" not in m

        # Invalid enrich_media returns safe error envelope on all 4 tools
        for tool_name, args in (
            ("wechat_core_messages", {"session": "wxid_alice", "enrich_media": "bogus"}),
            (
                "wechat_core_context",
                {"session": "wxid_alice", "server_id": 102, "enrich_media": "bogus"},
            ),
            ("wechat_core_unread", {"enrich_media": "bogus"}),
            ("wechat_core_timeline", {"enrich_media": "bogus"}),
        ):
            err = server.call_tool_sync(tool_name, args)
            assert err.get("schema") == "wechat.core.error.v1"
            assert err.get("error_type") == "ValueError"
    finally:
        reader.close()


def test_enrich_media_cached_cold_start_and_single_batch_query_across_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, reader = _build_fixture_db(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader)

        # 1. Missing index DB: fast graceful degradation with not_cached, without creating sqlite file
        cold = server.call_tool_sync(
            "wechat_core_messages",
            {"session": "wxid_alice", "compact": True, "enrich_media": "cached"},
        )
        assert not (cfg.decrypted_dir / INDEX_FILENAME).exists()
        by_sid = {m["server_id"]: m for m in cold["messages"]}
        assert "media_enrichment" not in by_sid[101]  # plain text untouched
        assert by_sid[102]["media_enrichment"] == {"status": "not_cached", "kind": "image_ocr"}
        assert by_sid[103]["media_enrichment"] == {
            "status": "not_cached",
            "kind": "voice_transcript",
        }
        assert by_sid[105]["media_enrichment"] == {"status": "not_cached", "kind": "doc_excerpt"}
        assert cold["media_enrichment"]["not_cached"] == 4

        # 2. Populate MultimodalIndex with cached OCR, voice transcript, and doc excerpt
        idx = MultimodalIndex(cfg.decrypted_dir)
        idx.upsert_media_entry(
            doc_key="image_ocr:wxid_alice:102",
            source_kind="image_ocr",
            session="wxid_alice",
            source_id="102",
            title="receipt.png",
            text="Invoice #8842 Amount 199.00",
            created_at=1710000150,
            backend="apple_vision",
        )
        idx.upsert_media_entry(
            doc_key="voice:wxid_alice:103",
            source_kind="voice",
            session="wxid_alice",
            source_id="103",
            title="Voice 103",
            text="Meet at gate B at 3pm",
            created_at=1710000200,
            backend="whisper_cli",
        )
        idx.upsert_media_entry(
            doc_key="file:wxid_alice:105",
            source_kind="file",
            session="wxid_alice",
            source_id="105",
            title="plan.txt",
            text="Launch checklist item 1",
            created_at=1710000300,
            backend="stdlib_text",
        )
        idx.upsert_media_entry(
            doc_key="voice:wxid_bob:202",
            source_kind="voice",
            session="wxid_bob",
            source_id="202",
            title="Voice 202",
            text="Bob voice update from airport",
            created_at=1710000250,
            backend="whisper_cli",
        )

        # Spy on MultimodalIndex.get_entries_by_keys to prove strictly 1 batch call per tool invocation
        batch_calls: List[List[str]] = []
        orig_get_entries = MultimodalIndex.get_entries_by_keys

        def _spy_get_entries(self, doc_keys):
            batch_calls.append(list(doc_keys))
            return orig_get_entries(self, doc_keys)

        monkeypatch.setattr(MultimodalIndex, "get_entries_by_keys", _spy_get_entries)

        # wechat_core_messages
        batch_calls.clear()
        res_msg = server.call_tool_sync(
            "wechat_core_messages",
            {"session": "wxid_alice", "compact": True, "enrich_media": "cached"},
        )
        assert len(batch_calls) == 1
        by_sid = {m["server_id"]: m for m in res_msg["messages"]}
        assert "media_text" not in by_sid[101]
        assert by_sid[102]["media_text"] == {
            "kind": "image_ocr",
            "text": "Invoice #8842 Amount 199.00",
            "source": "cache",
            "backend": "apple_vision",
        }
        assert by_sid[102]["media_enrichment"] == {
            "status": "ok",
            "kind": "image_ocr",
            "source": "cache",
        }
        assert by_sid[103]["media_text"]["kind"] == "voice_transcript"
        assert by_sid[103]["media_text"]["text"] == "Meet at gate B at 3pm"
        assert by_sid[104]["media_enrichment"] == {"status": "not_cached", "kind": "image_ocr"}
        assert "media_text" not in by_sid[104]
        assert by_sid[105]["media_text"]["kind"] == "doc_excerpt"
        assert by_sid[105]["media_text"]["text"] == "Launch checklist item 1"
        assert res_msg["media_enrichment"]["cached_hits"] == 3
        assert res_msg["media_enrichment"]["not_cached"] == 1

        # wechat_core_unread: ONE single batch query across ALL unread sessions combined!
        batch_calls.clear()
        res_unread = server.call_tool_sync(
            "wechat_core_unread", {"preview_messages": 5, "enrich_media": "cached"}
        )
        assert len(batch_calls) == 1
        sessions_map = {s["username"]: s for s in res_unread["unread_sessions"]}
        alice_recent = {m["server_id"]: m for m in sessions_map["wxid_alice"]["recent_messages"]}
        bob_recent = {m["server_id"]: m for m in sessions_map["wxid_bob"]["recent_messages"]}
        assert alice_recent[103]["media_text"]["text"] == "Meet at gate B at 3pm"
        assert bob_recent[202]["media_text"]["text"] == "Bob voice update from airport"
        assert bob_recent[201]["media_enrichment"]["status"] == "not_cached"

        # wechat_core_context
        batch_calls.clear()
        res_ctx = server.call_tool_sync(
            "wechat_core_context",
            {
                "session": "wxid_alice",
                "server_id": 103,
                "before": 2,
                "after": 2,
                "enrich_media": "cached",
            },
        )
        assert len(batch_calls) == 1
        ctx_by_sid = {m["server_id"]: m for m in res_ctx["messages"]}
        assert ctx_by_sid[102]["media_text"]["text"] == "Invoice #8842 Amount 199.00"
        assert ctx_by_sid[103]["media_text"]["text"] == "Meet at gate B at 3pm"

        # wechat_core_timeline
        batch_calls.clear()
        res_tl = server.call_tool_sync(
            "wechat_core_timeline", {"limit": 20, "enrich_media": "cached"}
        )
        assert len(batch_calls) == 1
        tl_by_key = {(m["session"], m["server_id"]): m for m in res_tl["messages"]}
        assert tl_by_key[("wxid_alice", 102)]["media_text"]["text"] == "Invoice #8842 Amount 199.00"
        assert tl_by_key[("wxid_bob", 202)]["media_text"]["text"] == "Bob voice update from airport"
    finally:
        reader.close()


def test_enrich_media_auto_bounded_max_enrich_persists_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, reader = _build_fixture_db(tmp_path)
    img_file = tmp_path / "decoded.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
    wav_file = tmp_path / "decoded.wav"
    wav_file.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")

    derive_calls: List[tuple[str, str, str]] = []

    class _FakeMediaManager:
        def derive_image(self, resource_id: str, session: str, source_server_id: str):
            derive_calls.append(("image", session, source_server_id))
            return {"image_path": str(img_file)}

        def derive_audio(self, resource_id: str, session: str, source_server_id: str):
            derive_calls.append(("audio", session, source_server_id))
            return {"wav_path": str(wav_file), "duration_ms": 5200}

        def extract_file_text(self, resource_id: str, session: str, source_server_id: str, **_kw):
            derive_calls.append(("file", session, source_server_id))
            return {
                "status": "ok",
                "file_name": "plan.txt",
                "format": "txt",
                "backend": "stdlib_text",
                "total_pages": 1,
                "truncated": False,
                "text": "On-demand file excerpt",
            }

    class _FakeOCR:
        name = "fake_ocr"

        def available(self) -> bool:
            return True

        def extract_batch(self, paths):
            return {str(p): "OCR text from on-demand derive" for p in paths}

    class _FakeSTT:
        name = "fake_stt"

        def available(self) -> bool:
            return True

        def reason(self) -> str:
            return "ready"

        def transcribe(self, wav_path: Path) -> str:
            return "Voice transcript from on-demand derive"

    monkeypatch.setattr("chatvault_mcp.mcp.media_enrichment.select_ocr_backend", lambda _p="auto": _FakeOCR())
    monkeypatch.setattr(
        "chatvault_mcp.mcp.media_enrichment.select_transcriber",
        lambda **_kw: _FakeSTT(),
    )

    try:
        server = create_mcp_server(
            config=cfg, reader=reader, media_manager=_FakeMediaManager()  # type: ignore[arg-type]
        )

        # Alice has 4 media messages (102 img, 103 voice, 104 img, 105 file); cap max_enrich=2
        res_auto = server.call_tool_sync(
            "wechat_core_messages",
            {"session": "wxid_alice", "compact": True, "enrich_media": "auto", "max_enrich": 2},
        )
        assert len(derive_calls) == 2
        by_sid = {m["server_id"]: m for m in res_auto["messages"]}
        assert by_sid[102]["media_text"] == {
            "kind": "image_ocr",
            "text": "OCR text from on-demand derive",
            "source": "on_demand",
            "backend": "fake_ocr",
        }
        assert by_sid[103]["media_text"] == {
            "kind": "voice_transcript",
            "text": "Voice transcript from on-demand derive",
            "source": "on_demand",
            "backend": "fake_stt",
        }
        assert by_sid[104]["media_enrichment"] == {
            "status": "budget_exceeded",
            "kind": "image_ocr",
            "reason": "max_enrich_reached",
        }
        assert by_sid[105]["media_enrichment"] == {
            "status": "budget_exceeded",
            "kind": "doc_excerpt",
            "reason": "max_enrich_reached",
        }
        assert res_auto["media_enrichment"]["on_demand"] == 2
        assert res_auto["media_enrichment"]["budget_exceeded"] == 2

        # Subsequent enrich_media="cached" hits MultimodalIndex with ZERO new derive calls!
        derive_calls.clear()
        res_cached = server.call_tool_sync(
            "wechat_core_messages",
            {"session": "wxid_alice", "compact": True, "enrich_media": "cached"},
        )
        assert derive_calls == []
        cached_sid = {m["server_id"]: m for m in res_cached["messages"]}
        assert cached_sid[102]["media_text"]["source"] == "cache"
        assert cached_sid[102]["media_text"]["text"] == "OCR text from on-demand derive"
        assert cached_sid[103]["media_text"]["source"] == "cache"
        assert cached_sid[103]["media_text"]["text"] == "Voice transcript from on-demand derive"
        assert cached_sid[104]["media_enrichment"]["status"] == "not_cached"

        # wechat_core_unread enforces global max_enrich=1 across multiple unread sessions
        derive_calls.clear()
        res_unread = server.call_tool_sync(
            "wechat_core_unread",
            {"preview_messages": 5, "enrich_media": "auto", "max_enrich": 1},
        )
        assert len(derive_calls) == 1
        assert res_unread["media_enrichment"]["on_demand"] == 1
        assert res_unread["media_enrichment"]["budget_exceeded"] >= 1
    finally:
        reader.close()


def test_enrich_media_auto_degrades_cleanly_on_errors_missing_backends_and_timeouts(tmp_path: Path):
    idx = MultimodalIndex(tmp_path)
    img_file = tmp_path / "img.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
    wav_file = tmp_path / "voice.wav"
    wav_file.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")

    class _MixedMedia:
        def __init__(self) -> None:
            self.calls = 0

        def derive_image(self, _rid: str, _sess: str, sid: str):
            self.calls += 1
            if sid == "1":
                raise ImageKeyRequiredError("V2 AES key required")
            if sid == "2":
                raise FileNotFoundError("not cached locally")
            return {"image_path": str(img_file)}

        def derive_audio(self, _rid: str, _sess: str, sid: str):
            self.calls += 1
            if sid == "3":
                raise AudioDecoderUnavailableError("pilk missing")
            return {"wav_path": str(wav_file)}

    class _EmptyOCR:
        name = "empty_ocr"

        def available(self) -> bool:
            return True

        def extract_batch(self, paths):
            return {str(p): "" for p in paths}

    class _ReadySTT:
        name = "ready_stt"

        def available(self) -> bool:
            return True

        def reason(self) -> str:
            return "ready"

        def transcribe(self, _wav: Path) -> str:
            return "hello"

    msgs = [
        {"session": "wxid_alice", "server_id": 1, "type": 3, "content": "[图片]"},
        {"session": "wxid_alice", "server_id": 2, "type": 3, "content": "[图片]"},
        {"session": "wxid_alice", "server_id": 3, "type": 34, "content": "[语音]"},
        {"session": "wxid_alice", "server_id": 4, "type": 34, "content": "[语音]"},
        {"session": "wxid_alice", "server_id": 5, "type": 3, "content": "[图片]"},
    ]
    media = _MixedMedia()
    enriched, summary = enrich_messages(
        msgs,
        multimodal_index=idx,
        media_manager=media,
        mode="auto",
        max_enrich=10,
        ocr_backend=_EmptyOCR(),
        transcriber=_ReadySTT(),
    )
    assert enriched[0]["media_enrichment"] == {
        "status": "unavailable_local",
        "kind": "image_ocr",
        "reason": "image_key_required",
    }
    assert enriched[1]["media_enrichment"] == {
        "status": "unavailable_local",
        "kind": "image_ocr",
        "reason": "media_not_cached_locally",
    }
    assert enriched[2]["media_enrichment"] == {
        "status": "unavailable_local",
        "kind": "voice_transcript",
        "reason": "audio_decoder_unavailable",
    }
    # Second voice note short-circuits immediately after AudioDecoderUnavailableError
    assert enriched[3]["media_enrichment"] == {
        "status": "unavailable_local",
        "kind": "voice_transcript",
        "reason": "audio_decoder_unavailable",
    }
    # Image 5 ran OCR and got empty text -> marked empty and cached in processed_assets
    assert enriched[4]["media_enrichment"] == {
        "status": "empty",
        "kind": "image_ocr",
        "source": "on_demand",
    }
    assert summary["unavailable_local"] == 4
    assert summary["empty"] == 1

    # Re-running auto on image 5 hits cached empty status without calling derive_image again
    calls_before = media.calls
    re_enriched, _ = enrich_messages(
        [msgs[4]],
        multimodal_index=idx,
        media_manager=media,
        mode="auto",
        ocr_backend=_EmptyOCR(),
    )
    assert media.calls == calls_before
    assert re_enriched[0]["media_enrichment"] == {
        "status": "empty",
        "kind": "image_ocr",
        "source": "cache",
    }

    # Missing OCR/STT backends degrade gracefully without failing
    class _MissingOCR:
        name = "none"

        def available(self) -> bool:
            return False

        def extract_batch(self, paths):
            return {}

    class _MissingSTT:
        name = "none"

        def available(self) -> bool:
            return False

        def reason(self) -> str:
            return "whisper-cli missing"

        def transcribe(self, _wav: Path) -> str:
            return ""

    no_backend_msgs = [
        {"session": "wxid_alice", "server_id": 11, "type": 3, "content": "[图片]"},
        {"session": "wxid_alice", "server_id": 12, "type": 34, "content": "[语音]"},
    ]
    nb_out, _ = enrich_messages(
        no_backend_msgs,
        multimodal_index=idx,
        media_manager=media,
        mode="auto",
        ocr_backend=_MissingOCR(),
        transcriber=_MissingSTT(),
    )
    assert nb_out[0]["media_enrichment"]["reason"] == "ocr_backend_unavailable"
    assert nb_out[1]["media_enrichment"]["reason"] == "transcriber_unavailable"

    # Per-item timeout & wall-clock budget do NOT hang synchronous calls
    class _SlowOCR:
        name = "slow_ocr"

        def available(self) -> bool:
            return True

        def extract_batch(self, paths):
            time.sleep(1.5)
            return {str(p): "too late" for p in paths}

    t0 = time.monotonic()
    timed_out, to_summary = enrich_messages(
        [
            {"session": "wxid_alice", "server_id": 21, "type": 3, "content": "[图片]"},
            {"session": "wxid_alice", "server_id": 22, "type": 3, "content": "[图片]"},
        ],
        multimodal_index=idx,
        media_manager=media,
        mode="auto",
        max_enrich=5,
        wall_clock_budget_seconds=0.12,
        per_item_timeout_seconds=0.06,
        ocr_backend=_SlowOCR(),
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.75, f"Enrichment hung past timeout budget: {elapsed:.2f}s"
    assert timed_out[0]["media_enrichment"] == {
        "status": "budget_exceeded",
        "kind": "image_ocr",
        "reason": "item_timeout",
    }
    assert timed_out[1]["media_enrichment"]["status"] == "budget_exceeded"
    assert to_summary["budget_exceeded"] == 2


def test_redact_true_redacts_pii_and_secrets_in_media_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, reader = _build_fixture_db(tmp_path)
    wav_file = tmp_path / "pii.wav"
    wav_file.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")

    pii_text = "Call 13800138000 or email alice@example.com with Bearer secret_token_xyz987"

    class _FakeMedia:
        def derive_audio(self, _rid: str, _sess: str, _sid: str):
            return {"wav_path": str(wav_file), "duration_ms": 3000}

        def derive_image(self, _rid: str, _sess: str, _sid: str):
            raise FileNotFoundError("no image")

        def extract_file_text(self, _rid: str, _sess: str, _sid: str, **_kw):
            raise FileNotFoundError("no file")

    class _PiiSTT:
        name = "fake_stt"

        def available(self) -> bool:
            return True

        def reason(self) -> str:
            return "ready"

        def transcribe(self, _wav: Path) -> str:
            return pii_text

    monkeypatch.setattr(
        "chatvault_mcp.mcp.media_enrichment.select_transcriber", lambda **_kw: _PiiSTT()
    )
    monkeypatch.setattr(
        "chatvault_mcp.mcp.media_enrichment.select_ocr_backend",
        lambda _p="auto": type("_NoOCR", (), {"name": "none", "available": lambda self: False})(),
    )

    try:
        # 1. redact_message helper itself redacts media_text.text
        redacted_msg, counts = redact_message(
            {"content": "ok", "media_text": {"kind": "voice_transcript", "text": pii_text, "source": "cache"}}
        )
        assert "13800138000" not in redacted_msg["media_text"]["text"]
        assert "alice@example.com" not in redacted_msg["media_text"]["text"]
        assert "secret_token_xyz987" not in redacted_msg["media_text"]["text"]
        assert "[REDACTED_PHONE]" in redacted_msg["media_text"]["text"]
        assert "[REDACTED_EMAIL]" in redacted_msg["media_text"]["text"]
        assert "[REDACTED_TOKEN]" in redacted_msg["media_text"]["text"]
        assert counts.get("phone") == 1

        # 2. End-to-end wechat_core_timeline with redact=True + enrich_media="auto"
        server = create_mcp_server(
            config=cfg, reader=reader, media_manager=_FakeMedia()  # type: ignore[arg-type]
        )
        tl_redacted = server.call_tool_sync(
            "wechat_core_timeline",
            {"limit": 20, "redact": True, "enrich_media": "auto", "max_enrich": 3},
        )
        tl_map = {(m["session"], m["server_id"]): m for m in tl_redacted["messages"]}
        voice_mt = tl_map[("wxid_alice", 103)]["media_text"]["text"]
        assert "13800138000" not in voice_mt
        assert "alice@example.com" not in voice_mt
        assert "secret_token_xyz987" not in voice_mt
        assert "[REDACTED_PHONE]" in voice_mt
        assert "[REDACTED_EMAIL]" in voice_mt
        assert "[REDACTED_TOKEN]" in voice_mt

        # 3. Cached read with redact=True STILL redacts, while redact=False gets original unredacted cache
        tl_cached_redacted = server.call_tool_sync(
            "wechat_core_timeline",
            {"limit": 20, "redact": True, "enrich_media": "cached"},
        )
        tl_cr_map = {(m["session"], m["server_id"]): m for m in tl_cached_redacted["messages"]}
        assert "13800138000" not in tl_cr_map[("wxid_alice", 103)]["media_text"]["text"]

        tl_cached_plain = server.call_tool_sync(
            "wechat_core_timeline",
            {"limit": 20, "redact": False, "enrich_media": "cached"},
        )
        tl_cp_map = {(m["session"], m["server_id"]): m for m in tl_cached_plain["messages"]}
        assert "13800138000" in tl_cp_map[("wxid_alice", 103)]["media_text"]["text"]
    finally:
        reader.close()


def test_max_chars_budget_bounds_and_truncates_media_text(tmp_path: Path):
    cfg, reader = _build_fixture_db(tmp_path)
    idx = MultimodalIndex(cfg.decrypted_dir)
    idx.upsert_media_entry(
        doc_key="voice:wxid_alice:103",
        source_kind="voice",
        session="wxid_alice",
        source_id="103",
        title="Voice 103",
        text="A" * 1000,
        created_at=1710000200,
        backend="whisper_cli",
    )
    try:
        server = create_mcp_server(config=cfg, reader=reader)
        res = server.call_tool_sync(
            "wechat_core_messages",
            {
                "session": "wxid_alice",
                "type_": 34,
                "compact": True,
                "max_chars": 600,
                "enrich_media": "cached",
            },
        )
        assert res["truncated"] is True
        assert len(res["messages"]) == 1
        mt = res["messages"][0]["media_text"]
        assert mt.get("truncated") is True
        assert mt["text"].endswith("… [truncated]")
        serialized = json.dumps(res["messages"], ensure_ascii=False, separators=(",", ":"))
        assert len(serialized) <= 600
    finally:
        reader.close()


def test_privacy_policy_prevents_enrichment_of_excluded_sessions_and_senders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg, reader = _build_fixture_db(tmp_path)
    cfg.excluded_contacts = ["wxid_secret"]

    idx = MultimodalIndex(cfg.decrypted_dir)
    idx.upsert_media_entry(
        doc_key="image_ocr:wxid_secret:301",
        source_kind="image_ocr",
        session="wxid_secret",
        source_id="301",
        title="secret.png",
        text="TOP SECRET HIDDEN CONTENT",
        created_at=1710000260,
        backend="apple_vision",
    )
    idx.upsert_media_entry(
        doc_key="image_ocr:room1@chatroom:402",
        source_kind="image_ocr",
        session="room1@chatroom",
        source_id="402",
        title="hidden_member.png",
        text="HIDDEN GROUP MEMBER OCR",
        created_at=1710000200,
        backend="apple_vision",
    )
    idx.upsert_media_entry(
        doc_key="voice:room1@chatroom:401",
        source_kind="voice",
        session="room1@chatroom",
        source_id="401",
        title="Voice 401",
        text="Visible team voice note",
        created_at=1710000190,
        backend="whisper_cli",
    )

    looked_up_keys: List[str] = []
    orig_get_entries = MultimodalIndex.get_entries_by_keys

    def _spy_entries(self, doc_keys):
        looked_up_keys.extend(doc_keys)
        return orig_get_entries(self, doc_keys)

    monkeypatch.setattr(MultimodalIndex, "get_entries_by_keys", _spy_entries)

    try:
        server = create_mcp_server(config=cfg, reader=reader)

        # 1. Excluded DM returns excluded=True and NEVER queries MultimodalIndex
        looked_up_keys.clear()
        dm_res = server.call_tool_sync(
            "wechat_core_messages",
            {"session": "wxid_secret", "enrich_media": "cached"},
        )
        assert dm_res["excluded"] is True
        assert looked_up_keys == []

        # 2. Group chat filters out excluded sender's message (402) BEFORE enrichment lookup
        looked_up_keys.clear()
        room_res = server.call_tool_sync(
            "wechat_core_messages",
            {"session": "room1@chatroom", "enrich_media": "cached"},
        )
        assert [m["server_id"] for m in room_res["messages"]] == [401]
        assert room_res["messages"][0]["media_text"]["text"] == "Visible team voice note"
        assert "image_ocr:room1@chatroom:402" not in looked_up_keys
        assert "HIDDEN GROUP MEMBER OCR" not in json.dumps(room_res)

        # 3. Unread & Timeline never leak excluded session's cached OCR
        looked_up_keys.clear()
        unread_res = server.call_tool_sync(
            "wechat_core_unread", {"preview_messages": 5, "enrich_media": "cached"}
        )
        assert "TOP SECRET HIDDEN CONTENT" not in json.dumps(unread_res)
        assert "image_ocr:wxid_secret:301" not in looked_up_keys

        looked_up_keys.clear()
        tl_res = server.call_tool_sync(
            "wechat_core_timeline", {"limit": 50, "enrich_media": "cached"}
        )
        assert "TOP SECRET HIDDEN CONTENT" not in json.dumps(tl_res)
        assert "HIDDEN GROUP MEMBER OCR" not in json.dumps(tl_res)
        assert "image_ocr:wxid_secret:301" not in looked_up_keys
        assert "image_ocr:room1@chatroom:402" not in looked_up_keys
    finally:
        reader.close()


def test_summarize_enrichment_counts_each_ok_message_once():
    messages = [
        {"media_enrichment": {"status": "ok", "kind": "image_ocr", "source": "cache"}},
        {"media_enrichment": {"status": "ok", "kind": "voice_transcript", "source": "on_demand"}},
        {"media_enrichment": {"status": "empty", "kind": "file", "source": "on_demand"}},
    ]
    summary = summarize_enrichment("auto", messages, max_enrich=3)
    assert summary["media_messages"] == 3
    assert summary["enriched"] == 2
    assert summary["cached_hits"] == 1
    assert summary["on_demand"] == 1
    assert summary["empty"] == 1

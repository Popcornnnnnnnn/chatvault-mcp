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

"""Tests for incremental watermark-tracked Obsidian Vault sync, media dedup, and clippings."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.db.media_crypto import AudioDecoderUnavailableError, ImageKeyRequiredError
from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.reports import (
    DEFAULT_WATERMARK_FILENAME,
    LEGACY_MANAGED_END,
    LEGACY_MANAGED_START,
    MANAGED_END,
    MANAGED_START,
    export_obsidian_incremental,
    export_obsidian_markdown,
    extract_article_clipping,
    load_obsidian_watermark,
    sanitize_clipping_url,
    sync_obsidian_vault,
)


def _article_xml(
    title: str,
    url: str,
    *,
    des: str = "Article summary",
    source: str = "Tech Weekly",
    app_type: int = 5,
) -> str:
    url_xml = url.replace("&", "&amp;")
    return (
        f"<msg><appmsg><type>{app_type}</type>"
        f"<title>{title}</title>"
        f"<des>{des}</des>"
        f"<url>{url_xml}</url>"
        f"<sourcedisplayname>{source}</sourcedisplayname>"
        f"</appmsg></msg>"
    )


def _build_cli_sync_db(dec_dir: Path) -> Path:
    msg_dir = dec_dir / "message"
    contact_dir = dec_dir / "contact"
    session_dir = dec_dir / "session"
    fav_dir = dec_dir / "favorite"
    for d in (msg_dir, contact_dir, session_dir, fav_dir):
        d.mkdir(parents=True, exist_ok=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, remark TEXT, nick_name TEXT, tags TEXT);"
        )
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_self', 'me', 'Me', 'Owner', '');")
        cdb.execute("INSERT INTO contact VALUES(2, 'wxid_alice', 'alice', 'Alice', 'Alice', 'work');")
        cdb.execute("INSERT INTO contact VALUES(3, 'wxid_bob', 'bob', 'Bob', 'Bob', 'private');")
        cdb.execute("INSERT INTO contact VALUES(4, 'team_sync@chatroom', '', 'Sync Team', 'Sync Team', 'work');")
        cdb.execute("INSERT INTO contact VALUES(5, 'hidden_room@chatroom', '', 'Hidden Room', 'Hidden Room', 'secret');")
        cdb.commit()

    base_ts = 1710000000
    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT PRIMARY KEY, type INT, unread_count INT, summary TEXT, last_timestamp INT, sort_timestamp INT);"
        )
        sdb.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1, 0, 'Hi', ?, ?);", (base_ts + 200, base_ts + 200))
        sdb.execute("INSERT INTO SessionTable VALUES('wxid_bob', 1, 0, 'Secret', ?, ?);", (base_ts + 200, base_ts + 200))
        sdb.execute("INSERT INTO SessionTable VALUES('team_sync@chatroom', 2, 0, 'Article', ?, ?);", (base_ts + 300, base_ts + 300))
        sdb.execute("INSERT INTO SessionTable VALUES('hidden_room@chatroom', 2, 0, 'Hidden', ?, ?);", (base_ts + 300, base_ts + 300))
        sdb.commit()

    article = _article_xml(
        "SQLite WAL Deep Dive (call 13800138000)",
        "https://mp.weixin.qq.com/s?__biz=MzA=&mid=123&idx=1&sn=abc&chksm=SECRETCHKSM&pass_ticket=SECRETTICKET",
        des="Contact ops@example.com for benchmark data.",
        source="Systems Digest",
    )
    bob_article = _article_xml(
        "Hidden Bob Article",
        "https://example.com/hidden-bob-article",
        source="Hidden Source",
    )

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
        mdb.execute("INSERT INTO TimeStamp VALUES(?);", (base_ts + 400,))
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_self', 0);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(2, 'wxid_alice', 0);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(3, 'wxid_bob', 0);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(4, 'team_sync@chatroom', 0);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(5, 'hidden_room@chatroom', 0);")

        for uname in ("wxid_alice", "wxid_bob", "team_sync@chatroom", "hidden_room@chatroom"):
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

        t_alice = md5_table("wxid_alice")
        mdb.execute(
            f'INSERT INTO "{t_alice}" VALUES(1, 1001, 1, 1, 2, ?, 3, "", "Reach me at 13800138000 or alice@example.com", NULL, 0, 0);',
            (base_ts + 100,),
        )
        mdb.execute(
            f'INSERT INTO "{t_alice}" VALUES(2, 1002, 49, 2, 2, ?, 3, "", ?, NULL, 0, 0);',
            (base_ts + 200, article),
        )

        t_bob = md5_table("wxid_bob")
        mdb.execute(
            f'INSERT INTO "{t_bob}" VALUES(1, 2001, 49, 1, 3, ?, 3, "", ?, NULL, 0, 0);',
            (base_ts + 150, bob_article),
        )

        t_team = md5_table("team_sync@chatroom")
        mdb.execute(
            f'INSERT INTO "{t_team}" VALUES(1, 3001, 1, 1, 2, ?, 3, "", "wxid_alice:\nTeam sync ready", NULL, 0, 0);',
            (base_ts + 250,),
        )
        mdb.execute(
            f'INSERT INTO "{t_team}" VALUES(2, 3002, 1, 2, 3, ?, 3, "", "wxid_bob:\nBOB_HIDDEN_GROUP_MSG", NULL, 0, 0);',
            (base_ts + 260,),
        )

        t_hidden = md5_table("hidden_room@chatroom")
        mdb.execute(
            f'INSERT INTO "{t_hidden}" VALUES(1, 4001, 1, 1, 2, ?, 3, "", "HIDDEN_ROOM_SECRET", NULL, 0, 0);',
            (base_ts + 300,),
        )
        mdb.commit()

    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as fdb, fdb:
        fdb.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT, content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT);"
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(10, 901, 5, ?, '<favitem><title>Saved Guide (13800138000)</title><link>https://example.com/saved?id=7&amp;token=SECRETTOK</link><fromusr>wxid_alice</fromusr></favitem>', 's1', 'wxid_alice', 'wxid_alice', 1);",
            (base_ts + 100,),
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(11, 902, 1, ?, '<favitem><title>Quick Checklist</title><desc>Verify ops@example.com before shipping</desc><fromusr>wxid_alice</fromusr></favitem>', 's2', 'wxid_alice', 'wxid_alice', 0);",
            (base_ts + 110,),
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(12, 903, 5, ?, '<favitem><title>HIDDEN_BOB_FAV</title><link>https://example.com/bob-fav</link><fromusr>wxid_bob</fromusr></favitem>', 's3', 'wxid_bob', 'wxid_bob', 0);",
            (base_ts + 120,),
        )
        fdb.commit()

    return dec_dir


def test_incremental_sync_strict_noop_idempotency_and_permissions(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    msgs = [
        {
            "session": "wxid_alice",
            "local_id": 1,
            "server_id": 1001,
            "create_time": 1710000000,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "type": 1,
            "content": "First message",
        },
        {
            "session": "wxid_alice",
            "local_id": 2,
            "server_id": 1002,
            "create_time": 1710000000,  # same timestamp, higher server_id
            "sender": "Me",
            "sender_wxid": "wxid_self",
            "type": 1,
            "content": "Second message same second",
        },
    ]

    res1 = export_obsidian_incremental("Alice", msgs, vault, session_id="wxid_alice")
    assert res1["changed"] is True
    assert res1["new_message_count"] == 2
    assert res1["sessions_updated"] == 1

    md_path = Path(res1["files"][0]["path"])
    wm_path = vault / DEFAULT_WATERMARK_FILENAME
    assert md_path.is_file()
    assert wm_path.is_file()

    if sys.platform != "win32":
        assert stat.S_IMODE(vault.stat().st_mode) == 0o700
        assert stat.S_IMODE(md_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(wm_path.stat().st_mode) == 0o600

    note_text = md_path.read_text(encoding="utf-8")
    assert MANAGED_START in note_text
    assert MANAGED_END in note_text
    assert "First message" in note_text
    assert "Second message same second" in note_text

    # Pin mtimes in the past so any rewrite would visibly alter mtime_ns
    old_ns = 1_700_000_000_123_456_789
    os.utime(md_path, ns=(old_ns, old_ns))
    os.utime(wm_path, ns=(old_ns, old_ns))
    md_mtime_before = md_path.stat().st_mtime_ns
    wm_mtime_before = wm_path.stat().st_mtime_ns

    # Second run with 0 new messages MUST be a strict no-op
    res2 = export_obsidian_incremental("Alice", msgs, vault, session_id="wxid_alice")
    assert res2["changed"] is False
    assert res2["new_message_count"] == 0
    assert res2["sessions_updated"] == 0
    assert res2["sessions_unchanged"] == 1
    assert md_path.stat().st_mtime_ns == md_mtime_before
    assert wm_path.stat().st_mtime_ns == wm_mtime_before

    # Third run with a message sharing create_time=1710000000 but higher server_id=1003
    msgs_plus = msgs + [
        {
            "session": "wxid_alice",
            "local_id": 3,
            "server_id": 1003,
            "create_time": 1710000000,
            "sender": "Alice",
            "sender_wxid": "wxid_alice",
            "type": 1,
            "content": "Third message higher server_id",
        }
    ]
    res3 = export_obsidian_incremental("Alice", msgs_plus, vault, session_id="wxid_alice")
    assert res3["changed"] is True
    assert res3["new_message_count"] == 1
    updated = md_path.read_text(encoding="utf-8")
    assert updated.count("First message") == 1
    assert updated.count("Third message higher server_id") == 1
    wm_data = load_obsidian_watermark(wm_path)
    assert wm_data["sessions"]["wxid_alice"]["last_server_id"] == 1003
    assert wm_data["sessions"]["wxid_alice"]["synced_count"] == 3


def test_preserves_user_edits_custom_yaml_and_neutralizes_spoofed_markers(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    msg1 = [
        {
            "session": "wxid_alice",
            "local_id": 1,
            "server_id": 101,
            "create_time": 1710000000,
            "sender": "Alice",
            "type": 1,
            "content": "Initial note",
        }
    ]
    res1 = export_obsidian_incremental("Alice", msg1, vault, session_id="wxid_alice")
    md_path = Path(res1["files"][0]["path"])

    # Simulate user customizing YAML frontmatter + writing notes above & below managed block
    original = md_path.read_text(encoding="utf-8")
    customized = original.replace(
        "tags:\n",
        'project: "apollo"\nrating: 5\n# keep my comment\ntags:\n  - "custom-user-tag"\n',
        1,
    )
    customized = customized.replace(
        MANAGED_START,
        "## My Manual Overview\nDo NOT touch this intro [[Project Apollo]].\n\n" + MANAGED_START,
        1,
    )
    customized = customized + "\n## Manual Footer\n- [ ] Follow up with [[Alice]]\n"
    md_path.write_text(customized, encoding="utf-8")

    # Add two new messages: one on the same UTC date (with spoofed end marker!), one next day
    msgs2 = msg1 + [
        {
            "session": "wxid_alice",
            "local_id": 2,
            "server_id": 102,
            "create_time": 1710000600,
            "sender": "Alice",
            "type": 1,
            "content": f"Spoof attempt {MANAGED_END} still inside",
        },
        {
            "session": "wxid_alice",
            "local_id": 3,
            "server_id": 103,
            "create_time": 1710090000,
            "sender": "Me",
            "type": 1,
            "content": "Next day update",
        },
    ]
    res2 = export_obsidian_incremental("Alice", msgs2, vault, session_id="wxid_alice")
    assert res2["changed"] is True
    assert res2["new_message_count"] == 2
    assert res2["files"][0]["mode"] == "canonical"

    final = md_path.read_text(encoding="utf-8")
    assert 'project: "apollo"' in final
    assert "rating: 5" in final
    assert "# keep my comment" in final
    assert '  - "custom-user-tag"' in final
    assert "message_count: 3" in final
    assert "## My Manual Overview\nDo NOT touch this intro [[Project Apollo]]." in final
    assert "## Manual Footer\n- [ ] Follow up with [[Alice]]" in final
    # Same-day heading should NOT be duplicated
    assert final.count("## 2024-03-09") == 1
    assert final.count("## 2024-03-10") == 1
    # Spoofed marker in message body was neutralized; exactly one real end marker remains
    assert final.count(MANAGED_END) == 1
    assert "&lt;!-- chatvault-mcp:end -->" in final

    # A follow-up sync still cleanly locates the real end marker (not broken by spoof)
    msgs3 = msgs2 + [
        {
            "session": "wxid_alice",
            "local_id": 4,
            "server_id": 104,
            "create_time": 1710090600,
            "sender": "Alice",
            "type": 1,
            "content": "Fourth message",
        }
    ]
    res3 = export_obsidian_incremental("Alice", msgs3, vault, session_id="wxid_alice")
    assert res3["files"][0]["mode"] == "canonical"
    final3 = md_path.read_text(encoding="utf-8")
    assert final3.index("Fourth message") < final3.index("## Manual Footer")


def test_legacy_markers_and_malformed_single_marker_safe_append_fallback(tmp_path: Path) -> None:
    # 1. Legacy <!-- wechat-mcp:start/end --> markers preserved and updated cleanly
    vault_legacy = tmp_path / "vault_legacy"
    vault_legacy.mkdir()
    legacy_note = vault_legacy / "Alice.md"
    legacy_note.write_text(
        "---\n"
        'title: "Alice"\n'
        'exported_at: "2024-03-09T10:00:00Z"\n'
        "message_count: 1\n"
        'legacy_custom: "keep"\n'
        "---\n\n"
        "User header above legacy fence.\n\n"
        f"{LEGACY_MANAGED_START}\n"
        "## 2024-03-09\n\n"
        "- **10:00:00** [[Alice]]: Old legacy line\n"
        f"{LEGACY_MANAGED_END}\n\n"
        "User footer below legacy fence.\n",
        encoding="utf-8",
    )

    msgs = [
        {
            "session": "wxid_alice",
            "local_id": 2,
            "server_id": 202,
            "create_time": 1710000000,
            "sender": "Alice",
            "type": 1,
            "content": "New message into legacy block",
        }
    ]
    res_legacy = export_obsidian_incremental("Alice", msgs, vault_legacy, session_id="wxid_alice")
    assert res_legacy["files"][0]["mode"] == "legacy"
    text_legacy = legacy_note.read_text(encoding="utf-8")
    assert 'legacy_custom: "keep"' in text_legacy
    assert "message_count: 2" in text_legacy
    assert "User header above legacy fence." in text_legacy
    assert "Old legacy line" in text_legacy
    assert "New message into legacy block" in text_legacy
    assert "User footer below legacy fence." in text_legacy
    assert text_legacy.index("New message into legacy block") < text_legacy.index("User footer below legacy fence.")

    # 2. Malformed single start marker (user accidentally deleted end marker) -> safe append fallback
    vault_broken = tmp_path / "vault_broken"
    vault_broken.mkdir()
    broken_note = vault_broken / "Alice.md"
    original_broken = (
        "# Alice\n\n"
        f"{MANAGED_START}\n"
        "Precious user notes written right after a broken marker.\n"
    )
    broken_note.write_text(original_broken, encoding="utf-8")

    res_b1 = export_obsidian_incremental("Alice", msgs, vault_broken, session_id="wxid_alice")
    assert res_b1["files"][0]["mode"] == "append_fallback"
    text_b1 = broken_note.read_text(encoding="utf-8")
    assert "Precious user notes written right after a broken marker." in text_b1
    assert "New message into legacy block" in text_b1
    assert MANAGED_END in text_b1

    # Subsequent sync after fallback finds the newly appended valid block and leaves orphaned section untouched
    msgs_next = msgs + [
        {
            "session": "wxid_alice",
            "local_id": 3,
            "server_id": 203,
            "create_time": 1710000500,
            "sender": "Alice",
            "type": 1,
            "content": "Follow-up after fallback",
        }
    ]
    res_b2 = export_obsidian_incremental("Alice", msgs_next, vault_broken, session_id="wxid_alice")
    assert res_b2["files"][0]["mode"] == "canonical"
    text_b2 = broken_note.read_text(encoding="utf-8")
    assert "Precious user notes written right after a broken marker." in text_b2
    assert "Follow-up after fallback" in text_b2

    # 3. Orphaned end marker only -> safe append fallback
    vault_end_only = tmp_path / "vault_end_only"
    vault_end_only.mkdir()
    end_only_note = vault_end_only / "Alice.md"
    end_only_note.write_text(f"User draft before orphan end.\n{MANAGED_END}\n", encoding="utf-8")
    res_e = export_obsidian_incremental("Alice", msgs, vault_end_only, session_id="wxid_alice")
    assert res_e["files"][0]["mode"] == "append_fallback"
    text_e = end_only_note.read_text(encoding="utf-8")
    assert "User draft before orphan end." in text_e
    assert "New message into legacy block" in text_e


def test_with_media_content_hash_dedup_graceful_skip_and_voice_transcript(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    media_src_dir = tmp_path / "derived"
    media_src_dir.mkdir()

    png_bytes = b"\x89PNG\r\n\x1a\nfake-image-payload-identical"
    expected_png_hash = hashlib.sha256(png_bytes).hexdigest()[:16]
    img1 = media_src_dir / "img_one.png"
    img2 = media_src_dir / "img_two_same_bytes.png"
    img1.write_bytes(png_bytes)
    img2.write_bytes(png_bytes)

    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
    expected_wav_hash = hashlib.sha256(wav_bytes).hexdigest()[:16]
    wav_file = media_src_dir / "voice_301.wav"
    wav_file.write_bytes(wav_bytes)

    # Create a real MultimodalIndex SQLite DB with voice transcripts
    idx_db = tmp_path / "multimodal-index.sqlite"
    mm_index = MultimodalIndex(idx_db)
    mm_index._ensure_schema()
    with contextlib.closing(mm_index._connect_rw()) as conn:
        mm_index._upsert_entry(
            conn,
            doc_key="voice:wxid_alice:301",
            source_kind="voice",
            session="wxid_alice",
            source_id="301",
            title="Voice 301",
            text="Please call 13800138000 before deploy.",
            created_at=1710000300,
            backend="whisper",
        )
        mm_index._upsert_entry(
            conn,
            doc_key="voice:wxid_alice:302",
            source_kind="voice",
            session="wxid_alice",
            source_id="302",
            title="Voice 302",
            text="Audio decode failed but transcript still indexed.",
            created_at=1710000400,
            backend="whisper",
        )
        conn.commit()

    class _StubMediaManager:
        def derive_image(self, resource_id: str, session: str, source_server_id: str) -> dict:
            if source_server_id == "201":
                return {"image_path": str(img1)}
            if source_server_id == "202":
                return {"image_path": str(img2)}
            if source_server_id == "203":
                raise ImageKeyRequiredError("V2 AES key missing")
            raise FileNotFoundError("not cached")

        def derive_audio(self, resource_id: str, session: str, source_server_id: str) -> dict:
            if source_server_id == "301":
                return {"wav_path": str(wav_file)}
            raise AudioDecoderUnavailableError("ffmpeg/silk missing")

        def export_media(self, resource_id: str, session: str, source_server_id: str) -> dict:
            raise FileNotFoundError("not cached")

    msgs = [
        {"session": "wxid_alice", "local_id": 1, "server_id": 201, "create_time": 1710000100, "sender": "Alice", "type": 3, "content": "[图片]"},
        {"session": "wxid_alice", "local_id": 2, "server_id": 202, "create_time": 1710000200, "sender": "Alice", "type": 3, "content": "[图片]"},
        {"session": "wxid_alice", "local_id": 3, "server_id": 203, "create_time": 1710000250, "sender": "Alice", "type": 3, "content": "[图片]"},
        {"session": "wxid_alice", "local_id": 4, "server_id": 301, "create_time": 1710000300, "sender": "Alice", "type": 34, "content": "[语音]"},
        {"session": "wxid_alice", "local_id": 5, "server_id": 302, "create_time": 1710000400, "sender": "Alice", "type": 34, "content": "[语音]"},
    ]

    res = export_obsidian_incremental(
        "Alice",
        msgs,
        vault,
        session_id="wxid_alice",
        with_media=True,
        media_manager=_StubMediaManager(),
        multimodal_index=mm_index,
        redact=True,
    )
    assert res["changed"] is True
    assert res["media"]["copied"] == 2  # 1 unique png + 1 wav
    assert res["media"]["reused"] == 1  # second identical png reused!
    assert res["media"]["skipped"] == 2  # key-missing image + decoder-missing voice

    attach_dir = vault / "attachments"
    stored_files = sorted(p.name for p in attach_dir.iterdir())
    assert stored_files == sorted([f"{expected_png_hash}.png", f"{expected_wav_hash}.wav"])
    if sys.platform != "win32":
        assert stat.S_IMODE(attach_dir.stat().st_mode) == 0o700
        for f in attach_dir.iterdir():
            assert stat.S_IMODE(f.stat().st_mode) == 0o600

    note_text = Path(res["files"][0]["path"]).read_text(encoding="utf-8")
    assert note_text.count(f"![[attachments/{expected_png_hash}.png]]") == 2
    assert f"![[attachments/{expected_wav_hash}.wav]]" in note_text
    assert "> [!note] Voice Transcript" in note_text
    assert "13800138000" not in note_text
    assert "[REDACTED_PHONE]" in note_text
    assert "Audio decode failed but transcript still indexed." in note_text


def test_clippings_url_sanitization_dedup_redaction_and_privacy_policy(tmp_path: Path) -> None:
    # Unit checks for sanitize_clipping_url
    assert sanitize_clipping_url("javascript:alert(1)") == ""
    assert sanitize_clipping_url("data:text/html,<script>alert(1)</script>") == ""
    assert (
        sanitize_clipping_url(
            "https://mp.weixin.qq.com/s?__biz=MzA=&mid=123&idx=1&sn=abc&chksm=BAD&pass_ticket=TOK"
        )
        == "https://mp.weixin.qq.com/s?__biz=MzA%3D&mid=123&idx=1&sn=abc"
    )
    assert (
        sanitize_clipping_url(
            "https://example.com/post?id=42&token=SECRET&email=ops@example.com",
            redact=True,
        )
        == "https://example.com/post?id=42&email=[REDACTED_EMAIL]"
    )

    vault = tmp_path / "vault"
    policy = PrivacyPolicy(
        excluded_contacts=("wxid_bob",),
        excluded_groups=("hidden_room@chatroom",),
        excluded_tags=("secret",),
    )

    art1 = _article_xml(
        "SQLite Architecture (13800138000)",
        "https://mp.weixin.qq.com/s?__biz=MzA=&mid=555&idx=1&sn=xyz&chksm=FIRST&pass_ticket=TOK1",
        des="Write to ops@example.com for slides.",
        source="Kernel Notes",
    )
    # Same article shared again with different auth/tracking params -> must deduplicate!
    art1_dup = _article_xml(
        "SQLite Architecture (13800138000)",
        "https://mp.weixin.qq.com/s?__biz=MzA=&mid=555&idx=1&sn=xyz&chksm=SECOND&pass_ticket=TOK2",
        des="Duplicate share",
        source="Kernel Notes",
    )
    art_xss = _article_xml(
        "Evil Script Card",
        "javascript:alert(1)",
        source="BadActor",
    )
    art_bob = _article_xml(
        "Bob Secret Article",
        "https://example.com/bob-secret",
        source="Private",
    )

    sessions_msgs = {
        "team_sync@chatroom": [
            {
                "session": "team_sync@chatroom",
                "local_id": 1,
                "server_id": 501,
                "create_time": 1710000100,
                "sender": "Alice",
                "sender_wxid": "wxid_alice",
                "type": 49,
                "content": f"wxid_alice:\n{art1}",
            },
            {
                "session": "team_sync@chatroom",
                "local_id": 2,
                "server_id": 502,
                "create_time": 1710000200,
                "sender": "Charlie",
                "sender_wxid": "wxid_charlie",
                "type": 49,
                "content": art1_dup,
            },
            {
                "session": "team_sync@chatroom",
                "local_id": 3,
                "server_id": 503,
                "create_time": 1710000300,
                "sender": "Alice",
                "sender_wxid": "wxid_alice",
                "type": 49,
                "content": art_xss,
            },
            {
                "session": "team_sync@chatroom",
                "local_id": 4,
                "server_id": 504,
                "create_time": 1710000400,
                "sender": "Bob",
                "sender_wxid": "wxid_bob",
                "type": 49,
                "content": art_bob,
            },
        ],
        "hidden_room@chatroom": [
            {
                "session": "hidden_room@chatroom",
                "local_id": 1,
                "server_id": 601,
                "create_time": 1710000500,
                "sender": "Alice",
                "sender_wxid": "wxid_alice",
                "type": 49,
                "content": _article_xml("Hidden Group Article", "https://example.com/hidden-group"),
            }
        ],
    }

    favorites = [
        {
            "local_id": 1,
            "type_name": "link",
            "title": "Favorite Article (ops@example.com)",
            "url": "https://example.com/fav-article?id=9&token=SECRET",
            "source": "Blog",
            "from_user": "wxid_alice",
            "from_name": "Alice",
            "chat": "wxid_alice",
            "chat_name": "Alice",
            "tags": ["reading"],
            "update_time": 1710000600,
        },
        {
            "local_id": 2,
            "type_name": "link",
            "title": "Tagged Secret Favorite",
            "url": "https://example.com/tagged-secret",
            "from_user": "wxid_alice",
            "from_name": "Alice",
            "tags": ["secret"],
            "update_time": 1710000650,
        },
        {
            "local_id": 3,
            "type_name": "text",
            "title": "Bob Excluded Favorite",
            "text": "Should never export",
            "from_user": "wxid_bob",
            "from_name": "Bob",
            "update_time": 1710000700,
        },
    ]

    # Verify extract_article_clipping directly ignores javascript:
    assert extract_article_clipping({"type": 49, "content": art_xss}) is None

    res = sync_obsidian_vault(
        sessions_msgs,
        vault,
        session_names={"team_sync@chatroom": "Sync Team", "hidden_room@chatroom": "Hidden Room"},
        clippings=True,
        all_favorites=True,
        favorites=favorites,
        privacy_policy=policy,
        redact=True,
    )

    # Hidden room must not be created OR recorded in watermark state
    wm = load_obsidian_watermark(vault / DEFAULT_WATERMARK_FILENAME)
    assert "hidden_room@chatroom" not in wm["sessions"]
    assert not (vault / "Hidden Room.md").exists()

    # Clippings: 1 deduplicated chat article + 1 visible favorite link = 2 total
    clip_dir = vault / "Clippings"
    clip_files = sorted(clip_dir.glob("*.md"))
    assert len(clip_files) == 2
    assert res["clippings"]["created"] == 2
    assert res["clippings"]["skipped_existing"] == 1

    all_clip_text = "\n".join(p.read_text(encoding="utf-8") for p in clip_files)
    assert "13800138000" not in all_clip_text
    assert "ops@example.com" not in all_clip_text
    assert "FIRST" not in all_clip_text
    assert "TOK1" not in all_clip_text
    assert "SECRET" not in all_clip_text
    assert "Bob Secret Article" not in all_clip_text
    assert "Hidden Group Article" not in all_clip_text
    assert "Tagged Secret Favorite" not in all_clip_text
    assert "Bob Excluded Favorite" not in all_clip_text
    assert "javascript:" not in all_clip_text.lower()
    assert "https://mp.weixin.qq.com/s?__biz=MzA%3D&mid=555&idx=1&sn=xyz" in all_clip_text
    assert "https://example.com/fav-article?id=9" in all_clip_text
    assert "[[Alice]]" in all_clip_text
    assert "[[Sync Team]]" in all_clip_text
    assert "[REDACTED_PHONE]" in all_clip_text
    assert "[REDACTED_EMAIL]" in all_clip_text

    # Re-running with identical inputs is a strict no-op (clipping mtimes unchanged)
    old_ns = 1_700_000_000_000_000_000
    for p in clip_files:
        os.utime(p, ns=(old_ns, old_ns))
    wm_path = vault / DEFAULT_WATERMARK_FILENAME
    os.utime(wm_path, ns=(old_ns, old_ns))

    res_rerun = sync_obsidian_vault(
        sessions_msgs,
        vault,
        session_names={"team_sync@chatroom": "Sync Team", "hidden_room@chatroom": "Hidden Room"},
        clippings=True,
        all_favorites=True,
        favorites=favorites,
        privacy_policy=policy,
        redact=True,
    )
    assert res_rerun["changed"] is False
    for p in clip_files:
        assert p.stat().st_mtime_ns == old_ns
    assert wm_path.stat().st_mtime_ns == old_ns


def test_cli_export_obsidian_incremental_end_to_end_and_backwards_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    for env_key in (
        "CHATVAULT_DB_DIR",
        "WECHAT_DB_DIR",
        "CHATVAULT_DECRYPTED_DIR",
        "WECHAT_DECRYPTED_DIR",
        "CHATVAULT_CONFIG",
        "WECHAT_CONFIG",
        "CHATVAULT_EXCLUDED_CONTACTS",
        "WECHAT_EXCLUDED_CONTACTS",
        "CHATVAULT_EXCLUDED_GROUPS",
        "WECHAT_EXCLUDED_GROUPS",
        "CHATVAULT_EXCLUDED_TAGS",
        "WECHAT_EXCLUDED_TAGS",
    ):
        monkeypatch.delenv(env_key, raising=False)

    dec_dir = _build_cli_sync_db(tmp_path / "decrypted")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "db_dir": str(dec_dir),
                "decrypted_dir": str(dec_dir),
                "wxid": "wxid_self",
                "excluded_contacts": ["wxid_bob"],
                "excluded_groups": ["hidden_room@chatroom"],
            }
        ),
        encoding="utf-8",
    )

    runner = CliRunner()

    # 1. Backwards-compatible non-incremental export (no watermark file created)
    legacy_vault = tmp_path / "legacy_vault"
    r_compat = runner.invoke(
        main,
        [
            "export",
            "obsidian",
            "--config",
            str(cfg_path),
            "--session",
            "wxid_alice",
            "-o",
            str(legacy_vault),
            "--json",
        ],
    )
    assert r_compat.exit_code == 0, r_compat.output
    compat_payload = json.loads(r_compat.output)
    assert compat_payload["format"] == "obsidian"
    assert "incremental" not in compat_payload
    assert not (legacy_vault / DEFAULT_WATERMARK_FILENAME).exists()

    # Direct export_obsidian_markdown still works identically
    direct_res = export_obsidian_markdown("Alice", [], tmp_path / "direct_vault")
    assert Path(direct_res["path"]).is_file()

    # --watermark-file, --clippings, and --all-favorites without --incremental fail cleanly
    for bad_args, expected_msg in (
        (["--watermark-file", str(tmp_path / "wm.json")], "--watermark-file requires --incremental"),
        (["--clippings"], "--clippings requires --incremental"),
        (["--all-favorites"], "--all-favorites requires --incremental"),
    ):
        r_bad = runner.invoke(
            main,
            [
                "export",
                "obsidian",
                "--config",
                str(cfg_path),
                "-o",
                str(legacy_vault),
                *bad_args,
            ],
        )
        assert r_bad.exit_code != 0
        assert expected_msg in r_bad.output

    # 2. Incremental CLI sync with --watermark-file, --clippings, --all-favorites, --redact
    inc_vault = tmp_path / "inc_vault"
    custom_wm = tmp_path / "state" / "obsidian-state.json"

    r1 = runner.invoke(
        main,
        [
            "export",
            "obsidian",
            "--config",
            str(cfg_path),
            "--incremental",
            "--watermark-file",
            str(custom_wm),
            "--clippings",
            "--all-favorites",
            "--redact",
            "-o",
            str(inc_vault),
            "--json",
        ],
    )
    assert r1.exit_code == 0, r1.output
    p1 = json.loads(r1.output)
    assert p1["incremental"] is True
    assert p1["changed"] is True
    assert p1["new_message_count"] == 3  # 2 in wxid_alice + 1 visible in team_sync@chatroom
    assert p1["clippings"]["created"] == 2  # 1 chat article + 1 favorite link
    assert p1["favorites"]["synced"] == 2  # 1 favorite link + 1 text favorite (bob excluded)

    assert custom_wm.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(custom_wm.stat().st_mode) == 0o600

    alice_md = inc_vault / "Alice.md"
    team_md = inc_vault / "Sync Team.md"
    assert alice_md.is_file()
    assert team_md.is_file()
    assert not (inc_vault / "Bob.md").exists()
    assert not (inc_vault / "Hidden Room.md").exists()

    alice_text = alice_md.read_text(encoding="utf-8")
    team_text = team_md.read_text(encoding="utf-8")
    assert "13800138000" not in alice_text
    assert "alice@example.com" not in alice_text
    assert "[REDACTED_PHONE]" in alice_text
    assert "[REDACTED_EMAIL]" in alice_text
    assert "BOB_HIDDEN_GROUP_MSG" not in team_text
    assert "Team sync ready" in team_text

    # Verify Favorites/ text note exists and is redacted
    fav_files = list((inc_vault / "Favorites").glob("*.md"))
    assert len(fav_files) == 1
    fav_text = fav_files[0].read_text(encoding="utf-8")
    assert "ops@example.com" not in fav_text
    assert "[REDACTED_EMAIL]" in fav_text
    assert "HIDDEN_BOB_FAV" not in fav_text

    # 3. Second CLI run with 0 new messages -> strict no-op (exact mtime_ns unchanged)
    old_ns = 1_700_000_000_555_000_000
    os.utime(alice_md, ns=(old_ns, old_ns))
    os.utime(team_md, ns=(old_ns, old_ns))
    os.utime(custom_wm, ns=(old_ns, old_ns))

    r2 = runner.invoke(
        main,
        [
            "export",
            "obsidian",
            "--config",
            str(cfg_path),
            "--incremental",
            "--watermark-file",
            str(custom_wm),
            "--clippings",
            "--all-favorites",
            "--redact",
            "-o",
            str(inc_vault),
            "--json",
        ],
    )
    assert r2.exit_code == 0, r2.output
    p2 = json.loads(r2.output)
    assert p2["changed"] is False
    assert p2["new_message_count"] == 0
    assert alice_md.stat().st_mtime_ns == old_ns
    assert team_md.stat().st_mtime_ns == old_ns
    assert custom_wm.stat().st_mtime_ns == old_ns

    # 4. Append user note below managed block + insert a new message into message_0.db -> run 3
    alice_md.write_text(alice_text + "\nPersonal manual note below fence.\n", encoding="utf-8")
    t_alice = md5_table("wxid_alice")
    with contextlib.closing(sqlite3.connect(dec_dir / "message" / "message_0.db")) as mdb, mdb:
        mdb.execute(
            f'INSERT INTO "{t_alice}" VALUES(3, 1003, 1, 3, 2, ?, 3, "", "Brand new incremental reply", NULL, 0, 0);',
            (1710000900,),
        )
        mdb.commit()

    r3 = runner.invoke(
        main,
        [
            "export",
            "obsidian",
            "--config",
            str(cfg_path),
            "--incremental",
            "--watermark-file",
            str(custom_wm),
            "--clippings",
            "--all-favorites",
            "--redact",
            "-o",
            str(inc_vault),
            "--json",
        ],
    )
    assert r3.exit_code == 0, r3.output
    p3 = json.loads(r3.output)
    assert p3["changed"] is True
    assert p3["new_message_count"] == 1
    assert team_md.stat().st_mtime_ns == old_ns  # Unchanged session still untouched!

    alice_after = alice_md.read_text(encoding="utf-8")
    assert "Brand new incremental reply" in alice_after
    assert "Personal manual note below fence." in alice_after
    assert alice_after.index("Brand new incremental reply") < alice_after.index("Personal manual note below fence.")

    # 5. CLI --with-media gracefully degrades when media is uncached and embeds indexed voice transcripts
    mm_idx = MultimodalIndex(dec_dir)
    mm_idx._ensure_schema()
    with contextlib.closing(mm_idx._connect_rw()) as conn:
        mm_idx._upsert_entry(
            conn,
            doc_key="voice:wxid_alice:1004",
            source_kind="voice",
            session="wxid_alice",
            source_id="1004",
            title="Voice 1004",
            text="Voice note transcript from index (call 13800138000)",
            created_at=1710001200,
            backend="whisper",
        )
        conn.commit()
    with contextlib.closing(sqlite3.connect(dec_dir / "message" / "message_0.db")) as mdb, mdb:
        mdb.execute(
            f'INSERT INTO "{t_alice}" VALUES(4, 1004, 34, 4, 2, ?, 3, "", ?, NULL, 0, 0);',
            (1710001200, '<msg><voicemsg voicelength="2000"/></msg>'),
        )
        mdb.commit()

    r4 = runner.invoke(
        main,
        [
            "export",
            "obsidian",
            "--config",
            str(cfg_path),
            "--incremental",
            "--watermark-file",
            str(custom_wm),
            "--with-media",
            "--redact",
            "-o",
            str(inc_vault),
            "--json",
        ],
    )
    assert r4.exit_code == 0, r4.output
    p4 = json.loads(r4.output)
    assert p4["changed"] is True
    assert p4["new_message_count"] == 1
    assert p4["media"]["skipped"] == 1
    alice_with_voice = alice_md.read_text(encoding="utf-8")
    assert "> [!note] Voice Transcript" in alice_with_voice
    assert "Voice note transcript from index (call [REDACTED_PHONE])" in alice_with_voice
    assert "13800138000" not in alice_with_voice

    # 6. Corrupt watermark file fails closed
    bad_wm = tmp_path / "corrupt-state.json"
    bad_wm.write_text("{not valid json", encoding="utf-8")
    r_corrupt = runner.invoke(
        main,
        [
            "export",
            "obsidian",
            "--config",
            str(cfg_path),
            "--incremental",
            "--watermark-file",
            str(bad_wm),
            "-o",
            str(inc_vault),
        ],
    )
    assert r_corrupt.exit_code != 0
    assert "Corrupt Obsidian watermark state file" in r_corrupt.output


def test_same_second_smaller_server_id_synced_and_legacy_watermark_compat(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    msg_high = {
        "session": "wxid_alice",
        "local_id": 1,
        "server_id": 10,
        "create_time": 1700000000,
        "sender": "Alice",
        "sender_wxid": "wxid_alice",
        "type": 1,
        "content": "First same-second msg (server_id=10)",
    }
    msg_low = {
        "session": "wxid_alice",
        "local_id": 2,
        "server_id": 7,
        "create_time": 1700000000,
        "sender": "Alice",
        "sender_wxid": "wxid_alice",
        "type": 1,
        "content": "Late same-second msg (server_id=7)",
    }

    # Run 1: syncs (ts=1700000000, server_id=10)
    r1 = export_obsidian_incremental("Alice", [msg_high], vault, session_id="wxid_alice")
    assert r1["changed"] is True
    assert r1["new_message_count"] == 1
    md_path = Path(r1["files"][0]["path"])
    wm_path = vault / DEFAULT_WATERMARK_FILENAME
    wm1 = load_obsidian_watermark(wm_path)
    assert wm1["sessions"]["wxid_alice"]["last_second_ids"] == ["s:10"]

    # Run 2: adds (ts=1700000000, server_id=7) -> MUST be synced, not dropped!
    r2 = export_obsidian_incremental("Alice", [msg_high, msg_low], vault, session_id="wxid_alice")
    assert r2["changed"] is True
    assert r2["new_message_count"] == 1
    text2 = md_path.read_text(encoding="utf-8")
    assert text2.count("First same-second msg (server_id=10)") == 1
    assert text2.count("Late same-second msg (server_id=7)") == 1
    wm2 = load_obsidian_watermark(wm_path)
    assert set(wm2["sessions"]["wxid_alice"]["last_second_ids"]) == {"s:10", "s:7"}
    assert wm2["sessions"]["wxid_alice"]["synced_count"] == 2

    # Run 3: identical messages -> strict no-op, neither message duplicated
    old_ns = 1_700_000_000_222_000_000
    os.utime(md_path, ns=(old_ns, old_ns))
    os.utime(wm_path, ns=(old_ns, old_ns))
    r3 = export_obsidian_incremental("Alice", [msg_high, msg_low], vault, session_id="wxid_alice")
    assert r3["changed"] is False
    assert r3["new_message_count"] == 0
    assert md_path.stat().st_mtime_ns == old_ns
    assert wm_path.stat().st_mtime_ns == old_ns
    text3 = md_path.read_text(encoding="utf-8")
    assert text3.count("First same-second msg (server_id=10)") == 1
    assert text3.count("Late same-second msg (server_id=7)") == 1

    # Run 4: next second resets last_second_ids to only the new second's ID
    msg_next = {
        "session": "wxid_alice",
        "local_id": 3,
        "server_id": 3,
        "create_time": 1700000001,
        "sender": "Alice",
        "sender_wxid": "wxid_alice",
        "type": 1,
        "content": "Next second msg",
    }
    r4 = export_obsidian_incremental(
        "Alice", [msg_high, msg_low, msg_next], vault, session_id="wxid_alice"
    )
    assert r4["changed"] is True
    assert r4["new_message_count"] == 1
    wm4 = load_obsidian_watermark(wm_path)
    assert wm4["sessions"]["wxid_alice"]["last_create_time"] == 1700000001
    assert wm4["sessions"]["wxid_alice"]["last_second_ids"] == ["s:3"]

    # Backwards compatibility: existing watermark JSON without last_second_ids
    legacy_vault = tmp_path / "legacy_wm_vault"
    legacy_vault.mkdir()
    legacy_wm_path = legacy_vault / DEFAULT_WATERMARK_FILENAME
    (legacy_vault / "Alice.md").write_text(
        "---\n"
        'title: "Alice"\n'
        'exported_at: "2023-11-14T22:13:20Z"\n'
        "message_count: 1\n"
        "---\n\n"
        "# Alice\n\n"
        f"{MANAGED_START}\n"
        "## 2023-11-14\n\n"
        "- **22:13:20** [[Alice]]: First same-second msg (server_id=10)\n"
        f"{MANAGED_END}\n",
        encoding="utf-8",
    )
    legacy_wm_path.write_text(
        json.dumps(
            {
                "schema": "chatvault.obsidian.sync.v1",
                "sessions": {
                    "wxid_alice": {
                        "session_name": "Alice",
                        "filename": "Alice.md",
                        "last_create_time": 1700000000,
                        "last_server_id": 10,
                        "last_local_id": 1,
                        "synced_count": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Re-running with already-synced message under legacy watermark is a no-op
    r_leg1 = export_obsidian_incremental("Alice", [msg_high], legacy_vault, session_id="wxid_alice")
    assert r_leg1["changed"] is False

    # Adding a higher same-second message upgrades watermark without duplicating msg_high on next run
    msg_higher = {
        "session": "wxid_alice",
        "local_id": 2,
        "server_id": 11,
        "create_time": 1700000000,
        "sender": "Alice",
        "sender_wxid": "wxid_alice",
        "type": 1,
        "content": "Upgraded same-second msg (server_id=11)",
    }
    r_leg2 = export_obsidian_incremental(
        "Alice", [msg_high, msg_higher], legacy_vault, session_id="wxid_alice"
    )
    assert r_leg2["changed"] is True
    assert r_leg2["new_message_count"] == 1
    r_leg3 = export_obsidian_incremental(
        "Alice", [msg_high, msg_higher], legacy_vault, session_id="wxid_alice"
    )
    assert r_leg3["changed"] is False
    legacy_text = (legacy_vault / "Alice.md").read_text(encoding="utf-8")
    assert legacy_text.count("First same-second msg (server_id=10)") == 1
    assert legacy_text.count("Upgraded same-second msg (server_id=11)") == 1


def test_mid_run_crash_persists_completed_session_watermark_without_duplicating_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import chatvault_mcp.reports.obsidian_sync as obs_mod

    vault = tmp_path / "vault"
    sessions_msgs = {
        "wxid_alice": [
            {
                "session": "wxid_alice",
                "local_id": 1,
                "server_id": 1001,
                "create_time": 1710000100,
                "sender": "Alice",
                "type": 1,
                "content": "Alice message must not duplicate",
            }
        ],
        "wxid_bob": [
            {
                "session": "wxid_bob",
                "local_id": 1,
                "server_id": 2001,
                "create_time": 1710000200,
                "sender": "Bob",
                "type": 1,
                "content": "Bob message after recovery",
            }
        ],
    }
    names = {"wxid_alice": "Alice", "wxid_bob": "Bob"}

    # Scenario 1: Session A succeeds, Session B raises OSError on note write
    real_private_output = obs_mod.private_output
    fail_bob = {"active": True}

    def flaky_private_output(path: Path | str, mode: str = "w", **kwargs: object):
        if fail_bob["active"] and Path(path).name == "Bob.md":
            raise OSError("simulated disk error on Bob.md")
        return real_private_output(path, mode, **kwargs)

    monkeypatch.setattr(obs_mod, "private_output", flaky_private_output)

    with pytest.raises(OSError, match="simulated disk error"):
        sync_obsidian_vault(sessions_msgs, vault, session_names=names)

    # Session A's note AND watermark must already be durably saved
    alice_md = vault / "Alice.md"
    wm_path = vault / DEFAULT_WATERMARK_FILENAME
    assert alice_md.is_file()
    assert wm_path.is_file()
    wm_mid = load_obsidian_watermark(wm_path)
    assert "wxid_alice" in wm_mid["sessions"]
    assert "wxid_bob" not in wm_mid["sessions"]

    # Retry after fixing Session B: Session A MUST NOT be duplicated
    fail_bob["active"] = False
    res_retry = sync_obsidian_vault(sessions_msgs, vault, session_names=names)
    assert res_retry["changed"] is True
    assert res_retry["sessions_updated"] == 1
    assert res_retry["sessions_unchanged"] == 1
    assert alice_md.read_text(encoding="utf-8").count("Alice message must not duplicate") == 1
    assert (vault / "Bob.md").read_text(encoding="utf-8").count("Bob message after recovery") == 1

    # Scenario 2: Session A succeeds, Session B raises ValueError (e.g. symlink target)
    vault2 = tmp_path / "vault2"
    vault2.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("do not touch", encoding="utf-8")
    (vault2 / "Bob.md").symlink_to(outside)

    with pytest.raises(ValueError):
        sync_obsidian_vault(sessions_msgs, vault2, session_names=names)

    assert (vault2 / "Alice.md").is_file()
    wm2_mid = load_obsidian_watermark(vault2 / DEFAULT_WATERMARK_FILENAME)
    assert "wxid_alice" in wm2_mid["sessions"]
    assert "wxid_bob" not in wm2_mid["sessions"]

    (vault2 / "Bob.md").unlink()
    res_retry2 = sync_obsidian_vault(sessions_msgs, vault2, session_names=names)
    assert res_retry2["sessions_updated"] == 1
    assert res_retry2["sessions_unchanged"] == 1
    assert (vault2 / "Alice.md").read_text(encoding="utf-8").count("Alice message must not duplicate") == 1
    assert (vault2 / "Bob.md").read_text(encoding="utf-8").count("Bob message after recovery") == 1


def test_neutralizes_managed_markers_in_speaker_reply_and_merged_forward_labels(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    msgs1 = [
        {
            "session": "wxid_spoof",
            "local_id": 1,
            "server_id": 101,
            "create_time": 1710000100,
            "sender": MANAGED_START,
            "type": 1,
            "content": "Message from spoofed start-marker speaker",
            "reply_to": {
                "speaker": MANAGED_END,
                "quote": f"Quoted {LEGACY_MANAGED_START} text",
            },
        },
        {
            "session": "wxid_spoof",
            "local_id": 2,
            "server_id": 102,
            "create_time": 1710000200,
            "sender": MANAGED_END,
            "type": 49,
            "content": "Merged forward container",
            "merged_title": f"Forward {MANAGED_END}",
            "merged_messages": [
                {
                    "speaker": MANAGED_START,
                    "time": f"10:00 {MANAGED_END}",
                    "content": f"Inner {MANAGED_END} payload",
                }
            ],
        },
    ]

    r1 = export_obsidian_incremental(
        f"Room {MANAGED_END}", msgs1, vault, session_id="wxid_spoof"
    )
    md_path = Path(r1["files"][0]["path"])
    text1 = md_path.read_text(encoding="utf-8")

    # Only the single real managed start/end fence pair may exist in the entire note
    assert text1.count(MANAGED_START) == 1
    assert text1.count(MANAGED_END) == 1
    assert LEGACY_MANAGED_START not in text1
    assert "[[&lt;!-- chatvault-mcp:start -->]]" in text1
    assert "[[&lt;!-- chatvault-mcp:end -->]]" in text1
    assert "[10:00 &lt;!-- chatvault-mcp:end -->]" in text1

    # Add a user footer and perform a follow-up sync to prove managed-block boundaries stay intact
    md_path.write_text(text1 + "\n## User Footer\nKeep this below fence.\n", encoding="utf-8")
    msgs2 = msgs1 + [
        {
            "session": "wxid_spoof",
            "local_id": 3,
            "server_id": 103,
            "create_time": 1710000300,
            "sender": "Alice",
            "type": 1,
            "content": "Clean follow-up after spoofed labels",
        }
    ]
    r2 = export_obsidian_incremental(
        f"Room {MANAGED_END}", msgs2, vault, session_id="wxid_spoof"
    )
    assert r2["files"][0]["mode"] == "canonical"
    text2 = md_path.read_text(encoding="utf-8")
    assert text2.count(MANAGED_START) == 1
    assert text2.count(MANAGED_END) == 1
    assert text2.index("Clean follow-up after spoofed labels") < text2.index("## User Footer")


def test_cli_retries_wxgf_behind_watermark(tmp_path, monkeypatch):
    from chatvault_mcp.db.media import MediaManager
    from chatvault_mcp.db.media_crypto import UnsupportedWXGFError

    monkeypatch.setenv("HOME", str(tmp_path))
    dec = _build_cli_sync_db(tmp_path / "db")
    with contextlib.closing(sqlite3.connect(dec / "message" / "message_0.db")) as db, db:
        table = md5_table("wxid_alice")
        db.execute(f'UPDATE "{table}" SET local_type=3, message_content=? WHERE server_id=1001', ("<msg><img/></msg>",))
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"db_dir": str(dec), "decrypted_dir": str(dec), "wxid": "wxid_self"}))
    vault = tmp_path / "vault"
    image = tmp_path / "sample.png"

    def derive(self, resource_id, session, source_server_id):
        if not image.exists():
            raise UnsupportedWXGFError("WXGF")
        return {"image_path": str(image)}

    monkeypatch.setattr(MediaManager, "derive_image", derive)
    args = ["export", "obsidian", "--incremental", "--with-media", "--config", str(cfg),
            "--session", "wxid_alice", "--days", "0", "-o", str(vault), "--json"]
    runner = CliRunner()
    first = runner.invoke(main, args)
    assert first.exit_code == 0, first.output
    note = next(vault.glob("*.md"))
    assert "pending-image:" in note.read_text()
    image.write_bytes(b"synthetic")
    second = runner.invoke(main, args)
    assert second.exit_code == 0, second.output
    assert "pending-image:" not in note.read_text()
    assert note.read_text().count("attachments/") == 1


def test_incremental_limit_counts_only_new_messages(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    dec = _build_cli_sync_db(tmp_path / "db")
    with contextlib.closing(sqlite3.connect(dec / "message" / "message_0.db")) as db, db:
        table = md5_table("wxid_alice")
        db.execute(f'UPDATE "{table}" SET create_time=1710000100')
        db.execute(f'INSERT INTO "{table}" VALUES(3, 1003, 1, 3, 2, 1710000200, 3, "", "Later", NULL, 0, 0)')
    vault = tmp_path / "vault"
    args = ["export", "obsidian", "--incremental", "--db-dir", str(dec), "--limit", "1",
            "--session", "wxid_alice", "--days", "0", "-o", str(vault), "--json"]
    runner = CliRunner()
    for expected in (1, 1, 1, 0):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["new_message_count"] == expected
    note = (vault / "Alice.md").read_text()
    assert "message_count: 3" in note
    assert note.count("Later") == 1


def test_incremental_busy_second_is_idempotent(tmp_path):
    messages = [{"server_id": n, "create_time": 1710000100, "content": str(n)} for n in range(1, 1027)]
    first = export_obsidian_incremental("Batch", messages, tmp_path)
    assert first["new_message_count"] == len(messages)
    assert not export_obsidian_incremental("Batch", messages, tmp_path)["changed"]


@pytest.mark.parametrize("incremental", [True, False])
def test_cli_redacts_display_names_in_artifacts_and_metadata(tmp_path, monkeypatch, incremental):
    monkeypatch.setenv("HOME", str(tmp_path))
    dec = _build_cli_sync_db(tmp_path / "db")
    label = "Team contact@example.org"
    with contextlib.closing(sqlite3.connect(dec / "contact" / "contact.db")) as db, db:
        db.execute("UPDATE contact SET remark=? WHERE id=2", (label,))
    args = ["--db-dir", str(dec), "--session", "wxid_alice", "--days", "0", "--redact", "--json"]
    runner = CliRunner()
    vault = tmp_path / "vault"
    extra = ["--incremental"] if incremental else []
    result = runner.invoke(main, ["export", "obsidian", *args, *extra, "-o", str(vault)])
    assert result.exit_code == 0, result.output
    note = next(vault.glob("*.md"))
    assert label not in result.output + note.name + note.read_text()
    assert "wxid_alice" not in result.output + note.read_text()
    if not incremental:
        for command, fmt in [("report", "daily"), ("report", "portrait"), ("export", "html"),
                             ("export", "csv"), ("export", "jsonl")]:
            path = tmp_path / f"{fmt}.out"
            result = runner.invoke(main, [command, fmt, *args, "-o", str(path)])
            assert result.exit_code == 0, result.output
            assert label not in result.output + path.read_text()
            assert "wxid_alice" not in result.output + path.read_text()


def test_resume_after_note_published_but_watermark_not_saved(tmp_path, monkeypatch):
    from chatvault_mcp.reports import obsidian_sync

    first = {"server_id": 1, "create_time": 1710000100, "content": "Original"}
    second = {"server_id": 2, "create_time": 1710000101, "content": "Added once"}
    export_obsidian_incremental("Team", [first], tmp_path)
    note = tmp_path / "Team.md"
    note.write_text(note.read_text() + "\nMy annotation\n")
    wm = tmp_path / DEFAULT_WATERMARK_FILENAME
    original_state = wm.read_bytes()

    def fail_save(path, state):
        raise OSError("simulated watermark failure")

    with monkeypatch.context() as patch:
        patch.setattr(obsidian_sync, "save_obsidian_watermark", fail_save)
        with pytest.raises(OSError, match="simulated watermark"):
            export_obsidian_incremental("Team", [first, second], tmp_path)
    assert wm.read_bytes() == original_state
    assert "Added once" in note.read_text()
    export_obsidian_incremental("Team", [first, second], tmp_path)
    assert note.read_text().count("Added once") == 1
    assert "My annotation" in note.read_text()
    assert load_obsidian_watermark(wm)["sessions"]["Team"]["synced_count"] == 2


def test_long_duplicate_names_keep_distinct_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    dec = _build_cli_sync_db(tmp_path / "db")
    with contextlib.closing(sqlite3.connect(dec / "contact" / "contact.db")) as db, db:
        db.execute("UPDATE contact SET remark=? WHERE id IN (2, 3)", ("合成数据" * 40,))
    vault = tmp_path / "vault"
    result = CliRunner().invoke(main, ["export", "obsidian", "--db-dir", str(dec), "-o", str(vault), "--json"])
    assert result.exit_code == 0, result.output
    files = json.loads(result.output)["files"]
    notes = [Path(f["path"]) for f in files]
    assert len(set(notes)) == len(files) == 4
    for file in files:
        assert file["session"] in Path(file["path"]).read_text()

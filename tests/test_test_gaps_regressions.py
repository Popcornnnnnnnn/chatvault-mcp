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

"""High-value regression tests closing mutation-testing and synthetic-schema gaps.

Covers:
1. Realistic WeChat 4.x synthetic schema quirks (duplicate local_id across shards,
   permuted Name2Id rowids, per-shard schema drift, non-empty packed_info_data
   diverging from XML md5, raw zstd magic without WCDB_CT, NULL/zero boundaries,
   64-bit server_ids, @im.chatroom, unresolved group members, contact tags).
2. All surviving mutants in db/reader.py (R1, R2, R4, R8, R9, R11).
3. All surviving mutants in crypto/sync.py (S1, S3, S4, S7, S8, S10, S11).
4. All surviving mutants in privacy.py and privacy_scope.py (P1, P2, P3, P5, P7, P8, P9, P10).
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import struct
from typing import Any, Dict, List, Tuple

import pytest

from chatvault_mcp.crypto.decrypt import PAGE_SZ, RESERVE_SZ, SALT_SZ, encrypt_database
from chatvault_mcp.crypto.sync import (
    DatabaseCatalog,
    DatabaseCategory,
    SyncResult,
    SyncStatus,
    SyncSummary,
    _try_incremental_wal_sync,
    _wal_checksum_bytes,
    _write_syncstate,
    parse_committed_wal_frames,
    sync_one_database,
    write_sync_status_file,
)
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.privacy import PrivacyPolicy, redact_text
from chatvault_mcp.privacy_scope import (
    SessionMetaIndex,
    _merge_meta_entry,
    is_favorite_visible,
    is_recall_visible,
)
from tests.fixtures.crypto_generator import create_sqlite_db_with_reserve
from tests.fixtures.wechat_generator import (
    TYPE_TEXT,
    TYPE_VIDEO,
    SyntheticWeChatFixture,
)


# ---------------------------------------------------------------------------
# Helpers for synthetic WAL construction
# ---------------------------------------------------------------------------

def _build_wal_bytes(
    frames: List[Tuple[int, int, bytes, Tuple[int, int] | None]],
    *,
    page_size: int = PAGE_SZ,
    salt: Tuple[int, int] = (0x11223344, 0x55667788),
    little_endian: bool = True,
) -> bytes:
    """Construct a valid SQLite WAL binary with optional per-frame salt override."""
    magic = 0x377F0682 if little_endian else 0x377F0683
    hdr_prefix = struct.pack(">IIIIII", magic, 3007000, page_size, 0, salt[0], salt[1])
    s0, s1 = _wal_checksum_bytes(hdr_prefix, little_endian)
    out = bytearray(hdr_prefix + struct.pack(">II", s0, s1))

    for pgno, db_size, page_data, frame_salt in frames:
        assert len(page_data) == page_size
        fs0, fs1 = frame_salt if frame_salt is not None else salt
        frame_head = struct.pack(">IIII", pgno, db_size, fs0, fs1)
        s0, s1 = _wal_checksum_bytes(frame_head[:8], little_endian, s0, s1)
        s0, s1 = _wal_checksum_bytes(page_data, little_endian, s0, s1)
        out.extend(frame_head)
        out.extend(struct.pack(">II", s0, s1))
        out.extend(page_data)
    return bytes(out)


# ---------------------------------------------------------------------------
# 1. Realistic Synthetic Schema Quirks (wechat_generator.build_realistic_dataset)
# ---------------------------------------------------------------------------


def test_realistic_dataset_schema_drift_duplicate_local_id_and_swapped_name2id(
    realistic_synthetic_wechat: Tuple[Path, Dict[str, Any]],
) -> None:
    root, meta = realistic_synthetic_wechat
    with HistoryReader(root) as reader:
        # All 6 messages across 3 shards align despite omitted columns in shard 1
        # and reversed column order in shard 2.
        res = reader.get_messages("wxid_real_alice", limit=20, order="asc")
        assert res["total"] == 6
        assert res["count"] == 6

        # Duplicate local_id=1 exists in shard 0, shard 1, and shard 2,
        # and per-shard Name2Id rowid 1 maps to different users per shard!
        by_shard_local1 = {
            m["shard"]: m for m in res["messages"] if m["local_id"] == 1
        }
        assert set(by_shard_local1) == {"main", "shard_1", "shard_2"}
        assert by_shard_local1["main"]["sender_wxid"] == "wxid_real_alice"
        assert by_shard_local1["shard_1"]["sender_wxid"] == "wxid_real_bob"
        assert by_shard_local1["shard_2"]["sender_wxid"] == "wxid_real_me"

        # 64-bit server_id > 2^53 preserved exactly
        assert by_shard_local1["main"]["server_id"] == 9007199254740995

        # Raw zstd magic with WCDB_CT=0 still decompresses cleanly
        contents = [m["content"] for m in res["messages"]]
        assert "Zstd payload without WCDB_CT flag set" in contents
        assert "Shard 1 legacy zlib message with CaseSensitiveToken" in contents
        # NULL content decodes to empty string without crashing
        null_msg = next(m for m in res["messages"] if m["local_id"] == 3 and m["shard"] == "main")
        assert null_msg["content"] == ""
        assert null_msg["create_time"] == 0
        assert null_msg["server_id"] == 0

        # Group members reports unresolved_count accurately alongside resolved members
        grp = reader.get_group_members("real_group@chatroom")
        assert grp["total"] == 4
        assert grp["unresolved_count"] == 1

        # packed_info_data BLOB in shard 0 is non-empty and diverges from XML <img md5="...">
        tname = md5_table("real_group@chatroom")
        with contextlib.closing(sqlite3.connect(root / "message" / "message_0.db")) as db:
            packed = db.execute(
                f'SELECT packed_info_data, message_content FROM "{tname}" WHERE local_id = 4'
            ).fetchone()
        assert packed is not None
        assert packed[0] is not None and len(packed[0]) > 0
        assert meta["packed_img_md5"].encode("utf-8") in packed[0]
        assert meta["xml_img_md5"] in packed[1]
        assert meta["packed_img_md5"] != meta["xml_img_md5"]


def test_realistic_dataset_privacy_tags_and_nfkc_exclusions(
    realistic_synthetic_wechat: Tuple[Path, Dict[str, Any]],
) -> None:
    root, _ = realistic_synthetic_wechat
    with HistoryReader(root) as reader:
        # Tag-based exclusion loaded from contact.tags hides wxid_real_bob
        policy = PrivacyPolicy(excluded_tags=("private_tag",))
        meta_idx = SessionMetaIndex.build(reader, policy=policy)
        assert "private_tag" in meta_idx.meta_map["wxid_real_bob"]["tags"]
        assert policy.is_excluded("wxid_real_bob", tags=meta_idx.meta_map["wxid_real_bob"]["tags"])

        # Full-width NFKC remark ("Ａｌｉｃｅ Team") matches ASCII exclusion ("alice team")
        nfkc_policy = PrivacyPolicy(excluded_contacts=("alice team",))
        assert nfkc_policy.is_excluded(
            "wxid_real_alice",
            remark=meta_idx.meta_map["wxid_real_alice"]["remark"],
        )


# ---------------------------------------------------------------------------
# 2. db/reader.py Surviving Mutants (R1, R2, R4, R8, R9, R11)
# ---------------------------------------------------------------------------


def test_reader_r1_list_chats_query_pagination_exact_offset(tmp_path: Path) -> None:
    """Kill R1: list_chats(query=..., offset=N) must skip exactly N matching rows."""
    fix = SyntheticWeChatFixture(tmp_path, base_time=1750000000)
    fix.build_contact_db(
        [
            {"username": "wxid_proj_a", "nick_name": "Project Alpha"},
            {"username": "wxid_proj_b", "nick_name": "Project Beta"},
            {"username": "wxid_proj_c", "nick_name": "Project Gamma"},
        ]
    )
    fix.build_session_db(
        [
            {"username": "wxid_proj_a", "summary": "s1", "last_timestamp": 1750000300},
            {"username": "wxid_proj_b", "summary": "s2", "last_timestamp": 1750000200},
            {"username": "wxid_proj_c", "summary": "s3", "last_timestamp": 1750000100},
        ]
    )
    fix.build_shards({}, num_shards=1)

    with HistoryReader(tmp_path) as reader:
        page0 = reader.list_chats(query="project", limit=1, offset=0)
        page1 = reader.list_chats(query="project", limit=1, offset=1)
        page2 = reader.list_chats(query="project", limit=1, offset=2)
        assert [c["username"] for c in page0] == ["wxid_proj_a"]
        assert [c["username"] for c in page1] == ["wxid_proj_b"]
        assert [c["username"] for c in page2] == ["wxid_proj_c"]


def test_reader_r2_list_chats_since_time_is_inclusive(tmp_path: Path) -> None:
    """Kill R2: list_chats(since_time=T) must include sessions with last_timestamp == T."""
    fix = SyntheticWeChatFixture(tmp_path, base_time=1750000000)
    fix.build_contact_db(
        [
            {"username": "wxid_t1", "nick_name": "Exact Boundary"},
            {"username": "wxid_t0", "nick_name": "Before Boundary"},
        ]
    )
    fix.build_session_db(
        [
            {"username": "wxid_t1", "last_timestamp": 1750000500},
            {"username": "wxid_t0", "last_timestamp": 1750000499},
        ]
    )
    fix.build_shards({}, num_shards=1)

    with HistoryReader(tmp_path) as reader:
        chats = reader.list_chats(since_time=1750000500)
        assert [c["username"] for c in chats] == ["wxid_t1"]


def test_reader_r4_get_messages_numeric_unmapped_sender_filter(tmp_path: Path) -> None:
    """Kill R4: filtering get_messages by a numeric unmapped real_sender_id must fall back from Name2Id pushdown."""
    fix = SyntheticWeChatFixture(tmp_path, base_time=1750000000)
    fix.build_contact_db([{"username": "wxid_alice", "nick_name": "Alice"}])
    fix.build_session_db([{"username": "wxid_alice", "last_timestamp": 1750000000}])
    fix.build_shards(
        {
            0: [
                {
                    "local_id": 1,
                    "server_id": 1001,
                    "chat": "wxid_alice",
                    "sender": "wxid_alice",
                    "real_sender_id": 77777,
                    "type": TYPE_TEXT,
                    "content": "from unmapped numeric sender",
                    "create_time": 1750000010,
                },
                {
                    "local_id": 2,
                    "server_id": 1002,
                    "chat": "wxid_alice",
                    "sender": "wxid_alice",
                    "type": TYPE_TEXT,
                    "content": "from mapped sender",
                    "create_time": 1750000020,
                },
            ]
        },
        num_shards=1,
    )

    with HistoryReader(tmp_path) as reader:
        res = reader.get_messages("wxid_alice", sender="77777")
        assert res["total"] == 1
        assert [m["content"] for m in res["messages"]] == ["from unmapped numeric sender"]


def test_reader_r8_get_context_around_time_equidistant_prefers_earlier(tmp_path: Path) -> None:
    """Kill R8: get_context(around_time=T) must prefer the <= T message when two messages are equidistant."""
    fix = SyntheticWeChatFixture(tmp_path, base_time=1750000000)
    fix.build_contact_db([{"username": "wxid_alice", "nick_name": "Alice"}])
    fix.build_session_db([{"username": "wxid_alice", "last_timestamp": 1750000020}])
    fix.build_shards(
        {
            0: [
                {
                    "local_id": 1,
                    "server_id": 2001,
                    "chat": "wxid_alice",
                    "sender": "wxid_alice",
                    "type": TYPE_TEXT,
                    "content": "earlier by 10s",
                    "create_time": 1750000000,
                },
                {
                    "local_id": 2,
                    "server_id": 2002,
                    "chat": "wxid_alice",
                    "sender": "wxid_alice",
                    "type": TYPE_TEXT,
                    "content": "later by 10s",
                    "create_time": 1750000020,
                },
            ]
        },
        num_shards=1,
    )

    with HistoryReader(tmp_path) as reader:
        ctx = reader.get_context("wxid_alice", around_time=1750000010, before=0, after=0)
        assert ctx["found"] is True
        assert ctx["anchor_server_id"] == 2001


def test_reader_r9_list_contacts_escapes_sql_like_underscore(tmp_path: Path) -> None:
    """Kill R9: list_contacts(query='a_b') must match literal '_' and not arbitrary single chars."""
    fix = SyntheticWeChatFixture(tmp_path, base_time=1750000000)
    fix.build_contact_db(
        [
            {"username": "wxid_u1", "nick_name": "alpha_beta", "alias": "", "remark": ""},
            {"username": "wxid_u2", "nick_name": "alphaXbeta", "alias": "", "remark": ""},
            {"username": "wxid_u3", "nick_name": "100%real", "alias": "", "remark": ""},
            {"username": "wxid_u4", "nick_name": "1000real", "alias": "", "remark": ""},
        ]
    )
    fix.build_session_db([])
    fix.build_shards({}, num_shards=1)

    with HistoryReader(tmp_path) as reader:
        under_hits = reader.list_contacts(query="alpha_beta")
        assert [c["username"] for c in under_hits] == ["wxid_u1"]
        pct_hits = reader.list_contacts(query="100%real")
        assert [c["username"] for c in pct_hits] == ["wxid_u3"]


def test_reader_r11_iter_media_messages_includes_video_type_43(tmp_path: Path) -> None:
    """Kill R11: iter_media_messages must return video messages (local_type 43)."""
    fix = SyntheticWeChatFixture(tmp_path, base_time=1750000000)
    fix.build_contact_db([{"username": "wxid_vid", "nick_name": "Video Peer"}])
    fix.build_session_db([{"username": "wxid_vid", "last_timestamp": 1750000050}])
    fix.build_shards(
        {
            0: [
                {
                    "local_id": 1,
                    "server_id": 3001,
                    "chat": "wxid_vid",
                    "sender": "wxid_vid",
                    "type": TYPE_VIDEO,
                    "content": '<msg><videomsg length="4096" playlength="5" md5="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" /></msg>',
                    "create_time": 1750000050,
                },
            ]
        },
        num_shards=1,
    )

    with HistoryReader(tmp_path) as reader:
        items = reader.iter_media_messages(session="wxid_vid", limit=10)
        assert len(items) == 1
        assert items[0]["type"] == TYPE_VIDEO
        assert items[0]["server_id"] == 3001


# ---------------------------------------------------------------------------
# 3. crypto/sync.py Surviving Mutants (S1, S3, S4, S7, S8, S10, S11)
# ---------------------------------------------------------------------------


def test_sync_s1_catalog_classifies_biz_message_by_default_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill S1: biz_message shards are core by default and media only when explicitly disabled."""
    db_dir = tmp_path / "db_storage"
    msg_dir = db_dir / "message"
    msg_dir.mkdir(parents=True)
    for name in ("message_0.db", "media_0.db", "biz_message_0.db", "message_fts.db"):
        (msg_dir / name).write_bytes(b"SQLite format 3\x00" + b"\x00" * (PAGE_SZ - 16))

    entries = DatabaseCatalog(db_dir).scan()
    assert entries["message/message_0.db"].category == DatabaseCategory.CORE_MESSAGE
    assert entries["message/media_0.db"].category == DatabaseCategory.MEDIA
    assert entries["message/biz_message_0.db"].category == DatabaseCategory.CORE_MESSAGE
    assert entries["message/message_fts.db"].category == DatabaseCategory.AUXILIARY

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "0")
    disabled = DatabaseCatalog(db_dir).scan()
    assert disabled["message/biz_message_0.db"].category == DatabaseCategory.MEDIA

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "1")
    enabled = DatabaseCatalog(db_dir).scan()
    assert enabled["message/biz_message_0.db"].category == DatabaseCategory.CORE_MESSAGE


def test_sync_s3_parse_wal_stops_on_frame_salt_mismatch(tmp_path: Path) -> None:
    """Kill S3: WAL frames with a stale salt must stop replay even when checksums chain."""
    wal_path = tmp_path / "stale_salt.db-wal"
    p1 = b"\x01" * PAGE_SZ
    p2 = b"\x02" * PAGE_SZ
    wal_bytes = _build_wal_bytes(
        [
            (1, 2, p1, None),  # valid committed frame with header salt
            (2, 2, p2, (0xDEADBEEF, 0xCAFEBABE)),  # stale frame from prior WAL generation
        ]
    )
    wal_path.write_bytes(wal_bytes)

    pages, db_size = parse_committed_wal_frames(wal_path, page_size=PAGE_SZ)
    assert db_size == 2
    assert set(pages.keys()) == {1}
    assert pages[1] == p1


def test_sync_s4_parse_wal_drops_pages_beyond_committed_db_size(tmp_path: Path) -> None:
    """Kill S4: pages written before a subsequent shrinking commit (pgno > committed_db_size) must be filtered out."""
    wal_path = tmp_path / "shrink.db-wal"
    p1 = b"\x11" * PAGE_SZ
    p3 = b"\x33" * PAGE_SZ
    wal_bytes = _build_wal_bytes(
        [
            (3, 3, p3, None),  # commit #1 grows DB to 3 pages
            (1, 2, p1, None),  # commit #2 shrinks DB to 2 pages -> page 3 is obsolete
        ]
    )
    wal_path.write_bytes(wal_bytes)

    pages, db_size = parse_committed_wal_frames(wal_path, page_size=PAGE_SZ)
    assert db_size == 2
    assert set(pages.keys()) == {1}


def test_sync_s7_and_s8_incremental_wal_rejects_src_size_change_and_page1_salt_rotation(
    tmp_path: Path,
) -> None:
    """Kill S7 & S8: _try_incremental_wal_sync must fall back on base src_size drift or WAL page-1 salt rotation."""
    key = b"\x42" * 32
    salt_a = b"A" * SALT_SZ
    salt_b = b"B" * SALT_SZ

    plain_src = tmp_path / "plain.db"
    create_sqlite_db_with_reserve(plain_src, "CREATE TABLE t(id INT); INSERT INTO t VALUES(1);")

    enc_src = tmp_path / "db_storage" / "message" / "message_0.db"
    encrypt_database(plain_src, enc_src, key, salt=salt_a)

    dst_db = tmp_path / "decrypted" / "message" / "message_0.db"
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    dst_db.write_bytes(plain_src.read_bytes())

    # Build a WAL page 1 whose HMAC is valid under salt_a, but whose 16-byte salt header
    # was swapped to salt_b (page-1 HMAC skips the salt prefix, so line 774 is the sole guard).
    same_salt_page1 = enc_src.read_bytes()[:PAGE_SZ]
    rotated_page1 = salt_b + same_salt_page1[SALT_SZ:]
    wal_path = Path(str(enc_src) + "-wal")
    wal_path.write_bytes(_build_wal_bytes([(1, 1, rotated_page1, None)]))
    # Ensure WAL mtime > dst mtime
    dst_ns = dst_db.stat().st_mtime_ns
    os.utime(wal_path, ns=(dst_ns + 5_000_000_000, dst_ns + 5_000_000_000))

    src_st = enc_src.stat()
    _write_syncstate(dst_db, src_st, salt_a, PAGE_SZ, RESERVE_SZ)
    entry = DatabaseCatalog(tmp_path / "db_storage").scan()["message/message_0.db"]

    # S8: page 1 in WAL carries rotated salt_b != salt_a -> must refuse incremental sync
    tmp_stage = tmp_path / "stage_s8"
    tmp_stage.mkdir(mode=0o700)
    assert _try_incremental_wal_sync(entry, dst_db, key, tmp_stage) is False

    # S7: valid WAL page 1 with same salt_a, but syncstate records mismatched src_size -> must refuse
    wal_path.write_bytes(_build_wal_bytes([(1, 1, same_salt_page1, None)]))
    os.utime(wal_path, ns=(dst_ns + 10_000_000_000, dst_ns + 10_000_000_000))

    state_file = Path(str(dst_db) + ".syncstate.json")
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["src_size"] = src_st.st_size + PAGE_SZ  # stale size while dev/ino/mtime_ns match
    state_file.write_text(json.dumps(state), encoding="utf-8")

    tmp_stage2 = tmp_path / "stage_s7"
    tmp_stage2.mkdir(mode=0o700)
    assert _try_incremental_wal_sync(entry, dst_db, key, tmp_stage2) is False


def test_sync_s10_sync_one_database_rejects_dotdot_even_within_root(tmp_path: Path) -> None:
    """Kill S10: sync_one_database must reject '..' path segments even when resolved target stays inside src_root."""
    src_root = tmp_path / "src"
    dst_root = tmp_path / "dst"
    (src_root / "message").mkdir(parents=True)
    (src_root / "message" / "message_0.db").write_bytes(b"0" * PAGE_SZ)

    with pytest.raises(ValueError, match="Unsafe relative database path"):
        sync_one_database("message/../message/message_0.db", src_root, dst_root, "00" * 32)


def test_sync_s11_write_sync_status_file_marks_partial_failure_as_failed(tmp_path: Path) -> None:
    """Kill S11: write_sync_status_file must write 'failed' when summary.failed > 0 even if cli_exit == 0."""
    status_file = tmp_path / "sync.status"
    summary = SyncSummary(
        total=2,
        synced=1,
        up_to_date=0,
        skipped=0,
        failed=1,
        results=[
            SyncResult("message/message_0.db", SyncStatus.SYNCED),
            SyncResult("message/message_1.db", SyncStatus.FAILED, error="HMAC failed"),
        ],
    )
    write_sync_status_file(status_file, summary, cli_exit=0)
    first_line = status_file.read_text(encoding="utf-8").splitlines()[0]
    assert " failed " in first_line
    assert " ok " not in first_line


# ---------------------------------------------------------------------------
# 4. privacy.py & privacy_scope.py Surviving Mutants (P1, P2, P3, P5, P7, P8, P9, P10)
# ---------------------------------------------------------------------------


def test_privacy_p1_separated_card_digits_not_mistaken_for_timestamp() -> None:
    """Kill P1: space/hyphen-separated 16-digit card numbers starting with 1600 must still be redacted."""
    redacted, counts = redact_text("Card: 1600 0000 0000 1234 and 1700-0000-0000-5678")
    assert "1600 0000 0000 1234" not in redacted
    assert "1700-0000-0000-5678" not in redacted
    assert counts.get("card") == 2


def test_privacy_p2_is_excluded_strips_v_msg_view_prefix() -> None:
    """Kill P2: TEMP VIEW names 'v_Msg_<md5>' must match excluded contact hashes."""
    policy = PrivacyPolicy(excluded_contacts=("wxid_secret_peer",))
    view_name = "v_" + md5_table("wxid_secret_peer")
    assert policy.is_excluded(view_name) is True


def test_privacy_p3_sanitize_session_scrubs_summary_speaker_when_last_sender_empty() -> None:
    """Kill P3: group session summary 'HiddenBob: private text' must be scrubbed even when last_msg_sender is empty."""
    policy = PrivacyPolicy(excluded_contacts=("wxid_hidden_bob",))
    meta = {
        "wxid_hidden_bob": {
            "username": "wxid_hidden_bob",
            "display_name": "HiddenBob",
            "remark": "HiddenBob",
            "is_group": False,
        }
    }
    sess = {
        "username": "visible_team@chatroom",
        "summary": "HiddenBob: confidential launch date",
        "last_msg_sender": "",
    }
    cleaned = policy.sanitize_session(sess, session_meta_map=meta)
    assert cleaned["summary"] == "[已隐藏]"


def test_privacy_p5_redact_pem_preserves_prose_after_dangling_begin() -> None:
    """Kill P5: a dangling PEM begin marker followed later by a real PEM block must not swallow intermediate prose."""
    dangling = "-----" + "BEGIN" + " PRIVATE KEY-----"
    rsa_begin = "-----" + "BEGIN RSA" + " PRIVATE KEY-----"
    rsa_end = "-----" + "END RSA" + " PRIVATE KEY-----"
    text = (
        f"Doc mentions {dangling} as an example.\n"
        "SAFE_INTERMEDIATE_PROSE_MUST_SURVIVE\n"
        f"{rsa_begin}\nMIIEowIBAAKCAQEA\n{rsa_end}\n"
        "Tail."
    )
    redacted, counts = redact_text(text)
    assert "SAFE_INTERMEDIATE_PROSE_MUST_SURVIVE" in redacted
    assert "MIIEowIBAAKCAQEA" not in redacted
    assert counts.get("private_key") == 1


def test_privacy_p7_redact_text_preserves_short_non_phone_plus_sequences() -> None:
    """Kill P7: short +N sequences with fewer than 8 digits must not be falsely redacted as international phones."""
    text = "Delta +1 23 45 and version +2 04 01"
    redacted, counts = redact_text(text)
    assert redacted == text
    assert "phone" not in counts


def test_privacy_p8_merge_meta_entry_does_not_overwrite_blank_username_with_msg_hash() -> None:
    """Kill P8: _merge_meta_entry must never populate a blank username with a Msg_<md5> hash."""
    existing = {"username": "", "display_name": "Alice", "tags": []}
    incoming = {"username": md5_table("wxid_alice"), "display_name": md5_table("wxid_alice"), "tags": ["t1"]}
    merged = _merge_meta_entry(existing, incoming)
    assert merged["username"] == ""
    assert merged["display_name"] == "Alice"
    assert merged["tags"] == ["t1"]


def test_privacy_p9_is_recall_visible_blocks_name_only_excluded_sender() -> None:
    """Kill P9: recall record with empty sender_wxid but matching excluded sender display name must be hidden."""
    policy = PrivacyPolicy(excluded_contacts=("wxid_hidden_alice",))
    meta = {
        "wxid_hidden_alice": {
            "username": "wxid_hidden_alice",
            "display_name": "Hidden Alice",
            "remark": "Hidden Alice",
            "nick_name": "AliceN",
            "is_group": False,
        }
    }
    rec = {
        "chatroom_id": "open_room@chatroom",
        "sender_wxid": "",
        "sender": "Hidden Alice",
        "content": "recalled secret",
    }
    assert is_recall_visible(policy, rec, meta) is False


def test_privacy_p10_is_favorite_visible_blocks_excluded_source_name() -> None:
    """Kill P10: favorite item whose source_name matches an excluded contact must be hidden."""
    policy = PrivacyPolicy(excluded_contacts=("wxid_hidden_carol",))
    meta = {
        "wxid_hidden_carol": {
            "username": "wxid_hidden_carol",
            "display_name": "Carol Secret",
            "remark": "Carol Secret",
            "is_group": False,
        }
    }
    fav = {
        "fav_id": 42,
        "title": "Saved note",
        "source_name": "Carol Secret",
    }
    assert is_favorite_visible(policy, fav, meta) is False


@pytest.mark.skipif(os.name != "posix", reason="Synthetic POSIX companion requires POSIX FDs and permissions")
def test_synthetic_posix_companion_protocol_parity(tmp_path: Path) -> None:
    """Verify the cross-platform synthetic companion binary speaks the exact CompanionClient protocol."""
    import subprocess
    from chatvault_mcp import __version__
    from chatvault_mcp.companion.client import CompanionClient
    from chatvault_mcp.companion.profile import ConnectionProblem, initialize_demo
    from tests.fixtures.companion import _build_synthetic_posix_companion, posix_executable_path

    synth_bin = _build_synthetic_posix_companion(tmp_path / "synth-bin")
    assert posix_executable_path(synth_bin) == synth_bin

    # --build-info matches Companion diagnostics contract
    info = subprocess.run([str(synth_bin), "--build-info"], capture_output=True, text=True, check=True, timeout=5)
    parsed = json.loads(info.stdout)
    assert parsed == {"product": "wechat-companion", "version": __version__, "protocol": "1"}

    # Symlink rejected by POSIX owner check
    link = tmp_path / "sym-companion"
    link.symlink_to(synth_bin)
    with pytest.raises(ConnectionProblem, match="untrusted_executable"):
        posix_executable_path(link)

    # Full CompanionClient handshake + discover against synthetic demo profile
    prof = initialize_demo(tmp_path / "alpha", "alpha")
    with contextlib.closing(CompanionClient(prof, synth_bin)) as client:
        boot1, instances = client.discover()
        assert len(boot1) >= 16
        assert len(instances) == 1
        assert instances[0].account == prof.account
        boot2, _ = client.discover()
        assert boot2 == boot1


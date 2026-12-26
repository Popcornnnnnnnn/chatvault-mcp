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

"""Unit, privacy-leak, integration, and performance tests for local CRM relationship analytics."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import time

from click.testing import CliRunner
from fastapi.testclient import TestClient
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main as cli_main
from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.relationships import RelationshipAnalyzer, format_relationships_text
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.metadata import READ_ONLY_LOCAL, tool_annotation_for
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import PrivacyMetadataError
from tests.conftest import TEST_API_TOKEN, authenticated_api_client

_MSG_DDL = """
CREATE TABLE "{tbl}"(
    local_id INT, server_id INT, local_type INT, sort_seq INT,
    real_sender_id INT, create_time INT, status INT, source TEXT,
    message_content TEXT, compress_content TEXT,
    WCDB_CT_message_content INT, WCDB_CT_source INT
);
"""


def _build_crm_fixture(tmp_path: Path, now_ts: int) -> Path:
    """Create a multi-shard, multi-contact, multi-group synthetic WeChat DB fixture."""
    db_dir = tmp_path / "decrypted"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    for d in (msg_dir, contact_dir, session_dir):
        d.mkdir(parents=True, exist_ok=True)

    day = 86400

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT);"
        )
        cdb.execute("CREATE TABLE chat_room(id INT PRIMARY KEY, username TEXT, owner TEXT);")
        cdb.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")

        contacts = [
            (1, "wxid_self", "", "Me", "Self", ""),
            (2, "wxid_alice", "alice_a", "Alice VIP 13800138000", "Alice", "VIP,Client"),
            (3, "wxid_bob", "bob_b", "Bob VIP", "Bob", "VIP"),
            (4, "wxid_charlie", "charlie_c", "Charlie Vendor", "Charlie", "Vendor"),
            (5, "wxid_user_silent", "", "Silent VIP", "Silent", "VIP"),
            (6, "wxid_test_secret", "sec_a", "Secret Exec", "Secret", "Exec"),
            (7, "wxid_user_priv", "", "Private Person", "Priv", "Private,VIP"),
            (8, "group_public@chatroom", "", "", "Public Launch https://intranet.example.com", ""),
            (9, "group_secret@chatroom", "", "", "Secret Boardroom", ""),
            (10, "group_vendor@chatroom", "", "", "Vendor Sync", ""),
        ]
        cdb.executemany("INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?);", contacts)

        cdb.execute("INSERT INTO chat_room VALUES(100, 'group_public@chatroom', 'wxid_self');")
        cdb.execute("INSERT INTO chat_room VALUES(101, 'group_secret@chatroom', 'wxid_self');")
        cdb.execute("INSERT INTO chat_room VALUES(102, 'group_vendor@chatroom', 'wxid_self');")

        # group_public: self(1), alice(2), bob(3), charlie(4), secret(6)
        for mid in (1, 2, 3, 4, 6):
            cdb.execute("INSERT INTO chatroom_member VALUES(100, ?);", (mid,))
        # group_secret: self(1), alice(2), bob(3), secret(6)
        for mid in (1, 2, 3, 6):
            cdb.execute("INSERT INTO chatroom_member VALUES(101, ?);", (mid,))
        # group_vendor: self(1), charlie(4)
        for mid in (1, 4):
            cdb.execute("INSERT INTO chatroom_member VALUES(102, ?);", (mid,))
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        sessions = [
            ("wxid_alice", 1, 0, "Thanks!", now_ts - 5 * day, "wxid_alice"),
            ("wxid_bob", 1, 0, "Catch up later", now_ts - 45 * day, "wxid_bob"),
            ("wxid_charlie", 1, 0, "Old invoice", now_ts - 120 * day, "wxid_charlie"),
            ("wxid_test_secret", 1, 0, "Top secret", now_ts - 2 * day, "wxid_test_secret"),
            ("wxid_user_priv", 1, 0, "Private note", now_ts - 50 * day, "wxid_user_priv"),
            ("group_public@chatroom", 2, 0, "Release ready", now_ts - 3 * day, "wxid_alice"),
            ("group_secret@chatroom", 2, 0, "Confidential", now_ts - 1 * day, "wxid_bob"),
            ("group_vendor@chatroom", 2, 0, "Vendor check", now_ts - 60 * day, "wxid_charlie"),
        ]
        sdb.executemany("INSERT INTO SessionTable VALUES(?, ?, ?, ?, ?, ?);", sessions)
        sdb.commit()

    # Shard 0: older shard with its own Name2Id rowids
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as m0, m0:
        m0.execute("CREATE TABLE TimeStamp(timestamp INT);")
        m0.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - 150 * day,))
        m0.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        m0.executemany(
            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 0);",
            [
                (1, "wxid_self"),
                (2, "wxid_alice"),
                (3, "wxid_bob"),
                (4, "wxid_charlie"),
                (5, "wxid_test_secret"),
                (6, "wxid_user_priv"),
            ],
        )

        for uname in (
            "wxid_alice",
            "wxid_bob",
            "wxid_charlie",
            "wxid_test_secret",
            "wxid_user_priv",
            "group_public@chatroom",
            "group_secret@chatroom",
        ):
            m0.execute(_MSG_DDL.format(tbl=md5_table(uname)))

        # Alice older messages in shard 0 (60d ago: 1 inbound file, 1 outbound link)
        t_alice = md5_table("wxid_alice")
        m0.execute(
            f'INSERT INTO "{t_alice}" VALUES(1, 1001, 49, 1, 2, ?, 3, "", '
            "'<msg><appmsg><type>6</type><title>proposal_v1.pdf</title></appmsg></msg>', NULL, 0, 0);",
            (now_ts - 60 * day,),
        )
        m0.execute(
            f'INSERT INTO "{t_alice}" VALUES(2, 1002, 49, 2, 1, ?, 2, "", '
            "'<msg><appmsg><type>5</type><title>Specs</title><url>https://example.com/specs</url></appmsg></msg>', NULL, 0, 0);",
            (now_ts - 59 * day,),
        )
        # System notice should not inflate interaction counts
        m0.execute(
            f'INSERT INTO "{t_alice}" VALUES(3, 1003, 10000, 3, 2, ?, 4, "", "System tip", NULL, 0, 0);',
            (now_ts - 58 * day,),
        )

        # Bob messages (45d ago: 2 inbound, 1 outbound -> reciprocity = 0.5, dormant >= 30d)
        t_bob = md5_table("wxid_bob")
        m0.execute(
            f'INSERT INTO "{t_bob}" VALUES(1, 2001, 1, 1, 3, ?, 3, "", "Hi from Bob", NULL, 0, 0);',
            (now_ts - 50 * day,),
        )
        m0.execute(
            f'INSERT INTO "{t_bob}" VALUES(2, 2002, 1, 2, 1, ?, 2, "", "Reply to Bob", NULL, 0, 0);',
            (now_ts - 48 * day,),
        )
        m0.execute(
            f'INSERT INTO "{t_bob}" VALUES(3, 2003, 49, 3, 3, ?, 3, "", '
            "'<msg><appmsg><type>2000</type><wcpayinfo><pay_memo>Dinner split</pay_memo></wcpayinfo></appmsg></msg>', NULL, 0, 0);",
            (now_ts - 45 * day,),
        )

        # Charlie messages (120d ago: 1 inbound, 0 outbound -> reciprocity = 0.0, dormant >= 30d)
        t_charlie = md5_table("wxid_charlie")
        m0.execute(
            f'INSERT INTO "{t_charlie}" VALUES(1, 3001, 1, 1, 4, ?, 3, "", "Invoice Q1", NULL, 0, 0);',
            (now_ts - 120 * day,),
        )

        # Secret and Private contacts
        t_sec = md5_table("wxid_test_secret")
        m0.execute(
            f'INSERT INTO "{t_sec}" VALUES(1, 4001, 1, 1, 5, ?, 3, "", "Secret ping", NULL, 0, 0);',
            (now_ts - 2 * day,),
        )
        t_priv = md5_table("wxid_user_priv")
        m0.execute(
            f'INSERT INTO "{t_priv}" VALUES(1, 5001, 1, 1, 6, ?, 3, "", "Private ping", NULL, 0, 0);',
            (now_ts - 50 * day,),
        )

        # Group public: overlapping window 10d ago (Alice & Bob both post within same hour)
        # + Alice @mentions Bob + Secret @mentions both Alice and Bob (must be ignored under privacy policy!)
        # + Alice shares a PDF file in group_public
        t_pub = md5_table("group_public@chatroom")
        base_win = (now_ts - 10 * day) // 3600 * 3600 + 100
        m0.execute(
            f'INSERT INTO "{t_pub}" VALUES(1, 6001, 1, 1, 2, ?, 3, '
            "'<msgsource><atuserlist>wxid_bob</atuserlist></msgsource>', '@Bob VIP ready?', NULL, 0, 0);",
            (base_win,),
        )
        m0.execute(
            f'INSERT INTO "{t_pub}" VALUES(2, 6002, 1, 2, 3, ?, 3, "", "Yes @Alice let us ship", NULL, 0, 0);',
            (base_win + 300,),
        )
        m0.execute(
            f'INSERT INTO "{t_pub}" VALUES(3, 6003, 49, 3, 2, ?, 3, "", '
            "'<msg><appmsg><type>6</type><title>launch_plan.pdf</title></appmsg></msg>', NULL, 0, 0);",
            (base_win + 600,),
        )
        # Secret contact mentions BOTH Alice and Bob in group_public -> must NOT leak into co_mention_count!
        m0.execute(
            f'INSERT INTO "{t_pub}" VALUES(4, 6004, 1, 4, 5, ?, 3, '
            "'<msgsource><atuserlist>wxid_alice,wxid_bob</atuserlist></msgsource>', '@Alice @Bob secret sync', NULL, 0, 0);",
            (base_win + 900,),
        )

        # Group secret: Alice & Bob have 2 overlapping windows, co-mentions, and a shared transfer + link
        # NONE of these may leak when group_secret@chatroom is excluded!
        t_gsec = md5_table("group_secret@chatroom")
        sec_win = (now_ts - 4 * day) // 3600 * 3600 + 200
        m0.execute(
            f'INSERT INTO "{t_gsec}" VALUES(1, 7001, 1, 1, 2, ?, 3, '
            "'<msgsource><atuserlist>wxid_bob</atuserlist></msgsource>', '@Bob secret board', NULL, 0, 0);",
            (sec_win,),
        )
        m0.execute(
            f'INSERT INTO "{t_gsec}" VALUES(2, 7002, 49, 2, 3, ?, 3, "", '
            "'<msg><appmsg><type>2001</type><wcpayinfo><pay_memo>Secret bonus</pay_memo></wcpayinfo></appmsg></msg>', NULL, 0, 0);",
            (sec_win + 120,),
        )
        m0.commit()

    # Shard 1: newer shard with DIFFERENT Name2Id rowids for the same contacts!
    with contextlib.closing(sqlite3.connect(msg_dir / "message_1.db")) as m1, m1:
        m1.execute("CREATE TABLE TimeStamp(timestamp INT);")
        m1.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - 15 * day,))
        m1.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        m1.executemany(
            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 0);",
            [
                (10, "wxid_alice"),
                (20, "wxid_self"),
                (30, "wxid_bob"),
            ],
        )
        m1.execute(_MSG_DDL.format(tbl=md5_table("wxid_alice")))
        t_alice = md5_table("wxid_alice")
        # 10d ago: outbound plain text URL
        m1.execute(
            f'INSERT INTO "{t_alice}" VALUES(1, 1101, 1, 1, 20, ?, 2, "", '
            "'Check https://example.com/release', NULL, 0, 0);",
            (now_ts - 10 * day,),
        )
        # 6d ago: inbound packed 64-bit file (sub_type=6 << 32 | 49)
        packed_file_type = (6 << 32) | 49
        m1.execute(
            f'INSERT INTO "{t_alice}" VALUES(2, 1102, ?, 2, 10, ?, 3, "", "", NULL, 0, 0);',
            (packed_file_type, now_ts - 6 * day),
        )
        # 5d ago: inbound transfer (sub_type=2000 << 32 | 49)
        packed_transfer_type = (2000 << 32) | 49
        m1.execute(
            f'INSERT INTO "{t_alice}" VALUES(3, 1103, ?, 3, 10, ?, 3, "", "", NULL, 0, 0);',
            (packed_transfer_type, now_ts - 5 * day),
        )
        # 5d ago + 10s: outbound plain text reply -> Alice totals: 3 in, 2 out (reciprocity = 0.6667)
        m1.execute(
            f'INSERT INTO "{t_alice}" VALUES(4, 1104, 1, 4, 20, ?, 2, "", "Got it!", NULL, 0, 0);',
            (now_ts - 5 * day + 10,),
        )
        m1.commit()

    return db_dir


def test_portfolio_cadence_reciprocity_dormancy_and_artifacts(tmp_path: Path) -> None:
    now_ts = 1_760_000_000
    db_dir = _build_crm_fixture(tmp_path, now_ts)
    reader = HistoryReader(db_dir)
    try:
        analyzer = RelationshipAnalyzer(reader, self_wxid="wxid_self")

        # 1. Full portfolio view (recency order)
        res = analyzer.analyze(now_ts=now_ts)
        assert res["schema"] == "wechat.core.v1"
        assert res["mode"] == "portfolio"
        by_user = {c["username"]: c for c in res["contacts"]}
        assert "wxid_self" not in by_user
        assert "group_public@chatroom" not in by_user

        alice = by_user["wxid_alice"]
        assert alice["tags"] == ["VIP", "Client"]
        assert alice["total_messages"] == 6  # 2 in shard_0 (excl type 10000) + 4 in shard_1
        assert alice["total_inbound"] == 3
        assert alice["total_outbound"] == 3
        assert alice["inbound_30d"] == 2
        assert alice["outbound_30d"] == 2
        assert alice["inbound_90d"] == 3
        assert alice["outbound_90d"] == 3
        assert alice["reciprocity_ratio"] == 1.0
        assert alice["dormant"] is False
        assert alice["days_since_last_contact"] == 4  # 5*day - 10s -> 4 full days
        assert alice["days_dormant"] == alice["days_since_last_contact"]
        assert alice["last_contact_at"] == alice["last_seen"]
        assert alice["last_inbound_at"] == now_ts - 5 * 86400
        assert alice["last_outbound_at"] == now_ts - 5 * 86400 + 10
        assert alice["shared_group_count"] == 2
        assert alice["artifacts"]["links"]["count"] == 2
        assert alice["artifacts"]["links"]["latest_server_id_str"] == "1101"
        assert alice["artifacts"]["files"]["count"] == 2
        assert alice["artifacts"]["files"]["latest_server_id_str"] == "1102"
        assert alice["artifacts"]["transfers"]["count"] == 1
        assert alice["artifacts"]["transfers"]["latest_server_id_str"] == "1103"
        assert alice["artifacts"]["total_count"] == 5

        bob = by_user["wxid_bob"]
        assert bob["total_inbound"] == 2
        assert bob["total_outbound"] == 1
        assert bob["inbound_30d"] == 0
        assert bob["inbound_90d"] == 2
        assert bob["outbound_90d"] == 1
        assert bob["reciprocity_ratio"] == 0.5
        assert bob["dormant"] is True
        assert bob["days_since_last_contact"] == 45
        assert bob["artifacts"]["transfers"]["count"] == 1
        assert bob["artifacts"]["transfers"]["latest_server_id_str"] == "2003"

        silent = by_user["wxid_user_silent"]
        assert silent["total_messages"] == 0
        assert silent["last_seen"] is None
        assert silent["dormant"] is False

        # 2. Acceptance criteria: dormant_days=30, tag="VIP"
        dormant_vip = analyzer.analyze(dormant_days=30, tag="vip", now_ts=now_ts)
        vip_usernames = [c["username"] for c in dormant_vip["contacts"]]
        assert "wxid_bob" in vip_usernames
        assert "wxid_user_priv" in vip_usernames
        assert "wxid_alice" not in vip_usernames
        assert "wxid_user_silent" not in vip_usernames
        assert "wxid_charlie" not in vip_usernames

        # 3. Sort modes & min_messages
        by_vol = analyzer.analyze(min_messages=2, sort_by="volume", now_ts=now_ts)
        assert [c["username"] for c in by_vol["contacts"][:2]] == ["wxid_alice", "wxid_bob"]

        by_dormant = analyzer.analyze(sort_by="dormant", now_ts=now_ts)
        assert by_dormant["contacts"][0]["username"] == "wxid_charlie"
        assert by_dormant["contacts"][0]["dormant"] is True

        by_groups = analyzer.analyze(sort_by="shared_groups", limit=3, now_ts=now_ts)
        assert len(by_groups["contacts"]) == 3
        assert by_groups["contacts"][0]["shared_group_count"] == 2

        # 4. Redaction scrubs phone numbers and URLs from display names
        redacted = analyzer.analyze(redact=True, now_ts=now_ts)
        r_alice = next(c for c in redacted["contacts"] if c["username"] == "wxid_alice")
        assert "13800138000" not in r_alice["display_name"]
        assert "[REDACTED_PHONE]" in r_alice["display_name"]
        assert all("intranet.example.com" not in g["display_name"] for g in r_alice["shared_groups"])

        with pytest.raises(ValueError):
            analyzer.analyze(sort_by="invalid_sort")
        with pytest.raises(ValueError):
            analyzer.analyze(dormant_days=0)
    finally:
        reader.close()


def test_between_mode_and_zero_leak_privacy_enforcement(tmp_path: Path) -> None:
    """Verify excluded contacts, groups, and tags never leak via counts, co-membership, or co-mentions."""
    now_ts = 1_760_000_000
    db_dir = _build_crm_fixture(tmp_path, now_ts)
    reader = HistoryReader(db_dir)
    try:
        # Baseline WITHOUT privacy policy
        unrestricted = RelationshipAnalyzer(reader, self_wxid="wxid_self")
        between_open = unrestricted.analyze(between=["wxid_alice", "wxid_bob"], now_ts=now_ts)
        assert between_open["found"] is True
        assert between_open["mutual_group_count"] == 2
        assert between_open["co_activity_count"] == 2
        # group_public has 3 co-mentions (Alice->Bob, Bob->Alice, Secret->Alice+Bob) + group_secret has 1
        assert between_open["co_mention_count"] == 4
        assert between_open["shared_artifacts"]["files"]["count"] == 1
        assert between_open["shared_artifacts"]["transfers"]["count"] == 1

        # WITH strict PrivacyPolicy excluding Secret contact, Secret group, and Private tag
        policy = PrivacyPolicy(
            excluded_contacts=("wxid_test_secret",),
            excluded_groups=("group_secret@chatroom",),
            excluded_tags=("Private",),
        )
        guarded = RelationshipAnalyzer(reader, self_wxid="wxid_self", privacy_policy=policy)

        # 1. Portfolio zero-leak checks
        port = guarded.analyze(now_ts=now_ts)
        users = {c["username"]: c for c in port["contacts"]}
        assert "wxid_test_secret" not in users
        assert "wxid_user_priv" not in users

        # Alice's shared_group_count must NOT be inflated by excluded group_secret@chatroom!
        assert users["wxid_alice"]["shared_group_count"] == 1
        assert [g["username"] for g in users["wxid_alice"]["shared_groups"]] == [
            "group_public@chatroom"
        ]
        # group_public member_count must NOT include excluded wxid_test_secret (5 -> 4)!
        assert users["wxid_alice"]["shared_groups"][0]["member_count"] == 4

        # Querying excluded tag returns zero rows
        priv_tag = guarded.analyze(tag="Private", now_ts=now_ts)
        assert priv_tag["total"] == 0
        assert priv_tag["contacts"] == []

        # 2. Between zero-leak checks (Alice & Bob)
        between_priv = guarded.analyze(between=["Alice VIP 13800138000", "Bob VIP"], now_ts=now_ts)
        assert between_priv["found"] is True
        assert between_priv["excluded"] is False
        assert between_priv["mutual_group_count"] == 1
        assert [g["username"] for g in between_priv["mutual_groups"]] == ["group_public@chatroom"]
        # Only group_public's 1 overlapping window (NOT group_secret's!)
        assert between_priv["co_activity_count"] == 1
        assert len(between_priv["overlapping_windows"]) == 1
        assert between_priv["overlapping_windows"][0]["group"] == "group_public@chatroom"
        # Secret's co-mention inside group_public AND group_secret's co-mention are BOTH excluded (4 -> 2)!
        assert between_priv["co_mention_count"] == 2
        # Secret group's transfer artifact does NOT leak into shared_artifacts!
        assert between_priv["shared_artifacts"]["files"]["count"] == 1
        assert between_priv["shared_artifacts"]["files"]["latest_server_id_str"] == "6003"
        assert between_priv["shared_artifacts"]["transfers"]["count"] == 0
        # Summary shared_group_count on each contact also reflects filtered count (1, not 2)
        assert all(c["shared_group_count"] == 1 for c in between_priv["contacts"])

        # 3. Between involving an excluded contact (by wxid, remark, or excluded tag) is blocked fail-closed
        for bad_target in ("wxid_test_secret", "Secret Exec", "wxid_user_priv", "Private Person"):
            blocked = guarded.analyze(between=["wxid_alice", bad_target], now_ts=now_ts)
            assert blocked["found"] is False
            assert blocked["excluded"] is True
            assert blocked["mutual_group_count"] == 0
            assert blocked["mutual_groups"] == []

        # 4. Also test exclusion by group display name (not just room wxid)
        name_policy = PrivacyPolicy(excluded_groups=("Secret Boardroom",))
        by_name_guard = RelationshipAnalyzer(reader, self_wxid="wxid_self", privacy_policy=name_policy)
        res_gn = by_name_guard.analyze(between=["wxid_alice", "wxid_bob"], now_ts=now_ts)
        assert res_gn["mutual_group_count"] == 1
        assert res_gn["mutual_groups"][0]["username"] == "group_public@chatroom"
    finally:
        reader.close()


def _make_config(tmp_path: Path, db_dir: Path) -> Config:
    return Config(
        wechat_base_dir=tmp_path / "wechat_base",
        db_dir=db_dir,
        decrypted_dir=db_dir,
        keys_file=tmp_path / "all_keys.json",
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_self",
    )


def test_fail_closed_privacy_on_symlink_contact_db(tmp_path: Path) -> None:
    """When PrivacyPolicy is active and contact.db is a symlink, fail closed with PrivacyMetadataError."""
    now_ts = 1_760_000_000
    db_dir = _build_crm_fixture(tmp_path, now_ts)
    contact_db = db_dir / "contact" / "contact.db"
    moved = tmp_path / "external_contact.db"
    contact_db.rename(moved)
    contact_db.symlink_to(moved)

    reader = HistoryReader(db_dir)
    try:
        policy = PrivacyPolicy(excluded_contacts=("wxid_test_secret",))
        analyzer = RelationshipAnalyzer(reader, self_wxid="wxid_self", privacy_policy=policy)
        with pytest.raises(PrivacyMetadataError):
            analyzer.analyze(now_ts=now_ts)

        cfg = _make_config(tmp_path, db_dir)
        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        client = authenticated_api_client(app)
        # Set env for active privacy policy
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_test_secret")
            resp = client.get("/api/relationships")
            assert resp.status_code == 503
    finally:
        reader.close()


def test_mcp_rest_and_cli_surfaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end verification of wechat_core_relationships MCP tool, GET /api/relationships, and `crm` CLI."""
    now_ts = int(time.time())
    db_dir = _build_crm_fixture(tmp_path, now_ts)
    cfg = _make_config(tmp_path, db_dir)
    reader = HistoryReader(db_dir)

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_test_secret")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", "group_secret@chatroom")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", "Private")

    try:
        # 1. MCP tool + annotation contract
        assert tool_annotation_for("wechat_core_relationships") == READ_ONLY_LOCAL
        server = create_mcp_server(config=cfg, reader=reader)
        mcp_dormant = server.call_tool_sync(
            "wechat_core_relationships",
            {"dormant_days": 30, "tag": "VIP"},
        )
        assert mcp_dormant["mode"] == "portfolio"
        assert [c["username"] for c in mcp_dormant["contacts"]] == ["wxid_bob"]
        assert mcp_dormant["contacts"][0]["days_dormant"] >= 44
        assert mcp_dormant["contacts"][0]["shared_group_count"] == 1

        mcp_between = server.call_tool_sync(
            "wechat_core_relationships",
            {"between": ["wxid_alice", "wxid_bob"]},
        )
        assert mcp_between["found"] is True
        assert mcp_between["mutual_group_count"] == 1
        assert mcp_between["co_mention_count"] == 2

        mcp_err = server.call_tool_sync(
            "wechat_core_relationships",
            {"sort_by": "nonexistent"},
        )
        assert mcp_err["schema"] == "wechat.core.error.v1"
        assert mcp_err["error_type"] == "ValueError"

        # 2. REST API surface
        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        unauth = TestClient(app)
        assert unauth.get("/api/relationships").status_code == 401

        client = authenticated_api_client(app)
        r_port = client.get("/api/relationships?dormant_days=30&tag=VIP")
        assert r_port.status_code == 200
        d_port = r_port.json()
        assert [c["username"] for c in d_port["contacts"]] == ["wxid_bob"]

        r_between_csv = client.get("/api/relationships?between=wxid_alice,wxid_bob")
        assert r_between_csv.status_code == 200
        assert r_between_csv.json()["mutual_group_count"] == 1

        r_between_rep = client.get("/api/relationships?between=wxid_alice&between=wxid_bob")
        assert r_between_rep.status_code == 200
        assert r_between_rep.json()["mutual_group_count"] == 1

        r_between_bad = client.get("/api/relationships?between=wxid_alice")
        assert r_between_bad.status_code == 422

        # 3. CLI `chatvault-mcp crm` surface
        runner = CliRunner()
        cli_json = runner.invoke(
            cli_main,
            ["crm", "--db-dir", str(db_dir), "--dormant-days", "30", "--tag", "VIP", "--json"],
        )
        assert cli_json.exit_code == 0, cli_json.output
        parsed = json.loads(cli_json.output)
        assert [c["username"] for c in parsed["contacts"]] == ["wxid_bob"]

        cli_between = runner.invoke(
            cli_main,
            ["crm", "--db-dir", str(db_dir), "--between", "wxid_alice,wxid_bob", "--json"],
        )
        assert cli_between.exit_code == 0, cli_between.output
        parsed_b = json.loads(cli_between.output)
        assert parsed_b["mutual_group_count"] == 1
        assert parsed_b["co_mention_count"] == 2

        cli_text = runner.invoke(
            cli_main,
            ["crm", "--db-dir", str(db_dir), "--limit", "5", "--redact"],
        )
        assert cli_text.exit_code == 0, cli_text.output
        assert "Personal CRM Contacts" in cli_text.output
        assert "13800138000" not in cli_text.output
        assert "wxid_test_secret" not in cli_text.output
        assert "Relationship Bridge:" in format_relationships_text(parsed_b)
    finally:
        reader.close()


def test_non_person_accounts_and_group_strangers_excluded_from_portfolio(
    tmp_path: Path,
) -> None:
    """Verify gh_*, @openim, system accounts, and 0-DM group strangers never pollute portfolio/dormant,
    while `between` still bridges explicitly named group-only peers."""
    now_ts = 1_760_000_000
    day = 86400
    db_dir = tmp_path / "filter_dec"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    for d in (msg_dir, contact_dir, session_dir):
        d.mkdir(parents=True, exist_ok=True)

    noise_accounts = [
        "gh_daily_news",
        "99887766@openim",
        "filehelper",
        "weixin",
        "fmessage",
        "medianote",
        "newsapp",
        "floatbottle",
        "qmessage",
        "qqmail",
        "tmessage",
        "weibo",
        "mphelper",
    ]

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT, local_type INT);"
        )
        cdb.execute("CREATE TABLE chat_room(id INT PRIMARY KEY, username TEXT, owner TEXT);")
        cdb.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")

        rows = [
            (1, "wxid_self", "", "Me", "Self", "", 1),
            (2, "wxid_alice", "", "Alice", "Alice", "VIP", 1),
            (3, "wxid_friend_nodm", "", "Quiet Friend", "Quiet", "VIP", 1),
            (4, "wxid_stranger_a", "", "", "Group Peer A", "", 3),
            (5, "wxid_stranger_b", "", "", "Group Peer B", "", 3),
            (100, "group_shared@chatroom", "", "", "Shared Group", "", 2),
        ]
        for idx, uname in enumerate(noise_accounts, start=20):
            rows.append((idx, uname, "", "", f"Noise {uname}", "", 1))
        cdb.executemany("INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?, ?);", rows)

        cdb.execute("INSERT INTO chat_room VALUES(100, 'group_shared@chatroom', 'wxid_self');")
        for mid in (1, 2, 4, 5):
            cdb.execute("INSERT INTO chatroom_member VALUES(100, ?);", (mid,))
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        sess_rows = [
            ("wxid_alice", 1, 0, "Old DM", now_ts - 45 * day, "wxid_alice"),
            ("group_shared@chatroom", 2, 0, "Hi", now_ts - 2 * day, "wxid_alice"),
        ]
        # Give noise accounts old sessions so they would pollute dormant if not filtered!
        for uname in noise_accounts:
            sess_rows.append((uname, 1, 0, "System push", now_ts - 90 * day, uname))
        sdb.executemany("INSERT INTO SessionTable VALUES(?, ?, ?, ?, ?, ?);", sess_rows)
        sdb.commit()

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as m0, m0:
        m0.execute("CREATE TABLE TimeStamp(timestamp INT);")
        m0.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - 100 * day,))
        m0.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        n2i = [
            (1, "wxid_self", 0),
            (2, "wxid_alice", 0),
            (4, "wxid_stranger_a", 0),
        ]
        for idx, uname in enumerate(noise_accounts, start=20):
            n2i.append((idx, uname, 0))
        m0.executemany("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, ?);", n2i)

        # DM table for Alice
        t_alice = md5_table("wxid_alice")
        m0.execute(_MSG_DDL.format(tbl=t_alice))
        m0.execute(
            f'INSERT INTO "{t_alice}" VALUES(1, 101, 1, 1, 2, ?, 3, "", "Long time no see", NULL, 0, 0);',
            (now_ts - 45 * day,),
        )

        # DM tables for noise accounts (must STILL be excluded!)
        for idx, uname in enumerate(noise_accounts, start=20):
            tbl = md5_table(uname)
            m0.execute(_MSG_DDL.format(tbl=tbl))
            m0.execute(
                f'INSERT INTO "{tbl}" VALUES(1, ?, 1, 1, ?, ?, 3, "", "Automated push", NULL, 0, 0);',
                (1000 + idx, idx, now_ts - 90 * day),
            )

        # Shared group co-activity between Alice and 0-DM group stranger A
        t_grp = md5_table("group_shared@chatroom")
        m0.execute(_MSG_DDL.format(tbl=t_grp))
        win = (now_ts - 2 * day) // 3600 * 3600 + 60
        m0.execute(
            f'INSERT INTO "{t_grp}" VALUES(1, 201, 1, 1, 2, ?, 3, "", "Hello group", NULL, 0, 0);',
            (win,),
        )
        m0.execute(
            f'INSERT INTO "{t_grp}" VALUES(2, 202, 1, 2, 4, ?, 3, "", "Hi @Alice", NULL, 0, 0);',
            (win + 120,),
        )
        m0.commit()

    reader = HistoryReader(db_dir)
    try:
        analyzer = RelationshipAnalyzer(reader, self_wxid="wxid_self")

        # 1. Default portfolio excludes gh_*, @openim, system accounts, and 0-DM group strangers
        port = analyzer.analyze(now_ts=now_ts)
        port_users = {c["username"] for c in port["contacts"]}
        assert port_users == {"wxid_alice", "wxid_friend_nodm"}
        for bad in (*noise_accounts, "wxid_stranger_a", "wxid_stranger_b"):
            assert bad not in port_users

        # 2. Dormant list and dormant sort also stay clean of noise and 0-DM strangers
        dormant_only = analyzer.analyze(dormant_days=30, now_ts=now_ts)
        assert [c["username"] for c in dormant_only["contacts"]] == ["wxid_alice"]

        dormant_sorted = analyzer.analyze(sort_by="dormant", now_ts=now_ts)
        assert [c["username"] for c in dormant_sorted["contacts"]] == [
            "wxid_alice",
            "wxid_friend_nodm",
        ]

        # 3. `between` STILL bridges an explicitly named 0-DM group peer!
        bridge = analyzer.analyze(between=["wxid_alice", "wxid_stranger_a"], now_ts=now_ts)
        assert bridge["found"] is True
        assert bridge["mutual_group_count"] == 1
        assert bridge["co_activity_count"] == 1
        assert bridge["co_mention_count"] == 1
    finally:
        reader.close()


def test_sql_packed_subtypes_null_status_inbound_and_merged_privacy_tags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify SQL high-32-bit subtype counting avoids Python XML parse for packed rows,
    COALESCE(status, 0) != 2 matches dossier inbound semantics, and privacy index tags merge."""
    import chatvault_mcp.db.relationships as rel_mod

    now_ts = 1_760_000_000
    day = 86400
    db_dir = tmp_path / "minor_fixes"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    for d in (msg_dir, contact_dir, session_dir):
        d.mkdir(parents=True, exist_ok=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT);"
        )
        cdb.executemany(
            "INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?);",
            [
                (1, "wxid_self", "", "Me", "Self", ""),
                (2, "wxid_packed", "", "Packed User", "Packed", "VIP"),
                (3, "wxid_merged_tag", "", "Merged Tag User", "Merged", "VIP"),
            ],
        )
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        sdb.executemany(
            "INSERT INTO SessionTable VALUES(?, 1, 0, 'ok', ?, ?);",
            [
                ("wxid_packed", now_ts - day, "wxid_packed"),
                ("wxid_merged_tag", now_ts - 2 * day, "wxid_merged_tag"),
            ],
        )
        sdb.commit()

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as m0, m0:
        m0.execute("CREATE TABLE TimeStamp(timestamp INT);")
        m0.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - 10 * day,))
        m0.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        m0.executemany(
            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 0);",
            [(1, "wxid_self"), (2, "wxid_packed"), (3, "wxid_merged_tag")],
        )
        t_packed = md5_table("wxid_packed")
        m0.execute(_MSG_DDL.format(tbl=t_packed))
        m0.executemany(
            f'INSERT INTO "{t_packed}" VALUES(?, ?, ?, ?, ?, ?, ?, "", ?, NULL, 0, 0);',
            [
                # Packed subtypes (high-32-bit != 0) -> MUST be counted in SQL without Python parse
                (1, 5001, (6 << 32) | 49, 1, 2, now_ts - 6 * day, 3, ""),  # file
                (2, 5002, (5 << 32) | 49, 2, 1, now_ts - 5 * day, 2, ""),  # link
                (3, 5003, (33 << 32) | 49, 3, 2, now_ts - 4 * day, 3, ""),  # mini-program link
                (4, 5004, (36 << 32) | 49, 4, 2, now_ts - 3 * day, 3, ""),  # mini-program link
                (5, 5005, (2001 << 32) | 49, 5, 1, now_ts - 2 * day, 2, ""),  # red packet
                (6, 5006, (57 << 32) | 49, 6, 2, now_ts - 2 * day + 5, 3, ""),  # quote (ignored)
                # NULL status with unmapped real_sender_id=0 -> COALESCE(status, 0) != 2 => inbound!
                (7, 5007, 1, 7, 0, now_ts - day, None, "NULL status inbound msg"),
                # Unknown subtype (sub_type == 0) -> ONLY row that invokes Python classifier
                (
                    8,
                    5008,
                    49,
                    8,
                    2,
                    now_ts - day + 10,
                    3,
                    "<msg><appmsg><type>6</type><title>spec.pdf</title></appmsg></msg>",
                ),
            ],
        )
        t_mt = md5_table("wxid_merged_tag")
        m0.execute(_MSG_DDL.format(tbl=t_mt))
        m0.execute(
            f'INSERT INTO "{t_mt}" VALUES(1, 6001, 1, 1, 3, ?, 3, "", "hi", NULL, 0, 0);',
            (now_ts - 2 * day,),
        )
        m0.commit()

    reader = HistoryReader(db_dir)
    try:
        # Spy on _classify_appmsg_artifact to prove packed rows skip Python XML parsing
        orig_classify = rel_mod._classify_appmsg_artifact
        seen_subtypes = []

        def _spy_classify(sub_type, raw_content, wc_ct, compress_col):
            seen_subtypes.append(sub_type)
            return orig_classify(sub_type, raw_content, wc_ct, compress_col)

        monkeypatch.setattr(rel_mod, "_classify_appmsg_artifact", _spy_classify)

        analyzer = RelationshipAnalyzer(reader, self_wxid="wxid_self")
        res = analyzer.analyze(now_ts=now_ts)
        by_user = {c["username"]: c for c in res["contacts"]}
        p = by_user["wxid_packed"]

        # Only the single sub_type == 0 row should invoke Python classification
        assert seen_subtypes == [0]
        assert p["total_messages"] == 8
        # Rows 1,3,4,6,7(NULL status -> inbound),8 = 6 inbound; rows 2,5 = 2 outbound
        assert p["total_inbound"] == 6
        assert p["total_outbound"] == 2
        assert p["artifacts"]["files"]["count"] == 2
        assert p["artifacts"]["files"]["latest_server_id_str"] == "5008"
        assert p["artifacts"]["links"]["count"] == 3
        assert p["artifacts"]["links"]["latest_server_id_str"] == "5004"
        assert p["artifacts"]["transfers"]["count"] == 1
        assert p["artifacts"]["transfers"]["latest_server_id_str"] == "5005"

        # Merge privacy index tags instead of replacing them with contact.db's "VIP"
        orig_snapshot = reader.sender.snapshot_contacts

        def _enriched_snapshot():
            snap = orig_snapshot()
            snap["wxid_merged_tag"] = {
                **snap.get("wxid_merged_tag", {}),
                "username": "wxid_merged_tag",
                "tags": ["Private"],
            }
            return snap

        monkeypatch.setattr(reader.sender, "snapshot_contacts", _enriched_snapshot)
        policy = PrivacyPolicy(excluded_tags=("Private",))
        guarded = RelationshipAnalyzer(reader, self_wxid="wxid_self", privacy_policy=policy)
        res_priv = guarded.analyze(now_ts=now_ts)
        priv_users = {c["username"] for c in res_priv["contacts"]}
        assert "wxid_packed" in priv_users
        assert "wxid_merged_tag" not in priv_users
    finally:
        reader.close()


def test_relationships_performance_under_500ms(tmp_path: Path) -> None:
    """Realistic multi-shard benchmark: 3 shards, 1,000 DM contacts + 10,000 group strangers,
    and 300,000 messages runs well under 500 ms for default recency and dormant portfolio queries."""
    db_dir = tmp_path / "perf_dec"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    for d in (msg_dir, contact_dir, session_dir):
        d.mkdir(parents=True, exist_ok=True)

    now_ts = 1_760_000_000
    num_dm = 1000
    num_strangers = 10_000
    num_groups = 50
    msgs_per_shard = 100  # 1,000 * 3 * 100 = 300,000 messages total

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute("PRAGMA synchronous = OFF;")
        cdb.execute("PRAGMA journal_mode = OFF;")
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT, local_type INT);"
        )
        cdb.execute("CREATE TABLE chat_room(id INT PRIMARY KEY, username TEXT, owner TEXT);")
        cdb.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")

        contact_rows = [
            (1, "wxid_self", "", "Me", "Self", "", 1),
            (2, "gh_bench_official", "", "", "Official News", "", 1),
            (3, "123456@openim", "", "", "OpenIM Bot", "", 5),
            (4, "filehelper", "", "", "File Transfer", "", 1),
        ]
        base_dm_id = 10
        for i in range(num_dm):
            tag = "VIP" if i % 10 == 0 else "Peer"
            contact_rows.append(
                (base_dm_id + i, f"wxid_dm_{i:04d}", "", f"DM User {i}", f"Nick {i}", tag, 1)
            )
        base_stranger_id = base_dm_id + num_dm
        for j in range(num_strangers):
            contact_rows.append(
                (base_stranger_id + j, f"wxid_stranger_{j:05d}", "", "", f"Stranger {j}", "", 3)
            )
        base_group_id = base_stranger_id + num_strangers
        room_rows = []
        member_rows = []
        for g in range(num_groups):
            gid = base_group_id + g
            guname = f"group_perf_{g}@chatroom"
            contact_rows.append((gid, guname, "", "", f"Group {g}", "", 2))
            room_rows.append((gid, guname, "wxid_self"))
            member_rows.append((gid, 1))
            for k in range(200):
                member_rows.append((gid, base_stranger_id + g * 200 + k))
            for k in range(20):
                member_rows.append((gid, base_dm_id + (g * 20 + k) % num_dm))

        cdb.executemany("INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?, ?);", contact_rows)
        cdb.executemany("INSERT INTO chat_room VALUES(?, ?, ?);", room_rows)
        cdb.executemany("INSERT INTO chatroom_member VALUES(?, ?);", member_rows)
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute("PRAGMA synchronous = OFF;")
        sdb.execute("PRAGMA journal_mode = OFF;")
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        sess_rows = [
            (f"wxid_dm_{i:04d}", 1, 0, "ok", now_ts - i * 3600, f"wxid_dm_{i:04d}")
            for i in range(num_dm)
        ]
        sess_rows.extend(
            [
                ("gh_bench_official", 1, 0, "push", now_ts - 10, "gh_bench_official"),
                ("123456@openim", 1, 0, "openim", now_ts - 20, "123456@openim"),
                ("filehelper", 1, 0, "file", now_ts - 30, "filehelper"),
            ]
        )
        sdb.executemany("INSERT INTO SessionTable VALUES(?, ?, ?, ?, ?, ?);", sess_rows)
        sdb.commit()

    for shard_idx in range(3):
        with contextlib.closing(sqlite3.connect(msg_dir / f"message_{shard_idx}.db")) as mdb, mdb:
            mdb.execute("PRAGMA synchronous = OFF;")
            mdb.execute("PRAGMA journal_mode = OFF;")
            mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
            mdb.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - (3 - shard_idx) * 30 * 86400,))
            mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
            n2i = [(1, "wxid_self", 0)] + [
                (i + 2, f"wxid_dm_{i:04d}", 0) for i in range(num_dm)
            ]
            mdb.executemany(
                "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, ?);", n2i
            )
            for i in range(num_dm):
                uname = f"wxid_dm_{i:04d}"
                tbl = md5_table(uname)
                mdb.execute(_MSG_DDL.format(tbl=tbl))
                mdb.execute(f'CREATE INDEX "idx_{tbl}_ct" ON "{tbl}"(create_time);')
                base_ct = now_ts - i * 3600 - (2 - shard_idx) * 30 * 86400
                rows = [
                    (
                        m + 1,
                        shard_idx * 1_000_000 + i * 1000 + m + 1,
                        ((6 << 32) | 49)
                        if m == 0
                        else (((2000 << 32) | 49) if m == 1 else (((5 << 32) | 49) if m == 2 else 1)),
                        m + 1,
                        (i + 2) if (m % 2 == 0) else 1,
                        base_ct - m * 60,
                        3 if (m % 2 == 0) else 2,
                        "",
                        "https://example.com/a" if m == 3 else "hello",
                        None,
                        0,
                        0,
                    )
                    for m in range(msgs_per_shard)
                ]
                mdb.executemany(
                    f'INSERT INTO "{tbl}" VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);',
                    rows,
                )
            mdb.commit()

    reader = HistoryReader(db_dir)
    try:
        # Warm connection pool and Name2Id cache once, then verify bounded query complexity
        # (machine-speed-independent in CI; real wall-clock <500ms gated via CHATVAULT_RUN_PERF_BENCHMARKS=1).
        analyzer = RelationshipAnalyzer(reader, self_wxid="wxid_self")
        conn = reader.shards.get_connection()
        reader.sender.reload_if_changed()
        run_wall_clock = os.environ.get("CHATVAULT_RUN_PERF_BENCHMARKS") == "1"
        total_dm_tables = num_dm * 3  # 3 shards x 1,000 DM contacts = 3,000 Msg_* tables

        def _trace_analyze(sort_by: str):
            sqls: list[str] = []
            conn.set_trace_callback(sqls.append)
            try:
                t0 = time.perf_counter()
                res = analyzer.analyze(sort_by=sort_by, limit=50, now_ts=now_ts)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
            finally:
                conn.set_trace_callback(None)
            msg_scans = [s for s in sqls if "Msg_" in s]
            fallback_scans = [s for s in msg_scans if "WCDB_CT_message_content" in s]
            return res, elapsed_ms, msg_scans, fallback_scans

        result, recency_ms, recency_scans, recency_fallbacks = _trace_analyze("recency")

        assert result["total"] == num_dm
        assert result["returned"] == 50
        assert result["contacts"][0]["username"] == "wxid_dm_0000"
        assert result["contacts"][0]["artifacts"]["files"]["count"] == 3
        assert result["contacts"][0]["artifacts"]["transfers"]["count"] == 3
        assert result["contacts"][0]["artifacts"]["links"]["count"] == 6
        assert len(recency_fallbacks) == 0, f"Unexpected fallback content fetches: {len(recency_fallbacks)}"
        assert len(recency_scans) <= 450 < total_dm_tables, (
            f"Expected shortlisted recency scan <=450 of {total_dm_tables} tables, ran {len(recency_scans)}"
        )
        if run_wall_clock:
            assert recency_ms < 500.0, f"Expected recency <500ms, took {recency_ms:.1f}ms"

        dormant_res, dormant_ms, dormant_scans, dormant_fallbacks = _trace_analyze("dormant")

        assert dormant_res["total"] == num_dm
        assert dormant_res["returned"] == 50
        assert dormant_res["contacts"][0]["dormant"] is True
        assert len(dormant_fallbacks) == 0, f"Unexpected fallback content fetches: {len(dormant_fallbacks)}"
        assert len(dormant_scans) <= 450 < total_dm_tables, (
            f"Expected shortlisted dormant scan <=450 of {total_dm_tables} tables, ran {len(dormant_scans)}"
        )
        if run_wall_clock:
            assert dormant_ms < 500.0, f"Expected dormant <500ms, took {dormant_ms:.1f}ms"
    finally:
        reader.close()


def test_shortlist_equivalence_across_all_sort_modes(tmp_path: Path) -> None:
    """Small limit (shortlist path) must match full limit (non-shortlist path) across all 4 sort_by modes,
    including 300+ contacts tied on shared_groups with older contacts having higher total_messages,
    system-message count inflation, and 0-shared-group tie boundaries."""
    now_ts = 1_760_000_000
    day = 86400
    db_dir = tmp_path / "shortlist_equiv"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    for d in (msg_dir, contact_dir, session_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 310 contacts total (> shortlist_cap=60 and > shortlist_cap+200=260 for limit=10):
    # - 2 contacts with 2 shared groups
    # - 290 contacts tied on 1 shared group, where:
    #   * 65 newest contacts have 40 system msgs + 1 real msg (est_count=41, total_messages=1)
    #   * 220 middle contacts have 2..5 real msgs and recent timestamps
    #   * 5 oldest contacts (120..200d ago) have the highest real total_messages (25..35)
    # - 18 contacts with 0 shared groups
    # Plus a separate 100-contact tag cohort ("ZeroPool") where 2 contacts have 1 shared group
    # and 98 contacts tie on 0 shared groups (boundary_groups == 0), with oldest having highest volume.
    contacts_spec = []
    # 2 contacts with 2 shared groups
    for j in range(2):
        contacts_spec.append(
            (f"wxid_user_g2_{j:03d}", "Main", 2, 12 + j * 5, 0, now_ts - (15 + j * 40) * day)
        )

    # 65 contacts with 1 shared group and heavy system-message inflation (est_count > total_messages)
    for j in range(65):
        contacts_spec.append(
            (f"wxid_user_g1_sys_{j:03d}", "Main", 1, 1, 40, now_ts - (j + 1) * 3600)
        )

    # 220 contacts with 1 shared group, recent timestamps, small real message counts (2..5)
    for j in range(220):
        contacts_spec.append(
            (f"wxid_user_g1_low_{j:03d}", "Main", 1, 2 + (j % 4), 0, now_ts - (70 + j) * 3600)
        )

    # 5 contacts with 1 shared group, VERY OLD timestamps, HIGHEST real message counts (25..35)
    for j in range(5):
        contacts_spec.append(
            (
                f"wxid_user_g1_high_{j:03d}",
                "Main",
                1,
                25 + j * 2,
                0,
                now_ts - (120 + j * 20) * day,
            )
        )

    # 18 contacts with 0 shared groups in Main
    for j in range(18):
        contacts_spec.append(
            (f"wxid_user_g0_{j:03d}", "Main", 0, 1 + j, 0, now_ts - (10 + j * 5) * day)
        )

    # 100 contacts in ZeroPool: 2 with 1 group, 98 with 0 groups (oldest has highest count)
    for j in range(2):
        contacts_spec.append(
            (f"wxid_user_zp_g1_{j:03d}", "ZeroPool", 1, 3 + j, 0, now_ts - (5 + j) * day)
        )
    for j in range(95):
        contacts_spec.append(
            (
                f"wxid_user_zp_g0_low_{j:03d}",
                "ZeroPool",
                0,
                1 + (j % 3),
                0,
                now_ts - (j + 1) * 1800,
            )
        )
    for j in range(3):
        contacts_spec.append(
            (
                f"wxid_user_zp_g0_high_{j:03d}",
                "ZeroPool",
                0,
                30 + j * 3,
                0,
                now_ts - (150 + j * 10) * day,
            )
        )

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute("PRAGMA synchronous = OFF;")
        cdb.execute("PRAGMA journal_mode = OFF;")
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT, local_type INT);"
        )
        cdb.execute("CREATE TABLE chat_room(id INT PRIMARY KEY, username TEXT, owner TEXT);")
        cdb.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")

        c_rows = [
            (1, "wxid_self", "", "Me", "Self", "", 1),
            (2, "group_a@chatroom", "", "", "Group A", "", 2),
            (3, "group_b@chatroom", "", "", "Group B", "", 2),
        ]
        m_rows = [(100, 1), (101, 1)]
        for offset, (uname, tag, n_groups, _real, _sys, _ts) in enumerate(contacts_spec):
            cid = 10 + offset
            c_rows.append((cid, uname, "", uname, uname, tag, 1))
            if n_groups >= 1:
                m_rows.append((100, cid))
            if n_groups >= 2:
                m_rows.append((101, cid))

        cdb.executemany("INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?, ?);", c_rows)
        cdb.execute("INSERT INTO chat_room VALUES(100, 'group_a@chatroom', 'wxid_self');")
        cdb.execute("INSERT INTO chat_room VALUES(101, 'group_b@chatroom', 'wxid_self');")
        cdb.executemany("INSERT INTO chatroom_member VALUES(?, ?);", m_rows)
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute("PRAGMA synchronous = OFF;")
        sdb.execute("PRAGMA journal_mode = OFF;")
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        s_rows = [
            ("group_a@chatroom", 2, 0, "ok", now_ts - 100, "wxid_self"),
            ("group_b@chatroom", 2, 0, "ok", now_ts - 200, "wxid_self"),
        ] + [(u, 1, 0, "msg", ts, u) for u, _t, _g, _r, _s, ts in contacts_spec]
        sdb.executemany("INSERT INTO SessionTable VALUES(?, ?, ?, ?, ?, ?);", s_rows)
        sdb.commit()

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as mdb, mdb:
        mdb.execute("PRAGMA synchronous = OFF;")
        mdb.execute("PRAGMA journal_mode = OFF;")
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
        mdb.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - 300 * day,))
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        n2i = [(1, "wxid_self", 0)] + [
            (10 + offset, spec[0], 0) for offset, spec in enumerate(contacts_spec)
        ]
        mdb.executemany(
            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, ?);", n2i
        )
        for offset, (uname, _tag, _g, real_cnt, sys_cnt, last_ts) in enumerate(contacts_spec):
            tbl = md5_table(uname)
            mdb.execute(_MSG_DDL.format(tbl=tbl))
            rid = 10 + offset
            rows = []
            for m in range(real_cnt):
                rows.append(
                    (
                        m + 1,
                        offset * 1000 + m + 1,
                        1,
                        m + 1,
                        rid if (m % 2 == 0) else 1,
                        last_ts - m * 10,
                        3 if (m % 2 == 0) else 2,
                        "",
                        "hello",
                        None,
                        0,
                        0,
                    )
                )
            for s in range(sys_cnt):
                rows.append(
                    (
                        real_cnt + s + 1,
                        offset * 1000 + 500 + s + 1,
                        10000,
                        real_cnt + s + 1,
                        rid,
                        last_ts - (real_cnt + s) * 10,
                        4,
                        "",
                        "System notice",
                        None,
                        0,
                        0,
                    )
                )
            mdb.executemany(
                f'INSERT INTO "{tbl}" VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);', rows
            )
        mdb.commit()

    reader = HistoryReader(db_dir)
    try:
        analyzer = RelationshipAnalyzer(reader, self_wxid="wxid_self")

        # Compare small limit (shortlist) vs full limit (no shortlist) across ALL FOUR sort_by modes
        for mode in ("recency", "volume", "dormant", "shared_groups"):
            short_res = analyzer.analyze(tag="Main", sort_by=mode, limit=10, now_ts=now_ts)
            full_res = analyzer.analyze(tag="Main", sort_by=mode, limit=500, now_ts=now_ts)
            assert short_res["total"] == full_res["total"] == 310
            assert short_res["contacts"] == full_res["contacts"][:10], (
                f"Shortlist mismatch for sort_by={mode!r}: "
                f"{[c['username'] for c in short_res['contacts']]} != "
                f"{[c['username'] for c in full_res['contacts'][:10]]}"
            )

        # Explicitly verify the oldest, highest-volume 1-group contacts appear right after the 2-group contacts
        sg_res = analyzer.analyze(tag="Main", sort_by="shared_groups", limit=10, now_ts=now_ts)
        sg_users = [c["username"] for c in sg_res["contacts"]]
        assert sg_users[:7] == [
            "wxid_user_g2_001",
            "wxid_user_g2_000",
            "wxid_user_g1_high_004",
            "wxid_user_g1_high_003",
            "wxid_user_g1_high_002",
            "wxid_user_g1_high_001",
            "wxid_user_g1_high_000",
        ]

        # Also verify boundary_groups == 0 tie-breaking on shared_groups (shortlist vs full)
        zp_short = analyzer.analyze(tag="ZeroPool", sort_by="shared_groups", limit=10, now_ts=now_ts)
        zp_full = analyzer.analyze(tag="ZeroPool", sort_by="shared_groups", limit=500, now_ts=now_ts)
        assert zp_short["total"] == zp_full["total"] == 100
        assert zp_short["contacts"] == zp_full["contacts"][:10]
        assert [c["username"] for c in zp_short["contacts"][:5]] == [
            "wxid_user_zp_g1_001",
            "wxid_user_zp_g1_000",
            "wxid_user_zp_g0_high_002",
            "wxid_user_zp_g0_high_001",
            "wxid_user_zp_g0_high_000",
        ]
    finally:
        reader.close()


def test_between_excludes_label_only_privacy_tag_comention_sender(tmp_path: Path) -> None:
    """A third-party sender excluded solely via contact_label / label_id_list must not inflate co_mention_count."""
    now_ts = 1_760_000_000
    day = 86400
    db_dir = tmp_path / "label_only_comention"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    for d in (msg_dir, contact_dir, session_dir):
        d.mkdir(parents=True, exist_ok=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact_label(label_id_ INT PRIMARY KEY, label_name_ TEXT);")
        cdb.execute("INSERT INTO contact_label VALUES(9, 'PrivateLabel');")
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT, label_id_list TEXT, local_type INT);"
        )
        cdb.execute("CREATE TABLE chat_room(id INT PRIMARY KEY, username TEXT, owner TEXT);")
        cdb.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")

        cdb.executemany(
            "INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?, ?, ?);",
            [
                (1, "wxid_self", "", "Me", "Self", "", "", 1),
                (2, "wxid_alice", "", "Alice", "Alice", "", "", 1),
                (3, "wxid_bob", "", "Bob", "Bob", "", "", 1),
                # Excluded ONLY via label_id_list=9 (tags column is intentionally empty!)
                (4, "wxid_user_label_priv", "", "Labeled Person", "Labeled", "", "9", 1),
                (5, "group_pub@chatroom", "", "", "Public Group", "", "", 2),
            ],
        )
        cdb.execute("INSERT INTO chat_room VALUES(100, 'group_pub@chatroom', 'wxid_self');")
        for mid in (1, 2, 3, 4):
            cdb.execute("INSERT INTO chatroom_member VALUES(100, ?);", (mid,))
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        sdb.execute(
            "INSERT INTO SessionTable VALUES('group_pub@chatroom', 2, 0, 'hi', ?, 'wxid_alice');",
            (now_ts - day,),
        )
        sdb.commit()

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
        mdb.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - 10 * day,))
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        mdb.executemany(
            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 0);",
            [(1, "wxid_self"), (2, "wxid_alice"), (3, "wxid_bob"), (4, "wxid_user_label_priv")],
        )
        tbl = md5_table("group_pub@chatroom")
        mdb.execute(_MSG_DDL.format(tbl=tbl))
        base_ts = (now_ts - day) // 3600 * 3600 + 60
        mdb.executemany(
            f'INSERT INTO "{tbl}" VALUES(?, ?, 1, ?, ?, ?, 3, ?, ?, NULL, 0, 0);',
            [
                (
                    1,
                    8001,
                    1,
                    2,
                    base_ts,
                    "<msgsource><atuserlist>wxid_bob</atuserlist></msgsource>",
                    "@Bob sync?",
                ),
                (
                    2,
                    8002,
                    2,
                    4,
                    base_ts + 60,
                    "<msgsource><atuserlist>wxid_alice,wxid_bob</atuserlist></msgsource>",
                    "@Alice @Bob private third-party mention",
                ),
            ],
        )
        mdb.commit()

    reader = HistoryReader(db_dir)
    try:
        open_res = RelationshipAnalyzer(reader, self_wxid="wxid_self").analyze(
            between=["wxid_alice", "wxid_bob"], now_ts=now_ts
        )
        assert open_res["found"] is True
        assert open_res["co_mention_count"] == 2

        policy = PrivacyPolicy(excluded_tags=("PrivateLabel",))
        guarded_res = RelationshipAnalyzer(
            reader, self_wxid="wxid_self", privacy_policy=policy
        ).analyze(between=["wxid_alice", "wxid_bob"], now_ts=now_ts)
        assert guarded_res["found"] is True
        assert guarded_res["co_mention_count"] == 1
        assert guarded_res["mutual_groups"][0]["co_mention_count"] == 1
        # Also verify member_count excludes wxid_user_label_priv (4 -> 3)
        assert guarded_res["mutual_groups"][0]["member_count"] == 3
    finally:
        reader.close()

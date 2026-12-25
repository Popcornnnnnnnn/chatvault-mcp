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


def test_relationships_performance_under_500ms(tmp_path: Path) -> None:
    """Direct SQL aggregation across 3 shards, 60 contacts, 15 groups, and 6,000 messages runs < 500 ms."""
    db_dir = tmp_path / "perf_dec"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    for d in (msg_dir, contact_dir, session_dir):
        d.mkdir(parents=True, exist_ok=True)

    now_ts = 1_760_000_000
    num_contacts = 60
    num_groups = 15
    msgs_per_contact = 100  # 6,000 messages total spread across 3 shards

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, "
            "remark TEXT, nick_name TEXT, tags TEXT);"
        )
        cdb.execute("CREATE TABLE chat_room(id INT PRIMARY KEY, username TEXT, owner TEXT);")
        cdb.execute("CREATE TABLE chatroom_member(room_id INT, member_id INT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_self', '', 'Me', 'Self', '');")
        for i in range(num_contacts):
            tag = "VIP" if i % 4 == 0 else "Peer"
            cdb.execute(
                "INSERT INTO contact VALUES(?, ?, '', ?, ?, ?);",
                (i + 2, f"wxid_user_{i:03d}", f"User {i}", f"Nick {i}", tag),
            )
        for g in range(num_groups):
            gid = 1000 + g
            guname = f"group_perf_{g}@chatroom"
            cdb.execute("INSERT INTO contact VALUES(?, ?, '', '', ?, '');", (gid, guname, f"Group {g}"))
            cdb.execute("INSERT INTO chat_room VALUES(?, ?, 'wxid_self');", (gid, guname))
            cdb.execute("INSERT INTO chatroom_member VALUES(?, 1);", (gid,))
            for i in range(g, num_contacts, 5):
                cdb.execute("INSERT INTO chatroom_member VALUES(?, ?);", (gid, i + 2))
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        for i in range(num_contacts):
            sdb.execute(
                "INSERT INTO SessionTable VALUES(?, 1, 0, 'ok', ?, ?);",
                (f"wxid_user_{i:03d}", now_ts - i * 86400, f"wxid_user_{i:03d}"),
            )
        sdb.commit()

    for shard_idx in range(3):
        with contextlib.closing(sqlite3.connect(msg_dir / f"message_{shard_idx}.db")) as mdb, mdb:
            mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
            mdb.execute("INSERT INTO TimeStamp VALUES(?);", (now_ts - (3 - shard_idx) * 30 * 86400,))
            mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
            mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_self', 0);")
            for i in range(num_contacts):
                mdb.execute(
                    "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 0);",
                    (i + 2, f"wxid_user_{i:03d}"),
                )
            for i in range(num_contacts):
                uname = f"wxid_user_{i:03d}"
                tbl = md5_table(uname)
                mdb.execute(_MSG_DDL.format(tbl=tbl))
                mdb.execute(f'CREATE INDEX "idx_{tbl}_ct" ON "{tbl}"(create_time);')
                base_ct = now_ts - i * 86400 - (2 - shard_idx) * 30 * 86400
                rows = []
                chunk = msgs_per_contact // 3 + (1 if shard_idx == 0 else 0)
                for m in range(chunk):
                    is_in = (m % 2 == 0)
                    sender_id = (i + 2) if is_in else 1
                    status = 3 if is_in else 2
                    local_type = ((6 << 32) | 49) if m == 0 else 1
                    content = "https://example.com/a" if m == 1 else "hello"
                    rows.append(
                        (
                            m + 1,
                            shard_idx * 100000 + i * 1000 + m + 1,
                            local_type,
                            m + 1,
                            sender_id,
                            base_ct - m * 60,
                            status,
                            "",
                            content,
                            None,
                            0,
                            0,
                        )
                    )
                mdb.executemany(
                    f'INSERT INTO "{tbl}" VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);',
                    rows,
                )
            mdb.commit()

    reader = HistoryReader(db_dir)
    try:
        # Warm connection pool once, then measure analytics query latency
        analyzer = RelationshipAnalyzer(reader, self_wxid="wxid_self")
        _ = reader.shards.get_connection()

        t0 = time.perf_counter()
        result = analyzer.analyze(limit=50, now_ts=now_ts)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert result["total"] == num_contacts
        assert result["returned"] == 50
        assert elapsed_ms < 500.0, f"Expected <500ms, took {elapsed_ms:.1f}ms"
    finally:
        reader.close()

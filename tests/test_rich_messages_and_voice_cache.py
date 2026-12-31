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

"""Tests for rich appmsg metadata (19/33/36/62/87/2000/2001) and cached voice transcripts."""
from __future__ import annotations

import contextlib
from pathlib import Path
import sqlite3

import pytest

from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.privacy import PrivacyPolicy, redact_message

from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.reader import HistoryReader, extract_voice_transcript
from chatvault_mcp.db.shards import md5_table


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_len_delim(field_no: int, payload: bytes) -> bytes:
    tag = (field_no << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(payload)) + payload


def _build_voice_packed_info(transcript: str, status: int = 2) -> bytes:
    f1 = _encode_varint((1 << 3) | 0) + _encode_varint(14)
    sub = (
        _encode_varint((1 << 3) | 0)
        + _encode_varint(status)
        + _encode_len_delim(2, transcript.encode("utf-8"))
    )
    f5 = _encode_len_delim(5, sub)
    return f1 + f5


def test_extract_voice_transcript_protobuf():
    blob = _build_voice_packed_info("Meeting at 3pm tomorrow to finalize the design")
    assert extract_voice_transcript(blob) == "Meeting at 3pm tomorrow to finalize the design"
    assert extract_voice_transcript(_build_voice_packed_info("", status=0)) is None
    assert extract_voice_transcript(b"") is None
    assert extract_voice_transcript(None) is None
    assert extract_voice_transcript(b"\xff\xff\xff") is None


def test_format_merged_forward_mini_program_transfer_red_packet_announcement_pat():
    # 1. sub=19 merged forward
    mf_xml = """<msg><appmsg><type>19</type><title>Team Chat History</title><des>Alice: see notes</des>
    <recorditem><![CDATA[<recordinfo><datalist>
      <dataitem datatype="1"><sourcename>Alice</sourcename><sourcetime>2026-12-01 10:00</sourcetime><datadesc>Bring printed slides</datadesc></dataitem>
      <dataitem datatype="1"><sourcename>Bob</sourcename><sourcetime>2026-12-01 10:01</sourcetime><datadesc>Got it</datadesc></dataitem>
    </datalist></recordinfo>]]></recorditem></appmsg></msg>"""
    mf = format_message_for_agent(mf_xml, 49, 19)
    assert mf["kind"] == "merged_forward"
    assert mf["item_count"] == 2
    assert len(mf["forwarded_items"]) == 2
    assert mf["forwarded_items"][0]["text"] == "Bring printed slides"
    assert "Bring printed slides" in mf["text"]

    # 2. sub=2000 transfer structured metadata (preserves existing summary text)
    tr_xml = """<msg><appmsg><type>2000</type><title>Transfer</title>
    <wcpayinfo><paysubtype>3</paysubtype><feedesc>¥88.50</feedesc><pay_memo>Supplies</pay_memo>
    <transferid>tx_001</transferid><transcationid>tr_002</transcationid></wcpayinfo></appmsg></msg>"""
    tr = format_message_for_agent(tr_xml, 49, 2000)
    assert tr["kind"] == "transfer_or_red_packet"
    assert tr["transfer"]["amount"] == "¥88.50"
    assert tr["transfer"]["status"] == "已收款"
    assert tr["transfer"]["memo"] == "Supplies"

    # 3. sub=2001 red packet structured metadata
    rp_xml = """<msg><appmsg><type>2001</type><title>Red Packet</title>
    <wcpayinfo><sendertitle>Best wishes</sendertitle><receivertitle>Best wishes</receivertitle>
    <receiverdes>Claim packet</receiverdes><paymsgid>hb_001</paymsgid></wcpayinfo></appmsg></msg>"""
    rp = format_message_for_agent(rp_xml, 49, 2001)
    assert rp["kind"] == "transfer_or_red_packet"
    assert rp["red_packet"]["title"] == "Best wishes"

    # 4. sub=33 mini-program with appid/pagepath/username
    mp_xml = """<msg><appmsg><type>33</type><title>Signup Form</title><sourcedisplayname>FormApp</sourcedisplayname>
    <weappinfo><appid>wx_test_app_id</appid><username>gh_mini_demo@app</username>
    <pagepath>pages/form/index.html?token=DROP_ME&amp;id=9</pagepath></weappinfo></appmsg></msg>"""
    mp = format_message_for_agent(mp_xml, 49, 33)
    assert mp["kind"] == "mini_program"
    assert mp["mini_program"]["appid"] == "wx_test_app_id"
    assert mp["mini_program"]["username"] == "gh_mini_demo@app"
    assert mp["mini_program"]["pagepath"] == "pages/form/index.html"
    assert "DROP_ME" not in str(mp)

    # 5. sub=87 group announcement with textannouncement & announcement_id
    ann_xml = """<msg><appmsg><type>87</type><announcement_id>ann_42</announcement_id>
    <textannouncement>Submit expenses by Friday</textannouncement></appmsg></msg>"""
    ann = format_message_for_agent(ann_xml, 49, 87)
    assert ann["kind"] == "group_announcement"
    assert ann["announcement"]["announcement_id"] == "ann_42"
    assert "Submit expenses by Friday" in ann["text"]


@pytest.fixture
def db_root(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHATVAULT_MCP_AUTO_SYNC", "0")
    db_root = tmp_path / "decrypted"
    msg_dir = db_root / "message"
    contact_dir = db_root / "contact"
    general_dir = db_root / "general"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    general_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute("CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT UNIQUE, alias TEXT, remark TEXT, nick_name TEXT);")
        db.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', '', 'Alice');")
        db.execute("INSERT INTO contact VALUES(2, 'wxid_bob', '', '', 'Bob');")
        db.commit()

    with contextlib.closing(sqlite3.connect(general_dir / "general.db")) as gdb, gdb:
        gdb.execute(
            "CREATE TABLE transferTable(transfer_id TEXT, transcation_id TEXT, message_server_id INT, second_message_server_id INT, session_name TEXT, pay_sub_type INT, pay_receiver TEXT, pay_payer TEXT, begin_transfer_time INT, last_modified_time INT);"
        )
        gdb.execute(
            "INSERT INTO transferTable VALUES('tx1', 'tr1', 5002, 0, 'wxid_alice', 3, 'wxid_bob', 'wxid_alice', 1733300000, 1733300060);"
        )
        gdb.execute(
            "CREATE TABLE redEnvelopeTable(message_server_id INT, session_name TEXT, sender_user_name TEXT, native_url TEXT, send_id TEXT, scene_id INT, hb_status INT, hb_type INT, receive_status INT);"
        )
        gdb.execute(
            "INSERT INTO redEnvelopeTable VALUES(5003, 'wxid_alice', 'wxid_alice', '', 's1', 1, 2, 1, 1);"
        )
        gdb.commit()

    tname = md5_table("wxid_alice")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1733300500);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
        db.execute(
            f"""
            CREATE TABLE "{tname}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT, packed_info_data BLOB,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
            """
        )
        db.execute(
            f'INSERT INTO "{tname}" VALUES(1, 5001, 34, 1, 1, 1733300100, 2, "", ?, NULL, ?, 0, 0);',
            ('<msg><voicemsg voicelength="5200" /></msg>', _build_voice_packed_info("The copy shop downstairs is closed")),
        )
        db.execute(
            f'INSERT INTO "{tname}" VALUES(2, 5002, ?, 2, 1, 1733300200, 2, "", ?, NULL, NULL, 0, 0);',
            (
                (2000 << 32) | 49,
                "<msg><appmsg><type>2000</type><wcpayinfo><paysubtype>1</paysubtype><feedesc>¥25.00</feedesc></wcpayinfo></appmsg></msg>",
            ),
        )
        db.execute(
            f'INSERT INTO "{tname}" VALUES(3, 5003, ?, 3, 1, 1733300300, 2, "", ?, NULL, NULL, 0, 0);',
            (
                (2001 << 32) | 49,
                "<msg><appmsg><type>2001</type><wcpayinfo><sendertitle>Thanks</sendertitle></wcpayinfo></appmsg></msg>",
            ),
        )
        db.commit()

    return db_root


def test_reader_surfaces_voice_transcript_and_general_payment_status(db_root):
    with HistoryReader(db_root) as reader:
        res = reader.get_messages("wxid_alice", compact=True)
        assert res["count"] == 3
        m_voice, m_transfer, m_rp = res["messages"]
        assert m_voice["voice_transcript"] == "The copy shop downstairs is closed"
        assert "copy shop downstairs" in m_voice["content"]
        assert m_transfer["transfer"]["status"] == "已收款"
        assert m_transfer["transfer"]["receiver"] == "Bob"
        assert m_rp["red_packet"]["status"] == "已领取"

        # Searching finds voice messages via cached transcript
        hits = reader.search_messages("copy shop downstairs", compact=True)
        assert len(hits) == 1
        assert hits[0]["server_id"] == 5001
        assert hits[0]["voice_transcript"] == "The copy shop downstairs is closed"


def test_invalid_or_ambiguous_voice_cache_is_ignored():
    good = _build_voice_packed_info("cached")
    for bad in (good + b"\x80", good + good, b"\x00\x00" + good, b"\x08" + b"\xff" * 9 + b"\x02" + good,
                _encode_len_delim(5, b"\x12\x01\xff"), _encode_len_delim(5, b"\x12\x01x\x0d"),
                _encode_len_delim(5, b"\x12\xff\x7f"), _build_voice_packed_info("x" * 70000)):
        assert extract_voice_transcript(bad) is None


def test_hidden_forward_cannot_keep_its_items_or_count():
    from chatvault_mcp.db.reader import _apply_compact_formatting

    xml = """<msg><appmsg><type>19</type><recorditem><recordinfo><datalist>
    <dataitem><sourcename>Twin</sourcename><sourceusername>actor</sourceusername>
    <datadesc>privateword</datadesc></dataitem></datalist></recordinfo></recorditem></appmsg></msg>"""
    msg = {"type": 49, "sub_type": 19, "sender_wxid": "other"}
    _apply_compact_formatting(msg, xml, 49, 19, "other")
    meta = {k: {"username": k, "nick_name": "Twin"} for k in ("actor", "other_id")}
    for excluded in ("actor", "Twin"):
        policy = PrivacyPolicy(excluded_contacts=(excluded,))
        clean = policy.filter_message(msg, meta)
        assert "forwarded_items" not in clean and "item_count" not in clean
        assert "privateword" not in str(clean)
        assert policy.filter_message(msg, meta, query="privateword") is None
    visible = PrivacyPolicy(excluded_contacts=("other_id",)).filter_message(msg, meta)
    assert visible["forwarded_items"][0]["text"] == "privateword"


def test_voice_cache_across_mixed_shards_and_search_paths(db_root):
    session = "wxid_alice"
    table = md5_table(session)
    with contextlib.closing(sqlite3.connect(db_root / "message/message_1.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT)")
        db.execute(f"""CREATE TABLE {table}(local_id INT, server_id INT, local_type INT, sort_seq INT,
            real_sender_id INT, create_time INT, status INT, source TEXT, message_content TEXT,
            compress_content TEXT, WCDB_CT_message_content INT, WCDB_CT_source INT)""")
    with HistoryReader(db_root) as reader:
        assert reader.get_context(session, server_id=5002)["messages"][0]["voice_transcript"]
        assert reader.fetch_message_keyset_batch(session)[0][0][1]["voice_transcript"]
        hits = TimelineReader(reader).query_timeline(session=session, query="copy shop")["messages"]
        assert [m["server_id"] for m in hits] == [5001]
        index = MultimodalIndex(db_root)
        index.index_chats(reader, session=session)
        assert index.search("downstairs", kind="chat")["total"] == 1


def test_transfer_parties_hidden_in_raw_compact_and_timeline(db_root):
    policy = PrivacyPolicy(excluded_contacts=("wxid_bob",))
    with HistoryReader(db_root) as reader:
        for compact in (True, False):
            rows = reader.search_messages("25.00", compact=compact)
            assert len(rows) == 1
            assert policy.filter_message(rows[0], query="25.00") is None
        assert not TimelineReader(reader, policy).query_timeline(session="wxid_alice", query="25.00")["messages"]


def test_redact_and_spotlight_nested_metadata():
    from chatvault_mcp.mcp.spotlighting import apply_spotlighting

    text = "private@example.org"
    msg = {"voice_transcript": text, "forwarded_items": [{"items": [{"text": text}]}],
           "pat": {"suffix": text}, "transfer": {"memo": text}, "mini_program": {"pagepath": text},
           "announcement": {"text": text}, "red_packet": {"receiver_title": text}}
    assert text not in str(redact_message(msg)[0])
    marked = apply_spotlighting(msg, mode="delimited")
    for field in ("voice_transcript", "text", "suffix", "memo", "pagepath", "receiver_title"):
        assert field in marked["spotlighting"]["untrusted_fields"]


def test_voice_cache_changes_behind_index_cursor(db_root):
    session = "wxid_alice"
    index = MultimodalIndex(db_root)
    with HistoryReader(db_root) as reader:
        index.index_chats(reader, session=session)
        for blob, expected in [(_build_voice_packed_info("updatedcache"), 1), (None, 0)]:
            with contextlib.closing(sqlite3.connect(db_root / "message/message_0.db")) as db, db:
                db.execute(f"UPDATE {md5_table(session)} SET packed_info_data=? WHERE local_type=34", (blob,))
            index.index_chats(reader, session=session)
            assert index.search("updatedcache", kind="chat")["total"] == expected
            assert index.search("downstairs", kind="chat")["total"] == 0


def test_payment_snapshot_retries_once_after_wal_commit(db_root, monkeypatch):
    with HistoryReader(db_root) as reader, contextlib.closing(sqlite3.connect(reader.general_db)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        load = reader._load_payments
        reads = 0

        def change_during_first_page():
            nonlocal reads
            reads += 1
            rows = load()
            if reads == 1:
                with writer:
                    writer.execute("UPDATE transferTable SET pay_sub_type=4")
                    writer.execute("UPDATE redEnvelopeTable SET receive_status=2")
            return rows

        monkeypatch.setattr(reader, "_load_payments", change_during_first_page)
        _, transfer, packet = reader.get_messages("wxid_alice", compact=True)["messages"]
        assert (reads, transfer["transfer"]["pay_sub_type"], packet["red_packet"]["receive_status"]) == (2, 4, 2)
        with writer:
            writer.execute("UPDATE transferTable SET session_name='other'")
        assert reader.get_messages("wxid_alice", compact=True)["messages"][1]["transfer"]["pay_sub_type"] == 1


def test_voice_search_and_hidden_payment_across_entrypoints(db_root, tmp_path):
    import json
    from click.testing import CliRunner
    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.cli import main
    from chatvault_mcp.config import load_config
    from chatvault_mcp.mcp.server import create_mcp_server
    from tests.conftest import TEST_API_TOKEN, authenticated_api_client

    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "decrypted_dir": str(db_root), "db_dir": str(tmp_path / "raw"), "wxid": "wxid_self",
        "keys_file": str(tmp_path / "keys.json"), "excluded_contacts": ["wxid_bob"],
    }))
    cfg = load_config(config)
    with HistoryReader(db_root) as reader, authenticated_api_client(
        create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
    ) as client:
        MultimodalIndex(db_root).index_chats(reader)
        server = create_mcp_server(config=cfg, reader=reader, core_only=True, read_only=True)
        for query, expected in [("downstairs", 1), ("25.00", 0)]:
            resp = client.get("/api/search", params={"q": query})
            assert resp.status_code == 200 and len(resp.json()) == expected
            page = server.call_tool_sync("wechat_core_search_all", {"query": query, "include_index": True})
            assert len(page["index_results"]) == page["matches"] == expected
            assert not page["has_more"]
            if expected:
                assert "voice_transcript" in page["spotlighting"]["untrusted_fields"]
            result = CliRunner().invoke(main, ["find", query, "--json", "-c", str(config)])
            assert result.exit_code == 0 and len(json.loads(result.output)["chats"]) == expected


def test_shadow_cannot_skip_transcript_only_hits(db_root):
    session = "wxid_alice"
    with contextlib.closing(sqlite3.connect(db_root / "message/message_fts.db")) as db, db:
        db.execute("CREATE TABLE name2id(username TEXT)")
        db.execute("INSERT INTO name2id VALUES(?)", (session,))
        db.execute("CREATE TABLE message_fts_v4_0_content(c0 TEXT, c1 INT, c2 INT, c4 INT, c6 INT)")
        db.execute("ATTACH DATABASE ? AS source", (str(db_root / "message/message_0.db"),))
        db.execute(f"""INSERT INTO message_fts_v4_0_content SELECT message_content,local_id,sort_seq,1,create_time
                       FROM source.{md5_table(session)}""")
    with HistoryReader(db_root) as reader:
        reader.search_messages("unmatched")
        statements = []
        reader.shards.get_connection().set_trace_callback(statements.append)
        for compact in (False, True):
            assert [m["server_id"] for m in reader.search_messages("downstairs", compact=compact)] == [5001]
        assert any("local_id IN (" in sql for sql in statements)


def test_voice_redaction_precedes_query_and_response_budget(db_root):
    from chatvault_mcp.mcp.server import create_mcp_server

    session = "wxid_alice"
    with contextlib.closing(sqlite3.connect(db_root / "message/message_0.db")) as db, db:
        db.execute(f"UPDATE {md5_table(session)} SET packed_info_data=? WHERE local_type=34",
                   (_build_voice_packed_info("person@example.org " + "长" * 2000),))
    with HistoryReader(db_root) as reader:
        tl = TimelineReader(reader)
        assert not tl.query_timeline(query="person@example.org", redact=True)["messages"]
        assert "person@example.org" not in str(tl.query_timeline(session=session, redact=True))
        assert len(tl.query_timeline(session=session, query="person", max_content_bytes=25)
                   ["messages"][0]["voice_transcript"].encode()) <= 25
        server = create_mcp_server(reader=reader, core_only=True, demo_mode=True, read_only=True)
        out = server.call_tool_sync("wechat_core_messages", {
            "session": session, "compact": True, "max_chars": 650, "limit": 1, "include_recalls": False,
        })
        assert out["messages"][0]["server_id"] == 5001
        assert "长" * 650 not in str(out["messages"])


@pytest.mark.parametrize(("subtype", "body"), [
    (62, "<patinfo><patsuffix>Hidden Actor</patsuffix></patinfo>"),
    (87, "<textannouncement>Hidden Actor</textannouncement>"),
    (87, "<announcement><![CDATA[<recordinfo><datalist><dataitem datatype='1'><sourceusr>hidden_id</sourceusr>"
         "<datadesc>privateword</datadesc></dataitem></datalist></recordinfo>]]></announcement>"),
    (2000, "<wcpayinfo><payer_username>hidden_id</payer_username></wcpayinfo>"),
    (2000, "<wcpayinfo><receiver_username>hidden_id</receiver_username></wcpayinfo>"),
    (2001, "<wcpayinfo><receiverdes>Hidden Actor</receiverdes></wcpayinfo>"),
    (33, "<weappinfo><username>hidden_id</username></weappinfo>"),
])
def test_notice_and_app_participants_in_raw_and_compact(subtype, body):
    from chatvault_mcp.db.reader import _apply_compact_formatting

    policy = PrivacyPolicy(excluded_contacts=("hidden_id",))
    meta = {"hidden_id": {"username": "hidden_id", "nick_name": "Hidden Actor"}}
    xml = f"<msg><appmsg><type>{subtype}</type><title>privateword</title>{body}</appmsg></msg>"
    msg = {"type": 49, "sub_type": subtype, "content": xml, "session": "room@chatroom", "sender_wxid": "other"}
    assert policy.filter_message(msg, meta, query="privateword") is None
    _apply_compact_formatting(msg, xml, 49, subtype, "other")
    assert policy.filter_message(msg, meta, query="privateword") is None


def test_hidden_or_unresolved_voice_author_cannot_contribute_a_hit():
    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    for actor in ("blocked", "0", ""):
        msg = {"sender_wxid": actor, "type": 34, "session": "room@chatroom", "voice_transcript": "needle"}
        assert policy.filter_message(msg, query="needle") is None
        assert policy.is_index_hit_excluded({"source_kind": "chat", "session": msg["session"], "metadata": msg})


def test_secondary_transfer_id_and_recompaction_keep_checked_parties(db_root):
    from chatvault_mcp.db.reader import _apply_compact_formatting

    with HistoryReader(db_root) as reader, contextlib.closing(sqlite3.connect(reader.general_db)) as db, db:
        db.execute("UPDATE transferTable SET second_message_server_id=message_server_id, message_server_id=9000")
        db.commit()
        msg = reader.get_messages("wxid_alice", compact=False)["messages"][1]
        _apply_compact_formatting(msg, msg["content"], 49, 2000, "wxid_alice")
        assert msg["transfer"]["status"] == "已收款"
        assert PrivacyPolicy(excluded_contacts=("wxid_bob",)).filter_message(msg) is None


@pytest.mark.parametrize("subtype", [33, 36, 40, 44])
@pytest.mark.parametrize("compact", [False, True])
def test_mini_program_checks_source_ids_not_share_text(subtype, compact):
    from chatvault_mcp.db.reader import _apply_compact_formatting
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_index_hit

    meta = SessionMetaIndex({
        "hidden_id": {"username": "hidden_id", "nick_name": "林"},
        "other": {"username": "other", "nick_name": "林"},
    })
    xml = (
        f"<msg><appmsg><type>{subtype}</type><title>林间小路</title><des>林</des>"
        "<sourceusername>source_id</sourceusername><weappinfo><username>mini@app</username>"
        "<pagepath>pages/map?name=林&amp;token=secret</pagepath><extra>unrelated</extra></weappinfo>"
        "<metadata><type>87</type></metadata>"
        "</appmsg><fromusername>origin_id</fromusername></msg>"
    )
    raw = {"type": 49, "sub_type": subtype, "session": "room@chatroom", "sender_wxid": "other", "content": xml}
    msg = raw.copy()
    if compact:
        _apply_compact_formatting(msg, xml, 49, subtype, "other")
        assert msg["mini_program"] == {
            "title": "林间小路",
            "description": "林",
            "username": "mini@app",
            "pagepath": "pages/map",
        }
        assert all(value not in str(msg) for value in ("source_id", "origin_id", "secret", "unrelated"))
    for exclude, visible in (("hidden_id", True), ("other", False), ("林", False),
                             ("source_id", False), ("origin_id", False), ("mini@app", False)):
        policy = PrivacyPolicy(excluded_contacts=(exclude,))
        assert (policy.filter_message(msg, meta.meta_map, query="小路") is not None) == visible
        # Legacy chat index entries may have no type metadata.
        for fields in ({"type": 49}, {}):
            hit = {"source_kind": "chat", "session": raw["session"], "text": xml,
                   "metadata": {**fields, "sender_wxid": "other"}}
            assert (filter_index_hit(policy, hit, meta, query="小路") is not None) == visible

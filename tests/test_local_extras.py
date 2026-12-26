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

"""Tests for local-only extras: group solitaires, friend requests, and Whisper CLI discovery."""

from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
import sqlite3

import pytest

from chatvault_mcp.db.local_extras import FriendRequestReader, SolitaireReader
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.mcp.server import create_mcp_server


def _build_local_extras_env(tmp_path: Path) -> Path:
    dec = tmp_path / "decrypted"
    (dec / "contact").mkdir(parents=True)
    (dec / "solitaire").mkdir(parents=True)
    (dec / "general").mkdir(parents=True)

    chatroom = "chat_demo@chatroom"
    chat_hash = hashlib.md5(chatroom.encode("utf-8")).hexdigest()

    with contextlib.closing(sqlite3.connect(dec / "contact" / "contact.db")) as db, db:
        db.execute(
            "CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT UNIQUE, alias TEXT, remark TEXT, nick_name TEXT);"
        )
        db.execute("INSERT INTO contact VALUES(1, ?, '', '', 'Event Planning Group');", (chatroom,))
        db.execute("INSERT INTO contact VALUES(2, 'wxid_alice', '', 'Alice Note', 'Alice');")
        db.commit()

    with contextlib.closing(sqlite3.connect(dec / "solitaire" / "solitaire.db")) as sdb, sdb:
        sdb.execute(
            f'CREATE TABLE "Solitaire_{chat_hash}"(header TEXT, footer TEXT, content TEXT, solitaire_string TEXT, active_time INT, sid TEXT);'
        )
        sdb.execute(
            f'INSERT INTO "Solitaire_{chat_hash}" VALUES (?, ?, ?, ?, ?, ?);',
            (
                "#Solitaire\nSupplies signup",
                "Please reply soon",
                "1. Alice badges\n2. Bob banners",
                "#Solitaire\nSupplies signup\n1. Alice badges\n2. Bob banners",
                1733300500,
                "sol_1",
            ),
        )
        sdb.execute(
            f'CREATE TABLE "SolitaireValid_{chat_hash}"(title TEXT, valid INT, local_id INT, sort_seq INT, create_time INT);'
        )
        sdb.execute(
            f'INSERT INTO "SolitaireValid_{chat_hash}" VALUES (?, 1, 10, 10, 1733300500);',
            ("Supplies signup",),
        )
        sdb.execute(
            f'CREATE TABLE "SolitaireFold_{chat_hash}"(front_content TEXT, behind_content TEXT, local_id INT, sort_seq INT, create_time INT);'
        )
        sdb.execute(f'INSERT INTO "SolitaireFold_{chat_hash}" VALUES ("a", "b", 10, 10, 1733300500);')
        sdb.commit()

    greeting = "Hi, from the club".encode("utf-8")
    sub = bytes([0x12, len(greeting)]) + greeting
    detail_buf = bytes([0x0A, len(sub)]) + sub

    with contextlib.closing(sqlite3.connect(dec / "general" / "general.db")) as gdb, gdb:
        gdb.execute(
            """
            CREATE TABLE FMessageTable(
                user_name_ TEXT, type_ INT, timestamp_ INT, encrypt_user_name_ TEXT,
                content_ TEXT, is_sender_ INT, ticket_ TEXT, scene_ INT,
                fmessage_detail_buf_ BLOB, remark_ TEXT, label_ids_ TEXT
            );
            """
        )
        gdb.execute(
            "INSERT INTO FMessageTable VALUES('wxid_alice', 37, 1733300100, 'enc_secret', 'Please accept', 0, 'ticket_secret', 14, X'', '', '');"
        )
        gdb.execute(
            "INSERT INTO FMessageTable VALUES('wxid_bob', 37, 1733300200, 'enc_secret2', '', 1, 'ticket_secret2', 30, ?, 'Bob Remark', '');",
            (detail_buf,),
        )
        gdb.commit()

    return dec


def test_solitaire_reader_lists_and_filters(tmp_path: Path):
    dec = _build_local_extras_env(tmp_path)
    sr = SolitaireReader(dec)
    res = sr.list_solitaires()
    assert res["total"] == 1
    item = res["solitaires"][0]
    assert item["chatroom"] == "chat_demo@chatroom"
    assert item["chat_name"] == "Event Planning Group"
    assert item["fold_count"] == 1
    assert item["item_count"] == 4
    assert item["valid_entries"][0]["title"] == "Supplies signup"

    assert sr.list_solitaires(chat="Planning")["total"] == 1
    assert sr.list_solitaires(query="banners")["total"] == 1
    assert sr.list_solitaires(query="missing")["total"] == 0


def test_friend_request_reader_redacts_tickets_and_decodes_proto(tmp_path: Path):
    dec = _build_local_extras_env(tmp_path)
    fr = FriendRequestReader(dec)
    all_req = fr.list_requests()
    assert all_req["total"] == 2
    first, second = all_req["requests"]

    assert first["username"] == "wxid_bob"
    assert first["direction"] == "outgoing"
    assert first["scene_name"] == "qr_code"
    assert first["content"] == "Hi, from the club"
    assert first["display_name"] == "Bob Remark"

    assert second["username"] == "wxid_alice"
    assert second["direction"] == "incoming"
    assert second["scene_name"] == "group_chat"
    assert second["display_name"] == "Alice Note"

    dumped = str(all_req)
    assert "ticket_secret" not in dumped
    assert "enc_secret" not in dumped

    assert fr.list_requests(direction="incoming")["total"] == 1
    assert fr.list_requests(direction="outgoing")["total"] == 1
    with pytest.raises(ValueError):
        fr.list_requests(direction="invalid")


ROOM = "chat_demo@chatroom"
TABLE = "Solitaire_" + hashlib.md5(ROOM.encode()).hexdigest()


def _server(dec):
    return create_mcp_server(reader=HistoryReader(dec), toolsets="read", read_only=True, spotlighting_mode="delimited")


@pytest.mark.parametrize("hidden", ["wxid_alice", "Alice", "Alice Note"])
def test_hidden_people_are_removed_before_search_and_paging(tmp_path, monkeypatch, hidden):
    dec = _build_local_extras_env(tmp_path)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", hidden)
    srv = _server(dec)
    for query in (None, "badges"):
        out = srv.call_tool_sync("wechat_core_solitaires", {"query": query})
        assert out["solitaires"] == [] and out["total"] == 0 and not out["has_more"]
    out = srv.call_tool_sync("wechat_core_friend_requests", {"limit": 1})
    assert out["total"] == 1 and not out["has_more"]
    assert "Alice" not in str(out)
    assert srv.call_tool_sync("wechat_core_friend_requests", {"query": "accept"})["total"] == 0


def test_participant_ids_and_unknown_rooms(tmp_path, monkeypatch):
    dec = _build_local_extras_env(tmp_path)
    with contextlib.closing(sqlite3.connect(dec / "contact/contact.db")) as db, db:
        db.execute("INSERT INTO contact VALUES(3, 'wxid_twin', '', '', 'Alice')")
    xml = "<solitaire><au>owner</au><content><i><u>{}</u><c>Alice</c></i></content></solitaire>"
    with contextlib.closing(sqlite3.connect(dec / "solitaire/solitaire.db")) as db, db:
        db.execute(f'DELETE FROM "{TABLE}"')
        for i, source in enumerate(
            [
                xml.format("wxid_alice"),
                xml.format("wxid_twin"),
                xml.format(""),
                "<solitaire>",
                xml.format("wxid_twin").replace("owner", "wxid_alice"),
            ]
        ):
            db.execute(f'INSERT INTO "{TABLE}" VALUES ("event", "", "1. Alice", ?, ?, "")', (source, i))
        db.execute(f'CREATE TABLE Solitaire_{"f" * 32} AS SELECT * FROM "{TABLE}"')
        db.execute(f'CREATE TABLE "Solitaire_bad""name" AS SELECT * FROM "{TABLE}"')
    srv = _server(dec)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_alice")
    out = srv.call_tool_sync("wechat_core_solitaires", {})
    assert [s["active_time"] for s in out["solitaires"]] == [1]
    assert "wxid_" not in str(out) and "valid_entries" not in str(out) and "fold_count" not in str(out)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Alice")
    assert srv.call_tool_sync("wechat_core_solitaires", {})["total"] == 0
    monkeypatch.delenv("CHATVAULT_EXCLUDED_CONTACTS")
    unfiltered = SolitaireReader(dec).list_solitaires()["solitaires"]
    assert unfiltered and all(r["chatroom"] == ROOM for r in unfiltered)


def test_applicant_snapshot_remark_counts_and_safe_errors(tmp_path, monkeypatch, caplog):
    dec = _build_local_extras_env(tmp_path)
    with contextlib.closing(sqlite3.connect(dec / "general/general.db")) as db, db:
        db.execute("UPDATE FMessageTable SET remark_='Other' WHERE is_sender_=0")
        db.execute("INSERT INTO FMessageTable(user_name_, timestamp_, type_) VALUES('', 5, 37)")
        db.execute("INSERT INTO FMessageTable(user_name_, timestamp_, type_) VALUES('tester', 6, 'ticket_secret')")
        db.execute(
            "INSERT INTO FMessageTable(user_name_, timestamp_, type_, content_, is_sender_) "
            "VALUES('visible', 7, 37, '<msg ticket=\"ticket_secret\"/>', 0)"
        )
    srv = _server(dec)
    for name in ("Other", "Alice Note", "Alice", "wxid_alice", "Bob Remark"):
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", name)
        out = srv.call_tool_sync("wechat_core_friend_requests", {})
        assert "ticket_secret" not in str(out) + caplog.text
        assert "enc_secret" not in str(out) + caplog.text
        assert out["total"] == 1
        assert out["requests"][0]["username"] == ("wxid_alice" if name == "Bob Remark" else "wxid_bob")
    out = srv.call_tool_sync("wechat_core_friend_requests", {"direction": "ticket_secret"})
    assert "ticket_secret" not in str(out) + caplog.text


def test_redaction_applies_before_query_and_marks_every_text_field(tmp_path):
    dec = _build_local_extras_env(tmp_path)
    with contextlib.closing(sqlite3.connect(dec / "general/general.db")) as db, db:
        db.execute("UPDATE FMessageTable SET content_='user@example.org', remark_='user@example.org'")
    with contextlib.closing(sqlite3.connect(dec / "solitaire/solitaire.db")) as db, db:
        db.execute(f'UPDATE "{TABLE}" SET header=?, footer=?, solitaire_string=?', ("user@example.org",) * 3)
    srv = _server(dec)
    for name, fields in [
        ("solitaires", {"header", "footer", "items", "content", "title"}),
        ("friend_requests", {"display_name", "remark", "content"}),
    ]:
        tool = "wechat_core_" + name
        out = srv.call_tool_sync(tool, {"redact": True, "limit": 1})
        assert "example.org" not in str(out) and "wxid_bob" not in str(out) and ROOM not in str(out)
        assert fields <= set(out["spotlighting"]["untrusted_fields"])
        assert out["total"] == (1 if name == "solitaires" else 2)
        assert srv.call_tool_sync(tool, {"redact": True, "query": "example.org"})["total"] == 0


def test_legacy_schema_and_bounded_rows(tmp_path):
    dec = _build_local_extras_env(tmp_path)
    with contextlib.closing(sqlite3.connect(dec / "general/general.db")) as db, db:
        db.execute("DROP TABLE FMessageTable")
        db.execute("CREATE TABLE FMessageTable(user_name_,timestamp_,is_sender_,content_)")
        db.execute("INSERT INTO FMessageTable VALUES('ok', 1, '0', 'hello')")
        db.execute("INSERT INTO FMessageTable VALUES('huge', 2, 0, zeroblob(1000000))")
    out = FriendRequestReader(dec).list_requests(direction="incoming")
    assert [r["username"] for r in out["requests"]] == ["ok"]
    with contextlib.closing(sqlite3.connect(dec / "solitaire/solitaire.db")) as db, db:
        db.execute(f'UPDATE "{TABLE}" SET content=zeroblob(1000000)')
    assert SolitaireReader(dec).list_solitaires()["total"] == 0


def test_sensitive_values_duplicated_in_public_columns_are_not_searchable(tmp_path, caplog):
    dec = _build_local_extras_env(tmp_path)
    with contextlib.closing(sqlite3.connect(dec / "general/general.db")) as db, db:
        db.execute("UPDATE FMessageTable SET user_name_=encrypt_user_name_ WHERE is_sender_=1")
        db.execute("UPDATE FMessageTable SET content_='hello ' || ticket_ WHERE is_sender_=0")
    for query in (None, "secret"):
        result = FriendRequestReader(dec).list_requests(query=query)
        assert "secret" not in str(result) + caplog.text
        assert result["total"] == 0


def test_snapshot_read_only_and_malformed_proto(tmp_path, monkeypatch):
    dec = _build_local_extras_env(tmp_path)
    with contextlib.closing(sqlite3.connect(dec / "general/general.db")) as db, db:
        db.execute(
            "UPDATE FMessageTable SET fmessage_detail_buf_=? WHERE is_sender_=1", (b"\x0a\x04\x12\x02hi\x12\xff",)
        )
    calls = []
    connect = sqlite3.connect

    def checked(path, **kwargs):
        assert kwargs.get("uri") and "?mode=ro" in path
        calls.append(True)
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", checked)
    assert FriendRequestReader(dec).list_requests()["requests"][0]["content"] == ""
    assert SolitaireReader(dec).list_solitaires()["total"] == 1
    assert len(calls) >= 4


def test_read_only_tools_never_launch_sync_and_policy_reloads(tmp_path, monkeypatch):
    dec = _build_local_extras_env(tmp_path)
    reader = HistoryReader(dec, syncer=lambda: pytest.fail("read-only requested sync"))
    srv = create_mcp_server(reader=reader, toolsets="read", read_only=True)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", "Event Planning Group")
    assert srv.call_tool_sync("wechat_core_solitaires", {"refresh": True})["total"] == 0
    monkeypatch.delenv("CHATVAULT_EXCLUDED_GROUPS")
    assert srv.call_tool_sync("wechat_core_solitaires", {"refresh": True})["total"] == 1
    with contextlib.closing(sqlite3.connect(dec / "contact/contact.db")) as db, db:
        db.execute("ALTER TABLE contact ADD COLUMN tags TEXT")
        db.execute("UPDATE contact SET tags='private' WHERE username='wxid_alice'")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", "private")
    assert srv.call_tool_sync("wechat_core_solitaires", {})["total"] == 0
    assert srv.call_tool_sync("wechat_core_friend_requests", {"refresh": True})["total"] == 1
    reader.close()


def test_ambiguous_xml_and_unlinked_group_details_fail_closed(tmp_path, monkeypatch):
    dec = _build_local_extras_env(tmp_path)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_alice")
    with contextlib.closing(sqlite3.connect(dec / "solitaire/solitaire.db")) as db, db:
        db.execute(f'UPDATE "{TABLE}" SET content="open", solitaire_string="open"')
        for xml in (
            "<solitaire><au>owner</au><content><i><u>ok</u><u>wxid_alice</u></i></content></solitaire>",
            "<solitaire><au>owner</au><content><i><u>ok</u><c>Alice</c></i></content></solitaire>",
            "<!DOCTYPE solitaire><solitaire/>",
        ):
            db.execute(f'INSERT INTO "{TABLE}" VALUES ("event", "", "open", ?, 10, "")', (xml,))
    srv = _server(dec)
    out = srv.call_tool_sync("wechat_core_solitaires", {"query": "open"})
    assert out["total"] == 1 and "valid_entries" not in str(out)
    assert srv.call_tool_sync("wechat_core_solitaires", {"query": "open", "offset": 1})["solitaires"] == []


@pytest.mark.parametrize(
    "tool,field,archive",
    [
        ("solitaires", "solitaires", "solitaire"),
        ("friend_requests", "requests", "general"),
    ],
)
def test_missing_archive_or_table_is_empty_but_corruption_is_an_error(tmp_path, monkeypatch, tool, field, archive):
    dec = _build_local_extras_env(tmp_path)
    srv = _server(dec)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Alice")
    (dec / "contact/contact.db").unlink()
    path = dec / archive / f"{archive}.db"
    path.unlink()
    for empty_db in (False, True):
        if empty_db:
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE unrelated(id)")
        out = srv.call_tool_sync("wechat_core_" + tool, {})
        assert out["schema"] == "wechat.core.v1" and out[field] == [] and out["total"] == 0
        assert path.exists() == empty_db
    path.write_bytes(b"ticket_secret" * 64)
    out = srv.call_tool_sync("wechat_core_" + tool, {})
    assert out["schema"] == "wechat.core.error.v1" and out["code"] == "DatabaseError"
    assert field not in out and "ticket_secret" not in str(out) and str(tmp_path) not in str(out)


@pytest.mark.parametrize("fault", ["absent", "corrupt", "empty", "missing_column", "missing_tags", "oversized"])
def test_unusable_contact_directory_is_an_explicit_privacy_error(tmp_path, monkeypatch, fault, caplog):
    dec = _build_local_extras_env(tmp_path)
    srv = _server(dec)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Alice")
    path = dec / "contact/contact.db"
    if fault == "absent":
        path.unlink()
    elif fault == "corrupt":
        path.write_bytes(b"ticket_secret" * 64)
    elif fault == "missing_tags":
        monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", "private")
    else:
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            if fault == "empty":
                db.execute("DELETE FROM contact")
            elif fault == "missing_column":
                db.execute("ALTER TABLE contact RENAME COLUMN nick_name TO other")
            else:
                db.execute("UPDATE contact SET remark=? WHERE id=2", ("界" * 21846,))
    for tool in ("wechat_core_solitaires", "wechat_core_friend_requests"):
        out = srv.call_tool_sync(tool, {})
        assert out["schema"] == "wechat.core.error.v1" and out["code"] == "PrivacyMetadataError"
        assert not {"requests", "solitaires", "total"} & out.keys()
        assert "ticket_secret" not in str(out) + caplog.text and str(tmp_path) not in str(out)
        if fault == "oversized":
            assert "size limit" in out["message"]


@pytest.mark.parametrize("tool", ["wechat_core_solitaires", "wechat_core_friend_requests"])
def test_archive_read_errors_are_sanitized_and_snapshot_changes_are_retryable(tmp_path, monkeypatch, tool, caplog):
    from chatvault_mcp.db import local_extras

    dec = _build_local_extras_env(tmp_path)
    srv = _server(dec)
    original = local_extras._connect

    def fail(path):
        raise PermissionError(f"{path}: ticket_secret")

    monkeypatch.setattr(local_extras, "_connect", fail)
    out = srv.call_tool_sync(tool, {})
    assert out["schema"] == "wechat.core.error.v1" and out["code"] == "OperationalError"
    assert str(tmp_path) not in str(out) and "ticket_secret" not in str(out) + caplog.text

    def change(path):
        db = original(path)
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        return db

    monkeypatch.setattr(local_extras, "_connect", change)
    out = srv.call_tool_sync(tool, {})
    assert out["code"] == "snapshot_unstable" and out["retryable"] is True
    assert not {"requests", "solitaires", "total"} & out.keys()

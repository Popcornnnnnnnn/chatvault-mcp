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

"""Unit tests for FavoritesReader against synthetic favorite/favorite.db."""
from __future__ import annotations

import contextlib
from pathlib import Path
import sqlite3

import pytest

from chatvault_mcp.db.favorites import FavoritesReader
from chatvault_mcp.db.sender import SenderResolver


def _create_favorite_db(base_dir: Path) -> Path:
    fav_dir = base_dir / "favorite"
    fav_dir.mkdir(parents=True, exist_ok=True)
    db_path = fav_dir / "favorite.db"
    contact_dir = base_dir / "contact"
    contact_dir.mkdir(parents=True, exist_ok=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice Boss', 'Alice');")
        cdb.commit()

    link_xml = (
        "<favitem type='5'>"
        "<title>Q4 Architecture Design Doc</title>"
        "<desc>System overview and rollout milestones</desc>"
        "<link>https://example.com/design?id=42&amp;token=secret_tok&amp;api_key=secret_k</link>"
        "<fromusr>wxid_alice</fromusr>"
        "<cdn_datakey>SUPER_SECRET_CDN_KEY</cdn_datakey>"
        "<cdn_thumbkey>SUPER_SECRET_THUMB_KEY</cdn_thumbkey>"
        "<taglist><tag>architecture</tag></taglist>"
        "</favitem>"
    )
    file_xml = (
        "<favitem type='8'>"
        "<datalist><dataitem>"
        "<datatitle>invoice_q4_2026.pdf</datatitle>"
        "<datadesc>Travel reimbursement PDF</datadesc>"
        "<datafmt>pdf</datafmt>"
        "<fullsize>128000</fullsize>"
        "<fullmd5>deadbeef1234</fullmd5>"
        "<cdn_datakey>FILE_SECRET_KEY</cdn_datakey>"
        "</dataitem></datalist>"
        "<fromusr>wxid_alice</fromusr>"
        "</favitem>"
    )
    loc_xml = (
        "<favitem type='6'>"
        "<locitem>"
        "<poiname>Coffee Lab</poiname>"
        "<label>100 Market Street</label>"
        "<lat>31.23</lat>"
        "<lng>121.47</lng>"
        "</locitem>"
        "</favitem>"
    )
    broken_xml = "<favitem><broken"

    with contextlib.closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            """
            CREATE TABLE fav_db_item(
                local_id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER,
                type INTEGER,
                update_time INTEGER,
                content TEXT,
                source_id TEXT,
                fromusr TEXT,
                realchatname TEXT,
                star INTEGER
            );
            """
        )
        db.execute("CREATE TABLE fav_tag_db_item(local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, name TEXT, seq INTEGER);")
        db.execute("CREATE TABLE fav_bind_tag_db_item(tag_local_id INTEGER, tag_server_id INTEGER, fav_local_id INTEGER, fav_server_id INTEGER, op_code INTEGER);")

        db.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, realchatname, star) "
            "VALUES(1, 1001, 5, 1710000100, ?, 'src1', 'wxid_alice', '', 1);",
            (link_xml,),
        )
        db.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, realchatname, star) "
            "VALUES(2, 1002, 8, 1710000200, ?, 'src2', 'group1@chatroom', 'wxid_alice', 0);",
            (file_xml,),
        )
        db.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, realchatname, star) "
            "VALUES(3, 1003, 6, 1710000300, ?, 'src3', '', '', 0);",
            (loc_xml,),
        )
        db.execute(
            "INSERT INTO fav_db_item(local_id, server_id, type, update_time, content, source_id, fromusr, realchatname, star) "
            "VALUES(4, 1004, 18, 1710000400, ?, 'src4', '', '', 0);",
            (broken_xml,),
        )
        db.execute("INSERT INTO fav_tag_db_item(local_id, server_id, name, seq) VALUES(10, 501, 'work', 1);")
        db.execute("INSERT INTO fav_bind_tag_db_item VALUES(10, 501, 1, 1001, 1);")
        db.commit()
    return db_path


def test_favorites_missing_db_returns_unavailable(tmp_path: Path):
    reader = FavoritesReader(tmp_path)
    assert reader.available() is False
    res = reader.list_favorites()
    assert res["available"] is False
    assert res["favorites"] == []
    assert res["total"] == 0


def test_favorites_parse_tags_and_strip_secrets(tmp_path: Path):
    _create_favorite_db(tmp_path)
    sender = SenderResolver(tmp_path)
    fav_reader = FavoritesReader(tmp_path, sender=sender)
    assert fav_reader.available() is True

    listed = fav_reader.list_favorites(limit=10)
    assert listed["available"] is True
    assert listed["total"] == 4
    items_by_id = {i["local_id"]: i for i in listed["favorites"]}

    link_item = items_by_id[1]
    assert link_item["type_name"] == "link"
    assert link_item["title"] == "Q4 Architecture Design Doc"
    assert link_item["from_name"] == "Alice Boss"
    assert link_item["starred"] is True
    assert "work" in link_item["tags"]
    assert "architecture" in link_item["tags"]
    # Secrets and signed URL query params must be stripped
    assert "secret_tok" not in link_item["url"]
    assert "secret_k" not in link_item["url"]
    assert "id=42" in link_item["url"]
    assert "SUPER_SECRET_CDN_KEY" not in str(link_item)

    file_item = items_by_id[2]
    assert file_item["type_name"] == "file"
    assert file_item["title"] == "invoice_q4_2026.pdf"
    assert file_item["data_format"] == "pdf"
    assert file_item["file_size"] == 128000
    assert "FILE_SECRET_KEY" not in str(file_item)

    loc_item = items_by_id[3]
    assert loc_item["type_name"] == "location"
    assert loc_item["location"]["name"] == "Coffee Lab"

    broken_item = items_by_id[4]
    assert broken_item["parse_error"] is True


def test_favorites_filtering_and_search(tmp_path: Path):
    _create_favorite_db(tmp_path)
    fav_reader = FavoritesReader(tmp_path)

    by_type = fav_reader.list_favorites(type_filter="file")
    assert by_type["total"] == 1
    assert by_type["favorites"][0]["local_id"] == 2

    by_tag = fav_reader.list_favorites(tag="work")
    assert by_tag["total"] == 1
    assert by_tag["favorites"][0]["local_id"] == 1

    searched = fav_reader.search_favorites("reimbursement")
    assert searched["total"] == 1
    assert searched["favorites"][0]["local_id"] == 2

    # Must not match stripped XML tag names or secret values
    secret_miss = fav_reader.search_favorites("SUPER_SECRET_CDN_KEY")
    assert secret_miss["total"] == 0

    iterated = list(fav_reader.iter_all(batch_size=2))
    assert len(iterated) == 4


def test_favorites_strip_wechat_cdn_keys_fragments_and_keep_out_of_index(tmp_path: Path):
    """Stream/CDN URLs, fragments, and query keys must never leak into output or FTS index."""
    from chatvault_mcp.db.multimodal_index import MultimodalIndex

    fav_dir = tmp_path / "favorite"
    fav_dir.mkdir(parents=True, exist_ok=True)
    stream_xml = (
        "<favitem type='5'>"
        "<title>Video Clip</title>"
        "<stream_weburl>https://finder.video.qq.com/251/20302/clip?encfilekey=CDNKEY123&amp;pass_ticket=PT456&amp;wxfilekey=WK789&amp;filekey=FK012&amp;chksm=CS345</stream_weburl>"
        "<link>https://example.com/post?id=9&amp;chksm=CHK999#access_token=FRAGSECRET</link>"
        "</favitem>"
    )
    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as db, db:
        db.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT, content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT);"
        )
        db.execute(
            "INSERT INTO fav_db_item VALUES(1, 700, 5, 1710000100, ?, 's1', '', '', 0);",
            (stream_xml,),
        )
        db.commit()

    fav_reader = FavoritesReader(tmp_path)
    items = fav_reader.list_favorites(limit=10)["favorites"]
    assert len(items) == 1
    item = items[0]
    serialized = str(item)
    for leaked in ("CDNKEY123", "PT456", "WK789", "FK012", "CS345", "CHK999", "FRAGSECRET"):
        assert leaked not in serialized

    assert item["url"] == "https://example.com/post?id=9"

    idx = MultimodalIndex(tmp_path)
    idx.index_favorites(fav_reader)
    for leaked in ("CDNKEY123", "PT456", "WK789", "FK012", "CS345", "FRAGSECRET"):
        assert idx.search(leaked)["total"] == 0


def test_favorites_preserves_image_dataitem_ignores_link_zero_duration_and_resolves_name2id(
    tmp_path: Path,
):
    fav_dir = tmp_path / "favorite"
    fav_dir.mkdir(parents=True, exist_ok=True)

    image_xml = (
        "<favitem type='2'>"
        "<datalist><dataitem datatype='2'>"
        "<fullmd5>aabbccdd11223344</fullmd5>"
        "<fullsize>45678</fullsize>"
        "</dataitem></datalist>"
        "</favitem>"
    )
    link_zero_dur_xml = (
        "<favitem type='5'>"
        "<title>Shared Engineering Post</title>"
        "<weburlitem><appmsgshareitem><duration>0</duration></appmsgshareitem></weburlitem>"
        "<datalist><dataitem datatype='5'>"
        "<datatitle>Shared Engineering Post</datatitle>"
        "<datadesc>Article summary</datadesc>"
        "<stream_weburl>https://example.com/article</stream_weburl>"
        "</dataitem></datalist>"
        "</favitem>"
    )
    note_video_xml = (
        "<favitem type='18'>"
        "<datalist>"
        "<dataitem datatype='8'><datafmt>pdf</datafmt><fullmd5>1111</fullmd5><fullsize>1024</fullsize></dataitem>"
        "<dataitem datatype='4'><datafmt>mp4</datafmt><fullmd5>2222</fullmd5><fullsize>9999</fullsize><duration>78</duration></dataitem>"
        "</datalist>"
        "</favitem>"
    )

    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name TEXT);")
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(7, 'wxid_from_n2i');")
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(8, 'room_n2i@chatroom');")
        db.execute(
            """
            CREATE TABLE fav_db_item(
                local_id INT PRIMARY KEY,
                server_id INT,
                type INT,
                update_time INT,
                content TEXT,
                source_id TEXT,
                fromusr TEXT,
                fromusr_id INT,
                realchatname TEXT,
                realchatname_id INT,
                star INT
            );
            """
        )
        db.execute(
            "INSERT INTO fav_db_item VALUES(1, 501, 2, 1710000100, ?, 's1', '', 7, '', 8, 0);",
            (image_xml,),
        )
        db.execute(
            "INSERT INTO fav_db_item VALUES(2, 502, 5, 1710000200, ?, 's2', 'wxid_alice', 0, '', 0, 0);",
            (link_zero_dur_xml,),
        )
        db.execute(
            "INSERT INTO fav_db_item VALUES(3, 503, 18, 1710000300, ?, 's3', 'wxid_alice', 0, '', 0, 0);",
            (note_video_xml,),
        )
        db.commit()

    fav_reader = FavoritesReader(tmp_path)
    items = {it["local_id"]: it for it in fav_reader.list_favorites(limit=10)["favorites"]}

    # Image dataitem without datatitle/datadesc/datafmt must not be dropped, and Name2Id resolves sender/chat
    img = items[1]
    assert len(img["items"]) == 1
    assert img["items"][0]["data_type"] == "2"
    assert img["items"][0]["full_md5"] == "aabbccdd11223344"
    assert img["items"][0]["file_size"] == 45678
    assert img["from_user"] == "wxid_from_n2i"
    assert img["chat"] == "room_n2i@chatroom"

    # Link with boilerplate <appmsgshareitem><duration>0</duration> must not report duration=0
    link = items[2]
    assert link["duration"] is None

    # Note with video dataitem preserves duration=78 and per-item metadata
    note = items[3]
    assert note["duration"] == 78
    assert len(note["items"]) == 2
    assert note["items"][0]["data_type"] == "8" and note["items"][0]["file_size"] == 1024
    assert note["items"][1]["data_type"] == "4" and note["items"][1]["duration"] == 78


def test_favorites_url_sanitization_keeps_keyword_strips_uin_and_session_id(tmp_path: Path):
    fav_dir = tmp_path / "favorite"
    fav_dir.mkdir(parents=True, exist_ok=True)
    xml = (
        "<favitem type='5'>"
        "<title>Search Guide</title>"
        "<link>https://example.com/search?keyword=python&amp;author=alice&amp;id=7&amp;uin=123456&amp;session_id=sess_99&amp;token=tok_1#secret</link>"
        "</favitem>"
    )
    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as db, db:
        db.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT, content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT);"
        )
        db.execute("INSERT INTO fav_db_item VALUES(1, 801, 5, 1710000100, ?, 's1', '', '', 0);", (xml,))
        db.commit()

    item = FavoritesReader(tmp_path).list_favorites(limit=5)["favorites"][0]
    assert item["url"] == "https://example.com/search?keyword=python&author=alice&id=7"
    for leaked in ("123456", "sess_99", "tok_1", "#secret"):
        assert leaked not in item["url"]


def test_favorites_rejects_conflicting_name2id_and_xml_excluded_sources(tmp_path: Path):
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_favorite

    fav_dir = tmp_path / "favorite"
    fav_dir.mkdir(parents=True, exist_ok=True)
    # Row 1: Name2Id says visible wxid_alice, XML says hidden wxid_secret
    xml_hidden_from = "<favitem type='1'><title>Hidden XML From</title><source><fromusr>wxid_secret</fromusr></source></favitem>"
    # Row 2: Name2Id says visible room_public@chatroom + wxid_alice, XML says hidden room_secret@chatroom
    xml_hidden_chat = "<favitem type='1'><title>Hidden XML Chat</title><source><fromusr>room_secret@chatroom</fromusr><realchatname>wxid_alice</realchatname></source></favitem>"
    # Row 3: Name2Id says hidden wxid_secret, XML says visible wxid_alice
    xml_visible_from = "<favitem type='1'><title>Hidden N2I From</title><source><fromusr>wxid_alice</fromusr></source></favitem>"
    # Row 4: Both visible (real group structure: fromusr=room, realchatname=speaker)
    xml_clean = "<favitem type='1'><title>Clean Fav</title><source><fromusr>room_public@chatroom</fromusr><tousr>wxid_self</tousr><realchatname>wxid_alice</realchatname></source></favitem>"

    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name TEXT);")
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(1, 'wxid_alice');")
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(2, 'wxid_secret');")
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(3, 'room_public@chatroom');")
        db.execute(
            """
            CREATE TABLE fav_db_item(
                local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT,
                content TEXT, source_id TEXT, fromusr TEXT, fromusr_id INT,
                realchatname TEXT, realchatname_id INT, star INT
            );
            """
        )
        db.execute("INSERT INTO fav_db_item VALUES(1, 901, 1, 1710000100, ?, 's1', '', 1, '', 0, 0);", (xml_hidden_from,))
        db.execute("INSERT INTO fav_db_item VALUES(2, 902, 1, 1710000200, ?, 's2', '', 3, 'wxid_alice', 0, 0);", (xml_hidden_chat,))
        db.execute("INSERT INTO fav_db_item VALUES(3, 903, 1, 1710000300, ?, 's3', '', 2, '', 0, 0);", (xml_visible_from,))
        db.execute("INSERT INTO fav_db_item VALUES(4, 904, 1, 1710000400, ?, 's4', '', 3, '', 1, 0);", (xml_clean,))
        db.commit()

    policy = PrivacyPolicy(
        excluded_contacts=("wxid_secret",),
        excluded_groups=("room_secret@chatroom",),
    )
    meta = SessionMetaIndex.empty()
    items = FavoritesReader(tmp_path).list_favorites(limit=10)["favorites"]
    visible = [f for f in (filter_favorite(policy, it, meta) for it in items) if f is not None]
    assert [f["local_id"] for f in visible] == [4]
    assert "_source_from_users" not in visible[0]
    assert "_source_chats" not in visible[0]


def test_favorites_round3_url_article_camelcase_internal_fields_and_legacy_index(tmp_path: Path):
    """Items 5, 6, 7, 11: article URL params + camelCase, legacy index safety, social group display name, no _source_*."""
    import asyncio
    import json

    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.favorites import sanitize_public_url
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_index_hit
    from chatvault_mcp.social.local import View, snapshot
    from tests.conftest import TEST_API_TOKEN, authenticated_api_client

    # Item 6 / Rule 6: WeChat MP strips key/pass_ticket/uin/chksm while preserving article params;
    # generic sites keep bare key & keyWord; camelCase & lowercase joined secrets are stripped.
    art = sanitize_public_url(
        "https://mp.weixin.qq.com/s?__biz=MzA1&mid=2650&idx=1&sn=abc123&key=mpk&uin=9&chksm=dropme&pass_ticket=pt"
    )
    assert art == "https://mp.weixin.qq.com/s?__biz=MzA1&mid=2650&idx=1&sn=abc123"
    generic = sanitize_public_url(
        "https://example.com/api?key=k1&keyword=keep&keyWord=k2&accessToken=a1&authToken=a2&clientSecret=s3&accesstoken=b1&authtoken=b2&clientsecret=b3"
    )
    assert generic == "https://example.com/api?key=k1&keyword=keep&keyWord=k2"
    cdn = sanitize_public_url("https://mmbiz.qpic.cn/img.jpg?wx_fmt=jpeg&tp=wxpc&token=secret")
    assert cdn == "https://mmbiz.qpic.cn/img.jpg"

    # Build workspace for Items 5, 7, 11
    dec = tmp_path / "decrypted"
    for sub in ("contact", "session", "message", "favorite"):
        (dec / sub).mkdir(parents=True)

    (dec / "binding.json").write_text("{}")
    with contextlib.closing(sqlite3.connect(dec / "contact" / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, local_type INT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', 1, '', 'Alice', 'Alice');")
        cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', 1, '', 'Secret', 'Secret');")
        cdb.execute("INSERT INTO contact VALUES(3, 'room_ok@chatroom', 2, '', 'Product Sync', 'Product Sync');")
        cdb.commit()
    with contextlib.closing(sqlite3.connect(dec / "session" / "session.db")) as sdb, sdb:
        sdb.execute("CREATE TABLE SessionTable(username TEXT PRIMARY KEY, last_timestamp INT);")
        sdb.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1710000100);")
        sdb.execute("INSERT INTO SessionTable VALUES('room_ok@chatroom', 1710000100);")
        sdb.commit()
    with contextlib.closing(sqlite3.connect(dec / "message" / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        mdb.commit()

    conflict_xml = (
        "<favitem type='1'><title>ConflictTokenXYZ</title>"
        "<source><fromusr>wxid_secret</fromusr></source></favitem>"
    )
    group_display_xml = (
        "<favitem type='1'><title>GroupDisplayOK</title>"
        "<source><fromusr>wxid_alice</fromusr><realchatname>Product Sync</realchatname></source></favitem>"
    )
    with contextlib.closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as fdb, fdb:
        fdb.execute("CREATE TABLE Name2Id(user_name TEXT);")
        fdb.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(1, 'wxid_alice');")
        fdb.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT,"
            " content TEXT, source_id TEXT, fromusr TEXT, fromusr_id INT, realchatname TEXT, realchatname_id INT, star INT);"
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(1, 501, 1, 1710000100, ?, 's1', '', 1, '', 0, 0);",
            (conflict_xml,),
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(2, 502, 1, 1710000200, ?, 's2', 'wxid_alice', 0, 'room_ok@chatroom', 0, 0);",
            (group_display_xml,),
        )
        fdb.commit()

    reader = HistoryReader(dec)
    fav_reader = FavoritesReader(dec, reader=reader)
    mm = MultimodalIndex(dec)
    mm.index_favorites(fav_reader)

    policy = PrivacyPolicy(excluded_contacts=("wxid_secret",))
    meta = SessionMetaIndex.build(reader, include_chats=True, policy=policy)

    # Item 5: fresh index hides conflict, AND legacy index row (no sources_complete) also fails closed / checks live DB
    legacy_hit = {
        "doc_key": "fav:1",
        "source_kind": "favorite",
        "session": "wxid_alice",
        "source_id": "1",
        "backend": "favorite_xml",
        "metadata": {"from_user": "wxid_alice", "chat": "wxid_alice"},
    }
    assert filter_index_hit(policy, legacy_hit, meta) is None

    cfg = Config(
        db_dir=tmp_path / "raw_db",
        wechat_base_dir=tmp_path / "container",
        keys_file=tmp_path / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded",
        runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export",
        wxid="wxid_self",
        excluded_contacts=["wxid_secret"],
    )
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)
    sa = server.call_tool_sync("wechat_core_search_all", {"query": "ConflictTokenXYZ", "include_index": True})
    assert sa["favorite_matches"] == 0 and sa["index_matches"] == 0

    app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
    with authenticated_api_client(app) as client:
        idx_http = client.get("/api/index/search", params={"q": "ConflictTokenXYZ"}).json()
        assert idx_http["total"] == 0 and idx_http["results"] == []

    # Item 7: social/local.py keeps legitimate group favorite when XML realchatname is matching display name
    from types import SimpleNamespace

    route = SimpleNamespace(stream="s", instance=SimpleNamespace(grants=[]))
    soc = snapshot(
        View(reader, policy, None, {"wxid_alice": route, "room_ok@chatroom": route}),
        "favorites",
    )
    assert "502" in soc.favorites and "501" not in soc.favorites

    # Item 11: no _source_* internal fields leak in open Resources or search_all
    cfg_open = Config(
        db_dir=tmp_path / "raw_db",
        wechat_base_dir=tmp_path / "container",
        keys_file=tmp_path / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded",
        runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export",
        wxid="wxid_self",
    )
    server_open = create_mcp_server(config=cfg_open, reader=reader, core_only=True)
    res_fav_raw = asyncio.run(server_open.read_resource("wechat-core://favorites"))[0].content
    assert "_source_from_users" not in res_fav_raw and "_source_chats" not in res_fav_raw
    sa_open = server_open.call_tool_sync("wechat_core_search_all", {"query": "GroupDisplayOK", "include_index": True})
    assert "_source_from_users" not in json.dumps(sa_open)
    assert "_source_chats" not in json.dumps(sa_open)
    reader.shards.close()


def test_favorites_nested_chat_record_filtering_and_unattributed_hiding(tmp_path: Path):
    """P1-1..P1-7: chat_record placeholder rule, nested weburlitem, live index recheck, stats & paging."""
    import asyncio
    import json

    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server
    from chatvault_mcp.privacy import _FORWARD_HIDDEN, PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_favorite, filter_index_hit
    from tests.conftest import TEST_API_TOKEN, authenticated_api_client

    dec = tmp_path / "decrypted"
    for sub in ("contact", "session", "message", "favorite"):
        (dec / sub).mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(dec / "contact" / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice', 'SharedNick');")
        cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', '', 'SecretMember', 'SharedNick');")
        cdb.commit()
    with contextlib.closing(sqlite3.connect(dec / "message" / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        mdb.commit()

    # 1: mixed chat_record with hidden location/metadata -> placeholder with 0 metadata (P1-3)
    mixed_xml = (
        "<favitem type='17'><title>Team Sync Record</title><datalist>"
        "<dataitem datatype='1'><dataitemsource><fromusr>wxid_alice</fromusr></dataitemsource>"
        "<datadesc>PublicAlpha</datadesc></dataitem>"
        "<dataitem datatype='1'><dataitemsource><sourceusername>wxid_secret</sourceusername></dataitemsource>"
        "<locitem><poiname>SecretSpot</poiname><label>Addr</label><lat>1</lat><lng>2</lng></locitem>"
        "<fullsize>99</fullsize><duration>12</duration><fullmd5>deadbeef</fullmd5><msgid>42</msgid><datafmt>jpg</datafmt>"
        "<datadesc>SecretBeta</datadesc></dataitem>"
        "</datalist></favitem>"
    )
    # 2: visible chat_record using sourceusername + shared nickname + top preview + sub-item URL (P1-4, P1-7, R4-#5)
    vis_xml = (
        "<favitem type='17'><title>Clean Record</title><desc>TopPreview</desc><datalist>"
        "<dataitem datatype='5'><sourcename>SharedNick</sourcename>"
        "<dataitemsource><sourceusername>wxid_alice</sourceusername><fromusr>room@chatroom</fromusr></dataitemsource>"
        "<weburlitem><link>https://example.org/sub</link></weburlitem>"
        "<datadesc>VisibleSourceUser</datadesc></dataitem>"
        "</datalist></favitem>"
    )
    # 5: group ID as inner fromusr must NOT become from_user or mask hidden sourcename (R4-#2)
    group_hidden_xml = (
        "<favitem type='17'><title>GroupHidden</title><datalist>"
        "<dataitem datatype='1'><sourcename>SecretMember</sourcename>"
        "<dataitemsource><fromusr>room@chatroom</fromusr></dataitemsource>"
        "<datadesc>GroupMaskBody</datadesc></dataitem>"
        "</datalist></favitem>"
    )
    # 3: nested dataitem/weburlitem (P1-5)
    web_xml = (
        "<favitem type='5'><datalist><dataitem datatype='5'><weburlitem>"
        "<pagetitle>NestedPage</pagetitle><pagedesc>NestedSummary</pagedesc>"
        "<link>https://example.org/page</link></weburlitem></dataitem></datalist></favitem>"
    )
    # 4: nameConflict (no ID, second sourcename matches hidden) -> placeholder (P1-4)
    conflict_name_xml = (
        "<favitem type='17'><title>NameConflict</title><datalist>"
        "<dataitem datatype='1'><sourcename>Alice</sourcename>"
        "<dataitemsource><sourcename>SecretMember</sourcename></dataitemsource>"
        "<datadesc>ConflictBody</datadesc></dataitem></datalist></favitem>"
    )
    with contextlib.closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as fdb, fdb:
        fdb.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT,"
            " content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT);"
        )
        fdb.execute("INSERT INTO fav_db_item VALUES(1, 601, 17, 1710000100, ?, 's1', 'room@chatroom', 'wxid_alice', 0);", (mixed_xml,))
        fdb.execute("INSERT INTO fav_db_item VALUES(2, 602, 17, 1710000200, ?, 's2', 'room@chatroom', 'wxid_alice', 0);", (vis_xml,))
        fdb.execute("INSERT INTO fav_db_item VALUES(3, 603, 5, 1710000300, ?, 's3', 'wxid_alice', '', 0);", (web_xml,))
        fdb.execute("INSERT INTO fav_db_item VALUES(4, 604, 17, 1710000400, ?, 's4', 'room@chatroom', 'wxid_alice', 0);", (conflict_name_xml,))
        fdb.execute("INSERT INTO fav_db_item VALUES(5, 605, 17, 1710000500, ?, 's5', 'room@chatroom', 'wxid_alice', 0);", (group_hidden_xml,))
        fdb.commit()

    reader = HistoryReader(dec)
    fav_reader = FavoritesReader(dec, reader=reader)
    mm = MultimodalIndex(dec)
    mm.index_favorites(fav_reader)

    # P1-5: nested dataitem/weburlitem parsed completely with empty policy
    web_item = fav_reader.get_by_local_id(3)
    assert web_item is not None
    assert (web_item["title"], web_item["description"], web_item["url"]) == (
        "NestedPage", "NestedSummary", "https://example.org/page"
    )

    policy = PrivacyPolicy(excluded_contacts=("wxid_secret",))
    meta = SessionMetaIndex.build(reader, include_chats=True, policy=policy)

    # P1-3 & P1-4: mixed & nameConflict become minimal placeholder; visible sourceusername+SharedNick kept
    p1 = filter_favorite(policy, fav_reader.get_by_local_id(1), meta)
    assert p1 is not None and p1.get("redacted") is True and p1["title"] == _FORWARD_HIDDEN
    assert p1["items"] == []
    assert all(not p1[k] for k in ("location", "msg_id", "full_md5", "data_format", "file_size", "duration"))
    assert "SecretBeta" not in str(p1) and "SecretSpot" not in str(p1)

    p2 = filter_favorite(policy, fav_reader.get_by_local_id(2), meta)
    assert p2 is not None and not p2.get("redacted") and len(p2["items"]) == 1
    assert p2["items"][0]["url"] == "https://example.org/sub"
    assert p2["title"] == "聊天记录" and "VisibleSourceUser" in p2["text"]
    assert not any(k in str(p2) for k in ("_raw_xml", "TopPreview", "Clean Record"))
    original = filter_favorite(PrivacyPolicy(), fav_reader.get_by_local_id(2), meta)
    assert original["title"] == "Clean Record" and "TopPreview" in original["description"]
    assert "_raw_xml" not in str(original)

    # R4-#2: group ID never becomes from_user, and hidden sourcename still triggers placeholder
    raw5 = fav_reader.get_by_local_id(5)
    assert raw5 is not None and not raw5["items"][0].get("from_user") and raw5["items"][0]["chat"] == "room@chatroom"
    p5 = filter_favorite(policy, raw5, meta)
    assert p5 is not None and p5.get("redacted") is True and p5["items"] == []

    p4 = filter_favorite(policy, fav_reader.get_by_local_id(4), meta)
    assert p4 is not None and p4.get("redacted") is True and p4["items"] == []

    # P1-1, P1-2, P1-6, P1-7: live index recheck, stats, resource paging, and semantic consistency
    cfg = Config(
        db_dir=tmp_path / "raw_db", wechat_base_dir=tmp_path / "container",
        keys_file=tmp_path / "keys.json", decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded", runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export", wxid="wxid_self", excluded_contacts=["wxid_secret"],
    )
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)
    app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
    with authenticated_api_client(app) as client:
        for route, key in (("/api/favorites", "favorites"), ("/api/index/search", "results")):
            for term in ("TopPreview", "Clean Record"):
                assert not client.get(route, params={"q": term}).json()[key]
            visible = client.get(route, params={"q": "VisibleSourceUser"}).json()[key]
            assert len(visible) == 1 and visible[0]["title"] == "聊天记录"
            assert not any(k in str(visible) for k in ("_raw_xml", "TopPreview", "Clean Record"))
        for tool in ("wechat_core_favorites", "wechat_core_search_all"):
            result = server.call_tool_sync(tool, {"query": "VisibleSourceUser"})
            assert "VisibleSourceUser" in str(result) and "error" not in result
            assert not any(k in str(result) for k in ("_raw_xml", "TopPreview", "Clean Record"))
        # Under a hide list, scoped index stats omit favorites (favorites_omitted=True)
        idx_stats = client.get("/api/index/stats").json()
        assert idx_stats["total"] == 0 and idx_stats["favorites_omitted"] is True
        # P1-3: placeholder never exposes server_id or matches tags
        assert "server_id" not in p1
        assert client.get("/api/favorites", params={"tag": "anytag"}).json()["total"] == 0
        # P1-1 & R4-#1: after editing local_id=1 to keep a shared word ("Team"), index + joint search
        # return ONLY live fields (zero stale indexed text/url/metadata/timestamp) and reject old-only terms.
        with contextlib.closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as fdb, fdb:
            fdb.execute(
                "UPDATE fav_db_item SET type=1, update_time=1710009999, content=? WHERE local_id=1",
                ("<favitem type='1'><title>Team LiveTitle</title><desc>LiveOnlyBody</desc></favitem>",),
            )
            fdb.commit()
        assert client.get("/api/index/search", params={"q": "SecretBeta"}).json()["results"] == []
        shared_idx = client.get("/api/index/search", params={"q": "Team"}).json()["results"]
        assert len(shared_idx) == 1 and shared_idx[0]["title"] == "Team LiveTitle"
        assert shared_idx[0]["created_at"] == 1710009999 and "SecretBeta" not in str(shared_idx[0])
        shared_joint = server.call_tool_sync("wechat_core_search_all", {"query": "Team", "include_index": True})
        assert len(shared_joint["favorite_results"]) == 1 and len(shared_joint["index_results"]) == 1
        assert "SecretBeta" not in str(shared_joint)
        # R5-#2: Semantic mode reloads live visible favorite by local_id without requiring stale title/text equality
        # P1-6: resource search computes has_more strictly from visible results (not hidden count)
        with contextlib.closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as fdb, fdb:
            fdb.executemany(
                "INSERT INTO fav_db_item VALUES(?, ?, 17, 1710000500, ?, 'sx', 'wxid_alice', '', 0)",
                [(i, 1000 + i, mixed_xml) for i in range(100, 135)],
            )
            fdb.commit()
        res_hid = json.loads(asyncio.run(server.read_resource("wechat-core://favorites/search/SecretBeta"))[0].content)
        res_abs = json.loads(asyncio.run(server.read_resource("wechat-core://favorites/search/NoSuchToken99"))[0].content)
        assert (res_hid["total"], res_hid["has_more"]) == (0, False) == (res_abs["total"], res_abs["has_more"])
    reader.shards.close()


def test_round5_mixed_deep_paging_semantic_fallback_inner_only_and_whitespace(tmp_path):
    """R5 #1-#4: deep mixed paging (>1000), semantic live reload + session + fallback, inner-only type 17, whitespace query."""
    import contextlib
    import json
    from click.testing import CliRunner

    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.cli import main as cli_main
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server
    from chatvault_mcp.privacy import _FORWARD_HIDDEN, PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_favorite, search_scoped_index
    from tests.conftest import TEST_API_TOKEN, authenticated_api_client

    dec = tmp_path / "decrypted"
    for sub in ("contact", "session", "message", "favorite"):
        (dec / sub).mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(dec / "contact" / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT)")
        cdb.executemany("INSERT INTO contact VALUES(?, ?, '', ?, ?)", [
            (1, "wxid_alice", "Alice", "Alice"),
            (2, "wxid_bob", "Bob", "Bob"),
            (3, "wxid_secret", "Secret", "Secret"),
        ])
    with contextlib.closing(sqlite3.connect(dec / "message" / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT)")
    # Type 17 with EMPTY outer source and hidden inner first dataitem -> placeholder under policy, preserved in open mode
    inner_only_xml = (
        "<favitem type='17'><datalist>"
        "<dataitem datatype='1'><dataitemsource><fromusr>wxid_secret</fromusr></dataitemsource>"
        "<datadesc>HiddenInnerOnly</datadesc></dataitem></datalist></favitem>"
    )
    with contextlib.closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as fdb, fdb:
        fdb.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT,"
            " content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT)"
        )
        # 3 visible favorites placed at start, middle, and past offset 1000
        fdb.executemany(
            "INSERT INTO fav_db_item VALUES(?, ?, 1, ?, ?, '', 'wxid_alice', '', 0)",
            [
                (1, 101, 1710005000, "<favitem type='1'><title>DeepTok FavTop</title><desc>body</desc></favitem>"),
                (2, 102, 1710000600, "<favitem type='1'><title>DeepTok FavMid</title><desc>body</desc></favitem>"),
                (3, 103, 1709999000, "<favitem type='1'><title>DeepTok FavTail</title><desc>body</desc></favitem>"),
            ],
        )
        # 4: inner-only type 17 with hidden dataitem
        fdb.execute("INSERT INTO fav_db_item VALUES(4, 104, 17, 1710000001, ?, '', '', '', 0)", (inner_only_xml,))
        fdb.commit()

    reader = HistoryReader(dec)
    fav_reader = FavoritesReader(dec, reader=reader)
    mm = MultimodalIndex(dec)
    mm.index_favorites(fav_reader)
    # Seed 1,200 visible chat entries spanning timestamps 1710000000..1710001199
    with contextlib.closing(mm._connect_rw()) as conn, conn:
        for i in range(1200):
            mm._upsert_entry(
                conn, doc_key=f"chat:t:main:{i}", source_kind="chat", session="wxid_alice",
                source_id=str(i), title="Alice", text=f"DeepTok chat {i}",
                created_at=1710000000 + i, backend="chat_history", metadata={"sender_wxid": "wxid_alice"},
            )
        conn.commit()

    # R5 #3: inner-only hidden type 17 -> empty policy preserves from_user, active policy returns placeholder (not None)
    raw4 = fav_reader.get_by_local_id(4)
    assert raw4 is not None and raw4["from_user"] == "wxid_secret"
    policy = PrivacyPolicy(excluded_contacts=("wxid_secret",))
    meta = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
    ph4 = filter_favorite(policy, raw4, meta)
    assert ph4 is not None and ph4.get("redacted") is True and ph4["title"] == _FORWARD_HIDDEN and "server_id" not in ph4

    # R5 #1: deep mixed paging (1200 chats + 3 favs = 1203) across offset >= 1000 yields exact union without gaps/dupes
    seen_keys: list[str] = []
    offset = 0
    while True:
        pg = search_scoped_index(policy, mm, fav_reader, meta, "DeepTok", reader=reader, limit=20, offset=offset)
        assert pg["total"] == 1203
        seen_keys.extend(r["doc_key"] for r in pg["results"])
        if not pg["has_more"]:
            break
        offset += 20
        assert offset <= 1220
    assert len(seen_keys) == 1203 and len(set(seen_keys)) == 1203
    assert {"fav:1", "fav:2", "fav:3"}.issubset(set(seen_keys))
    assert seen_keys[0] == "fav:1" and seen_keys[-1] == "fav:3"

    # R5 #4: whitespace-only query returns empty results under active policy across lexical/hybrid/semantic
    for mode in ("lexical", "hybrid", "semantic"):
        ws = search_scoped_index(policy, mm, fav_reader, meta, "   ", reader=reader, mode=mode)
        assert ws["results"] == [] and ws["total"] == 0 and ws["has_more"] is False

    # R5 #2: edit fav:1 to new title/text AND new session ('wxid_bob') while index still has old 'wxid_alice' & old text
    with contextlib.closing(sqlite3.connect(dec / "favorite" / "favorite.db")) as fdb, fdb:
        fdb.execute(
            "UPDATE fav_db_item SET fromusr='wxid_bob', content=? WHERE local_id=1",
            ("<favitem type='1'><title>EditedSemTitle</title><desc>FreshHybridOnlyTok</desc></favitem>",),
        )
        fdb.commit()

    class _FakeEmbed:
        model = "fake-embed"
        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    emb = _FakeEmbed()
    assert mm.index_embeddings(emb, kind="favorite")["embedded"] >= 1
    # Semantic search: returns edited live fields, filters session by CURRENT session (wxid_bob, not stale wxid_alice)
    sem_old_sess = search_scoped_index(policy, mm, fav_reader, meta, "anything", reader=reader, mode="semantic", kind="favorite", session="wxid_alice", embed_client=emb)
    assert all(r["source_id"] != "1" for r in sem_old_sess["results"])
    sem_new_sess = search_scoped_index(policy, mm, fav_reader, meta, "anything", reader=reader, mode="semantic", kind="favorite", session="wxid_bob", embed_client=emb)
    assert [r["source_id"] for r in sem_new_sess["results"]] == ["1"]
    assert sem_new_sess["results"][0]["title"] == "EditedSemTitle" and sem_new_sess["results"][0]["session"] == "wxid_bob"

    # Hybrid fallback when embed_client is None: REST, MCP, and CLI all use live favorites & report mode="lexical"
    cfg = Config(
        db_dir=tmp_path / "raw_db", wechat_base_dir=tmp_path / "container",
        keys_file=tmp_path / "keys.json", decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded", runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export", wxid="wxid_self", excluded_contacts=["wxid_secret"],
    )
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"decrypted_dir": str(dec), "excluded_contacts": ["wxid_secret"]}), encoding="utf-8")
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)
    app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
    with authenticated_api_client(app) as client:
        api_fb = client.get("/api/index/search", params={"q": "FreshHybridOnlyTok", "mode": "hybrid"}).json()
        assert api_fb["mode"] == "lexical" and api_fb["requested_mode"] == "hybrid"
        assert api_fb["fallback_reason"] == "embedding_client_unconfigured"
        assert [r["source_id"] for r in api_fb["results"]] == ["1"]
        assert client.get("/api/index/search", params={"q": "   "}).json()["results"] == []
    mcp_fb = server.call_tool_sync("wechat_core_search_all", {"query": "FreshHybridOnlyTok", "semantic": True})
    assert mcp_fb["index_mode"] == "lexical"
    assert [r["source_id"] for r in mcp_fb["index_results"]] == ["1"]
    cli_res = CliRunner().invoke(cli_main, ["find", "FreshHybridOnlyTok", "--mode", "hybrid", "--index-only", "--json", "-c", str(cfg_path)])
    assert cli_res.exit_code == 0
    cli_payload = json.loads(cli_res.output)
    assert cli_payload["index_mode"] == "lexical" and cli_payload["index_fallback_reason"] == "embedding_client_unconfigured"
    assert [r["source_id"] for r in cli_payload["index"]] == ["1"]
    # Also verify hybrid fallback when embed_client is set but model has no embeddings
    class _OtherEmbed:
        model = "unbuilt-model"
        def embed_texts(self, texts): return [[1.0, 0.0] for _ in texts]

    fb_unbuilt = search_scoped_index(policy, mm, fav_reader, meta, "FreshHybridOnlyTok", reader=reader, mode="hybrid", embed_client=_OtherEmbed())
    assert fb_unbuilt["mode"] == "lexical" and fb_unbuilt["requested_mode"] == "hybrid"
    assert fb_unbuilt["fallback_reason"] == "no_embeddings_for_model"
    assert [r["source_id"] for r in fb_unbuilt["results"]] == ["1"]
    reader.shards.close()


def test_round6_single_shot_semantic_pushdown_cap_and_real_fav_sources(tmp_path):
    """R6: single-shot semantic/hybrid (>200), SQL pushdown + scan-cap forward progress, and real 3-shape fav sources."""
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_favorite, search_scoped_index

    dec = tmp_path / "decrypted"
    for sub in ("contact", "session", "message", "favorite"):
        (dec / sub).mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(dec / "contact/contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT)")
        cdb.executemany("INSERT INTO contact VALUES(?, ?, '', ?, ?)", [
            (1, "wxid_alice", "Alice", "Alice"), (2, "wxid_self", "Me", "Me"),
            (3, "wxid_secret", "Secret", "Secret"), (4, "room_ok@chatroom", "Team", "Team"),
            (5, "room_hid@chatroom", "SecretRoom", "SecretRoom"),
        ])
    with contextlib.closing(sqlite3.connect(dec / "message/message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT)")

    # 3 real WeChat favorite shapes (XML + DB Name2Id):
    # 1: group sent by other (fromusr=group, tousr=me, realchatname=speaker)
    # 2: group sent by self (fromusr=me, tousr=group, realchatname=me)
    # 3: private DM (fromusr=peer, realchatname="")
    # 4: group sent by hidden speaker; 5: hidden group sent by visible speaker
    with contextlib.closing(sqlite3.connect(dec / "favorite/favorite.db")) as fdb, fdb:
        fdb.execute("CREATE TABLE Name2Id(user_name TEXT)")
        fdb.executemany("INSERT INTO Name2Id(rowid, user_name) VALUES(?, ?)", [
            (1, "room_ok@chatroom"), (2, "wxid_alice"), (3, "wxid_self"), (4, "wxid_secret"), (5, "room_hid@chatroom"),
        ])
        fdb.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT,"
            " content TEXT, source_id TEXT, fromusr TEXT, fromusr_id INT, realchatname TEXT, realchatname_id INT, star INT)"
        )
        rows = [
            (1, 1, 1, 1710000100, "<favitem type='1'><title>R6Tok GroupOther</title><source><fromusr>room_ok@chatroom</fromusr><tousr>wxid_self</tousr><realchatname>wxid_alice</realchatname></source></favitem>", "", "", 1, "", 2, 0),
            (2, 2, 1, 1710000200, "<favitem type='1'><title>R6Tok GroupSelf</title><source><fromusr>wxid_self</fromusr><tousr>room_ok@chatroom</tousr><realchatname>wxid_self</realchatname></source></favitem>", "", "wxid_self", 0, "wxid_self", 0, 0),
            (3, 3, 1, 1710000300, "<favitem type='1'><title>R6Tok PrivateDM</title><source><fromusr>wxid_alice</fromusr><tousr>wxid_self</tousr></source></favitem>", "", "", 2, "", 0, 0),
            (4, 4, 1, 1710000400, "<favitem type='1'><title>R6Tok HidSpeaker</title><source><fromusr>room_ok@chatroom</fromusr><tousr>wxid_self</tousr><realchatname>wxid_secret</realchatname></source></favitem>", "", "", 1, "", 4, 0),
            (5, 5, 1, 1710000500, "<favitem type='1'><title>R6Tok HidGroup</title><source><fromusr>room_hid@chatroom</fromusr><tousr>wxid_self</tousr><realchatname>wxid_alice</realchatname></source></favitem>", "", "", 5, "", 2, 0),
        ]
        # Add 245 filler favorites (newer timestamps) so local_id=1 sits past rank 200
        rows.extend(
            (i, i, 1, 1710001000 + i, "<favitem type='1'><title>R6Tok Filler</title></favitem>", "", "fixture_other", 0, "", 0, 0)
            for i in range(6, 251)
        )
        fdb.executemany("INSERT INTO fav_db_item VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
        fdb.commit()

    reader = HistoryReader(dec)
    fav_reader = FavoritesReader(dec, reader=reader)
    by_id = {f["local_id"]: f for f in fav_reader.query_all()[1]}
    assert (by_id[1]["from_user"], by_id[1]["from_name"], by_id[1]["chat"], by_id[1]["chat_name"]) == ("wxid_alice", "Alice", "room_ok@chatroom", "Team")
    assert (by_id[2]["from_user"], by_id[2]["chat"]) == ("wxid_self", "room_ok@chatroom")
    assert (by_id[3]["from_user"], by_id[3]["chat"]) == ("wxid_alice", "")

    policy = PrivacyPolicy(excluded_contacts=("wxid_secret",), excluded_groups=("room_hid@chatroom",))
    meta = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
    assert filter_favorite(policy, by_id[4], meta) is None
    assert filter_favorite(policy, by_id[5], meta) is None

    mm = MultimodalIndex(dec)
    mm.index_favorites(fav_reader)

    class _Emb:
        model = "r6-emb"
        calls = 0
        fail = False
        def embed_texts(self, texts):
            self.calls += 1
            if self.fail:
                raise RuntimeError("boom")
            return [[1.0, 0.0] for _ in texts]

    emb = _Emb()
    assert mm.index_embeddings(emb, limit=300)["embedded"] == 250

    # Session filter on group favorite matches BOTH group ID and speaker ID; single embed call finds rank > 200
    for mode in ("hybrid", "semantic"):
        emb.calls = 0
        by_group = search_scoped_index(policy, mm, fav_reader, meta, "R6Tok", reader=reader, mode=mode, kind="favorite", session="room_ok@chatroom", embed_client=emb)
        assert emb.calls == 1 and {r["source_id"] for r in by_group["results"]} == {"1", "2"} and by_group["total"] == 2
        emb.calls = 0
        by_speaker = search_scoped_index(policy, mm, fav_reader, meta, "R6Tok", reader=reader, mode=mode, kind="favorite", session="wxid_alice", embed_client=emb)
        assert emb.calls == 1 and {r["source_id"] for r in by_speaker["results"]} == {"1", "3"} and by_speaker["total"] == 2

    # Single-shot failure: semantic returns available=False (never 0 hits available=True); hybrid falls back to live lexical
    emb.fail = True
    sem_err = search_scoped_index(policy, mm, fav_reader, meta, "R6Tok", reader=reader, mode="semantic", kind="favorite", session="room_ok@chatroom", embed_client=emb)
    assert sem_err["available"] is False and sem_err["fallback_reason"] == "embedding_request_failed" and sem_err.get("error")
    hyb_fb = search_scoped_index(policy, mm, fav_reader, meta, "R6Tok", reader=reader, mode="hybrid", kind="favorite", session="room_ok@chatroom", embed_client=emb)
    assert hyb_fb["mode"] == "lexical" and hyb_fb["requested_mode"] == "hybrid" and hyb_fb["fallback_reason"] == "embedding_request_failed"
    assert {r["source_id"] for r in hyb_fb["results"]} == {"1", "2"}

    # Lexical SQL pushdown (5500 hidden-session chats) AND scan-cap forward progress (5500 hidden-sender chats in visible group)
    with contextlib.closing(mm._connect_rw()) as conn, conn:
        for i in range(5500):
            mm._upsert_entry(conn, doc_key=f"chat:h:{i}", source_kind="chat", session="wxid_secret",
                             source_id=str(i), title="", text="CapTok", created_at=1710009000, backend="chat",
                             metadata={"sender_wxid": "wxid_secret"})
        conn.commit()
    with contextlib.closing(sqlite3.connect(dec / "favorite/favorite.db")) as fdb, fdb:
        fdb.executemany(
            "INSERT INTO fav_db_item VALUES(?, ?, 1, ?, '<favitem type=\"1\"><title>CapTok</title></favitem>', '', 'wxid_alice', 0, '', 0, 0)",
            [(300 + i, 300 + i, 1710000000 + i) for i in range(31)],
        )
        fdb.commit()
    p0 = search_scoped_index(policy, mm, fav_reader, meta, "CapTok", reader=reader, limit=20, offset=0)
    p1 = search_scoped_index(policy, mm, fav_reader, meta, "CapTok", reader=reader, limit=20, offset=20)
    assert (len(p0["results"]), p0.get("total"), p0["has_more"], p0.get("total_omitted")) == (20, 31, True, None)
    assert (len(p1["results"]), p1.get("total"), p1["has_more"]) == (11, 31, False)

    # 5,500 hidden senders in a visible group cannot block an older visible chat, and pages never overlap.
    with contextlib.closing(mm._connect_rw()) as conn, conn:
        conn.execute("UPDATE index_entries SET session='room_ok@chatroom' WHERE source_kind='chat'")
        mm._upsert_entry(conn, doc_key="chat:last", source_kind="chat", session="room_ok@chatroom", source_id="9999",
                         title="", text="CapTok", created_at=1, backend="chat", metadata={"sender_wxid": "wxid_alice"})
    pages = [search_scoped_index(policy, mm, fav_reader, meta, "CapTok", reader=reader, limit=20, offset=o) for o in (0, 20)]
    keys = [hit["doc_key"] for page in pages for hit in page["results"]]
    assert len(set(keys)) == len(keys) == 32 == pages[0]["total"] == pages[1]["total"]
    assert keys[-1] == "chat:last" and [page["has_more"] for page in pages] == [True, False]
    reader.shards.close()


@pytest.mark.parametrize("mode", ["lexical", "semantic", "hybrid"])
def test_search_ranks_live_visible_favorites_and_matches_group_or_speaker(tmp_path, mode):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, search_scoped_index

    (tmp_path / "favorite").mkdir()
    db_path = tmp_path / "favorite/favorite.db"

    def save(local_id: int, speaker: str, title: str) -> None:
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS fav_db_item(local_id INTEGER PRIMARY KEY, type INT, update_time INT, content TEXT)")
            db.execute("INSERT OR REPLACE INTO fav_db_item VALUES(?, 1, ?, ?)", (
                local_id, local_id, f"<favitem type='1'><title>{title}</title><source><fromusr>room@chatroom</fromusr>"
                f"<realchatname>{speaker}</realchatname></source></favitem>"))

    class Embed:
        model = "offline"

        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    favorites, index, embed = FavoritesReader(tmp_path), MultimodalIndex(tmp_path), Embed()
    policy = PrivacyPolicy(excluded_contacts=("wxid_hidden",))

    def search(query: str) -> dict:
        return search_scoped_index(policy, index, favorites, SessionMetaIndex.empty(), query, mode=mode, embed_client=embed)

    save(1, "wxid_alice", "needle")
    save(2, "wxid_hidden", "unrelated")
    index.index_favorites(favorites)
    index.index_embeddings(embed)
    before = search("needle")
    assert [hit["doc_key"] for hit in before["results"]] == ["fav:1"]

    # A hidden favorite that starts to match must not move the visible result's rank or score.
    save(2, "wxid_hidden", "needle")
    index.index_favorites(favorites)
    index.index_embeddings(embed)
    assert search("needle") == before

    # Without a hide list, the same favorite is found by its group and by its speaker.
    for session in ("room@chatroom", "wxid_alice"):
        plain = index.search("needle", session=session) if mode == "lexical" else index.search_hybrid(
            "needle", client=embed, mode=mode, session=session)
        assert "fav:1" in {hit["doc_key"] for hit in plain["results"]}

    # Text edited after indexing is matched live.
    save(1, "wxid_alice", "edited")
    if mode != "semantic":
        ranks = [hit.get("lexical_rank", 1) for hit in search("edited")["results"]]
        assert ranks == [1]
        assert not any("lexical_rank" in hit for hit in search("needle")["results"])


def test_scoped_index_search_reads_one_snapshot_and_reports_failures(tmp_path, monkeypatch):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, search_scoped_index

    class Embed:
        model = "offline"

        def embed_texts(self, texts):
            return [[1.0, 0.0] for _ in texts]

    index, embed = MultimodalIndex(tmp_path), Embed()

    def put(text: str, metadata) -> None:
        index.upsert_media_entry(
            doc_key="chat:1", source_kind="chat", session="wxid_alice", source_id="1", title="", text=text,
            created_at=1, backend="chat", metadata=metadata)

    def search(mode: str = "lexical", session=None) -> dict:
        return search_scoped_index(
            PrivacyPolicy(excluded_contacts=("wxid_hidden",)), index, FavoritesReader(tmp_path), SessionMetaIndex.empty(),
            "needle", mode=mode, embed_client=embed, session=session)

    put("needle", {"sender_wxid": "wxid_alice"})
    index.index_embeddings(embed)
    real, reads = index.read_entries, []

    def edited_between_reads(conn, keys):
        reads.append(keys)
        if len(reads) == 2:
            put("edited", {"sender_wxid": "wxid_alice"})
        return real(conn, keys)

    with monkeypatch.context() as patch:
        patch.setattr(index, "read_entries", edited_between_reads)
        assert [hit["text"] for hit in search()["results"]] == ["needle"]
    assert len(reads) == 2 and search()["total"] == 0

    # Without the full-text table, hybrid search keeps the semantic match and says why.
    put("needle", ["not", "an", "object"])
    with contextlib.closing(index._connect_rw()) as db, db:
        db.execute("DROP TABLE index_fts")
    result = search("hybrid")
    assert (len(result["results"]), result["fallback_reason"]) == (1, "lexical_search_failed")

    with contextlib.closing(index._connect_rw()) as db, db:
        db.execute("UPDATE index_entries SET source_kind='favorite', session='x', metadata_json='{\"chat\": \"\"}'")
    assert index.search("needle", session="   ")["total"] == index.search_semantic("needle", embed, session="   ")["total"] == 0

    def unreadable() -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(index, "_connect_ro", unreadable)
    result = search()
    assert (result["available"], result["error"]) == (False, "database is locked")

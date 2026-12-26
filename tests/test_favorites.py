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
        "<link>https://example.com/design?id=42&amp;token=secret_tok&amp;key=secret_k</link>"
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
            "VALUES(2, 1002, 8, 1710000200, ?, 'src2', 'wxid_alice', 'group1@chatroom', 0);",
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
    xml_hidden_from = "<favitem type='1'><title>Hidden XML From</title><fromusr>wxid_secret</fromusr></favitem>"
    # Row 2: Name2Id says visible room_public, XML says hidden room_secret
    xml_hidden_chat = "<favitem type='1'><title>Hidden XML Chat</title><realchatname>room_secret@chatroom</realchatname></favitem>"
    # Row 3: Name2Id says hidden wxid_secret, XML says visible wxid_alice
    xml_visible_from = "<favitem type='1'><title>Hidden N2I From</title><fromusr>wxid_alice</fromusr></favitem>"
    # Row 4: Both visible
    xml_clean = "<favitem type='1'><title>Clean Fav</title><fromusr>wxid_alice</fromusr></favitem>"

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
        db.execute("INSERT INTO fav_db_item VALUES(2, 902, 1, 1710000200, ?, 's2', 'wxid_alice', 0, '', 3, 0);", (xml_hidden_chat,))
        db.execute("INSERT INTO fav_db_item VALUES(3, 903, 1, 1710000300, ?, 's3', '', 2, '', 0, 0);", (xml_visible_from,))
        db.execute("INSERT INTO fav_db_item VALUES(4, 904, 1, 1710000400, ?, 's4', '', 1, '', 3, 0);", (xml_clean,))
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

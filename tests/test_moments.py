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

"""Tests for the decrypted Moments (朋友圈) reader."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import sys

import pytest

from chatvault_mcp.db.moments import MomentsReader

ROW = (
    "<SnsDataItem><TimelineObject>"
    "<id>42</id><username>wxid_alice</username><createTime>1700000000</createTime>"
    "<contentDesc>hello moments</contentDesc>"
    "<location latitude=\"0\" longitude=\"0\"/>"
    "<ContentObject><type>7</type><mediaList><media>"
    "<id>m1</id><type>2</type>"
    "<thumb type=\"1\" token=\"TT\">http://example/thumb</thumb>"
    "<url type=\"1\" md5=\"84b3348d5b91c55145be1733fec7a00c\" key=\"9582828648172248965\" token=\"UT\">http://example/full</url>"
    "</media></mediaList></ContentObject>"
    "</TimelineObject><LocalExtraInfo><tid>42</tid><nickname>Alice</nickname></LocalExtraInfo></SnsDataItem>"
)


def _make_db(tmp_path):
    sns_dir = tmp_path / "sns"
    sns_dir.mkdir(parents=True)
    db = sns_dir / "sns.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)"
    )
    connection.execute(
        "INSERT INTO SnsTimeLine(tid, user_name, content, pack_info_buf) VALUES (?,?,?,?)",
        (42, "wxid_alice", ROW, ""),
    )
    connection.commit()
    connection.close()
    return tmp_path


def test_moments_posts(tmp_path):
    reader = MomentsReader(_make_db(tmp_path))
    result = reader.posts(limit=10)
    assert result["total"] == 1
    post = result["posts"][0]
    assert post["tid"] == 42
    assert post["text"] == "hello moments"
    assert post["nickname"] == "Alice"
    assert post["media"][0]["type"] == "image"
    assert post["media"][0]["url"] == "http://example/full"


def test_moments_search_and_filter(tmp_path):
    reader = MomentsReader(_make_db(tmp_path))
    assert reader.search("moments")["matches"] == 1
    assert reader.search("nope")["matches"] == 0
    assert reader.search("alice")["matches"] == 1
    assert reader.posts(user="wxid_alice")["total"] == 1
    assert reader.posts(user="wxid_bob")["total"] == 0


def test_moments_missing_db(tmp_path):
    result = MomentsReader(tmp_path / "missing").posts(limit=5)
    assert result["total"] == 0
    assert result["posts"] == []


def test_moments_media_metadata(tmp_path):
    reader = MomentsReader(_make_db(tmp_path))
    media = reader.posts(limit=1)["posts"][0]["media"][0]
    assert media["id"] == "m1"
    assert media["md5"] == "84b3348d5b91c55145be1733fec7a00c"


def test_export_image_writes_jpeg(tmp_path, monkeypatch):
    reader = MomentsReader(_make_db(tmp_path))
    monkeypatch.setattr(
        MomentsReader, "_fetch", staticmethod(lambda url, token=None, timeout=30: b"\xff\xd8\xff\xe0" + b"0" * 64)
    )
    result = reader.export_image(42, output_dir=tmp_path / "out")
    assert result["status"] == "exported"
    assert result["bytes"] > 0
    assert (tmp_path / "out").is_dir()


def test_export_image_decrypts_xor_payload(tmp_path, monkeypatch):
    from chatvault_mcp.db import sns_crypto

    plain = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4
    encrypted = sns_crypto.decrypt(plain, 9582828648172248965)
    reader = MomentsReader(_make_db(tmp_path))
    monkeypatch.setattr(
        MomentsReader, "_fetch", staticmethod(lambda url, token=None, timeout=30: encrypted)
    )
    result = reader.export_image(42, output_dir=tmp_path / "out")
    assert result["status"] == "exported"
    assert result["decrypted"] is True
    assert result["format"] == "jpg"


def test_export_image_reports_encrypted(tmp_path, monkeypatch):
    reader = MomentsReader(_make_db(tmp_path))
    monkeypatch.setattr(
        MomentsReader, "_fetch", staticmethod(lambda url, token=None, timeout=30: b"\x00" * 128)
    )
    result = reader.export_image(42, output_dir=tmp_path / "out")
    assert result["status"] == "encrypted"
    assert "decrypted" in result["note"]


def test_cache_media_missing_container(tmp_path):
    reader = MomentsReader(tmp_path, container_dir=tmp_path / "nocontainer")
    assert reader.cache_media() == []


def test_export_image_sanitizes_media_id_and_sets_private_mode(tmp_path, monkeypatch):
    reader = MomentsReader(_make_db(tmp_path))
    monkeypatch.setattr(
        MomentsReader, "_fetch", staticmethod(lambda url, token=None, timeout=30: b"\xff\xd8\xff\xe0" + b"0" * 64)
    )
    out_dir = tmp_path / "out"
    result = reader.export_image(42, media_id="../../etc/passwd", output_dir=out_dir)
    assert result["status"] == "exported"
    exported = out_dir / "moment_42_m1.jpg"
    assert exported.is_file()
    if sys.platform != "win32":
        assert (exported.stat().st_mode & 0o777) == 0o600


def test_moments_posts_strip_seeds_and_tokens_and_skip_malformed_rows(tmp_path):
    base = _make_db(tmp_path)
    bad_xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>99</id><username>wxid_bob</username><createTime>not-a-number</createTime>"
        "<contentDesc>bad row</contentDesc>"
        "</TimelineObject></SnsDataItem>"
    )
    db = sqlite3.connect(base / "sns" / "sns.db")
    db.execute(
        "INSERT INTO SnsTimeLine(tid, user_name, content, pack_info_buf) VALUES (?,?,?,?)",
        (99, "wxid_bob", bad_xml, ""),
    )
    db.commit()
    db.close()

    reader = MomentsReader(base)
    posts = reader.posts(limit=10)
    assert posts["total"] == 1
    post = posts["posts"][0]
    assert "enc_key" not in post
    assert "token" not in post["media"][0]
    assert "thumb_token" not in post["media"][0]
    assert "key" not in post["media"][0]

    searched = reader.search("moments")
    assert searched["matches"] == 1
    assert "enc_key" not in searched["posts"][0]


def test_moments_fetch_rejects_non_http_and_redacts_error_tokens(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="Unsupported Moments media URL scheme"):
        MomentsReader._fetch("file:///etc/passwd")

    reader = MomentsReader(_make_db(tmp_path))

    def boom(url, token=None, timeout=30):
        raise RuntimeError(f"GET {url}?token=secret123 failed")

    monkeypatch.setattr(MomentsReader, "_fetch", staticmethod(boom))
    failed = reader.export_image(42, output_dir=tmp_path / "out")
    assert failed["status"] == "fetch_failed"
    assert "secret123" not in failed["error"]
    assert "token=[REDACTED]" in failed["error"]


def test_moments_parses_comments_likes_shared_content_finder_livephoto_and_location(tmp_path):
    rich_xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>100</id><username>wxid_alice</username><createTime>1700001000</createTime>"
        "<contentDesc></contentDesc>"
        "<location latitude=\"31.23\" longitude=\"121.47\" poiName=\"Harbor Cafe\" city=\"Shanghai\" poiAddress=\"100 Bund Rd\" country=\"CN\"/>"
        "<ContentObject><type>28</type>"
        "<title>Shared Title</title>"
        "<contentUrl>https://example.com/share?id=7&amp;token=SECRET_TOK&amp;pass_ticket=PT1</contentUrl>"
        "<finderFeed>"
        "<nickname>Channel Author</nickname><desc>Finder Clip Summary</desc><username>finder_u1</username>"
        "<objectId>obj_123</objectId><feedType>4</feedType>"
        "<mediaList>"
        "<media><mediaType>4</mediaType><url>https://example.com/v1</url><thumbUrl>https://example.com/t1</thumbUrl></media>"
        "<media><mediaType>2</mediaType><thumbUrl>https://example.com/t2_only</thumbUrl></media>"
        "</mediaList>"
        "</finderFeed>"
        "<mediaList><media>"
        "<id>m_lp</id><type>2</type>"
        "<thumb type=\"1\" key=\"222\" token=\"TTOK\">http://example/thumb</thumb>"
        "<url type=\"1\" md5=\"aaaabbbbccccdddd1111222233334444\" key=\"111\" token=\"UTOK\">http://example/full</url>"
        "<LivePhoto><liveMedia>"
        "<id>lp_1</id><videoSize>54321</videoSize><videoDuration>2.5</videoDuration>"
        "<url md5=\"55556666777788889999aaaabbbbcccc\" key=\"333\" token=\"LPTOK\">http://example/live.mp4</url>"
        "<thumb token=\"LPTHTOK\">http://example/live.jpg</thumb>"
        "</liveMedia></LivePhoto>"
        "</media></mediaList>"
        "</ContentObject>"
        "</TimelineObject>"
        "<LocalExtraInfo><tid>100</tid><nickname>Alice</nickname>"
        "<comment_user_list>"
        "<user_comment><comment_id>1</comment_id><comment_64id>9001</comment_64id><username>wxid_bob</username><nickname>Bob</nickname><content>Great clip</content><create_time>1700001100</create_time><b_deleted>0</b_deleted><ref_comment_id>0</ref_comment_id><ref_comment_64id>0</ref_comment_64id><comment_content_type>0</comment_content_type></user_comment>"
        "<user_comment><comment_id>2</comment_id><comment_64id>9002</comment_64id><username>wxid_alice</username><nickname>Alice</nickname><content>Thanks!</content><create_time>1700001200</create_time><b_deleted>0</b_deleted><ref_comment_id>1</ref_comment_id><ref_comment_64id>9001</ref_comment_64id><ref_username>wxid_bob</ref_username><comment_content_type>1</comment_content_type><comment_emojiinfo_count>1</comment_emojiinfo_count></user_comment>"
        "<user_comment><comment_id>3</comment_id><comment_64id>9003</comment_64id><username>wxid_charlie</username><nickname>Charlie</nickname><content>Deleted</content><create_time>1700001300</create_time><b_deleted>1</b_deleted></user_comment>"
        "</comment_user_list>"
        "<like_user_list>"
        "<user_comment><username>wxid_bob</username><nickname>Bob</nickname><create_time>1700001050</create_time><b_deleted>0</b_deleted></user_comment>"
        "<user_comment><username>wxid_charlie</username><nickname>Charlie</nickname><create_time>1700001060</create_time><b_deleted>1</b_deleted></user_comment>"
        "</like_user_list>"
        "</LocalExtraInfo></SnsDataItem>"
    )
    sns_dir = tmp_path / "sns"
    sns_dir.mkdir(parents=True)
    db = sqlite3.connect(sns_dir / "sns.db")
    db.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
    db.execute("INSERT INTO SnsTimeLine VALUES (100, 'wxid_alice', ?, '')", (rich_xml,))
    db.commit()
    db.close()

    reader = MomentsReader(tmp_path)
    post = reader.posts(limit=5)["posts"][0]
    assert post["content_type"] == 28
    assert post["content_type_name"] == "finder_feed"
    assert post["title"] == "Shared Title"
    assert post["description"] == "Finder Clip Summary"
    assert post["url"] == "https://example.com/share?id=7"
    assert "SECRET_TOK" not in str(post) and "PT1" not in str(post)
    assert post["finder"]["kind"] == "feed" and post["finder"]["nickname"] == "Channel Author"
    assert post["finder"]["object_id"] == "obj_123" and post["finder"]["feed_type"] == "4"
    assert reader.search("example.com/share?id=7")["matches"] == 1
    assert reader.search("token=")["matches"] == 0
    assert post["location"]["name"] == "Harbor Cafe"
    assert post["location"]["city"] == "Shanghai"
    assert post["location"]["address"] == "100 Bund Rd"
    assert post["location"]["country"] == "CN"

    # Comments and likes omit b_deleted=1 rows
    assert post["comment_count"] == 2
    assert [c["id"] for c in post["comments"]] == ["9001", "9002"]
    assert post["comments"][1]["reply_to"] == "wxid_bob"
    assert post["comments"][1]["reply_comment_id"] == "9001"
    assert post["comments"][1]["has_emoji"] is True
    assert post["like_count"] == 1
    assert post["likes"][0]["user_name"] == "wxid_bob"

    # Document-order media: FinderFeed (2, including thumb-only!) + direct media with LivePhoto (stripped of secrets)
    assert len(post["media"]) == 3
    assert post["media"][0]["type"] == "video" and post["media"][0]["thumb"] == "https://example.com/t1"
    assert post["media"][1]["type"] == "image" and post["media"][1]["thumb"] == "https://example.com/t2_only"
    assert post["media"][2]["live_photo"]["md5"] == "55556666777788889999aaaabbbbcccc"
    assert "key" not in post["media"][2]["live_photo"]
    assert "token" not in post["media"][2]["live_photo"]
    assert "thumb_key" not in post["media"][2]

    # Search matches shared title, finder description, and location name even when contentDesc is empty!
    assert reader.search("Shared Title")["matches"] == 1
    assert reader.search("Finder Clip Summary")["matches"] == 1
    assert reader.search("Harbor Cafe")["matches"] == 1


def test_export_image_uses_thumb_key_when_prefer_thumb(tmp_path, monkeypatch):
    from chatvault_mcp.db import sns_crypto

    xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>55</id><username>wxid_alice</username><createTime>1700000000</createTime>"
        "<contentDesc>thumb key diff</contentDesc>"
        "<ContentObject><type>1</type><mediaList><media>"
        "<id>m1</id><type>2</type>"
        "<thumb type=\"1\" key=\"222222\" token=\"TT\">http://example/thumb</thumb>"
        "<url type=\"1\" key=\"111111\" token=\"UT\">http://example/full</url>"
        "</media></mediaList></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>55</tid><nickname>Alice</nickname></LocalExtraInfo></SnsDataItem>"
    )
    sns_dir = tmp_path / "sns"
    sns_dir.mkdir(parents=True)
    db = sqlite3.connect(sns_dir / "sns.db")
    db.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
    db.execute("INSERT INTO SnsTimeLine VALUES (55, 'wxid_alice', ?, '')", (xml,))
    db.commit()
    db.close()

    plain = b"\xff\xd8\xff\xe0" + bytes(range(128)) * 2 + b"\xff\xd9"
    enc_thumb = sns_crypto.decrypt(plain, 222222)
    reader = MomentsReader(tmp_path)
    monkeypatch.setattr(MomentsReader, "_fetch", staticmethod(lambda url, token=None, timeout=30: enc_thumb))
    res = reader.export_image(55, output_dir=tmp_path / "out", prefer_thumb=True)
    assert res["status"] == "exported" and res["decrypted"] is True


def test_moments_cache_discovers_and_decrypts_v2_dat_sns_img(tmp_path):
    import hashlib
    import struct

    from Crypto.Cipher import AES

    from chatvault_mcp.db.media_crypto import V2_MAGIC

    aes_key = "0123456789abcdef"
    xor_key = 0x3C
    jpeg_body = b"\xff\xd8\xff\xe0" + b"synthetic-sns-img-payload" * 4 + b"\xff\xd9"
    plain = jpeg_body + b"\x5c\x8a\xa9\xc0\x00\x00\x00\x00" + hashlib.md5(jpeg_body).digest()
    head = plain[:32]
    pad = 16 - (len(head) % 16)
    enc_head = AES.new(aes_key.encode("ascii"), AES.MODE_ECB).encrypt(head + bytes([pad]) * pad)
    tail = plain[32:]
    enc_tail = bytes(b ^ xor_key for b in tail)
    v2_bytes = V2_MAGIC + struct.pack("<II", len(head), len(tail)) + b"\x00" + enc_head + enc_tail

    container = tmp_path / "container"
    img_dir = container / "cache" / "2026-12" / "Sns" / "Img" / "ab"
    img_dir.mkdir(parents=True)
    stem30 = "c" * 30
    (img_dir / stem30).write_bytes(v2_bytes)

    keys_file = tmp_path / "keys.json"
    keys_file.write_text('{"_image_aes_key": "0123456789abcdef"}', encoding="utf-8")

    reader = MomentsReader(tmp_path / "dec", container_dir=container, keys_file=keys_file)
    found = reader.cache_media()
    assert len(found) == 1
    assert found[0]["kind"] == "image"
    assert found[0]["container"] == "dat_v2"
    assert found[0]["encrypted"] is True

    out_dir = tmp_path / "out"
    res = reader.export_cache(out_dir, limit=10)
    assert res["count"] == 1
    assert res["exported"][0]["decrypted"] is True
    dest = tmp_path / res["exported"][0]["path"]
    assert dest.name == f"ab{stem30}.jpg"
    assert dest.read_bytes() == plain


def test_mcp_moments_scrubs_excluded_interactions_and_attributes_video_by_md5(tmp_path, monkeypatch):
    import hashlib

    from chatvault_mcp.config import Config
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server

    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)

    cdb = sqlite3.connect(dec / "contact" / "contact.db")
    cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
    cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice', 'Alice');")
    cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', '', 'Secret', 'Secret');")
    cdb.commit()
    cdb.close()

    mdb = sqlite3.connect(dec / "message" / "message_0.db")
    mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
    mdb.commit()
    mdb.close()

    mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"alice-livephoto-video"
    mp4_md5 = hashlib.md5(mp4_bytes).hexdigest()
    xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>201</id><username>wxid_alice</username><createTime>1700002000</createTime>"
        "<contentDesc>public post</contentDesc>"
        "<ContentObject><type>54</type><mediaList><media>"
        "<id>m_alice</id><type>2</type>"
        "<url>http://example/img</url>"
        f"<LivePhoto><liveMedia><id>lp_alice</id><url md5=\"{mp4_md5}\">http://example/lp.mp4</url></liveMedia></LivePhoto>"
        "</media></mediaList></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>201</tid><nickname>Alice</nickname>"
        "<comment_user_list>"
        "<user_comment><comment_id>1</comment_id><comment_64id>1</comment_64id><username>wxid_secret</username><nickname>Secret</nickname><content>hidden</content><create_time>1700002010</create_time><b_deleted>0</b_deleted></user_comment>"
        "<user_comment><comment_id>2</comment_id><comment_64id>2</comment_64id><username>wxid_alice</username><nickname>Alice</nickname><content>visible reply</content><create_time>1700002020</create_time><b_deleted>0</b_deleted><ref_username>wxid_secret</ref_username><ref_comment_64id>1</ref_comment_64id></user_comment>"
        "</comment_user_list>"
        "<like_user_list>"
        "<user_comment><username>wxid_secret</username><nickname>Secret</nickname><create_time>1700002005</create_time><b_deleted>0</b_deleted></user_comment>"
        "<user_comment><username>wxid_alice</username><nickname>Alice</nickname><create_time>1700002006</create_time><b_deleted>0</b_deleted></user_comment>"
        "</like_user_list>"
        "</LocalExtraInfo></SnsDataItem>"
    )
    sdb = sqlite3.connect(dec / "sns" / "sns.db")
    sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
    sdb.execute("INSERT INTO SnsTimeLine VALUES (201, 'wxid_alice', ?, '')", (xml,))
    sdb.commit()
    sdb.close()

    container = tmp_path / "container"
    vid_dir = container / "cache" / "2026-12" / "Sns" / "Video" / "12"
    vid_dir.mkdir(parents=True)
    stem30 = "a" * 30
    (vid_dir / f"{stem30}.mp4").write_bytes(mp4_bytes)
    (vid_dir / f"{stem30}.jpg").write_bytes(b"\xff\xd8\xff\xe0cover\xff\xd9")

    cfg = Config(
        db_dir=tmp_path / "raw_db",
        wechat_base_dir=container,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded",
        runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export",
        wxid="wxid_self",
        excluded_contacts=["wxid_secret"],
    )
    reader = HistoryReader(dec)
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)

    res = server.call_tool_sync("wechat_core_moments", {"limit": 10})
    assert len(res["posts"]) == 1
    post = res["posts"][0]
    assert post["comment_count"] == 1
    assert post["comments"][0]["user_name"] == "wxid_alice"
    assert post["comments"][0]["reply_to"] == ""
    assert post["like_count"] == 1
    assert post["likes"][0]["user_name"] == "wxid_alice"
    assert "wxid_secret" not in str(post)

    # Video & paired cover attributed via LivePhoto content MD5 under privacy policy!
    cache_res = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 10})
    assert cache_res["privacy_filtered"] is True
    assert cache_res["count"] == 2
    reader.shards.close()


def test_moments_r1_all_exits_filter_interactions_via_shared_privacy_layer(tmp_path):
    """R1: MCP tools, Resource, Prompt, HTTP REST, and DossierBuilder all filter hidden comments/likes."""
    import asyncio
    import json
    import time

    from fastapi.testclient import TestClient

    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.dossier import DossierBuilder
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server
    from chatvault_mcp.privacy import PrivacyPolicy

    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)
    (dec / "session").mkdir(parents=True)

    cdb = sqlite3.connect(dec / "contact" / "contact.db")
    cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
    cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', 'alice', 'Alice', 'Alice');")
    cdb.execute("INSERT INTO contact VALUES(2, 'wxid_carol', 'carol', 'Carol', 'Carol');")
    cdb.execute("INSERT INTO contact VALUES(3, 'wxid_secret', 'secret', 'SecretPerson', 'SecretNick');")
    cdb.commit()
    cdb.close()

    mdb = sqlite3.connect(dec / "message" / "message_0.db")
    mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
    mdb.commit()
    mdb.close()

    recent_ts = int(time.time()) - 3600
    sdb = sqlite3.connect(dec / "session" / "session.db")
    sdb.execute(
        "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
    )
    sdb.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1, 0, 'hello', ?, 'wxid_alice');", (recent_ts,))
    sdb.commit()
    sdb.close()

    xml = (
        "<SnsDataItem><TimelineObject>"
        f"<id>301</id><username>wxid_alice</username><createTime>{recent_ts}</createTime>"
        "<contentDesc>Alice visible moment</contentDesc>"
        "<ContentObject><type>2</type></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>301</tid><nickname>Alice</nickname>"
        "<comment_user_list>"
        f"<user_comment><comment_id>1</comment_id><comment_64id>11</comment_64id><username>wxid_secret</username><nickname>SecretNick</nickname><content>Secret comment body</content><create_time>{recent_ts + 10}</create_time><b_deleted>0</b_deleted></user_comment>"
        f"<user_comment><comment_id>2</comment_id><comment_64id>12</comment_64id><username>wxid_carol</username><nickname>Carol</nickname><content>Visible comment body</content><create_time>{recent_ts + 20}</create_time><b_deleted>0</b_deleted></user_comment>"
        "</comment_user_list>"
        "<like_user_list>"
        f"<user_comment><username>wxid_secret</username><nickname>SecretNick</nickname><create_time>{recent_ts + 5}</create_time><b_deleted>0</b_deleted></user_comment>"
        f"<user_comment><username>wxid_carol</username><nickname>Carol</nickname><create_time>{recent_ts + 6}</create_time><b_deleted>0</b_deleted></user_comment>"
        "</like_user_list>"
        "</LocalExtraInfo></SnsDataItem>"
    )
    snsdb = sqlite3.connect(dec / "sns" / "sns.db")
    snsdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
    snsdb.execute("INSERT INTO SnsTimeLine VALUES (301, 'wxid_alice', ?, '')", (xml,))
    snsdb.commit()
    snsdb.close()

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
    reader = HistoryReader(dec)
    server = create_mcp_server(config=cfg, reader=reader, core_only=False)

    def _assert_clean_post(post: dict) -> None:
        assert post["comment_count"] == 1
        assert [c["user_name"] for c in post["comments"]] == ["wxid_carol"]
        assert post["like_count"] == 1
        assert [lk["user_name"] for lk in post["likes"]] == ["wxid_carol"]
        blob = json.dumps(post, ensure_ascii=False)
        for forbidden in ("wxid_secret", "SecretNick", "Secret comment body"):
            assert forbidden not in blob

    # 1. MCP wechat_core_moments & compat alias wechat_moments
    _assert_clean_post(server.call_tool_sync("wechat_core_moments", {"limit": 10})["posts"][0])
    _assert_clean_post(server.call_tool_sync("wechat_moments", {"limit": 10})["posts"][0])

    # 2. MCP wechat_core_moments_search & compat alias wechat_moments_search
    _assert_clean_post(
        server.call_tool_sync("wechat_core_moments_search", {"query": "visible", "limit": 10})["posts"][0]
    )
    _assert_clean_post(
        server.call_tool_sync("wechat_moments_search", {"query": "visible", "limit": 10})["posts"][0]
    )

    # 3. MCP wechat_core_dossier (both JSON and Markdown)
    mcp_dossier = server.call_tool_sync(
        "wechat_core_dossier", {"contact": "wxid_alice", "days": 0, "format": "json"}
    )
    _assert_clean_post(mcp_dossier["moments"][0])
    assert "wxid_secret" not in json.dumps(mcp_dossier, ensure_ascii=False)
    mcp_dossier_md = server.call_tool_sync(
        "wechat_core_dossier", {"contact": "wxid_alice", "days": 0, "format": "markdown"}
    )
    assert "wxid_secret" not in json.dumps(mcp_dossier_md, ensure_ascii=False)

    # 4. MCP Resource wechat-core://dossier/{contact}
    res_raw = asyncio.run(server.read_resource("wechat-core://dossier/wxid_alice"))
    res_text = res_raw[0].content if isinstance(res_raw, list) else str(res_raw)
    res_dossier = json.loads(res_text)
    _assert_clean_post(res_dossier["moments"][0])
    assert "wxid_secret" not in res_text

    # 5. MCP Prompt pre_meeting_brief
    prompt_res = asyncio.run(server.get_prompt("pre_meeting_brief", {"contact": "wxid_alice", "days": 0}))
    prompt_text = str(prompt_res)
    assert "wxid_secret" not in prompt_text and "SecretNick" not in prompt_text

    # 6. HTTP REST GET /api/dossier/{contact}
    app = create_api_app(reader=reader, config=cfg, api_token="tok_test")
    client = TestClient(app)
    http_res = client.get(
        "/api/dossier/wxid_alice?days=0",
        headers={"Authorization": "Bearer tok_test"},
    )
    assert http_res.status_code == 200
    http_dossier = http_res.json()
    _assert_clean_post(http_dossier["moments"][0])
    assert "wxid_secret" not in json.dumps(http_dossier, ensure_ascii=False)

    # 7. DossierBuilder.build() directly (CLI path)
    builder = DossierBuilder(
        reader,
        moments_reader=MomentsReader(dec),
        privacy_policy=PrivacyPolicy(excluded_contacts=("wxid_secret",)),
    )
    cli_dossier = builder.build("wxid_alice", days=0)
    _assert_clean_post(cli_dossier["moments"][0])
    assert "wxid_secret" not in json.dumps(cli_dossier, ensure_ascii=False)
    reader.shards.close()


def test_moments_r2_strips_hidden_missing_inconsistent_and_ambiguous_parent_refs():
    """R2: Both reply_comment_id and reply_to are validated; hidden/missing/uncertain parents are stripped."""
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_moment_post

    policy = PrivacyPolicy(excluded_contacts=("wxid_secret",))
    meta = SessionMetaIndex.empty()
    post = {
        "tid": 1,
        "user_name": "wxid_alice",
        "nickname": "Alice",
        "comments": [
            {"id": "10", "user_name": "wxid_secret", "nickname": "SharedNick", "text": "hidden root", "reply_to": "", "reply_comment_id": ""},
            {"id": "20", "user_name": "wxid_carol", "nickname": "Carol", "text": "visible root", "reply_to": "", "reply_comment_id": ""},
            {"id": "30", "user_name": "wxid_dave", "nickname": "SharedNick", "text": "dup id 1", "reply_to": "", "reply_comment_id": ""},
            {"id": "30", "user_name": "wxid_erin", "nickname": "Erin", "text": "dup id 2", "reply_to": "", "reply_comment_id": ""},
            # Case 1: ONLY reply_comment_id pointing to hidden comment 10
            {"id": "41", "user_name": "wxid_alice", "nickname": "Alice", "text": "reply hidden id only", "reply_to": "", "reply_comment_id": "10"},
            # Case 2: ONLY reply_comment_id pointing to missing comment 999
            {"id": "42", "user_name": "wxid_alice", "nickname": "Alice", "text": "reply missing id", "reply_to": "", "reply_comment_id": "999"},
            # Case 3: ONLY reply_comment_id pointing to ambiguous duplicate ID 30
            {"id": "43", "user_name": "wxid_alice", "nickname": "Alice", "text": "reply dup id", "reply_to": "", "reply_comment_id": "30"},
            # Case 4: ONLY reply_to pointing to hidden user wxid_secret
            {"id": "44", "user_name": "wxid_alice", "nickname": "Alice", "text": "reply hidden user only", "reply_to": "wxid_secret", "reply_comment_id": ""},
            # Case 5: ONLY reply_to pointing to user with NO visible comment (missing parent)
            {"id": "45", "user_name": "wxid_alice", "nickname": "Alice", "text": "reply missing user", "reply_to": "wxid_ghost", "reply_comment_id": ""},
            # Case 6: ONLY reply_to matching nickname that collides with hidden commenter
            {"id": "46", "user_name": "wxid_alice", "nickname": "Alice", "text": "reply ambiguous nick", "reply_to": "SharedNick", "reply_comment_id": ""},
            # Case 7: reply_comment_id is visible (20/Carol), but reply_to is inconsistent (wxid_dave)
            {"id": "47", "user_name": "wxid_alice", "nickname": "Alice", "text": "inconsistent ref", "reply_to": "wxid_dave", "reply_comment_id": "20"},
            # Case 8: Valid unambiguous reference to visible comment 20 by Carol
            {"id": "48", "user_name": "wxid_alice", "nickname": "Alice", "text": "valid reply", "reply_to": "wxid_carol", "reply_comment_id": "20"},
            # Case 9: Valid reply_comment_id-only to unique visible comment 20
            {"id": "49", "user_name": "wxid_alice", "nickname": "Alice", "text": "valid id only", "reply_to": "", "reply_comment_id": "20"},
        ],
        "likes": [],
    }
    assert filter_moment_post(policy, {"nickname": "Unknown", "url": "https://example.org/"}, meta) is None
    filtered = filter_moment_post(policy, post, meta)
    assert filtered is not None
    by_id = {c["id"]: c for c in filtered["comments"] if c["id"] != "30"}
    assert "10" not in by_id
    for stripped_id in ("41", "42", "43", "44", "45", "46", "47"):
        assert by_id[stripped_id]["reply_to"] == ""
        assert by_id[stripped_id]["reply_comment_id"] == ""
    assert by_id["48"]["reply_to"] == "wxid_carol" and by_id["48"]["reply_comment_id"] == "20"
    assert by_id["49"]["reply_comment_id"] == "20"


@pytest.mark.parametrize("share_type, source", [(28, "wxid_secret"), (7, "wxid_secret"), (28, ""), (28, None)])
def test_moments_r3_filters_hidden_finder_share_before_search_and_count(tmp_path, share_type, source):
    """R3: Visible user sharing hidden Finder author must scrub finder/derived description before search/counting."""
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server

    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)

    cdb = sqlite3.connect(dec / "contact" / "contact.db")
    cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
    cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice', 'Alice');")
    cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', '', 'SecretChannel', 'SecretChannel');")
    cdb.commit()
    cdb.close()

    mdb = sqlite3.connect(dec / "message" / "message_0.db")
    mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
    mdb.commit()
    mdb.close()

    finder_xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>401</id><username>wxid_alice</username><createTime>1700003000</createTime>"
        "<contentDesc>Alice comment on clip</contentDesc>"
        '<location latitude="30" longitude="110" poiName="HiddenPlace" city="HiddenCity"/>'
        f"<ContentObject><type>{share_type}</type>"
        "<title>HiddenFinderClipTitle</title>"
        "<contentUrl>https://example.com/finder/401</contentUrl>"
        "<finderFeed>"
        f"<username>{source}</username><nickname>OtherName</nickname>"
        "<objectId>obj_123</objectId><feedType>4</feedType>"
        "<desc>UniqueFinderSecretPhrase</desc>"
        "<mediaList><media><mediaType>4</mediaType><url>https://example.com/v401</url></media></mediaList>"
        "</finderFeed>"
        "</ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>401</tid><nickname>Alice</nickname></LocalExtraInfo></SnsDataItem>"
    )
    sdb = sqlite3.connect(dec / "sns" / "sns.db")
    sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
    if source is None:
        finder_xml = finder_xml.split("<finderFeed>")[0] + finder_xml.split("</finderFeed>")[1]
    sdb.execute("INSERT INTO SnsTimeLine VALUES (401, 'wxid_alice', ?, '')", (finder_xml,))
    sdb.commit()
    sdb.close()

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
    reader = HistoryReader(dec)
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)

    # Post itself is by visible Alice, but hidden Finder source & derived fields must be scrubbed
    listed = server.call_tool_sync("wechat_core_moments", {"limit": 10})
    assert len(listed["posts"]) == 1
    post = listed["posts"][0]
    assert "finder" not in post
    assert post["description"] == ""
    assert post["title"] == ""
    assert post["url"] == ""
    assert post["media"] == []
    assert "OtherName" not in str(post) and "UniqueFinderSecretPhrase" not in str(post)

    redacted = server.call_tool_sync("wechat_core_moments", {"redact": True})
    assert redacted["posts"][0]["location"] is None
    for query in ("HiddenPlace", "HiddenCity"):
        assert server.call_tool_sync("wechat_core_moments_search", {"query": query, "redact": True})["matches"] == 0

    # Search for hidden Finder author / derived description / title must return 0 matches!
    for secret_q in ("UniqueFinderSecretPhrase", "OtherName", "HiddenFinderClipTitle", "example.com/finder/401"):
        srch = server.call_tool_sync("wechat_core_moments_search", {"query": secret_q, "limit": 10})
        assert srch["matches"] == 0 and srch["posts"] == []

    # Search for Alice's own visible contentDesc still matches!
    vis = server.call_tool_sync("wechat_core_moments_search", {"query": "Alice comment", "limit": 10})
    assert vis["matches"] == 1 and "finder" not in vis["posts"][0]
    reader.shards.close()


def test_moments_r4_cache_strict_dir_pairing_conflict_rejection_and_bkg_only_user_attr(tmp_path):
    """R4: Reject cross-month cover reuse, filename-vs-MD5 conflict, and username-only Sns/Img attribution."""
    import hashlib

    from chatvault_mcp.config import Config
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server

    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)

    cdb = sqlite3.connect(dec / "contact" / "contact.db")
    cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
    cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice', 'Alice');")
    cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', '', 'Secret', 'Secret');")
    cdb.commit()
    cdb.close()

    mdb = sqlite3.connect(dec / "message" / "message_0.db")
    mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
    mdb.commit()
    mdb.close()

    alice_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"alice-video-bytes"
    secret_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"secret-video-bytes"
    alice_md5 = hashlib.md5(alice_mp4).hexdigest()
    secret_md5 = hashlib.md5(secret_mp4).hexdigest()

    def _vid_xml(tid: int, uname: str, mid: str, md5_hex: str) -> str:
        return (
            "<SnsDataItem><TimelineObject>"
            f"<id>{tid}</id><username>{uname}</username><createTime>{1700000000 + tid}</createTime>"
            "<contentDesc>v</contentDesc>"
            f"<ContentObject><type>15</type><mediaList><media><id>{mid}</id><type>6</type>"
            f"<url md5=\"{md5_hex}\">http://example/{mid}.mp4</url></media></mediaList></ContentObject>"
            f"</TimelineObject><LocalExtraInfo><tid>{tid}</tid><nickname>{uname}</nickname></LocalExtraInfo></SnsDataItem>"
        )

    sdb = sqlite3.connect(dec / "sns" / "sns.db")
    sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
    sdb.execute("INSERT INTO SnsTimeLine VALUES (501, 'wxid_alice', ?, '')", (_vid_xml(501, "wxid_alice", "vid_alice", alice_md5),))
    sdb.execute("INSERT INTO SnsTimeLine VALUES (502, 'wxid_secret', ?, '')", (_vid_xml(502, "wxid_secret", "vid_secret", secret_md5),))
    sdb.commit()
    sdb.close()

    container = tmp_path / "container"
    # 1. Cross-month cover: 2026-11 has Alice's mp4; 2026-12 has ONLY a same-name .jpg cover (no mp4 in 2026-12)
    stem = "a" * 30
    d11 = container / "cache" / "2026-11" / "Sns" / "Video" / "aa"
    d12 = container / "cache" / "2026-12" / "Sns" / "Video" / "aa"
    d11.mkdir(parents=True)
    d12.mkdir(parents=True)
    (d11 / f"{stem}.mp4").write_bytes(alice_mp4)
    (d12 / f"{stem}.jpg").write_bytes(b"\xff\xd8\xff\xe0cross-month-cover\xff\xd9")

    # 2. Evidence conflict: filename says vid_alice.mp4, but content MD5 belongs to wxid_secret!
    d_conf = container / "cache" / "2026-12" / "Sns" / "Video" / "bb"
    d_conf.mkdir(parents=True)
    (d_conf / "vid_alice.mp4").write_bytes(secret_mp4)

    # 3. Ordinary Sns/Img named with md5(wxid_alice) -> MUST NOT be allowed by username alone!
    alice_user_md5 = hashlib.md5(b"wxid_alice").hexdigest()
    d_img = container / "cache" / "2026-12" / "Sns" / "Img" / "cc"
    d_img.mkdir(parents=True)
    (d_img / f"{alice_user_md5}.jpg").write_bytes(b"\xff\xd8\xff\xe0img-by-user\xff\xd9")

    # 4. Profile background cover business/sns/bkg/<md5(wxid_alice)>.jpg -> ALLOWED!
    d_bkg = container / "business" / "sns" / "bkg"
    d_bkg.mkdir(parents=True)
    (d_bkg / f"{alice_user_md5}.jpg").write_bytes(b"\xff\xd8\xff\xe0bkg-by-user\xff\xd9")

    cfg = Config(
        db_dir=tmp_path / "raw_db",
        wechat_base_dir=container,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded",
        runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export",
        wxid="wxid_self",
        excluded_contacts=["wxid_secret"],
    )
    reader = HistoryReader(dec)
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)
    res = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 20})

    exported_names = {Path(it["path"]).name for it in res["exported"]}
    # Only the 2026-11 Alice mp4 and the business/sns/bkg Alice cover may be exported!
    assert res["count"] == 2
    assert exported_names == {f"{stem}.mp4", f"{alice_user_md5}.jpg"}
    assert "excluded_count" not in res
    assert res["skipped_unattributable"] == 2  # cross-month cover + username-named Sns/Img
    reader.shards.close()


def test_moments_r6_r7_legacy_contracts_redact_and_dat_video_integrity(tmp_path):
    """Verify R6 URL cleaning, R7 caps/truncation, legacy contracts, redact=True, and DAT video/integrity."""
    import struct

    from Crypto.Cipher import AES

    from chatvault_mcp.config import Config
    from chatvault_mcp.db.media_crypto import V2_MAGIC
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server

    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)

    cdb = sqlite3.connect(dec / "contact" / "contact.db")
    cdb.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
    cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice', 'Alice');")
    cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', '', 'Secret', 'Secret');")
    cdb.commit()
    cdb.close()

    mdb = sqlite3.connect(dec / "message" / "message_0.db")
    mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
    mdb.commit()
    mdb.close()

    # Build 125 comments (15 hidden at front + 110 visible) and 115 likes (10 hidden + 105 visible)
    hidden_cs = "".join(
        f"<user_comment><comment_id>{i}</comment_id><comment_64id>{i}</comment_64id>"
        f"<username>wxid_secret</username><nickname>Secret</nickname><content>hid {i}</content>"
        f"<create_time>{1700000000 + i}</create_time><b_deleted>0</b_deleted></user_comment>"
        for i in range(1, 16)
    )
    visible_cs = "".join(
        f"<user_comment><comment_id>{i}</comment_id><comment_64id>{i}</comment_64id>"
        f"<username>wxid_alice</username><nickname>Alice</nickname><content>vis {i} call 13800138000</content>"
        f"<create_time>{1700000100 + i}</create_time><b_deleted>0</b_deleted></user_comment>"
        for i in range(100, 210)
    )
    hidden_ls = "".join(
        f"<user_comment><username>wxid_secret</username><nickname>Secret</nickname><create_time>{1700000000 + i}</create_time><b_deleted>0</b_deleted></user_comment>"
        for i in range(10)
    )
    visible_ls = "".join(
        f"<user_comment><username>wxid_alice</username><nickname>Alice</nickname><create_time>{1700000500 + i}</create_time><b_deleted>0</b_deleted></user_comment>"
        for i in range(105)
    )
    # Includes: R6 URL params, nested LivePhoto token, legacy nested mediaList, type=4, zero-coord "0.0", PII for redact
    xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>601</id><username>wxid_alice</username><createTime>1700005000</createTime>"
        "<contentDesc>Reach me at 13800138000 or ops@example.com</contentDesc>"
        "<location latitude=\"0.0\" longitude=\"0.0\"/>"
        "<extraWrap><mediaList><media><id>nested_1</id><type>4</type>"
        "<url>https://example.com/clip?keyword=alpha&amp;uin=777&amp;session_id=s1&amp;token=T1</url>"
        "<LivePhoto><liveMedia><id>lp_601</id>"
        "<url>https://example.com/lp?keyword=beta&amp;token=LPSECRET&amp;uin=888</url>"
        "<thumb>https://example.com/lpt?token=LPTSECRET&amp;id=2</thumb>"
        "</liveMedia></LivePhoto>"
        "</media></mediaList></extraWrap>"
        "<ContentObject><type>3</type>"
        "<title>Call 13800138000</title>"
        "<contentUrl>https://example.com/share?keyword=keepme&amp;author=alice&amp;phone=13800138000&amp;uin=123&amp;session_id=xyz&amp;token=t9</contentUrl>"
        "</ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>601</tid><nickname>Alice</nickname>"
        f"<comment_user_list>{hidden_cs}{visible_cs}</comment_user_list>"
        f"<like_user_list>{hidden_ls}{visible_ls}</like_user_list>"
        "</LocalExtraInfo></SnsDataItem>"
    )
    sdb = sqlite3.connect(dec / "sns" / "sns.db")
    sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
    sdb.execute("INSERT INTO SnsTimeLine VALUES (601, 'wxid_alice', ?, '')", (xml,))
    sdb.commit()
    sdb.close()

    # Check direct MomentsReader (no privacy policy): R6, R7, and legacy contracts
    mr = MomentsReader(dec)
    p_open = mr.posts(limit=5)["posts"][0]
    assert p_open["url"] == "https://example.com/share?keyword=keepme&author=alice&phone=13800138000"
    assert p_open["location"] == {"latitude": "0.0", "longitude": "0.0"}
    assert len(p_open["media"]) == 1
    assert p_open["media"][0]["id"] == "nested_1" and p_open["media"][0]["type"] == "4"
    assert p_open["media"][0]["url"] == "https://example.com/clip?keyword=alpha"
    assert p_open["media"][0]["live_photo"]["url"] == "https://example.com/lp?keyword=beta"
    assert p_open["media"][0]["live_photo"]["thumb"] == "https://example.com/lpt?id=2"
    assert len(p_open["comments"]) == 100 and p_open["comment_count"] == 125 and p_open["comments_truncated"] is True
    assert len(p_open["likes"]) == 100 and p_open["like_count"] == 115 and p_open["likes_truncated"] is True

    # Check MCP with privacy policy + redact=True: post-filter counts (110/105) & PII redaction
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
    reader = HistoryReader(dec)
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)
    p_priv = server.call_tool_sync("wechat_core_moments", {"limit": 5, "redact": True})["posts"][0]
    assert p_priv["url"] == "https://example.com/share?keyword=keepme&author=alice&phone=[REDACTED_PHONE]"
    assert p_priv["location"] is None
    link_hits = server.call_tool_sync("wechat_core_moments_search", {"query": "keepme", "redact": True})
    assert link_hits["matches"] == 1 and link_hits["posts"][0]["url"] == p_priv["url"]
    assert len(p_priv["comments"]) == 100 and p_priv["comment_count"] == 110 and p_priv["comments_truncated"] is True
    assert len(p_priv["likes"]) == 100 and p_priv["like_count"] == 105 and p_priv["likes_truncated"] is True
    assert "13800138000" not in str(p_priv) and "ops@example.com" not in str(p_priv)

    # Redacted search must NOT match redacted PII!
    srch_pii = server.call_tool_sync("wechat_core_moments_search", {"query": "13800138000", "redact": True})
    assert srch_pii["matches"] == 0 and srch_pii["posts"] == []
    reader.shards.close()

    # Check export_cache: rejects truncated header-only JPEG in V2 DAT, exports DAT MP4 as kind="video"
    aes_key = "0123456789abcdef"
    xor_key = 0x2A

    def _v2(plain: bytes) -> bytes:
        head = plain[:16]
        pad = 16 - (len(head) % 16)
        enc_head = AES.new(aes_key.encode("ascii"), AES.MODE_ECB).encrypt(head + bytes([pad]) * pad)
        tail = plain[16:]
        return V2_MAGIC + struct.pack("<II", len(head), len(tail)) + b"\x00" + enc_head + bytes(b ^ xor_key for b in tail)

    c_dir = tmp_path / "c2"
    img_dir = c_dir / "cache" / "2026-12" / "Sns" / "Img" / "ab"
    img_dir.mkdir(parents=True)
    (img_dir / ("1" * 30)).write_bytes(_v2(b"\xff\xd8\xff\xe0truncated-header-only-jpeg"))
    mp4_payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00\x00\x00\x08free" + b"M" * 24
    (img_dir / ("2" * 30)).write_bytes(_v2(mp4_payload))

    mr_cache = MomentsReader(dec, container_dir=c_dir, image_aes_key=aes_key, image_xor_key=xor_key)
    out = mr_cache.export_cache(tmp_path / "cache_out", limit=10)
    assert out["count"] == 1 and out["failed_count"] == 1 and out["status"] == "partial"
    assert out["exported"][0]["kind"] == "video"
    assert Path(out["exported"][0]["path"]).name == f"ab{'2' * 30}.mp4"
    assert Path(out["exported"][0]["path"]).read_bytes() == mp4_payload


def test_moments_round3_directory_nick_snapshot_and_idless_social_revision(tmp_path):
    """Items 1 & 2: directory nick vs XML snapshot, social ref_username, idless comments & revision."""
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.social.local import View, snapshot

    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)
    (dec / "session").mkdir(parents=True)

    (dec / "binding.json").write_text("{}")
    with sqlite3.connect(dec / "contact" / "contact.db") as cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, local_type INT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', 1, '', 'Alice', 'Alice');")
        # Renamed in directory to HiddenNow, while XML still holds stale OldNick
        cdb.execute("INSERT INTO contact VALUES(2, 'wxid_renamed', 1, '', '', 'HiddenNow');")
        cdb.execute("INSERT INTO contact VALUES(3, 'wxid_twin', 1, '', '', 'HiddenNow');")
        cdb.execute("INSERT INTO contact VALUES(4, 'wxid_bob', 1, '', 'Bob', 'Bob');")
        cdb.commit()

    with sqlite3.connect(dec / "message" / "message_0.db") as mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        mdb.commit()

    with sqlite3.connect(dec / "session" / "session.db") as sdb:
        sdb.execute("CREATE TABLE SessionTable(username TEXT PRIMARY KEY, last_timestamp INT);")
        sdb.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1700000100);")
        sdb.execute("INSERT INTO SessionTable VALUES('wxid_bob', 1700000100);")
        sdb.commit()

    # Post 1: Alice post with comment/like from wxid_renamed (XML shows stale OldNick),
    # plus a reply from Bob to wxid_renamed, plus a hidden idless comment and a visible comment.
    post_xml_with_hidden_idless = (
        "<SnsDataItem><TimelineObject>"
        "<id>701</id><username>wxid_alice</username><createTime>1700000100</createTime>"
        "<contentDesc>Alice visible post</contentDesc>"
        "<ContentObject><type>1</type></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>701</tid><nickname>Alice</nickname>"
        "<comment_user_list>"
        "<user_comment><comment_id>10</comment_id><comment_64id>10</comment_64id>"
        "<username>wxid_renamed</username><nickname>OldNick</nickname>"
        "<content>hidden commenter</content><create_time>1700000101</create_time><b_deleted>0</b_deleted></user_comment>"
        "<user_comment><comment_id>11</comment_id><comment_64id>11</comment_64id>"
        "<username>wxid_bob</username><nickname>Bob</nickname>"
        "<content>reply to renamed</content><create_time>1700000102</create_time><b_deleted>0</b_deleted>"
        "<ref_username>wxid_renamed</ref_username><ref_comment_64id>0</ref_comment_64id></user_comment>"
        "<user_comment><comment_id>12</comment_id><comment_64id>12</comment_64id>"
        "<username>wxid_bob</username><nickname>Bob</nickname>"
        "<content>plain visible comment</content><create_time>1700000102</create_time><b_deleted>0</b_deleted></user_comment>"
        "<user_comment><comment_id>0</comment_id><comment_64id>0</comment_64id>"
        "<username>wxid_renamed</username><nickname>OldNick</nickname>"
        "<content>hidden idless</content><create_time>1700000103</create_time><b_deleted>0</b_deleted></user_comment>"
        "</comment_user_list>"
        "<like_user_list>"
        "<user_comment><username>wxid_renamed</username><nickname>OldNick</nickname>"
        "<create_time>1700000104</create_time><b_deleted>0</b_deleted></user_comment>"
        "</like_user_list>"
        "</LocalExtraInfo></SnsDataItem>"
    )
    post_xml_without_hidden_idless = post_xml_with_hidden_idless.replace(
        "<user_comment><comment_id>0</comment_id><comment_64id>0</comment_64id>"
        "<username>wxid_renamed</username><nickname>OldNick</nickname>"
        "<content>hidden idless</content><create_time>1700000103</create_time><b_deleted>0</b_deleted></user_comment>",
        "",
    )
    hidden_post_xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>702</id><username>wxid_renamed</username><createTime>1700000200</createTime>"
        "<contentDesc>Should be hidden via directory nick</contentDesc>"
        "<ContentObject><type>1</type></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>702</tid><nickname>OldNick</nickname></LocalExtraInfo></SnsDataItem>"
    )

    with sqlite3.connect(dec / "sns" / "sns.db") as sdb:
        sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
        sdb.execute("INSERT INTO SnsTimeLine VALUES (701, 'wxid_alice', ?, '')", (post_xml_with_hidden_idless,))
        sdb.execute("INSERT INTO SnsTimeLine VALUES (702, 'wxid_renamed', ?, '')", (hidden_post_xml,))
        sdb.commit()

    # Item 1: Excluding by current directory nickname 'HiddenNow' filters post 702 + comments/likes with stale OldNick
    cfg = Config(
        db_dir=tmp_path / "raw_db",
        wechat_base_dir=tmp_path / "container",
        keys_file=tmp_path / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded",
        runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export",
        wxid="wxid_self",
        excluded_contacts=["HiddenNow"],
    )
    reader = HistoryReader(dec)
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)
    posts = server.call_tool_sync("wechat_core_moments", {"limit": 10})["posts"]
    assert [p["tid"] for p in posts] == [701]
    assert len(posts[0]["comments"]) == 2
    assert posts[0]["comments"][0]["user_name"] == "wxid_bob"
    assert posts[0]["comments"][0]["reply_to"] == ""
    assert posts[0]["comments"][0]["reply_comment_id"] == ""
    assert posts[0]["likes"] == []

    # Item 2: social/local.py drops reply targeting excluded ref_username, preserves visible comment
    # beside hidden idless comment, and keeps identical revision with or without hidden idless comment.
    from types import SimpleNamespace

    route = SimpleNamespace(stream="s", instance=SimpleNamespace(grants=[]))
    priv_policy = PrivacyPolicy(excluded_contacts=("HiddenNow",))
    d1 = snapshot(View(reader, priv_policy, None, {"wxid_alice": route, "wxid_bob": route}), "timeline")
    m1 = d1.posts["701"]
    assert m1.comments is not None and len(m1.comments) == 1
    assert m1.comments[0].text == "plain visible comment"
    assert m1.comments[0].parent is None
    assert m1.likes == []

    with sqlite3.connect(dec / "sns" / "sns.db") as sdb:
        sdb.execute("UPDATE SnsTimeLine SET content = ? WHERE tid = 701", (post_xml_without_hidden_idless,))
        sdb.commit()
    d2 = snapshot(View(reader, priv_policy, None, {"wxid_alice": route, "wxid_bob": route}), "timeline")
    assert d2.posts["701"].revision == m1.revision
    reader.shards.close()


def test_moments_round3_hidden_finder_unified_and_dat_video_recheck(tmp_path, monkeypatch):
    """Items 3 & 4 + known_leak_6: hidden Finder unified across exits, DAT video recheck, no excluded_count."""
    import hashlib
    import struct

    from Crypto.Cipher import AES

    from chatvault_mcp.config import Config
    from chatvault_mcp.db.media_crypto import V2_MAGIC
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server
    from chatvault_mcp.privacy import PrivacyPolicy
    from chatvault_mcp.social.local import View, snapshot

    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)
    (dec / "session").mkdir(parents=True)

    (dec / "binding.json").write_text("{}")
    with sqlite3.connect(dec / "contact" / "contact.db") as cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, local_type INT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', 1, '', 'Alice', 'Alice');")
        cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', 1, '', 'SecretCreator', 'SecretCreator');")
        cdb.commit()
    with sqlite3.connect(dec / "message" / "message_0.db") as mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        mdb.commit()
    with sqlite3.connect(dec / "session" / "session.db") as sdb:
        sdb.execute("CREATE TABLE SessionTable(username TEXT PRIMARY KEY, last_timestamp INT);")
        sdb.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1700000100);")
        sdb.commit()

    vis_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x08\x01\x01\x00\x00?\x00\x7f\xff\xd9"
    vis_md5 = hashlib.md5(vis_jpg).hexdigest()
    sec_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00\x00\x00\x08free" + b"S" * 32
    sec_mp4_md5 = hashlib.md5(sec_mp4).hexdigest()

    finder_post_xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>801</id><username>wxid_alice</username><createTime>1700000100</createTime>"
        "<contentDesc>Check this clip</contentDesc>"
        "<ContentObject><type>28</type>"
        "<description>UniqueHiddenFinderCopy99</description>"
        "<finderFeed><username>wxid_secret</username><nickname>SecretCreator</nickname>"
        "<desc>UniqueHiddenFinderCopy99</desc>"
        "<mediaList><media><id>f_media_1</id><mediaType>2</mediaType>"
        "<url>https://example.invalid/finder_cover.jpg</url></media></mediaList>"
        "</finderFeed>"
        "</ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>801</tid><nickname>Alice</nickname></LocalExtraInfo></SnsDataItem>"
    )
    alice_img_xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>802</id><username>wxid_alice</username><createTime>1700000200</createTime>"
        "<contentDesc>Alice photo</contentDesc>"
        "<ContentObject><type>1</type><mediaList><media><id>m_vis</id><type>2</type>"
        f'<url md5="{vis_md5}">https://example.invalid/alice_photo.jpg</url>'
        "</media></mediaList></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>802</tid><nickname>Alice</nickname></LocalExtraInfo></SnsDataItem>"
    )
    secret_vid_xml = (
        "<SnsDataItem><TimelineObject>"
        "<id>803</id><username>wxid_secret</username><createTime>1700000300</createTime>"
        "<contentDesc>Secret video</contentDesc>"
        "<ContentObject><type>15</type><mediaList><media><id>m_sec_v</id><type>6</type>"
        f'<url videomd5="{sec_mp4_md5}">https://example.invalid/secret.mp4</url>'
        "</media></mediaList></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>803</tid><nickname>SecretCreator</nickname></LocalExtraInfo></SnsDataItem>"
    )

    with sqlite3.connect(dec / "sns" / "sns.db") as sdb:
        sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
        sdb.execute("INSERT INTO SnsTimeLine VALUES (801, 'wxid_alice', ?, '')", (finder_post_xml,))
        sdb.execute("INSERT INTO SnsTimeLine VALUES (802, 'wxid_alice', ?, '')", (alice_img_xml,))
        sdb.execute("INSERT INTO SnsTimeLine VALUES (803, 'wxid_secret', ?, '')", (secret_vid_xml,))
        sdb.commit()

    aes_key = "0123456789abcdef"
    xor_key = 0x2A

    def _v2(plain: bytes) -> bytes:
        head = plain[:16]
        pad = 16 - (len(head) % 16)
        enc_head = AES.new(aes_key.encode("ascii"), AES.MODE_ECB).encrypt(head + bytes([pad]) * pad)
        tail = plain[16:]
        return V2_MAGIC + struct.pack("<II", len(head), len(tail)) + b"\x00" + enc_head + bytes(b ^ xor_key for b in tail)

    container = tmp_path / "container"
    # Conflicting V2 DAT named by Alice's image MD5, but decrypts to Secret's MP4 video!
    conflict_dir = container / "cache" / "2026-12" / "Sns" / "Img" / vis_md5[:2]
    conflict_dir.mkdir(parents=True)
    (conflict_dir / vis_md5[2:]).write_bytes(_v2(sec_mp4))

    # Visible URL-hash named plaintext image in Sns/Img
    url_hash = hashlib.md5(b"https://example.invalid/alice_photo.jpg").hexdigest()
    url_dir = container / "cache" / "2026-12" / "Sns" / "Img" / url_hash[:2]
    url_dir.mkdir(parents=True, exist_ok=True)
    (url_dir / url_hash[2:]).write_bytes(vis_jpg)

    monkeypatch.setattr(MomentsReader, "_container_root", lambda self: container)
    monkeypatch.setattr(MomentsReader, "_resolve_image_keys", lambda self: (aes_key, xor_key))

    fetch_calls = []
    monkeypatch.setattr(MomentsReader, "_fetch", lambda self, *a, **kw: fetch_calls.append(1) or b"")

    cfg = Config(
        db_dir=tmp_path / "raw_db",
        wechat_base_dir=container,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=dec,
        decoded_image_dir=tmp_path / "decoded",
        runtime_dir=tmp_path / "runtime",
        media_export_dir=tmp_path / "export",
        wxid="wxid_self",
        excluded_contacts=["wxid_secret"],
    )
    reader = HistoryReader(dec)
    server = create_mcp_server(config=cfg, reader=reader, core_only=True)

    # Item 3: hidden Finder scrubbed across list, search, image export, and social
    listed = {p["tid"]: p for p in server.call_tool_sync("wechat_core_moments", {"limit": 10})["posts"]}
    assert listed[801]["media"] == []
    assert "finder" not in listed[801]
    assert "UniqueHiddenFinderCopy99" not in str(listed[801])

    searched = server.call_tool_sync("wechat_core_moments_search", {"query": "UniqueHiddenFinderCopy99"})
    assert searched["matches"] == 0 and searched["posts"] == []

    img_exp = server.call_tool_sync("wechat_core_moments_image_export", {"tid": 801})
    assert img_exp.get("excluded") is True
    assert fetch_calls == []

    from types import SimpleNamespace

    route = SimpleNamespace(stream="s", instance=SimpleNamespace(grants=[]))
    soc = snapshot(
        View(reader, PrivacyPolicy(excluded_contacts=("wxid_secret",)), None, {"wxid_alice": route}),
        "timeline",
    )
    assert soc.posts["801"].media == []

    # Item 4 + known_leak_6: DAT video with conflicting attribution is rejected,
    # URL-hash visible image exports cleanly, and excluded_count is omitted.
    cache_res = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 10})
    assert "excluded_count" not in cache_res
    assert cache_res["skipped_unattributable"] == 0
    assert cache_res["count"] == 1
    assert cache_res["exported"][0]["kind"] == "image"
    assert Path(cache_res["exported"][0]["path"]).read_bytes() == vis_jpg

    # P1-8, P1-9, P1-10: 24-byte JPEG trailer hidden match, LivePhoto thumb overlap,
    # malformed URL on unrelated post, and mixed share selecting hidden Finder media_id.
    trail_jpg = vis_jpg + b"\x5c\x8a\xa9\xc0" + bytes(4) + hashlib.md5(vis_jpg).digest()
    mixed_post_xml = (
        "<SnsDataItem><TimelineObject><id>804</id><username>wxid_alice</username><createTime>1700000400</createTime>"
        "<ContentObject><type>7</type>"
        "<finderFeed><username>wxid_secret</username><mediaList><media><id>hid_pick</id><mediaType>2</mediaType>"
        "<url>https://example.invalid/hid_pick.jpg</url></media></mediaList></finderFeed>"
        "<mediaList><media><id>vis_keep</id><type>2</type><url>https://example.invalid/vis_keep.jpg</url></media></mediaList>"
        "</ContentObject></TimelineObject></SnsDataItem>"
    )
    bad_and_lp_xml = (
        "<SnsDataItem><TimelineObject><id>805</id><username>wxid_secret</username><createTime>1700000500</createTime>"
        "<ContentObject><type>1</type><mediaList>"
        f'<media><id>m_hid_trail</id><type>2</type><url md5="{vis_md5}">https://[bad/</url>'
        "<LivePhoto><liveMedia><thumb>https://example.invalid/alice_photo.jpg</thumb></liveMedia></LivePhoto>"
        "</media></mediaList></ContentObject></TimelineObject></SnsDataItem>"
    )
    with sqlite3.connect(dec / "sns" / "sns.db") as sdb:
        sdb.execute("INSERT INTO SnsTimeLine VALUES (804, 'wxid_alice', ?, '')", (mixed_post_xml,))
        sdb.execute("INSERT INTO SnsTimeLine VALUES (805, 'wxid_secret', ?, '')", (bad_and_lp_xml,))
        sdb.commit()
    # P1-9: mixed post selecting hidden Finder media_id is excluded before _fetch
    fetch_calls.clear()
    mix_exp = server.call_tool_sync("wechat_core_moments_image_export", {"tid": 804, "media_id": "hid_pick"})
    assert mix_exp.get("excluded") is True and fetch_calls == []
    # P1-8 & P1-10: LivePhoto thumb overlap + 24-byte trailer hidden MD5 rejected without crashing on bad URL
    (url_dir / url_hash[2:]).write_bytes(_v2(trail_jpg))
    res_p18 = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 10})
    assert res_p18.get("schema") != "wechat.core.error.v1" and res_p18["count"] == 0

    # R4-#7: opaque-named V2 DAT decrypting to visible image exports via decoded body MD5,
    # while opaque-named V2 DAT decrypting to unattributable image is rejected.
    with sqlite3.connect(dec / "sns" / "sns.db") as sdb:
        sdb.execute("DELETE FROM SnsTimeLine WHERE tid = 805")
        sdb.commit()
    (url_dir / url_hash[2:]).unlink()
    opaque_dir = container / "cache" / "2026-12" / "Sns" / "Img" / "ef"
    opaque_dir.mkdir(parents=True, exist_ok=True)
    unknown_jpg = vis_jpg.replace(b"\x7f\xff\xd9", b"\x7e\xff\xd9")
    (opaque_dir / ("a" * 30)).write_bytes(_v2(vis_jpg))
    (opaque_dir / ("b" * 30)).write_bytes(_v2(unknown_jpg))
    res_r4 = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 10})
    assert res_r4["count"] == 1 and res_r4["skipped_unattributable"] == 1
    assert Path(res_r4["exported"][0]["path"]).read_bytes() == vis_jpg

    # R5 #5: streaming MD5 hashes multi-chunk (>64 KiB) plaintext cache files without Path.read_bytes
    # and respects MAX_MOMENTS_BYTES size cap.
    big_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x08\x01\x01\x00\x00?\x00" + (b"\x55" * 70000) + b"\xff\xd9"
    big_md5 = hashlib.md5(big_jpg).hexdigest()
    big_with_trailer = big_jpg + b"\x5c\x8a\xa9\xc0" + bytes(4) + hashlib.md5(big_jpg).digest()
    with sqlite3.connect(dec / "sns" / "sns.db") as sdb:
        sdb.execute(
            "INSERT INTO SnsTimeLine VALUES (806, 'wxid_alice', ?, '')",
            (
                "<SnsDataItem><TimelineObject><id>806</id><username>wxid_alice</username><createTime>1700000600</createTime>"
                f"<ContentObject><type>1</type><mediaList><media><id>m_big</id><type>2</type><url md5=\"{big_md5}\">https://example.invalid/big.jpg</url></media></mediaList></ContentObject>"
                "</TimelineObject></SnsDataItem>",
            ),
        )
        sdb.commit()
    (opaque_dir / ("a" * 30)).unlink()
    (opaque_dir / ("b" * 30)).unlink()
    big_path = opaque_dir / ("c" * 30)
    big_path.write_bytes(big_with_trailer)
    orig_read_bytes = Path.read_bytes

    def _forbid_read_bytes(self):
        if self == big_path:
            raise AssertionError("read_bytes must not be used for cache MD5 attribution")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    res_stream = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 10})
    assert res_stream["count"] == 1 and res_stream["exported"][0]["bytes"] == len(big_with_trailer)
    import chatvault_mcp.mcp.server as mcp_srv_mod
    monkeypatch.setattr(mcp_srv_mod, "MAX_MOMENTS_BYTES", 1024)
    res_capped = server.call_tool_sync("wechat_core_moments_cache_export", {"limit": 10})
    assert res_capped["count"] == 0 and res_capped["skipped_unattributable"] == 1
    reader.shards.close()


def test_moments_round3_caps_idempotent_jpeg_padding_and_pagination_parse_count(tmp_path, monkeypatch):
    """Items 8, 9, 10: idempotent dossier caps + open redact caps, padded JPEG, and <=N parses on pagination."""
    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.db.sns_crypto import _is_complete_media
    from chatvault_mcp.mcp.server import create_mcp_server
    from tests.conftest import TEST_API_TOKEN, authenticated_api_client

    # Item 9: structural JPEG check accepts trailing zero padding, rejects truncated header
    valid_jpeg = (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\x7f\xff\xd9"
    )
    assert _is_complete_media(valid_jpeg, "jpg") is True
    assert _is_complete_media(valid_jpeg + b"\x00" * 64, "jpg") is True
    assert _is_complete_media(b"\xff\xd8\xff\xe0truncated-no-sos-eoi", "jpg") is False

    # Item 8: 101 comments/likes stay (101, True) across MCP list, dossier, and HTTP dossier,
    # and open redacted moments_search still caps to 100 and strips internal hints.
    dec = tmp_path / "decrypted"
    (dec / "sns").mkdir(parents=True)
    (dec / "contact").mkdir(parents=True)
    (dec / "message").mkdir(parents=True)
    (dec / "session").mkdir(parents=True)

    with sqlite3.connect(dec / "contact" / "contact.db") as cdb:
        cdb.execute("CREATE TABLE contact(id INT, username TEXT, local_type INT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', 1, '', 'Alice', 'Alice');")
        cdb.execute("INSERT INTO contact VALUES(2, 'wxid_secret', 1, '', 'Secret', 'Secret');")
        cdb.commit()
    with sqlite3.connect(dec / "session" / "session.db") as sdb:
        sdb.execute("CREATE TABLE SessionTable(username TEXT PRIMARY KEY, last_timestamp INT);")
        sdb.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1700001000);")
        sdb.commit()
    with sqlite3.connect(dec / "message" / "message_0.db") as mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        mdb.commit()

    import time

    recent_ts = int(time.time()) - 3600
    comments_101 = "".join(
        f"<user_comment><comment_id>{i}</comment_id><comment_64id>{i}</comment_64id>"
        f"<username>wxid_alice</username><nickname>Alice</nickname><content>c{i}</content>"
        f"<create_time>{recent_ts + i}</create_time><b_deleted>0</b_deleted></user_comment>"
        for i in range(1, 102)
    )
    likes_101 = "".join(
        f"<user_comment><username>wxid_alice</username><nickname>Alice</nickname>"
        f"<create_time>{recent_ts + i}</create_time><b_deleted>0</b_deleted></user_comment>"
        for i in range(1, 102)
    )
    post_101_xml = (
        "<SnsDataItem><TimelineObject>"
        f"<id>901</id><username>wxid_alice</username><createTime>{recent_ts}</createTime>"
        "<contentDesc>Big thread 13800138000</contentDesc>"
        "<ContentObject><type>28</type>"
        "<finderFeed><username>wxid_alice</username><nickname>Alice</nickname>"
        "<desc>Open finder desc</desc>"
        "<mediaList><media><id>fm1</id><type>2</type><url>https://example.invalid/a.jpg</url></media></mediaList>"
        "</finderFeed></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>901</tid><nickname>Alice</nickname>"
        f"<comment_user_list>{comments_101}</comment_user_list>"
        f"<like_user_list>{likes_101}</like_user_list>"
        "</LocalExtraInfo></SnsDataItem>"
    )
    with sqlite3.connect(dec / "sns" / "sns.db") as sdb:
        sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
        sdb.execute("INSERT INTO SnsTimeLine VALUES (901, 'wxid_alice', ?, '')", (post_101_xml,))
        sdb.commit()

    cfg_priv = Config(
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
    reader = HistoryReader(dec)
    server_priv = create_mcp_server(config=cfg_priv, reader=reader, core_only=True)
    dossier_mcp = server_priv.call_tool_sync("wechat_core_dossier", {"contact": "wxid_alice", "format": "json"})
    dm_post = dossier_mcp["moments"][0]
    assert len(dm_post["comments"]) == 100
    assert dm_post["comment_count"] == 101 and dm_post["comments_truncated"] is True
    assert dm_post["like_count"] == 101 and dm_post["likes_truncated"] is True

    app = create_api_app(config=cfg_priv, reader=reader, api_token=TEST_API_TOKEN)
    with authenticated_api_client(app) as client:
        dossier_http = client.get("/api/dossier/wxid_alice").json()
    dh_post = dossier_http["moments"][0]
    assert dh_post["comment_count"] == 101 and dh_post["comments_truncated"] is True
    assert dh_post["like_count"] == 101 and dh_post["likes_truncated"] is True

    # Open mode + redact=True search must still cap to 100 and strip internal _from_finder hints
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
    srch_open = server_open.call_tool_sync(
        "wechat_core_moments_search", {"query": "Big thread", "redact": True}
    )
    sp = srch_open["posts"][0]
    assert len(sp["comments"]) == 100 and sp["comments_truncated"] is True
    assert "_description_from_finder" not in sp
    assert all("_from_finder" not in m for m in sp.get("media", []))

    # Item 10: Paginating 401 rows with limit=1 must parse each row at most once (<= 401, not 1203)
    dec_pag = tmp_path / "dec_pag"
    (dec_pag / "sns").mkdir(parents=True)
    with sqlite3.connect(dec_pag / "sns" / "sns.db") as sdb:
        sdb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
        rows = [
            (
                i,
                "wxid_alice",
                f"<SnsDataItem><TimelineObject><id>{i}</id><username>wxid_alice</username>"
                f"<createTime>{1700000000 + i}</createTime><contentDesc>p{i}</contentDesc>"
                f"<ContentObject><type>1</type></ContentObject></TimelineObject></SnsDataItem>",
                "",
            )
            for i in range(1, 402)
        ]
        sdb.executemany("INSERT INTO SnsTimeLine VALUES (?, ?, ?, ?)", rows)
        sdb.commit()

    parse_calls = 0
    orig_parse = MomentsReader._parse

    def _counting_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(MomentsReader, "_parse", staticmethod(_counting_parse))
    mr_pag = MomentsReader(dec_pag)
    # Simulate paginated reads across multiple batches on the same reader
    mr_pag.posts(limit=1, offset=0)
    mr_pag.posts(limit=1, offset=200)
    mr_pag.posts(limit=1, offset=400)
    assert parse_calls == 401
    reader.shards.close()


def _interaction_db(tmp_path):
    _make_db(tmp_path)
    db = sqlite3.connect(tmp_path / "sns" / "sns.db")
    db.execute("""CREATE TABLE SnsMessage_tmp3(
        local_id INTEGER PRIMARY KEY, create_time INTEGER, type INTEGER, feed_id INTEGER,
        is_unread INTEGER, from_username TEXT, from_nickname TEXT,
        to_username TEXT, to_nickname TEXT, content TEXT,
        serialized_comment_buf BLOB, del_status INTEGER, is_relative_me INTEGER)""")
    return db


def test_moments_interactions_from_sns_message_tmp3(tmp_path):
    db = _interaction_db(tmp_path)
    db.executemany(
        """INSERT INTO SnsMessage_tmp3 VALUES(?, 100, ?, 42, 0, 'wxid_bob', 'Bob',
           'wxid_alice', 'Alice', ?, ?, ?, 1)""",
        [(1, 1, "", None, 0), (2, 2, "Great shot", None, 0),
         (3, 2, "", b"\x42\x08Awesome!", 0), (4, 2, "deleted", None, 1)],
    )
    db.commit()
    db.close()
    reader = MomentsReader(tmp_path)
    page = reader.interactions(feed_id=42)
    assert page["total"] == 3
    assert [item["content"] for item in page["interactions"]] == ["Awesome!", "Great shot", ""]
    assert page["interactions"][2]["type"] == "like"
    assert reader.interactions(interaction_type="like")["total"] == 1
    assert reader.interactions(interaction_type="comment")["total"] == 2
    with pytest.raises(ValueError):
        reader.interactions(interaction_type="unknown")


def test_interaction_visibility_before_counts_and_paging(tmp_path):
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.mcp.server import create_mcp_server

    (tmp_path / "contact").mkdir()
    contacts = sqlite3.connect(tmp_path / "contact" / "contact.db")
    contacts.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT)")
    contacts.executemany(
        "INSERT INTO contact VALUES(?, ?, '', '', 'Twin')", [(1, 'wxid_hidden'), (2, 'wxid_visible')]
    )
    contacts.commit()
    contacts.close()
    db = _interaction_db(tmp_path)
    hidden = ROW.replace("wxid_alice", "wxid_hidden").replace("42", "43")
    db.execute("INSERT INTO SnsTimeLine VALUES(43, 'wxid_hidden', ?, '')", (hidden,))
    db.execute("INSERT INTO SnsTimeLine VALUES(44, 'wxid_alice', '<broken>', '')")
    db.execute("INSERT INTO SnsTimeLine VALUES(45, 'wxid_hidden', ?, '')", (ROW,))
    db.executemany(
        """INSERT INTO SnsMessage_tmp3 VALUES(?, 100, 2, ?, 0, ?, 'Twin', ?, 'Other',
           'call 13800138000', NULL, 0, 1)""",
        [
            (1, 42, "wxid_visible", "wxid_other"),
            (2, 42, "wxid_visible", "wxid_other"),
            (3, 43, "wxid_visible", "wxid_other"),
            (4, 42, "wxid_hidden", "wxid_other"),
            (5, 42, "wxid_visible", "wxid_hidden"),
            (6, 99, "wxid_visible", "wxid_other"),
            (7, 44, "wxid_visible", "wxid_other"),
            (8, 45, "wxid_visible", "wxid_other"),
            (9, 42, "", "wxid_other"),
            (10, 42, "wxid_visible", ""),
        ],
    )
    db.commit()
    db.close()
    cfg = Config(db_dir=tmp_path, wechat_base_dir=tmp_path, keys_file=tmp_path / "keys.json",
                 decrypted_dir=tmp_path, decoded_image_dir=tmp_path / "decoded",
                 runtime_dir=tmp_path / "runtime", wxid="wxid_self", excluded_contacts=["wxid_hidden"])
    reader = HistoryReader(tmp_path)
    try:
        def tool():
            server = create_mcp_server(config=cfg, reader=reader, read_only=True, toolsets="moments")
            return lambda **kw: server.call_tool_sync("wechat_core_moments_interactions", kw)

        call = tool()
        page = call(limit=1, user="Twin")
        assert page["total"] == 2 and page["has_more"]
        assert page["interactions"][0]["local_id"] == 2
        page = call(limit=1, offset=1, redact=True)
        assert page["total"] == 2 and not page["has_more"]
        assert page["interactions"][0]["local_id"] == 1
        assert page["redacted"] and "13800138000" not in str(page)
        assert {"from_nickname", "to_nickname", "content"} <= set(page["spotlighting"]["untrusted_fields"])
        assert call(feed_id="42")["interactions"][0]["feed_id_str"] == "42"
        assert call(feed_id=43)["total"] == call(feed_id=99)["total"] == 0
        assert call(offset=2)["interactions"] == []
        assert "bad-input" not in str(call(feed_id="bad-input"))
        assert call(user="wxid_hidden")["interactions"] == []
        cfg.excluded_contacts = ["Twin"]
        assert tool()()["total"] == 0
        cfg.excluded_contacts = []
        opened = tool()
        assert "13800138000" not in str(opened(redact=True))
        assert opened(feed_id="42", user="wxid_visible", redact=True)["total"] == 4
    finally:
        reader.shards.close()


def test_interaction_bounds_and_legacy_schema(tmp_path):
    from chatvault_mcp.db.decompress import MAX_CONTENT_BYTES
    reader = MomentsReader(tmp_path)
    db = _interaction_db(tmp_path)
    db.executemany(
        """INSERT INTO SnsMessage_tmp3 VALUES(?, 100, 4, -2, 0, 'a', 'A', 'b', 'B', ?, ?, 0, 1)""",
        [(i, "", b"\x42\x02ok") for i in range(201)]
        + [(201, "", b"\x42\x03bad\x80"), (202, "x" * (MAX_CONTENT_BYTES + 1), None)],
    )
    db.commit()
    page = reader.interactions(limit=999, offset=-1, interaction_type="comment", since=100, until=100)
    assert len(page["interactions"]) == page["limit"] == 200 and page["has_more"]
    assert not page["interactions"][0]["content"]
    assert not page["interactions"][1]["content"]
    assert page["interactions"][2]["content"] == "ok"
    assert reader.interactions(feed_id=2**64 - 2)["total"] == 203
    assert reader.interactions(since=101)["total"] == reader.interactions(until=99)["total"] == 0
    db.execute("DROP TABLE SnsMessage_tmp3")
    db.close()
    assert reader.interactions()["total"] == 0
    assert reader.posts()["total"] == 1


@pytest.mark.parametrize("url", ["file:///tmp/demo", "https://a:b@example.org/", "https://[bad/", "https://x:bad/"])
def test_moments_rejects_unsafe_share_urls(url):
    xml = ROW.replace("<type>7</type>", f"<type>3</type><contentUrl>{url}</contentUrl>")
    assert MomentsReader._parse(42, "", xml)["url"] == ""

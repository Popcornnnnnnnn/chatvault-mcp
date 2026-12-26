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

    # Direct media + LivePhoto (stripped of secrets) + both FinderFeed media (including thumb-only!)
    assert len(post["media"]) == 3
    assert post["media"][0]["live_photo"]["md5"] == "55556666777788889999aaaabbbbcccc"
    assert "key" not in post["media"][0]["live_photo"]
    assert "token" not in post["media"][0]["live_photo"]
    assert "thumb_key" not in post["media"][0]
    assert post["media"][1]["type"] == "video" and post["media"][1]["thumb"] == "https://example.com/t1"
    assert post["media"][2]["type"] == "image" and post["media"][2]["thumb"] == "https://example.com/t2_only"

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

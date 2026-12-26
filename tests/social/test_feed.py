# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import base64
import hashlib
import io
import json
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from tests.social.conftest import LOGIN
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.social.archive import Archives, Selection
from chatvault_mcp.social.demo import ALICE, BOB
from chatvault_mcp.social.feed import Feed


def test_local_snapshot_author_age_missing_categories_and_registered_note(registered):
    root = registered.profile.snapshot() / "decrypted"
    with closing(sqlite3.connect(root / "favorite/favorite.db")) as db, db:
        xml = """<favitem type="18"><title>Topic</title><desc>Body</desc><datalist>
               <dataitem><datatitle>One</datatitle><datafmt>png</datafmt></dataitem>
               <dataitem/><dataitem><datatitle>Two</datatitle></dataitem></datalist></favitem>"""
        db.execute(
            "INSERT INTO fav_db_item(local_id,server_id,type,update_time,content,fromusr) VALUES(3,99,18,44,?,?)",
            (xml, ALICE),
        )
    feed = Feed(registered)
    result = feed.timeline(LOGIN)
    assert result["total"] == 1 and result["account"] == registered.profile.tag(registered.profile.account)
    assert 0 <= result["snapshot_age_seconds"] < 60 and not result["complete"]
    assert feed.post(LOGIN, "8001")["likes"] is None and feed.post(LOGIN, "8001")["comments"] is None
    assert feed.favorites(LOGIN, "checklist", label="work")["total"] == 1
    assert feed.favorites(LOGIN, kind="note")["total"] == 1
    note = feed.note(LOGIN, "99", check_media=True)
    assert [a["name"] for a in note["attachments"]] == ["One", "item-1", "Two"]
    assert all(a["status"] == "media_unmapped" for a in note["attachments"])
    with closing(sqlite3.connect(root / "favorite/favorite.db")) as db, db:
        db.execute("UPDATE fav_db_item SET content=? WHERE server_id=99", (xml.replace("Body", "Updated"),))
    assert feed.note(LOGIN, "99")["revision"] != note["revision"]


def test_timeline_album_and_interaction_visibility(social, monkeypatch):
    feed = Feed(social)
    timeline = feed.timeline(LOGIN)
    assert timeline["total"] == 3 and timeline["snapshot_age_seconds"] >= 0
    assert feed.timeline(LOGIN, author=ALICE)["total"] == 1
    post = feed.post(LOGIN, "8001", check_media=True)
    assert post["likes"] == [BOB] and post["comments"][1]["parent"] == "comment-one"
    assert [r["status"] for r in post["media"]] == ["available", "media_missing"]
    assert "location" not in post and feed.post(LOGIN, "8001", include_location=True)["location"] == "Sample cafe"
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
    assert feed.timeline(LOGIN)["total"] == 2
    filtered = feed.post(LOGIN, "8001")
    assert not filtered["likes"] and not filtered["comments"]
    assert BOB not in json.dumps(feed.post(LOGIN, "8002"))
    with pytest.raises(ConnectionProblem, match="author_unavailable"):
        feed.timeline(LOGIN, author=BOB)


def test_export_manifest_time_count_and_non_reusable_handle(social, profile):
    feed = Feed(social)
    export = Archives(social)
    end = feed.post(LOGIN, "8002")["created"]
    selection = Selection(login=LOGIN, until=end, limit=2, include_media=True)
    result = export.export(selection)
    assert result["posts"] == 2 and result["missing"] == 1 and result["state"] == "partial"
    raw = b""
    while True:
        page = export.read(LOGIN, result["handle"], len(raw), 500)
        raw += base64.b64decode(page["base64"])
        if page["next_offset"] is None:
            break
    assert result["sha256"] == hashlib.sha256(raw).hexdigest()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        posts = manifest["posts"]
        assert [row["id"] for row in posts] == ["8002", "8001"]
        assert "location" not in posts[1]
        for post in posts:
            item = post["media"][0]
            assert hashlib.sha256(archive.read(item["path"])).hexdigest() == item["sha256"]
        assert posts[1]["media"][1]["status"] == "media_missing" and "path" not in posts[1]["media"][1]
    saved = export.save(Selection(login=LOGIN, limit=1))
    assert saved["posts"] == 1 and saved["missing"] == 0
    path = Path(saved["path"])
    assert path.parent.parent == profile.root and path.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(path) as archive:
        assert archive.namelist() == ["manifest.json"] and json.loads(archive.read("manifest.json"))["has_more"]
    profile.update(grants=["read"])
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        export.read(LOGIN, result["handle"])
    assert feed.timeline(LOGIN)["total"] == 3


def test_favorites_combined_filters_and_exact_attachment_read(social):
    feed = Feed(social)
    assert feed.favorites(LOGIN, kind="link", label="notes")["total"] == 0
    assert feed.favorites(LOGIN, "agenda", "note", "work")["items"][0]["id"] == "9003"
    note = feed.note(LOGIN, "9003", check_media=True)
    assert [a["status"] for a in note["attachments"]] == ["available", "available", "media_missing"]
    data = feed.attachment(LOGIN, "note", "9003", note["revision"], 0)
    assert base64.b64decode(data["base64"]) == b"offline attachment\n"
    with pytest.raises(ConnectionProblem, match="revision_changed"):
        feed.attachment(LOGIN, "note", "9003", note["revision"] + 1, 0)
    with pytest.raises(ConnectionProblem, match="media_missing"):
        feed.attachment(LOGIN, "note", "9003", note["revision"], 2)


def test_local_snapshot_parses_local_extra_comments_likes_and_poiname(registered):
    root = registered.profile.snapshot() / "decrypted"
    xml = (
        "<SnsDataItem><TimelineObject>"
        f"<id>8001</id><username>{ALICE}</username><createTime>1700000000</createTime>"
        "<contentDesc>Hello</contentDesc>"
        "<location latitude=\"31.23\" longitude=\"121.47\" poiName=\"Harbor Pier\"/>"
        "</TimelineObject><LocalExtraInfo><tid>8001</tid><nickname>Alice</nickname>"
        "<comment_user_list>"
        f"<user_comment><comment_id>1</comment_id><comment_64id>501</comment_64id><username>{BOB}</username><content>Nice</content><b_deleted>0</b_deleted><ref_comment_64id>0</ref_comment_64id></user_comment>"
        f"<user_comment><comment_id>2</comment_id><comment_64id>502</comment_64id><username>{ALICE}</username><content>Thx</content><b_deleted>0</b_deleted><ref_comment_64id>501</ref_comment_64id></user_comment>"
        "</comment_user_list>"
        "<like_user_list>"
        f"<user_comment><username>{BOB}</username><b_deleted>0</b_deleted></user_comment>"
        "</like_user_list>"
        "</LocalExtraInfo></SnsDataItem>"
    )
    with closing(sqlite3.connect(root / "sns/sns.db")) as db, db:
        db.execute("UPDATE SnsTimeLine SET content=? WHERE tid=8001", (xml,))
    feed = Feed(registered)
    post = feed.post(LOGIN, "8001", include_location=True)
    assert post["location"] == "Harbor Pier"
    assert post["likes"] == [BOB]
    assert [c["id"] for c in post["comments"]] == ["501", "502"]
    assert post["comments"][1]["parent"] == "501"


def test_local_snapshot_rejects_moment_with_entity_declarations(registered):
    root = registered.profile.snapshot() / "decrypted"
    xml = (
        '<!DOCTYPE x [<!ENTITY a "expanded">]><SnsDataItem><TimelineObject>'
        f"<id>8001</id><username>{ALICE}</username><createTime>1700000000</createTime>"
        "<contentDesc>&a;</contentDesc></TimelineObject></SnsDataItem>"
    )
    with closing(sqlite3.connect(root / "sns/sns.db")) as db, db:
        db.execute("UPDATE SnsTimeLine SET content=? WHERE tid=8001", (xml,))
    assert "expanded" not in str(Feed(registered).timeline(LOGIN))

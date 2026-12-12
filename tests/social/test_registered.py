# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""The registered branch is exercised solely on generated, hand-labelled copies."""

import base64
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager

import pytest

from tests.social.conftest import LOGIN
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.demo import _make_demo_png
from wechat_mcp.social import local
from wechat_mcp.social.archive import Archives, Selection
from wechat_mcp.social.demo import ALICE, BOB, TEAM
from wechat_mcp.social.directory import Directory
from wechat_mcp.social.feed import Feed


@contextmanager
def edit(registered, section):
    db = registered.profile.snapshot() / f"decrypted/{section}/{section}.db"
    with closing(sqlite3.connect(db)) as handle, handle:
        yield handle


def replace_post(registered, body):
    xml = f"""<SnsDataItem><TimelineObject>
     <id>8001</id><username>{ALICE}</username><createTime>2000</createTime>
     <contentDesc>Planning</contentDesc>{body}</TimelineObject></SnsDataItem>"""
    with edit(registered, "sns") as db:
        db.execute("UPDATE SnsTimeLine SET content=? WHERE tid=8001", (xml,))


def test_selected_reader_does_not_parse_unrelated_collections(registered, monkeypatch):
    def unexpected(*args):
        pytest.fail("The directory must not scan social posts or favorite bodies")

    with monkeypatch.context() as m:
        for name in ["_moments", "_favorites", "_group"]:
            m.setattr(local, name, unexpected)
        assert Directory(registered).profile(LOGIN, ALICE)["id"] == ALICE
    with monkeypatch.context() as m:
        m.setattr(local, "_moments", unexpected)
        assert Feed(registered).favorites(LOGIN)["total"]
    monkeypatch.setattr(local, "_favorites", unexpected)
    assert Feed(registered).timeline(LOGIN)["total"]


def test_optional_account_categories_member_alias_and_hidden_roles(registered, monkeypatch):
    with edit(registered, "contact") as db:
        db.execute("ALTER TABLE contact ADD COLUMN account_kind TEXT")
        db.execute("UPDATE contact SET account_kind='official' WHERE username=?", (ALICE,))
        db.execute("UPDATE contact SET account_kind='service' WHERE username=?", (BOB,))
        db.execute("ALTER TABLE chatroom_member ADD COLUMN alias TEXT")
        db.execute("ALTER TABLE chatroom_member ADD COLUMN is_admin INTEGER")
        db.execute("UPDATE chatroom_member SET alias='Builder',is_admin=1 WHERE member_id=3")
    directory = Directory(registered)
    data = directory.search(LOGIN)
    assert not data["unsupported"] and data["sections"]["official"] == data["sections"]["service"] == 1
    assert directory.group(LOGIN, TEAM, "Builder")["items"][0]["role"] == "admin"
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "Builder")
    assert directory.group(LOGIN, TEAM, "Builder")["total"] == 0


def test_registered_post_requires_normalized_local_bytes_and_filters_nested_identities(registered, monkeypatch):
    data = _make_demo_png(10, 10)
    sha = hashlib.sha256(data).hexdigest()
    folder = registered.profile.snapshot() / "social-media"
    folder.mkdir(mode=0o700)
    asset = folder / sha
    asset.write_bytes(data)
    asset.chmod(0o600)
    replace_post(
        registered,
        f"""
        <location name="Cafe"/><likes><like author="{BOB}"/></likes>
        <comments><comment id="first" author="{BOB}">Question</comment>
        <comment id="second" author="{ALICE}" replyTo="first">Answer</comment></comments>
        <mediaList><media><type>image</type><url>do-not-fetch</url><variant>thumbnail</variant>
        <sha256>{sha}</sha256><size>{len(data)}</size></media></mediaList>""",
    )
    feed = Feed(registered)
    post = feed.post(LOGIN, "8001", include_location=True, check_media=True)
    assert post["location"] == "Cafe" and post["comments"][1]["parent"] == "first"
    assert post["media"][0]["variant"] == "thumbnail" and "do-not-fetch" not in json.dumps(post)
    attachment = feed.attachment(LOGIN, "post", "8001", post["revision"], 0)
    assert attachment["variant"] == "thumbnail" and attachment["revision"] == post["revision"]
    assert base64.b64decode(attachment["base64"]) == data
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
    post = feed.post(LOGIN, "8001")
    assert not post["likes"] and not post["comments"]
    asset.write_bytes(b"other")
    with pytest.raises(ConnectionProblem, match="media_changed"):
        feed.attachment(LOGIN, "post", "8001", post["revision"], 0)


def test_ambiguous_comment_id_and_malformed_timeline_never_get_a_complete_receipt(registered):
    replace_post(
        registered,
        f"""
        <comments><comment id="same" author="{ALICE}">First</comment>
        <comment id="same" author="{BOB}">Other</comment></comments>""",
    )
    feed = Feed(registered)
    archive = Archives(registered)
    page = feed.timeline(LOGIN)
    assert page["total"] == 1 and "incomplete_timeline" in page["gaps"]
    assert feed.post(LOGIN, "8001")["comments"] is None
    receipt = archive.export(Selection(login=LOGIN))
    assert receipt["state"] == "partial" and "incomplete_timeline" in receipt["gaps"]
    with edit(registered, "sns") as db:
        db.execute("DROP TABLE SnsTimeLine")
    assert "timeline_unavailable" in feed.timeline(LOGIN)["gaps"]
    with pytest.raises(ConnectionProblem, match="timeline_unavailable"):
        archive.save(Selection(login=LOGIN))
    assert not (registered.profile.root / "social-exports").exists()


def test_unavailable_archive_after_replacement_snapshot_change_or_expiry(registered, monkeypatch):
    archives = Archives(registered)
    first = archives.export(Selection(login=LOGIN))
    second = archives.export(Selection(login=LOGIN))
    with pytest.raises(ConnectionProblem, match="archive_unavailable"):
        archives.read(LOGIN, first["handle"])
    replace_post(registered, "<likes/>")
    with pytest.raises(ConnectionProblem, match="scope_changed"):
        archives.read(LOGIN, second["handle"])
    third = archives.export(Selection(login=LOGIN))
    with monkeypatch.context() as m:
        m.setattr("wechat_mcp.social.archive.time.monotonic", lambda: 10**15)
        with pytest.raises(ConnectionProblem, match="archive_expired"):
            archives.read(LOGIN, third["handle"])


def test_redirected_snapshot_folder_is_rejected(registered, tmp_path):
    sns = registered.profile.snapshot() / "decrypted/sns"
    alternate = tmp_path / "redirect"
    sns.rename(alternate)
    sns.symlink_to(alternate, target_is_directory=True)
    with pytest.raises(ConnectionProblem, match="snapshot_mismatch"):
        Feed(registered).timeline(LOGIN)


def test_missing_and_ambiguous_contacts_never_restore_excluded_ids(registered, monkeypatch):
    replace_post(
        registered,
        f"""
        <likes><like author="{BOB}"/></likes>
        <comments><comment id="first" author="{BOB}">Not visible</comment>
        <comment id="second" author="{ALICE}" replyTo="first">Nested</comment></comments>""",
    )
    with edit(registered, "contact") as db:
        db.execute("INSERT INTO contact(id,username,nick_name) VALUES(8,?,'Duplicate')", (BOB,))
    assert "ambiguous_contacts" in Directory(registered).search(LOGIN)["gaps"]
    post = Feed(registered).post(LOGIN, "8001")
    assert post["likes"] == post["comments"] == []
    with edit(registered, "contact") as db:
        db.execute("DELETE FROM contact WHERE username=?", (BOB,))
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
    filtered = Feed(registered).post(LOGIN, "8001")
    assert BOB not in json.dumps(filtered) and not filtered["comments"]
    assert not Directory(registered).group(LOGIN, TEAM, BOB)["items"]


def test_bad_optional_fields_and_favorite_rows_keep_the_rest(registered):
    replace_post(
        registered,
        f"""
        <location latitude="bad" longitude="7"/><likes><like/></likes>
        <comments><comment id="good" author="{ALICE}">Fine</comment></comments>""",
    )
    with edit(registered, "favorite") as db:
        db.execute(
            "INSERT INTO fav_db_item(local_id,server_id,type,update_time,content,fromusr) VALUES(5,104,18,50,?,?)",
            ("<favitem><title>Unclosed", ALICE),
        )
    feed = Feed(registered)
    post = feed.post(LOGIN, "8001", include_location=True)
    assert post["text"] == "Planning" and post["likes"] is None and post["location"] is None
    assert post["comments"][0]["id"] == "good" and "incomplete_timeline" in post["gaps"]
    favorites = feed.favorites(LOGIN)
    assert favorites["total"] >= 1 and "incomplete_favorites" in favorites["gaps"]
    assert all(i["id"] != "104" for i in favorites["items"])


def test_export_page_limit_marked_in_receipt(social):
    receipt = Archives(social).export(Selection(login=LOGIN, limit=1))
    assert receipt["posts"] == 1 and receipt["has_more"] and receipt["state"] == "completed"


def test_directory_metadata_failure_preserves_the_cause(registered, monkeypatch):
    def missing(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(local, "_directory", missing)
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
    with pytest.raises(ConnectionProblem, match="directory_unavailable"):
        Feed(registered).timeline(LOGIN)


def test_failed_save_removes_temporary_output(registered, monkeypatch):
    from wechat_mcp.social import archive

    original = archive.private_output

    @contextmanager
    def replace_after_staging(*args, **kwargs):
        with original(*args, **kwargs) as out:
            replace_post(registered, "<likes/>")
            yield out

    monkeypatch.setattr(archive, "private_output", replace_after_staging)
    with pytest.raises(ConnectionProblem, match="scope_changed"):
        Archives(registered).save(Selection(login=LOGIN))
    assert not list((registered.profile.root / "social-exports").iterdir())


def test_registered_media_requires_an_explicit_private_social_mapping(registered):
    data = _make_demo_png(16, 16)
    sha = hashlib.sha256(data).hexdigest()
    unrelated = registered.profile.snapshot() / "media"
    unrelated.mkdir(mode=0o700, exist_ok=True)
    (unrelated / sha).write_bytes(data)
    (unrelated / sha).chmod(0o600)
    replace_post(
        registered,
        f"<mediaList><media><type>image</type><sha256>{sha}</sha256><size>{len(data)}</size></media></mediaList>",
    )
    post = Feed(registered).post(LOGIN, "8001", check_media=True)
    assert post["media"][0]["status"] == "media_missing"
    assert not post["audience_observed"]


def test_archive_expiry_rechecked_before_returning_bytes(registered, monkeypatch):
    from types import SimpleNamespace

    from wechat_mcp.social import archive

    service = Archives(registered)
    times = iter([0, 119, 120])
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: next(times)))
    handle = service.export(Selection(login=LOGIN))["handle"]
    with pytest.raises(ConnectionProblem, match="archive_expired"):
        service.read(LOGIN, handle)
    with pytest.raises(ConnectionProblem, match="archive_unavailable"):
        service.read(LOGIN, handle)

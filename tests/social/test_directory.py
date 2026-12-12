# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import base64
import sqlite3
from contextlib import closing

import pytest

from tests.social.conftest import LOGIN
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.social.demo import ALICE, BOB, EMPTY, GUEST, PEER, TEAM
from wechat_mcp.social.directory import Directory


def test_contact_sections_duplicate_names_and_explicit_fields(social):
    directory = Directory(social)
    first = directory.search(LOGIN, "alice", limit=1)
    second = directory.search(LOGIN, "alice", offset=1)
    assert first["sections"]["person"] == 2 and first["has_more"]
    assert {first["items"][0]["id"], second["items"][0]["id"]} == {ALICE, PEER}
    assert directory.search(LOGIN, kind="official")["total"] == 1
    assert directory.search(LOGIN, kind="service")["total"] == 1
    assert directory.search(LOGIN, kind="group")["total"] == 3
    assert directory.group(LOGIN, EMPTY)["total"] == 0
    assert directory.search(LOGIN, "alice_pm", friends_only=True)["items"][0]["id"] == ALICE
    default = directory.profile(LOGIN, ALICE)
    assert not {"gender", "region", "phone", "email", "alias", "remark"} & default.keys()
    fields = ["gender", "region", "phone", "email", "alias"]
    detail = directory.profile(LOGIN, ALICE, fields)
    assert detail["region"] == "Demo Region" and detail["gender"] == "unspecified"
    assert detail["email"].endswith(".invalid") and detail["phone"] == "demo-phone"
    assert "phone" not in directory.profile(LOGIN, PEER, fields)


def test_directory_works_on_a_read_only_registered_snapshot(registered):
    bound = registered.profile
    path = bound.snapshot() / "decrypted/contact/contact.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE contact ADD COLUMN region TEXT")
        db.execute("ALTER TABLE contact ADD COLUMN tags TEXT")
        db.execute("ALTER TABLE contact ADD COLUMN gender INTEGER")
        db.execute("UPDATE contact SET tags=' one,one,two ',region='Example',gender=1 WHERE username=?", (ALICE,))
        db.execute("UPDATE contact SET nick_name=x'FF',remark=NULL,alias=NULL WHERE username=?", (BOB,))
    bound.update(grants=["read"])
    directory = Directory(registered)
    matches = directory.search(LOGIN)
    assert matches["sections"]["person"] == 2 and matches["sections"]["group"] == 1
    assert matches["unsupported"] == ["official", "service"]
    detail = directory.profile(LOGIN, ALICE, ["gender", "region", "labels"])
    assert detail["gender"] == "male" and detail["region"] == "Example" and len(detail["labels"]) == 2
    assert directory.profile(LOGIN, BOB)["display"] == BOB
    assert all(t["count"] == 1 for t in directory.tags(LOGIN)["items"])
    group = directory.group(LOGIN, TEAM)
    assert group["owner"] == ALICE and group["total"] == 2
    assert next(m for m in group["items"] if m["id"] == BOB)["role"] == "unknown"
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        directory.group_code(LOGIN, TEAM)


def test_tags_privacy_and_distinct_page_counts(social, monkeypatch):
    directory = Directory(social)
    first = directory.tags(LOGIN, "tag-work", limit=1)
    second = directory.tags(LOGIN, "tag-work", offset=1, limit=1)
    assert first["total"] == 2 and first["has_more"] and second["count"] == 1
    assert {first["items"][0]["id"], second["items"][0]["id"]} == {ALICE, BOB}
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", ALICE)
    assert directory.search(LOGIN, "Alice")["total"] == 1
    assert directory.tags(LOGIN, "tag-work")["total"] == 1
    assert directory.group(LOGIN, TEAM)["owner"] is None
    monkeypatch.setenv("WECHAT_EXCLUDED_TAGS", "Work")
    assert directory.search(LOGIN, "bob")["total"] == 0
    with pytest.raises(ConnectionProblem, match="tag_unavailable"):
        directory.tags(LOGIN, "tag-work")


def test_membership_roles_pinyin_and_nonfriend_mutual_groups(social, profile):
    directory = Directory(social)
    for query in ["Guest", GUEST, "ce shi fang ke", "测试访客"]:
        members = directory.group(LOGIN, TEAM, query)
        assert members["total"] == 1 and members["items"][0]["id"] == GUEST
    roles = {m["id"]: m["role"] for m in directory.group(LOGIN, TEAM)["items"]}
    assert roles[ALICE] == "owner" and roles[social.workspace.actor] == "admin" and roles[BOB] == "member"
    assert directory.shared(LOGIN, GUEST)["total"] == 2
    profile.update(conversations=[social.workspace.actor, TEAM, GUEST])
    assert directory.shared(LOGIN, GUEST)["total"] == 1
    assert directory.group(LOGIN, TEAM)["total"] == 2
    with pytest.raises(ConnectionProblem, match="contact_unavailable"):
        directory.profile(LOGIN, ALICE)


def test_group_code_requires_media_membership_and_freshness(social, monkeypatch):
    directory = Directory(social)
    code = directory.group_code(LOGIN, TEAM)
    assert base64.b64decode(code["base64"]).startswith(b"\x89PNG") and not code["joinable"]
    assert "base64" not in str(directory.group(LOGIN, TEAM))
    with pytest.raises(ConnectionProblem, match="code_unavailable"):
        directory.group_code(LOGIN, EMPTY)
    monkeypatch.setattr("time.time", lambda: code["expires"])
    with pytest.raises(ConnectionProblem, match="code_expired"):
        directory.group_code(LOGIN, TEAM)

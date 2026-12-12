# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import pytest
from pydantic import ValidationError

from tests.companion.test_connections import publish, rows
from tests.social.conftest import LOGIN, change
from tests.social.helpers import approve, request, run
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.social.actions import Actions
from wechat_mcp.social.demo import ALICE, BOB, GUEST, PEER, TEAM
from wechat_mcp.social.directory import Directory
from wechat_mcp.social.feed import Feed
from wechat_mcp.social.records import Contact


def test_labels_duplicate_rename_and_delete_conflict(social):
    actions = Actions(social)
    directory = Directory(social)
    created = run(social, request("tag_create", name="Trial"))["result_id"]
    assert directory.tags(LOGIN, created)["total"] == 0
    with pytest.raises(ConnectionProblem, match="tag_name_conflict"):
        actions.preview(request("tag_create", key="duplicate", name="ＴＲＩＡＬ"))
    delete = request("tag_delete", created)
    stale = actions.preview(delete)
    run(social, request("tag_rename", created, name="Renamed"))
    assert actions.simulate(delete, approve(stale))["reason"] == "revision_changed"
    assert directory.tags(LOGIN, created)["name"] == "Renamed"
    run(social, request("tag_delete", created, 2))
    with pytest.raises(ConnectionProblem, match="tag_unavailable"):
        directory.tags(LOGIN, created)


def test_tag_per_member_partial_and_all_skipped(social):
    directory = Directory(social)
    added = run(social, request("tag_add", "tag-work", members=[PEER, GUEST, ALICE]), state="partial")
    assert [i["reason"] for i in added["items"]] == ["added", "ineligible", "already_member"]
    removed = run(social, request("tag_remove", "tag-work", 2, members=[BOB, GUEST]), state="partial")
    assert [i["changed"] for i in removed["items"]] == [True, False]
    rejected = run(social, request("tag_add", "tag-work", 3, members=[PEER, ALICE]), state="rejected")
    assert not any(i["changed"] for i in rejected["items"])
    assert {i["id"] for i in directory.search(LOGIN, tag_id="tag-work")["items"]} == {ALICE, PEER}
    assert directory.tags(LOGIN, "tag-work")["revision"] == 3


def test_exact_100_member_batch_and_boundaries(social, profile):
    people = {
        f"demo_batch_{n}": Contact(id=f"demo_batch_{n}", name="Member", kind="person", friend=True, blocked=False)
        for n in range(100)
    }
    (instance,) = rows(profile)
    instance["conversations"].extend({"id": key, "head": 0, "events": []} for key in people)
    publish(profile, instance)
    profile.update(conversations=profile.policy().conversations + list(people))
    change(social, contacts=people)
    for members in ([], [ALICE, ALICE], [*people, ALICE]):
        with pytest.raises(ValidationError):
            request("tag_add", "tag-empty", members=members)
    result = run(social, request("tag_add", "tag-empty", members=list(people)))
    assert len(result["items"]) == 100 and all(i["changed"] for i in result["items"])
    assert Directory(social).tags(LOGIN, "tag-empty")["total"] == 100


def test_remarks_and_each_permission_round_trip(social):
    directory = Directory(social)
    fields = ["remark", "permissions", "blocked", "starred"]

    def detail():
        return directory.profile(LOGIN, ALICE, fields)

    original = detail()
    run(social, request("contact_remark", ALICE, text="Different"))
    assert detail()["remark"] == "Different"
    run(social, request("contact_remark", ALICE, 2, text=""))
    assert "remark" not in detail()
    for setting in ("chat_only", "hide_their_moments", "hide_my_moments", "starred", "blocked"):
        for enabled in (True, False):
            before = detail()
            run(social, request("contact_setting", ALICE, before["revision"], setting=setting, enabled=enabled))
            expected = before.copy()
            expected["revision"] += 1
            if setting in expected["permissions"]:
                expected["permissions"][setting] = enabled
            else:
                expected[setting] = enabled
            assert detail() == expected
            hidden = enabled and setting in ("chat_only", "hide_their_moments", "blocked")
            assert Feed(social).timeline(LOGIN, author=ALICE)["total"] == int(not hidden)
    assert detail()["permissions"] == original["permissions"]


@pytest.mark.parametrize("target", [BOB, TEAM])
def test_card_requires_two_bound_identities(social, target):
    actions = Actions(social)
    req = request("contact_card", ALICE, destination=target)
    preview = actions.preview(req)
    for wrong in ({"approved": False}, {"subject": PEER}, {"destination": PEER}, {"confirmation": "0" * 64}):
        with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
            actions.simulate(req, approve(preview, **wrong))
    assert actions.get(LOGIN, req.idempotency_key)["attempts"] == 0
    receipt = run(social, req)
    with social.read(LOGIN) as view:
        event = view.data.events[receipt["result_id"]]
        assert event.subject == ALICE and event.destination == target and event.subject_revision == 1


def test_request_accept_checks_expiry_subject_and_revision(social):
    actions = Actions(social)
    directory = Directory(social)
    expired, pending = directory.requests(LOGIN)["items"]
    assert expired["expired"] and not pending["expired"]

    def accept(row, subject=None, revision=1):
        return request("friend_accept", subject or row["subject"], request_id=row["id"], request_revision=revision)

    for req, reason in (
        (accept(expired), "request_expired"),
        (accept(pending, GUEST), "request_unavailable"),
        (accept(pending, revision=2), "revision_changed"),
    ):
        with pytest.raises(ConnectionProblem, match=reason):
            actions.preview(req)
    run(social, accept(pending))
    assert directory.profile(LOGIN, pending["subject"])["friend"]
    assert directory.requests(LOGIN)["items"] == [expired]
    with pytest.raises(ConnectionProblem, match="not_eligible"):
        actions.preview(request("friend_accept", pending["subject"], 2, request_id=pending["id"], request_revision=1))


def test_outgoing_request_group_membership_and_no_blind_retry(social):
    actions = Actions(social)
    other = "wxid_test_social_other"
    with pytest.raises(ConnectionProblem, match="membership_required"):
        actions.preview(request("friend_request", other, greeting="Hello", group=TEAM))
    for who, via in ((other, None), (GUEST, TEAM)):
        req = request("friend_request", who, key=who, greeting="Hello", group=via)
        preview = actions.preview(req)
        assert preview["preview"]["change"]["greeting"] == "Hello"
        result = run(social, req)
        assert actions.simulate(req, approve(preview)) == result
        assert not Directory(social).profile(LOGIN, who)["friend"]
        with pytest.raises(ConnectionProblem, match="already_requested"):
            actions.preview(request("friend_request", who, key="again", greeting="Again"))
    with social.read(LOGIN) as view:
        assert len(view.data.events) == 2


def test_delete_requires_history_and_label_confirmation(social):
    directory = Directory(social)
    actions = Actions(social)
    with pytest.raises(ValidationError):
        request("friend_delete", BOB, retain_history=False)
    req = request("friend_delete", BOB, retain_history=True)
    preview = actions.preview(req)
    assert preview["preview"]["details"]["history_count"] > 0
    for wrong in ({"retain_history": False}, {"affected": []}):
        with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
            actions.simulate(req, approve(preview, **wrong))
    assert run(social, req)["history_preserved"]
    assert not directory.profile(LOGIN, BOB)["friend"]
    assert directory.profile(LOGIN, BOB, ["labels"])["labels"] == []
    with social.read(LOGIN) as view:
        assert view.scope.view.exact(BOB, "5201")


def test_retention_approval_covers_more_labels_than_registered_contacts(social):
    from wechat_mcp.social.records import Tag

    tags = {f"tag-{i}": Tag(id=f"tag-{i}", name=f"Tag {i}", members=[BOB]) for i in range(129)}
    change(social, tags=tags)
    req = request("friend_delete", BOB, retain_history=True)
    preview = Actions(social).preview(req)
    assert len(approve(preview).affected) == 130
    assert run(social, req)["history_preserved"]
    assert not Directory(social).profile(LOGIN, BOB, ["labels"])["labels"]


def test_hidden_tag_names_are_not_a_conflict_oracle(social, monkeypatch):
    monkeypatch.setenv("WECHAT_EXCLUDED_TAGS", "Work,Hidden")
    for name in ("Work", "Hidden"):
        with pytest.raises(ConnectionProblem, match="tag_unavailable"):
            Actions(social).preview(request("tag_create", name=name))


def test_unsupported_approval_size_never_issues_a_preview(social):
    from wechat_mcp.social.intents import MAX_AFFECTED
    from wechat_mcp.social.records import Tag

    tags = {f"tag-{i}": Tag(id=f"tag-{i}", name=f"Label {i}", members=[BOB]) for i in range(MAX_AFFECTED)}
    change(social, tags=tags)
    with pytest.raises(ConnectionProblem, match="too_many_affected"):
        Actions(social).preview(request("friend_delete", BOB, retain_history=True))
    with social.workspace.open(LOGIN) as db:
        assert not db.execute("SELECT 1 FROM operations").fetchall()


def test_names_with_no_visible_members_never_affect_the_preview_result(social, monkeypatch):
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", f"{ALICE},{BOB}")
    names = Directory(social).tags(LOGIN)
    assert [label["id"] for label in names["items"]] == ["tag-empty"]
    actions = Actions(social)
    for name in ("Work", "W O R K", "Unoccupied"):
        for req in (request("tag_create", name=name), request("tag_rename", "tag-empty", name=name)):
            with pytest.raises(ConnectionProblem, match="tag_unavailable"):
                actions.preview(req)
    with social.workspace.open(LOGIN) as db:
        assert db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0
    # Membership in a visible, complete label is independent of global name uniqueness.
    run(social, request("tag_add", "tag-empty", members=[PEER]))
    assert Directory(social).tags(LOGIN, "tag-empty")["total"] == 1

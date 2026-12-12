# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import pytest
from pydantic import ValidationError

from tests.social.conftest import LOGIN, change
from tests.social.helpers import approve, request, run
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.social.actions import Actions
from wechat_mcp.social.demo import ALICE, BOB, GUEST, PEER, TEAM
from wechat_mcp.social.feed import Feed


def test_like_as_self_and_reply_to_one_visible_comment(social):
    actions = Actions(social)
    feed = Feed(social)
    actor = social.workspace.actor
    for rev, enabled in ((1, True), (2, False)):
        run(social, request("post_like", "8001", rev, enabled=enabled))
        assert feed.post(LOGIN, "8001")["likes"] == ([BOB, actor] if enabled else [BOB])
    with pytest.raises(ConnectionProblem, match="likes_unobserved"):
        actions.preview(request("post_like", "8003", key="undetermined", enabled=True))
    comment = run(social, request("post_comment", "8001", 3, text="Test"))
    reply = request("post_comment", "8001", 4, text="Placeholder", parent="comment-one")
    preview = actions.preview(reply)
    assert preview["preview"]["details"]["reply_to"]["author"] == BOB
    assert preview["preview"]["confirm"]["destination"] == BOB
    added = run(social, reply)
    comments = feed.post(LOGIN, "8001")["comments"]
    assert comments[-2] == {"id": comment["result_id"], "text": "Test", "author": actor, "parent": None}
    assert comments[-1] == {"id": added["result_id"], "text": "Placeholder", "author": actor, "parent": "comment-one"}


def test_parent_disappears_without_a_revision_bump(social):
    actions = Actions(social)
    req = request("post_comment", "8001", text="Rehearsal", parent="comment-two")
    preview = actions.preview(req)
    with social.read(LOGIN) as view:
        post = view.data.posts["8001"]
    change(social, posts={post.id: post.model_copy(update={"comments": post.comments[:1]})})
    result = actions.simulate(req, approve(preview))
    assert result["state"] == "rejected" and result["reason"] == "comment_unavailable"
    assert len(Feed(social).post(LOGIN, "8001")["comments"]) == 1


@pytest.mark.parametrize(
    ("audience", "args", "recipients"),
    [
        ("self", {}, []),
        ("friends", {"assets": ["video"], "mentions": [BOB]}, [ALICE, BOB, PEER]),
        (
            "selected",
            {"labels": ["tag-work"], "people": [ALICE], "mentions": [ALICE], "assets": ["photo"]},
            [ALICE, BOB],
        ),
    ],
)
def test_exact_audience_media_and_author_only_delete(social, audience, args, recipients):
    actions = Actions(social)
    feed = Feed(social)
    req = request("post_publish", text="Text", audience=audience, **args)
    preview = actions.preview(req)
    assert preview["preview"]["confirm"]["affected"] == sorted(recipients)
    with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
        actions.simulate(req, approve(preview, affected=recipients + [GUEST]))
    added = run(social, req)
    post = feed.post(LOGIN, added["result_id"], check_media=True)
    assert post["text"] == "Text" and post["author"] == social.workspace.actor
    assert post["recipients"] == sorted(recipients) and post["mentions"] == args.get("mentions", [])
    assert post["labels"] == args.get("labels", [])
    assert [m["status"] for m in post["media"]] == ["available"] * len(args.get("assets", []))
    with pytest.raises(ConnectionProblem, match="not_owner"):
        actions.preview(request("post_delete", "8001"))
    deleted = run(social, request("post_delete", post["id"]))
    assert deleted == actions.preview(request("post_delete", post["id"]))
    with pytest.raises(ConnectionProblem, match="post_unavailable"):
        feed.post(LOGIN, post["id"])


def test_no_fallback_for_invalid_assets_mentions_or_changed_labels(social):
    actions = Actions(social)
    for fields in (
        {"audience": "selected"},
        {"audience": "self", "mentions": [ALICE]},
        {"audience": "friends", "labels": ["tag-work"]},
        {"audience": "friends", "assets": ["photo", "photo"]},
        {"audience": "friends", "assets": [f"photo-{n}" for n in range(10)]},
    ):
        with pytest.raises(ValidationError):
            request("post_publish", text="Sample", **fields)
    for extra, reason in (
        ({"assets": ["photo", "video"]}, "invalid_media_set"),
        ({"assets": ["file"]}, "invalid_media_set"),
        ({"mentions": [PEER]}, "mention_outside_audience"),
        ({"people": [GUEST]}, "friend_required"),
    ):
        with pytest.raises(ConnectionProblem, match=reason):
            actions.preview(request("post_publish", text="Draft", audience="selected", labels=["tag-work"], **extra))
    req = request("post_publish", text="Test", audience="selected", labels=["tag-work"])
    preview = actions.preview(req)
    run(social, request("tag_add", "tag-work", members=[PEER]))
    stale = actions.simulate(req, approve(preview))
    assert stale["state"] == "rejected" and stale["reason"] == "stale_preview"
    assert Feed(social).timeline(LOGIN)["total"] == 3
    run(social, request("contact_setting", PEER, setting="hide_my_moments", enabled=True))
    with pytest.raises(ConnectionProblem, match="audience_unavailable"):
        actions.preview(request("post_publish", key="label", text="Sample", audience="selected", labels=["tag-work"]))


def test_own_note_creation_revision_and_attachment_order(social):
    actions = Actions(social)
    feed = Feed(social)
    created = run(social, request("note_create", title="My list", text="First", assets=["photo", "file"]))
    identifier = created["result_id"]
    assert feed.favorites(LOGIN, query="My list", kind="note")["items"][0]["id"] == identifier
    old = feed.note(LOGIN, identifier, True)
    assert [i["kind"] for i in old["attachments"]] == ["image", "file"]
    remove = request("note_delete", identifier)
    preview = actions.preview(remove)
    run(social, request("note_edit", identifier, title="Next", text="Second"))
    current = feed.note(LOGIN, identifier, True)
    assert current["attachments"] == old["attachments"] and current["text"] == "Second" and current["revision"] == 2
    assert actions.simulate(remove, approve(preview))["reason"] == "revision_changed"
    run(social, request("note_delete", identifier, 2))
    with pytest.raises(ConnectionProblem, match="note_unavailable"):
        feed.note(LOGIN, identifier)


def test_note_share_single_friend_and_changed_attachment(social):
    actions = Actions(social)
    feed = Feed(social)
    for target in (TEAM, GUEST):
        with pytest.raises(ConnectionProblem, match="friend_required"):
            actions.preview(request("note_share", "9003", destination=target))
    with pytest.raises(ValidationError):
        request("note_share", "9003", destination=[ALICE, BOB])
    req = request("note_share", "9003", destination=ALICE)
    preview = actions.preview(req)
    with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
        actions.simulate(req, approve(preview, destination=PEER))
    old = feed.note(LOGIN, "9003", True)
    assert old["attachments"][2]["status"] == "media_missing"
    run(social, request("note_edit", "9003", title="Trial", text="Preserve all slots"))
    assert feed.note(LOGIN, "9003", True)["attachments"] == old["attachments"]
    assert actions.simulate(req, approve(preview))["reason"] == "revision_changed"
    run(social, request("note_share", "9003", 2, destination=ALICE))
    with social.read(LOGIN) as view:
        (event,) = view.data.events.values()
        assert event.subject == "9003" and event.subject_revision == 2 and event.destination == ALICE
        path = view.scope.folder / view.data.assets["file"].sha256
    edit = request("note_edit", "9003", 2, title="Changed", text="Blocked")
    preview = actions.preview(edit)
    path.write_bytes(b"unexpected")
    assert actions.simulate(edit, approve(preview))["reason"] == "stale_preview"
    assert feed.note(LOGIN, "9003")["revision"] == 2


@pytest.mark.parametrize("field", ["friend", "blocked", "chat_only", "hide_my_moments"])
def test_cannot_assume_an_unobserved_audience_permission(social, field):
    with social.read(LOGIN) as view:
        person = view.contact(ALICE)
    change(social, contacts={ALICE: person.model_copy(update={field: None})})
    with pytest.raises(ConnectionProblem, match="incomplete_audience"):
        Actions(social).preview(request("post_publish", text="Example", audience="friends"))

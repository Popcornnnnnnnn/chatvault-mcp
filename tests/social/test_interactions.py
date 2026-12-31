# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Opt-in Moments interactions on the private synthetic fixture only."""

import json
import sys

import pytest
from pydantic import ValidationError

from tests.messaging.test_action_stdio import client
from tests.social.conftest import LOGIN, change
from tests.social.helpers import approve, request, run
from tests.social.test_cli import args
from tests.social.test_stdio import call, cli, config, initialize
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.messaging.model import digest
from chatvault_mcp.social.actions import Actions
from chatvault_mcp.social.demo import ALICE, BOB
from chatvault_mcp.social.feed import Feed
from chatvault_mcp.social.intents import Request


def interaction(kind, subject="8001", revision=1, **kwargs):
    original = request(kind, subject, revision, **kwargs)
    return Request(**{**original.model_dump(), "moments_adapter": "synthetic"})


def test_adapter_is_explicit_and_bound_to_the_review(social):
    actions = Actions(social)
    legacy = request("post_like", "8001", enabled=True)
    original = legacy.model_dump(exclude={"moments_adapter"})
    assert legacy.fingerprint() == digest("social-change.v1", original)
    with pytest.raises(ValidationError):
        Request(**original, moments_adapter="native")
    with pytest.raises(ValidationError):
        interaction("post_delete")
    req = interaction("post_like", enabled=True)
    preview = actions.preview(req)
    assert "interaction" not in preview and not preview["fixture_verified"]
    for overrides in ({"approved": False}, {"subject": "8002"}):
        with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
            actions.simulate(req, approve(preview, **overrides))
    with pytest.raises(ConnectionProblem, match="intent_conflict"):
        actions.simulate(legacy, approve(preview))
    assert actions.get(LOGIN, req.idempotency_key)["attempts"] == 0
    assert Feed(social).post(LOGIN, "8001")["likes"] == [BOB]
    assert "interaction" not in run(social, request("post_like", "8001", key="legacy", enabled=True))
    stale = actions.simulate(req, approve(preview))
    assert stale["state"] == "rejected" and stale["reason"] == "revision_changed"
    assert "interaction" not in stale


def test_refuse_unknown_unobserved_ambiguous_and_hidden_targets(social, monkeypatch):
    actions = Actions(social)
    for req, code in (
        (interaction("post_like", "missing", enabled=True), "post_unavailable"),
        (interaction("post_like", revision=2, enabled=True), "revision_changed"),
        (interaction("post_like", "8003", enabled=True), "likes_unobserved"),
        (interaction("post_like", enabled=False), "unchanged"),
        (interaction("post_comment", "8003", text="Hello"), "comments_unobserved"),
        (interaction("post_comment", "8002", text="Hello", parent="comment-one"), "comment_unavailable"),
    ):
        with pytest.raises(ConnectionProblem, match=code):
            actions.preview(req)
    with social.read(LOGIN) as view:
        post = view.data.posts["8001"].model_copy(update={"likes": [view.actor, view.actor]})
    change(social, posts={post.id: post})
    with pytest.raises(ConnectionProblem, match="ambiguous_like"):
        actions.preview(interaction("post_like", enabled=False))
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
    with pytest.raises(ConnectionProblem, match="comment_unavailable"):
        actions.preview(interaction("post_comment", parent="comment-two", text="Hidden ancestor"))


def test_reply_binds_parent_and_refuses_same_revision_substitution(social):
    actions = Actions(social)
    req = interaction("post_comment", text="Sample", parent="comment-one")
    with social.read(LOGIN) as view:
        post = view.data.posts["8001"].model_copy(update={"text": "Sample " + BOB})
    change(social, posts={post.id: post})
    preview = actions.preview(req)
    details = preview["preview"]["details"]
    assert BOB not in details["post_text"] and details["reply_to"]["id"] == "comment-one"
    with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
        actions.simulate(req, approve(preview, destination=ALICE))
    post.comments[0] = post.comments[0].model_copy(update={"text": "Replacement"})
    change(social, posts={post.id: post})
    result = actions.simulate(req, approve(preview))
    assert result["state"] == "rejected" and result["reason"] == "stale_preview"
    assert len(Feed(social).post(LOGIN, post.id)["comments"]) == 2


def test_damaged_unlike_evidence_cannot_claim_success_or_trigger_replay(social):
    liked = run(social, interaction("post_like", enabled=True))
    assert liked["interaction"]["liked"] is True
    actions = Actions(social)
    req = interaction("post_like", revision=2, enabled=False)
    approval = approve(actions.preview(req))
    winner, claim = actions._reserve(req, approval)
    assert winner
    actions._apply(req, claim)
    with social.workspace.open(LOGIN, write=True) as db:
        evidence = json.loads(db.execute("SELECT outcomes FROM operations WHERE id=?", (claim["id"],)).fetchone()[0])
        del evidence["interaction"]["post_id"]
        db.execute("UPDATE operations SET outcomes=? WHERE id=?", (json.dumps(evidence), claim["id"]))
    receipt = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert receipt["state"] == "unknown" and receipt["reason"] == "evidence_mismatch"
    assert "interaction" not in receipt and actions.simulate(req, approval) == receipt
    post = Feed(social).post(LOGIN, "8001")
    assert post["revision"] == 3 and post["likes"] == [BOB]


def test_lost_reply_requires_independent_visible_readback(social):
    actions = Actions(social)
    req = interaction("post_comment", text="Private fixture reply", parent="comment-one")
    approval = approve(actions.preview(req))
    winner, claim = actions._reserve(req, approval)
    assert winner
    actions._apply(req, claim)
    with social.workspace.open(LOGIN) as db:
        assert req.change.text not in db.execute("SELECT outcomes FROM operations").fetchone()[0]
    with social.read(LOGIN) as view:
        author = view.contact(ALICE)
    # The post is identical, but its author is no longer visible in Moments.
    change(social, contacts={ALICE: author.changed(hide_their_moments=True)})
    pending = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert pending["state"] == "unknown" and "interaction" not in pending and not pending["fixture_verified"]
    assert actions.simulate(req, approval) == pending
    change(social, contacts={ALICE: author})
    result = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert result["fixture_verified"] and result["attempts"] == 1 and result["interaction"]["action"] == "reply"
    assert actions.simulate(req, approval) == result
    assert len(Feed(social).post(LOGIN, "8001")["comments"]) == 3


@pytest.mark.skipif(sys.platform != "darwin", reason="Companion subprocess requires macOS")
async def test_owner_cli_and_stdio_share_one_review_and_verified_receipt(tmp_path, binary):
    root = tmp_path / "alpha"
    initialize(root)
    command = args(root, binary)
    login = LOGIN.model_dump()
    async with client(config(root, binary, "--social-sandbox")) as sdk:
        for revision, (action, fields) in enumerate(
            [
                ("like", {"enabled": True}),
                ("unlike", {"enabled": False}),
                ("comment", {"text": "Sample"}),
                ("reply", {"parent": "comment-one", "text": "Ready"}),
            ],
            start=1,
        ):
            kind = "post_like" if "enabled" in fields else "post_comment"
            req = interaction(kind, revision=revision, **fields).model_dump()
            review = cli(*command, "preview", "--sandbox", payload={"request": req})
            assert review == await call(sdk, "preview", request=req)
            preview = review["preview"]
            summary = preview["details"]["summary"]
            assert summary.lower().startswith(action) and "8001" in summary and f"revision {revision}" in summary
            if action == "reply":
                assert "comment-one" in summary and preview["confirm"]["destination"] == BOB
            result = await call(sdk, "simulate", request=req, approval=approve(review).model_dump())
            assert result["state"] == "simulated" and result["fixture_verified"]
            effect = result["interaction"]
            assert effect == preview["details"]["expected"]
            assert effect["adapter"] == "synthetic" and effect["action"] == action and effect["post_id"] == "8001"
            lookup = {"login": login, "idempotency_key": req["idempotency_key"], "reconcile": True}
            assert result == cli(*command, "operation_get", "--sandbox", payload=lookup)
            post = await call(sdk, "post", login=login, post_id="8001")
            assert post["revision"] == effect["revision"] == revision + 1
            if kind == "post_like":
                assert (preview["actor"] in post["likes"]) == effect["liked"] == fields["enabled"]
            else:
                added = post["comments"][-1]
                assert added["id"] == result["result_id"] == effect["comment_id"]
                assert added["parent"] == effect["parent"] == fields.get("parent")
                assert added["text"] == fields["text"] and added["author"] == preview["actor"]
                assert fields["text"] not in json.dumps(result)

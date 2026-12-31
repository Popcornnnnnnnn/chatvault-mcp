# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Opt-in Moments publishing on a private demo only."""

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
from chatvault_mcp.social.actions import Actions
from chatvault_mcp.social.demo import ALICE, BOB, GUEST, PEER
from chatvault_mcp.social.feed import Feed
from chatvault_mcp.social.intents import Request


def publication(audience="self", text="Demo post", **fields):
    return Request(
        login=LOGIN,
        idempotency_key="publish-1",
        moments_adapter="synthetic",
        change=dict(kind="post_publish", text=text, audience=audience, **fields),
    )


def test_private_review_requires_the_exact_intent_and_only_creates_one_post(social):
    actions, feed = Actions(social), Feed(social)
    req = publication()
    before = feed.timeline(LOGIN)
    review = actions.preview(req)
    preview = review["preview"]
    facts = preview["details"]
    assert review["state"] == "previewed" and not review["fixture_verified"] and "publication" not in review
    assert preview["login"] == LOGIN.model_dump() and facts["account"] == before["account"]
    assert preview["actor"] == facts["author"] == social.workspace.actor
    assert facts["post_text"] == req.change.text and facts["audience_observed"]
    assert facts["audience"] == "self" and facts["recipients"] == preview["confirm"]["affected"] == []
    assert facts["author"] in facts["summary"] and "self" in facts["summary"]
    assert feed.timeline(LOGIN)["items"] == before["items"]
    approval = approve(review)
    for overrides in ({"approved": False}, {"subject": "8002"}, {"affected": [BOB]}):
        with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
            actions.simulate(req, approve(review, **overrides))
    legacy = request("post_publish", key=req.idempotency_key, text=req.change.text, audience="self")
    for changed in (legacy, publication(text="Other"), publication("friends")):
        with pytest.raises(ConnectionProblem, match="intent_conflict"):
            actions.simulate(changed, approval)
    assert actions.get(LOGIN, req.idempotency_key)["attempts"] == 0
    receipt = run(social, req)
    assert (
        receipt["publication"]
        == facts["expected"]
        == {
            "adapter": "synthetic",
            "action": "publish",
            "post_id": preview["confirm"]["subject"],
            "revision": 1,
            "audience": "self",
            "recipient_count": 0,
            "media_count": 0,
        }
    )
    assert receipt["result_id"] == receipt["publication"]["post_id"]
    assert actions.simulate(req, approval) == actions.preview(req) == receipt
    assert feed.timeline(LOGIN)["total"] == before["total"] + 1
    post = feed.post(LOGIN, receipt["result_id"])
    assert post["text"] == req.change.text and post["author"] == preview["actor"]
    assert post["audience_observed"] and post["audience"] == "self" and post["recipients"] == []
    assert "publication" not in run(social, request("post_publish", text="Legacy", audience="self"))


def test_unknown_identity_or_visibility_never_defaults_to_an_audience(social):
    actions = Actions(social)
    unobserved = Feed(social).post(LOGIN, "8001")
    assert not unobserved["audience_observed"] and unobserved["audience"] is None
    for value in (None, "unknown", "public"):
        with pytest.raises(ValidationError):
            publication(value)
    with pytest.raises(ValidationError):
        publication(text=" \n")
    for req, code in (
        (publication("selected", people=["missing"]), "incomplete_audience"),
        (publication("selected", people=[GUEST]), "friend_required"),
        (publication("selected", labels=["missing"]), "tag_unavailable"),
        (publication(assets=["video"]), "invalid_media_set"),
    ):
        with pytest.raises(ConnectionProblem, match=code):
            actions.preview(req)
    with social.read(LOGIN) as view:
        actor = view.contact(view.actor)
        alice = view.contact(ALICE)
    for unknown in (alice.changed(kind="unknown"), alice.changed(hide_my_moments=None)):
        change(social, contacts={ALICE: unknown})
        with pytest.raises(ConnectionProblem, match="incomplete_audience"):
            actions.preview(publication("friends"))
    with pytest.raises(ConnectionProblem, match="audience_unavailable"):
        actions.preview(publication("selected", people=[ALICE]))
    change(social, contacts={actor.id: actor.changed(kind="unknown")})
    with pytest.raises(ConnectionProblem, match="actor_unavailable"):
        actions.preview(publication())
    assert Feed(social).timeline(LOGIN)["total"] == 3


@pytest.mark.parametrize("who", ["actor", ALICE])
def test_author_and_recipient_substitution_without_revision_change_invalidates_review(social, who):
    req = publication("selected", people=[ALICE])
    actions = Actions(social)
    review = actions.preview(req)
    with social.read(LOGIN) as view:
        person = view.contact(view.actor if who == "actor" else who)
    change(social, contacts={person.id: person.model_copy(update={"alias": "replaced"})})
    receipt = actions.simulate(req, approve(review))
    assert receipt["state"] == "rejected" and receipt["reason"] == "stale_preview"
    assert not receipt["fixture_verified"] and "publication" not in receipt
    assert Feed(social).timeline(LOGIN)["total"] == 3


def test_stale_login_and_expired_confirmation_cannot_reserve(social, monkeypatch):
    actions, req = Actions(social), publication()
    review = actions.preview(req)
    stale = req.model_copy(update={"login": LOGIN.model_copy(update={"generation": 2})})
    with pytest.raises(ConnectionProblem, match="stale_login"):
        actions.simulate(stale, approve(review))
    monkeypatch.setattr("time.time", lambda: review["expires_at"])
    with pytest.raises(ConnectionProblem, match="preview_expired"):
        actions.simulate(req, approve(review))
    status = actions.get(LOGIN, req.idempotency_key)
    assert status["state"] == "expired" and status["attempts"] == 0
    assert Feed(social).timeline(LOGIN)["total"] == 3


def test_friends_readback_rechecks_eligibility_beyond_the_original_recipients(social):
    actions, req = Actions(social), publication("friends")
    review = actions.preview(req)
    assert review["preview"]["confirm"]["affected"] == [ALICE, BOB, PEER]
    winner, claim = actions._reserve(req, approve(review))
    assert winner
    actions._apply(req, claim)
    with social.read(LOGIN) as view:
        guest = view.contact(GUEST)
    change(social, contacts={GUEST: guest.changed(friend=True)})
    pending = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert pending["state"] == "unknown" and "publication" not in pending
    change(social, contacts={GUEST: guest})
    receipt = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert receipt["fixture_verified"] and receipt["publication"]["recipient_count"] == 3


def test_lost_ack_requires_visible_exact_audience_and_body_before_verification(social):
    actions, req = Actions(social), publication("selected", labels=["tag-work"])
    review = actions.preview(req)
    approval = approve(review)
    winner, claim = actions._reserve(req, approval)
    assert winner
    actions._apply(req, claim)
    with social.workspace.open(LOGIN, write=True) as db:
        assert req.change.text not in db.execute("SELECT outcomes FROM operations").fetchone()[0]
        version, data = social.workspace.read(db)
        post = data.posts[approval.subject]
        data.ambiguous.append(BOB)
        social.workspace.replace(db, version, data)
    # The raw post and watched contacts still match, but the reader cannot see the full audience.
    pending = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert pending["state"] == "unknown" and pending["reason"] == "evidence_unavailable"
    assert "publication" not in pending and not pending["fixture_verified"] and pending["result_id"] is None
    assert actions.simulate(req, approval) == pending
    with social.workspace.open(LOGIN, write=True) as db:
        version, data = social.workspace.read(db)
        data.ambiguous.clear()
        data.posts[post.id] = post.model_copy(update={"text": "Unexpected"})
        social.workspace.replace(db, version, data)
    mismatch = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert mismatch["state"] == "unknown" and mismatch["reason"] == "evidence_mismatch"
    change(social, posts={post.id: post})
    result = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert result["fixture_verified"] and result["publication"] == review["preview"]["details"]["expected"]
    assert result["attempts"] == 1 and actions.simulate(req, approval) == result
    assert Feed(social).timeline(LOGIN)["total"] == 4


@pytest.mark.skipif(sys.platform != "darwin", reason="Companion subprocess requires macOS")
async def test_cli_and_stdio_share_a_review_receipt_and_ordered_images(tmp_path, binary):
    root = tmp_path / "alpha"
    initialize(root)
    command = args(root, binary)
    req = publication("selected", labels=["tag-work"], mentions=[BOB], assets=["photo-2", "photo"]).model_dump()
    review = cli(*command, "preview", "--sandbox", payload={"request": req})
    async with client(config(root, binary, "--social-sandbox")) as sdk:
        assert review == await call(sdk, "preview", request=req)
        preview = review["preview"]
        assert preview["confirm"]["affected"] == [ALICE, BOB]
        refused = await call(sdk, "simulate", request=req, approval=approve(review, affected=[BOB]).model_dump())
        assert refused["code"] == "wrong_confirmation"
        receipt = await call(sdk, "simulate", request=req, approval=approve(review).model_dump())
        assert (
            receipt["state"] == "simulated"
            and receipt["fixture_verified"]
            and req["change"]["text"] not in json.dumps(receipt)
        )
        assert receipt["publication"] == preview["details"]["expected"]
        lookup = {"login": req["login"], "idempotency_key": req["idempotency_key"], "reconcile": True}
        assert receipt == cli(*command, "operation_get", "--sandbox", payload=lookup)
        post = await call(sdk, "post", login=req["login"], post_id=receipt["result_id"], check_media=True)
        assert post["audience_observed"] and post["audience"] == "selected" and post["recipients"] == [ALICE, BOB]
        assert post["labels"] == ["tag-work"] and post["mentions"] == [BOB]
        assert [m["sha256"] for m in post["media"]] == [a["sha256"] for a in preview["details"]["assets"]]

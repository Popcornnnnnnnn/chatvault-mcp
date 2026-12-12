# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import sqlite3
import time
from contextlib import closing

import pytest

from tests.social.conftest import LOGIN, change
from tests.social.helpers import approve, request, run
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.db.shards import md5_table
from wechat_mcp.social.actions import Actions
from wechat_mcp.social.archive import Archives, Selection
from wechat_mcp.social.demo import ALICE, BOB, GUEST, TEAM
from wechat_mcp.social.directory import Directory


def rewrite(profile, session, sid):
    path = profile.snapshot() / "decrypted/message/message_0.db"
    with closing(sqlite3.connect(path)) as db, db:
        changed = db.execute(
            f'UPDATE "{md5_table(session)}" SET message_content=? WHERE server_id=?', ("Different content", sid)
        )
        assert changed.rowcount == 1


def test_message_identity_includes_source_even_with_unchanged_id(social, profile):
    actions = Actions(social)
    req = request("group_pin", TEAM, message_id="5101")
    accepted = approve(actions.preview(req))
    rewrite(profile, TEAM, 5101)
    outcome = actions.simulate(req, accepted)
    assert outcome["state"] == "rejected" and outcome["reason"] == "stale_preview"
    assert Directory(social).group(LOGIN, TEAM)["pinned"] == []


@pytest.mark.parametrize("operation,session,identifier", [("friend_delete", BOB, 5201), ("group_leave", TEAM, 5101)])
def test_retention_proof_rejects_equal_counts_with_changed_rows(social, profile, operation, session, identifier):
    actions = Actions(social)
    req = request(operation, session, retain_history=True)
    preview = actions.preview(req)
    winner, claim = actions._reserve(req, approve(preview))
    assert winner
    actions._apply(req, claim)
    rewrite(profile, session, identifier)
    with social.read(LOGIN) as view:
        assert view.scope.view.count(session) == preview["preview"]["details"]["history_count"]
    result = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert result["state"] == "unknown" and not result["history_preserved"] and not result["fixture_verified"]


def test_permission_revoked_inside_write_rolls_back_before_commit(social, profile, monkeypatch):
    actions = Actions(social)
    req = request("contact_setting", ALICE, setting="starred", enabled=True)
    approval = approve(actions.preview(req))
    replace = actions.store.replace

    def revoke(*args):
        replace(*args)
        profile.update(grants=["read"])

    monkeypatch.setattr(actions.store, "replace", revoke)
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        actions.simulate(req, approval)
    assert Directory(social).profile(LOGIN, ALICE, ["starred"])["starred"] is False
    with social.workspace.open(LOGIN) as db:
        assert db.execute("SELECT state,reason FROM operations").fetchone()[:] == ("rejected", "policy_changed")


def test_rehearsal_cannot_use_hidden_group_alias(social, monkeypatch):
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "Guest")
    assert Directory(social).shared(LOGIN, GUEST)["total"] == 1
    with pytest.raises(ConnectionProblem, match="contact_unavailable"):
        Actions(social).preview(request("group_remove", TEAM, members=[GUEST]))
    with pytest.raises(ConnectionProblem, match="membership_required"):
        Actions(social).preview(request("friend_request", GUEST, greeting="Hello", group=TEAM))


def test_preview_is_bound_to_destination_revision_and_displays(social):
    actions = Actions(social)
    req = request("contact_card", ALICE, destination=BOB)
    preview = actions.preview(req)
    run(social, request("contact_remark", BOB, text="Renamed"))
    result = actions.simulate(req, approve(preview))
    assert result["state"] == "rejected" and result["reason"] == "stale_preview"
    with social.read(LOGIN) as view:
        assert not view.data.events


def test_rejected_batch_does_not_invalidate_existing_archive(social):
    archives = Archives(social)
    handle = archives.export(Selection(login=LOGIN))["handle"]
    run(social, request("tag_add", "tag-work", members=[ALICE]), state="rejected")
    assert archives.read(LOGIN, handle)["posts"] == 3


def test_late_friend_expiration_rolls_back(social, monkeypatch):
    actions = Actions(social)
    inbox = Directory(social).requests(LOGIN)
    item = next(row for row in inbox["items"] if not row["expired"])
    with social.read(LOGIN) as view:
        old = view.data.requests[item["id"]]
    end = int(time.time()) + 15
    change(social, requests={old.id: old.model_copy(update={"expires": end})})
    req = request("friend_accept", old.subject, request_id=old.id, request_revision=1)
    preview = actions.preview(req)
    original = actions.store.replace

    def slow(*args):
        original(*args)
        monkeypatch.setattr("time.time", lambda: end)

    monkeypatch.setattr(actions.store, "replace", slow)
    result = actions.simulate(req, approve(preview))
    assert result["state"] == "rejected" and result["reason"] == "request_expired"
    assert not Directory(social).profile(LOGIN, old.subject)["friend"]


def test_stored_actor_must_still_be_visible(social):
    with social.workspace.open(LOGIN, write=True) as db:
        version, data = social.workspace.read(db)
        del data.contacts[social.workspace.actor]
        social.workspace.replace(db, version, data)
    with pytest.raises(ConnectionProblem, match="actor_unavailable"):
        Actions(social).preview(request("contact_setting", ALICE, setting="starred", enabled=True))


def test_actor_is_not_an_eligible_friend_in_a_selected_audience(social):
    with pytest.raises(ConnectionProblem, match="self_not_recipient"):
        Actions(social).preview(
            request("post_publish", audience="selected", people=[social.workspace.actor], text="Draft")
        )
    assert run(social, request("post_publish", audience="self", text="Private"))["state"] == "simulated"


def test_nonadvancing_history_page_cannot_claim_retention(social, monkeypatch):
    from wechat_mcp.media_jobs.source import View

    calls = []

    def stalled(_view, _session, cursor, _size):
        calls.append(cursor)
        assert len(calls) <= 2
        return [], (0,)

    monkeypatch.setattr(View, "page", stalled)
    with pytest.raises(ConnectionProblem, match="incomplete_history"):
        Actions(social).preview(request("friend_delete", BOB, retain_history=True))


def test_read_only_account_can_export_but_not_reconcile(social, profile):
    actions = Actions(social)
    req = request("contact_remark", BOB, text="Example")
    actions.preview(req)
    profile.update(grants=["read"])
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert Archives(social).save(Selection(login=LOGIN))["state"] == "completed"


def test_retention_crosses_a_wholly_excluded_first_page(social, profile, monkeypatch):
    """History paging must advance even when a whole page disappears under policy."""
    path = profile.snapshot() / "decrypted/message/message_0.db"
    table = md5_table(TEAM)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            f"""INSERT INTO "{table}" VALUES(?,?,1,?,1,?,2,'','Synthetic',NULL,0,0)""",
            [(i + 10, i + 10000, i - 600, i + 1) for i in range(501)],
        )
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", ALICE)
    req = request("group_leave", TEAM, retain_history=True)
    preview = Actions(social).preview(req)
    assert preview["preview"]["details"]["history_count"] == 1
    assert run(social, req)["history_preserved"]

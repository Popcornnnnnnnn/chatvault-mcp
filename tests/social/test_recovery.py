# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Only private demo fixtures and the project's pipe-only Swift test companion."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

import chatvault_mcp
from tests.companion.test_connections import publish, rows
from tests.social.conftest import LOGIN, change, connect
from tests.social.helpers import approve, request, run
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.media_jobs.model import Login
from chatvault_mcp.social.actions import Actions
from chatvault_mcp.social.demo import ALICE, BOB, GUEST, PEER, TEAM
from chatvault_mcp.social.directory import Directory
from chatvault_mcp.social.feed import Feed


def test_read_grant_and_write_opt_in_are_independent(registered, social, profile, binary):
    with pytest.raises(ConnectionProblem, match="social_sandbox_required"):
        Actions(registered)
    with pytest.raises(ConnectionProblem, match="synthetic_profile_required"), connect(registered.profile, binary):
        pass
    with connect(profile, binary, sandbox=False) as read_only:
        assert Directory(read_only).profile(LOGIN, ALICE)["id"] == ALICE
        with pytest.raises(ConnectionProblem, match="social_sandbox_required"):
            Actions(read_only)
    actions = Actions(social)
    req = request("contact_remark", ALICE, text="Temporary")
    preview = actions.preview(req)
    profile.update(grants=["read"])
    assert Feed(social).note(LOGIN, "9003")["attachments"][0]["status"] == "not_checked"
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        actions.simulate(req, approve(preview))
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        Feed(social).note(LOGIN, "9003", True)
    profile.update(grants=["read", "write"])
    with pytest.raises(ConnectionProblem, match="scope_changed"):
        actions.simulate(req, approve(preview))
    with pytest.raises(ConnectionProblem, match="scope_changed"):
        actions.get(LOGIN, req.idempotency_key)
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        actions.preview(request("note_edit", "9003", title="Trial", text="Retain"))
    assert Directory(social).profile(LOGIN, ALICE)["revision"] == 1


def test_policy_login_and_exclusions_invalidate_preview(social, profile, monkeypatch):
    actions = Actions(social)
    req = request("post_publish", text="Sample", audience="selected", labels=["tag-work"])
    accepted = approve(actions.preview(req))
    with monkeypatch.context() as m:
        m.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
        with pytest.raises(ConnectionProblem, match="scope_changed"):
            actions.simulate(req, accepted)
        with pytest.raises(ConnectionProblem, match="incomplete_tag"):
            actions.preview(request("post_publish", key="2", text="Sample", audience="selected", labels=["tag-work"]))
        with pytest.raises(ConnectionProblem, match="incomplete_audience"):
            actions.preview(request("post_publish", key="3", text="Sample", audience="friends"))
    (instance,) = rows(profile)
    instance["generation"] = 2
    publish(profile, instance)
    with pytest.raises(ConnectionProblem, match="stale_login"):
        actions.simulate(req, accepted)
    with pytest.raises(ConnectionProblem, match="social_login_changed"):
        actions.get(Login(instance=LOGIN.instance, generation=2), req.idempotency_key)


def test_expiry_collision_and_private_ledger(social, monkeypatch):
    actions = Actions(social)
    req = request("contact_remark", ALICE, key="private-request-key", text="Private visible remark")
    preview = actions.preview(req)
    assert preview == actions.preview(req)
    with pytest.raises(ConnectionProblem, match="intent_conflict"):
        actions.preview(request("contact_remark", PEER, key=req.idempotency_key, text=req.change.text))
    with social.workspace.open(LOGIN) as db:
        ledger = json.dumps([dict(row) for row in db.execute("SELECT * FROM operations")])
    for private in (ALICE, req.idempotency_key, req.change.text, preview["confirmation"]):
        assert private not in ledger
    monkeypatch.setattr("time.time", lambda: preview["expires_at"])
    with pytest.raises(ConnectionProblem, match="preview_expired"):
        actions.simulate(req, approve(preview))
    expired = actions.get(LOGIN, req.idempotency_key)
    assert expired["attempts"] == 0 and expired["state"] == "expired" and "confirmation" not in expired
    assert expired["expires_at"] == preview["expires_at"]
    assert Directory(social).profile(LOGIN, ALICE)["revision"] == 1


def test_simultaneous_workers_consume_one_confirmation(social, profile, binary):
    req = request("note_create", title="Concurrent", text="Only once")
    actions = Actions(social)
    preview = actions.preview(req)
    barrier = Barrier(4)

    def worker(_):
        with connect(profile, binary) as other:
            barrier.wait(timeout=20)
            return Actions(other).simulate(req, approve(preview))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    assert all(result["state"] in ("unknown", "simulated") and result["attempts"] == 1 for result in results)
    assert {r["operation_id"] for r in results} == {preview["operation_id"]}
    assert actions.get(LOGIN, req.idempotency_key)["state"] == "simulated"
    assert Feed(social).favorites(LOGIN, query="Concurrent")["total"] == 1
    with social.read(LOGIN) as view:
        assert view.revision == 2


def test_unknown_request_blocks_alternate_keys(social, monkeypatch):
    actions = Actions(social)
    first = request("friend_request", GUEST, greeting="Hello", group=TEAM)
    alternative = request("friend_request", GUEST, key="again", greeting="Retry")
    approval = approve(actions.preview(first))
    other = approve(actions.preview(alternative))

    def unavailable(*args):
        raise OSError("lost storage")

    with monkeypatch.context() as m:
        m.setattr(actions, "_apply", unavailable)
        assert actions.simulate(first, approval)["state"] == "unknown"
    replay = actions.simulate(first, approval)
    assert not replay["retry_unknown"] and replay["state"] == "unknown"
    with pytest.raises(ConnectionProblem, match="pending_submission"):
        actions.simulate(alternative, other)
    with social.read(LOGIN) as view:
        assert not view.data.events
    run(social, request("friend_request", "wxid_test_social_other", key="another-subject", greeting="Hi"))


def test_readback_mismatch_remains_unknown_without_retry(social, monkeypatch):
    actions = Actions(social)
    req = request("contact_remark", ALICE, text="Approved")
    preview = actions.preview(req)

    def lost(*args):
        raise OSError("lost receipt")

    with monkeypatch.context() as m:
        m.setattr(actions, "_verify", lost)
        receipt = actions.simulate(req, approve(preview))
        assert receipt["state"] == "unknown" and not receipt["fixture_verified"]
    with social.read(LOGIN) as view:
        old = view.contact(ALICE)
        assert old.remark == req.change.text
    change(social, contacts={ALICE: old.model_copy(update={"remark": "Unexpected"})})
    result = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert result["state"] == "unknown" and result["reason"] == "evidence_mismatch"
    assert actions.simulate(req, approve(preview)) == result
    assert Directory(social).profile(LOGIN, ALICE, ["remark"])["remark"] == "Unexpected"


_CHILD = """
import json,os,sys
from pathlib import Path
if os.name == "posix" and sys.platform != "darwin":
    import chatvault_mcp.companion.client as _cc
    _cc.executable_path = lambda p: Path(p).resolve(strict=True)
from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import Profile
from chatvault_mcp.mcp.connection import Snapshot
from chatvault_mcp.media_jobs.source import Sources
from chatvault_mcp.social.actions import Actions
from chatvault_mcp.social.scope import Access
from chatvault_mcp.social.intents import Request, Approval
root,binary,stage=sys.argv[1:]
data=json.load(sys.stdin)
p=Profile(Path(root))
manager=ConnectionManager(p,Path(binary))
actions=Actions(Access(Sources(manager,Snapshot(p)),sandbox=True))
def stop(*args):
    os._exit(17)
if stage=='after_commit':
    actions._verify=stop
elif stage=='before_commit':
    original=actions.store.replace
    def replace(*args):
        original(*args)
        stop()
    actions.store.replace=replace
else:
    actions._apply=stop
actions.simulate(Request.model_validate(data['req']),Approval.model_validate(data['approval']))
"""


@pytest.mark.parametrize("stage", ["after_reserve", "before_commit", "after_commit"])
def test_process_exit_after_reservation_never_replays(social, profile, binary, stage):
    actions = Actions(social)
    req = request("tag_add", "tag-work", members=[PEER, GUEST])
    accepted = approve(actions.preview(req))
    outcome = subprocess.run(
        [sys.executable, "-c", _CHILD, str(profile.root), str(binary), stage],
        input=json.dumps({"req": req.model_dump(), "approval": accepted.model_dump()}),
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(chatvault_mcp.__file__).resolve().parents[1])},
        capture_output=True,
        timeout=30,
    )
    assert outcome.returncode == 17, outcome.stderr[:300]
    with connect(profile, binary) as restarted:
        handler = Actions(restarted)
        raw = handler.get(LOGIN, req.idempotency_key)
        assert raw["state"] == "unknown" and not raw["items"] and not raw["fixture_verified"]
        assert handler.simulate(req, accepted) == raw
        final = handler.get(LOGIN, req.idempotency_key, reconcile=True)
        assert final["attempts"] == 1 and not final["retry_unknown"]
        members = Directory(restarted).tags(LOGIN, "tag-work")
        if stage == "after_commit":
            assert final["state"] == "partial" and [i["changed"] for i in final["items"]] == [True, False]
            assert members["total"] == 3
        else:
            assert final == raw and members["total"] == 2
        assert handler.simulate(req, accepted) == final


def test_expired_quarantine_needs_positive_rollback_evidence(social, monkeypatch):
    actions = Actions(social)
    req = request("friend_request", GUEST, greeting="Pending")
    preview = actions.preview(req)
    accepted = approve(preview)
    winner, claim = actions._reserve(req, accepted)
    assert winner and actions.get(LOGIN, req.idempotency_key, True)["state"] == "unknown"
    with monkeypatch.context() as m:
        m.setattr("time.time", lambda: preview["expires_at"] + 1)
        assert actions.get(LOGIN, req.idempotency_key)["state"] == "unknown"
        resolved = actions.get(LOGIN, req.idempotency_key, reconcile=True)
        assert resolved["state"] == "rejected" and resolved["rollback_verified"] and not resolved["fixture_verified"]
    with pytest.raises(ConnectionProblem, match="claim_lost"):
        actions._apply(req, claim)
    assert actions.simulate(req, accepted) == resolved
    with social.read(LOGIN) as view:
        assert not view.data.events
    run(social, request("friend_request", GUEST, key="explicit-new-review", greeting="Follow up"))


def test_untracked_change_prevents_inference_from_expiry_alone(social, monkeypatch):
    actions = Actions(social)
    req = request("friend_request", GUEST, greeting="Pending")
    preview = actions.preview(req)
    actions._reserve(req, approve(preview))
    with social.read(LOGIN) as view:
        untracked = view.contact(ALICE).changed(remark="Unknown history")
    change(social, contacts={ALICE: untracked})
    run(social, request("contact_setting", BOB, setting="starred", enabled=True))
    monkeypatch.setattr("time.time", lambda: preview["expires_at"] + 1)
    outcome = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert outcome["state"] == "unknown" and not outcome["rollback_verified"]
    another = request("friend_request", GUEST, greeting="Again", key="second")
    with pytest.raises(ConnectionProblem, match="pending_submission"):
        actions.simulate(another, approve(actions.preview(another)))


def test_committed_asset_loss_stays_unknown_until_bytes_match_again(social, monkeypatch):
    actions = Actions(social)
    req = request("note_create", text="Example", title="One photo", assets=["photo"])
    preview = actions.preview(req)
    approval = approve(preview)
    winner, claim = actions._reserve(req, approval)
    assert winner
    actions._apply(req, claim)
    with social.read(LOGIN) as view:
        path = view.scope.folder / view.data.assets["photo"].sha256
    original = path.read_bytes()
    path.write_bytes(b"changed")
    monkeypatch.setattr("time.time", lambda: preview["expires_at"] + 1)
    result = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert result["state"] == "unknown" and result["reason"] == "evidence_unavailable"
    assert not result["rollback_verified"] and actions.simulate(req, approval) == result
    path.write_bytes(original)
    verified = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert verified["state"] == "simulated" and verified["attempts"] == 1


def test_only_contiguous_verified_intervening_changes_can_settle_a_reservation(social, monkeypatch):
    actions = Actions(social)
    req = request("friend_request", GUEST, greeting="Pending")
    preview = actions.preview(req)
    winner, claim = actions._reserve(req, approve(preview))
    assert winner
    changed = request("contact_remark", BOB, text="Changed elsewhere")
    winner2, other_claim = actions._reserve(changed, approve(actions.preview(changed)))
    assert winner2
    actions._apply(changed, other_claim)
    run(social, request("tag_add", "tag-work", members=[PEER, GUEST]), state="partial")
    with monkeypatch.context() as m:
        m.setattr("time.time", lambda: preview["expires_at"] + 1)
        assert actions.get(LOGIN, req.idempotency_key, True)["state"] == "unknown"
        assert actions.get(LOGIN, changed.idempotency_key, True)["fixture_verified"]
        assert actions.get(LOGIN, req.idempotency_key)["state"] == "unknown"
        result = actions.get(LOGIN, req.idempotency_key, reconcile=True)
        assert result["state"] == "rejected" and result["rollback_verified"]
        assert result["reason"] == "other_changes_verified"
    with pytest.raises(ConnectionProblem, match="claim_lost"):
        actions._apply(req, claim)
    assert actions.simulate(req, approve(preview)) == result
    run(social, request("friend_request", GUEST, greeting="Fresh approval", key="new-request"))
    with social.read(LOGIN) as view:
        (event,) = view.data.events.values()
        assert event.greeting == "Fresh approval" and event.subject == GUEST

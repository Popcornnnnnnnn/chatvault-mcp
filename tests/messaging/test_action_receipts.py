# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Adverse outcomes at the boundary between the operation store and synthetic state."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import Mock

import pytest

from tests.messaging.test_actions import ALICE, BOB, ROOM, apply, intent
from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import ConnectionProblem, Profile, initialize_demo, read_json, write_json
from chatvault_mcp.mcp.connection import Snapshot
from chatvault_mcp.messaging import fixture
from chatvault_mcp.messaging.model import Intent, Target
from chatvault_mcp.messaging.sandbox import ActionSandbox
from chatvault_mcp.messaging.workspace import initialize_workspace


def test_concurrent_preview_and_simulate_are_idempotent(sandbox, monkeypatch):
    item = intent("reply", source_id="5000")
    observed = Mock(wraps=fixture.apply)
    monkeypatch.setattr(fixture, "apply", observed)
    with ThreadPoolExecutor(max_workers=8) as pool:
        previews = list(pool.map(lambda _: sandbox.preview(item), range(12)))
        assert len({r["operation_id"] for r in previews}) == 1
        assert len({r["confirmation"] for r in previews}) == 1
        results = list(pool.map(lambda p: sandbox.simulate(item, p["confirmation"]), previews))
    assert all(r["operation_id"] == previews[0]["operation_id"] for r in results)
    assert {r["state"] for r in results} <= {"applying", "simulated"}
    assert sandbox.get(item, item.idempotency_key)["state"] == "simulated"
    assert len(sandbox.state(ROOM)["items"]) == 1
    observed.assert_called_once()
    for dbname in ("operations", "fixture"):
        with sandbox.workspace.open(dbname) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_wrong_key_target_actor_and_grant_cannot_take_over(sandbox):
    item = intent()
    with pytest.raises(ConnectionProblem, match="preview_required"):
        sandbox.simulate(item, "a" * 64)
    first = sandbox.preview(item)
    with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
        sandbox.simulate(item, "a" * 64)
    with pytest.raises(ConnectionProblem, match="intent_conflict"):
        sandbox.simulate(intent(body="other"), first["confirmation"])
    with pytest.raises(ConnectionProblem, match="operation_not_found"):
        sandbox.simulate(intent(session=BOB), first["confirmation"])
    assert sandbox.get(ROOM, item.idempotency_key)["attempts"] == 0
    sandbox.profile.update(grants=["read"])
    sandbox.profile.update(grants=["read", "events", "media", "write"])
    assert sandbox.simulate(item, first["confirmation"])["state"] == "rejected"
    assert not sandbox.state(ROOM)["items"]
    sandbox.profile.update(enabled=False)
    with pytest.raises(ConnectionProblem, match="disabled"):
        sandbox.get(ROOM, item.idempotency_key)


def test_expired_review_never_claims(sandbox):
    item = intent()
    first = sandbox.preview(item)
    with sandbox.workspace.open("operations", write=True) as db:
        db.execute("UPDATE operations SET created=0")
    result = sandbox.simulate(item, first["confirmation"])
    assert result["state"] == "rejected" and result["attempts"] == 0
    assert result["receipt"]["reason"] == "preview_expired"
    assert not sandbox.state(ROOM)["items"]


def test_lost_claim_after_restart_is_quarantined_even_without_effect(sandbox, binary):
    item = intent()
    first = sandbox.preview(item)
    _, won = sandbox.ledger.claim(item, first["confirmation"])
    assert won
    with sandbox.workspace.open("operations", write=True) as db:
        db.execute("UPDATE operations SET started=0")
    owner = Profile(sandbox.profile.root)
    with closing(ConnectionManager(owner, binary)) as m, closing(Snapshot(owner)) as s:
        worker = ActionSandbox(m, s)
        rec = worker.get(ROOM, item.idempotency_key, reconcile=True)
        assert rec["state"] == "unknown" and rec["receipt"]["reason"] == "lease_expired"
        assert worker.simulate(item, first["confirmation"]) == rec
        assert not worker.state(ROOM)["items"]


@pytest.mark.parametrize(
    "kind,fields",
    [
        ("reply", {"source_id": "5000"}),
        ("text", {"draft_only": True}),
        ("image", {"asset": "sample.png", "source_id": "5000"}),
        ("mark_read", {}),
        ("favorite", {"source_id": "5000"}),
        ("recall", {}),
    ],
)
def test_ack_loss_resolves_only_by_independent_observation(sandbox, monkeypatch, binary, kind, fields):
    if kind == "recall":
        fields = dict(source_id=apply(sandbox, intent(key="out"))["receipt"]["simulated_message_id"])
    item = intent(kind, **fields)
    preview = sandbox.preview(item)
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "_observe", Mock(side_effect=OSError("fixture failure with private content")))
        first = sandbox.simulate(item, preview["confirmation"])
        assert first["state"] == "unknown" and not first["receipt"]["fixture_verified"]
        assert "private content" not in json.dumps(first)
    blocked = Mock(side_effect=AssertionError("No replay permitted"))
    monkeypatch.setattr(fixture, "apply", blocked)
    owner = Profile(sandbox.profile.root)
    with closing(ConnectionManager(owner, binary)) as m, closing(Snapshot(owner)) as s:
        reopened = ActionSandbox(m, s)
        assert reopened.get(ROOM, item.idempotency_key) == first
        assert reopened.simulate(item, preview["confirmation"]) == first
        final = reopened.get(ROOM, item.idempotency_key, reconcile=True)
        assert final["state"] == ("staged" if item.draft_only else "simulated")
        assert final["receipt"]["fixture_verified"] and final["attempts"] == 1
        assert final["operation_id"] == first["operation_id"]
        assert final["receipt"]["initial_uncertainty"] == first["receipt"]["reason"]
        assert final["receipt"]["last_observation"] == "fixture_readback"
    blocked.assert_not_called()


@pytest.mark.parametrize(
    "column,bad",
    [
        ("message_id", "invalid-private-id"),
        ("parent_id", "5004"),
        ("sender", "another"),
        ("session", BOB),
        ("text", "altered"),
        ("draft", 1),
        ("kind", "text"),
        ("stream", "another"),
        ("mentions", '["someone"]'),
    ],
)
def test_reconcile_never_accepts_a_partial_match(sandbox, monkeypatch, column, bad):
    item = intent("reply", source_id="5000")
    review = sandbox.preview(item)
    with monkeypatch.context() as patch:
        patch.setattr(sandbox, "_observe", Mock(side_effect=OSError))
        assert sandbox.simulate(item, review["confirmation"])["state"] == "unknown"
    with sandbox.workspace.open("fixture", write=True) as db:
        db.execute(f"UPDATE messages SET {column}=?", (bad,))
    observed = sandbox.get(ROOM, item.idempotency_key, reconcile=True)
    assert observed["state"] == "unknown" and not observed["receipt"]["fixture_verified"]
    assert observed["receipt"]["last_observation"] == ("not_observed" if column == "message_id" else "evidence_mismatch")
    assert observed["receipt"]["checked_at"]
    assert sandbox.simulate(item, review["confirmation"]) == observed


def test_evidence_checks_attachment_bytes_separately(sandbox, monkeypatch):
    item = intent("file", asset="note.txt")
    token = sandbox.preview(item)["confirmation"]
    raw = fixture.apply

    def wrong(*args):
        raw(*args)
        args[0].execute("UPDATE messages SET asset_data=?", (b"other",))

    monkeypatch.setattr(fixture, "apply", wrong)
    observed = sandbox.simulate(item, token)
    assert observed["state"] == "unknown" and observed["receipt"]["reason"] == "evidence_mismatch"
    assert len(sandbox.state(ROOM)["items"]) == 1


def test_ambiguous_login_selection_and_scope_pinning(sandbox):
    path = sandbox.profile.root / "instances.json"
    doc = read_json(path)
    doc["instances"].append({**doc["instances"][0], "id": "another"})
    write_json(path, doc, replace=True)
    with pytest.raises(ConnectionProblem, match="ambiguous_instance"):
        sandbox.manager.resolve(ALICE)
    apply(sandbox, intent())
    secondary = Target(instance="another", session=ALICE, generation=1)
    assert sandbox.state(secondary)["items"] == []
    with pytest.raises(ConnectionProblem, match="operation_not_found"):
        sandbox.get(secondary, "action")
    other = Intent(**secondary.model_dump(), idempotency_key="other", action="text", body="duplicate value")
    review = sandbox.preview(other)
    doc["instances"].pop()
    write_json(path, doc, replace=True)
    assert sandbox.simulate(other, review["confirmation"])["state"] == "rejected"
    assert len(sandbox.state(ROOM)["items"]) == 1


def test_storage_outage_does_not_release_a_claim(sandbox, monkeypatch):
    item = intent()
    preview = sandbox.preview(item)
    with monkeypatch.context() as patch:
        patch.setattr(sandbox.ledger, "finish", Mock(side_effect=sqlite3.OperationalError("offline")))
        uncertain = sandbox.simulate(item, preview["confirmation"])
    assert uncertain["state"] == "unknown"
    assert sandbox.simulate(item, preview["confirmation"])["state"] == "applying"
    with sandbox.workspace.open("operations", write=True) as db:
        db.execute("UPDATE operations SET started=0")
    assert sandbox.get(ROOM, item.idempotency_key, reconcile=True)["state"] == "simulated"
    assert len(sandbox.state(ROOM)["items"]) == 1


@pytest.mark.parametrize("swap", ["missing", "alias", "permissions", "replaced", "owner"])
def test_profile_stores_cannot_be_swapped_or_reset(sandbox, tmp_path, binary, swap):
    other = initialize_demo(tmp_path / "other", "other")
    initialize_workspace(other)
    folder = sandbox.workspace.root
    path = folder / "operations.sqlite"
    request = intent()
    token = sandbox.preview(request)["confirmation"]
    if swap == "missing":
        path.unlink()
    elif swap == "alias":
        path.unlink()
        path.symlink_to(other.root / "action-sandbox/operations.sqlite")
    elif swap == "permissions":
        path.chmod(0o644)
    elif swap == "replaced":
        path.rename(folder / "previous")
        path.write_bytes((folder / "previous").read_bytes())
        path.chmod(0o600)
    else:
        path.write_bytes((other.root / "action-sandbox/operations.sqlite").read_bytes())
    with pytest.raises((ConnectionProblem, OSError)):
        sandbox.simulate(request, token)
    assert not sandbox.state(ROOM)["items"]
    if swap == "missing":
        assert not path.exists()


def test_receipt_database_keeps_no_plaintext_body_or_lookup_key(sandbox):
    item = intent(key="private-lookup-123", body="do not expose me")
    rec = apply(sandbox, item)
    path = sandbox.workspace.root / "operations.sqlite"
    assert path.stat().st_mode & 0o077 == 0
    for secret in (item.body, item.idempotency_key, ALICE):
        assert secret.encode() not in path.read_bytes() and secret not in json.dumps(rec)


@pytest.mark.parametrize("interruption", ["rollback", "committed", "revoked", "login"])
def test_transaction_outcome_distinguishes_rollback_and_ambiguous_commit(sandbox, monkeypatch, interruption):
    from tests.messaging.test_actions import change_instance

    order = intent()
    token = sandbox.preview(order)["confirmation"]
    original = fixture.apply

    def fault(db, *args):
        original(db, *args)
        if interruption == "revoked":
            sandbox.profile.update(grants=["read"])
        elif interruption == "login":
            change_instance(sandbox.profile, generation=2)
        else:
            if interruption == "committed":
                db.commit()
            raise sqlite3.OperationalError("synthetic fixture failure")

    monkeypatch.setattr(fixture, "apply", fault)
    result = sandbox.simulate(order, token)
    committed = interruption == "committed"
    assert result["state"] == ("unknown" if committed else "rejected")
    if interruption == "rollback":
        assert result["receipt"]["reason"] == "fixture_rolled_back"
    with sandbox.workspace.open("fixture") as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == int(committed)
    assert sandbox.simulate(order, token) == result
    if committed:
        assert sandbox.get(ROOM, order.idempotency_key, reconcile=True)["state"] == "simulated"


def test_backward_clock_never_revives_a_lease(sandbox):
    order = intent()
    token = sandbox.preview(order)["confirmation"]
    row, _ = sandbox.ledger.claim(order, token)
    with pytest.raises(ConnectionProblem, match="conflicting_outcome"):
        sandbox.ledger.finish(row, "conflict", proof=(row["proof_hash"], None, False), rejected=True)
    with sandbox.workspace.open("operations", write=True) as db:
        db.execute("UPDATE operations SET started=started+3600")
    assert sandbox.simulate(order, token)["state"] == "unknown"
    assert not sandbox.state(ROOM)["items"]


@pytest.mark.asyncio
async def test_malformed_reader_result_returns_safe_envelope(sandbox, monkeypatch):
    from chatvault_mcp.mcp.sandbox import _call

    monkeypatch.setattr(sandbox.snapshot, "call", lambda *a, **kw: {"private": "sensitive sample"})
    result = await _call(sandbox.state, ROOM)
    assert result["state"] == "unavailable" and "sensitive sample" not in json.dumps(result)


def test_revocation_after_commit_withholds_receipt_and_does_not_repeat(sandbox, monkeypatch):
    item = intent()
    token = sandbox.preview(item)["confirmation"]
    original = sandbox._observe

    def revoke(row):
        response = original(row)
        sandbox.profile.update(enabled=False)
        return response

    monkeypatch.setattr(sandbox, "_observe", revoke)
    with pytest.raises(ConnectionProblem, match="disabled"):
        sandbox.simulate(item, token)
    sandbox.profile.update(enabled=True)
    assert sandbox.simulate(item, token)["state"] == "simulated"
    assert len(sandbox.state(ROOM)["items"]) == 1

def test_expired_attachment_attempt_rolls_back_before_commit(sandbox, monkeypatch):
    from chatvault_mcp.messaging import sandbox as actions

    item = intent("file", asset="note.txt")
    token = sandbox.preview(item)["confirmation"]
    original = fixture.apply

    def slow_apply(*args):
        original(*args)
        monkeypatch.setattr(actions, "time", Mock(time=Mock(return_value=args[-1] + actions.LEASE)))

    monkeypatch.setattr(fixture, "apply", slow_apply)
    result = sandbox.simulate(item, token)
    assert result["state"] == "rejected" and result["receipt"]["reason"] == "expired_attempt"
    assert sandbox.simulate(item, token) == result
    assert not sandbox.state(ROOM)["items"]

# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Use private profiles, controlled registrations and the real Swift pipe."""

from __future__ import annotations

import copy
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from chatvault_mcp.cli import main
from chatvault_mcp.companion.client import CompanionClient
from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import ConnectionProblem, Profile, initialize_demo, read_json, write_json
from chatvault_mcp.mcp.connection import Snapshot
from chatvault_mcp.reply import DeliveryState, IncomingMessage, OutboundLedger, ReplyEngine, ReplyRule, RuleSet, SendResult
from chatvault_mcp.reply.sources import ReaderPollSource
from chatvault_mcp.send_policy import SendSafetyPolicy

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX profile permissions")
ACTOR = "wxid_test_alpha"
ALICE = "wxid_alice"
BOB = "wxid_bob"


def rows(profile):
    return read_json(profile.root / "instances.json")["instances"]


def publish(profile, *instances, version=1):
    write_json(profile.root / "instances.json", {"version": version, "instances": list(instances)}, replace=True)


def test_native_handshake_and_atomic_account_isolation(tmp_path, profile, binary):
    other = initialize_demo(tmp_path / "bravo", "bravo")
    combined = [*rows(profile), *rows(other)]
    publish(profile, *combined)
    publish(other, *combined)
    with closing(CompanionClient(profile, binary)) as client:
        one, records = client.discover()
        assert len(records) == 1 and records[0].account == profile.account
        assert client.discover()[0] == one
    with closing(ConnectionManager(profile, binary)) as alpha, closing(ConnectionManager(other, binary)) as bravo:
        a, b = alpha.status(), bravo.status()
        assert a["protocol"] == b["protocol"] == 1
        assert a["account"] != b["account"] and a["instances"][0]["id"] == "demo-alpha"
        assert b["instances"][0]["id"] == "demo-bravo"
        assert "bravo" not in json.dumps(a) and "alpha" not in json.dumps(b)
        route = alpha.resolve(ALICE, "events")
        with pytest.raises(ConnectionProblem, match="stale_handle"):
            bravo.events(ALICE, None, handle=route.handle)
        assert bravo.events(ALICE, route.cursor(1))["gap"] == "scope_changed"
        profile.update(enabled=False)
        assert alpha.status()["instances"] == []
        with pytest.raises(ConnectionProblem, match="disabled"):
            alpha.resolve(ALICE)
        assert bravo.resolve(ALICE).instance.id == "demo-bravo"
        assert bravo.events(ALICE, None)["events"]
        assert other.policy().revision == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"logged_in": False}, "logged_out"),
        ({"connected": False}, "disconnected"),
        ({"enabled": False}, "disabled"),
        ({"build": "untested"}, "unsupported_build"),
        ({"observed_at": 1}, "stale_registration"),
        ({"observed_at": 2**40}, "stale_registration"),
    ],
)
def test_diagnostics_never_upgrade_an_ineligible_instance(profile, binary, change, reason):
    item = {**rows(profile)[0], **change}
    publish(profile, item)
    with closing(ConnectionManager(profile, binary)) as manager, closing(Snapshot(profile)) as snapshot:
        status = manager.status()
        assert status["state"] == status["instances"][0]["state"] == reason
        assert status["instances"][0]["grants"] == [] and not status["native_send"]
        with pytest.raises(ConnectionProblem, match="no_eligible_instance"):
            manager.resolve(ALICE)
        assert snapshot.call("messages", ALICE)["count"] > 0


def test_durable_cursor_and_ephemeral_handle_on_child_failure(profile, binary):
    with closing(ConnectionManager(profile, binary)) as manager:
        original = manager.resolve(ALICE, "events")
        proc = manager._client._process
        proc.terminate()
        proc.wait(timeout=3)
        assert manager.status()["state"] == "disconnected"
        time.sleep(0.55)
        with pytest.raises(ConnectionProblem, match="stale_handle"):
            manager.events(ALICE, None, handle=original.handle)
        assert manager.events(ALICE, original.cursor(1))["events"] == []
        current = manager.resolve(ALICE, "events")
        assert original.handle != current.handle
    assert manager._client._process is None


def test_ambiguous_routes_need_exact_selection_and_no_implicit_switch(profile, binary):
    a = rows(profile)[0]
    b = {**a, "id": "alternate"}
    publish(profile, a, b)
    with closing(ConnectionManager(profile, binary)) as manager:
        with pytest.raises(ConnectionProblem, match="ambiguous_instance"):
            manager.resolve(ALICE)
        chosen = manager.resolve(ALICE, "events", instance="alternate")
        assert manager.events(ALICE, None, handle=chosen.handle)["head_cursor"] == chosen.cursor(1)
        profile.update(instance=a["id"])
        assert manager.resolve(ALICE).instance.id == a["id"]
        with pytest.raises(ConnectionProblem):
            manager.resolve(ALICE, instance="alternate")
        publish(profile, b)
        with pytest.raises(ConnectionProblem, match="no_eligible_instance"):
            manager.resolve(ALICE)


def test_login_change_rejects_old_epoch_even_if_actor_and_instance_match(profile, binary):
    before = rows(profile)[0]
    with closing(ConnectionManager(profile, binary)) as manager:
        old = manager.resolve(ALICE, "events")
        publish(profile, {**before, "logged_in": False})
        assert manager.status()["state"] == "logged_out"
        publish(profile, before)
        assert manager.status()["state"] == "stale_login"
        publish(profile, {**before, "generation": 2})
        with pytest.raises(ConnectionProblem, match="stale_login"):
            manager.resolve(ALICE, generation=1)
        with pytest.raises(ConnectionProblem, match="stale_handle"):
            manager.resolve(ALICE, "events", handle=old.handle)
        assert manager.events(ALICE, old.cursor(1))["gap"] == "scope_changed"
        assert manager.resolve(ALICE, generation=2)
        publish(profile, before)
        assert manager.status()["state"] == "stale_registration"


def test_change_tail_gap_resumption_and_cross_conversation_failure(profile, binary):
    record = rows(profile)[0]
    room = record["conversations"][0]
    room.update(head=6, events=[{"seq": i, "kind": "messages_changed"} for i in (4, 5, 6)])
    publish(profile, record)
    with closing(ConnectionManager(profile, binary)) as manager:
        route = manager.resolve(ALICE, "events")
        for cursor, gap in [
            (None, "retention"),
            (route.cursor(2), "retention"),
            (route.cursor(9), "ahead_of_head"),
            ("0", "invalid_cursor"),
            (manager.resolve(BOB, "events").cursor(1), "scope_changed"),
        ]:
            result = manager.events(ALICE, cursor)
            assert result["gap"] == gap and result["next_cursor"] is None and not result["events"]
        first = manager.events(ALICE, result["resume_cursor"], limit=2)
        assert first["has_more"] and [e["seq"] for e in first["events"]] == [4, 5]
        final = manager.events(ALICE, first["next_cursor"])
        assert not final["has_more"] and [e["seq"] for e in final["events"]] == [6]
        room.update(head=1, events=[{"seq": 1, "kind": "messages_changed"}])
        publish(profile, record)
        assert manager.status()["state"] == "stale_events"


def test_policy_grants_and_conversation_independent_from_native_claim(profile, binary):
    with closing(ConnectionManager(profile, binary)) as manager, closing(Snapshot(profile)) as snap:
        assert snap.call("media_status", ALICE, source_server_id="5001")["media_bytes_available"]
        profile.update(grants=["read", "write"], conversations=[ALICE])
        assert snap.call("media_status", ALICE, source_server_id="5001")["code"] == "permission_denied"
        assert snap.call("messages", BOB)["code"] == "permission_denied"
        assert snap.call("messages", ALICE)["count"] > 0
        for capability in ("events", "media"):
            with pytest.raises(ConnectionProblem, match="permission_denied"):
                manager.resolve(ALICE, capability)
        with pytest.raises(ConnectionProblem, match="unsupported_capability"):
            manager.resolve(ALICE, "write")
        assert manager.status()["grants"] == ["read"]
        profile.update(enabled=False)
        assert snap.call("messages", ALICE)["code"] == "disabled"


def test_scope_is_rechecked_before_read_result_is_returned(profile, monkeypatch):
    with closing(Snapshot(profile)) as snap:
        assert snap.call("messages", ALICE)["count"] > 0

        def revoke(*args):
            profile.update(enabled=False)
            return {"messages": ["private fixture"]}

        monkeypatch.setattr(snap._server, "call_tool_sync", revoke)
        result = snap.call("messages", ALICE)
        assert result["code"] == "policy_changed" and "private fixture" not in json.dumps(result)


@pytest.mark.parametrize(
    "case", ["replaced_actor", "rollback", "duplicate_key", "public", "symlink", "hardlink", "oversized", "bad_type"]
)
def test_bad_policy_never_uses_cached_access(tmp_path, profile, case):
    file = profile.root / "policy.json"
    old = file.read_bytes()
    profile.update(grants=["read"])
    if case == "replaced_actor":
        write_json(file, {**read_json(file), "account": "b" * 64, "revision": 3}, replace=True)
    elif case == "rollback":
        file.write_bytes(old)
    elif case == "duplicate_key":
        file.write_bytes(b'{"enabled":false,' + file.read_bytes()[1:])
    elif case == "public":
        file.chmod(0o644)
    elif case == "symlink":
        real = file.rename(tmp_path / "private-file")
        file.symlink_to(real)
    elif case == "hardlink":
        os.link(file, tmp_path / "duplicate")
    elif case == "oversized":
        file.write_bytes(b" " * 70000)
    elif case == "bad_type":
        write_json(file, {**read_json(file), "revision": True}, replace=True)
    with pytest.raises(ConnectionProblem):
        profile.policy()
    with closing(ConnectionManager(profile)) as manager:
        assert not manager.status()["instances"]
    if case == "public":
        assert file.stat().st_mode & 0o077


def test_unsupported_registration_and_malformed_results_fail_closed(profile, binary):
    item = rows(profile)[0]
    bad = copy.deepcopy(item)
    bad["conversations"][0]["events"][0]["seq"] = 2
    for data, version, expected in [
        ([item], 2, "unsupported_protocol"),
        ([bad], 1, "invalid_frame"),
        ([item, item], 1, "invalid_frame"),
        ([{"marker": "untrusted example"}], 1, "invalid_registration"),
    ]:
        publish(profile, *data, version=version)
        with closing(ConnectionManager(profile, binary)) as manager:
            result = manager.status()
            assert result["state"] == expected and not result["instances"]
            assert "untrusted example" not in json.dumps(result)


def test_profile_updates_serialize_and_re_reads_are_fresh(profile):
    def change(i):
        return Profile(profile.root).update(conversations=[f"fixture-{i}"]).revision

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sorted(pool.map(change, range(12))) == list(range(2, 14))
    assert profile.policy().revision == 13
    assert profile.update(enabled=True).revision == 13
    assert profile.update(grants=list(reversed(profile.policy().grants))).revision == 13


def test_private_bytes_retries_transient_unlinked_inode_but_rejects_hardlinks(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from chatvault_mcp.companion.profile import ConnectionProblem, private_bytes

    target = tmp_path / "policy.json"
    target.write_bytes(b'{"ok":true}')
    target.chmod(0o600)

    # Simulate an atomic os.replace() unlinking the old inode between os.open() and os.fstat().
    real_fstat = os.fstat
    calls = 0

    def transient_zero_nlink(fd):
        nonlocal calls
        calls += 1
        st = real_fstat(fd)
        if calls == 1:
            return SimpleNamespace(st_mode=st.st_mode, st_uid=st.st_uid, st_nlink=0, st_size=st.st_size)
        return st

    monkeypatch.setattr(os, "fstat", transient_zero_nlink)
    assert private_bytes(target) == b'{"ok":true}'
    assert calls == 2

    # Real hardlinks (st_nlink >= 2) must fail closed immediately with zero retries.
    monkeypatch.setattr(os, "fstat", real_fstat)
    hardlink = tmp_path / "policy.hardlink"
    os.link(target, hardlink)
    hardlink_calls = 0

    def count_fstat(fd):
        nonlocal hardlink_calls
        hardlink_calls += 1
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", count_fstat)
    with pytest.raises(ConnectionProblem, match="private_file_required"):
        private_bytes(target)
    assert hardlink_calls == 1


def queue(profile, transport):
    ledger = OutboundLedger(profile.root / "fixture-ledger.sqlite")
    rules = RuleSet([ReplyRule("rule", "reply", match="any")])
    engine = ReplyEngine(ledger, rules, ACTOR, transport, profile=profile, policy=SendSafetyPolicy.unrestricted())
    item = IncomingMessage(ALICE, 7, sender_wxid=ALICE, text="input")
    assert engine.ingest([item])["queued"] == 1
    return engine


def test_write_revocation_rejects_queue_across_restart_and_no_permission_replay(profile):
    profile.update(grants=["read", "write"])
    transport = Mock()
    engine = queue(profile, transport)
    profile.update(grants=["read"])
    ordinary = ReplyEngine(OutboundLedger(engine.ledger.db_path), engine.ruleset, ACTOR, transport)
    assert ordinary.flush()["scope_held"] == 1
    assert engine.flush()["scope_revoked"] == 1
    row = engine.ledger.get("reply:wxid_alice:7")
    assert row["attempts"] == 0 and row["state"] == "rejected"
    assert json.loads(row["receipt"])["reason"] == "permission_revoked"
    with closing(Snapshot(profile)) as snap:
        assert snap.call("messages", ALICE)["count"] > 0
    # Neither an ordinary worker nor a later unrelated grant can release an old intent.
    profile.update(grants=["read", "write"])
    assert not ordinary.flush()["attempted"] and not engine.flush()["attempted"]
    transport.send.assert_not_called()


def test_revocation_between_claim_and_dispatch_is_durable(profile, monkeypatch):
    profile.update(grants=["read", "write"])
    transport = Mock()
    engine = queue(profile, transport)
    original = engine.ledger.begin_dispatch

    def revoke(claim, req):
        allowed = original(claim, req)
        profile.update(enabled=False)
        return allowed

    monkeypatch.setattr(engine.ledger, "begin_dispatch", revoke)
    assert engine.flush()["rejected"] == 1
    row = engine.ledger.get("reply:wxid_alice:7")
    receipt = json.loads(row["receipt"])
    assert receipt["phase"] == "before_dispatch" and receipt["reason"] == "permission_revoked"
    transport.send.assert_not_called()


@pytest.mark.parametrize("interruption", ["policy", "pause"])
def test_interrupted_queue_preflight_rechecks_original_grant(profile, monkeypatch, interruption):
    profile.update(grants=["read", "write"])
    transport = Mock()
    transport.send.return_value = SendResult(DeliveryState.SUBMITTED)
    engine = queue(profile, transport)
    ledger = engine.ledger
    key = "reply:wxid_alice:7"
    original = ledger.begin_dispatch
    claimed = []

    def interrupt(claim, req):
        claimed.append((claim, req))
        if interruption == "pause":
            engine.pause()
        else:
            (profile.root / "policy.json").rename(profile.root / "interrupted")
        return original(claim, req)

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "begin_dispatch", interrupt)
        stats = engine.flush()
    transport.send.assert_not_called()
    assert stats["deferred"] == 1 and stats["attempted"] == 0
    row = ledger.get(key)
    assert row["state"] == "pending" and row["lease_until"] is None
    assert row["attempts"] == 0 and row["attempt_id"] is None
    saved = ledger.attempt_history(row["operation_id"])
    assert len(saved) == 1 and saved[0]["finished_at"]
    assert saved[0]["receipt"]["phase"] == "before_dispatch"
    assert saved[0]["receipt"]["reason"] == ("profile_unavailable" if interruption == "policy" else "queue_paused")
    with pytest.raises(ValueError):
        original(*claimed[0])
    if interruption == "pause":
        assert stats["paused"] and engine.flush()["paused"]
        engine.resume()
    else:
        assert stats["scope_held"] and engine.flush()["scope_held"]
        (profile.root / "interrupted").rename(profile.root / "policy.json")
    assert engine.flush()["submitted"] == 1
    transport.send.assert_called_once()
    assert not engine.flush()["attempted"]
    assert ledger.get(key)["operation_id"] == row["operation_id"]


def test_expired_claim_stays_unknown_on_interrupted_queue_preflight(profile, monkeypatch):
    import sqlite3

    profile.update(grants=["read", "write"])
    transport = Mock()
    engine = queue(profile, transport)
    original = engine.ledger.begin_dispatch

    def expire(claim, request):
        assert original(claim, request)
        with closing(sqlite3.connect(engine.ledger.db_path)) as conn, conn:
            conn.execute("UPDATE outbound_ledger SET lease_until=0 WHERE attempt_id=?", (claim["attempt_id"],))
        (profile.root / "policy.json").rename(profile.root / "interrupted")
        return True

    with monkeypatch.context() as patch:
        patch.setattr(engine.ledger, "begin_dispatch", expire)
        assert engine.flush()["unknown"] == 1
    (profile.root / "interrupted").rename(profile.root / "policy.json")
    assert engine.flush()["attempted"] == 0
    row = engine.ledger.get("reply:wxid_alice:7")
    assert row["state"] == "unknown" and json.loads(row["receipt"])["reason"] == "lease_expired"
    transport.send.assert_not_called()


def test_queue_pages_with_equal_timestamps_do_not_absorb_new_rows(profile, monkeypatch):
    from chatvault_mcp.reply import OutboundRequest

    ledger = OutboundLedger(profile.root / "queue.sqlite")
    monkeypatch.setattr("chatvault_mcp.reply.ledger.time.time", lambda: 1700000000.0)
    for i in range(5):
        ledger.enqueue(OutboundRequest(str(i), ALICE, "fixture", account_id=ACTOR))
    iterator = ledger.iter_deliverable(2, account_id=ACTOR)
    assert next(iterator)["idempotency_key"] == "0"
    ledger.enqueue(OutboundRequest("later", ALICE, "fixture", account_id=ACTOR))
    assert [item["idempotency_key"] for item in iterator] == ["1", "2", "3", "4"]
    assert len(ledger.deliverable()) == 6


def test_extra_profile_never_grants_sends_on_its_own(profile):
    profile.update(grants=["read", "write"])
    transport = Mock()
    transport.send.return_value = SendResult(DeliveryState.SUBMITTED)
    engine = queue(profile, transport)
    engine.policy = SendSafetyPolicy()
    assert engine.flush()["blocked"] == 1
    transport.send.assert_not_called()
    profile.update(conversations=[BOB])
    assert engine.ingest([IncomingMessage(ALICE, 8, sender_wxid=ALICE, text="input")])["skipped_scope"] == 1
    with pytest.raises(ConnectionProblem, match="account_mismatch"):
        profile.queue_stamp("another", ALICE)


def test_permitted_session_poll_empty_never_means_all(profile):
    reader = Mock()
    reader.get_messages.return_value = {}
    allowed = [ALICE]
    source = ReaderPollSource(reader, sessions=[ALICE, BOB], permitted_sessions=lambda: allowed)
    source.poll()
    assert reader.get_messages.call_count == 1
    allowed.clear()
    source.poll()
    assert reader.get_messages.call_count == 1
    reader.list_chats.assert_not_called()


def test_fresh_grant_allows_only_an_existing_adapter_call(profile):
    profile.update(grants=["read", "write"])
    transport = Mock()
    transport.send.return_value = SendResult(DeliveryState.SUBMITTED)
    engine = queue(profile, transport)
    assert engine.flush()["submitted"] == 1
    assert engine.flush()["attempted"] == 0
    transport.send.assert_called_once()
    assert engine.ledger.get("reply:wxid_alice:7")["state"] == "submitted"


def test_local_owner_registration_and_revision_log(tmp_path, profile, binary):
    runner = CliRunner()
    root = tmp_path / "empty"
    args = ["--profile", str(root)]
    result = runner.invoke(main, ["companion", "init", *args, "--build", "demo-v1"], input=ACTOR + "\n")
    assert result.exit_code == 0 and ACTOR not in result.output
    assert not Profile(root).policy().enabled
    assert (root / "http-token").stat().st_mode & 0o777 == 0o600
    data = {"version": 1, "instances": rows(profile)}

    def register():
        return runner.invoke(main, ["companion", "register", *args], input=json.dumps(data))

    assert register().exit_code == 0
    policy = runner.invoke(
        main, ["companion", "policy", *args, "--enabled", "--grants", "read,events", "--conversation", ALICE]
    )
    assert policy.exit_code == 0 and "native_send" in policy.output
    audit = json.loads(policy.output)["changes"]
    assert len(audit) == 1 and audit[0]["revision"] == 2
    assert ALICE not in json.dumps(audit)
    assert profile.policy().changes == []
    with closing(ConnectionManager(Profile(root), binary)) as manager:
        assert manager.status()["snapshot"] == "unavailable"
        assert manager.resolve(ALICE, "events").instance.id == "demo-alpha"
        with pytest.raises(ConnectionProblem, match="permission_denied"):
            manager.resolve(BOB)
        original = (root / "instances.json").read_bytes()
        data["instances"][0]["body"] = "untrusted fixture content"
        rejected = register()
        assert rejected.exit_code != 0 and "untrusted fixture content" not in rejected.output
        assert (root / "instances.json").read_bytes() == original
        data["instances"][0].pop("body")
        data["instances"][0]["account"] = "f" * 64
        assert "account_mismatch" in register().output
        data["instances"] = rows(profile)
        data["instances"][0]["generation"] = 2
        assert register().exit_code == 0
        assert manager.resolve(ALICE).instance.generation == 2
        data["instances"][0]["generation"] = 1
        assert "stale_registration" in register().output


def test_incompatible_protocol_never_reads_registry_before_hello(profile, binary):
    import subprocess

    fd = os.open(profile.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        frames = [
            {"op": "discover", "id": "b" * 32},
            {"op": "hello", "id": "c" * 32, "versions": [312], "account": profile.account},
            {"op": "hello", "id": "d" * 32, "versions": [1], "account": profile.account},
            {"op": "discover", "id": "e" * 32, "boot": "another"},
            {"op": "hello", "id": "f" * 32, "versions": [1], "account": "f" * 64},
            {"op": "send", "id": "g" * 32},
        ]
        result = subprocess.run(
            [str(binary), "--directory-fd", str(fd)],
            pass_fds=(fd,),
            check=True,
            input="".join(json.dumps(f) + "\n" for f in frames),
            text=True,
            capture_output=True,
            timeout=5,
        )
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        assert [row.get("error") for row in responses] == [
            "handshake",
            "unsupported",
            None,
            "handshake",
            "handshake",
            "unsupported",
        ]
        assert all("instances" not in row for row in responses)
        assert responses[2]["capabilities"] == ["discover", "events"]
        too_big = subprocess.run(
            [str(binary), "--directory-fd", str(fd)],
            pass_fds=(fd,),
            input=b"x" * 4200 + b"\n",
            capture_output=True,
            timeout=5,
        )
        assert too_big.returncode != 0 and not too_big.stdout
    finally:
        os.close(fd)


@pytest.mark.parametrize("invalid", ["unsafe", "symlink", "oversized", "missing"])
def test_registry_file_denials_have_no_descriptor_or_data(invalid, profile, binary, tmp_path):
    path = profile.root / "instances.json"
    if invalid == "unsafe":
        path.chmod(0o644)
    elif invalid == "symlink":
        path.symlink_to(path.rename(tmp_path / "old"))
    elif invalid == "oversized":
        path.write_bytes(b"0" * 262145)
    else:
        path.unlink()
    with closing(ConnectionManager(profile, binary)) as manager:
        status = manager.status()
        assert status["state"] in ("private_file_required", "input_too_large", "disconnected")
        assert status["snapshot"] == "available" and not status["instances"]
        assert str(profile.root) not in json.dumps(status)


def test_snapshot_binding_fail_closed_and_permission_degrades_independently(profile):
    file = profile.root / "snapshot/decrypted/binding.json"
    write_json(file, {"account": "f" * 64}, replace=True)
    with closing(Snapshot(profile)) as snap:
        assert snap.call("messages", ALICE)["code"] == "snapshot_mismatch"
    with closing(ConnectionManager(profile)) as manager:
        assert manager.status()["snapshot"] == "unavailable"


def test_companion_timeout_is_bounded_and_reaped(profile, tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX pipe only")
    helper = tmp_path / "stalled-companion"
    helper.write_text("#!/bin/sh\nexec /bin/sleep 15\n")
    helper.chmod(0o700)
    with closing(CompanionClient(profile, helper, timeout=0.1)) as client:
        start = time.monotonic()
        with pytest.raises(ConnectionProblem, match="timeout"):
            client.discover()
        assert time.monotonic() - start < 4
        assert client._process is None


@pytest.mark.parametrize("swap", ["folder", "shard", "redirect"])
def test_substituted_snapshot_fails_before_read(tmp_path, profile, swap):
    other = initialize_demo(tmp_path / "other", "other")
    first = profile.snapshot() / "decrypted"
    second = other.snapshot() / "decrypted"
    if swap == "folder":
        first.rename(tmp_path / "original")
        second.rename(first)
    else:
        part = "message" if swap == "redirect" else "message/message_0.db"
        (first / part).rename(tmp_path / "original")
        (first / part).symlink_to(second / part)
    with closing(Snapshot(profile)) as snap:
        assert snap.call("messages", ALICE)["code"] == "snapshot_mismatch"
        assert snap.reader is None


def test_old_queue_page_cannot_starve_current_revision(profile):
    transport = Mock()
    transport.send.return_value = SendResult(DeliveryState.SUBMITTED)
    profile.update(grants=["read", "write"])
    engine = queue(profile, transport)
    items = [IncomingMessage(ALICE, i, sender_wxid=ALICE, text="fixture") for i in range(8, 108)]
    assert engine.ingest(items)["queued"] == 100
    profile.update(grants=["read"])
    skipped = engine.ingest([IncomingMessage(BOB, 108, sender_wxid=BOB, text="fixture")])
    assert skipped["skipped_scope"] == 1 and not skipped["queued"]
    assert engine.ledger.get("reply:wxid_bob:108") is None
    profile.update(grants=["read", "write"])
    assert engine.ingest([IncomingMessage(BOB, 109, sender_wxid=BOB, text="fixture")])["queued"] == 1
    result = engine.flush()
    assert result["scope_revoked"] == 101 and result["attempted"] == result["submitted"] == 1
    assert engine.ledger.counts()["rejected"] == 101
    transport.send.assert_called_once()
    assert transport.send.call_args.args[0].target == BOB


def test_other_worker_skips_whole_foreign_pages_without_rejecting(profile):
    from chatvault_mcp.reply import OutboundRequest

    transport = Mock()
    transport.send.return_value = SendResult(DeliveryState.SENT)
    profile.update(grants=["read", "write"])
    engine = queue(profile, transport)
    engine.ledger.enqueue(OutboundRequest("owned", BOB, "plain", account_id=ACTOR))
    ordinary = ReplyEngine(engine.ledger, engine.ruleset, ACTOR, transport, max_delivery_per_flush=1)
    result = ordinary.flush()
    assert result["scope_held"] == 1 and result["sent"] == 1
    assert engine.ledger.get("reply:wxid_alice:7")["state"] == "pending"
    assert engine.ledger.get("owned")["state"] == "sent"


def test_profile_reply_cli_checks_account_before_initializing_reader(tmp_path, profile, monkeypatch):
    from chatvault_mcp.companion.profile import initialize_registered
    from chatvault_mcp.demo import _build_demo_config

    runner = CliRunner()
    target = initialize_registered(tmp_path / "registered", ACTOR, "publisher")
    config = _build_demo_config(profile.snapshot())
    reader = Mock()
    reader.return_value.get_messages.return_value = {"messages": []}
    load = Mock(return_value=(config, None))
    monkeypatch.setattr("chatvault_mcp.cli._load_cli_config_strict", load)
    monkeypatch.setattr("chatvault_mcp.db.reader.HistoryReader", reader)
    args = ["reply", "--once", "--connection-profile", str(target.root)]
    assert runner.invoke(main, args).exit_code == 2
    assert (
        runner.invoke(
            main, ["reply", "--once", "--connection-profile", str(profile.root), "--config", "example"]
        ).exit_code
        == 1
    )
    load.assert_not_called()
    args.extend(["--config", "example"])
    denial = runner.invoke(main, args)
    assert denial.exit_code == 1 and "account_mismatch" in denial.output
    reader.assert_not_called()
    config.wxid = ACTOR
    target.update(enabled=True, grants=["read"], conversations=[ALICE])
    run = runner.invoke(main, args)
    assert run.exit_code == 0, run.output
    assert reader.return_value.get_messages.call_count == 1
    assert reader.return_value.get_messages.call_args.args[0] == ALICE
    assert '"out_attempted": 0' in run.output and (target.root / "reply-queue.sqlite").is_file()
    target.update(enabled=False)
    assert runner.invoke(main, args).exit_code == 0
    reader.return_value.get_messages.assert_called_once()
    reader.return_value.list_chats.assert_not_called()


@pytest.mark.parametrize(
    ("host", "expected"), [("localhost", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("::1", "[::1]")]
)
def test_http_client_profile_matches_loopback_and_never_prints_token(profile, host, expected):
    result = CliRunner().invoke(
        main,
        [
            "companion",
            "client-config",
            "--profile",
            str(profile.root),
            "--transport",
            "streamable-http",
            "--host",
            host,
            "--port",
            "8899",
        ],
    )
    assert result.exit_code == 0
    output = next(iter(json.loads(result.output)["mcpServers"].values()))
    assert output["url"] == f"http://{expected}:8899/mcp"
    assert "${CHATVAULT_MCP_HTTP_TOKEN}" in output["headers"]["Authorization"]
    assert (profile.root / "http-token").read_text().strip() not in result.output


def test_recreated_profile_cannot_inherit_prior_actor_cursors(profile, binary):
    with closing(ConnectionManager(profile, binary)) as old:
        cursor = old.events(ALICE, None)["head_cursor"]
        root = profile.root
        root.rename(root.with_name("original-profile"))
        current = initialize_demo(root, "alpha")
        assert current.account == profile.account
        assert old.status()["state"] == "profile_changed"
        with closing(ConnectionManager(current, binary)) as replacement:
            assert replacement.events(ALICE, cursor)["gap"] == "scope_changed"


def test_owner_change_log_is_bounded_and_contains_no_chat_text(profile):
    for i in range(36):
        profile.update(conversations=[f"private-room-{i}"])
    result = profile.policy().model_dump()
    assert len(result["changes"]) == 32
    assert [s["revision"] for s in result["changes"]] == list(range(6, 38))
    assert "private-room" not in json.dumps(result["changes"])


@pytest.mark.parametrize("mode", ["missing", "revoked", "after_claim", "unchanged", "unlinked", "rejected"])
@pytest.mark.usefixtures("bridge_status")
def test_linked_bridge_hold_never_bypasses_profile_revocation(profile, monkeypatch, mode):
    from chatvault_mcp.reply import HttpSendTransport
    from chatvault_mcp.send import SendAdapterConfig, resolve_approval

    profile.update(grants=["read", "write"])
    url = "http://127.0.0.1:1/send"
    transport = HttpSendTransport(url)
    hold = SendResult(
        DeliveryState.AWAITING_APPROVAL, "bridge_approval_required:fixture", "approval_required", approval_id="fixture"
    )
    monkeypatch.setattr(transport, "send", Mock(return_value=hold))
    engine = queue(profile, transport)
    assert engine.flush()["awaiting_approval"] == 1
    approve = mode != "rejected"
    decision = Mock(return_value={"status": "ok", "state": "submitted" if approve else "rejected"})
    monkeypatch.setattr("chatvault_mcp.bridge_client.resolve_bridge_approval", decision)
    if mode in ("revoked", "rejected"):
        profile.update(enabled=False)
    if mode == "after_claim":
        original = engine.ledger.claim_bridge_approval

        def revoke(*args, **kwargs):
            claimed = original(*args, **kwargs)
            profile.update(grants=["read"])
            return claimed

        monkeypatch.setattr(engine.ledger, "claim_bridge_approval", revoke)

    def resolve():
        return resolve_approval(
            SendAdapterConfig(api_url=url),
            "unrelated" if mode == "unlinked" else "fixture",
            approve=approve,
            account_id=ACTOR,
            ledger=engine.ledger,
            profile=None if mode == "missing" else profile,
        )

    if mode in ("missing", "revoked", "unlinked"):
        with pytest.raises(ValueError, match="profile|Profile"):
            resolve()
        decision.assert_not_called()
        assert engine.ledger.get("reply:wxid_alice:7")["state"] == "awaiting_approval"
    elif mode == "after_claim":
        assert resolve()["status"] == "partial"
        decision.assert_not_called()
        assert engine.ledger.get("reply:wxid_alice:7")["state"] == "unknown"
    else:
        assert resolve()["ledger_reconciled"]["state"] == ("submitted" if approve else "rejected")
        decision.assert_called_once()


def test_duplicate_contact_resolution_is_scoped_before_ranking_and_pagination(profile, monkeypatch):
    import sqlite3

    db_path = profile.snapshot() / "decrypted/contact/contact.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "UPDATE contact SET remark='Shared display',nick_name='Shared' WHERE username IN (?,?)", (ALICE, BOB)
        )
    with closing(Snapshot(profile)) as snap:
        found = snap.call("resolve_session", None, query="Shared display")
        assert found["ambiguous"] and found["session"] is None
        assert {r["username"] for r in found["candidates"]} == {ALICE, BOB}
        assert not any(k in r for r in found["candidates"] for k in ("summary", "unread_count", "last_timestamp"))
        one = snap.call("resolve_session", None, query="Shared display", limit=1)
        assert one["ambiguous"] and one["session"] is None and len(one["candidates"]) == 1
        assert snap.call("resolve_session", None, query=ALICE)["session"] == ALICE
        assert snap.call("resolve_session", None, query="发布冲刺")["is_group"]
        profile.update(conversations=[BOB])
        visible = snap.call("resolve_session", None, query="Shared display", limit=1)
        assert visible["session"] == BOB and not visible["ambiguous"] and ALICE not in json.dumps(visible)
        assert not snap.call("resolve_session", None, query=ALICE)["found"]
        monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
        assert not snap.call("resolve_session", None, query=BOB)["found"]
        assert snap.call("search", None, query="Shared")["code"] == "permission_denied"

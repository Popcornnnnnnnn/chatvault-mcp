# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Offline operation boundaries. No live account, bridge, client, or outbound network."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import replace
import json
import sqlite3
import subprocess
import sys
import threading
import time
from unittest.mock import Mock
import urllib.error

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.reply import (
    CommandTransport,
    DeliveryState,
    HttpSendTransport,
    OutboundLedger,
    OutboundRequest,
    ReplyEngine,
    ReplyRule,
    RuleSet,
    SendResult,
    message_from_row,
)
from chatvault_mcp.reply.dispatch import dispatch
from chatvault_mcp.reply.receipts import classify_http
from chatvault_mcp.send import IdempotencyConflictError, approve_and_send, send_text
from chatvault_mcp.send_policy import SendSafetyPolicy

URL = "http://127.0.0.1:1/send"
ACTOR = "wxid_test_owner"
PEER = "wxid_alice"
POLICY = SendSafetyPolicy.unrestricted()


class Response:
    def __init__(self, payload, status=200):
        self.status = status
        self.body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size=None):
        return self.body[:size]


@pytest.fixture
def adapter(monkeypatch, bridge_status):
    call = Mock(side_effect=AssertionError("unscripted adapter call"))
    monkeypatch.setattr("chatvault_mcp.reply.transport._open_send", call)
    return call


def submit(ledger, key="op", text="receipt body", **kwargs):
    return send_text(PEER, text, key, api_url=URL, ledger=ledger, policy=POLICY, **kwargs)


@pytest.mark.parametrize(
    ("payload", "http_status", "expected"),
    [
        ({"status": "ok", "retcode": 0}, 200, "sent"),
        ({"status": "ok", "state": "sent"}, 200, "sent"),
        ({"status": "ok", "state": "submitted", "delivery": "unknown"}, 200, "submitted"),
        ({"status": "ok", "state": "unknown"}, 200, "unknown"),
        ({"status": "ok", "state": "unexpected"}, 200, "unknown"),
        ({"status": "ok", "state": None}, 200, "unknown"),
        ({"status": "ok", "state": ""}, 200, "unknown"),
        ({"status": "ok", "state": "failed"}, 200, "failed"),
        ({"status": "failed", "retcode": 1}, 200, "failed"),
        ({"status": "failed"}, 202, "unknown"),
        ({"status": "failed", "server_id": "751"}, 200, "unknown"),
        ({"status": "failed", "reason": "native_submission_only"}, 200, "unknown"),
        ({"status": "ok", "reason": " Submission_Only "}, 200, "submitted"),
        ({"status": "ok", "code": "approval_required"}, 200, "unknown"),
        ({"status": "failed", "state": "awaiting_approval", "approval_id": "h"}, 202, "unknown"),
        ({"status": "ok", "state": "sent", "delivery": "unknown"}, 200, "submitted"),
        ({"status": "ok", "delivery": "unknown"}, 200, "submitted"),
        ({"status": "submitted", "operation_id": "upstream-1"}, 200, "submitted"),
        ({"status": "ok", "state": "staged"}, 200, "staged"),
        ({"status": "ok", "draft_only": True}, 200, "staged"),
        ({"status": "ok", "state": "pending"}, 200, "submitted"),
        ({"status": "ok"}, 202, "submitted"),
        ({"status": "ok", "approval_id": "a"}, 202, "awaiting_approval"),
        ({"status": "approval_required"}, 202, "unknown"),
        ({"status": "error", "phase": "after_dispatch"}, 200, "unknown"),
        ({"status": "error", "phase": "before_dispatch"}, 200, "failed"),
        ({"status": "error", "state": "unknown"}, 200, "unknown"),
        ({"status": "ok", "state": "submitted", "retcode": 5}, 200, "unknown"),
        ({"status": "ok", "state": "sent", "retcode": False}, 200, "unknown"),
        ({"status": "ok", "state": "sent", "retcode": 1}, 200, "unknown"),
        ({"status": "ok", "code": "result_unknown"}, 200, "unknown"),
        ({"status": "ok", "reason": "persistence_failed"}, 200, "unknown"),
        ({"status": "ok", "state": "sent", "approval_id": "a"}, 202, "unknown"),
        ({"status": "ok", "state": "staged", "retcode": 1}, 200, "unknown"),
        ({"status": "ok", "state": "sent"}, 500, "unknown"),
        ({}, 200, "unknown"),
    ],
)
def test_adapter_states_are_explicit(payload, http_status, expected):
    assert classify_http(payload, http_status).state.value == expected


@pytest.mark.parametrize(
    ("response", "state"),
    [
        (Response({"status": "ok", "state": "submitted"}), "submitted"),
        (Response({"status": "ok", "state": "unknown"}), "unknown"),
        (Response({"status": "ok", "state": "surprise"}), "unknown"),
        (Response({"status": "ok"}, 202), "submitted"),
        (Response(b'{"status":"ok"'), "unknown"),
        (Response([]), "unknown"),
        (Response({"status": "ok", "success": False}), "unknown"),
        (Response({"status": "ok", "error": "private fixture message"}), "unknown"),
        (Response({"status": "failed", "approval_id": "pending-review"}), "unknown"),
        (Response({"status": "failed", "delivery": "accepted"}), "unknown"),
        (Response({"status": "ok", "state": "staged", "server_id": 7001}), "unknown"),
        (Response({"status": "ok", "state": "staged"}, 202), "unknown"),
        (Response({"status": "ok", "user_id": "another"}), "unknown"),
        (Response({"status": "ok", "body": "different body"}), "unknown"),
        (Response({"status": "ok", "text": "different body"}), "unknown"),
        (Response({"status": "ok", "body": "receipt body", "text": "different body"}), "unknown"),
        (Response({"status": "ok", "text": "receipt body", "body": None}), "unknown"),
        (Response({"status": "failed", "text": None}), "unknown"),
        (Response({"status": "ok", "padding": "x" * 1_048_576}), "unknown"),
        (Response({"status": "approval_required"}, 202), "unknown"),
        (Response({"status": "ok", "retcode": 1001}), "unknown"),
        (urllib.error.HTTPError(URL, 429, "busy", {}, None), "unknown"),
        (Response(b'{"status":"ok","state":"unknown","state":"sent"}'), "unknown"),
        (Response(b'{"status":"ok","data":"\xff"}'), "unknown"),
        (TimeoutError("timeout"), "unknown"),
        (ConnectionResetError("lost response"), "unknown"),
        (urllib.error.URLError(TimeoutError()), "unknown"),
        (urllib.error.HTTPError(URL, 503, "unavailable", {}, None), "unknown"),
    ],
)
def test_uncertain_effect_is_held_across_reopen_and_all_claim_paths(tmp_path, adapter, response, state):
    path = tmp_path / "ledger.sqlite"
    ledger = OutboundLedger(path)
    adapter.side_effect = [response]
    first = submit(ledger)
    assert first["status"] == first["state"] == state
    assert not first["retry_unknown"] and not first["state_confirmed_from_local_proof"]
    ledger = OutboundLedger(path)
    repeat = submit(ledger)
    assert repeat["deduplicated"] and repeat["status"] == state
    assert repeat["operation_id"] == first["operation_id"]
    assert repeat["receipt"] == first["receipt"]
    assert adapter.call_count == 1 and ledger.counts()[state] == 1
    assert ledger.quota_usage()["minute"] == 1
    assert ledger.claim_for_send(OutboundRequest("op", PEER, "receipt body"))[0] == state
    assert not ledger.claim_deliverable() and not ledger.deliverable()
    assert not ledger.approve("op")["updated"] and not ledger.reject("op")["updated"]
    with pytest.raises(IdempotencyConflictError):
        submit(ledger, text="changed")
    ledger.mark_failed("op", "late failure")
    assert ledger.get("op")["state"] == state
    assert ledger.get("op")["attempts"] == 1


def test_refusal_is_retryable_but_retains_previous_receipt(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [
        ConnectionRefusedError(),
        Response({"status": "ok", "state": "sent", "operation_id": "remote-1", "server_id": 7001}),
    ]
    refused = submit(ledger)
    sent = submit(ledger)
    assert refused["status"] == "failed" and sent["status"] == "ok"
    assert refused["operation_id"] == sent["operation_id"] and sent["attempts"] == 2
    history = ledger.attempt_history(sent["operation_id"])
    assert [r["receipt"]["phase"] for r in history] == ["adapter_response", "before_dispatch"]
    assert len({r["attempt_id"] for r in history}) == 2
    assert sent["receipt"]["server_id"] == "7001"
    assert sent["receipt"]["adapter_operation_id"] == "remote-1"
    assert submit(ledger)["deduplicated"] and adapter.call_count == 2


def test_claim_identity_includes_scope_mode_and_reference(tmp_path):
    ledger = OutboundLedger(tmp_path / "q")
    req = OutboundRequest("k", PEER, "identical", 18, "912", account_id=ACTOR, source_server_id="912")
    status, row = ledger.claim_for_send(req)
    assert status == "claimed" and row["operation_id"] and row["request_hash"]
    assert ACTOR not in json.dumps(row)
    assert ledger.claim_for_send(req)[0] == "in_flight"
    for changed in (
        replace(req, source_msg_id=19),
        replace(req, reply_to="913"),
        replace(req, source_server_id="913"),
        replace(req, reply_to=None),
        replace(req, account_id="wxid_test_other"),
        replace(req, account_id=""),
    ):
        assert ledger.claim_for_send_guarded(changed, POLICY)[0] == "conflict"
    ledger.mark_sent("k")
    assert ledger.claim_for_send(req, draft_only=True)[0] == "staged_conflict"


def test_quote_does_not_confuse_local_id_with_source_server_id(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    rules = RuleSet([ReplyRule("r", "thanks", match="any", reply_quote=True)])
    transport = HttpSendTransport(URL, supports_quote=True)
    engine = ReplyEngine(ledger, rules, ACTOR, transport)
    row = {"local_id": 7, "server_id": 501, "content": "same", "type": 1, "sender_wxid": PEER}
    first = message_from_row(PEER, row)
    second = message_from_row(PEER, {**row, "local_id": 8, "server_id": 502})
    assert engine.ingest([first, second])["queued"] == 2
    other = ReplyEngine(ledger, rules, "wxid_test_other", transport)
    assert other.flush()["attempted"] == 0
    assert adapter.call_count == 0
    adapter.side_effect = [Response({"status": "ok", "state": "submitted"}) for _ in range(2)]
    assert engine.flush()["submitted"] == 2 and engine.flush()["attempted"] == 0
    payloads = [json.loads(call.args[0].data) for call in adapter.call_args_list]
    assert {p["reply_to"] for p in payloads} == {"501", "502"}
    for payload in payloads:
        assert payload["reply_to"] == payload["source_server_id"]
    missing = replace(first, msg_id=9, raw={})
    engine.ingest([missing])
    assert engine.flush()["failed"] == 1
    unsupported = HttpSendTransport(URL).send(OutboundRequest("k", PEER, "a", reply_to="501", source_server_id="501"))
    assert unsupported.reason == "quote_unavailable"
    assert adapter.call_count == 2


def test_crash_after_durable_claim_recovers_without_replay(tmp_path):
    path = tmp_path / "q"
    child = """
import os, sys
from chatvault_mcp.reply import OutboundLedger, OutboundRequest
ledger = OutboundLedger(sys.argv[1])
status, row = ledger.claim_for_send(OutboundRequest("k","filehelper","fixture"), lease_seconds=60)
assert status == "claimed" and row["attempt_id"]
os._exit(7)
"""
    assert subprocess.run([sys.executable, "-c", child, str(path)], timeout=30).returncode == 7
    ledger = OutboundLedger(path)
    row = ledger.get("k")
    assert row["state"] == "sending"
    assert ledger.claim_for_send(OutboundRequest("k", "filehelper", "fixture"))[0] == "in_flight"
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE outbound_ledger SET lease_until=0.1")
    recovered = OutboundLedger(path)
    assert recovered.claim_deliverable() == []
    saved = recovered.get("k")
    assert saved["state"] == "unknown" and saved["attempts"] == 1
    assert saved["operation_id"] == row["operation_id"]
    assert recovered.attempt_history(saved["operation_id"])[0]["receipt"]["reason"] == "lease_expired"
    recovered.record_result("k", SendResult(DeliveryState.SENT), attempt_id=row["attempt_id"])
    assert recovered.get("k")["state"] == "unknown"


def test_parallel_dispatches_see_one_operation_and_one_attempt(tmp_path, adapter):
    path = tmp_path / "q"
    barrier = threading.Barrier(8)

    def worker(_):
        ledger = OutboundLedger(path)
        barrier.wait(timeout=10)
        return submit(ledger)

    adapter.side_effect = [Response({"status": "ok", "state": "unknown"})]
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(worker, range(8)))
    assert adapter.call_count == 1
    assert len({r["operation_id"] for r in receipts}) == 1
    assert sum(not r["deduplicated"] for r in receipts) == 1
    assert all(r["status"] in ("pending", "unknown") for r in receipts)


def test_persistence_failure_does_not_redispatch(tmp_path, adapter, monkeypatch):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "ok", "state": "sent"})]
    original = ledger.record_result
    errors = [sqlite3.OperationalError("write failed")]

    def fail_once(*args, **kwargs):
        if errors:
            raise errors.pop()
        return original(*args, **kwargs)

    monkeypatch.setattr(ledger, "record_result", fail_once)
    first = submit(ledger)
    assert first["status"] == "unknown" and first["receipt"]["reason"] == "persistence_failed"
    assert submit(ledger)["deduplicated"] and adapter.call_count == 1


def test_failed_initial_commit_never_invokes_transport(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    with contextlib.closing(sqlite3.connect(ledger.db_path)) as db, db:
        db.execute("""CREATE TRIGGER deny_claim BEFORE INSERT ON outbound_attempts
                    BEGIN SELECT RAISE(ABORT, 'disk error'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        submit(ledger)
    assert ledger.get("op") is None and adapter.call_count == 0


def profile(tmp_path, *, actor=ACTOR, excluded=()):
    root = tmp_path / "fixture"
    root.mkdir(exist_ok=True)
    return Config(
        db_dir=root,
        wechat_base_dir=tmp_path,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=root,
        decoded_image_dir=tmp_path / "img",
        runtime_dir=tmp_path / "rt",
        wxid=actor,
        send_api_url=URL,
        send_allowed_targets=[PEER],
        excluded_contacts=list(excluded),
    )


def history(cfg, messages):
    """Real sharded reader, with a synthetic sender index and message table."""
    folder = cfg.db_dir / "message"
    folder.mkdir()
    table = md5_table(PEER)
    with contextlib.closing(sqlite3.connect(folder / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT)")
        db.execute("INSERT INTO TimeStamp VALUES (?)", (int(time.time()),))
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)")
        db.executemany("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES (?, ?, 0)", [(1, ACTOR), (2, PEER)])
        db.execute(f"""CREATE TABLE "{table}"(
            local_id INT, server_id INT, local_type INT, sort_seq INT, real_sender_id INT,
            create_time INT, status INT, source TEXT, message_content TEXT,
            compress_content TEXT, WCDB_CT_message_content INT, WCDB_CT_source INT)""")
        db.executemany(
            f'INSERT INTO "{table}" VALUES(?, ?, 1, ?, ?, ?, 2, "", ?, NULL, 0, 0)',
            [(i, sid, i, sender, ts, body) for i, (sid, sender, ts, body) in enumerate(messages, 1)],
        )
    return HistoryReader(cfg.db_dir)


def test_mcp_reconcile_requires_independent_account_bound_proof(tmp_path, adapter):
    cfg = profile(tmp_path)
    now = int(time.time())
    rows = [(100 + i, 1, now - 20, f"prior {i}") for i in range(40)]
    receipt_ts = now + 60
    rows.extend([(701, 1, receipt_ts, "receipt body"), (702, 1, receipt_ts, "receipt body")])
    reader = history(cfg, rows)
    ledger = OutboundLedger(tmp_path / "q")
    server = create_mcp_server(config=cfg, reader=reader, outbound_ledger=ledger)
    adapter.side_effect = [
        Response(
            {
                "status": "ok",
                "state": "submitted",
                "server_id": 701,
                "operation_id": "remote-1",
                "text": "receipt body",
                "detail": "do not echo",
            }
        )
    ]
    args = {"idempotency_key": "op"}
    initial = server.call_tool_sync("wechat_core_send_text", {**args, "target": PEER, "body": "receipt body"})
    assert initial["status"] == "submitted"
    assert "do not echo" not in json.dumps(initial) and "receipt body" not in json.dumps(initial)
    before = server.call_tool_sync("wechat_core_operation_get", args)
    assert before["status"] == "submitted"
    assert before["receipt"]["adapter_operation_id"] == "remote-1"
    assert not before["state_confirmed_from_local_proof"]
    default = server.call_tool_sync("wechat_core_reconcile", args)
    assert default["reconciliation"]["observation"] == "not_requested"
    assert not default["state_confirmed_from_local_proof"]
    proof = server.call_tool_sync("wechat_core_reconcile", {**args, "confirm": True})
    assert proof["reconciliation"]["observation"] == "matched_server_id"
    assert proof["status"] == "sent" and proof["state_confirmed_from_local_proof"]
    assert proof["delivery"] == "unknown" and "receipt body" not in json.dumps(proof)
    after = server.call_tool_sync("wechat_core_operation_get", args)
    assert after["confirmed_at"] == proof["confirmed_at"] and after["state_confirmed_from_local_proof"]
    assert after["receipt"]["state"] == "submitted"
    repeat = server.call_tool_sync("wechat_core_reconcile", {**args, "confirm": True})
    assert repeat["attempts"] == 1 and repeat["confirmed_at"] == proof["confirmed_at"]
    assert len(repeat["attempt_history"]) == 1 and adapter.call_count == 1
    assert OutboundLedger(ledger.db_path).reconcile("op")["state_confirmed_from_local_proof"]
    assert ledger.quota_usage()["minute"] == 1


@pytest.mark.parametrize(
    ("message", "expected_id", "reason"),
    [
        ((701, 1, 0, "receipt body"), None, "candidate_only"),
        ((701, 2, 0, "receipt body"), None, "not_observed"),
        ((701, 2, 0, "receipt body"), 701, "reference_mismatch"),
        ((701, 1, 0, "other"), 701, "reference_mismatch"),
        ((701, 1, 0, "receipt body"), 702, "not_observed"),
        ((701, 1, -30, "receipt body"), 701, "reference_mismatch"),
        ((701, 1, 3600, "receipt body"), 701, "reference_mismatch"),
        ((0, 1, 0, "receipt body"), 0, "not_observed"),
    ],
)
def test_reconcile_does_not_guess(tmp_path, adapter, message, expected_id, reason):
    cfg = profile(tmp_path)
    now = int(time.time())
    sid, sender, offset, text = message
    rows = [(i, 1, now - 3, "unrelated") for i in range(1, 50)]
    rows.append((sid, sender, now + offset, text))
    reader = history(cfg, rows)
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "ok", "state": "unknown", "server_id": expected_id})]
    submit(ledger, config=cfg)
    server = create_mcp_server(config=cfg, reader=reader, outbound_ledger=ledger)
    result = server.call_tool_sync("wechat_core_reconcile", {"idempotency_key": "op", "confirm": True})
    assert result["reconciliation"]["observation"] == reason
    assert result["status"] == "unknown" and not result["state_confirmed_from_local_proof"]
    assert result["attempts"] == 1 and adapter.call_count == 1


def test_same_text_does_not_confirm_or_expose_body(tmp_path, adapter):
    now = int(time.time()) + 60
    cfg = profile(tmp_path)
    reader = history(cfg, [(41, 1, now, "receipt body"), (42, 1, now, "receipt body")])
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "ok"})]
    submit(ledger, config=cfg)
    args = {"idempotency_key": "op", "confirm": True}
    server = create_mcp_server(config=cfg, reader=reader, outbound_ledger=ledger)
    rec = server.call_tool_sync("wechat_core_reconcile", args)
    assert rec["reconciliation"]["observation"] == "ambiguous_text"
    assert not rec["state_confirmed_from_local_proof"] and rec["status"] == "sent"
    assert rec["receipt"]["reason"] == "legacy_ok"
    assert "receipt body" not in json.dumps(rec)
    for other in ("", "wxid_test_other"):
        changed = create_mcp_server(config=profile(tmp_path, actor=other), reader=reader, outbound_ledger=ledger)
        assert changed.call_tool_sync("wechat_core_reconcile", args)["status"] == "not_found"
        with pytest.raises(IdempotencyConflictError):
            submit(ledger, config=profile(tmp_path, actor=other))
    hidden = create_mcp_server(config=profile(tmp_path, excluded=[PEER]), reader=reader, outbound_ledger=ledger)
    for name, kwargs in (("reconcile", args), ("operation_get", {"idempotency_key": "op"})):
        blocked = hidden.call_tool_sync("wechat_core_" + name, kwargs)
        assert blocked["error_type"] == "PrivacyPolicyExcluded"
        assert PEER not in json.dumps(blocked)
    assert adapter.call_count == 1


def test_one_outbound_message_cannot_confirm_two_operations(tmp_path, adapter):
    cfg = profile(tmp_path)
    reader = history(cfg, [(701, 1, int(time.time()) + 60, "receipt body")])
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "submitted", "server_id": "701"}) for _ in range(2)]
    server = create_mcp_server(config=cfg, reader=reader, outbound_ledger=ledger)
    for key, expected in (("one", True), ("two", False)):
        submit(ledger, key=key, config=cfg)
        result = server.call_tool_sync("wechat_core_reconcile", {"idempotency_key": key, "confirm": True})
        assert result["state_confirmed_from_local_proof"] is expected
    assert result["reconciliation"]["observation"] == "proof_conflict"
    assert ledger.get("two")["state"] == "submitted"


def test_command_timeout_and_unhandled_transport_exception_are_held(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("fixture", 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    req = OutboundRequest("k", PEER, "fixture")
    assert CommandTransport(["fixture"]).send(req).state == DeliveryState.UNKNOWN
    ledger = OutboundLedger(tmp_path / "q")
    assert ledger.enqueue(replace(req, account_id=ACTOR))
    transport = Mock()
    transport.send.side_effect = RuntimeError("must never be echoed")
    engine = ReplyEngine(ledger, RuleSet(), ACTOR, transport)
    assert engine.flush()["unknown"] == 1
    assert engine.flush()["attempted"] == 0 and transport.send.call_count == 1
    assert "must never be echoed" not in json.dumps(ledger.get("k"))


def test_approval_uses_same_claim_and_never_reopens_unknown(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    policy = SendSafetyPolicy(approval_mode="all")
    held = send_text(PEER, "approve", "k", ledger=ledger, api_url=URL, policy=policy)
    assert held["status"] == "awaiting_approval" and held["attempts"] == 0
    cfg = replace(profile(tmp_path, actor=""), send_outbound_mode="stage")
    with pytest.raises(ValueError, match="stage"):
        approve_and_send("k", config=cfg, ledger=ledger, policy=policy)
    assert ledger.get("k")["state"] == "awaiting_approval"
    adapter.assert_not_called()
    adapter.side_effect = [TimeoutError()]
    approved = approve_and_send("k", ledger=ledger, api_url=URL, policy=policy)
    assert approved["status"] == "unknown" and approved["operation_id"] == held["operation_id"]
    assert not ledger.approve("k")["updated"] and not ledger.reject("k")["updated"]
    retry = send_text(PEER, "approve", "k", ledger=ledger, api_url=URL, policy=policy)
    assert retry["status"] == "unknown" and retry["deduplicated"]
    assert adapter.call_count == 1


def test_cli_uncertainty_is_machine_readable(tmp_path, adapter, monkeypatch):
    cfg = profile(tmp_path)
    monkeypatch.setattr("chatvault_mcp.cli._load_cli_config_strict", lambda *_a, **_kw: (cfg, None))
    adapter.side_effect = [Response({"status": "ok", "state": "unknown"})]
    runner = CliRunner()
    for duplicate in (False, True):
        run = runner.invoke(main, ["send", "-t", PEER, "-b", "hi", "-k", "cli-key"])
        assert run.exit_code == 2, run.output
        receipt = json.loads(run.output)
        assert receipt["status"] == "unknown" and receipt["deduplicated"] is duplicate
        assert receipt["retry_unknown"] is False
    counts = runner.invoke(main, ["send-queue", "status", "--json"])
    assert json.loads(counts.output)["counts"]["unknown"] == 1
    assert adapter.call_count == 1


def test_attempt_token_is_single_use_and_bound_to_exact_request(tmp_path):
    ledger = OutboundLedger(tmp_path / "q")
    req = OutboundRequest("k", PEER, "text", account_id=ACTOR)
    _, claim = ledger.claim_for_send(req)
    transport = Mock()
    transport.send.return_value = SendResult(DeliveryState.SUBMITTED)
    with pytest.raises(ValueError, match="claim"):
        dispatch(ledger, claim, replace(req, body="changed"), transport)
    with pytest.raises(ValueError, match="claim"):
        dispatch(ledger, claim, replace(req, metadata={"display_name": "Another"}), transport)
    transport.send.assert_not_called()
    dispatch(ledger, claim, req, transport)
    with pytest.raises(ValueError, match="claim"):
        dispatch(ledger, claim, req, transport)
    assert transport.send.call_count == 1
    assert ledger.attempt_history(claim["operation_id"])[0]["dispatch_started_at"]


def test_dispatch_crash_does_not_strand_untouched_queue_or_repeat(tmp_path):
    path = tmp_path / "q"
    ledger = OutboundLedger(path)
    for key in ("first", "second"):
        ledger.enqueue(OutboundRequest(key, PEER, key, account_id=ACTOR))
    transport = Mock()
    transport.send.side_effect = [SystemExit(1), SendResult(DeliveryState.SENT)]
    with pytest.raises(SystemExit):
        ReplyEngine(ledger, RuleSet(), ACTOR, transport).flush()
    assert ledger.get("first")["state"] == "sending"
    assert ledger.get("second")["state"] == "pending"
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE outbound_ledger SET lease_until=1 WHERE idempotency_key='first'")
    resumed = OutboundLedger(path)
    engine = ReplyEngine(resumed, RuleSet(), ACTOR, transport)
    assert engine.flush()["attempted"] == 1
    assert engine.flush()["attempted"] == 0
    assert resumed.get("first")["state"] == "unknown"
    assert resumed.get("second")["state"] == "sent"
    assert [c.args[0].idempotency_key for c in transport.send.call_args_list] == ["first", "second"]


def test_failed_receipt_commit_keeps_initial_claim_and_no_invented_proof(tmp_path, adapter):
    path = tmp_path / "q"
    ledger = OutboundLedger(path)
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TRIGGER fail_result BEFORE UPDATE ON outbound_attempts
                    WHEN NEW.finished_at IS NOT NULL BEGIN SELECT RAISE(ABORT, 'full'); END""")
    adapter.side_effect = [Response({"status": "ok", "state": "sent"})]
    observed = submit(ledger)
    assert observed["status"] == "unknown" and observed["receipt"]["reason"] == "persistence_failed"
    assert ledger.get("op")["state"] == "sending"
    assert submit(ledger)["status"] == "pending" and adapter.call_count == 1
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER fail_result")
        db.execute("UPDATE outbound_ledger SET lease_until=1")
    restarted = OutboundLedger(path)
    assert submit(restarted)["status"] == "unknown"
    history = restarted.attempt_history(observed["operation_id"])
    assert len(history) == 1 and history[0]["finished_at"] is not None
    assert history[0]["receipt"]["reason"] == "lease_expired"
    assert adapter.call_count == 1


def test_legacy_migration_recovers_expired_only_without_fabricating_history(tmp_path):
    path = tmp_path / "old"
    now = time.time()
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE outbound_ledger(
            idempotency_key TEXT PRIMARY KEY, target TEXT NOT NULL, body TEXT NOT NULL,
            source_msg_id INTEGER, reply_to TEXT, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT, metadata TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
        )""")
        db.executemany(
            "INSERT INTO outbound_ledger VALUES (?, 'filehelper', 'legacy', NULL, NULL, ?, ?, ?, ?, ?, ?)",
            [
                ("stale", "sending", 0, None, None, now - 900, now - 600),
                ("active", "sending", 0, None, None, now - 600, now),
                ("old-sent", "sent", 1, None, None, now - 300, now - 300),
                (
                    "hold",
                    "awaiting_approval",
                    1,
                    "bridge_approval_required:abc",
                    '{"bridge_approval_required":true}',
                    now,
                    now,
                ),
            ],
        )
    ledger = OutboundLedger(path)
    migrated = ledger.get("stale")
    assert migrated["state"] == "unknown" and migrated["attempts"] == 1
    assert ledger.get("active")["state"] == "sending"
    assert ledger.get("old-sent")["body"] == "legacy"
    assert not ledger.reconcile("old-sent", confirm=True)["state_confirmed_from_local_proof"]
    assert ledger.get("hold")["bridge_approval_id"] == "abc"
    assert ledger.claim_deliverable() == []
    reopened = OutboundLedger(path)
    assert reopened.get("stale") == migrated
    assert not reopened.attempt_history(migrated["operation_id"])


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("sent", "sent"),
        ("submitted", "submitted"),
        ("unknown", "unknown"),
        ("staged", "staged"),
        ("", "unknown"),
        ("unexpected", "unknown"),
        ("timeout", "unknown"),
    ],
)
def test_linked_bridge_decision_cannot_be_repeated(tmp_path, adapter, monkeypatch, state, expected):
    from chatvault_mcp.bridge_client import BridgeClientError
    from chatvault_mcp.send import SendAdapterConfig, resolve_approval

    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "a1"}, 202)]
    hold = submit(ledger, config=profile(tmp_path))
    remote = Mock()
    if state == "timeout":
        remote.side_effect = BridgeClientError("timeout")
    else:
        remote.return_value = {"status": "ok", "state": state, "approval": {"id": "a1", "target": PEER}}
    monkeypatch.setattr("chatvault_mcp.bridge_client.resolve_bridge_approval", remote)
    config = SendAdapterConfig(api_url=URL, timeout=2.5)
    with pytest.raises(ValueError, match="another account"):
        resolve_approval(config, "a1", approve=True, ledger=ledger, account_id="wxid_test_other")
    remote.assert_not_called()
    result = resolve_approval(config, "a1", approve=True, ledger=ledger, account_id=ACTOR)
    assert result["ledger_reconciled"]["state"] == expected
    assert ledger.get("op")["state"] == expected and ledger.get("op")["attempts"] == 2
    assert ledger.get("op")["operation_id"] == hold["operation_id"]
    attempts = ledger.attempt_history(hold["operation_id"])
    assert [r["receipt"]["state"] for r in attempts] == [expected, "awaiting_approval"]
    for decision in (True, False):
        with pytest.raises(ValueError, match="already been attempted"):
            resolve_approval(config, "a1", approve=decision, ledger=ledger, account_id=ACTOR)
    assert remote.call_count == 1 and adapter.call_count == 1
    assert remote.call_args.kwargs["timeout"] == config.timeout


def test_bridge_mismatched_echo_never_counts_as_success(tmp_path, adapter, monkeypatch):
    from chatvault_mcp.send import SendAdapterConfig, resolve_approval

    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "a1"}, 202)]
    submit(ledger)
    remote = Mock(return_value={"status": "ok", "state": "sent", "server_id": 77, "approval": {"id": "other"}})
    monkeypatch.setattr("chatvault_mcp.bridge_client.resolve_bridge_approval", remote)
    result = resolve_approval(SendAdapterConfig(api_url=URL), "a1", approve=True, ledger=ledger)
    assert result["status"] == "partial"
    assert ledger.get("op")["state"] == "unknown"
    assert "server_id" not in json.loads(ledger.get("op")["receipt"])


def test_explicitly_held_states_consume_quota_and_dedupe(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "ok", "state": "submitted"}), TimeoutError()]
    submit(ledger)
    submit(ledger, key="two", text="unconfirmed")
    assert ledger.quota_usage()["minute"] == 2
    count = SendSafetyPolicy.unrestricted(max_per_minute=2)
    assert ledger.claim_for_send_guarded(OutboundRequest("three", PEER, "other"), count)[0] == "rate_limited"
    dedupe = SendSafetyPolicy.unrestricted(dedupe_window_seconds=90)
    for body in ("receipt body", "unconfirmed"):
        status, info = ledger.claim_for_send_guarded(OutboundRequest("other", PEER, body), dedupe)
        assert status == "content_blocked" and info["code"] == "duplicate_body"
    assert adapter.call_count == 2


def test_pause_after_claim_and_before_dispatch_blocks_transport(tmp_path):
    ledger = OutboundLedger(tmp_path / "q")
    req = OutboundRequest("k", PEER, "text", account_id=ACTOR)
    _, claim = ledger.claim_for_send_guarded(req, POLICY)
    ledger.set_paused(True)
    transport = Mock()
    row, _ = dispatch(ledger, claim, req, transport)
    assert row["state"] == "failed" and json.loads(row["receipt"])["phase"] == "before_dispatch"
    assert ledger.queue_state()["consecutive_failures"] == 0
    transport.send.assert_not_called()


def test_account_mismatch_cannot_review_or_approve_a_queued_request(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    cfg = profile(tmp_path)
    req = OutboundRequest("k", PEER, "text", account_id=ACTOR)
    policy = SendSafetyPolicy(approval_mode="all")
    assert ledger.claim_for_send_guarded(req, policy, bypass_approval=True)[0] == "awaiting_approval"
    for actor in ("", "wxid_test_other"):
        assert ledger.list_approvals(account_id=actor) == []
        assert ledger.approve("k", account_id=actor)["status"] == "not_found"
        assert ledger.reject("k", account_id=actor)["status"] == "not_found"
        with pytest.raises(ValueError, match="not found"):
            approve_and_send("k", config=replace(cfg, wxid=actor), ledger=ledger)
    assert ledger.approve("k", account_id=ACTOR)["updated"]
    assert not ledger.claim_deliverable()
    assert len(ledger.claim_deliverable(account_id=ACTOR)) == 1
    adapter.assert_not_called()


@pytest.mark.parametrize("echo", [
    {"approval": {"text": "other"}},
    {"approval": {"id": "other"}},
    {"draft_only": False},
    {"approval": {"draft_only": False}},
])
def test_contradictory_draft_receipt_never_becomes_an_approval(tmp_path, adapter, echo):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "hold", **echo}, 202)]
    assert submit(ledger, draft_only=True)["status"] == "unknown"
    assert submit(ledger, draft_only=True)["deduplicated"]
    assert not ledger.list_approvals()
    adapter.assert_called_once()


def test_bridge_approval_rechecks_mode_without_consuming_hold(tmp_path, adapter, bridge_status, monkeypatch):
    from chatvault_mcp.send import SendAdapterConfig, resolve_approval

    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "hold"}, 202)]
    assert submit(ledger)["status"] == "awaiting_approval"
    decision = Mock(return_value={"status": "ok", "state": "rejected"})
    monkeypatch.setattr("chatvault_mcp.bridge_client.resolve_bridge_approval", decision)
    for configured, reported in (("stage", "send"), ("send", "stage"), ("send", "unknown")):
        bridge_status["send_mode"] = reported
        config = SendAdapterConfig(api_url=URL, outbound_mode=configured)
        with pytest.raises(ValueError, match="capability"):
            resolve_approval(config, "hold", approve=True, ledger=ledger)
        assert ledger.get("op")["state"] == "awaiting_approval" and ledger.get("op")["attempts"] == 1
    decision.assert_not_called()
    assert resolve_approval(config, "hold", approve=False, ledger=ledger)["bridge"]["state"] == "rejected"
    decision.assert_called_once()


def test_approval_changes_of_endpoint_or_account_are_blocked_before_dispatch(tmp_path, adapter, monkeypatch):
    from chatvault_mcp.send import SendAdapterConfig, resolve_approval

    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "hold"}, 202)]
    submit(ledger)
    remote = Mock()
    monkeypatch.setattr("chatvault_mcp.bridge_client.resolve_bridge_approval", remote)
    with pytest.raises(ValueError, match="another endpoint"):
        resolve_approval(SendAdapterConfig(api_url=URL + "/other"), "hold", approve=True, ledger=ledger)
    with pytest.raises(ValueError, match="another account"):
        resolve_approval(SendAdapterConfig(api_url=URL), "hold", approve=True, ledger=ledger, account_id=ACTOR)
    assert ledger.counts()["unbound"] == 1
    assert ledger.get("op")["state"] == "awaiting_approval"
    remote.assert_not_called()


def test_late_bridge_receipt_keeps_evidence_but_does_not_clear_quarantine(tmp_path, adapter, monkeypatch):
    from chatvault_mcp.send import SendAdapterConfig, resolve_approval

    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "hold"}, 202)]
    submit(ledger)

    def delayed(*args, **kwargs):
        with contextlib.closing(sqlite3.connect(ledger.db_path)) as db, db:
            db.execute("UPDATE outbound_ledger SET lease_until=1")
        ledger.recover_expired()
        return {"status": "ok", "state": "sent", "server_id": "733", "approval": {"body": "receipt body"}}

    monkeypatch.setattr("chatvault_mcp.bridge_client.resolve_bridge_approval", delayed)
    res = resolve_approval(SendAdapterConfig(api_url=URL), "hold", approve=True, ledger=ledger)
    assert res["status"] == "unknown"
    assert "receipt body" not in json.dumps(res)
    rec = ledger.get("op")
    receipt = json.loads(rec["receipt"])
    assert receipt["reason"] == "lease_expired" and receipt["late"]["state"] == "sent"
    assert receipt["late"]["server_id"] == "733"
    assert rec["attempts"] == 2 and not ledger.claim_deliverable()
    assert ledger.attempt_history(rec["operation_id"])[0]["receipt"] == receipt


def test_uncertain_draft_and_noisy_helper_do_not_reopen(tmp_path, adapter, monkeypatch):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "ok", "state": "sent", "draft_only": True})]
    assert submit(ledger, draft_only=True)["status"] == "unknown"
    assert submit(ledger, draft_only=True)["deduplicated"]
    assert adapter.call_count == 1
    command = Mock(return_value=subprocess.CompletedProcess([], 1, "", "sensitive example"))
    monkeypatch.setattr(subprocess, "run", command)
    result = CommandTransport(["fixture"]).send(OutboundRequest("k", PEER, "test"))
    assert result.state == DeliveryState.UNKNOWN and "sensitive" not in result.detail


@pytest.mark.parametrize(
    "payload",
    [
        {"state": "unwired", "delivery": "sent"},
        {"state": "unwired", "phase": "after_dispatch"},
        {"state": "unwired", "code": "result_unknown"},
        {"state": "unwired", "server_id": "721"},
        {"state": "failed", "approval_id": "hold"},
        {"state": "failed", "delivery": "accepted"},
        {"state": "sent", "body": "different body"},
        {"state": "sent", "body": "test", "text": "different body"},
        {"state": "failed", "reason": "timeout"},
        {"state": "failed", "delivery": "unknown"},
        {"state": "failed", "phase": " AFTER_DISPATCH "},
        {"state": "sent", "idempotency_key": "unrelated"},
        {"state": "sent", "target": "another"},
        {"state": "awaiting_approval", "delivery": "sent"},
    ],
)
def test_command_contradictions_never_reenter_flush(tmp_path, monkeypatch, payload):
    command = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(payload), ""))
    monkeypatch.setattr(subprocess, "run", command)
    ledger = OutboundLedger(tmp_path / "q")
    req = OutboundRequest("key", PEER, "test", account_id=ACTOR)
    ledger.enqueue(req)
    engine = ReplyEngine(ledger, RuleSet([]), ACTOR, CommandTransport(["fixture"]))
    assert engine.flush().get("unknown") == 1
    assert not engine.flush()["attempted"]
    assert ledger.claim_for_send(req)[0] == "unknown"
    command.assert_called_once()


@pytest.mark.parametrize("state", ["unwired", "failed", "awaiting_approval", "submitted", "staged", "sent"])
def test_command_preserves_unambiguous_legacy_contract(monkeypatch, state):
    command = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps({"state": state}), ""))
    monkeypatch.setattr(subprocess, "run", command)
    result = CommandTransport(["fixture"]).send(OutboundRequest("key", PEER, "test"))
    assert result.state.value == state


def test_mcp_does_not_return_free_form_error_details(tmp_path):
    cfg = profile(tmp_path)
    ledger = OutboundLedger(tmp_path / "q")
    ledger.enqueue(OutboundRequest("key", PEER, "private fixture", account_id=ACTOR))
    ledger.mark_failed("key", "helper echoed private fixture")
    server = create_mcp_server(config=cfg, reader=history(cfg, []), outbound_ledger=ledger)
    for name in ("wechat_core_operation_get", "wechat_core_reconcile"):
        view = server.call_tool_sync(name, {"idempotency_key": "key"})
        assert view["status"] == "failed" and view["last_error"]
        assert "private fixture" not in json.dumps(view)


def test_helper_diagnostics_do_not_reach_circuit_breaker_or_ledger(tmp_path, monkeypatch):
    payload = json.dumps({"state": "failed", "detail": "free-form helper output"})
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, payload, "")))
    ledger = OutboundLedger(tmp_path / "q")
    req = OutboundRequest("key", PEER, "body", account_id=ACTOR)
    ledger.enqueue(req)
    policy = SendSafetyPolicy.unrestricted(circuit_breaker_threshold=1)
    engine = ReplyEngine(ledger, RuleSet([]), ACTOR, CommandTransport(["fixture"]), policy=policy)
    assert engine.flush()["failed"] == 1 and ledger.is_paused()
    assert "free-form" not in json.dumps([ledger.get("key"), ledger.queue_state()])


def test_temporary_duplicate_window_defers_a_distinct_new_queue_item(tmp_path, monkeypatch):
    ledger = OutboundLedger(tmp_path / "q")
    transport = Mock()
    transport.send.return_value = SendResult(DeliveryState.SENT)
    policy = SendSafetyPolicy.unrestricted(dedupe_window_seconds=30)
    engine = ReplyEngine(ledger, RuleSet(), ACTOR, transport, policy=policy)
    ledger.enqueue(OutboundRequest("first", PEER, "same", account_id=ACTOR))
    assert engine.flush()["sent"] == 1
    ledger.enqueue(OutboundRequest("next", PEER, "same", account_id=ACTOR))
    deferred = engine.flush()
    assert deferred["deferred"] == 1 and deferred["failed"] == 0
    assert ledger.get("next")["state"] == "pending"
    later = time.time() + 60
    monkeypatch.setattr(time, "time", lambda: later)
    assert engine.flush()["sent"] == 1
    assert transport.send.call_count == 2


def test_migration_requires_explicit_binding_then_new_approval(tmp_path, adapter, monkeypatch):
    cfg = profile(tmp_path)
    path = cfg.runtime_dir / "outbound.sqlite"
    ledger = OutboundLedger(path)
    ledger.enqueue(OutboundRequest("legacy", PEER, "sensitive body", metadata={"approved": True}))
    runner = CliRunner()
    monkeypatch.setattr("chatvault_mcp.cli._load_cli_config_strict", lambda *_a, **_kw: (cfg, None))
    shown = runner.invoke(main, ["send-queue", "list", "--unbound", "--json"])
    assert json.loads(shown.output)["unbound"][0]["idempotency_key"] == "legacy"
    assert "sensitive body" not in shown.output
    for actor, target in ((ACTOR, "wrong"), ("wrong", PEER)):
        bad = runner.invoke(main, ["send-queue", "bind", "legacy", "--account", actor, "--target", target])
        assert bad.exit_code == 1
    bound = runner.invoke(main, ["send-queue", "bind", "legacy", "--account", ACTOR, "--target", PEER])
    assert json.loads(bound.output)["status"] == "awaiting_approval"
    assert "sensitive body" not in bound.output and ledger.counts()["unbound"] == 0
    assert not ledger.deliverable(account_id=ACTOR)
    assert "approved" not in json.loads(ledger.get("legacy")["metadata"])
    assert not ledger.approve("legacy", account_id="wrong")["updated"]
    assert ledger.approve("legacy", account_id=ACTOR)["updated"]
    assert len(ledger.deliverable(account_id=ACTOR)) == 1
    with pytest.raises(ValueError):
        ledger.bind_unbound("legacy", account_id="wrong", target=PEER)
    adapter.assert_not_called()


def test_bridge_holds_and_uncertain_attempts_are_never_rebound(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "a"}, 202), TimeoutError()]
    submit(ledger, key="hold")
    submit(ledger, key="uncertain")
    for key in ("hold", "uncertain"):
        with pytest.raises(ValueError):
            ledger.bind_unbound(key, target=PEER, account_id=ACTOR)
    assert ledger.get("hold")["state"] == "awaiting_approval"
    assert ledger.get("uncertain")["state"] == "unknown"


def test_expiry_counts_once_and_respects_recorded_breaker_threshold(tmp_path):
    path = tmp_path / "q"
    ledger = OutboundLedger(path)
    req = OutboundRequest("k", PEER, "fixture")
    policy = SendSafetyPolicy.unrestricted(circuit_breaker_threshold=1)
    assert ledger.claim_for_send_guarded(req, policy)[0] == "claimed"
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE outbound_ledger SET lease_until=0")
    assert ledger.claim_for_send_guarded(replace(req, idempotency_key="another"), policy)[0] == "paused"
    assert ledger.is_paused()
    assert ledger.queue_state()["consecutive_failures"] == 1
    assert OutboundLedger(path).queue_state()["consecutive_failures"] == 1
    assert ledger.get("k")["state"] == "unknown" and ledger.get("another") is None


def test_doctor_inspects_held_operations_without_claiming(tmp_path, adapter):
    from chatvault_mcp.doctor import _read_existing_outbound_state

    ledger = OutboundLedger(tmp_path / "q")
    ledger.enqueue(OutboundRequest("todo", PEER, "fixture"))
    adapter.side_effect = [TimeoutError(), Response({"status": "submitted"})]
    submit(ledger)
    submit(ledger, key="second")
    before = ledger.get("op")
    status = _read_existing_outbound_state(ledger.db_path)
    assert status["submitted"] == status["unknown"] == status["unbound"] == 1
    assert not status["unreadable"] and "receipt body" not in str(status)
    assert ledger.get("op") == before and adapter.call_count == 2


def test_legacy_mark_cannot_override_a_consumed_claim(tmp_path):
    ledger = OutboundLedger(tmp_path / "q")
    req = OutboundRequest("k", PEER, "body")
    _, claim = ledger.claim_for_send(req)
    assert ledger.begin_dispatch(claim, req)
    ledger.mark_failed("k", "a different worker")
    assert ledger.claim_for_send(req)[0] == "in_flight"
    ledger.record_result("k", SendResult(DeliveryState.SUBMITTED), attempt_id=claim["attempt_id"])
    assert ledger.get("k")["state"] == "submitted"


def test_activity_window_covers_long_custom_policies_and_old_rows_without_hash(tmp_path):
    ledger = OutboundLedger(tmp_path / "q")
    old = time.time() - 172800
    with contextlib.closing(sqlite3.connect(ledger.db_path)) as db, db:
        db.execute(
            """INSERT INTO outbound_ledger
               (idempotency_key, target, body, state, created_at, updated_at, operation_id)
               VALUES ('legacy', ?, 'Hello', 'sent', ?, ?, 'op-legacy')""",
            (PEER, old, old),
        )
    assert ledger.quota_usage()["day"] == 0
    same = OutboundRequest("new", PEER, "hello")
    for settings, expected in (
        ({"dedupe_window_seconds": 200000}, "duplicate_body"),
        ({"min_global_interval_seconds": 200000}, "min_global_interval"),
        ({"min_target_interval_seconds": 200000}, "min_target_interval"),
    ):
        _, detail = ledger.claim_for_send_guarded(same, SendSafetyPolicy.unrestricted(**settings))
        assert detail["code"] == expected
    assert ledger.claim_for_send_guarded(same, POLICY)[0] == "claimed"


def test_quota_query_includes_previous_day_inside_sliding_window(tmp_path):
    ledger = OutboundLedger(tmp_path / "q")
    now = time.time()
    tm = time.struct_time((2026, 1, 4, 0, 0, 10, 6, 4, -1))
    req = OutboundRequest("old", PEER, "previous day")
    ledger.enqueue(req)
    ledger.mark_sent("old", now=now - 30)
    usage = ledger.quota_usage(now=now, local_tm=tm)
    assert usage["minute"] == usage["hour"] == 1 and usage["day"] == 0
    status, info = ledger.claim_for_send_guarded(
        replace(req, idempotency_key="new"), SendSafetyPolicy.unrestricted(max_per_minute=1), now=now, local_tm=tm
    )
    assert status == "rate_limited" and info["code"] == "max_per_minute"


@pytest.mark.parametrize("unexpected", [{"target": "wrong"}, {"idempotency_key": "other"}])
def test_mismatched_adapter_echo_is_quarantined(tmp_path, adapter, unexpected):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "ok", "state": "sent", **unexpected})]
    assert submit(ledger)["status"] == "unknown"
    assert submit(ledger)["deduplicated"]
    adapter.assert_called_once()


def test_explicit_rejection_is_terminal(tmp_path, adapter):
    from chatvault_mcp.send import SendApprovalRequiredError

    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "ok", "state": "rejected"})]
    assert submit(ledger)["status"] == "rejected"
    with pytest.raises(SendApprovalRequiredError):
        submit(ledger)
    adapter.assert_called_once()


def test_blank_key_never_becomes_a_fresh_operation(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    with pytest.raises(ValueError, match="blank"):
        submit(ledger, key=" ")
    assert not ledger.counts()["sending"]
    adapter.assert_not_called()


def test_response_combinations_never_invent_success_or_retry_ambiguous_effects():
    """Enumerate contradictory envelopes, independently checking safety implications."""
    from itertools import product

    matrix = product(
        (
            None,
            "sent",
            "submitted",
            "unknown",
            "failed",
            "staged",
            "rejected",
            "pending",
            "future",
            "awaiting_approval",
        ),
        (None, "ok", "unknown", "failed", "error", "submitted", "approval_required"),
        (None, 0, 1, False),
        (None, "unknown", "sent", "failure"),
        (None, "before_dispatch", "after_dispatch"),
        (200, 202, 400, 500),
        (True, False),
    )
    for state, status, rc, delivery, phase, http_status, draft in matrix:
        attrs = dict(state=state, status=status, retcode=rc, delivery=delivery, phase=phase)
        data = {k: v for k, v in attrs.items() if v is not None}
        actual = classify_http(data, http_status, draft=draft).state
        if actual == DeliveryState.SENT:
            assert not draft and status == "ok" and http_status == 200, data
            assert state in (None, "sent") and delivery in (None, "sent"), data
            assert phase != "before_dispatch" and (rc is None or type(rc) is int and rc == 0), data
        if actual == DeliveryState.FAILED:
            assert http_status == 200, data
            assert phase != "after_dispatch" and delivery not in ("sent", "unknown"), data
            assert state not in ("unknown", "submitted", "sent", "future") and status != "unknown", data
        assert actual != DeliveryState.AWAITING_APPROVAL, "No approval ID in this matrix"


@pytest.mark.parametrize(("decision", "state"), [("a", "submitted"), ("r", "rejected")])
@pytest.mark.usefixtures("bridge_status")
def test_manual_bridge_review_without_local_ledger(tmp_path, monkeypatch, decision, state):
    cfg = profile(tmp_path)
    monkeypatch.setattr("chatvault_mcp.cli._load_cli_config_strict", lambda *_a, **_kw: (cfg, None))
    pending = [{"id": "remote", "target": PEER, "body": "private fixture body"}]
    monkeypatch.setattr("chatvault_mcp.bridge_client.list_bridge_approvals", Mock(return_value=pending))
    monkeypatch.setattr("chatvault_mcp.bridge_client.list_ilink_senders", Mock(return_value=[]))
    resolve = Mock(return_value={"status": "ok", "state": state})
    monkeypatch.setattr("chatvault_mcp.bridge_client.resolve_bridge_approval", resolve)
    runner = CliRunner()
    run = runner.invoke(main, ["send-queue", "review", "--api-url", URL, "--no-body"], input=decision + "\n\n")
    assert run.exit_code == 0, run.output
    assert "private fixture body" not in run.output and state in run.output
    assert resolve.call_count == 1 and resolve.call_args.kwargs["approve"] is (decision == "a")
    assert not (cfg.runtime_dir / "outbound.sqlite").exists()


@pytest.mark.parametrize(
    ("payload", "code", "approve", "expected"),
    [
        ({"state": "sent", "approval_id": "a1", "http_status": 200}, 202, True, "submitted"),
        ({"state": "sent", "target": "other"}, 200, True, "unknown"),
        ({"state": "sent", "text": "other"}, 200, True, "unknown"),
        ({"state": "sent", "approval": {"body": "receipt body", "text": "other"}}, 200, True, "unknown"),
        (b'{"state":"unknown","state":"sent"}', 200, True, "unknown"),
        (b'{"state":"sent","detail":"\xff"}', 200, True, "unknown"),
        ({"state": "rejected"}, 202, False, "unknown"),
        ({"state": "rejected", "delivery": "sent"}, 200, False, "unknown"),
    ],
)
def test_bridge_decision_checks_http_envelope_before_saving(
    tmp_path, adapter, monkeypatch, payload, code, approve, expected
):
    from chatvault_mcp.send import SendAdapterConfig, resolve_approval

    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [Response({"status": "approval_required", "approval_id": "a1"}, 202)]
    submit(ledger)
    client = Mock()
    client.open.return_value = Response(payload, code)
    monkeypatch.setattr("chatvault_mcp.bridge_client._build_safe_opener", lambda: client)
    config = SendAdapterConfig(api_url=URL)
    result = resolve_approval(config, "a1", approve=approve, ledger=ledger)
    assert result["ledger_reconciled"]["state"] == expected
    assert ledger.get("op")["state"] == expected
    with pytest.raises(ValueError, match="already been attempted"):
        resolve_approval(config, "a1", approve=approve, ledger=ledger)
    client.open.assert_called_once()


def test_unconfirmed_helper_io_failure_is_not_retryable(tmp_path, monkeypatch):
    command = Mock(side_effect=OSError("private helper diagnostics"))
    monkeypatch.setattr(subprocess, "run", command)
    ledger = OutboundLedger(tmp_path / "q")
    req = OutboundRequest("key", PEER, "test", account_id=ACTOR)
    ledger.enqueue(req)
    engine = ReplyEngine(ledger, RuleSet([]), ACTOR, CommandTransport(["fixture"]))
    assert engine.flush().get("unknown") == 1
    assert ledger.claim_for_send(req)[0] == "unknown"
    assert "private" not in ledger.get("key")["last_error"]
    command.assert_called_once()


def test_routing_label_is_pinned_across_retry_and_cannot_be_overridden(tmp_path, adapter):
    ledger = OutboundLedger(tmp_path / "q")
    adapter.side_effect = [ConnectionRefusedError(), Response({"status": "ok"})]
    submit(ledger, display_name="First", approval_metadata={"display_name": "Other"})
    assert json.loads(adapter.call_args.args[0].data)["display_name"] == "First"
    with pytest.raises(IdempotencyConflictError):
        submit(ledger, display_name="Changed")
    assert adapter.call_count == 1
    assert submit(ledger, display_name="First")["status"] == "ok"


@pytest.mark.parametrize("url", ["http://example.org/send", "https://example.org/send?key=test"])
def test_invalid_endpoint_fails_before_claim(tmp_path, adapter, url):
    path = tmp_path / "q"
    with pytest.raises(ValueError):
        send_text("filehelper", "hello", "key", ledger_path=path, api_url=url)
    adapter.assert_not_called()
    assert not path.exists()


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_timeout_fails_before_dispatch(adapter, timeout):
    with pytest.raises(ValueError, match="timeout"):
        HttpSendTransport(URL, timeout=timeout)
    with pytest.raises(ValueError, match="timeout"):
        CommandTransport(["fixture"], timeout=timeout)
    adapter.assert_not_called()


@pytest.mark.parametrize("target, body", [("peer\nother", "hello"), (PEER, " \n"), (PEER, "invalid\x00body")])
def test_invalid_text_never_claimed(tmp_path, adapter, target, body):
    path = tmp_path / "q"
    with pytest.raises(ValueError):
        send_text(target, body, "key", ledger_path=path, api_url=URL, policy=POLICY)
    adapter.assert_not_called()
    assert not path.exists()

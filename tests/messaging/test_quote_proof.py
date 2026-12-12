# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Observed quote parent and authored text are independent of the adapter acknowledgement."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from xml.etree import ElementTree as ET

import pytest

from tests.test_operation_receipts import ACTOR, PEER, history, profile
from wechat_mcp.db.shards import md5_table
from wechat_mcp.mcp.server import create_mcp_server
from wechat_mcp.reply import DeliveryState, OutboundLedger, OutboundRequest, SendResult
from wechat_mcp.reply.reconcile import check_history


def example(tmp_path, change="", *, group=False):
    cfg = profile(tmp_path)
    now = int(time.time())
    ledger = OutboundLedger(tmp_path / "receipts.sqlite")
    target = "fixture-group@chatroom" if group else PEER
    req = OutboundRequest(
        "exact", target, "response & details", source_msg_id=2, source_server_id="502", reply_to="502", account_id=ACTOR
    )
    status, claim = ledger.claim_for_send(req)
    assert status == "claimed" and ledger.begin_dispatch(claim, req)
    ledger.record_result(
        "exact",
        SendResult(DeliveryState.UNKNOWN, reason="lost_ack", server_id=None if change == "missing_receipt" else "900"),
        attempt_id=claim["attempt_id"],
    )
    root = ET.Element("msg")
    app = ET.SubElement(root, "appmsg")
    ET.SubElement(app, "type").text = "57"
    ET.SubElement(app, "title").text = req.body if change != "body" else "different"
    refer = ET.SubElement(app, "refermsg")
    fields = {"svrid": "502", "fromusr": PEER, "type": "1", "content": "selected text", "createtime": str(now - 5)}
    if group:
        fields["fromusr"] = target
        if change != "missing_member":
            fields["chatusr"] = "other" if change == "wrong_member" else PEER
    if change in fields:
        fields[change] = {
            "svrid": "501",
            "fromusr": "someone_else",
            "type": "3",
            "content": "other",
            "createtime": str(now - 7),
        }[change]
    for tag, value in fields.items():
        ET.SubElement(refer, tag).text = value
    if change == "two_ids":
        ET.SubElement(refer, "svrid").text = "501"
    if change == "two_parents":
        ET.SubElement(app, "refermsg")
    if change == "two_titles":
        ET.SubElement(app, "title").text = "different"
    payload = ET.tostring(root, encoding="unicode")
    if change == "malformed":
        payload = payload[:-5]
    if change == "declaration":
        payload = "<!DOCTYPE msg>" + payload
    if change == "plain":
        payload = req.body
    rows = [
        (501, 2, now - 5, "selected text"),
        (503 if change == "missing_source" else 502, 2, now - 5, "selected text"),
        (900, 2 if change == "sender" else 1, now + 900 if change == "window" else now, payload),
    ]
    if change == "duplicate":
        rows.append(rows[1])
    reader = history(cfg, rows)
    with closing(sqlite3.connect(cfg.db_dir / "message/message_0.db")) as db, db:
        if change != "plain":
            db.execute(f'UPDATE "{md5_table(PEER)}" SET local_type=? WHERE server_id=900', ((57 << 32) | 49,))
        if change == "local_id":
            db.execute(f'UPDATE "{md5_table(PEER)}" SET local_id=88 WHERE server_id=502')
        if group:
            db.execute(f'ALTER TABLE "{md5_table(PEER)}" RENAME TO "{md5_table(target)}"')
            db.execute(
                f'UPDATE "{md5_table(target)}" SET message_content=? || message_content WHERE server_id=502',
                (PEER + ":\n",),
            )
            db.execute(
                f'UPDATE "{md5_table(target)}" SET message_content=? || message_content WHERE server_id=900',
                (ACTOR + ":\n",),
            )
    return cfg, ledger, reader


@pytest.mark.parametrize("change", ["", "wrong_member", "missing_member", "fromusr", "svrid"])
def test_group_quote_requires_group_and_member_identity(tmp_path, change):
    _, ledger, reader = example(tmp_path, change, group=True)
    with reader:
        observation = check_history(ledger, ledger.get("exact"), reader, ACTOR)
        assert observation == ("reference_mismatch" if change else "matched_quote_reference")


def test_exact_parent_can_be_corroborated_without_an_adapter_call(tmp_path):
    cfg, ledger, reader = example(tmp_path)
    with reader:
        server = create_mcp_server(config=cfg, reader=reader, outbound_ledger=ledger)
        args = {"idempotency_key": "exact", "confirm": True}
        result = server.call_tool_sync("wechat_core_reconcile", args)
        assert result["reconciliation"]["observation"] == "matched_quote_reference"
        assert result["state_confirmed_from_local_proof"] and result["delivery"] == "unknown"
        assert result["receipt"]["state"] == "unknown" and result["attempts"] == 1
        assert "selected text" not in json.dumps(result) and "response & details" not in json.dumps(result)
        assert (
            server.call_tool_sync("wechat_core_reconcile", args)["reconciliation"]["observation"] == "already_confirmed"
        )
        assert ledger.get("exact")["proof_server_id"] == "900"


@pytest.mark.parametrize(
    "change",
    [
        "svrid",
        "type",
        "fromusr",
        "content",
        "createtime",
        "sender",
        "body",
        "plain",
        "window",
        "missing_receipt",
        "missing_source",
        "duplicate",
        "local_id",
        "two_ids",
        "two_parents",
        "two_titles",
        "malformed",
        "declaration",
    ],
)
def test_insufficient_quote_proof_stays_unknown(tmp_path, change):
    _, ledger, reader = example(tmp_path, change)
    with reader:
        result = check_history(ledger, ledger.get("exact"), reader, ACTOR)
        assert result in ("quote_proof_unavailable", "reference_mismatch", "not_observed")
        current = ledger.get("exact")
        assert current["state"] == "unknown" and not current["confirmed_at"] and current["attempts"] == 1
        assert not ledger.deliverable()


@pytest.mark.parametrize(
    "group,prefix,expected",
    [
        (True, ACTOR + ":\n", True),
        (True, ACTOR + ":\r\n", True),
        (True, "", True),
        (True, PEER + ":\n", False),
        (False, ACTOR + ":\n", False),
        (True, ACTOR + ":\n" + ACTOR + ":\n", False),
    ],
)
def test_plain_text_proof_strips_only_one_matching_group_actor(tmp_path, group, prefix, expected):
    target = "fixture-group@chatroom" if group else PEER
    cfg = profile(tmp_path)
    ledger = OutboundLedger(tmp_path / "plain.sqlite")
    req = OutboundRequest("plain", target, "confirmed body", account_id=ACTOR)
    _, claim = ledger.claim_for_send(req)
    assert ledger.begin_dispatch(claim, req)
    ledger.record_result("plain", SendResult(DeliveryState.SUBMITTED, server_id="902"), attempt_id=claim["attempt_id"])
    with history(cfg, [(902, 1, int(time.time()), prefix + req.body)]) as reader:
        if group:
            with closing(sqlite3.connect(cfg.db_dir / "message/message_0.db")) as db, db:
                db.execute(f'ALTER TABLE "{md5_table(PEER)}" RENAME TO "{md5_table(target)}"')
        result = check_history(ledger, ledger.get("plain"), reader, ACTOR)
        assert result == ("matched_server_id" if expected else "reference_mismatch")


def test_quote_proof_rejects_cross_revision_evidence(tmp_path, monkeypatch):
    cfg, ledger, reader = example(tmp_path)
    with reader:
        lookup = reader.get_message_by_server_id

        def read_then_replace(session, server_id):
            result = lookup(session, server_id)
            if str(server_id) == "900":
                with closing(sqlite3.connect(cfg.db_dir / "message/message_0.db")) as db, db:
                    db.execute(f'DELETE FROM "{md5_table(PEER)}" WHERE server_id=900')
            return result

        monkeypatch.setattr(reader, "get_message_by_server_id", read_then_replace)
        assert check_history(ledger, ledger.get("exact"), reader, ACTOR) == "quote_proof_unavailable"
        assert not ledger.get("exact")["confirmed_at"]


def test_media_parent_never_passes_text_quote_proof(tmp_path):
    cfg, ledger, reader = example(tmp_path)
    with reader:
        with closing(sqlite3.connect(cfg.db_dir / "message/message_0.db")) as db, db:
            db.execute(f'UPDATE "{md5_table(PEER)}" SET local_type=3 WHERE server_id=502')
        assert check_history(ledger, ledger.get("exact"), reader, ACTOR) == "quote_proof_unavailable"
        assert ledger.get("exact")["state"] == "unknown"

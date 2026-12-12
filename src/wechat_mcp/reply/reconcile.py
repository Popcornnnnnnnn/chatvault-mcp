# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Conservative local corroboration. No adapter call or message body in the response."""

from __future__ import annotations

import json
from typing import Any, Mapping, TYPE_CHECKING

from wechat_mcp.reply.ledger import OutboundLedger
from wechat_mcp.reply.receipts import account_scope, parse_receipt, server_id

if TYPE_CHECKING:
    from wechat_mcp.db.reader import HistoryReader


def check_history(
    ledger: OutboundLedger,
    record: dict[str, Any],
    reader: HistoryReader,
    actor: str,
) -> str:
    if record.get("confirmed_at"):
        return "already_confirmed"
    if not actor or record.get("account_scope") != account_scope(actor):
        return "unbound_account"
    if record["state"] not in ("submitted", "unknown", "sent") or not record.get("dispatch_at"):
        return "ineligible_state"
    if record.get("reply_to") is not None:
        return "quote_proof_unavailable"
    metadata = json.loads(record.get("metadata") or "{}")
    if metadata.get("draft_only"):
        return "draft_only"
    target = record["target"]
    start = int(record["dispatch_at"])
    since, until = start - 5, start + 300

    def matches(msg: Mapping[str, Any]) -> bool:
        timestamp = msg.get("create_time")
        return (
            msg.get("session", target) == target
            and msg.get("sender_wxid") == actor
            and msg.get("type") == 1
            and msg.get("content") == record["body"]
            and type(timestamp) in (int, float)
            and since <= timestamp <= until
            and server_id(msg.get("server_id")) is not None
        )

    expected = server_id(parse_receipt(record.get("receipt")).get("server_id"))
    if expected:
        msg = reader.get_message_by_server_id(target, expected)
        if not msg:
            return "not_observed"
        if server_id(msg.get("server_id")) != expected or not matches(msg):
            return "reference_mismatch"
        if ledger.confirm_local(record, expected):
            return "matched_server_id"
        return "proof_conflict"

    # Matching text is useful for a human, but even one match could be a manual send.
    page = reader.get_messages(target, limit=100, latest=True, since_time=since, until_time=until, type_=1)
    candidates = {server_id(msg.get("server_id")) for msg in page.get("messages", []) if matches(msg)}
    if len(candidates) > 1:
        return "ambiguous_text"
    if page.get("has_more") or (page.get("total") or 0) > len(page.get("messages", [])):
        return "incomplete_window"
    return "candidate_only" if candidates else "not_observed"

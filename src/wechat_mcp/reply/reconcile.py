# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Conservative local corroboration. No adapter call or message body in the response."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Mapping
from xml.etree.ElementTree import Element

from wechat_mcp.db.message_format import _safe_parse_xml
from wechat_mcp.reply.ledger import OutboundLedger
from wechat_mcp.reply.receipts import account_scope, parse_receipt, server_id

if TYPE_CHECKING:
    from wechat_mcp.db.reader import HistoryReader


def _field(parent: Element, name: str) -> str | None:
    elements = parent.findall(name)
    if len(elements) != 1 or len(elements[0]):
        return None
    return elements[0].text


def _authored_text(raw: object, target: str, sender: str) -> str | None:
    """Recognize one exact author prefix only in a group. Never strip a different ID."""
    if not isinstance(raw, str):
        return None
    if target.endswith("@chatroom"):
        for separator in (":\n", ":\r\n"):
            prefix = sender + separator
            if raw.startswith(prefix):
                return raw[len(prefix) :]
    return raw


def _matches_quote(
    reader: HistoryReader, record: dict[str, Any], outbound: Mapping[str, Any], actor: str
) -> bool | None:
    """Accept only the bounded text-quote shape covered by local snapshot tests."""
    target = record["target"]
    parent_id = server_id(record.get("source_server_id"))
    if (
        not parent_id
        or parent_id != server_id(record.get("reply_to"))
        or parent_id == server_id(outbound.get("server_id"))
        or outbound.get("session") != target
        or outbound.get("type") != 49
        or outbound.get("sub_type") not in (0, 57)
    ):
        return False
    raw = _authored_text(outbound.get("content"), target, actor)
    if not raw:
        return False
    group = target.endswith("@chatroom")
    root = _safe_parse_xml(raw) if raw.lstrip().startswith("<") else None
    if root is None or root.tag != "msg" or len(root.findall(".//appmsg")) != 1:
        return False
    app = root.find("appmsg")
    if app is None or _field(app, "type") != "57" or _field(app, "title") != record["body"]:
        return False
    ref = app.find("refermsg")
    if ref is None or len(root.findall(".//refermsg")) != 1 or _field(ref, "svrid") != parent_id:
        return False
    source = reader.get_message_by_server_id(target, parent_id)
    if not source or source.get("session") != target or server_id(source.get("server_id")) != parent_id:
        return False
    if source.get("type") != 1:
        return None
    sender = source.get("sender_wxid")
    content = source.get("content")
    if (
        not isinstance(sender, str)
        or not sender
        or sender.isdigit()
        or (not group and sender not in (target, actor))
        or not isinstance(content, str)
        or not content
        or content == "[Decompression Failed]"
        or content.endswith("[TRUNCATED]")
    ):
        return False
    content = _authored_text(content, target, sender)
    timestamp = source.get("create_time")
    return (
        _field(ref, "type") == "1"
        and (record.get("source_msg_id") is None or source.get("local_id") == record["source_msg_id"])
        and type(timestamp) is int
        and 0 < timestamp <= min(outbound["create_time"], record["dispatch_at"] + 5)
        and _field(ref, "createtime") == str(timestamp)
        and _field(ref, "fromusr") == (target if group else sender)
        and (_field(ref, "chatusr") == sender if group else not ref.findall("chatusr"))
        and bool(content)
        and _authored_text(_field(ref, "content"), target, sender) == content
    )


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
    quoted = record.get("reply_to") is not None
    metadata = json.loads(record.get("metadata") or "{}")
    if metadata.get("draft_only"):
        return "draft_only"
    target = record["target"]
    start = int(record["dispatch_at"])
    since, until = start - 5, start + 300

    def matches(msg: Mapping[str, Any]) -> bool | None:
        timestamp = msg.get("create_time")
        return (
            msg.get("session", target) == target
            and msg.get("sender_wxid") == actor
            and type(timestamp) in (int, float)
            and since <= timestamp <= until
            and server_id(msg.get("server_id")) is not None
            and (
                _matches_quote(reader, record, msg, actor)
                if quoted
                else msg.get("type") == 1 and _authored_text(msg.get("content"), target, actor) == record["body"]
            )
        )

    expected = server_id(parse_receipt(record.get("receipt")).get("server_id"))
    if expected:
        if quoted and not callable(getattr(reader, "message_revision", None)):
            return "quote_proof_unavailable"
        revision = reader.message_revision() if quoted else None
        msg = reader.get_message_by_server_id(target, expected)
        if not msg:
            return "not_observed"
        match = matches(msg)
        if match is None:
            return "quote_proof_unavailable"
        if server_id(msg.get("server_id")) != expected or not match:
            return "reference_mismatch"
        if quoted and revision != reader.message_revision():
            return "quote_proof_unavailable"
        if ledger.confirm_local(record, expected):
            return "matched_quote_reference" if quoted else "matched_server_id"
        return "proof_conflict"

    if quoted:
        return "quote_proof_unavailable"

    # Matching text is useful for a human, but even one match could be a manual send.
    page = reader.get_messages(target, limit=100, latest=True, since_time=since, until_time=until, type_=1)
    candidates = {server_id(msg.get("server_id")) for msg in page.get("messages", []) if matches(msg)}
    if len(candidates) > 1:
        return "ambiguous_text"
    if page.get("has_more") or (page.get("total") or 0) > len(page.get("messages", [])):
        return "incomplete_window"
    return "candidate_only" if candidates else "not_observed"

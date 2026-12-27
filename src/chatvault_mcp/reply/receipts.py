# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Local request identity and bounded, non-payload evidence for outbound operations."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping

from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.reply.models import DeliveryState, OutboundRequest, SendResult


def account_scope(account_id: str) -> str:
    actor = (account_id or "").strip()
    return hashlib.sha256(actor.encode()).hexdigest() if actor else ""


def bridge_scope(url: str) -> str:
    """Bind a bridge hold to the normalized endpoint without recording URLs or credentials."""
    from chatvault_mcp.bridge_client import derive_bridge_base_url

    base = derive_bridge_base_url(url, require_loopback=False)
    return hashlib.sha256(base.encode()).hexdigest()


def request_digest(req: OutboundRequest, draft: bool) -> str:
    """Exact semantic identity, distinct from normalized anti-broadcast hashing."""
    fields = [
        "outbound.v1",
        account_scope(req.account_id),
        req.target.strip(),
        req.body,
        draft,
        req.source_msg_id,
        req.source_server_id,
        req.reply_to,
    ]
    if "connection_stamp" in req.metadata:
        # Leave existing unscoped request hashes unchanged.
        fields.append(["connection_stamp", req.metadata["connection_stamp"]])
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def external_id(raw: Any) -> str | None:
    if type(raw) not in (str, int):
        return None
    value = str(raw).strip()
    if re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value) and redact_sensitive(value) == value:
        return value
    return None


def server_id(raw: Any) -> str | None:
    """A local row ID, arbitrary adapter ID or generic message_id is not a server ID."""
    if type(raw) not in (str, int):
        return None
    value = str(raw)
    return value if re.fullmatch(r"[1-9][0-9]{0,18}", value) and int(value) <= 2**63 - 1 else None


def parse_receipt(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def make_receipt(result: SendResult) -> dict[str, Any]:
    """Store only the fields needed to interpret a reply. Never store the raw response."""
    evidence = {
        "state": result.state.value,
        "phase": external_id(result.phase) or "adapter_response",
        "reason": external_id(result.reason) or result.state.value,
    }
    for name, value in (
        ("adapter_operation_id", external_id(result.adapter_operation_id)),
        ("server_id", server_id(result.server_id)),
        ("approval_id", external_id(result.approval_id)),
    ):
        if value:
            evidence[name] = value
    return evidence


def operation_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """Shared safe projection for send, operation_get and reconcile."""
    receipt = parse_receipt(row.get("receipt"))
    return {
        "operation_id": row.get("operation_id"),
        "state": row["state"],
        "attempts": row["attempts"],
        "dispatch_at": row.get("dispatch_at"),
        "receipt": receipt,
        "delivery": "unknown",
        "state_confirmed_from_local_proof": bool(row.get("confirmed_at")),
        "confirmed_at": row.get("confirmed_at"),
        "retry_unknown": False,
    }


def classify_http(data: dict[str, Any], http_status: int | None, *, draft: bool = False) -> SendResult:
    """Decode the adapter envelope. 'ok' alone is a legacy claim, never local proof."""
    return _classify_adapter(data, http_status, draft=draft, command=False)


def classify_command(data: dict[str, Any], *, draft: bool = False) -> SendResult:
    """A successful helper exit still needs one explicit, consistent state."""
    return _classify_adapter(data, None, draft=draft, command=True)


def _classify_adapter(data: dict[str, Any], http_status: int | None, *, draft: bool, command: bool) -> SendResult:
    status = str(data.get("status", "ok" if command else "")).strip().lower()
    state = str(data.get("state", "")).strip().lower()
    delivery = str(data.get("delivery", "")).strip().lower()
    phase = str(data.get("phase", "")).strip().lower()
    hints = {str(data.get(k, "")).strip().lower() for k in ("code", "reason")}
    submission_only = bool(hints & {"submission_only", "native_submission_only"})
    holds = {"approval_required", "awaiting_approval"}
    approval = external_id(data.get("approval_id"))
    rc_ok = "retcode" not in data or (type(data["retcode"]) is int and data["retcode"] == 0)

    def outcome(kind: DeliveryState, reason: str, detail: str = "") -> SendResult:
        return SendResult(
            kind,
            detail or reason,
            reason,
            phase if phase in ("before_dispatch", "after_dispatch") else "adapter_response",
            adapter_operation_id=external_id(data.get("operation_id")),
            server_id=server_id(data.get("server_id")),
            approval_id=approval,
        )

    uncertain = {"unknown", "result_unknown", "timeout", "persistence_failed", "unexpected_native_result"}
    if {state, status, *hints} & uncertain:
        return outcome(DeliveryState.UNKNOWN, "result_unknown")
    if http_status is not None and not 200 <= http_status < 300:
        return outcome(DeliveryState.UNKNOWN, "unexpected_http_status")
    if status == "ok" and (data.get("success", True) is not True or data.get("error")):
        return outcome(DeliveryState.UNKNOWN, "conflicting_response")
    if "draft_only" in data and not isinstance(data["draft_only"], bool):
        return outcome(DeliveryState.UNKNOWN, "invalid_draft_flag")
    if command and not state:
        return outcome(DeliveryState.UNKNOWN, "missing_state")
    if command and state in ("unwired", "awaiting_approval"):
        # Both paths can run again. A possible effect or a remote hold must never enter either.
        if (
            status not in ("ok", state)
            or phase not in ("", "before_dispatch")
            or not rc_ok
            or submission_only
            or "delivery" in data
            or "server_id" in data
            or "approval_id" in data
            or (state == "unwired" and hints & holds)
        ):
            return outcome(DeliveryState.UNKNOWN, "conflicting_response")
        return outcome(DeliveryState(state), "command_" + state)
    if delivery in ("sent", "delivered", "confirmed") and (
        draft
        or data.get("draft_only") is True
        or status != "ok"
        or not rc_ok
        or state not in ("", "sent")
        or phase == "before_dispatch"
        or http_status == 202
    ):
        return outcome(DeliveryState.UNKNOWN, "conflicting_delivery")
    if delivery in ("unknown", "pending", "submitted") and (
        not rc_ok
        or status in ("failed", "rejected", "error")
        or state in ("failed", "rejected")
        or phase == "before_dispatch"
    ):
        return outcome(DeliveryState.UNKNOWN, "conflicting_delivery")
    if {status, state, *hints} & holds or (http_status == 202 and "approval_id" in data):
        if (
            command
            or state not in ("", "awaiting_approval", "approval_required", "pending")
            or status not in ("", "ok", "awaiting_approval", "approval_required", "pending")
            or not rc_ok
            or submission_only
            or "server_id" in data
        ):
            return outcome(DeliveryState.UNKNOWN, "conflicting_response")
        if not approval:
            return outcome(DeliveryState.UNKNOWN, "missing_approval_id")
        marker = f"bridge_approval_required:{approval}"
        return outcome(DeliveryState.AWAITING_APPROVAL, "approval_required", marker)
    if "approval_id" in data:
        return outcome(DeliveryState.UNKNOWN, "unexpected_approval")
    if "state" in data and state not in (
        "submitted",
        "sending",
        "pending",
        "accepted",
        "sent",
        "staged",
        "failed",
        "rejected",
    ):
        return outcome(DeliveryState.UNKNOWN, "unexpected_state")
    if state in ("sent", "staged") and (not rc_ok or status != "ok"):
        return outcome(DeliveryState.UNKNOWN, "conflicting_response")
    if state in ("submitted", "pending", "sending", "accepted") or status in ("submitted", "accepted", "pending"):
        if not draft and rc_ok and status in ("", "ok", "submitted", "accepted", "pending"):
            return outcome(DeliveryState.SUBMITTED, "adapter_submitted")
        return outcome(DeliveryState.UNKNOWN, "conflicting_response")
    if phase == "after_dispatch" and (status != "ok" or not rc_ok or state == "failed"):
        return outcome(DeliveryState.UNKNOWN, "after_dispatch")
    if state == "rejected" or status == "rejected":
        return outcome(DeliveryState.REJECTED, "adapter_rejected")
    if status == "failed" or state == "failed" or phase == "before_dispatch":
        if (
            state in ("sent", "staged")
            or http_status == 202
            or submission_only
            or "server_id" in data
            or "delivery" in data
            or data.get("draft_only") is True
        ):
            return outcome(DeliveryState.UNKNOWN, "conflicting_response")
        return outcome(DeliveryState.FAILED, "adapter_failed")
    if not rc_ok:
        return outcome(DeliveryState.UNKNOWN, "conflicting_retcode")
    if status != "ok":
        return outcome(DeliveryState.UNKNOWN, "unexpected_response")
    if state == "staged" or ("state" not in data and data.get("draft_only") is True):
        if http_status == 202 or submission_only or "server_id" in data or "delivery" in data:
            return outcome(DeliveryState.UNKNOWN, "conflicting_response")
        return outcome(DeliveryState.STAGED, "draft_staged")
    if draft:
        return outcome(
            DeliveryState.UNKNOWN,
            "draft_not_confirmed",
            "draft_only rejected: adapter did not confirm staged state",
        )
    if data.get("draft_only") is True:
        return outcome(DeliveryState.UNKNOWN, "conflicting_response")
    if "delivery" in data and not delivery:
        return outcome(DeliveryState.UNKNOWN, "unexpected_delivery")
    if http_status == 202 or delivery in ("unknown", "submitted", "pending") or submission_only:
        return outcome(DeliveryState.SUBMITTED, "adapter_accepted")
    if delivery and delivery not in ("sent", "delivered", "confirmed"):
        return outcome(DeliveryState.UNKNOWN, "unexpected_delivery")
    return outcome(DeliveryState.SENT, "adapter_sent" if state else "legacy_ok")

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One dispatch boundary for user-initiated sends and automatic replies."""

from __future__ import annotations

from dataclasses import replace
import json
import sqlite3
from typing import Any, Literal, TYPE_CHECKING

from wechat_mcp.privacy import redact_sensitive
from wechat_mcp.reply.ledger import OutboundLedger
from wechat_mcp.reply.models import DeliveryState, OutboundRequest, SendResult
from wechat_mcp.reply.receipts import bridge_scope, make_receipt
from wechat_mcp.reply.transport import CommandTransport, HttpSendTransport, SendTransport

if TYPE_CHECKING:
    from wechat_mcp.companion.profile import Profile


def profile_access(request: OutboundRequest, profile: Profile | None) -> Literal["allowed", "revoked", "held"]:
    """A queued profile grant cannot be dropped, switched or silently renewed."""
    if profile is None:
        return "held" if "connection_stamp" in request.metadata else "allowed"
    from wechat_mcp.companion.profile import ConnectionProblem

    stamp = request.metadata.get("connection_stamp")
    if not isinstance(stamp, str) or not stamp.startswith(profile.scope_id + "."):
        return "held"
    try:
        return "allowed" if stamp == profile.queue_stamp(request.account_id, request.target) else "revoked"
    except ConnectionProblem as exc:
        # Missing files or another owner's work are not evidence of a policy decision.
        return "revoked" if exc.code in ("disabled", "permission_denied") else "held"


def dispatch(
    ledger: OutboundLedger,
    claimed: dict[str, Any],
    request: OutboundRequest,
    transport: SendTransport,
    *,
    circuit_breaker_threshold: int = 0,
    profile: Profile | None = None,
    from_queue: bool = False,
) -> tuple[dict[str, Any], str]:
    """Submit exactly once for this claim. Only persistence may be retried here."""
    key = request.idempotency_key
    if claimed["state"] != "sending" or claimed["idempotency_key"] != key or not claimed["attempt_id"]:
        raise ValueError("Expected an active outbound claim")
    if not ledger.begin_dispatch(claimed, request):
        if from_queue:
            return ledger._defer_queued_before_dispatch(claimed, "queue_paused"), "queue_paused"
        paused = SendResult(DeliveryState.FAILED, "Queue paused", "queue_paused", "before_dispatch")
        row = ledger.record_result(key, paused, attempt_id=claimed["attempt_id"], count_failure=False)
        return row, paused.detail
    access = profile_access(request, profile)
    if from_queue and access == "held":
        return ledger._defer_queued_before_dispatch(claimed, "profile_unavailable"), "profile_unavailable"
    if access != "allowed":
        reason = "permission_revoked" if access == "revoked" else "profile_unavailable"
        denied = SendResult(DeliveryState.REJECTED, reason, reason, "before_dispatch")
        row = ledger.record_result(key, denied, attempt_id=claimed["attempt_id"], count_failure=False)
        return row, denied.detail
    try:
        result = transport.send(replace(request, operation_id=claimed["operation_id"]))
        if (
            not isinstance(result, SendResult)
            or not isinstance(result.state, DeliveryState)
            or not isinstance(result.detail, str)
            or result.state in (DeliveryState.PENDING, DeliveryState.SENDING)
        ):
            raise ValueError("Invalid adapter result")
        if isinstance(transport, CommandTransport):
            # The helper may echo its stdin in detail. Keep it out of the ledger and breaker reason.
            result = replace(result, detail=result.reason or result.state.value)
    except Exception as exc:
        result = SendResult(DeliveryState.UNKNOWN, type(exc).__name__, "transport_exception", "after_dispatch")

    hold = None
    if isinstance(transport, HttpSendTransport) and result.state == DeliveryState.AWAITING_APPROVAL:
        try:
            hold = {"bridge_approval_required": True, "bridge_scope": bridge_scope(transport.api_url)}
        except ValueError:
            result = SendResult(DeliveryState.UNKNOWN, "Unverifiable bridge scope", "invalid_bridge_scope")
    try:
        row = ledger.record_result(
            key,
            result,
            attempt_id=claimed["attempt_id"],
            circuit_breaker_threshold=circuit_breaker_threshold,
            metadata_update=hold,
        )
    except (sqlite3.Error, OSError):
        # The durable claim survives a failed final commit. If storage is still
        # down, callers see uncertainty and lease recovery will quarantine the row.
        result = SendResult(DeliveryState.UNKNOWN, "Receipt storage failed", "persistence_failed", "after_dispatch")
        try:
            row = ledger.record_result(
                key,
                result,
                attempt_id=claimed["attempt_id"],
                circuit_breaker_threshold=circuit_breaker_threshold,
            )
        except (sqlite3.Error, OSError):
            row = {
                **claimed,
                "state": "unknown",
                "receipt": json.dumps(make_receipt(result)),
                "attempts": claimed["attempts"] + 1,
            }
    if row["state"] != result.state.value:
        return row, row.get("last_error") or row["state"]
    return row, redact_sensitive(result.detail)[:500]

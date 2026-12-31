# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License, version 3 or later.

"""Send transport boundary.

This is the single seam where the real WeChat send primitive plugs in. The
default :class:`NoopTransport` never sends: replies stay ``unwired`` in the
ledger so they can be delivered once a transport is configured. A
:class:`CommandTransport` drives an explicitly selected helper via stdin/stdout JSON.
"""

from __future__ import annotations

from dataclasses import replace
import json
import socket
import subprocess
from typing import Protocol, Sequence, runtime_checkable
import urllib.error
import urllib.parse
import urllib.request

from chatvault_mcp.bridge_client import (
    _build_safe_opener,
    bridge_send_modes,
    read_adapter_response,
    response_object,
    validate_outbound_url,
    validate_send_timeout,
)
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.reply.models import DeliveryState, OutboundRequest, SendResult
from chatvault_mcp.reply.receipts import classify_command, classify_http, external_id, server_id


def _open_send(request: urllib.request.Request, timeout: float):
    return _build_safe_opener().open(request, timeout=timeout)


def echo_conflict(req: OutboundRequest, data: dict[str, object]) -> SendResult | None:
    """Check every declared alias, including a hold before it can be approved."""
    approval = data.get("approval", {})
    if not isinstance(approval, dict) or (
        "approval_id" in data and "id" in approval and str(approval["id"]) != str(data["approval_id"])
    ):
        return SendResult(DeliveryState.UNKNOWN, "Mismatched approval", "approval_mismatch")
    for source in (data, approval):
        if any(source.get(field, req.target) != req.target for field in ("target", "user_id")):
            return SendResult(DeliveryState.UNKNOWN, "Mismatched target", "target_mismatch")
        if any(source.get(field, req.body) != req.body for field in ("body", "text")):
            return SendResult(DeliveryState.UNKNOWN, "Mismatched message", "body_mismatch")
        if req.metadata.get("draft_only") and source.get("draft_only", True) is not True:
            return SendResult(DeliveryState.UNKNOWN, "Mismatched draft mode", "draft_mismatch")
        if "idempotency_key" in source:
            echo = source["idempotency_key"]
            if not echo or echo not in (req.idempotency_key, req.operation_id):
                return SendResult(DeliveryState.UNKNOWN, "Mismatched operation", "key_mismatch")
    return None


@runtime_checkable
class SendTransport(Protocol):
    def send(self, req: OutboundRequest) -> SendResult: ...


class NoopTransport:
    """Default transport: validates the request and reports it as unwired."""

    def send(self, req: OutboundRequest) -> SendResult:
        return SendResult(DeliveryState.UNWIRED, "no transport configured")


class CommandTransport:
    """Bridge to an external send helper.

    Writes the request as a JSON object to the child's stdin and reads a JSON
    object on stdout: ``{"state": "sent"|"failed"|"unwired", "detail": "..."}``.
    A missing acknowledgement or nonzero exit is uncertain after launch.
    """

    def __init__(self, argv: Sequence[str], timeout: float = 15.0):
        if not argv:
            raise ValueError("CommandTransport requires a non-empty argv")
        self.argv = list(argv)
        self.timeout = validate_send_timeout(timeout)

    def send(self, req: OutboundRequest) -> SendResult:
        payload = json.dumps(
            {
                "idempotency_key": req.idempotency_key,
                "target": req.target,
                "body": req.body,
                "source_msg_id": req.source_msg_id,
                "reply_to": req.reply_to,
                "metadata": req.metadata,
                **({"operation_id": req.operation_id} if req.operation_id else {}),
                **({"source_server_id": req.source_server_id} if req.source_server_id else {}),
            },
            ensure_ascii=False,
        )
        try:
            proc = subprocess.run(
                self.argv,
                input=payload,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except FileNotFoundError:
            return SendResult(DeliveryState.FAILED, "Helper not found", "command_missing", "before_dispatch")
        except subprocess.TimeoutExpired:
            return SendResult(DeliveryState.UNKNOWN, "Command timed out", "timeout", "after_dispatch")
        except OSError:
            # I/O can fail after the child has consumed stdin.
            return SendResult(DeliveryState.UNKNOWN, "Helper I/O failed", "command_io", "after_dispatch")

        if proc.returncode != 0:
            return SendResult(DeliveryState.UNKNOWN, f"exit {proc.returncode}", "command_exit", "after_dispatch")

        out = (proc.stdout or "").strip()
        try:
            data = json.loads(out, object_pairs_hook=response_object)
        except (ValueError, RecursionError):
            return SendResult(DeliveryState.UNKNOWN, "Invalid command response", "invalid_response")
        if not isinstance(data, dict):
            return SendResult(DeliveryState.UNKNOWN, "Invalid command response", "invalid_response")
        conflict = echo_conflict(req, data)
        if conflict:
            return conflict
        result = classify_command(data, draft=bool(req.metadata.get("draft_only")))
        return replace(result, detail=redact_sensitive(str(data.get("detail", "")))[:500])


class HttpSendTransport:
    """Optional HTTP adapter (e.g. OneBot-compatible ``POST /send_private_msg``).

    Enforces target allowlists/blocklists and strict JSON status verification
    before claiming ``sent``. Never hardcodes credentials or endpoints.
    """

    def __init__(
        self,
        api_url: str,
        token: str | None = None,
        timeout: float = 15.0,
        allowed_targets: Sequence[str] = (),
        blocked_targets: Sequence[str] = (),
        *,
        supports_quote: bool = False,
        require_bridge_status: bool = False,
    ):
        validate_outbound_url(api_url)
        self.api_url = api_url.strip()
        self.supports_quote = supports_quote
        self.require_bridge_status = require_bridge_status
        self.token = token or None
        self.timeout = validate_send_timeout(timeout)
        self.allowed_targets = frozenset(t.strip() for t in allowed_targets if t and t.strip())
        self.blocked_targets = frozenset(t.strip() for t in blocked_targets if t and t.strip())

    def send(self, req: OutboundRequest) -> SendResult:
        if req.target in self.blocked_targets:
            return SendResult(DeliveryState.FAILED, "target is blocked")
        if self.allowed_targets and req.target not in self.allowed_targets:
            return SendResult(DeliveryState.FAILED, "target is not in allowed_targets")

        meta = req.metadata if isinstance(req.metadata, dict) else {}
        draft_only = bool(meta.get("draft_only"))
        display_name = str(meta.get("display_name") or "").strip()
        is_group = meta.get("is_group")

        parsed_path = urllib.parse.urlparse(self.api_url).path.rstrip("/")
        use_bridge_schema = draft_only or parsed_path.endswith("/send")
        if req.reply_to is not None and not (
            self.supports_quote
            and use_bridge_schema
            and server_id(req.source_server_id)
            and req.reply_to == req.source_server_id
        ):
            return SendResult(
                DeliveryState.FAILED,
                "No verified quote capability or source reference",
                "quote_unavailable",
                "before_dispatch",
            )
        # A configured bridge can also expose the legacy OneBot wire format.
        if use_bridge_schema or self.require_bridge_status:
            mode = "stage" if draft_only else "send"
            if mode not in bridge_send_modes(self.api_url, token=self.token, timeout=self.timeout):
                return SendResult(
                    DeliveryState.FAILED, f"Bridge did not confirm {mode} capability",
                    "capability_unavailable", "before_dispatch",
                )
        if use_bridge_schema:
            payload: dict[str, object] = {
                "target": req.target,
                "text": req.body,
                "draft_only": draft_only,
            }
            if req.reply_to is not None:
                payload["reply_to"] = req.reply_to
                payload["source_server_id"] = req.source_server_id
            if display_name:
                payload["display_name"] = display_name
            if isinstance(is_group, bool):
                payload["is_group"] = is_group
        else:
            payload = {
                "user_id": req.target,
                "message": [{"type": "text", "data": {"text": req.body}}],
            }

        request = urllib.request.Request(
            self.api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
        )
        request.add_header("Content-Type", "application/json")
        # Bind retries at a cooperating adapter without changing legacy JSON schemas.
        if req.operation_id and external_id(req.operation_id):
            request.add_header("Idempotency-Key", req.operation_id)
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")

        opened = False
        try:
            with _open_send(request, timeout=self.timeout) as response:
                opened = True
                http_status = getattr(response, "status", None)
                raw = read_adapter_response(response)
        except urllib.error.HTTPError as error:
            try:
                return SendResult(DeliveryState.UNKNOWN, f"HTTP {error.code}", "http_uncertain", "after_dispatch")
            finally:
                error.close()
        except Exception as error:
            cause = error.reason if isinstance(error, urllib.error.URLError) else error
            if not opened and isinstance(cause, (ConnectionRefusedError, socket.gaierror)):
                return SendResult(DeliveryState.FAILED, type(cause).__name__, "connect_failed", "before_dispatch")
            reason = "timeout" if isinstance(cause, TimeoutError) else "transport_error"
            return SendResult(DeliveryState.UNKNOWN, type(cause).__name__, reason, "after_dispatch")

        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=response_object)
        except (ValueError, RecursionError):
            return SendResult(DeliveryState.UNKNOWN, "Invalid JSON response", "invalid_response")
        if not isinstance(data, dict):
            return SendResult(DeliveryState.UNKNOWN, "Unexpected response payload", "invalid_response")
        return echo_conflict(req, data) or classify_http(data, http_status, draft=draft_only)

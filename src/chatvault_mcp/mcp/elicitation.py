# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 or later.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Capability-checked MCP Elicitation helpers for outbound send confirmation."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from typing import Any, Mapping, Optional

import mcp.types as mcp_types
from mcp.server.fastmcp import Context
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, Field

from chatvault_mcp.config import Config
from chatvault_mcp.reply.ledger import OutboundLedger
from chatvault_mcp.reply.receipts import account_scope
from chatvault_mcp.reply.transport import HttpSendTransport
from chatvault_mcp.send import (
    QueuePausedError,
    SendAdapterConfig,
    SendAdapterNotConfiguredError,
    SendContentBlockedError,
    SendQuietHoursError,
    SendTargetBlockedError,
)
from chatvault_mcp.send_policy import (
    SendSafetyPolicy,
    is_group_target,
    is_in_quiet_hours,
    is_xml_payload,
)

logger = logging.getLogger("chatvault_mcp.mcp.elicitation")

MAX_ELICITATION_BODY_CHARS = 1500
DEFAULT_ELICITATION_TIMEOUT_SECONDS = 120.0
_UNSUPPORTED_MCP_CODES = frozenset({mcp_types.METHOD_NOT_FOUND})


class SendConfirmationSchema(BaseModel):
    """Flat primitive MCP Elicitation form schema for outbound send confirmation."""

    confirm: bool = Field(
        default=False,
        description="Set to true to approve sending this message; leave false to cancel.",
    )
    edited_body: str = Field(
        default="",
        description="Optional replacement message text. Leave empty to send the original text unchanged.",
    )


@dataclass(frozen=True)
class SendElicitationOutcome:
    """Normalized result of an MCP Elicitation outbound send confirmation attempt."""

    status: str  # "confirmed" | "cancelled" | "timeout" | "unsupported"
    body: str
    action: str = ""
    edited: bool = False


def client_supports_elicitation(ctx: Any) -> bool:
    """Return True only when the active MCP client session advertises form elicitation."""
    if ctx is None or not callable(getattr(ctx, "elicit", None)):
        return False

    if (
        isinstance(ctx, Context)
        or hasattr(ctx, "_request_context")
        or hasattr(ctx, "request_context")
    ):
        try:
            req_ctx = ctx.request_context
        except (ValueError, LookupError, AttributeError):
            return False
        session = getattr(req_ctx, "session", None)
        if session is None:
            return False
        check_cap = getattr(session, "check_client_capability", None)
        if not callable(check_cap):
            return False
        if not check_cap(
            mcp_types.ClientCapabilities(elicitation=mcp_types.ElicitationCapability())
        ):
            return False
        client_params = getattr(session, "_client_params", None)
        client_caps = getattr(client_params, "capabilities", None)
        elic_cap = getattr(client_caps, "elicitation", None)
        # Empty elicitation: {} (2025-06-18) implies form mode; url-only does not.
        if elic_cap is not None and elic_cap.form is None and elic_cap.url is not None:
            return False
        return True

    return getattr(ctx, "supports_elicitation", False) is True


def build_send_confirmation_message(
    *,
    target: str,
    body: str,
    idempotency_key: str,
    account: str = "",
    display_name: str = "",
    approval_required: bool = False,
) -> str:
    """Format an exact, unredacted human-in-the-loop confirmation prompt."""
    if len(body) > MAX_ELICITATION_BODY_CHARS:
        raise ValueError(
            f"Outbound message length ({len(body)} chars) exceeds "
            f"MAX_ELICITATION_BODY_CHARS ({MAX_ELICITATION_BODY_CHARS}); "
            "refusing to build a truncated elicitation confirmation prompt."
        )
    clean_target = (target or "").strip()
    clean_display = (display_name or "").strip()
    if clean_display and clean_display != clean_target:
        target_label = f"{clean_display} ({clean_target})"
    else:
        target_label = clean_target
    if is_group_target(clean_target):
        target_label = f"{target_label} [group]"

    clean_account = (account or "").strip() or "default"
    mode_label = "live send (approval required)" if approval_required else "live send"
    return (
        "Confirm outbound message delivery:\n"
        f"- Account: {clean_account}\n"
        f"- Target: {target_label}\n"
        f"- Mode: {mode_label}\n"
        f"- Idempotency key: {idempotency_key.strip()}\n"
        f"- Message ({len(body)} chars, exact):\n"
        f"{body}\n\n"
        "Set confirm=true to send now (optionally providing edited_body), "
        "or decline/cancel to abort with zero outbound dispatch."
    )


def _parse_row_meta(raw_meta: Any) -> dict[str, Any]:
    if isinstance(raw_meta, dict):
        return dict(raw_meta)
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def preflight_send_policy(
    *,
    target: str,
    body: str,
    idempotency_key: str,
    config: Optional[Config],
    ledger: Optional[OutboundLedger],
) -> tuple[SendSafetyPolicy, bool, bool]:
    """Validate hard send invariants before prompting the user via MCP Elicitation.

    Returns ``(policy, needs_policy_approval, skip_elicitation)`` without creating
    the outbound ledger on disk or invoking any external transport.
    """
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise ValueError("idempotency_key is required")
    if not isinstance(target, str) or not target.strip():
        raise ValueError("target is required")
    if not isinstance(body, str) or not body:
        raise ValueError("body is required")

    clean_key = idempotency_key.strip()
    clean_target = target.strip()

    adapter = SendAdapterConfig.from_env_and_config(config=config)
    if not adapter.api_url:
        raise SendAdapterNotConfiguredError(
            "Outbound send adapter is not configured. Set WECHAT_SEND_API or config.send_api_url."
        )
    # Validate URL scheme before prompting (no disk or network side effects).
    HttpSendTransport(api_url=adapter.api_url, timeout=adapter.timeout)

    policy = SendSafetyPolicy.from_env_and_config(config)

    if ledger is not None:
        existing = ledger.get(clean_key)
        if existing is not None:
            existing_meta = _parse_row_meta(existing.get("metadata"))
            same_deliverable_request = (
                existing.get("state") in ("failed", "pending", "unwired")
                and existing.get("target") == clean_target
                and existing.get("body") == body
                and not bool(existing_meta.get("draft_only"))
                and (existing.get("account_scope") or "")
                == account_scope(config.wxid if config else "")
            )
            if not same_deliverable_request:
                return policy, False, True

        qstate = ledger.queue_state()
        if qstate.get("paused"):
            raise QueuePausedError(
                qstate.get("paused_reason") or "Outbound send queue is paused"
            )

    if clean_target in set(policy.blocked_targets):
        raise SendTargetBlockedError(
            f"Outbound target '{clean_target}' is in blocked_targets"
        )
    if not policy.allow_groups and is_group_target(clean_target):
        raise SendTargetBlockedError(
            f"Group target '{clean_target}' is disabled when allow_groups=False"
        )
    if policy.max_body_length > 0 and len(body) > policy.max_body_length:
        raise SendContentBlockedError(
            f"Message length {len(body)} exceeds max_body_length={policy.max_body_length}"
        )
    if policy.block_xml_payloads and is_xml_payload(body):
        raise SendContentBlockedError(
            "XML/appmsg outbound payloads are blocked by policy"
        )

    effective_allowlist = policy.effective_allowlist()
    in_allowlist = clean_target in effective_allowlist
    if not in_allowlist and policy.approval_mode == "off" and policy.require_allowlist:
        raise SendTargetBlockedError(
            f"Outbound target '{clean_target}' is not in allowed_targets"
        )

    if policy.quiet_hours and not (
        policy.quiet_hours_exempt_self and clean_target == "filehelper"
    ):
        if is_in_quiet_hours(policy.quiet_hours):
            raise SendQuietHoursError(
                f"Outbound sending paused during quiet hours ({policy.quiet_hours})"
            )

    needs_policy_approval = policy.approval_mode == "all" or (
        policy.approval_mode == "non_allowlist" and not in_allowlist
    )
    return policy, needs_policy_approval, False


async def elicit_send_confirmation(
    ctx: Any,
    *,
    target: str,
    body: str,
    idempotency_key: str,
    account: str = "",
    display_name: str = "",
    approval_required: bool = False,
    timeout: Optional[float] = None,
) -> SendElicitationOutcome:
    """Request interactive confirmation for an outbound send via ``ctx.elicit()``."""
    message = build_send_confirmation_message(
        target=target,
        body=body,
        idempotency_key=idempotency_key,
        account=account,
        display_name=display_name,
        approval_required=approval_required,
    )
    effective_timeout = (
        DEFAULT_ELICITATION_TIMEOUT_SECONDS if timeout is None else float(timeout)
    )
    try:
        result = await asyncio.wait_for(
            ctx.elicit(message=message, schema=SendConfirmationSchema),
            timeout=effective_timeout,
        )
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning(
            "MCP elicitation timed out after %.1fs for key=%s; failing closed.",
            effective_timeout,
            idempotency_key.strip(),
        )
        return SendElicitationOutcome(status="timeout", body=body, action="timeout")
    except McpError as exc:
        err_code = getattr(getattr(exc, "error", None), "code", None)
        if err_code in _UNSUPPORTED_MCP_CODES:
            logger.debug("MCP client rejected elicitation request (%s); falling back.", err_code)
            return SendElicitationOutcome(status="unsupported", body=body, action="unsupported")
        raise

    action = str(getattr(result, "action", "") or "").strip().lower()
    if action != "accept":
        return SendElicitationOutcome(
            status="cancelled",
            body=body,
            action=action or "cancel",
        )

    data = getattr(result, "data", None)
    if isinstance(data, Mapping):
        confirmed = bool(data.get("confirm", False))
        edited_raw = data.get("edited_body", "")
    else:
        confirmed = bool(getattr(data, "confirm", False))
        edited_raw = getattr(data, "edited_body", "")

    if not confirmed:
        return SendElicitationOutcome(
            status="cancelled",
            body=body,
            action="accept_unconfirmed",
        )

    final_body = (
        edited_raw
        if isinstance(edited_raw, str) and edited_raw.strip()
        else body
    )
    return SendElicitationOutcome(
        status="confirmed",
        body=final_body,
        action="accept",
        edited=(final_body != body),
    )

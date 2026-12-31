# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Hardened outbound text sending through an optional external adapter.

No endpoint URLs, ports, or credentials are hardcoded in this module. Callers
must explicitly configure an adapter URL via arguments, environment variables
(``WECHAT_SEND_API`` / ``ONEBOT_SEND_API``), or ``config.json``
(``send_api_url``). Delivery attempts are serialized through a SQLite WAL
:class:`~chatvault_mcp.reply.ledger.OutboundLedger` with atomic idempotency claims,
rate limits, quotas, quiet hours, circuit breaker, and human-approval gating.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple, Union, TYPE_CHECKING

from chatvault_mcp.config import Config
from chatvault_mcp.env import get_env, get_env_raw, get_env_with_source
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.reply.dispatch import dispatch
from chatvault_mcp.reply.ledger import OutboundLedger
from chatvault_mcp.reply.receipts import account_scope, operation_view
from chatvault_mcp.reply.models import DeliveryState, OutboundRequest
from chatvault_mcp.reply.transport import HttpSendTransport, echo_conflict
from chatvault_mcp.send_policy import (
    SendSafetyPolicy,
    is_group_target,
    parse_non_negative_float,
    parse_targets,
)

if TYPE_CHECKING:
    from chatvault_mcp.companion.profile import Profile


class SendAdapterNotConfiguredError(RuntimeError):
    """Raised when outbound sending is requested without a configured send adapter."""


class SendTargetBlockedError(PermissionError):
    """Raised when target violates allowlist, blocklist, or group policy."""


class QueuePausedError(RuntimeError):
    """Raised when outbound delivery is paused in the queue ledger."""


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with a different target or body."""


class SendRateLimitedError(RuntimeError):
    """Raised when outbound delivery exceeds interval or per-minute rate limits."""


class SendQuotaExceededError(RuntimeError):
    """Raised when outbound delivery exceeds hourly or daily quotas."""


class SendQuietHoursError(PermissionError):
    """Raised when outbound delivery is blocked by quiet hours."""


class SendContentBlockedError(PermissionError):
    """Raised when message content violates length, XML, or duplicate/broadcast rules."""


class SendApprovalRequiredError(PermissionError):
    """Raised when an outbound request is rejected or lacks required approval."""


def _parse_targets(raw: Any) -> Tuple[str, ...]:
    if isinstance(raw, Iterable) and not isinstance(raw, (str, bytes)):
        return parse_targets(raw)
    return parse_targets(raw)


@dataclass(frozen=True)
class SendAdapterConfig:
    """Resolved settings for the optional external outbound send adapter."""

    api_url: Optional[str] = None
    token: Optional[str] = field(default=None, repr=False)
    timeout: float = 15.0
    allowed_targets: Tuple[str, ...] = ()
    blocked_targets: Tuple[str, ...] = ()
    outbound_mode: str | None = None

    @property
    def send_scope(self) -> str:
        if not self.api_url:
            return "disabled"
        if self.allowed_targets:
            return "allowlist"
        return "configured"

    @classmethod
    def from_env_and_config(
        cls,
        config: Optional[Config] = None,
        *,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: Optional[float] = None,
        allowed_targets: Optional[Sequence[str]] = None,
        blocked_targets: Optional[Sequence[str]] = None,
    ) -> SendAdapterConfig:
        resolved_url = (
            api_url
            or get_env("CHATVAULT_SEND_API")
            or os.environ.get("ONEBOT_SEND_API")
            or (config.send_api_url if config else None)
            or None
        )
        resolved_token = (
            token
            or get_env("CHATVAULT_SEND_TOKEN")
            or os.environ.get("ONEBOT_TOKEN")
            or (config.send_api_token if config else None)
            or None
        )

        env_send_timeout, env_send_timeout_source = get_env_with_source("CHATVAULT_SEND_TIMEOUT")
        env_onebot_timeout = os.environ.get("ONEBOT_SEND_TIMEOUT")
        if timeout is not None:
            raw_timeout: Any = timeout
            timeout_name = "timeout"
        elif env_send_timeout is not None and env_send_timeout != "":
            raw_timeout = env_send_timeout
            timeout_name = env_send_timeout_source or "CHATVAULT_SEND_TIMEOUT"
        elif env_onebot_timeout is not None and env_onebot_timeout != "":
            raw_timeout = env_onebot_timeout
            timeout_name = "ONEBOT_SEND_TIMEOUT"
        elif config is not None and config.send_timeout_seconds is not None:
            raw_timeout = config.send_timeout_seconds
            timeout_name = "send_timeout_seconds"
        else:
            raw_timeout = 15.0
            timeout_name = "send_timeout_seconds"
        resolved_timeout = parse_non_negative_float(raw_timeout, name=timeout_name)

        if allowed_targets is not None:
            resolved_allowed = _parse_targets(allowed_targets)
        else:
            env_allowed = get_env_raw("CHATVAULT_SEND_ALLOWED_TARGETS")
            resolved_allowed = (
                _parse_targets(env_allowed)
                if env_allowed is not None
                else _parse_targets(config.send_allowed_targets if config else ())
            )

        if blocked_targets is not None:
            resolved_blocked = _parse_targets(blocked_targets)
        else:
            env_blocked = get_env_raw("CHATVAULT_SEND_BLOCKED_TARGETS")
            resolved_blocked = (
                _parse_targets(env_blocked)
                if env_blocked is not None
                else _parse_targets(config.send_blocked_targets if config else ())
            )

        return cls(
            api_url=resolved_url,
            token=resolved_token,
            timeout=resolved_timeout,
            allowed_targets=resolved_allowed,
            blocked_targets=resolved_blocked,
            outbound_mode=config.send_outbound_mode if config else None,
        )


def resolve_outbound_ledger_path(
    config: Optional[Config] = None,
    ledger_path: Optional[Union[Path, str]] = None,
) -> Path:
    """Resolve the SQLite outbound ledger path without creating directories eagerly."""
    if ledger_path:
        return Path(ledger_path).expanduser().resolve()
    env_override = get_env("CHATVAULT_SEND_LEDGER")
    if env_override:
        return Path(env_override).expanduser().resolve()
    if config is not None:
        return (config.runtime_dir / "outbound.sqlite").resolve()
    return (Path.home() / ".local/share/chatvault-mcp/runtime/outbound.sqlite").resolve()


def _raise_policy_error(status: str, info: Optional[Dict[str, Any]], target: str) -> None:
    detail = info or {}
    reason = str(detail.get("reason") or "")
    if status == "conflict":
        raise IdempotencyConflictError(
            "idempotency_key already exists for a different target or body, display name, account or message reference"
        )
    if status == "staged_conflict":
        existing_meta: Dict[str, Any] = {}
        raw_meta = detail.get("metadata")
        if isinstance(raw_meta, dict):
            existing_meta = raw_meta
        elif isinstance(raw_meta, str) and raw_meta.strip():
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    existing_meta = parsed
            except json.JSONDecodeError:
                pass
        if (
            detail.get("state") == DeliveryState.STAGED.value
            and bool(existing_meta.get("draft_only"))
        ):
            raise IdempotencyConflictError(
                "idempotency_key is already staged as a draft; use a new idempotency_key to send for real"
            )
        raise IdempotencyConflictError(
            "idempotency_key is already reserved for a different draft_only mode. Check the original receipt first."
        )
    if status == "bridge_approval_required":
        raise SendApprovalRequiredError(
            "Outbound request is awaiting approval in the external send bridge; approve or reject it there instead of resending."
        )
    if status == "paused":
        raise QueuePausedError(reason or "Outbound send queue is paused")
    if status in ("target_blocked", "group_disabled", "not_allowlisted"):
        raise SendTargetBlockedError(
            reason or f"Outbound target '{target}' blocked by policy ({status})"
        )
    if status == "content_blocked":
        raise SendContentBlockedError(
            reason or "Outbound message content blocked by policy"
        )
    if status == "quiet_hours":
        raise SendQuietHoursError(
            reason or "Outbound sending blocked during quiet hours"
        )
    if status == "rate_limited":
        raise SendRateLimitedError(reason or "Outbound send rate limit exceeded")
    if status == "quota_exceeded":
        raise SendQuotaExceededError(reason or "Outbound send quota exceeded")
    if status == "rejected":
        err = str(detail.get("last_error") or "rejected")
        raise SendApprovalRequiredError(f"Outbound request was rejected: {err}")
    raise RuntimeError(reason or f"Unexpected outbound claim status: {status}")


def resolve_draft_only(config: Config | None, draft_only: bool | None) -> bool:
    """Apply the configured ceiling before policy, approval and request identity checks."""
    if config and config.send_outbound_mode == "stage":
        if draft_only is False:
            raise ValueError("Outbound mode is stage. Real sends are disabled.")
        return True
    return bool(draft_only)


def send_text(
    target: str,
    body: str,
    idempotency_key: Optional[str] = None,
    timeout: Optional[float] = None,
    *,
    config: Optional[Config] = None,
    ledger: Optional[OutboundLedger] = None,
    ledger_path: Optional[Union[Path, str]] = None,
    api_url: Optional[str] = None,
    token: Optional[str] = None,
    allowed_targets: Optional[Sequence[str]] = None,
    blocked_targets: Optional[Sequence[str]] = None,
    policy: Optional[SendSafetyPolicy] = None,
    bypass_approval: bool = False,
    draft_only: bool | None = None,
    display_name: Optional[str] = None,
    source_msg_id: Optional[int] = None,
    source_server_id: Optional[str] = None,
    reply_to: Optional[str] = None,
    require_approval_reason: Optional[str] = None,
    approval_metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Send one text message through the configured optional HTTP adapter.

    Guarantees:
    - Refuses to send if queue is paused, target/content/rate/quota/quiet-hours policy fails,
      or adapter URL is unconfigured.
    - Deduplicates by actor, target, text, draft mode and source reference.
    - Rejects reuse of an existing key for a different request.
    - Atomically claims each attempt and holds submitted and uncertain results.
    """
    if not target or not isinstance(target, str) or not target.strip():
        raise ValueError("target is required")
    if not isinstance(body, str) or not body.strip() or "\x00" in body:
        raise ValueError("body is required")
    clean_target = target.strip()
    if not clean_target.isprintable():
        raise ValueError("Invalid target")

    if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key.strip()):
        raise ValueError("An explicit idempotency_key must not be blank")
    key = (
        idempotency_key.strip() if idempotency_key is not None
        else f"{clean_target}:{int(time.time() * 1000)}:{secrets.token_hex(4)}"
    )

    adapter = SendAdapterConfig.from_env_and_config(
        config=config,
        api_url=api_url,
        token=token,
        timeout=timeout,
        allowed_targets=allowed_targets,
        blocked_targets=blocked_targets,
    )
    if not adapter.api_url:
        raise SendAdapterNotConfiguredError(
            "Outbound send adapter is not configured. Set WECHAT_SEND_API or config.send_api_url."
        )

    draft_only = resolve_draft_only(config, draft_only)
    resolved_policy = policy or SendSafetyPolicy.from_env_and_config(
        config,
        allowed_targets=allowed_targets,
        blocked_targets=blocked_targets,
    )

    # Validate adapter URL scheme before touching disk; allowlist enforcement
    # (including filehelper exemption & approval overrides) runs in claim_for_send_guarded.
    transport_allowed: Tuple[str, ...] = ()
    if resolved_policy.require_allowlist and (
        draft_only or (not bypass_approval and resolved_policy.approval_mode == "off")
    ):
        transport_allowed = tuple(sorted(resolved_policy.effective_allowlist()))

    transport = HttpSendTransport(
        api_url=adapter.api_url,
        token=adapter.token,
        timeout=adapter.timeout,
        allowed_targets=transport_allowed,
        require_bridge_status=adapter.outbound_mode is not None,
        blocked_targets=resolved_policy.blocked_targets,
    )

    active_ledger = ledger or OutboundLedger(
        resolve_outbound_ledger_path(config=config, ledger_path=ledger_path)
    )

    meta: Dict[str, Any] = {"is_group": is_group_target(clean_target)}
    if draft_only:
        meta["draft_only"] = True
    clean_display = (
        display_name.strip() if isinstance(display_name, str) and display_name.strip() else ""
    )
    if clean_display:
        meta["display_name"] = clean_display
    if approval_metadata:
        for mk, mv in approval_metadata.items():
            if mk not in ("draft_only", "is_group", "display_name", "approved", "approved_at"):
                meta[str(mk)] = mv

    req = OutboundRequest(
        idempotency_key=key,
        target=clean_target,
        body=body,
        metadata=meta,
        source_msg_id=source_msg_id,
        source_server_id=source_server_id,
        reply_to=reply_to,
        account_id=config.wxid if config else "",
    )
    claim_status, existing = active_ledger.claim_for_send_guarded(
        req,
        resolved_policy,
        bypass_approval=bypass_approval,
        draft_only=draft_only,
        require_approval_reason=require_approval_reason,
    )
    if claim_status not in (
        "claimed", "sent", "submitted", "unknown", "staged", "in_flight", "awaiting_approval",
    ):
        _raise_policy_error(claim_status, existing, clean_target)
    if existing is None:
        raise RuntimeError("Missing outbound claim")
    row = existing
    deduplicated = True
    if claim_status == "claimed":
        row, detail = dispatch(
            active_ledger, existing, req, transport,
            circuit_breaker_threshold=resolved_policy.circuit_breaker_threshold,
        )
        deduplicated = False
    elif claim_status == "awaiting_approval":
        detail = existing.get("last_error") or "awaiting human approval"
        deduplicated = bool(existing.get("deduplicated"))
    elif claim_status == "in_flight":
        detail = "delivery in progress"
    else:
        detail = existing.get("last_error") or ("" if claim_status == "sent" else claim_status)

    status = {"sent": "ok", "sending": "pending"}.get(row["state"], row["state"])
    out = {
        "schema": "wechat.core.v1",
        **operation_view(row),
        "status": status,
        "target": clean_target,
        "idempotency_key": key,
        "deduplicated": deduplicated,
        "result": redact_sensitive(detail),
    }
    if status == "staged" or draft_only:
        out["draft_only"] = True
    if status == "awaiting_approval":
        stored_meta: Dict[str, Any] = {}
        raw_stored_meta = row.get("metadata")
        if isinstance(raw_stored_meta, dict):
            stored_meta = raw_stored_meta
        elif isinstance(raw_stored_meta, str) and raw_stored_meta.strip():
            try:
                parsed = json.loads(raw_stored_meta)
                if isinstance(parsed, dict):
                    stored_meta = parsed
            except json.JSONDecodeError:
                pass
        reason_code = stored_meta.get("approval_reason") or require_approval_reason
        if reason_code:
            out["reason_code"] = str(reason_code)
            out["approval_required"] = True
    return out


def approve_and_send(
    idempotency_key: str,
    *,
    config: Optional[Config] = None,
    ledger: Optional[OutboundLedger] = None,
    ledger_path: Optional[Union[Path, str]] = None,
    api_url: Optional[str] = None,
    token: Optional[str] = None,
    policy: Optional[SendSafetyPolicy] = None,
) -> Dict[str, Any]:
    """Send a previously ``awaiting_approval`` outbound record without pre-mutating its state."""
    key = (idempotency_key or "").strip()
    if not key:
        raise ValueError("idempotency_key is required")

    active_ledger = ledger or OutboundLedger(
        resolve_outbound_ledger_path(config=config, ledger_path=ledger_path)
    )
    row = active_ledger.get(key)
    if row is None or (row["account_scope"] or "") != account_scope(config.wxid if config else ""):
        raise ValueError(f"Outbound request '{key}' not found")

    state = row.get("state")
    parsed_meta: Dict[str, Any] = {}
    raw_meta = row.get("metadata")
    if isinstance(raw_meta, dict):
        parsed_meta = raw_meta
    elif isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                parsed_meta = parsed
        except json.JSONDecodeError:
            pass

    if parsed_meta.get("bridge_approval_required"):
        raise SendApprovalRequiredError(
            "Outbound request is awaiting approval in the external send bridge; approve or reject it there instead of resending."
        )

    is_preapproved = False
    if state in (DeliveryState.PENDING.value, DeliveryState.FAILED.value):
        is_preapproved = bool(parsed_meta.get("approved"))

    if state != DeliveryState.AWAITING_APPROVAL.value and not is_preapproved:
        raise SendApprovalRequiredError(
            f"Outbound request '{key}' is in state '{state}', not awaiting_approval"
        )

    return send_text(
        row["target"],
        row["body"],
        idempotency_key=row["idempotency_key"],
        config=config,
        ledger=active_ledger,
        api_url=api_url,
        token=token,
        policy=policy,
        bypass_approval=True,
        draft_only=bool(parsed_meta.get("draft_only")),
        display_name=parsed_meta.get("display_name"),
        source_msg_id=row.get("source_msg_id"),
        source_server_id=row.get("source_server_id"),
        reply_to=row.get("reply_to"),
    )


def resolve_approval(
    adapter: SendAdapterConfig, approval_id: str, *, approve: bool,
    ledger: OutboundLedger | None, account_id: str = "", note: str = "",
    profile: Profile | None = None,
) -> Dict[str, Any]:
    """Fence decisions linked to the local ledger. Remote-only decisions depend on the bridge."""
    import sqlite3

    from chatvault_mcp.bridge_client import (
        BridgeClientError, bridge_send_modes, derive_bridge_base_url, resolve_bridge_approval, validate_send_timeout,
    )
    from chatvault_mcp.reply.receipts import bridge_scope, classify_http, external_id

    approval = external_id(approval_id)
    if not approval:
        raise ValueError("Invalid bridge approval ID")
    derive_bridge_base_url(adapter.api_url or "", require_loopback=True)
    validate_send_timeout(adapter.timeout)
    if profile is not None and ledger is None:
        raise ValueError("Profile decisions require a linked local hold")
    allowed_modes = set()
    if approve:
        allowed_modes = bridge_send_modes(adapter.api_url or "", token=adapter.token, timeout=adapter.timeout)
        if adapter.outbound_mode == "stage":
            allowed_modes.discard("send")
    claim = ledger.claim_bridge_approval(
        approval, account_id=account_id, approve=approve, endpoint_scope=bridge_scope(adapter.api_url or ""), profile=profile,
        allowed_modes=allowed_modes,
    ) if ledger else None
    if not claim and approve and "send" not in allowed_modes:
        raise ValueError("Cannot verify real send capability for an unlinked approval")
    response: dict[str, Any] = {}
    error = ""
    state = "unknown"
    try:
        if approve and profile is not None:
            if not claim:
                raise ValueError("Profile decisions require a linked local hold")
            stamp = json.loads(claim["metadata"])["connection_stamp"]
            profile.check_approval(account_id, claim["target"], stamp)
        response = resolve_bridge_approval(
            adapter.api_url or "", approval, approve=approve, token=adapter.token, note=note, timeout=adapter.timeout,
        )
        echoed = response.get("approval", {})
        if (
            not isinstance(echoed, dict)
            or str(echoed.get("id", approval)) != approval
            or str(response.get("approval_id", approval)) != approval
        ):
            raise ValueError("Mismatched bridge approval ID")
        if claim:
            request = OutboundRequest(
                claim["idempotency_key"], claim["target"], claim["body"],
                metadata=json.loads(claim["metadata"] or "{}"), operation_id=claim["operation_id"],
            )
            if echo_conflict(request, response):
                raise ValueError("Mismatched bridge approval request")
        raw = str(response.get("state") or "").strip().lower()
        # An echoed ID identifies this decision. It is not a request for a new approval.
        decision = {"status": "ok", **response}
        decision.pop("approval_id", None)
        http_status = response.get("http_status", 200)
        classified = classify_http(decision, http_status)
        if approve and raw in ("unknown", "submitted", "sent", "staged"):
            state = classified.state.value
            if state not in ("unknown", "submitted", "sent", "staged"):
                raise ValueError("Inconsistent bridge approval receipt")
        elif (
            not approve and raw == "rejected" and decision["status"] == "ok" and http_status != 202
            and classified.state == DeliveryState.REJECTED
        ):
            state = "rejected"
        else:
            raise ValueError("Unrecognized bridge decision receipt")
    except (BridgeClientError, ValueError, OSError) as exc:
        state = "unknown"
        error = redact_sensitive(str(exc))[:300]

    reconciled = {
        "matched_count": 0, "updated_keys": [], "state": state, "approval_id": approval,
        "ledger_exists": ledger is not None,
    }
    if ledger:
        try:
            reconciled = ledger.reconcile_bridge_approval(
                approval, delivery_state=state, reason=note, account_id=account_id,
                server_message_id=response.get("server_id") if not error else None,
                adapter_operation_id=response.get("operation_id") if not error else None,
                attempt_id=claim["attempt_id"] if claim else "",
            )
            if claim and not reconciled["matched_count"]:
                raise ValueError("Approval claim changed before receipt was saved")
            state = reconciled["state"]
        except (sqlite3.Error, ValueError, OSError) as exc:
            error = redact_sensitive(str(exc))[:300]
            reconciled["reconciled"] = False
    if error:
        reconciled.update(error=error, hint="Inspect the bridge and local receipt. Do not repeat the decision.")
    return {
        "status": "partial" if error else (state if state in ("unknown", "submitted") else "ok"),
        "approval_id": approval,
        "bridge": {"state": state, "approval_id": approval},
        "ledger_reconciled": reconciled, "retry_unknown": False,
    }

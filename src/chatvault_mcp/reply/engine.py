# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License, version 3 or later.

"""Auto-reply engine: ingest inbound -> match rules -> enqueue -> deliver."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Dict, Iterable, Optional, TYPE_CHECKING

from chatvault_mcp.reply.dispatch import dispatch, profile_access
from chatvault_mcp.reply.ledger import OutboundLedger
from chatvault_mcp.reply.receipts import server_id
from chatvault_mcp.reply.models import (
    DeliveryState,
    IncomingMessage,
    OutboundRequest,
    SendResult,
)
from chatvault_mcp.reply.rules import RuleSet
from chatvault_mcp.reply.sources import MessageSource
from chatvault_mcp.reply.transport import NoopTransport, SendTransport
from chatvault_mcp.send_policy import SendSafetyPolicy, compute_reply_jitter

if TYPE_CHECKING:
    from chatvault_mcp.companion.profile import Profile

logger = logging.getLogger("chatvault_mcp.reply.engine")

_TEXT_TYPE = 1
_DEFER_STATUSES = frozenset({"paused", "rate_limited", "quota_exceeded", "quiet_hours"})
_BLOCK_STATUSES = frozenset({"target_blocked", "group_disabled", "not_allowlisted", "content_blocked", "conflict"})


class ReplyEngine:
    """Turns inbound text into idempotent outbound replies and delivers them."""

    def __init__(
        self,
        ledger: OutboundLedger,
        ruleset: RuleSet,
        self_wxid: str,
        transport: Optional[SendTransport] = None,
        source: Optional[MessageSource] = None,
        max_delivery_per_flush: int = 100,
        resolve_display_name: Optional[Callable[[str], str]] = None,
        allow_empty_self_wxid: bool = False,
        policy: Optional[SendSafetyPolicy] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        *,
        profile: Profile | None = None,
    ):
        self.ledger = ledger
        self.ruleset = ruleset
        self.self_wxid = (self_wxid or "").strip()
        self.allow_empty_self_wxid = bool(allow_empty_self_wxid)
        self.transport = transport or NoopTransport()
        self.source = source
        self.max_delivery_per_flush = max(1, int(max_delivery_per_flush))
        self.resolve_display_name = resolve_display_name
        self.policy = policy
        self.sleep_fn = sleep_fn
        self.profile = profile

    @staticmethod
    def idempotency_key(msg: IncomingMessage) -> str:
        return f"reply:{msg.session}:{msg.msg_id}"

    def _display_name(self, session: str, override: Optional[str]) -> str:
        """Resolve the UI-facing chat name used for search-style transports."""
        if override:
            return override
        if self.resolve_display_name:
            try:
                name = self.resolve_display_name(session)
                if name:
                    return name
            except Exception as e:
                logger.debug("Display name resolution failed (%s)", type(e).__name__)
        return session

    def ingest(self, messages: Iterable[IncomingMessage]) -> Dict[str, int]:
        if not self.self_wxid and not self.allow_empty_self_wxid:
            raise ValueError(
                "self_wxid is required to prevent auto-reply self-loops; configure wxid or pass allow_empty_self_wxid=True"
            )
        stats = {
            "seen": 0,
            "skipped_self": 0,
            "skipped_non_text": 0,
            "skipped_invalid": 0,
            "skipped_no_match": 0,
            "queued": 0,
            "duplicates": 0,
        }
        if self.profile is not None:
            stats["skipped_scope"] = 0
        for msg in messages:
            stats["seen"] += 1
            if msg.msg_id <= 0:
                stats["skipped_invalid"] += 1
                continue
            if not msg.sender_wxid or msg.sender_wxid == self.self_wxid:
                stats["skipped_self"] += 1
                continue
            if msg.msg_type != _TEXT_TYPE:
                stats["skipped_non_text"] += 1
                continue
            grant = {}
            if self.profile is not None:
                from chatvault_mcp.companion.profile import ConnectionProblem

                try:
                    grant["connection_stamp"] = self.profile.queue_stamp(self.self_wxid, msg.session)
                except ConnectionProblem:
                    stats["skipped_scope"] += 1
                    continue
            match = self.ruleset.match(msg)
            if match is None:
                stats["skipped_no_match"] += 1
                continue
            source_id = server_id(msg.raw.get("server_id"))
            req = OutboundRequest(
                idempotency_key=self.idempotency_key(msg),
                target=msg.session,
                body=match.body,
                source_msg_id=msg.msg_id,
                account_id=self.self_wxid,
                source_server_id=source_id,
                reply_to=(source_id or str(msg.msg_id)) if match.rule.reply_quote else None,
                metadata={
                    **grant,
                    "rule": match.rule.name,
                    "display_name": self._display_name(msg.session, match.rule.target_name),
                },
            )
            if self.ledger.enqueue(req):
                stats["queued"] += 1
            else:
                stats["duplicates"] += 1
        return stats

    @staticmethod
    def _parse_metadata(raw_meta: Any) -> Dict[str, Any]:
        if isinstance(raw_meta, dict):
            return raw_meta
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return {}

    def _deliver_one(
        self, req: OutboundRequest, row: dict[str, Any], stats: Dict[str, int], *, cb_threshold: int = 0
    ) -> DeliveryState:
        saved, detail = dispatch(
            self.ledger,
            row,
            req,
            self.transport,
            circuit_breaker_threshold=cb_threshold,
            profile=self.profile,
            from_queue=True,
        )
        state = DeliveryState(saved["state"])
        if state == DeliveryState.PENDING:
            stats["deferred"] = stats.get("deferred", 0) + 1
            if detail == "queue_paused":
                stats["paused"] = 1
            else:
                stats["scope_held"] = stats.get("scope_held", 0) + 1
            return state
        stats["attempted"] += 1
        stats[state.value] = stats.get(state.value, 0) + 1
        return state

    def _candidates(self, stats: Dict[str, int]) -> list[OutboundRequest]:
        candidates = []
        for row in self.ledger.iter_deliverable(max(100, self.max_delivery_per_flush), account_id=self.self_wxid):
            meta = self._parse_metadata(row.get("metadata"))
            req = OutboundRequest(
                idempotency_key=row["idempotency_key"],
                target=row["target"],
                body=row["body"],
                source_msg_id=row.get("source_msg_id"),
                reply_to=row.get("reply_to"),
                account_id=self.self_wxid,
                source_server_id=row.get("source_server_id"),
                metadata=meta,
            )
            access = profile_access(req, self.profile)
            if access == "revoked":
                saved = self.ledger.record_result(
                    req.idempotency_key,
                    SendResult(DeliveryState.REJECTED, "permission_revoked", "permission_revoked", "before_dispatch"),
                    count_failure=False,
                    queued_only=True,
                )
                if saved["state"] == "rejected":
                    stats["scope_revoked"] += 1
            elif access == "held":
                stats["scope_held"] = stats.get("scope_held", 0) + 1
            else:
                candidates.append(req)
                if len(candidates) == self.max_delivery_per_flush:
                    break
        return candidates

    def flush(self) -> Dict[str, int]:
        stats = {"paused": int(self.ledger.is_paused()), "attempted": 0, "sent": 0, "unwired": 0, "failed": 0}
        if self.policy is not None:
            stats.update({"deferred": 0, "awaiting_approval": 0, "blocked": 0})
        if self.profile is not None:
            stats.update(scope_held=0, scope_revoked=0)
        if stats["paused"]:
            return stats
        # Claim immediately before each call. A crash must not strand later, untouched rows.
        candidates = self._candidates(stats)
        need_jitter = False
        for idx, req in enumerate(candidates):
            if self.policy is None:
                status, claimed = self.ledger.claim_for_send(req, queued_only=True)
                if status == "claimed" and claimed:
                    self._deliver_one(req, claimed, stats)
                continue
            if need_jitter:
                jitter = compute_reply_jitter(self.policy, req.body)
                if jitter > 0.0:
                    self.sleep_fn(jitter)
                need_jitter = False

            bypass_approval = bool(req.metadata.get("approved"))
            claim_status, info = self.ledger.claim_for_send_guarded(
                req,
                self.policy,
                bypass_approval=bypass_approval,
                queued_only=True,
            )
            if claim_status == "content_blocked" and (info or {}).get("code") in (
                "duplicate_body",
                "broadcast_dedupe",
            ):
                # This new item has never been dispatched. Only its eligibility window is blocked.
                stats["deferred"] += 1
                continue
            if claim_status in _DEFER_STATUSES:
                code = str((info or {}).get("code") or "")
                is_target_scoped = (claim_status == "rate_limited" and code == "min_target_interval") or (
                    claim_status == "quiet_hours" and self.policy.quiet_hours_exempt_self
                )
                if is_target_scoped:
                    stats["deferred"] += 1
                    continue
                if claim_status == "paused":
                    stats["paused"] = 1
                stats["deferred"] += len(candidates) - idx
                break
            if claim_status == "awaiting_approval":
                stats["awaiting_approval"] += 1
                continue
            if claim_status in ("sent", "in_flight", "rejected"):
                continue
            if claim_status in _BLOCK_STATUSES:
                reason = str((info or {}).get("reason") or claim_status)
                self.ledger.record_result(
                    req.idempotency_key,
                    SendResult(DeliveryState.FAILED, reason, "policy_blocked", "before_dispatch"),
                    count_failure=False,
                    queued_only=True,
                )
                stats["blocked"] += 1
                stats["failed"] += 1
                continue
            if claim_status != "claimed" or not info:
                continue

            outcome_state = self._deliver_one(req, info, stats, cb_threshold=self.policy.circuit_breaker_threshold)
            if outcome_state in (DeliveryState.SENT, DeliveryState.SUBMITTED):
                need_jitter = True
            elif self.ledger.is_paused():
                # Circuit breaker just tripped on this failure: defer remaining rows cleanly
                stats["paused"] = 1
                remaining = len(candidates) - idx - 1
                if remaining > 0:
                    stats["deferred"] += remaining
                break
        return stats

    def run_once(self) -> Dict[str, int]:
        stats: Dict[str, int] = {}
        if self.source is not None:
            ingest = self.ingest(self.source.poll())
            stats.update({f"in_{k}": v for k, v in ingest.items()})
        else:
            stats["in_seen"] = 0
        stats.update({f"out_{k}": v for k, v in self.flush().items()})
        return stats

    def counts(self) -> Dict[str, int]:
        return self.ledger.counts()

    def pause(self) -> None:
        self.ledger.set_paused(True)

    def resume(self) -> None:
        self.ledger.set_paused(False)

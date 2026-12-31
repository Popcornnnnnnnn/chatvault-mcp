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

"""SSRF-hardened loopback HTTP client for inspecting and managing wechat-send-bridge."""
from __future__ import annotations

import http.client
import ipaddress
import json
import math
import re
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request

from chatvault_mcp.privacy import redact_data, redact_sensitive

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_RESPONSE_BYTES = 1_048_576
_APPROVAL_FILTERS = frozenset({"pending", "approved", "rejected", "all"})
_ILINK_SENDER_FILTERS = frozenset({"all", "pending", "approved", "blocked"})


class BridgeClientError(RuntimeError):
    """Raised when a loopback bridge control/status request fails."""


def validate_send_timeout(timeout: float) -> float:
    value = float(timeout)
    if isinstance(timeout, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError("Send timeout must be finite and positive")
    return value


def read_adapter_response(response: http.client.HTTPResponse) -> bytes:
    raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise BridgeClientError(f"Bridge response exceeded {_MAX_RESPONSE_BYTES} bytes limit")
    # HTTPResponse.read(size) can return a valid JSON prefix on premature EOF.
    remaining = getattr(response, "length", None)
    if isinstance(remaining, int) and remaining > 0:
        raise BridgeClientError("Incomplete bridge response")
    return raw


def response_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """An ambiguous JSON acknowledgement cannot establish the outcome of a write."""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return data


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "redirect blocked",
            headers,
            fp,
        )


def _scrub_secret_text(text: str, *, extra_secret: Optional[str] = None) -> str:
    out = str(text or "")
    if extra_secret:
        if len(extra_secret) >= 4:
            out = out.replace(extra_secret, "[REDACTED_TOKEN]")
        else:
            out = re.sub(
                rf"(?<![A-Za-z0-9]){re.escape(extra_secret)}(?![A-Za-z0-9])",
                "[REDACTED_TOKEN]",
                out,
            )
    return redact_sensitive(out)


def _validate_http_url(url: str, *, label: str, loopback_only: bool) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise ValueError(f"{label} must be non-empty")
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{label} must use http or https, got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"{label} must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label} must not contain query or fragment")

    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"{label} missing host")
    if host == "::1" and not parsed.netloc.lower().startswith("[::1]"):
        raise ValueError(f"{label} IPv6 loopback host must be bracketed as [::1]")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid port in {label}") from exc
    if port is not None and (port <= 0 or port > 65535):
        raise ValueError(f"invalid port in {label}: {port}")

    if loopback_only and host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"{label} host rejected for loopback control: only 127.0.0.1, localhost, or [::1] are permitted"
        )
    if not loopback_only and scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"{label} requires https:// for non-loopback hosts (got {host!r})"
        )
    if not loopback_only and host not in _LOOPBACK_HOSTS:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None and (
            ip.is_private
            or ip.is_link_local
            or ip.is_loopback
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValueError(
                f"{label} private or link-local IP rejected for remote HTTPS ({host!r})"
            )
    return raw.rstrip("/")


def validate_outbound_url(url: str) -> str:
    """Validate an outbound send URL (`http://` only on loopback; `https://` allowed remotely)."""
    return _validate_http_url(url, label="send_api_url", loopback_only=False)


def derive_bridge_base_url(send_api_url: str, *, require_loopback: bool = True) -> str:
    """Strip `/send` or `/send_private_msg` suffix and enforce loopback policy when required."""
    cleaned = _validate_http_url(
        send_api_url,
        label="send_api_url",
        loopback_only=require_loopback,
    )
    parsed = urllib.parse.urlsplit(cleaned)
    path = parsed.path.rstrip("/")
    for suffix in ("/send_private_msg", "/send"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    base = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, path, "", ""))
    return base.rstrip("/")


def _build_safe_opener() -> urllib.request.OpenerDirector:
    # Disable ambient HTTP(S)_PROXY env vars and block all 3xx redirects.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )


def _request_loopback_json(
    send_api_url: str,
    rel_path: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
    timeout: float = 5.0,
    include_http_status: bool = False,
) -> Any:
    base_url = derive_bridge_base_url(send_api_url, require_loopback=True)
    target_url = base_url + rel_path
    body_bytes: Optional[bytes] = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(target_url, data=body_bytes, headers=headers, method=method)
    opener = _build_safe_opener()
    try:
        with opener.open(req, timeout=validate_send_timeout(timeout)) as resp:
            raw = read_adapter_response(resp)
            text = raw.decode("utf-8").strip()
            data = json.loads(text, object_pairs_hook=response_object) if text else {}
            if include_http_status and isinstance(data, dict):
                # Bind the result to the actual status, even if the body claims another code.
                data["http_status"] = resp.status
            return data
    except urllib.error.HTTPError as err:
        # Error bodies and reason phrases may echo private messages or labels.
        with err:
            reason = "redirect blocked" if 300 <= err.code < 400 else "bridge request failed"
            raise BridgeClientError(f"HTTP {err.code}: {reason}") from None
    except BridgeClientError:
        raise
    except (OSError, http.client.HTTPException, ValueError, RecursionError, OverflowError) as exc:
        raise BridgeClientError(f"Bridge request failed ({type(exc).__name__})") from None


def fetch_bridge_status(
    send_api_url: str,
    *,
    token: Optional[str] = None,
    timeout: float = 1.5,
) -> Dict[str, Any]:
    """Probe loopback bridge `GET /status`; returns non-raising status dict."""
    try:
        base_url = derive_bridge_base_url(send_api_url, require_loopback=True)
    except ValueError as exc:
        return {
            "reachable": False,
            "base_url": "",
            "error": _scrub_secret_text(str(exc), extra_secret=token),
        }

    try:
        data = _request_loopback_json(
            send_api_url,
            "/status",
            method="GET",
            token=token,
            timeout=timeout,
            include_http_status=True,
        )
    except BridgeClientError as exc:
        return {
            "reachable": False,
            "base_url": base_url,
            "error": str(exc),
        }

    if (
        not isinstance(data, dict)
        or data.pop("http_status", None) != 200
        or data.get("success", True) is not True
        or data.get("error")
        or data.get("status") in ("error", "failed")
    ):
        return {
            "reachable": False,
            "base_url": base_url,
            "error": "Unexpected /status response from bridge",
        }

    return {
        "reachable": True,
        "base_url": base_url,
        "transport": str(data.get("transport") or "unknown"),
        "send_mode": data.get("send_mode") if data.get("send_mode") in ("stage", "send") else "unknown",
        "paused": bool(data.get("paused", False)),
        "paused_reason": data.get("paused_reason"),
        "consecutive_failures": int(data.get("consecutive_failures") or 0),
        "pending_approvals": int(data.get("pending_approvals") or 0),
        "ilink_pending": int(data.get("ilink_pending") or 0),
        "ilink_authenticated": bool(data.get("ilink_authenticated", False)),
        "ilink_poller_running": bool(data.get("ilink_poller_running", False)),
        "supports_stage": data.get("supports_stage") is True,
        "raw": redact_data(data),
    }


def bridge_send_modes(send_api_url: str, *, token: str | None, timeout: float) -> set[str]:
    """Only a positive, current bridge declaration authorizes a write."""
    try:
        status = fetch_bridge_status(send_api_url, token=token, timeout=timeout)
    except (TypeError, ValueError, OverflowError):
        # Malformed status counters must not turn a preflight into a possible delivery.
        return set()
    mode = status.get("send_mode")
    if status.get("reachable") is not True or status.get("paused") or mode not in ("stage", "send"):
        return set()
    modes = {"send"} if mode == "send" else set()
    if status.get("supports_stage") is True:
        modes.add("stage")
    return modes


def list_bridge_approvals(
    send_api_url: str,
    *,
    status: str = "pending",
    token: Optional[str] = None,
    timeout: float = 5.0,
) -> List[Dict[str, Any]]:
    """List manual approvals from loopback bridge `GET /approvals`."""
    norm = str(status or "pending").strip().lower()
    if norm not in _APPROVAL_FILTERS:
        raise ValueError(
            f"Unsupported approval status filter: {status!r} (expected one of {sorted(_APPROVAL_FILTERS)})"
        )
    data = _request_loopback_json(
        send_api_url,
        f"/approvals?status={urllib.parse.quote(norm)}",
        method="GET",
        token=token,
        timeout=timeout,
    )
    if not isinstance(data, list):
        raise BridgeClientError("Expected JSON list from bridge /approvals")
    return [dict(item) for item in data if isinstance(item, dict)]


def resolve_bridge_approval(
    send_api_url: str,
    approval_id: str,
    *,
    approve: bool,
    note: str = "",
    token: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Approve or reject a bridge manual approval (`POST /approve` or `POST /reject`)."""
    clean_id = str(approval_id or "").strip()
    if not clean_id:
        raise ValueError("approval_id is required")
    path = "/approve" if approve else "/reject"
    payload: Dict[str, Any] = {"id": clean_id}
    if not approve and note:
        payload["note"] = str(note)
    data = _request_loopback_json(
        send_api_url,
        path,
        method="POST",
        payload=payload,
        token=token,
        timeout=timeout,
        include_http_status=True,
    )
    if not isinstance(data, dict):
        raise BridgeClientError(f"Expected JSON object from bridge {path}")
    return data


def list_ilink_senders(
    send_api_url: str,
    *,
    status: str = "all",
    token: Optional[str] = None,
    timeout: float = 5.0,
) -> List[Dict[str, Any]]:
    """List quarantined/approved/blocked iLink senders from `GET /ilink/pending`."""
    norm = str(status or "all").strip().lower()
    if norm not in _ILINK_SENDER_FILTERS:
        raise ValueError(
            f"Unsupported iLink sender status filter: {status!r} (expected one of {sorted(_ILINK_SENDER_FILTERS)})"
        )
    data = _request_loopback_json(
        send_api_url,
        f"/ilink/pending?status={urllib.parse.quote(norm)}",
        method="GET",
        token=token,
        timeout=timeout,
    )
    if not isinstance(data, list):
        raise BridgeClientError("Expected JSON list from bridge /ilink/pending")
    return [dict(item) for item in data if isinstance(item, dict)]


def resolve_ilink_sender(
    send_api_url: str,
    sender_id: str,
    *,
    approve: bool,
    display_name: str = "",
    token: Optional[str] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Approve or block a quarantined iLink sender on localhost bridge."""
    clean_sender = sender_id.strip() if isinstance(sender_id, str) else ""
    if not clean_sender or not clean_sender.isprintable() or " " in clean_sender:
        raise ValueError("A single sender_id is required")
    path = "/ilink/approve" if approve else "/ilink/reject"
    payload: Dict[str, Any] = {"sender_id": clean_sender}
    if approve and display_name:
        payload["display_name"] = str(display_name)
    try:
        data = _request_loopback_json(
            send_api_url,
            path,
            method="POST",
            payload=payload,
            token=token,
            timeout=timeout,
            include_http_status=True,
        )
    except BridgeClientError as exc:
        raise BridgeClientError(f"{exc}. Check the sender list before repeating this decision.") from None
    sender = data.get("sender") if isinstance(data, dict) else None
    if (
        not isinstance(sender, dict)
        or data.get("http_status") != 200
        or data.get("status") != "ok"
        or data.get("success", True) is not True
        or data.get("error")
        or data.get("sender_id", clean_sender) != clean_sender
        or sender.get("sender_id") != clean_sender
        or sender.get("status") != ("approved" if approve else "blocked")
    ):
        raise BridgeClientError("iLink decision unconfirmed. Check the sender list before repeating this decision.")
    data.pop("http_status")
    return data

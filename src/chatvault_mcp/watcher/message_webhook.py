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

"""Durable new-message webhook dispatcher for decrypted WeChat snapshots."""
from __future__ import annotations

from collections.abc import Mapping
import datetime
import hashlib
import hmac
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.embeddings import _NoRedirectHandler
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.private_files import (
    _reject_path_symlinks,
    cross_process_file_lock,
    open_private_input,
    private_output,
)

logger = logging.getLogger("chatvault_mcp.watcher.message_webhook")

WEBHOOK_SCHEMA = "wechat.core.message-webhook.v1"
STATE_SCHEMA = "wechat.core.message-webhook-state.v1"
WEBHOOK_EVENT = "message.created"
_MAX_SESSIONS = 10_000
_PAGE_SIZE = 1_000
_MESSAGES_PER_SESSION = 500
_MAX_MESSAGES_PER_SESSION_PER_POLL = 5_000


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _message_position(message: Mapping[str, Any]) -> Tuple[int, int, int, int, str]:
    return (
        _as_int(message.get("create_time")),
        _as_int(message.get("sort_seq")),
        _as_int(message.get("local_id")),
        _as_int(message.get("server_id")),
        str(message.get("shard") or "main"),
    )


def _cursor_to_position(cursor: Optional[Mapping[str, Any]]) -> Tuple[int, int, int, int, str]:
    if not isinstance(cursor, Mapping):
        return (0, 0, 0, 0, "")
    return (
        _as_int(cursor.get("create_time")),
        _as_int(cursor.get("sort_seq")),
        _as_int(cursor.get("local_id")),
        _as_int(cursor.get("server_id")),
        str(cursor.get("shard") or ""),
    )


def _position_to_cursor(message: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "create_time": _as_int(message.get("create_time")),
        "sort_seq": _as_int(message.get("sort_seq")),
        "local_id": _as_int(message.get("local_id")),
        "server_id": _as_int(message.get("server_id")),
        "shard": str(message.get("shard") or "main"),
    }


def _utc_iso(timestamp: Optional[int] = None) -> str:
    value = time.time() if timestamp is None else float(timestamp)
    return (
        datetime.datetime.fromtimestamp(value, tz=datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


class MessageWebhookDispatcher:
    """Deliver each newly synced decrypted message as a signed JSON webhook."""

    def __init__(
        self,
        reader: Any,
        url: str,
        *,
        wxid: str = "",
        token: Optional[str] = None,
        secret: Optional[str] = None,
        timeout_seconds: float = 10.0,
        include_self: bool = True,
        include_raw_content: bool = False,
        privacy_policy: Optional[PrivacyPolicy] = None,
        state_path: Optional[Path] = None,
        transport: Optional[Callable[[urllib.request.Request, float], int]] = None,
        account_label: Optional[str] = None,
    ) -> None:
        cleaned_url = str(url or "").strip()
        if not cleaned_url:
            raise ValueError("Webhook URL cannot be empty")
        self.reader = reader
        self.url = cleaned_url
        self.wxid = str(wxid or "").strip()
        self.account_label = str(account_label or self.wxid or "wechat").strip()
        self.token = str(token).strip() if token else None
        self.secret = str(secret).strip() if secret else None
        self.timeout_seconds = min(max(float(timeout_seconds), 0.1), 120.0)
        self.include_self = bool(include_self)
        self.include_raw_content = bool(include_raw_content)
        self.privacy_policy = privacy_policy or PrivacyPolicy()
        self._state_lock = threading.RLock()

        if state_path is None:
            runtime_dir = getattr(getattr(reader, "config", None), "runtime_dir", None)
            base = Path(runtime_dir) if runtime_dir else Path(getattr(reader, "db_dir", "."))
            state_path = base / "message-webhook-state.json"
        candidate_state = Path(state_path).expanduser()
        _reject_path_symlinks(candidate_state, check_leaf=True)
        self.state_path = candidate_state
        self._transport = transport

    @classmethod
    def from_config(cls, reader: Any, config: Any) -> Optional["MessageWebhookDispatcher"]:
        url = getattr(config, "webhook_url", None)
        if not url:
            return None
        return cls(
            reader,
            str(url),
            wxid=str(getattr(config, "wxid", "") or ""),
            token=getattr(config, "webhook_token", None),
            secret=getattr(config, "webhook_secret", None),
            timeout_seconds=float(getattr(config, "webhook_timeout_seconds", 10.0) or 10.0),
            include_self=bool(getattr(config, "webhook_include_self", True)),
            include_raw_content=bool(getattr(config, "webhook_include_raw_content", False)),
            privacy_policy=PrivacyPolicy.from_env_and_config(config),
            state_path=Path(getattr(config, "runtime_dir")) / "message-webhook-state.json"
            if getattr(config, "runtime_dir", None)
            else None,
        )

    def _default_transport(self, request: urllib.request.Request, timeout: float) -> int:
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            try:
                response.read(1024 * 1024)
            except Exception:
                pass
            return int(getattr(response, "status", response.getcode()))

    def _load_state(self) -> Dict[str, Any]:
        if not self.state_path.is_file():
            return {}
        try:
            with open_private_input(self.state_path, require_owner=False) as handle:
                payload = json.load(handle)
            return payload if isinstance(payload, dict) else {}
        except Exception as exc:
            logger.warning(
                "Ignoring unreadable message webhook state (%s)",
                type(exc).__name__,
            )
            return {}

    def _save_state(self, state: Mapping[str, Any]) -> None:
        payload = dict(state)
        payload["schema"] = STATE_SCHEMA
        payload["updated_at"] = int(time.time())
        with private_output(self.state_path, "w", replace=True) as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    def _load_chats(self) -> List[Dict[str, Any]]:
        chats: List[Dict[str, Any]] = []
        seen: set[str] = set()
        offset = 0
        while len(chats) < _MAX_SESSIONS:
            batch = self.reader.list_chats(limit=_PAGE_SIZE, offset=offset)
            if not batch:
                break
            for raw in batch:
                if not isinstance(raw, Mapping):
                    continue
                chat = dict(raw)
                username = str(chat.get("username") or "").strip()
                if not username or username in seen:
                    continue
                seen.add(username)
                chats.append(chat)
            if len(batch) < _PAGE_SIZE:
                break
            offset += len(batch)
        return chats

    def _latest_cursor(self, username: str, chat: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            response = self.reader.get_messages(
                username, limit=1, latest=True, compact=False
            )
            messages = list(response.get("messages") or []) if isinstance(response, Mapping) else []
            if messages:
                return _position_to_cursor(messages[-1])
        except Exception as exc:
            logger.debug(
                "Unable to seed webhook cursor for one session (%s)",
                type(exc).__name__,
            )
        return {
            "create_time": _as_int(chat.get("last_timestamp")),
            "sort_seq": 0,
            "local_id": 0,
            "server_id": 0,
            "shard": "",
        }

    def _seed_state(self, chats: List[Dict[str, Any]]) -> Dict[str, Any]:
        now_ts = int(time.time())
        state = {
            "initialized": True,
            "started_at": now_ts,
            "cursors": {},
        }
        for chat in chats:
            username = str(chat.get("username") or "").strip()
            if not username:
                continue
            state["cursors"][username] = self._latest_cursor(username, chat)
        self._save_state(state)
        return {
            "schema": WEBHOOK_SCHEMA,
            "seeded": True,
            "scanned_sessions": len(chats),
            "delivered": 0,
            "failed": 0,
            "skipped": 0,
            "pending": 0,
        }

    def _fetch_new_messages(
        self,
        username: str,
        chat: Mapping[str, Any],
        cursor: Mapping[str, Any],
    ) -> List[Dict[str, Any]]:
        cursor_pos = _cursor_to_position(cursor)
        cursor_ct = max(0, cursor_pos[0])
        messages: List[Dict[str, Any]] = []
        offset = 0
        while offset < _MAX_MESSAGES_PER_SESSION_PER_POLL:
            response = self.reader.get_messages(
                username,
                since_time=cursor_ct,
                limit=_MESSAGES_PER_SESSION,
                offset=offset,
                order="asc",
                compact=False,
            )
            page = list(response.get("messages") or []) if isinstance(response, Mapping) else []
            if not page:
                break
            for raw in page:
                if not isinstance(raw, Mapping):
                    continue
                message = dict(raw)
                if _message_position(message) <= cursor_pos:
                    continue
                message["session"] = username
                message["session_display_name"] = str(
                    chat.get("display_name") or chat.get("session_display_name") or username
                ).strip() or username
                message["is_group"] = bool(chat.get("is_group")) or username.lower().endswith(
                    ("@chatroom", "@im.chatroom")
                )
                messages.append(message)
            if len(page) < _MESSAGES_PER_SESSION:
                break
            offset += len(page)
        return messages

    def _filter_message(
        self,
        message: Dict[str, Any],
        meta_map: Mapping[str, Mapping[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if self.privacy_policy.is_empty:
            return message
        return self.privacy_policy.filter_message(message, session_meta_map=meta_map)

    def _build_payload(
        self,
        message: Mapping[str, Any],
        *,
        event_id: str,
    ) -> Dict[str, Any]:
        raw_content = str(message.get("content") or "")
        base_type = _as_int(message.get("type"))
        sub_type = _as_int(message.get("sub_type"))
        sender_wxid = str(message.get("sender_wxid") or "")
        formatted = format_message_for_agent(
            raw_content,
            base_type,
            sub_type,
            sender_wxid=sender_wxid,
            max_chars=4_000,
        )
        create_time = _as_int(message.get("create_time"))
        out_message: Dict[str, Any] = {
            "session": str(message.get("session") or ""),
            "session_display_name": str(message.get("session_display_name") or ""),
            "is_group": bool(message.get("is_group")),
            "sender": str(message.get("sender") or ""),
            "sender_wxid": sender_wxid,
            "local_id": _as_int(message.get("local_id")),
            "server_id": _as_int(message.get("server_id")),
            "type": base_type,
            "sub_type": sub_type,
            "type_name": str(message.get("type_name") or ""),
            "create_time": create_time,
            "time": message.get("time"),
            "shard": str(message.get("shard") or "main"),
            "content": formatted.get("text", ""),
            "content_kind": formatted.get("kind", "unknown"),
            "is_compact_summary": bool(formatted.get("is_compact_summary")),
            "is_mini_program": formatted.get("kind") == "mini_program",
        }
        for key in (
            "quoted",
            "title",
            "url",
            "file_name",
            "file_size",
            "duration_sec",
            "app_name",
            "location",
            "mini_program",
        ):
            if key in formatted:
                out_message[key] = formatted[key]
        if self.include_raw_content:
            out_message["raw_content"] = raw_content

        return {
            "schema": WEBHOOK_SCHEMA,
            "event": WEBHOOK_EVENT,
            "event_id": event_id,
            "occurred_at": _utc_iso(create_time or None),
            "account": {"wxid": self.wxid or self.account_label},
            "message": out_message,
        }

    @staticmethod
    def _event_id(account: str, message: Mapping[str, Any]) -> str:
        identity = "|".join(
            (
                account,
                str(message.get("session") or ""),
                str(message.get("shard") or "main"),
                str(_as_int(message.get("local_id"))),
                str(_as_int(message.get("server_id"))),
                str(_as_int(message.get("create_time"))),
            )
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _post(self, payload: Mapping[str, Any], event_id: str) -> bool:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": "chatvault-mcp/message-webhook",
            "X-WeChat-Webhook-Event": WEBHOOK_EVENT,
            "X-WeChat-Webhook-Delivery": event_id,
            "X-WeChat-Webhook-Timestamp": timestamp,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.secret:
            signed = f"{timestamp}.".encode("utf-8") + body
            signature = hmac.new(
                self.secret.encode("utf-8"), signed, hashlib.sha256
            ).hexdigest()
            headers["X-WeChat-Webhook-Signature"] = f"sha256={signature}"

        request = urllib.request.Request(self.url, data=body, method="POST", headers=headers)
        try:
            status = int(
                (self._transport or self._default_transport)(request, self.timeout_seconds)
            )
        except Exception as exc:
            logger.warning(
                "Message webhook delivery failed for %s (%s)",
                event_id[:12],
                type(exc).__name__,
            )
            return False
        if not 200 <= status < 300:
            logger.warning(
                "Message webhook returned HTTP %s for %s",
                status,
                event_id[:12],
            )
            return False
        return True

    def _deliver_new(self, state: Dict[str, Any], chats: List[Dict[str, Any]]) -> Dict[str, Any]:
        cursors: Dict[str, Any] = state.setdefault("cursors", {})
        if not isinstance(cursors, dict):
            cursors = {}
            state["cursors"] = cursors
        cursors_before = json.dumps(cursors, ensure_ascii=False, sort_keys=True)
        started_at = max(0, _as_int(state.get("started_at"), int(time.time())))
        now_ts = int(time.time())
        meta_map = {
            str(chat.get("username") or ""): chat
            for chat in chats
            if str(chat.get("username") or "").strip()
        }

        candidate_messages: List[Dict[str, Any]] = []
        for chat in chats:
            username = str(chat.get("username") or "").strip()
            if not username:
                continue
            cursor = cursors.get(username)
            if not isinstance(cursor, Mapping):
                cursor = {
                    "create_time": max(0, started_at - 1),
                    "sort_seq": -1,
                    "local_id": -1,
                    "server_id": -1,
                    "shard": "",
                }
                cursors[username] = cursor
            cursor_ct = _cursor_to_position(cursor)[0]
            last_ts = _as_int(chat.get("last_timestamp"))
            if last_ts:
                if last_ts < cursor_ct:
                    continue
                if last_ts == cursor_ct and last_ts < now_ts - 2:
                    continue
            try:
                candidate_messages.extend(self._fetch_new_messages(username, chat, cursor))
            except Exception as exc:
                logger.debug(
                    "Unable to poll one session for message webhook (%s)",
                    type(exc).__name__,
                )

        candidate_messages.sort(
            key=lambda msg: (
                _as_int(msg.get("create_time")),
                str(msg.get("session") or ""),
                _as_int(msg.get("sort_seq")),
                _as_int(msg.get("local_id")),
                _as_int(msg.get("server_id")),
                str(msg.get("shard") or "main"),
            )
        )

        delivered = 0
        failed = 0
        skipped = 0
        seen_ids: set[str] = set()
        for message in candidate_messages:
            username = str(message.get("session") or "")
            position = _message_position(message)
            if position <= _cursor_to_position(cursors.get(username)):
                continue
            event_id = self._event_id(self.wxid or self.account_label, message)
            if event_id in seen_ids:
                continue
            seen_ids.add(event_id)

            should_skip = False
            sender_wxid = str(message.get("sender_wxid") or "")
            if not self.include_self and self.wxid and sender_wxid == self.wxid:
                should_skip = True
            filtered = self._filter_message(message, meta_map)
            if filtered is None:
                should_skip = True
            if should_skip:
                cursors[username] = _position_to_cursor(message)
                skipped += 1
                continue

            payload = self._build_payload(filtered, event_id=event_id)
            if not self._post(payload, event_id):
                failed += 1
                break

            cursors[username] = _position_to_cursor(message)
            delivered += 1

        if json.dumps(cursors, ensure_ascii=False, sort_keys=True) != cursors_before:
            self._save_state(state)
        return {
            "schema": WEBHOOK_SCHEMA,
            "seeded": False,
            "scanned_sessions": len(chats),
            "delivered": delivered,
            "failed": failed,
            "skipped": skipped,
            "pending": len(candidate_messages) - delivered - failed - skipped,
        }

    def poll_once(self) -> Dict[str, Any]:
        """Seed once, then deliver all newly synced messages since the durable cursor."""
        with self._state_lock:
            with cross_process_file_lock(self.state_path):
                state = self._load_state()
                chats = self._load_chats()
                if not state.get("initialized"):
                    return self._seed_state(chats)
                return self._deliver_new(state, chats)


__all__ = [
    "MessageWebhookDispatcher",
    "WEBHOOK_EVENT",
    "WEBHOOK_SCHEMA",
]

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
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.request

from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.embeddings import _NoRedirectHandler
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import SessionMetaIndex
from chatvault_mcp.private_files import (
    _reject_path_symlinks,
    cross_process_file_lock,
    open_private_input,
    private_output,
)

logger = logging.getLogger("chatvault_mcp.watcher.message_webhook")

WEBHOOK_SCHEMA = "wechat.core.message-webhook.v1"
STATE_SCHEMA = "wechat.core.message-webhook-state.v1"
DEAD_LETTER_SCHEMA = "wechat.core.message-webhook-dead-letter.v1"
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
        max_attempts: int = 5,
        retry_backoff_seconds: float = 2.0,
        retry_backoff_max_seconds: float = 60.0,
        dead_letter_path: Optional[Path] = None,
        privacy_policy: Optional[PrivacyPolicy] = None,
        state_path: Optional[Path] = None,
        transport: Optional[Callable[[urllib.request.Request, float], int]] = None,
        account_label: Optional[str] = None,
        clock: Optional[Callable[[], float]] = None,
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
        self.max_attempts = max(1, min(int(max_attempts), 100))
        self.retry_backoff_seconds = max(0.0, min(float(retry_backoff_seconds), 3600.0))
        self.retry_backoff_max_seconds = max(
            self.retry_backoff_seconds,
            min(float(retry_backoff_max_seconds), 86_400.0),
        )
        self.privacy_policy = privacy_policy or PrivacyPolicy()
        self._state_lock = threading.RLock()
        self._clock = clock or time.time

        if state_path is None:
            runtime_dir = getattr(getattr(reader, "config", None), "runtime_dir", None)
            base = Path(runtime_dir) if runtime_dir else Path(getattr(reader, "db_dir", "."))
            state_path = base / "message-webhook-state.json"
        candidate_state = Path(state_path).expanduser()
        _reject_path_symlinks(candidate_state, check_leaf=True)
        self.state_path = candidate_state
        candidate_dead_letter = (
            Path(dead_letter_path).expanduser()
            if dead_letter_path is not None
            else self.state_path.parent / "message-webhook-dead-letter.jsonl"
        )
        _reject_path_symlinks(candidate_dead_letter, check_leaf=True)
        self.dead_letter_path = candidate_dead_letter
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
            max_attempts=int(getattr(config, "webhook_max_attempts", 5) or 5),
            retry_backoff_seconds=float(
                getattr(config, "webhook_retry_backoff_seconds", 2.0) or 0.0
            ),
            retry_backoff_max_seconds=float(
                getattr(config, "webhook_retry_backoff_max_seconds", 60.0) or 0.0
            ),
            dead_letter_path=getattr(config, "webhook_dead_letter_path", None),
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
        payload["updated_at"] = int(self._clock())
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

    def _read_latest_message_position(
        self, username: str
    ) -> Tuple[bool, Optional[Tuple[int, int, int, int, str]]]:
        try:
            response = self.reader.get_messages(
                username, limit=1, latest=True, compact=False
            )
            messages = (
                list(response.get("messages") or [])
                if isinstance(response, Mapping)
                else []
            )
        except Exception as exc:
            logger.debug(
                "Unable to compare webhook cursor for one session (%s)",
                type(exc).__name__,
            )
            return False, None
        if not messages:
            return True, None
        return True, _message_position(messages[-1])

    def _seed_state(self, chats: List[Dict[str, Any]]) -> Dict[str, Any]:
        now_ts = int(self._clock())
        state = {
            "initialized": True,
            "started_at": now_ts,
            "cursors": {},
            "retries": {},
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
            "dead_lettered": 0,
            "skipped": 0,
            "retry_waiting": 0,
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
        meta_index: SessionMetaIndex,
    ) -> Optional[Dict[str, Any]]:
        if self.privacy_policy.is_empty:
            return message
        return self.privacy_policy.filter_message(
            message,
            session_meta_map=meta_index.meta_map,
            _name_index=meta_index.name_index,
        )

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

    def _post(self, payload: Mapping[str, Any], event_id: str) -> Tuple[bool, str]:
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
            return False, f"transport:{type(exc).__name__}"
        if not 200 <= status < 300:
            logger.warning(
                "Message webhook returned HTTP %s for %s",
                status,
                event_id[:12],
            )
            return False, f"http_{status}"
        return True, ""

    def _backoff_delay(self, attempts: int) -> float:
        """Return exponential delay after the given failed-attempt count."""
        if self.retry_backoff_seconds <= 0:
            return 0.0
        exponent = max(0, min(int(attempts) - 1, 30))
        return min(
            self.retry_backoff_max_seconds,
            self.retry_backoff_seconds * (2 ** exponent),
        )

    def _append_dead_letter(
        self,
        payload: Mapping[str, Any],
        *,
        event_id: str,
        attempts: int,
        last_error: str,
        first_failed_at: float,
        last_attempt_at: float,
    ) -> None:
        """Append one failed payload to the private owner-only dead-letter JSONL file."""
        _reject_path_symlinks(self.dead_letter_path, check_leaf=True)
        self.dead_letter_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _reject_path_symlinks(self.dead_letter_path, check_leaf=True)
        record = {
            "schema": DEAD_LETTER_SCHEMA,
            "event_id": event_id,
            "failed_at": _utc_iso(int(last_attempt_at)),
            "first_failed_at": _utc_iso(int(first_failed_at)),
            "attempts": int(attempts),
            "last_error": str(last_error)[:200],
            "payload": dict(payload),
        }
        raw_line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(self.dead_letter_path, flags, 0o600)
        try:
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                try:
                    fchmod(fd, 0o600)
                except OSError:
                    pass
            view = memoryview(raw_line)
            written = 0
            while written < len(view):
                chunk = os.write(fd, view[written:])
                if chunk <= 0:
                    raise OSError("Short write appending dead-letter webhook record")
                written += chunk
            os.fsync(fd)
        finally:
            os.close(fd)

    def _deliver_new(
        self,
        state: Dict[str, Any],
        chats: List[Dict[str, Any]],
        meta_index: SessionMetaIndex,
    ) -> Dict[str, Any]:
        cursors: Dict[str, Any] = state.setdefault("cursors", {})
        if not isinstance(cursors, dict):
            cursors = {}
            state["cursors"] = cursors
        retries: Dict[str, Any] = state.setdefault("retries", {})
        if not isinstance(retries, dict):
            retries = {}
            state["retries"] = retries
        state_before = json.dumps(
            {"cursors": cursors, "retries": retries},
            ensure_ascii=False,
            sort_keys=True,
        )
        now = float(self._clock())
        started_at = max(0, _as_int(state.get("started_at"), int(now)))
        now_ts = int(now)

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
                    known, latest_position = self._read_latest_message_position(
                        username
                    )
                    if known and (
                        latest_position is None
                        or latest_position <= _cursor_to_position(cursor)
                    ):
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
        dead_lettered = 0
        retry_waiting = 0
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
            filtered = self._filter_message(message, meta_index)
            if filtered is None:
                should_skip = True
            if should_skip:
                retries.pop(event_id, None)
                cursors[username] = _position_to_cursor(message)
                skipped += 1
                continue

            retry_entry = retries.get(event_id)
            if isinstance(retry_entry, Mapping):
                next_attempt_at = float(retry_entry.get("next_attempt_at") or 0.0)
                if now < next_attempt_at:
                    retry_waiting = 1
                    break
                first_failed_at = float(retry_entry.get("first_failed_at") or now)
                previous_attempts = max(0, _as_int(retry_entry.get("attempts"), 0))
            else:
                first_failed_at = now
                previous_attempts = 0

            payload = self._build_payload(filtered, event_id=event_id)
            ok, error = self._post(payload, event_id)
            if not ok:
                failed += 1
                attempts = previous_attempts + 1
                if attempts >= self.max_attempts:
                    try:
                        self._append_dead_letter(
                            payload,
                            event_id=event_id,
                            attempts=attempts,
                            last_error=error,
                            first_failed_at=first_failed_at,
                            last_attempt_at=now,
                        )
                    except Exception as exc:
                        logger.error(
                            "Message webhook dead-letter append failed for %s (%s)",
                            event_id[:12],
                            type(exc).__name__,
                        )
                        retries[event_id] = {
                            "attempts": attempts,
                            "first_failed_at": first_failed_at,
                            "last_attempt_at": now,
                            "next_attempt_at": now + self._backoff_delay(max(1, attempts - 1)),
                            "last_error": f"dead_letter_write_failed:{type(exc).__name__}",
                        }
                        break
                    retries.pop(event_id, None)
                    cursors[username] = _position_to_cursor(message)
                    dead_lettered += 1
                    continue
                retries[event_id] = {
                    "attempts": attempts,
                    "first_failed_at": first_failed_at,
                    "last_attempt_at": now,
                    "next_attempt_at": now + self._backoff_delay(attempts),
                    "last_error": error,
                }
                break

            retries.pop(event_id, None)
            cursors[username] = _position_to_cursor(message)
            delivered += 1

        state_after = json.dumps(
            {"cursors": cursors, "retries": retries},
            ensure_ascii=False,
            sort_keys=True,
        )
        if state_after != state_before:
            self._save_state(state)
        return {
            "schema": WEBHOOK_SCHEMA,
            "seeded": False,
            "scanned_sessions": len(chats),
            "delivered": delivered,
            "failed": failed,
            "dead_lettered": dead_lettered,
            "skipped": skipped,
            "retry_waiting": retry_waiting,
            "pending": max(0, len(candidate_messages) - delivered - skipped - dead_lettered),
        }

    def poll_once(self) -> Dict[str, Any]:
        """Seed once, then deliver all newly synced messages since the durable cursor."""
        with self._state_lock:
            with cross_process_file_lock(self.state_path):
                state = self._load_state()
                chats = self._load_chats()
                meta_index = SessionMetaIndex.empty()
                if not self.privacy_policy.is_empty:
                    meta_index = SessionMetaIndex.build(
                        self.reader,
                        include_chats=True,
                        policy=self.privacy_policy,
                    )
                if not state.get("initialized"):
                    return self._seed_state(chats)
                return self._deliver_new(state, chats, meta_index)


__all__ = [
    "DEAD_LETTER_SCHEMA",
    "MessageWebhookDispatcher",
    "WEBHOOK_EVENT",
    "WEBHOOK_SCHEMA",
]

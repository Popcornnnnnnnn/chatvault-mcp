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

"""Cross-session chronological timeline query engine with privacy filtering and cursor pagination."""
from __future__ import annotations

import base64
import contextlib
import heapq
import itertools
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
import unicodedata

from chatvault_mcp.cursors import InvalidCursor
from chatvault_mcp.db.decompress import MAX_CONTENT_BYTES, _decode_content
from chatvault_mcp.db.message_format import extract_reply_to_server_id
from chatvault_mcp.db.packed import extract_voice_transcript, voice_column
from chatvault_mcp.db.reader import MSG_TYPE_NAMES, HistoryReader, fmt_time, resolve_source
from chatvault_mcp.db.shards import consistent_read, md5_table
from chatvault_mcp.db.threads import is_noise_message
from chatvault_mcp.privacy import PrivacyPolicy, redact_message
from chatvault_mcp.privacy_scope import SessionMetaIndex, is_session_excluded

logger = logging.getLogger("chatvault_mcp.db.timeline")

_VALID_ORDERS = ("desc", "asc")
_VALID_SESSION_TYPES = ("all", "dm", "group")
_GROUP_SUFFIXES = ("@chatroom", "@im.chatroom")
_MSG_TABLE_NAME_RE = re.compile(r"^Msg_[0-9a-fA-F]{32}$")
_MAX_SESSION_SCAN_BATCHES = 20
_MAX_CURSOR_BYTES = 768  # 1024 characters after base64


def _message_key(message: Mapping[str, Any]) -> tuple[int, str, int, str]:
    return message["create_time"], message["session"], message["local_id"], message["shard"]


def _session_table(session: Mapping[str, Any]) -> str:
    name = session["username"]
    return name if name.startswith("Msg_") else md5_table(name)


def _norm(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return " ".join(text.strip().split()).casefold()


def _compute_snapshot_at(shard_paths: Sequence[Path]) -> Optional[int]:
    """Return latest mtime (epoch seconds) across decrypted shard files and WALs, or None."""
    latest: Optional[int] = None
    for shard_path in shard_paths:
        for candidate in (shard_path, Path(str(shard_path) + "-wal")):
            try:
                if candidate.is_file():
                    mtime = int(candidate.stat().st_mtime)
                    if latest is None or mtime > latest:
                        latest = mtime
            except OSError:
                continue
    return latest


def _encode_cursor(
    *,
    ts: int,
    session: str,
    local_id: int,
    shard: str,
    order: str,
) -> str:
    payload = {
        "v": 1,
        "ts": int(ts),
        "session": str(session),
        "local_id": int(local_id),
        "shard": str(shard),
        "order": order,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > _MAX_CURSOR_BYTES:
        # The existing table alias has fixed length even for imported long names.
        payload["session"] = md5_table(session)
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str, *, expected_order: str) -> Tuple[int, str, int, str]:
    if not isinstance(cursor, str) or not cursor.strip():
        raise InvalidCursor("Invalid timeline cursor")
    token = cursor.strip()
    pad = "=" * (-len(token) % 4)
    try:
        decoded = base64.urlsafe_b64decode(token + pad)
        payload = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise InvalidCursor("Invalid timeline cursor") from exc

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise InvalidCursor("Invalid timeline cursor version")
    order = payload.get("order")
    if order not in _VALID_ORDERS or order != expected_order:
        raise InvalidCursor("Timeline cursor order does not match query order")

    ts = payload.get("ts")
    session = payload.get("session")
    local_id = payload.get("local_id")
    shard = payload.get("shard", "")
    if (
        isinstance(ts, bool)
        or not isinstance(ts, int)
        or not isinstance(session, str)
        or not session
        or isinstance(local_id, bool)
        or not isinstance(local_id, int)
        or not isinstance(shard, str)
    ):
        raise InvalidCursor("Invalid timeline cursor payload")
    return ts, session, local_id, shard


def load_contact_tags(contact_db: Optional[Path]) -> Dict[str, List[str]]:
    """Read optional contact tags/labels if contact.db exposes them."""
    if not isinstance(contact_db, Path) or contact_db.is_symlink() or not contact_db.is_file():
        return {}

    tags_by_user: Dict[str, List[str]] = {}
    try:
        with contextlib.closing(
            sqlite3.connect(f"{contact_db.resolve().as_uri()}?mode=ro", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            cols = {r[1] for r in db.execute("PRAGMA table_info(contact);").fetchall()}
            if "tags" in cols and "username" in cols:
                for row in db.execute(
                    "SELECT username, tags FROM contact WHERE tags IS NOT NULL AND tags != '';"
                ).fetchall():
                    uname = str(row["username"] or "").strip()
                    raw_tags = str(row["tags"] or "").strip()
                    if uname and raw_tags:
                        tags_by_user[uname] = [
                            t.strip() for t in raw_tags.split(",") if t.strip()
                        ]
    except sqlite3.Error as exc:
        logger.debug("Optional contact tags lookup skipped: %s", exc)
    return tags_by_user


class TimelineReader:
    """Unified cross-session timeline query engine backed by HistoryReader."""

    def __init__(
        self,
        reader: HistoryReader,
        privacy_policy: Optional[PrivacyPolicy] = None,
    ) -> None:
        self.reader = reader
        self.privacy_policy = privacy_policy

    def _load_contact_tags(self) -> Dict[str, List[str]]:
        """Read optional contact tags/labels if contact.db exposes them."""
        contact_db = getattr(self.reader, "contact_db", None)
        return load_contact_tags(contact_db if isinstance(contact_db, Path) else None)

    def _collect_session_metadata(self) -> List[Dict[str, Any]]:
        """Gather unique chat sessions enriched with contact remark/nick/alias/tags."""
        sender = getattr(self.reader, "sender", None)
        if sender is not None and hasattr(sender, "_ensure_loaded"):
            try:
                sender._ensure_loaded()
            except Exception as exc:
                logger.debug("Sender pre-load warning: %s", exc)

        contact_cache: Dict[str, Dict[str, str]] = (
            dict(getattr(sender, "_contact_cache", {}) or {}) if sender is not None else {}
        )
        name2id_cache: Dict[str, Dict[int, str]] = (
            dict(getattr(sender, "_name2id_cache", {}) or {}) if sender is not None else {}
        )
        tags_by_user = self._load_contact_tags()

        # Build reverse md5_table(username) -> username mapping for fallback tables
        reverse_table_map: Dict[str, str] = {}
        for uname in contact_cache:
            if uname:
                reverse_table_map[md5_table(uname)] = uname
        for mapping in name2id_cache.values():
            if isinstance(mapping, dict):
                for uname in mapping.values():
                    if uname and md5_table(uname) not in reverse_table_map:
                        reverse_table_map[md5_table(uname)] = uname

        raw_chats: List[Dict[str, Any]] = []
        offset = 0
        for _ in range(_MAX_SESSION_SCAN_BATCHES):
            batch = self.reader.list_chats(limit=1000, offset=offset)
            if not batch:
                break
            raw_chats.extend(batch)
            if len(batch) < 1000:
                break
            offset += len(batch)

        seen_usernames: set[str] = set()
        sessions: List[Dict[str, Any]] = []

        def _append_session(uname: str, base: Optional[Mapping[str, Any]] = None) -> None:
            if not uname or uname in seen_usernames:
                return
            seen_usernames.add(uname)
            info = contact_cache.get(uname, {})
            base_map = base or {}
            remark = str(base_map.get("remark") or info.get("remark") or "")
            nick_name = str(base_map.get("nick_name") or info.get("nick_name") or "")
            alias = str(base_map.get("alias") or info.get("alias") or "")
            raw_display = str(base_map.get("display_name") or "")
            if raw_display.startswith("Msg_") and not uname.startswith("Msg_"):
                raw_display = ""
            display_name = raw_display or remark or nick_name or alias or uname
            tags = base_map.get("tags") if base_map.get("tags") is not None else tags_by_user.get(uname, [])
            is_group = bool(base_map.get("is_group")) or uname.lower().endswith(_GROUP_SUFFIXES)
            sessions.append(
                {
                    "username": uname,
                    "display_name": display_name,
                    "remark": remark,
                    "nick_name": nick_name,
                    "alias": alias,
                    "tags": tags,
                    "is_group": is_group,
                    "last_timestamp": int(base_map.get("last_timestamp") or 0),
                }
            )

        for chat in raw_chats:
            uname = str(chat.get("username") or "").strip()
            if not uname:
                continue
            if uname.startswith("Msg_") and uname in reverse_table_map:
                uname = reverse_table_map[uname]
            elif not uname.startswith("Msg_"):
                reverse_table_map.setdefault(md5_table(uname), uname)
            _append_session(uname, chat)

        # Include any Msg_<hash> tables present in shards (attached + overflow) that were absent from session.db
        shards = getattr(self.reader, "shards", None)
        if shards is not None:
            try:
                chat_tables = (
                    shards.list_all_chat_tables()
                    if hasattr(shards, "list_all_chat_tables")
                    else shards.list_chat_tables()
                )
                for tname in chat_tables:
                    resolved = reverse_table_map.get(tname, tname)
                    if resolved not in seen_usernames:
                        _append_session(resolved)
            except Exception as exc:
                logger.debug("Chat table fallback scan note: %s", exc)

        return sessions

    def _matches_sender(
        self,
        sender_wxid: str,
        sender_name: str,
        target_norm: str,
        contact_cache: Mapping[str, Mapping[str, str]],
    ) -> bool:
        if _norm(sender_wxid) == target_norm or _norm(sender_name) == target_norm:
            return True
        info = contact_cache.get(sender_wxid)
        if info:
            for field_name in ("remark", "nick_name", "alias"):
                if _norm(info.get(field_name)) == target_norm:
                    return True
        return False

    def _row_to_message(
        self,
        row: sqlite3.Row,
        *,
        session: str,
        session_display_name: str,
        is_group: bool,
        decoded: str,
        forced_shard: Optional[str] = None,
    ) -> Dict[str, Any]:
        shard_tag = forced_shard or str(row["_shard"] or "main")
        real_sender = row["real_sender_id"] or 0
        raw_type = row["local_type"] or 0
        sender_wxid, sender_name, content = resolve_source(
            self.reader.sender, shard_tag, real_sender, raw_type, decoded
        )
        base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
        sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
        create_time = int(row["create_time"] or 0)

        msg_out: Dict[str, Any] = {
            "session": session,
            "session_display_name": session_display_name,
            "is_group": is_group,
            "local_id": int(row["local_id"]),
            "server_id": row["server_id"] or 0,
            "type": base_type,
            "sub_type": sub_type,
            "type_name": MSG_TYPE_NAMES.get(base_type, f"类型{base_type}"),
            "create_time": create_time,
            "ts": create_time,
            "timestamp": create_time,
            "time": fmt_time(create_time),
            "sender": sender_name,
            "sender_wxid": sender_wxid,
            "content": content,
            "status": row["status"],
            "shard": shard_tag,
        }
        if base_type == 49:
            reply_sid = extract_reply_to_server_id(content, sender_wxid=sender_wxid)
            if reply_sid:
                msg_out["reply_to_server_id"] = reply_sid
        return msg_out

    def _fetch_session_slice(
        self,
        conn: sqlite3.Connection,
        *,
        tname: str,
        session: str,
        session_display_name: str,
        is_group: bool,
        since: int,
        until: Optional[int],
        order: str,
        cursor_key: Optional[Tuple[int, str, int, str]],
        need_count: int,
        sender_norm: Optional[str],
        contact_cache: Mapping[str, Mapping[str, str]],
        query_norm: Optional[str] = None,
        redact_for_query: bool = False,
        redact_urls: bool = False,
        privacy_policy: Optional[PrivacyPolicy] = None,
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
        name_index: Optional[Mapping[str, List[Mapping[str, Any]]]] = None,
        fixed_shard: Optional[str] = None,
        exclude_noise: bool = False,
        noise_keys_out: Optional[List[Tuple[int, str, int, str]]] = None,
        max_content_bytes: int = MAX_CONTENT_BYTES,
    ) -> List[Dict[str, Any]]:
        """Fetch bounded slice of matching rows for one session using 4-part keyset seek."""
        if not _MSG_TABLE_NAME_RE.fullmatch(tname):
            raise ValueError(f"Invalid message table identifier: {tname!r}")

        base_clauses: List[str] = []
        base_params: List[Any] = []
        if since > 0:
            base_clauses.append("create_time >= ?")
            base_params.append(since)
        if until is not None:
            base_clauses.append("create_time <= ?")
            base_params.append(until)

        if cursor_key is not None:
            c_ts, c_sess, c_lid, c_shard = cursor_key
            if order == "desc":
                if session > c_sess:
                    base_clauses.append("create_time < ?")
                    base_params.append(c_ts)
                elif session == c_sess:
                    if c_shard:
                        if fixed_shard is not None:
                            op_id = "<=" if fixed_shard < c_shard else "<"
                            base_clauses.append(
                                f"(create_time < ? OR (create_time = ? AND local_id {op_id} ?))"
                            )
                            base_params.extend([c_ts, c_ts, c_lid])
                        else:
                            base_clauses.append(
                                "(create_time < ? OR (create_time = ? AND local_id < ?) "
                                "OR (create_time = ? AND local_id = ? AND COALESCE(_shard, 'main') < ?))"
                            )
                            base_params.extend([c_ts, c_ts, c_lid, c_ts, c_lid, c_shard])
                    else:
                        base_clauses.append("(create_time < ? OR (create_time = ? AND local_id < ?))")
                        base_params.extend([c_ts, c_ts, c_lid])
                else:
                    base_clauses.append("create_time <= ?")
                    base_params.append(c_ts)
            else:
                if session < c_sess:
                    base_clauses.append("create_time > ?")
                    base_params.append(c_ts)
                elif session == c_sess:
                    if c_shard:
                        if fixed_shard is not None:
                            op_id = ">=" if fixed_shard > c_shard else ">"
                            base_clauses.append(
                                f"(create_time > ? OR (create_time = ? AND local_id {op_id} ?))"
                            )
                            base_params.extend([c_ts, c_ts, c_lid])
                        else:
                            base_clauses.append(
                                "(create_time > ? OR (create_time = ? AND local_id > ?) "
                                "OR (create_time = ? AND local_id = ? AND COALESCE(_shard, 'main') > ?))"
                            )
                            base_params.extend([c_ts, c_ts, c_lid, c_ts, c_lid, c_shard])
                    else:
                        base_clauses.append("(create_time > ? OR (create_time = ? AND local_id > ?))")
                        base_params.extend([c_ts, c_ts, c_lid])
                else:
                    base_clauses.append("create_time >= ?")
                    base_params.append(c_ts)

        dir_sql = "DESC" if order == "desc" else "ASC"
        from_table = f'"{tname}"' if fixed_shard is not None else f'"v_{tname}"'
        order_sql = f"ORDER BY create_time {dir_sql}, local_id {dir_sql}"
        cols = "local_id, server_id, local_type, real_sender_id, create_time, status, message_content, compress_content"
        if fixed_shard is None:
            order_sql += f", COALESCE(_shard, 'main') {dir_sql}"
            cols += ", _shard"
        cols += f", {voice_column(conn, from_table)} AS _voice"
        where = "WHERE " + " AND ".join(base_clauses) if base_clauses else ""
        filtered = sender_norm or query_norm or privacy_policy or exclude_noise
        # Sort once. A raw-row limit could let another chat advance the global
        # cursor past an unseen match, including after a long run of hidden rows.
        if not filtered:
            order_sql += " LIMIT ?"
            base_params.append(need_count)
        sql = f"FROM {from_table} {where} {order_sql}"
        try:
            rows = conn.execute(f"SELECT {cols}, WCDB_CT_message_content {sql}", base_params)
        except sqlite3.OperationalError as exc:
            if "WCDB_CT_message_content" not in str(exc):
                raise
            rows = conn.execute(f"SELECT {cols}, NULL AS WCDB_CT_message_content {sql}", base_params)

        matched: List[Dict[str, Any]] = []
        # Redaction and privacy can rewrite the searchable text. Noise counts
        # also include nonmatching rows and must be computed first.
        prefilter = query_norm and not (privacy_policy or redact_for_query or exclude_noise)
        with contextlib.closing(rows):
            for r in rows:
                decoded = _decode_content(
                    r["message_content"], r["WCDB_CT_message_content"], r["compress_content"],
                    max_bytes=max_content_bytes,
                )
                packed = r["_voice"]
                transcript = extract_voice_transcript(packed, max_content_bytes) if packed else None
                if prefilter and query_norm not in decoded.casefold() and not (
                    transcript and query_norm in transcript.casefold()
                ):
                    continue
                msg = self._row_to_message(
                    r,
                    decoded=decoded,
                    session=session,
                    session_display_name=session_display_name,
                    is_group=is_group,
                    forced_shard=fixed_shard,
                )
                if transcript:
                    msg["voice_transcript"] = transcript
                if msg["type"] == 49:
                    self.reader.enrich_payment(msg, session)
                if privacy_policy is not None:
                    filtered_msg = privacy_policy.filter_message(
                        msg,
                        session_meta_map=session_meta_map,
                        _name_index=name_index, query=query_norm,
                    )
                    if filtered_msg is None:
                        continue
                    msg = filtered_msg
                if sender_norm is not None and not self._matches_sender(
                    msg["sender_wxid"],
                    msg["sender"],
                    sender_norm,
                    contact_cache,
                ):
                    continue
                if exclude_noise and is_noise_message(msg):
                    if noise_keys_out is not None:
                        noise_keys_out.append(_message_key(msg))
                    continue
                if query_norm is not None:
                    visible = redact_message(msg, redact_urls=redact_urls)[0] if redact_for_query else msg
                    if query_norm not in visible["content"].casefold() and (
                        query_norm not in visible.get("voice_transcript", "").casefold()
                    ):
                        continue
                matched.append(msg)
                if len(matched) >= need_count:
                    break

        return matched

    @consistent_read
    def query_timeline(
        self,
        *,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 100,
        cursor: Optional[str] = None,
        order: str = "desc",
        session_type: str = "all",
        sender_only: Optional[str] = None,
        query: Optional[str] = None,
        redact: bool = False,
        include_hidden: bool = False,
        redact_urls: bool = False,
        session: Optional[str] = None,
        exclude_noise: bool = False,
        max_content_bytes: int = MAX_CONTENT_BYTES,
    ) -> Dict[str, Any]:
        """Query chronological messages across all eligible decrypted chat sessions."""
        norm_order = (order or "desc").strip().lower()
        if norm_order not in _VALID_ORDERS:
            raise ValueError(f"Invalid order {order!r}; expected 'desc' or 'asc'")

        norm_stype = (session_type or "all").strip().lower()
        if norm_stype not in _VALID_SESSION_TYPES:
            raise ValueError(
                f"Invalid session_type {session_type!r}; expected 'all', 'dm', or 'group'"
            )

        clamped_limit = max(1, min(int(limit), 1000))
        since_val = max(0, int(since or 0))
        until_val = int(until) if until is not None else None
        cursor_key = (
            _decode_cursor(cursor, expected_order=norm_order)
            if cursor is not None
            else None
        )
        sender_norm = _norm(sender_only) if (sender_only and str(sender_only).strip()) else None
        query_norm = str(query).strip().casefold() if (query is not None and str(query).strip()) else None

        active_policy = (
            self.privacy_policy
            if (
                self.privacy_policy is not None
                and not include_hidden
                and not self.privacy_policy.is_empty
            )
            else None
        )
        # Fail closed before reading messages if privacy metadata cannot be loaded.
        privacy_meta_index = (
            SessionMetaIndex.build(self.reader, include_chats=True, policy=active_policy)
            if active_policy is not None
            else SessionMetaIndex.empty()
        )

        all_sessions = self._collect_session_metadata()
        if cursor_key and _MSG_TABLE_NAME_RE.fullmatch(cursor_key[1]):
            # Restore the actual sort key before comparing equal timestamps.
            ts, table, lid, shard = cursor_key
            username = next((s["username"] for s in all_sessions if _session_table(s) == table), table)
            cursor_key = ts, username, lid, shard
        session_filter = str(session).strip() if session is not None and str(session).strip() else None
        if session_filter is not None:
            filter_table = (
                session_filter
                if session_filter.startswith("Msg_")
                else md5_table(session_filter)
            )
            all_sessions = [s for s in all_sessions if _session_table(s) == filter_table]
        typed_sessions = [
            s
            for s in all_sessions
            if (
                norm_stype == "all"
                or (norm_stype == "dm" and not s["is_group"])
                or (norm_stype == "group" and s["is_group"])
            )
        ]

        sessions_excluded = 0
        included_sessions: List[Dict[str, Any]] = []
        for sess in typed_sessions:
            if active_policy is not None:
                if is_session_excluded(
                    active_policy,
                    sess["username"],
                    privacy_meta_index,
                    extra_display=sess["display_name"],
                    extra_remark=sess["remark"],
                    extra_nick=sess["nick_name"],
                    extra_alias=sess["alias"],
                    extra_tags=(
                        None
                        if sess["username"] in privacy_meta_index.meta_map
                        else sess["tags"]
                    ),
                    is_group=sess["is_group"],
                ):
                    sessions_excluded += 1
                    continue
            included_sessions.append(sess)

        sessions_included = len(included_sessions)
        sessions_scanned = 0
        sessions_errored = 0
        sessions_skipped = 0
        shards_queried = 0
        had_error = False
        collected: List[Dict[str, Any]] = []
        skipped_noise_keys: List[Tuple[int, str, int, str]] = []

        shards = getattr(self.reader, "shards", None)
        discovered_shards = shards.discover_shards() if shards is not None else []
        snapshot_at = _compute_snapshot_at(discovered_shards)

        if until_val is not None and since_val > until_val:
            empty_out: Dict[str, Any] = {
                "messages": [],
                "count": 0,
                "total_sessions_scanned": 0,
                "has_more": False,
                "next_cursor": None,
                "meta": {
                    "freshness": snapshot_at,
                    "snapshot_at": snapshot_at,
                    "excluded_count": sessions_excluded,
                    "shards_queried": 0,
                    "coverage": {
                        "sessions_scanned": 0,
                        "sessions_excluded": sessions_excluded,
                        "sessions_included": sessions_included,
                        "sessions_errored": 0,
                        "sessions_skipped": 0,
                    },
                    "truncated": False,
                    "redacted": bool(redact),
                    "order": norm_order,
                    "source": "local_decrypted_shards",
                },
            }
            if exclude_noise:
                empty_out["exclude_noise"] = True
                empty_out["filtered_count"] = 0
                empty_out["filtered_noise_count"] = 0
                empty_out["meta"]["filtered_count"] = 0
                empty_out["meta"]["filtered_noise_count"] = 0
            return empty_out

        if included_sessions:
            if shards is None or not discovered_shards:
                had_error = True
                sessions_errored = sessions_included
            else:
                with shards.pinned():
                    discovered_shards = shards.discover_shards()
                    snapshot_at = _compute_snapshot_at(discovered_shards)
                    if not discovered_shards:
                        had_error = True
                        sessions_errored = sessions_included
                    else:
                        try:
                            conn = shards.get_connection()
                        except Exception as exc:
                            logger.debug("Unable to open shards connection: %s", exc)
                            conn = None
                            had_error = True
                            sessions_errored = sessions_included

                        if conn is not None:
                            overflow_tables = (
                                shards.get_overflow_tables()
                                if hasattr(shards, "get_overflow_tables")
                                else {}
                            )
                            attached_count = (
                                len(shards.attached_schemas())
                                if hasattr(shards, "attached_schemas")
                                else len(discovered_shards)
                            )
                            overflow_conns_count = (
                                len(list(shards.iter_overflow_connections()))
                                if hasattr(shards, "iter_overflow_connections")
                                else 0
                            )
                            shards_queried = attached_count + overflow_conns_count
                            if shards_queried < len(discovered_shards):
                                had_error = True
                            sender = getattr(self.reader, "sender", None)
                            contact_cache = (
                                dict(getattr(sender, "_contact_cache", {}) or {})
                                if sender is not None
                                else {}
                            )
                            session_meta_map: Dict[str, Dict[str, Any]] = {}
                            name_index: Dict[str, List[Mapping[str, Any]]] = {}
                            if active_policy is not None:
                                session_meta_map = dict(privacy_meta_index.meta_map)
                                for s_meta in all_sessions:
                                    s_uname = str(s_meta.get("username") or "").strip()
                                    if s_uname and s_uname not in session_meta_map:
                                        session_meta_map[s_uname] = dict(s_meta)
                                name_index = active_policy.build_name_meta_index(session_meta_map)
                            need_count = clamped_limit + 1
                            descending = norm_order == "desc"
                            stats = shards.table_stats() if len(included_sessions) > 1 else {}

                            def priority(sess):
                                item = stats.get(_session_table(sess))
                                if not item or not item.bounded or not item.count:
                                    return 0
                                return -item.last if descending else item.first

                            for sess in sorted(included_sessions, key=priority):
                                uname = sess["username"]
                                tname = _session_table(sess)
                                if not _MSG_TABLE_NAME_RE.fullmatch(tname):
                                    sessions_errored += 1
                                    had_error = True
                                    continue
                                lower, upper = since_val, until_val
                                if len(collected) == need_count:
                                    # Keep equal timestamps for all remaining tie-breakers.
                                    cutoff = collected[-1]["create_time"]
                                    if descending:
                                        lower = max(lower, cutoff)
                                    else:
                                        upper = cutoff if upper is None else min(upper, cutoff)
                                item = stats.get(tname)
                                if item and item.bounded and (
                                    not item.count or item.last < lower or (upper is not None and item.first > upper)
                                ):
                                    sessions_scanned += 1
                                    continue
                                in_attached = shards.table_exists(tname)
                                overflow_entries = overflow_tables.get(tname, ())
                                if not in_attached and not overflow_entries:
                                    sessions_skipped += 1
                                    continue
                                session_msgs: List[Dict[str, Any]] = []
                                session_failed = False

                                sources = list(overflow_entries)
                                if in_attached:
                                    sources.append((None, conn))
                                for label, db in sources:
                                    try:
                                        matches = self._fetch_session_slice(
                                            db,
                                            fixed_shard=label,
                                            tname=tname,
                                            session=uname,
                                            session_display_name=sess["display_name"],
                                            is_group=sess["is_group"],
                                            since=lower,
                                            until=upper,
                                            order=norm_order,
                                            cursor_key=cursor_key,
                                            need_count=need_count,
                                            sender_norm=sender_norm,
                                            contact_cache=contact_cache,
                                            query_norm=query_norm,
                                            redact_for_query=bool(redact),
                                            redact_urls=bool(redact_urls),
                                            privacy_policy=active_policy,
                                            session_meta_map=session_meta_map,
                                            name_index=name_index,
                                            exclude_noise=bool(exclude_noise),
                                            noise_keys_out=(
                                                skipped_noise_keys if exclude_noise else None
                                            ),
                                            max_content_bytes=max_content_bytes,
                                        )
                                        session_msgs.extend(matches)
                                    except (sqlite3.Error, ValueError) as exc:
                                        logger.debug("Timeline slice query failed: %s", exc)
                                        session_failed = True
                                if session_failed:
                                    sessions_errored += 1
                                    had_error = True
                                else:
                                    sessions_scanned += 1
                                if session_msgs:
                                    session_msgs.sort(key=_message_key, reverse=descending)
                                    merged = heapq.merge(collected, session_msgs, key=_message_key, reverse=descending)
                                    collected = list(itertools.islice(merged, need_count))

        has_more = len(collected) > clamped_limit
        page = collected[:clamped_limit]
        next_cursor: Optional[str] = None
        if has_more and page:
            tail = page[-1]
            next_cursor = _encode_cursor(
                ts=int(tail["create_time"]),
                session=str(tail["session"]),
                local_id=int(tail["local_id"]),
                shard=str(tail["shard"]),
                order=norm_order,
            )

        if redact:
            page = [redact_message(m, redact_urls=redact_urls)[0] for m in page]

        filtered_noise_count = 0
        if exclude_noise and skipped_noise_keys:
            if has_more and page:
                tail_key = _message_key(page[-1])
                if norm_order == "desc":
                    filtered_noise_count = sum(1 for k in skipped_noise_keys if k >= tail_key)
                else:
                    filtered_noise_count = sum(1 for k in skipped_noise_keys if k <= tail_key)
            else:
                filtered_noise_count = len(skipped_noise_keys)

        result_payload: Dict[str, Any] = {
            "messages": page,
            "count": len(page),
            "total_sessions_scanned": sessions_scanned,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "meta": {
                "freshness": snapshot_at,
                "snapshot_at": snapshot_at,
                "excluded_count": sessions_excluded,
                "shards_queried": shards_queried,
                "coverage": {
                    "sessions_scanned": sessions_scanned,
                    "sessions_excluded": sessions_excluded,
                    "sessions_included": sessions_included,
                    "sessions_errored": sessions_errored,
                    "sessions_skipped": sessions_skipped,
                },
                "truncated": bool(has_more or had_error),
                "redacted": bool(redact),
                "order": norm_order,
                "source": "local_decrypted_shards",
            },
        }
        if exclude_noise:
            result_payload["exclude_noise"] = True
            result_payload["filtered_count"] = filtered_noise_count
            result_payload["filtered_noise_count"] = filtered_noise_count
            result_payload["meta"]["filtered_count"] = filtered_noise_count
            result_payload["meta"]["filtered_noise_count"] = filtered_noise_count
        return result_payload

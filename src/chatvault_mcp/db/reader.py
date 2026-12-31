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

"""High-performance, bounded HistoryReader query engine implementing the unified database contract."""
from __future__ import annotations

import contextlib
import datetime
import heapq
import itertools
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple, TypeVar, Union

from chatvault_mcp.db.decompress import (
    MAX_CONTENT_BYTES,
    WCDB_CT_ZSTD,
    ZSTD_MAGIC,
    _decode_content,
    _get_thread_zstd,
    clean_content,
    decompress_content,
    legacy_zstd_truncated_variant,
    truncate_content_text,
    truncate_utf8_bytes,
)
from chatvault_mcp.db.message_format import (
    _TRANSFER_SUBTYPE_LABELS,
    extract_app_type,
    extract_match_snippet,
    extract_reply_to_server_id,
    format_message_for_agent,
)
from chatvault_mcp.db.packed import extract_voice_transcript, voice_column
from chatvault_mcp.db.sender import SenderResolver
from chatvault_mcp.db.shadow_search import Coverage, ShadowSearch
from chatvault_mcp.db.shards import ShardManager, SnapshotUnstable, consistent_read, md5_table, read_uri
from chatvault_mcp.privacy import PaymentInfo, redact_sensitive, strip_invisible_controls

logger = logging.getLogger("chatvault_mcp.db.reader")

_ORIG_DECOMPRESS_CONTENT = decompress_content


def _fast_decompress(
    content: Any,
    wc_ct: Optional[int] = None,
    compress_col: Optional[bytes] = None,
    max_bytes: int = MAX_CONTENT_BYTES,
) -> str:
    return clean_content(_fast_decode(content, wc_ct, compress_col, max_bytes=max_bytes))


def _fast_decode(
    content: Any,
    wc_ct: Optional[int] = None,
    compress_col: Optional[bytes] = None,
    max_bytes: int = MAX_CONTENT_BYTES,
) -> str:
    """Fast-path WCDB decompression reusing per-thread ZstdDecompressor."""
    cap = max(1, int(max_bytes))
    if compress_col is None or compress_col == b"":
        if type(content) is str:
            if len(content) * 4 <= cap:
                return content
            return _decode_content(content, wc_ct, compress_col, max_bytes=cap)
        if content is None or content == b"":
            return ""
        if type(content) is bytes and (wc_ct == WCDB_CT_ZSTD or content.startswith(ZSTD_MAGIC)):
            dctx = _get_thread_zstd()
            if dctx is None:
                return "[Decompression Failed]"
            try:
                decomp = dctx.decompress(content, max_output_size=cap + 1024)
                if len(decomp) > cap:
                    return truncate_utf8_bytes(decomp, cap) + "... [TRUNCATED]"
                return decomp.decode("utf-8", errors="replace")
            except Exception:
                return _decode_content(content, wc_ct, compress_col, max_bytes=cap)
    return _decode_content(content, wc_ct, compress_col, max_bytes=cap)


_T = TypeVar("_T")
_READ_ATTEMPTS = 4


def _session_fields(db: sqlite3.Connection) -> str:
    fields = "username, type, unread_count, summary, last_timestamp, last_msg_sender"
    columns = {row[1] for row in db.execute("PRAGMA table_info(SessionTable)")}
    if {"last_msg_type", "last_msg_sub_type"} <= columns:
        return fields + ", (last_msg_type = 49 AND last_msg_sub_type = 19) AS is_forward"
    return fields + ", 0 AS is_forward"


class _SourceText(str):
    """Carry non-serialized binding data through shallow copies of a visible message."""

    padding: int
    original_sender: tuple[str, str]
    displayed_sender: tuple[str, str]


def resolve_source(
    resolver: SenderResolver, shard: str, sender_id: int, raw_type: int, decoded: str, *, compact: bool = False
) -> tuple[str, str, str]:
    text = clean_content(decoded)
    original = resolver.resolve(shard, sender_id)
    displayed = resolver.recover_message_sender(original, sender_id, raw_type, text)
    if not compact and (decoded != text or original != displayed):
        text = _SourceText(text)
        text.padding = len(decoded) - len(text)
        text.original_sender = original
        text.displayed_sender = displayed
    return displayed[0], displayed[1], text


def sanitized_source_text(original: str, cleaned: str) -> str:
    """Keep identity through MCP sanitization without retaining any removed text."""
    if not isinstance(original, _SourceText):
        return cleaned
    if original == cleaned:
        return original
    result = _SourceText(cleaned)
    result.original_sender = original.original_sender
    result.displayed_sender = original.displayed_sender
    result.padding = original.padding
    return result


def binding_message(message: dict, *, truncate_legacy: bool = True) -> dict:
    """Reconstruct v0.9.0 hash inputs only after visibility checks, never for display."""
    text = message.get("content")
    bound = message
    if isinstance(text, _SourceText):
        bound = dict(message, content=str(text) + "\0" * text.padding)
        if message.get("sender_wxid") == text.displayed_sender[0]:
            bound["sender_wxid"] = text.original_sender[0]
            if message.get("sender") == text.displayed_sender[1]:
                bound["sender"] = text.original_sender[1]
        if text.padding and message.get("type") == 49:
            # The old XML parser could not extract a reply ID from terminated XML.
            bound.pop("reply_to_server_id", None)
    if truncate_legacy:
        cur_content = bound.get("content")
        if isinstance(cur_content, str):
            norm_content = truncate_content_text(cur_content, MAX_CONTENT_BYTES)
            if norm_content != cur_content:
                if bound is message:
                    bound = dict(message)
                bound["content"] = norm_content
    return bound


def legacy_binding_messages(message: dict) -> Tuple[dict, ...]:
    """Return canonical v0.9.0 binding message plus zstd fast-path variant when applicable."""
    bound = binding_message(message, truncate_legacy=True)
    cur_content = bound.get("content")
    if isinstance(cur_content, str):
        zstd_var = legacy_zstd_truncated_variant(cur_content, MAX_CONTENT_BYTES)
        if zstd_var is not None:
            return (bound, dict(bound, content=zstd_var))
    return (bound,)


MSG_TYPE_NAMES: Dict[int, str] = {
    1: "文本",
    3: "图片",
    34: "语音",
    42: "名片",
    43: "视频",
    47: "表情",
    48: "位置",
    49: "链接/文件",
    50: "语音通话",
    51: "状态",
    10000: "系统",
    10002: "撤回",
}


def fmt_time(ts: Optional[int]) -> Optional[str]:
    """Format unix epoch timestamp to readable string."""
    if not ts:
        return None
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def _sender_matches(
    sender_raw: str, sender_low: str, sender_wxid: str, sender_name: str
) -> bool:
    if not sender_low:
        return True
    return (
        sender_wxid == sender_raw
        or sender_low in sender_wxid.lower()
        or sender_low in sender_name.lower()
    )


# A local ID and sort sequence belong to a shard. Use the same order in SQL,
# the overflow merge and context windows so equal times never straddle a gap.
_TIME_FIELDS = ("create_time", "sort_seq", "local_id", "server_id")
_ORDER_FIELDS = tuple(f"COALESCE({field}, 0)" for field in _TIME_FIELDS)


def _message_order(descending: bool, *, attached: bool = True) -> str:
    direction = "DESC" if descending else "ASC"
    fields = (*_ORDER_FIELDS, "_shard") if attached else _ORDER_FIELDS
    return "ORDER BY " + ", ".join(f"{name} {direction}" for name in fields)


def _message_key(item: tuple[Any, str]) -> tuple[int, int, int, int, str]:
    row, shard = item
    return row[5] or 0, row[3] or 0, row[0] or 0, row[1] or 0, shard


_RED_ENVELOPE_STATUS_LABELS: Dict[int, str] = {
    1: "可领取",
    2: "已领取",
    3: "已领完",
    4: "已过期",
}

_RED_ENVELOPE_RECEIVE_LABELS: Dict[int, str] = {
    0: "未领取",
    1: "已领取",
    2: "已领完",
}


def _ordered_rows(
    source: Tuple[sqlite3.Connection, str, Optional[str], str],
    position: tuple | None,
    size: int,
    earlier: bool = False,
    message_type: int | None = None,
    window: tuple[int, int] | None = None,
) -> Iterator[Tuple[Any, str]]:
    db, table, forced, shard = source
    where, params = "", ()
    if position is not None:
        fields = ", ".join((*_ORDER_FIELDS, "_shard" if forced is None else "?"))
        where = f"WHERE ({fields}) {'<' if earlier else '>'} (?, ?, ?, ?, ?)"
        params = (() if forced is None else (forced,)) + position
    if message_type is not None:
        where += (" AND " if where else "WHERE ") + "(local_type & 4294967295) = ?"
        params += (message_type,)
    if window is not None:
        where += (" AND " if where else "WHERE ") + "create_time >= ? AND create_time < ?"
        params += window
    order = _message_order(earlier, attached=forced is None)
    packed_col = voice_column(db, table)
    rows = db.execute(
        f"""
        SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
               create_time, status, source, message_content, compress_content,
               WCDB_CT_message_content, {shard}, {packed_col}
        FROM {table} {where} {order} LIMIT ?;
        """,
        (*params, size),
    )
    for row in rows:
        yield row, forced or row[11] or "main"


def _ordered_window(
    sources: List[Tuple[sqlite3.Connection, str, Optional[str], str]],
    position: tuple | None,
    size: int,
    *,
    earlier: bool = False,
    message_type: int | None = None,
) -> List[Tuple[Any, str]]:
    """Globally ordered neighbours, with a shard tie-breaker and no OFFSET scan."""
    if not size:
        return []
    pool: List[Tuple[Any, str]] = []
    for source in sources:
        pool.extend(_ordered_rows(source, position, size, earlier, message_type))
        pool.sort(key=_message_key)
        pool = pool[-size:] if earlier else pool[:size]
    return pool


def _apply_compact_formatting(
    msg_dict: Dict[str, Any],
    raw_content: str,
    base_type: int,
    sub_type: int,
    sender_wxid: str,
    *,
    max_chars: int = 1200,
) -> Dict[str, Any]:
    fmt = format_message_for_agent(
        raw_content,
        base_type,
        sub_type,
        sender_wxid=sender_wxid,
        shard=msg_dict.get("shard"),
        max_chars=max_chars,
    )
    if base_type == 34 and msg_dict.get("voice_transcript"):
        fmt["text"] = f"{fmt['text']} {msg_dict['voice_transcript']}"
    msg_dict["content"] = fmt["text"]
    msg_dict["content_kind"] = fmt["kind"]
    msg_dict["is_compact_summary"] = fmt["is_compact_summary"]
    for opt_key in (
        "quoted",
        "reply_to_server_id",
        "title",
        "url",
        "file_name",
        "file_size",
        "duration_sec",
        "app_name",
        "location",
        "call_kind",
        "call_outcome",
        "call_status",
        "call_duration_sec",
        "mini_program",
        "forwarded_items",
        "item_count",
        "transfer",
        "red_packet",
        "announcement",
        "pat",
        "details_truncated",
        "template_fields",
        "articles",
    ):
        if opt_key in fmt:
            existing = msg_dict.get(opt_key)
            if isinstance(existing, PaymentInfo):
                # A page with recalls compacts raw DB rows after the payment snapshot was applied.
                for key, value in fmt[opt_key].items():
                    existing.setdefault(key, value)
            else:
                msg_dict[opt_key] = fmt[opt_key]
    return fmt


def _compact_mini_program_text(fmt: Mapping[str, Any]) -> str:
    """Searchable mini-program fields omitted from the short card summary."""
    mp = fmt.get("mini_program")
    if not isinstance(mp, Mapping):
        return ""
    return " ".join(
        str(mp.get(key) or "")
        for key in ("title", "description", "app_name", "appid", "username", "pagepath")
        if mp.get(key)
    )


class HistoryReader:
    """Unified query engine for WeChat decrypted databases.

    Satisfies FastMCP 40 tools, FastAPI REST endpoints, and watcher queries
    across multi-shard SQLite structures without connection leaks.
    """

    def __init__(
        self,
        db_dir: Union[str, Path],
        syncer: Optional[Callable[[], Any]] = None,
        *, standalone: bool = False,
    ):
        self.standalone = standalone
        self.db_dir = Path(db_dir)
        self.syncer = syncer
        self.msg_dir = self.db_dir / "message"
        self.fts_db = self.msg_dir / "message_fts.db"
        self.contact_db = self.db_dir / "contact" / "contact.db"
        self.general_db = self.db_dir / "general" / "general.db"
        self.session_db = self.db_dir / "session" / "session.db"
        self.shards = ShardManager(self.msg_dir, standalone=standalone)
        self.sender = SenderResolver(self.db_dir, standalone=standalone)
        self._lock = threading.RLock()
        self._table_to_session: Dict[str, Dict[str, Any]] = {}
        self._active_table_order: List[str] = []
        self._table_map_loaded = False
        self._table_map_source_state: Tuple[Tuple[Path, int, int, int, int], ...] = ()
        self._shadow = ShadowSearch(self.fts_db)
        self._reading = threading.local()

    @staticmethod
    def _serialize_sync_result(sync_res: Any) -> Optional[Dict[str, Any]]:
        if isinstance(sync_res, Mapping):
            return dict(sync_res)
        if all(hasattr(sync_res, k) for k in ("total", "synced", "up_to_date", "skipped", "failed")):
            failed_dbs = []
            for item in getattr(sync_res, "results", ()) or ():
                st = getattr(item, "status", None)
                if getattr(st, "value", st) == "failed":
                    rel = getattr(item, "rel_path", "")
                    if rel:
                        failed_dbs.append(rel)
            return {
                "total": int(sync_res.total),
                "synced": int(sync_res.synced),
                "up_to_date": int(sync_res.up_to_date),
                "skipped": int(sync_res.skipped),
                "failed": int(sync_res.failed),
                "failed_dbs": failed_dbs,
                "source_busy": int(getattr(sync_res, "source_busy", 0)),
                "using_previous_snapshot": int(getattr(sync_res, "using_previous_snapshot", 0)),
            }
        return None

    def close(self) -> None:
        """Close pooled SQLite shard connections."""
        self.shards.close()

    def __enter__(self) -> "HistoryReader":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def read_consistently(self, read: Callable[[], _T]) -> _T:
        """Rerun a read whose databases were replaced midway, so it never mixes two versions."""
        if getattr(self._reading, "active", False):
            return read()

        def session_state() -> Tuple[int, ...]:
            try:
                st = os.stat(self.session_db)
            except OSError:
                return ()
            return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size

        self._reading.active = True
        try:
            for _ in range(_READ_ATTEMPTS):
                self.sender.reload_if_changed()
                self._reading.payments = None
                before = self.sender._source_state, session_state()
                try:
                    result = read()
                except sqlite3.Error:
                    if before == (self.sender._compute_source_state(), session_state()):
                        raise
                    continue
                if self._reading.payments is not None and self._reading.payment_state != self._payment_state():
                    continue
                if before == (self.sender._compute_source_state(), session_state()):
                    if self.shards.pin_is_stale():
                        break
                    return result
            raise SnapshotUnstable("Databases kept changing during the read. Try again.")
        finally:
            self._reading.payments = None
            self._reading.active = False

    def invalidate_caches(self) -> None:
        """Close pooled SQLite handles and clear cached contact/session maps."""
        with self.shards.pinned():
            self.shards.close()
            self.sender.reload()
            with self._lock:
                self._table_to_session.clear()
                self._active_table_order.clear()
                self._table_map_loaded = False
                self._table_map_source_state = ()
                self._shadow = ShadowSearch(self.fts_db)

    def refresh(self) -> Dict[str, Any]:
        """Trigger sync callback (outside shard read lock) and invalidate cached connections."""
        sync_summary: Optional[Dict[str, Any]] = None
        if self.syncer:
            try:
                sync_summary = self._serialize_sync_result(self.syncer())
            except Exception as e:
                logger.error("Syncer execution failed: %s", redact_sensitive(str(e)))
        self.invalidate_caches()
        out: Dict[str, Any] = {"status": "ok", "refreshed_at": int(time.time())}
        if sync_summary is not None:
            out["sync_summary"] = sync_summary
        return out

    # Alias for legacy core protocol
    sync_history = refresh

    def _compute_table_map_source_state(self) -> Tuple[Tuple[Path, int, int, int, int], ...]:
        fps: List[Tuple[Path, int, int, int, int]] = []
        for p in (self.session_db, self.contact_db):
            try:
                st = os.stat(p)
                fps.append((p, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                fps.append((p, 0, 0, -1, -1))
        return tuple(fps)

    def _ensure_table_map(self) -> None:
        """Build cached MD5 table -> session/chat metadata mapping and recency order."""
        with self._lock:
            current_state = self._compute_table_map_source_state()
            if self._table_map_loaded and current_state == self._table_map_source_state:
                return
            table_map: Dict[str, Dict[str, Any]] = {}
            active_order: List[str] = []
            seen_order: set[str] = set()

            self.sender.reload_if_changed()
            with self.sender._lock:
                contact_items = list(self.sender._contact_cache.items())

            for uname, info in contact_items:
                if not uname:
                    continue
                tname = md5_table(uname)
                disp = info.get("remark") or info.get("nick_name") or info.get("alias") or uname
                table_map[tname] = {
                    "session": uname,
                    "chat_name": disp,
                    "is_group": uname.endswith("@chatroom"),
                    "last_timestamp": 0,
                }

            if self.session_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            read_uri(self.session_db, standalone=self.standalone), uri=True
                        )
                    ) as db:
                        cur = db.execute(
                            "SELECT username, last_timestamp FROM SessionTable ORDER BY last_timestamp DESC, username ASC;"
                        )
                        for uname, last_ts in cur.fetchall():
                            if not uname:
                                continue
                            tname = md5_table(uname)
                            try:
                                ts = int(last_ts or 0)
                            except (TypeError, ValueError):
                                ts = 0
                            disp = self.sender.resolve_display_name(uname)
                            table_map[tname] = {
                                "session": uname,
                                "chat_name": disp,
                                "is_group": uname.endswith("@chatroom"),
                                "last_timestamp": ts,
                            }
                            if tname not in seen_order:
                                seen_order.add(tname)
                                active_order.append(tname)
                except Exception as e:
                    logger.debug("Error building session table map: %s", e)

            self._table_to_session = table_map
            self._active_table_order = active_order
            self._table_map_source_state = current_state
            self._table_map_loaded = True

    def resolve_table_info(self, table_name: str) -> Dict[str, Any]:
        """Resolve an internal Msg_<md5> table name to session metadata if known."""
        self._ensure_table_map()
        return self._lookup_table_info(table_name)

    def _lookup_table_info(self, table_name: str) -> Dict[str, Any]:
        """Use the map already checked at the start of a batch read."""
        with self._lock:
            entry = self._table_to_session.get(table_name)
            if entry is not None:
                return dict(entry)
        # Name2Id changes independently from contact and session metadata.
        if not getattr(self._reading, "active", False):
            self.sender.reload_if_changed()
        with self.sender._lock:
            uname = self.sender._biz_sessions.get(table_name)
        return {
            "session": uname,
            "chat_name": uname or table_name,
            "is_group": bool(uname and uname.endswith("@chatroom")),
            "last_timestamp": 0,
        }

    @consistent_read
    def get_stats(self) -> Dict[str, Any]:
        """Return aggregate statistics across chats, messages, and contacts."""
        self.sender.reload_if_changed()
        with self.shards.pinned():
            # 1. Contacts count
            contacts_count = 0
            if self.contact_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            read_uri(self.contact_db, standalone=self.standalone), uri=True
                        )
                    ) as db:
                        row = db.execute("SELECT COUNT(*) FROM contact;").fetchone()
                        contacts_count = row[0] if row else 0
                except Exception as e:
                    logger.debug("Failed counting contacts: %s", e)

            # 2. Chats count from session.db or message shards
            chats_count = 0
            if self.session_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            read_uri(self.session_db, standalone=self.standalone), uri=True
                        )
                    ) as db:
                        row = db.execute("SELECT COUNT(*) FROM SessionTable;").fetchone()
                        chats_count = row[0] if row else 0
                except Exception as e:
                    logger.debug("Failed counting sessions: %s", e)

            discovered_shards = self.shards.discover_shards()
            if not discovered_shards:
                return {
                    "chats": chats_count,
                    "messages": 0,
                    "contacts": contacts_count,
                    "from": 0,
                    "to": int(time.time()),
                    "shard_count": 0,
                }

            chat_tables = self.shards.list_all_chat_tables()
            if chats_count == 0:
                chats_count = len(chat_tables)

            # 3. Messages count and time span
            total_messages = 0
            msg_min_ts: Optional[int] = None
            msg_max_ts: Optional[int] = None
            timestamps: List[int] = []

            if discovered_shards:
                try:
                    conn = self.shards.get_connection()

                    # Check TimeStamp tables across attached and overflow shards (fallback when no messages exist)
                    for schema in self.shards.attached_schemas():
                        try:
                            ts_row = conn.execute(
                                f"SELECT timestamp FROM {schema}.TimeStamp LIMIT 1;"
                            ).fetchone()
                            if ts_row and ts_row[0]:
                                timestamps.append(ts_row[0])
                        except sqlite3.OperationalError:
                            pass

                    for _label, oconn in self.shards.iter_overflow_connections():
                        try:
                            ts_row = oconn.execute(
                                "SELECT timestamp FROM TimeStamp LIMIT 1;"
                            ).fetchone()
                            if ts_row and ts_row[0]:
                                timestamps.append(ts_row[0])
                        except sqlite3.OperationalError:
                            pass

                    stats = self.shards.table_stats().values()
                    total_messages = sum(item.count for item in stats)
                    msg_min_ts = min((item.first for item in stats if item.first is not None), default=None)
                    msg_max_ts = max((item.last for item in stats if item.last is not None), default=None)
                except Exception as e:
                    logger.debug("Error computing message stats: %s", e)

            from_ts = msg_min_ts if msg_min_ts is not None else (min(timestamps) if timestamps else 0)
            to_ts = msg_max_ts if msg_max_ts is not None else (max(timestamps) if timestamps else int(time.time()))

            return {
                "chats": chats_count,
                "messages": total_messages,
                "contacts": contacts_count,
                "from": from_ts,
                "to": to_ts,
                "shard_count": len(discovered_shards),
            }

    # Alias for legacy core protocol
    stats = get_stats

    def _session_where_sql(
        self,
        *,
        is_group: Optional[bool],
        unread_only: bool,
        since_time: Optional[int],
        allowed_sessions: frozenset[str] | None = None,
    ) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if allowed_sessions is not None:
            placeholders = ", ".join("?" for _ in allowed_sessions)
            clauses.append(f"username IN ({placeholders})")
            params.extend(sorted(allowed_sessions))
        if unread_only:
            clauses.append("unread_count > 0")
        if since_time is not None:
            clauses.append("last_timestamp >= ?")
            params.append(int(since_time))
        if is_group is True:
            clauses.append("username LIKE '%@chatroom'")
        elif is_group is False:
            clauses.append("username NOT LIKE '%@chatroom'")
        return (("WHERE " + " AND ".join(clauses)) if clauses else ""), params

    def _session_row_dict(self, r: sqlite3.Row, *, summary: Optional[str] = None) -> Dict[str, Any]:
        uname = r["username"]
        ts = r["last_timestamp"]
        summary = r["summary"] if summary is None else summary
        if r["is_forward"] and isinstance(summary, str):
            from chatvault_mcp.privacy import ForwardSummary

            summary = ForwardSummary(summary)
        return {
            "username": uname,
            "display_name": self.sender.resolve_display_name(uname),
            "is_group": uname.endswith("@chatroom") if uname else False,
            "type": r["type"],
            "unread_count": r["unread_count"],
            "summary": summary,
            "last_timestamp": ts,
            "last_time": fmt_time(ts),
            "last_msg_sender": r["last_msg_sender"],
        }

    @consistent_read
    def list_chats(
        self,
        limit: int = 100,
        offset: int = 0,
        query: str = "",
        is_group: Optional[bool] = None,
        unread_only: bool = False,
        since_time: Optional[int] = None,
        *,
        allowed_sessions: frozenset[str] | None = None,
    ) -> List[Dict[str, Any]]:
        """List active chat sessions with filtering and pagination, ordered by latest timestamp."""
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)
        q_low = (query or "").strip().lower()
        if allowed_sessions is not None and not allowed_sessions:
            return []

        results: List[Dict[str, Any]] = []
        self.sender.reload_if_changed()
        with self.shards.pinned():
            if self.session_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            read_uri(self.session_db, standalone=self.standalone), uri=True
                        )
                    ) as db:
                        db.row_factory = sqlite3.Row
                        where_sql, params = self._session_where_sql(
                            is_group=is_group,
                            unread_only=unread_only,
                            since_time=since_time,
                            allowed_sessions=allowed_sessions,
                        )
                        if q_low:
                            cur = db.execute(
                                f"SELECT {_session_fields(db)} "
                                f"FROM SessionTable {where_sql} ORDER BY last_timestamp DESC, username ASC;",
                                params,
                            )
                            matched_seen = 0
                            with self.sender._lock:
                                contact_cache = dict(self.sender._contact_cache)
                            for r in cur:
                                uname = r["username"] or ""
                                display = self.sender.resolve_display_name(uname)
                                info = contact_cache.get(uname, {})
                                summary = r["summary"] or ""
                                haystack = (
                                    uname, display, info.get("remark", ""),
                                    info.get("nick_name", ""), info.get("alias", ""), summary,
                                )
                                if not any(q_low in str(val).lower() for val in haystack if val):
                                    continue
                                matched_seen += 1
                                if matched_seen <= offset:
                                    continue
                                results.append(self._session_row_dict(r, summary=summary))
                                if len(results) >= limit:
                                    break
                            return results

                        cur = db.execute(
                            f"SELECT {_session_fields(db)} "
                            f"FROM SessionTable {where_sql} ORDER BY last_timestamp DESC, username ASC "
                            f"LIMIT ? OFFSET ?;",
                            (*params, limit, offset),
                        )
                        return [self._session_row_dict(r) for r in cur.fetchall()]
                except Exception as e:
                    logger.debug("Error listing sessions from session.db: %s", e)

            # Fallback to chat tables if session.db is not present
            results = self._list_chats_from_tables(
                query=q_low,
                is_group=is_group,
                unread_only=unread_only,
                since_time=since_time,
                allowed_sessions=allowed_sessions,
            )
            return results[offset : offset + limit]

    def _list_chats_from_tables(
        self,
        *,
        query: str = "",
        is_group: Optional[bool] = None,
        unread_only: bool = False,
        since_time: Optional[int] = None,
        allowed_sessions: frozenset[str] | None = None,
    ) -> List[Dict[str, Any]]:
        """Enumerate all chat tables in sorted session order when session.db is absent."""
        chat_tables = self.shards.list_all_chat_tables()
        if not chat_tables or unread_only:
            return []
        results: List[Dict[str, Any]] = []
        self._ensure_table_map()
        # Reuse verified bounds, but don't scan every timestamp to validate a cold chat list.
        stats = self.shards.table_stats(cached_only=True)
        conn = self.shards.get_connection()
        attached_tables = set(self.shards.list_chat_tables())
        overflow_tables = self.shards.get_overflow_tables()
        for tname in chat_tables:
            tinfo = self._lookup_table_info(tname)
            resolved_uname = tinfo["session"] or tname
            if allowed_sessions is not None and resolved_uname not in allowed_sessions:
                continue
            resolved_disp = tinfo["chat_name"] if tinfo["session"] else tname
            resolved_group = bool(tinfo["is_group"])
            if is_group is not None and resolved_group != is_group:
                continue
            if query and query not in resolved_uname.lower() and query not in resolved_disp.lower():
                continue
            item = stats.get(tname)
            if item and item.bounded:
                count, last_ts = item.count, item.last or 0
            else:
                count, last_ts = 0, 0
                table_sources = [(oconn, f'"{tname}"') for _, oconn in overflow_tables.get(tname, ())]
                if tname in attached_tables and self.shards.ensure_table_view(tname):
                    table_sources.insert(0, (conn, f'"v_{tname}"'))
                for sconn, expr in table_sources:
                    try:
                        r = sconn.execute(f"SELECT COUNT(*) as n, MAX(create_time) as last_time FROM {expr};").fetchone()
                        if r:
                            count += r["n"] or 0
                            last_ts = max(last_ts, r["last_time"] or 0)
                    except Exception:
                        pass
            if since_time is not None and last_ts < int(since_time):
                continue
            results.append({
                "username": resolved_uname, "display_name": resolved_disp, "is_group": resolved_group,
                "type": 1, "unread_count": 0, "summary": "", "last_timestamp": last_ts,
                "last_time": fmt_time(last_ts), "last_msg_sender": "", "count": count,
            })
        results.sort(key=lambda x: (-x["last_timestamp"], x["username"]))
        return results

    def iter_chats_snapshot(
        self,
        *,
        is_group: Optional[bool] = None,
        unread_only: bool = False,
        since_time: Optional[int] = None,
        batch_size: int = 1000,
    ) -> Iterator[List[Dict[str, Any]]]:
        """Yield SessionTable rows in batches within one consistent SQLite read transaction."""
        eff_batch = max(1, min(int(batch_size), 5000))
        self.sender.reload_if_changed()
        if self.session_db.exists():
            where_sql, params = self._session_where_sql(
                is_group=is_group, unread_only=unread_only, since_time=since_time
            )
            uri = read_uri(self.session_db, standalone=self.standalone)
            try:
                with contextlib.closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("BEGIN DEFERRED;")
                    try:
                        cur = db.execute(
                            f"SELECT {_session_fields(db)} "
                            f"FROM SessionTable {where_sql} ORDER BY last_timestamp DESC, username ASC;",
                            params,
                        )
                        while rows := cur.fetchmany(eff_batch):
                            yield [self._session_row_dict(r) for r in rows]
                    finally:
                        with contextlib.suppress(sqlite3.Error):
                            db.execute("ROLLBACK;")
                return
            except Exception as e:
                logger.debug("Error streaming sessions from session.db: %s", e)

        with self.shards.pinned():
            all_rows = self._list_chats_from_tables(
                is_group=is_group, unread_only=unread_only, since_time=since_time
            )
        for i in range(0, len(all_rows), eff_batch):
            yield all_rows[i : i + eff_batch]

    # Alias for legacy core protocol
    sessions = list_chats

    @consistent_read
    def resolve_session(
        self, query: str, limit: int = 10, *, allowed_sessions: frozenset[str] | None = None,
        candidate_filter: Optional[Callable[[dict], Optional[dict]]] = None,
    ) -> Dict[str, Any]:
        """Resolve a fuzzy name, remark, alias, or wxid into ranked session candidates."""
        limit = max(1, min(int(limit), 100))
        needle_raw = (query or "").strip()
        needle = strip_invisible_controls(needle_raw).strip()
        if not needle:
            return {
                "query": query,
                "found": False,
                "ambiguous": False,
                "session": None,
                "display_name": None,
                "is_group": False,
                "candidates": [],
            }
        needle_l = needle.lower()

        self.sender.reload_if_changed()
        with self.shards.pinned():
            with self.sender._lock:
                contact_cache = dict(self.sender._contact_cache)

            candidates_map: Dict[str, Dict[str, Any]] = {}

            def _clean_match(value: str) -> str:
                return strip_invisible_controls(value).strip().lower()

            def _upsert(
                uname: str,
                *,
                last_ts: int = 0,
                unread_count: int = 0,
                summary: str = "",
            ) -> None:
                if allowed_sessions is not None and uname not in allowed_sessions:
                    return
                if not uname or uname in candidates_map:
                    if uname in candidates_map and last_ts > candidates_map[uname]["last_timestamp"]:
                        candidates_map[uname]["last_timestamp"] = last_ts
                        candidates_map[uname]["last_time"] = fmt_time(last_ts)
                        candidates_map[uname]["unread_count"] = unread_count
                        candidates_map[uname]["summary"] = summary
                    return
                cinfo = contact_cache.get(uname, {})
                remark = cinfo.get("remark", "")
                nick = cinfo.get("nick_name", "")
                alias = cinfo.get("alias", "")
                disp = remark or nick or alias or uname

                uname_l = _clean_match(uname)
                alias_l = _clean_match(alias)
                remark_l = _clean_match(remark)
                nick_l = _clean_match(nick)
                disp_l = _clean_match(disp)
                clean_fields = (uname_l, alias_l, remark_l, nick_l, disp_l)
                if not any(needle_l in f for f in clean_fields if f):
                    return

                if uname == needle_raw or uname == needle:
                    rank = -1
                    match_type = "exact_id"
                elif uname_l == needle_l or (alias_l and alias_l == needle_l):
                    rank = 0
                    match_type = "exact_id"
                elif remark_l == needle_l or nick_l == needle_l or disp_l == needle_l:
                    rank = 1
                    match_type = "exact_name"
                elif any(f.startswith(needle_l) for f in (remark_l, nick_l, disp_l, alias_l, uname_l) if f):
                    rank = 2
                    match_type = "prefix"
                else:
                    rank = 3
                    match_type = "substring"

                has_history = self.shards.table_exists_anywhere(md5_table(uname))
                candidates_map[uname] = {
                    "_rank": rank,
                    "username": uname,
                    "display_name": disp,
                    "is_group": uname.endswith("@chatroom"),
                    "remark": remark,
                    "nick_name": nick,
                    "alias": alias,
                    "last_timestamp": last_ts,
                    "last_time": fmt_time(last_ts),
                    "unread_count": unread_count,
                    "summary": summary,
                    "has_history": has_history,
                    "match_type": match_type,
                }

            if self.session_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            read_uri(self.session_db, standalone=self.standalone), uri=True
                        )
                    ) as db:
                        db.row_factory = sqlite3.Row
                        cur = db.execute(
                            "SELECT username, unread_count, summary, last_timestamp "
                            "FROM SessionTable ORDER BY last_timestamp DESC, username ASC;"
                        )
                        for r in cur.fetchall():
                            _upsert(
                                r["username"] or "",
                                last_ts=int(r["last_timestamp"] or 0),
                                unread_count=int(r["unread_count"] or 0),
                                summary=r["summary"] or "",
                            )
                except Exception as e:
                    logger.debug("resolve_session session.db error: %s", e)

            for uname in contact_cache:
                _upsert(uname)

        candidates = candidates_map.values()
        if candidate_filter:
            candidates = filter(None, map(candidate_filter, candidates))
        ranked = sorted(
            candidates,
            key=lambda c: (
                c["_rank"],
                0 if c["has_history"] else 1,
                -c.get("last_timestamp", 0),
                c["display_name"].lower(),
                c["username"],
            ),
        )

        cleaned: List[Dict[str, Any]] = []
        for item in ranked[:limit]:
            copy_item = {k: v for k, v in item.items() if k != "_rank"}
            cleaned.append(copy_item)

        if not ranked:
            return {
                "query": query,
                "found": False,
                "ambiguous": False,
                "session": None,
                "display_name": None,
                "is_group": False,
                "candidates": [],
            }

        # A one-row page does not establish that the best match is unique.
        if len(ranked) == 1 or ranked[0]["username"] == needle:
            ambiguous = False
        elif ranked[0]["_rank"] == ranked[1]["_rank"]:
            ambiguous = True
        else:
            ambiguous = False

        winner = None if ambiguous else cleaned[0]
        return {
            "query": query,
            "found": True,
            "ambiguous": ambiguous,
            "session": winner["username"] if winner else None,
            "display_name": winner["display_name"] if winner else None,
            "is_group": bool(winner["is_group"]) if winner else False,
            "candidates": cleaned,
        }

    def _payment_state(self) -> tuple:
        return self.shards._shard_fingerprints([self.general_db, Path(str(self.general_db) + "-wal")])

    def _load_payments(self) -> dict:
        """Read both optional tables in one snapshot, once per consistent read."""
        path = self.general_db
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return {}
        payments = {}
        try:
            with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                db.execute("BEGIN")
                for subtype, table in ((2000, "transferTable"), (2001, "redEnvelopeTable")):
                    columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                    if not {"message_server_id", "session_name"} <= columns:
                        continue
                    fields = (
                        ("second_message_server_id", "pay_sub_type", "pay_receiver", "pay_payer")
                        if subtype == 2000 else ("sender_user_name", "hb_status", "receive_status")
                    )
                    projection = ", ".join(name if name in columns else "NULL" for name in fields)
                    for session, sid, *values in db.execute(
                        f"SELECT session_name, message_server_id, {projection} FROM {table}"
                    ):
                        if not isinstance(session, str) or not 0 < len(session) <= 256:
                            continue
                        ids = (sid, values[0]) if subtype == 2000 else (sid,)
                        for server_id in set(ids):
                            if type(server_id) is int and server_id > 0:
                                key = (session, subtype, server_id)
                                payments[key] = values if key not in payments else None
        except (sqlite3.Error, OSError):
            return {}
        return payments

    def enrich_payment(self, msg: dict, session: str) -> None:
        subtype = msg.get("sub_type")
        if not subtype:
            source = msg.get("content") or ""
            source = getattr(source, "source", source)
            if "<wcpayinfo" in source:
                subtype = extract_app_type(source)
        if subtype not in (2000, 2001) or not msg.get("server_id") or not session:
            return
        if getattr(self._reading, "payments", None) is None:
            self._reading.payment_state = self._payment_state()
            self._reading.payments = self._load_payments()
        row = self._reading.payments.get((session, subtype, msg["server_id"]))
        if not row:
            return
        key = "transfer" if subtype == 2000 else "red_packet"
        info = PaymentInfo(msg.get(key) or {})
        if subtype == 2000:
            _, status, receiver, payer = row
            if type(status) is int and status in _TRANSFER_SUBTYPE_LABELS:
                info.update(status=_TRANSFER_SUBTYPE_LABELS[status], pay_sub_type=status)
            parties = {"receiver": receiver, "payer": payer}
        else:
            sender, status, received = row
            if type(status) is int:
                info["hb_status"] = status
            if type(received) is int:
                info["receive_status"] = received
            label = _RED_ENVELOPE_RECEIVE_LABELS.get(received) or _RED_ENVELOPE_STATUS_LABELS.get(status)
            if label:
                info["status"] = label
            parties = {"sender": sender}
        info.parties = {}
        for role, uid in parties.items():
            if isinstance(uid, str) and 0 < len(uid.strip()) <= 256:
                uid = uid.strip()
                name = str(self.sender.resolve_display_name(uid))[:256]
                info.parties[uid] = name
                if subtype == 2000:
                    info[role] = name
        msg[key] = info

    def _rows_to_messages(
        self,
        tagged_rows: List[Tuple[Any, str]],
        *,
        session: str = "",
        compact: bool = False,
        max_content_bytes: int = MAX_CONTENT_BYTES,
    ) -> Tuple[List[Dict[str, Any]], int]:
        use_fast = decompress_content is _ORIG_DECOMPRESS_CONTENT
        messages: List[Dict[str, Any]] = []
        max_server_id = 0
        for r, shard_tag in tagged_rows:
            sid = r[1] or 0
            if sid > max_server_id:
                max_server_id = sid

            decoded = (
                _fast_decode(r[8], r[10], r[9], max_bytes=max_content_bytes)
                if use_fast
                else decompress_content(r[8], r[10], r[9], max_bytes=max_content_bytes)
            )

            raw_type = r[2] or 0
            base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
            sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
            packed_info = r[12] if len(r) > 12 else None

            sender_wxid, sender_name, text = resolve_source(
                self.sender, shard_tag, r[4] or 0, raw_type, decoded, compact=compact
            )

            msg_dict: Dict[str, Any] = {
                "local_id": r[0],
                "server_id": sid,
                "type": base_type,
                "sub_type": sub_type,
                "type_name": MSG_TYPE_NAMES.get(base_type, f"类型{base_type}"),
                "create_time": r[5],
                "time": fmt_time(r[5]),
                "ts": r[5],
                "sender": sender_name,
                "sender_wxid": sender_wxid,
                "content": text,
                "status": r[6],
                "shard": shard_tag,
            }
            if base_type == 34 and (transcript := extract_voice_transcript(packed_info, max_content_bytes)):
                msg_dict["voice_transcript"] = transcript
            if compact:
                _apply_compact_formatting(
                    msg_dict, text, base_type, sub_type, sender_wxid
                )
            elif base_type == 49:
                reply_sid = extract_reply_to_server_id(text, sender_wxid=sender_wxid)
                if reply_sid:
                    msg_dict["reply_to_server_id"] = reply_sid
            if base_type == 34 and compact:
                msg_dict["content"] = truncate_utf8_bytes(msg_dict["content"], max_content_bytes)
            elif base_type == 49:
                self.enrich_payment(msg_dict, session)
            messages.append(msg_dict)
        return messages, max_server_id

    def _matching_sender_ids_for_shard(
        self, shard_tag: str, sender_raw: str, sender_low: str
    ) -> Optional[List[int]]:
        """Resolve matching real_sender_ids in one shard for SQL pushdown, or None to fallback."""
        if not sender_low or sender_raw.isdigit():
            return None
        self.sender._ensure_loaded()
        with self.sender._lock:
            mapping = self.sender._name2id_cache.get(shard_tag)
            if not mapping:
                return None
            items = list(mapping.items())
        ids: List[int] = []
        for rid, wxid in items:
            if not wxid:
                continue
            disp = self.sender.resolve_display_name(wxid)
            if _sender_matches(sender_raw, sender_low, wxid, disp):
                ids.append(int(rid))
                if len(ids) > 500:
                    return None
        return sorted(ids)

    def _resolve_sender_sql_filters(
        self,
        in_attached: bool,
        overflow_entries: Any,
        sender_raw: str,
        sender_low: str,
    ) -> Tuple[bool, Optional[Tuple[str, List[Any]]], Dict[str, Tuple[str, List[Any]]], set[str]]:
        """Build per-shard SQL sender predicates when all active shards can push down."""
        att_pred: Optional[Tuple[str, List[Any]]] = None
        ovf_preds: Dict[str, Tuple[str, List[Any]]] = {}
        skip_shards: set[str] = set()

        if in_attached:
            or_clauses: List[str] = []
            or_params: List[Any] = []
            for s_key in self.shards.attached_labels():
                ids = self._matching_sender_ids_for_shard(s_key, sender_raw, sender_low)
                if ids is None:
                    return False, None, {}, set()
                if ids:
                    placeholders = ", ".join("?" for _ in ids)
                    or_clauses.append(f"(_shard = ? AND real_sender_id IN ({placeholders}))")
                    or_params.append(s_key)
                    or_params.extend(ids)
            if or_clauses:
                att_pred = ("(" + " OR ".join(or_clauses) + ")", or_params)
            else:
                skip_shards.add("__attached__")

        for shard_tag, _oconn in overflow_entries:
            ids = self._matching_sender_ids_for_shard(shard_tag, sender_raw, sender_low)
            if ids is None:
                return False, None, {}, set()
            if ids:
                placeholders = ", ".join("?" for _ in ids)
                ovf_preds[shard_tag] = (f"real_sender_id IN ({placeholders})", list(ids))
            else:
                skip_shards.add(shard_tag)

        return True, att_pred, ovf_preds, skip_shards

    @consistent_read
    def count_messages(
        self,
        username: str,
        *,
        since_time: int | None = None,
        until_time: int | None = None,
        type_: int | None = None,
        sender: str | None = None,
        include_sender: Callable[[str, str], bool] | None = None,
    ) -> int:
        """Group counts by sender, reading video bodies only for sender-aware counts."""
        raw = (sender or "").strip()
        low = raw.lower()
        filtered = bool(raw) or include_sender is not None
        clauses, values = [], []
        for clause, value in (
            ("create_time >= ?", since_time),
            ("create_time <= ?", until_time),
            ("(local_type & 0xFFFFFFFF) = ?", type_),
        ):
            if value is not None:
                clauses.append(clause)
                values.append(value)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        if filtered:
            self.sender.reload_if_changed()
        table = md5_table(username)
        total = 0
        with self.shards.pinned():
            if not self.shards.inventory_complete():
                raise sqlite3.DatabaseError("Incomplete snapshot")
            sources = [(db, f'"{table}"', label) for label, db in self.shards.get_overflow_tables().get(table, ())]
            if self.shards.table_exists(table):
                sources.append((self.shards.get_connection(), f'"v_{table}"', None))
            for db, source, label in sources:
                if not filtered:
                    total += db.execute(f"SELECT COUNT(*) FROM {source} {where}", values).fetchone()[0]
                    continue
                # Name2Id numbers are local to a shard. Never aggregate them
                # across databases before applying sender visibility.
                columns = "real_sender_id, _shard" if label is None else "real_sender_id"
                predicate = where
                if type_ in (None, 43):
                    prefix = where + " AND " if where else "WHERE "
                    video_sql = (
                        f"SELECT message_content, compress_content, WCDB_CT_message_content, {columns} "
                        f"FROM {source} {prefix}(local_type & 0xFFFFFFFF) = 43"
                    )
                    for row in db.execute(video_sql, values):
                        actor, display = self.sender.resolve_message(
                            label or row[4], row[3] or 0, 43, _fast_decompress(row[0], row[2], row[1])
                        )
                        if _sender_matches(raw, low, actor, display) and (
                            include_sender is None or include_sender(actor, display)
                        ):
                            total += 1
                    if type_ == 43:
                        continue
                    predicate = prefix + "COALESCE(local_type & 0xFFFFFFFF, 0) != 43"
                query = f"SELECT COUNT(*), {columns} FROM {source} {predicate} GROUP BY {columns}"
                with contextlib.closing(db.execute(query, values)) as counts:
                    for group in counts:
                        actor, display = self.sender.resolve(label or group[2], group[1] or 0)
                        if _sender_matches(raw, low, actor, display) and (
                            include_sender is None or include_sender(actor, display)
                        ):
                            total += group[0]
        return total

    @consistent_read
    def get_messages(
        self,
        username: str,
        limit: int = 100,
        offset: int = 0,
        since_time: Optional[int] = None,
        since_id: int = 0,
        type_: Optional[int] = None,
        until_time: Optional[int] = None,
        order: str = "asc",
        latest: bool = False,
        compact: bool = False,
        sender: Optional[str] = None,
        max_content_bytes: int = MAX_CONTENT_BYTES,
        *,
        _include_mention_targets: bool = False,
    ) -> Dict[str, Any]:
        """Fetch messages for a conversation across all shards via TEMP VIEW union."""
        if order not in ("asc", "desc"):
            raise ValueError(f"Invalid order: {order!r}; expected 'asc' or 'desc'")
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)
        self.sender.reload_if_changed()
        tname = md5_table(username)
        sender_raw = (sender or "").strip()
        sender_low = sender_raw.lower()
        desc_scan = bool(latest or order == "desc")
        order_sql = _message_order(desc_scan)

        empty_result: Dict[str, Any] = {
            "messages": [],
            "count": 0,
            "total": 0,
            "offset": offset,
            "limit": limit,
            "next_since_id": since_id,
            "username": username,
        }

        with self.shards.pinned():
            in_attached = self.shards.table_exists(tname)
            overflow_entries = self.shards.get_overflow_tables().get(tname, ())
            if not in_attached and not overflow_entries:
                return empty_result

            try:
                conn = self.shards.get_connection()
            except Exception:
                return empty_result

            where_clauses = []
            params: List[Any] = []

            if since_time is not None:
                where_clauses.append("create_time >= ?")
                params.append(since_time)

            if until_time is not None:
                where_clauses.append("create_time <= ?")
                params.append(until_time)

            if since_id > 0:
                where_clauses.append("server_id > ?")
                params.append(since_id)

            if type_ is not None:
                where_clauses.append("(local_type & 0xFFFFFFFF) = ?")
                params.append(type_)

            pushdown_ok = False
            att_pred: Optional[Tuple[str, List[Any]]] = None
            ovf_preds: Dict[str, Tuple[str, List[Any]]] = {}
            skip_shards: set[str] = set()
            if sender_low:
                pushdown_ok, att_pred, ovf_preds, skip_shards = self._resolve_sender_sql_filters(
                    in_attached, overflow_entries, sender_raw, sender_low
                )

            # Include videos regardless of Name2Id, then filter recovered identities before pagination.
            if sender_low and (not pushdown_ok or type_ in (None, 43)):
                total_count = 0
                matched_rows: List[Tuple[Any, str]] = []
                sources = [(db, tname, tag, ovf_preds.get(tag)) for tag, db in overflow_entries]
                if in_attached:
                    sources.append((conn, f"v_{tname}", None, att_pred))
                for db, source, forced, pred in sources:
                    retained = 0
                    clauses, values = list(where_clauses), list(params)
                    if pushdown_ok:
                        condition, ids = pred or ("0", [])
                        clauses.append(f"({condition} OR (local_type & 0xFFFFFFFF) = 43)")
                        values.extend(ids)
                    predicate = "WHERE " + " AND ".join(clauses) if clauses else ""
                    shard = "NULL" if forced else "_shard"
                    packed_col = voice_column(db, f'"{source}"')
                    try:
                        cur = db.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, {shard} AS _shard, {packed_col}
                            FROM "{source}" {predicate} {order_sql};
                            """,
                            values,
                        )
                        for r in cur:
                            shard_tag = forced or r[11] or "main"
                            raw_type = r[2] or 0
                            content = _fast_decompress(r[8], r[10], r[9]) if (raw_type & 0xFFFFFFFF) == 43 else ""
                            actor, display = self.sender.resolve_message(shard_tag, r[4] or 0, raw_type, content)
                            if _sender_matches(sender_raw, sender_low, actor, display):
                                total_count += 1
                                if retained < offset + limit:
                                    retained += 1
                                    matched_rows.append((r, shard_tag))
                    except sqlite3.Error as e:
                        logger.debug("Error filtering messages by sender: %s", e)

                if overflow_entries:
                    matched_rows.sort(
                        key=_message_key,
                        reverse=desc_scan,
                    )
                tagged_rows = matched_rows[offset : offset + limit]
            elif not overflow_entries:
                if "__attached__" in skip_shards:
                    return empty_result
                att_clauses = list(where_clauses)
                att_params = list(params)
                if att_pred is not None:
                    att_clauses.append(att_pred[0])
                    att_params.extend(att_pred[1])
                att_where_sql = ("WHERE " + " AND ".join(att_clauses)) if att_clauses else ""
                try:
                    count_cur = conn.execute(f'SELECT COUNT(*) FROM "v_{tname}" {att_where_sql};', att_params)
                    total_count = count_cur.fetchone()[0]
                except Exception as e:
                    logger.debug("Error querying message count: %s", e)
                    return empty_result

                att_packed = voice_column(conn, f'"v_{tname}"')
                query = f"""
                    SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                           create_time, status, source, message_content, compress_content,
                           WCDB_CT_message_content, _shard, {att_packed}
                    FROM "v_{tname}"
                    {att_where_sql}
                    {order_sql}
                    LIMIT ? OFFSET ?;
                """
                try:
                    rows = conn.execute(query, (*att_params, limit, offset)).fetchall()
                except Exception as e:
                    logger.debug("Error querying messages: %s", e)
                    return empty_result

                tagged_rows = [(r, r[11] or "main") for r in rows]
            else:
                total_count = 0
                all_rows = []
                fetch_cap = offset + limit
                if in_attached and "__attached__" not in skip_shards:
                    att_clauses = list(where_clauses)
                    att_params = list(params)
                    if att_pred is not None:
                        att_clauses.append(att_pred[0])
                        att_params.extend(att_pred[1])
                    att_where_sql = ("WHERE " + " AND ".join(att_clauses)) if att_clauses else ""
                    att_packed = voice_column(conn, f'"v_{tname}"')
                    try:
                        total_count += conn.execute(
                            f'SELECT COUNT(*) FROM "v_{tname}" {att_where_sql};', att_params
                        ).fetchone()[0]
                        rows = conn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, _shard, {att_packed}
                            FROM "v_{tname}"
                            {att_where_sql}
                            {order_sql}
                            LIMIT ?;
                            """,
                            (*att_params, fetch_cap),
                        ).fetchall()
                        all_rows.extend((r, r[11] or "main") for r in rows)
                    except Exception as e:
                        logger.debug("Error querying attached shard messages: %s", e)

                for shard_tag, oconn in overflow_entries:
                    if shard_tag in skip_shards:
                        continue
                    ov_clauses = list(where_clauses)
                    ov_params = list(params)
                    if shard_tag in ovf_preds:
                        ov_clauses.append(ovf_preds[shard_tag][0])
                        ov_params.extend(ovf_preds[shard_tag][1])
                    ov_where_sql = ("WHERE " + " AND ".join(ov_clauses)) if ov_clauses else ""
                    ov_packed = voice_column(oconn, f'"{tname}"')
                    try:
                        total_count += oconn.execute(
                            f'SELECT COUNT(*) FROM "{tname}" {ov_where_sql};', ov_params
                        ).fetchone()[0]
                        rows = oconn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, NULL AS _shard, {ov_packed}
                            FROM "{tname}"
                            {ov_where_sql}
                            {order_sql}
                            LIMIT ?;
                            """,
                            (*ov_params, fetch_cap),
                        ).fetchall()
                        all_rows.extend((r, shard_tag) for r in rows)
                    except Exception as e:
                        logger.debug("Error querying overflow shard %s: %s", shard_tag, e)

                all_rows.sort(
                    key=_message_key,
                    reverse=desc_scan,
                )
                tagged_rows = all_rows[offset : offset + limit]

            if latest and order == "asc":
                tagged_rows = list(reversed(tagged_rows))

            messages, batch_max_sid = self._rows_to_messages(
                tagged_rows, session=username, compact=compact, max_content_bytes=max_content_bytes
            )
            if _include_mention_targets:
                # Only internal mention scans need recipients. Never return raw source XML.
                from chatvault_mcp.db.open_loops import extract_at_userlist

                for msg, (row, _) in zip(messages, tagged_rows):
                    if row[7]:
                        msg["_mention_targets"] = extract_at_userlist(_fast_decode(row[7]))
            max_server_id = max(since_id, batch_max_sid)

            return {
                "messages": messages,
                "count": len(messages),
                "total": total_count,
                "offset": offset,
                "limit": limit,
                "next_since_id": max_server_id,
                "username": username,
            }

    # Alias for legacy core protocol
    messages = get_messages

    def _transcript_sources(self, session: str) -> List[Tuple[sqlite3.Connection, str, Optional[str], str]]:
        table = md5_table(session)
        if not self.shards.inventory_complete():
            raise sqlite3.DatabaseError("Incomplete snapshot")
        sources = [(db, f'"{table}"', tag, "NULL") for tag, db in self.shards.get_overflow_tables().get(table, ())]
        if self.shards.table_exists(table):
            if not self.shards.ensure_table_view(table):
                raise sqlite3.DatabaseError("Unavailable message view")
            sources.append((self.shards.get_connection(), f'"v_{table}"', None, "_shard"))
        return sources

    def iter_message_streams(self) -> Iterator[tuple[sqlite3.Connection, str, str, int]]:
        """Yield pinned regular chat tables and their append positions across all physical shards."""
        with self.shards.pinned():
            streams = list(self.shards.iter_shard_connections())
            if not self.shards.inventory_complete() or len(streams) != len(self.shards.discover_shards()):
                raise sqlite3.DatabaseError("Incomplete message snapshot")
            for shard, db in streams:
                if shard.startswith("biz_"):
                    continue
                tables = db.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name GLOB 'Msg_*'")
                for (table,) in tables:
                    if re.fullmatch(r"Msg_[0-9a-f]{32}", table):
                        end = db.execute(f'SELECT MAX(rowid) FROM main."{table}"').fetchone()[0] or 0
                        yield db, shard, table, end

    def iter_appended_messages(
        self, db: sqlite3.Connection, shard: str, session: str, after_rowid: int,
    ) -> Iterator[dict]:
        """Read arrivals in insertion order on one pinned shard, including backdated rows."""
        table = f'"{md5_table(session)}"'
        packed = voice_column(db, table, main=True)
        rows = db.execute(
            f"""SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                       create_time, status, source, message_content, compress_content,
                       WCDB_CT_message_content, NULL, {packed}
                FROM main.{table} WHERE rowid > ? ORDER BY rowid""", (after_rowid,),
        )
        while batch := rows.fetchmany(128):
            messages, _ = self._rows_to_messages([(row, shard) for row in batch], session=session)
            for row, message in zip(batch, messages):
                message["session"] = session
                message["source"] = decompress_content(row[7])
                yield message

    def iter_transcript(
        self, session: str, *, message_type: int | None = None, window: tuple[int, int] | None = None,
    ) -> Iterator[dict]:
        """Stream chronologically, filtering type and [since, until) before decoding.

        The caller must check source revisions before publishing results.
        """
        self.sender.reload_if_changed()
        with self.shards.pinned():
            sources = self._transcript_sources(session)
            streams = (
                _ordered_rows(source, None, -1, message_type=message_type, window=window)
                for source in sources
            )
            merged = heapq.merge(*streams, key=_message_key)
            while batch := list(itertools.islice(merged, 128)):
                messages, _ = self._rows_to_messages(batch, session=session)
                yield from messages

    @consistent_read
    def export_page(
        self, session: str, position: tuple | None, limit: int = 128, *, message_type: int | None = None
    ) -> tuple[list[dict[str, Any]], tuple | None]:
        """Read a bounded transcript page. Reject ties that would skip a row at a page boundary."""
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid export page size")
        self.sender.reload_if_changed()
        with self.shards.pinned():
            sources = self._transcript_sources(session)
            rows = _ordered_window(sources, position, limit + 1, message_type=message_type)
            next_position = None
            if len(rows) > limit:
                next_position = _message_key(rows[limit - 1])
                if next_position >= _message_key(rows[limit]):
                    raise sqlite3.DatabaseError("Ambiguous export position")
            messages, _ = self._rows_to_messages(rows[:limit], session=session, compact=False)
            return messages, next_position

    def message_revision(self, *, include_metadata: bool = False) -> tuple:
        """Detect shard replacement or journal changes across related reads."""
        shards = self.shards.discover_shards()
        if include_metadata:
            shards = [*shards, self.contact_db, self.session_db]
        journals = [Path(str(path) + "-wal") for path in shards]
        return self.shards._shard_fingerprints([*shards, *journals])

    @consistent_read
    def get_context(
        self,
        session: str,
        *,
        server_id: int | str | None = None,
        around_time: Optional[int] = None,
        before: int = 10,
        after: int = 10,
        compact: bool = True,
    ) -> Dict[str, Any]:
        """Fetch chronological messages before and after an anchor server_id or timestamp."""
        if server_id is None and around_time is None:
            raise ValueError("Provide either server_id or around_time")
        before = max(0, min(int(before), 100))
        after = max(0, min(int(after), 100))
        self.sender.reload_if_changed()

        tname = md5_table(session)
        tinfo = self.resolve_table_info(tname)
        chat_name = tinfo["chat_name"] if tinfo["session"] else self.sender.resolve_display_name(session)
        is_group = session.endswith("@chatroom") if session else bool(tinfo["is_group"])

        empty_ctx: Dict[str, Any] = {
            "found": False,
            "session": session,
            "chat_name": chat_name,
            "is_group": is_group,
            "anchor_server_id": server_id,
            "before_count": 0,
            "after_count": 0,
            "messages": [],
        }

        with self.shards.pinned():
            revision = self.message_revision()
            in_attached = self.shards.table_exists(tname)
            overflow_entries = self.shards.get_overflow_tables().get(tname, ())
            if not self.shards.inventory_complete():
                return {**empty_ctx, "incomplete": True}
            if not in_attached and not overflow_entries:
                return empty_ctx

            try:
                conn = self.shards.get_connection()
            except Exception:
                return empty_ctx

            sources: List[Tuple[sqlite3.Connection, str, Optional[str], str]] = []
            if in_attached and self.shards.ensure_table_view(tname):
                sources.append((conn, f'"v_{tname}"', None, "_shard"))
            for shard_tag, oconn in overflow_entries:
                sources.append((oconn, f'"{tname}"', shard_tag, "NULL"))

            anchor: Optional[Tuple[Any, str]] = None
            if server_id is not None:
                if isinstance(server_id, str):
                    numeric = server_id.strip()
                    if not numeric.isascii() or not numeric.isdigit() or len(numeric) > 19:
                        return empty_ctx
                    server_id = int(numeric)
                if type(server_id) is not int or not 0 < server_id <= 2**63 - 1:
                    return empty_ctx
                for src_conn, tbl_expr, forced_shard, shard_col in sources:
                    packed_col = voice_column(src_conn, tbl_expr)
                    try:
                        rows = src_conn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, {shard_col}, {packed_col}
                            FROM {tbl_expr}
                            WHERE server_id = ?
                            LIMIT 2;
                            """,
                            (server_id,),
                        ).fetchall()
                    except sqlite3.DatabaseError:
                        return {**empty_ctx, "incomplete": True}
                    if len(rows) > 1 or (rows and anchor is not None):
                        return {**empty_ctx, "ambiguous": True}
                    if rows:
                        row = rows[0]
                        anchor = (row, forced_shard or row[11] or "main")
            else:
                target_ts = int(around_time)  # type: ignore[arg-type]
                anchor_candidates: List[Tuple[Any, str]] = []
                for src_conn, tbl_expr, forced_shard, shard_col in sources:
                    packed_col = voice_column(src_conn, tbl_expr)
                    for cond, dir_sql in (
                        ("create_time <= ?", _message_order(True, attached=forced_shard is None)),
                        ("create_time >= ?", _message_order(False, attached=forced_shard is None)),
                    ):
                        try:
                            row = src_conn.execute(
                                f"""
                                SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                       create_time, status, source, message_content, compress_content,
                                       WCDB_CT_message_content, {shard_col}, {packed_col}
                                FROM {tbl_expr}
                                WHERE {cond}
                                {dir_sql}
                                LIMIT 1;
                                """,
                                (target_ts,),
                            ).fetchone()
                            if row is not None:
                                anchor_candidates.append((row, forced_shard or row[11] or "main"))
                        except sqlite3.DatabaseError:
                            return {**empty_ctx, "incomplete": True}
                if anchor_candidates:
                    anchor = min(
                        anchor_candidates,
                        key=lambda item: (
                            abs((item[0][5] or 0) - target_ts),
                            0 if (item[0][5] or 0) <= target_ts else 1,
                            _message_key(item),
                        ),
                    )

            if anchor is None:
                return empty_ctx

            anchor_row, _ = anchor
            position = _message_key(anchor)

            try:
                before_pool = _ordered_window(sources, position, before, earlier=True)
                after_pool = _ordered_window(sources, position, after)
            except sqlite3.DatabaseError:
                return {**empty_ctx, "incomplete": True}
            if self.message_revision() != revision:
                return {**empty_ctx, "incomplete": True}
            combined_tagged = [*before_pool, anchor, *after_pool]
            msgs, _ = self._rows_to_messages(combined_tagged, session=session, compact=compact)
            anchor_idx = len(before_pool)
            if 0 <= anchor_idx < len(msgs):
                msgs[anchor_idx]["is_anchor"] = True

            return {
                "found": True,
                "session": session,
                "chat_name": chat_name,
                "is_group": is_group,
                "anchor_server_id": anchor_row[1] or 0,
                "before_count": len(before_pool),
                "after_count": len(after_pool),
                "messages": msgs,
            }

    @consistent_read
    def search_messages(
        self,
        query: str,
        limit: int = 50,
        session: Optional[str] = None,
        max_scan_per_chat: Optional[int] = None,
        since_time: Optional[int] = None,
        until_time: Optional[int] = None,
        offset: int = 0,
        type_: Optional[int] = None,
        sender: Optional[str] = None,
        compact: bool = False,
        order_by_recency: bool = True,
        excluded_sessions: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Search chat history (verified shadow prefilter for global queries, newest first)."""
        limit = max(1, min(limit, 1000))
        offset = max(0, int(offset))
        if not query or not query.strip():
            return []
        if max_scan_per_chat is not None and max_scan_per_chat <= 0:
            return []

        sender_raw = (sender or "").strip()
        sender_low = sender_raw.lower()
        excluded_set = {str(s).strip() for s in (excluded_sessions or ()) if s}
        self.sender.reload_if_changed()

        if session and session in excluded_set:
            return []
        excluded_tables = {md5_table(s) for s in excluded_set}

        with self.shards.pinned():
            try:
                conn = self.shards.get_connection()
            except Exception:
                return []

            results: List[Dict[str, Any]] = []
            attached_tables = set(self.shards.list_chat_tables())
            overflow_tables = self.shards.get_overflow_tables()

            self._ensure_table_map()
            if session:
                tname = md5_table(session)
                target_tables = [tname] if self.shards.table_exists_anywhere(tname) else []
            else:
                all_tables = self.shards.list_all_chat_tables()
                if order_by_recency and self._active_table_order:
                    avail = set(all_tables)
                    ordered_head = [t for t in self._active_table_order if t in avail]
                    seen_head = set(ordered_head)
                    target_tables = ordered_head + [t for t in all_tables if t not in seen_head]
                else:
                    target_tables = all_tables
                if excluded_tables:
                    target_tables = [t for t in target_tables if t not in excluded_tables]

            where_clauses: List[str] = []
            where_params: List[Any] = []
            if since_time is not None:
                where_clauses.append("create_time >= ?")
                where_params.append(int(since_time))
            if until_time is not None:
                where_clauses.append("create_time <= ?")
                where_params.append(int(until_time))
            if type_ is not None:
                where_clauses.append("(local_type & 0xFFFFFFFF) = ?")
                where_params.append(int(type_))
            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

            query_lower = query.lower()
            ensure_view = self.shards.ensure_table_view
            resolve_sender = self.sender.resolve_message
            use_fast_decomp = decompress_content is _ORIG_DECOMPRESS_CONTENT
            decomp_fn = _fast_decompress if use_fast_decomp else decompress_content
            global_order = session is None and max_scan_per_chat is None and order_by_recency
            candidates = {}
            verify = False
            if global_order and use_fast_decomp:
                candidates = self._shadow.candidates(self.shards.discover_shards(), query_lower)
                # The index is verified against files on disk, so it cannot vouch for an older connection.
                current = self.shards.connection_is_current()
                if not current:
                    candidates = {}
                verify = current and not where_sql and not sender_low and self._shadow.needs_coverage()

            def table_hits(tname: str, cutoff: Optional[int] = None):
                ids = candidates.get(tname)
                if ids is not None and not ids:
                    return
                sql_where = where_sql
                params = where_params
                if ids:
                    sql_where += (" AND " if sql_where else "WHERE ") + "local_id IN (" + ",".join("?" for _ in ids) + ")"
                    params = [*where_params, *ids]
                if cutoff is not None:
                    sql_where += (" AND " if sql_where else "WHERE ") + "create_time >= ?"
                    params = [*params, cutoff]
                coverage = Coverage() if verify and cutoff is None else None
                table_info = self._lookup_table_info(tname)
                resolved_session = table_info["session"] or session
                resolved_chat_name = table_info["chat_name"]
                if not table_info["session"] and session:
                    resolved_chat_name = self.sender.resolve_display_name(session)
                resolved_is_group = (
                    session.endswith("@chatroom")
                    if (not table_info["session"] and session)
                    else bool(table_info["is_group"])
                )

                sources = [(oconn, f'"{tname}"', shard) for shard, oconn in overflow_tables.get(tname, ())]
                if tname in attached_tables and ensure_view(tname):
                    sources.append((conn, f'"v_{tname}"', None))

                def stream(cur: sqlite3.Cursor, forced_shard: Optional[str]):
                    nonlocal coverage
                    try:
                        for row in cur:
                            yield row, forced_shard or row[7] or "main"
                    except sqlite3.OperationalError:
                        coverage = None
                        return

                with contextlib.ExitStack() as stack:
                    streams = []
                    for src_conn, table, forced_shard in sources:
                        shard_column = "_shard" if forced_shard is None else "NULL"
                        packed_col = voice_column(src_conn, table)
                        order = _message_order(True, attached=forced_shard is None)
                        sql = f"""
                            SELECT local_id, server_id, local_type, create_time, message_content,
                                   compress_content, WCDB_CT_message_content, {shard_column}, real_sender_id, sort_seq, {packed_col}
                            FROM {table} {sql_where} {order}
                        """
                        cur = stack.enter_context(contextlib.closing(src_conn.cursor()))
                        cur.row_factory = None
                        try:
                            if max_scan_per_chat is None:
                                cur.execute(sql, params)
                            else:
                                cur.execute(sql + " LIMIT ?", (*params, max_scan_per_chat))
                        except sqlite3.OperationalError:
                            coverage = None
                            continue
                        streams.append(stream(cur, forced_shard))

                    def key(item: tuple[Any, str]):
                        row, shard = item
                        return row[3] or 0, row[9] or 0, row[0] or 0, row[1] or 0, shard

                    merged = heapq.merge(*streams, key=key, reverse=True)
                    for r, shard_tag in itertools.islice(merged, max_scan_per_chat):
                        mc = r[4]
                        cc = r[5]
                        if (
                            use_fast_decomp
                            and (cc is None or cc == b"")
                            and type(mc) is str
                            and len(mc) * 4 <= MAX_CONTENT_BYTES
                        ):
                            content = clean_content(mc)
                        else:
                            content = decomp_fn(mc, r[6], cc)
                        normalized = content.lower()
                        transcript = extract_voice_transcript(r[10]) if r[10] else None
                        if coverage is not None:
                            if type(r[0]) is int and (not transcript or coverage.include_voice(r[0])):
                                coverage.add(r[0], normalized)
                            else:
                                coverage = None

                        if query_lower not in normalized and not (transcript and query_lower in transcript.lower()):
                            continue

                        raw_type = r[2] or 0
                        base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
                        sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
                        sender_wxid, sender_name = resolve_sender(shard_tag, r[8] or 0, r[2] or 0, content)
                        if not _sender_matches(sender_raw, sender_low, sender_wxid, sender_name):
                            continue

                        hit: Dict[str, Any] = {
                            "table": tname,
                            "session": resolved_session,
                            "chat_name": resolved_chat_name,
                            "is_group": resolved_is_group,
                            "local_id": r[0],
                            "server_id": r[1],
                            "type": base_type,
                            "sub_type": sub_type,
                            "type_name": MSG_TYPE_NAMES.get(
                                base_type, f"类型{base_type}"
                            ),
                            "create_time": r[3],
                            "time": fmt_time(r[3]),
                            "content": content,
                            "shard": shard_tag,
                            "sender": sender_name,
                            "sender_wxid": sender_wxid,
                        }

                        if transcript:
                            hit["voice_transcript"] = transcript
                            if not compact:
                                hit["snippet"] = extract_match_snippet(
                                    transcript if query_lower in transcript.lower() else content, query
                                )
                        if compact:
                            fmt = _apply_compact_formatting(
                                hit, content, base_type, sub_type, sender_wxid
                            )
                            quoted_c = str(fmt.get("quoted", {}).get("content") or "")
                            extra = _compact_mini_program_text(fmt)
                            compact_text = str(hit["content"])
                            if fmt["is_compact_summary"]:
                                if (
                                    query_lower not in compact_text.lower()
                                    and query_lower not in quoted_c.lower()
                                    and query_lower not in extra.lower()
                                ):
                                    continue
                            snippet_source = compact_text
                            if (
                                extra
                                and query_lower not in compact_text.lower()
                                and query_lower not in quoted_c.lower()
                            ):
                                snippet_source = extra
                            hit["snippet"] = extract_match_snippet(
                                content if base_type == 1 else snippet_source, query
                            )
                        if base_type == 49:
                            self.enrich_payment(hit, resolved_session or tname)

                        yield key((r, shard_tag)), hit

                    if coverage is not None:
                        self._shadow.shards[tname] = coverage

            # Small global pages need only the best visible hits so far. Visit
            # chats in the original order to preserve the stable cross-chat tie.
            need = offset + limit
            if global_order and need <= 500 and not candidates and not where_sql:
                stats = self.shards.table_stats()
                best = []
                for tname in target_tables:
                    cutoff = best[-1][0][0] if len(best) == need else None
                    item = stats.get(tname)
                    if item and item.bounded and (not item.count or (cutoff is not None and item.last < cutoff)):
                        continue
                    # NULL times sort as zero in the original stream, but a
                    # SQL comparison would discard them even at a zero cutoff.
                    with contextlib.closing(table_hits(tname, cutoff if item and item.bounded else None)) as stream:
                        merged = heapq.merge(best, stream, key=lambda item: item[0], reverse=True)
                        best = list(itertools.islice(merged, need))
                if verify and len(best) == need:
                    # A pruned page cannot establish full shadow coverage.
                    # Avoid scanning the entire index for just a few chats.
                    self._shadow.shards.clear()
                return [hit for _, hit in best[offset:]]

            # Merge sorted streams with one pending hit per chat. A deep offset
            # must not keep every earlier message body alive.
            with contextlib.ExitStack() as stack:
                sources = (stack.enter_context(contextlib.closing(table_hits(t))) for t in target_tables)
                ordered = (
                    heapq.merge(*sources, key=lambda item: item[0], reverse=True)
                    if global_order else itertools.chain.from_iterable(sources)
                )
                for pos, (_, hit) in enumerate(ordered):
                    if pos >= offset:
                        results.append(hit)
                        if len(results) == limit:
                            break
            return results

    # Aliases for legacy core protocol
    search = search_messages
    search_all = search_messages

    @consistent_read
    def list_contacts(
        self,
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """List and search contacts with literal LIKE pattern matching."""
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)

        if not self.contact_db.exists():
            return []

        results: List[Dict[str, Any]] = []
        with self._lock:
            try:
                with contextlib.closing(
                    sqlite3.connect(
                        read_uri(self.contact_db, standalone=self.standalone), uri=True
                    )
                ) as db:
                    db.row_factory = sqlite3.Row
                    sql = "SELECT id, username, alias, remark, nick_name FROM contact"
                    params: List[Any] = []
                    if query:
                        # Escape %, _, \ for literal matching
                        escaped = (
                            query.replace("\\", "\\\\")
                            .replace("%", "\\%")
                            .replace("_", "\\_")
                        )
                        pattern = f"%{escaped}%"
                        sql += (
                            " WHERE username LIKE ? ESCAPE '\\' OR alias LIKE ? ESCAPE '\\' "
                            "OR remark LIKE ? ESCAPE '\\' OR nick_name LIKE ? ESCAPE '\\'"
                        )
                        params.extend([pattern, pattern, pattern, pattern])

                    sql += " ORDER BY username LIMIT ? OFFSET ?;"
                    params.extend([limit, offset])

                    cur = db.execute(sql, params)
                    for r in cur.fetchall():
                        results.append(
                            {
                                "id": r["id"],
                                "username": r["username"],
                                "alias": r["alias"],
                                "remark": r["remark"],
                                "nick_name": r["nick_name"],
                            }
                        )
            except Exception as e:
                logger.debug("Error querying contacts: %s", e)

            return results

    # Alias for legacy core protocol
    contacts = list_contacts

    @consistent_read
    def get_group_members(
        self,
        group: str,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Read stored group chatroom members from contact.db (non-live snapshot)."""
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        empty_result: Dict[str, Any] = {
            "schema": "wechat.core.v1",
            "group": group,
            "owner": "",
            "members": [],
            "total": 0,
            "unresolved_count": 0,
            "offset": offset,
            "limit": limit,
            "has_more": False,
            "freshness": int(time.time()),
        }
        if not group or not self.contact_db.exists():
            return empty_result

        with self._lock:
            try:
                with contextlib.closing(
                    sqlite3.connect(
                        read_uri(self.contact_db, standalone=self.standalone), uri=True
                    )
                ) as db:
                    db.row_factory = sqlite3.Row
                    tables = {
                        r[0]
                        for r in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table';"
                        ).fetchall()
                    }
                    if "chat_room" not in tables or "chatroom_member" not in tables:
                        return empty_result

                    room_row = db.execute(
                        "SELECT id, owner FROM chat_room WHERE username = ? LIMIT 1;",
                        (group,),
                    ).fetchone()
                    if not room_row:
                        return empty_result

                    room_id = room_row["id"]
                    owner = room_row["owner"] or ""
                    total = db.execute(
                        "SELECT COUNT(*) FROM chatroom_member WHERE room_id = ?;",
                        (room_id,),
                    ).fetchone()[0]

                    has_contact = "contact" in tables
                    has_name2id = "name2id" in tables

                    if has_contact and has_name2id:
                        username_expr = "COALESCE(NULLIF(n.username, ''), c.username, '')"
                        joins = (
                            "LEFT JOIN contact c ON c.id = m.member_id "
                            "LEFT JOIN name2id n ON n.rowid = m.member_id"
                        )
                        cols_sql = "c.nick_name, c.remark, c.alias"
                    elif has_contact:
                        username_expr = "COALESCE(c.username, '')"
                        joins = "LEFT JOIN contact c ON c.id = m.member_id"
                        cols_sql = "c.nick_name, c.remark, c.alias"
                    elif has_name2id:
                        username_expr = "COALESCE(n.username, '')"
                        joins = "LEFT JOIN name2id n ON n.rowid = m.member_id"
                        cols_sql = "'' AS nick_name, '' AS remark, '' AS alias"
                    else:
                        username_expr = "''"
                        joins = ""
                        cols_sql = "'' AS nick_name, '' AS remark, '' AS alias"

                    unresolved_row = db.execute(
                        f"SELECT COUNT(*) FROM chatroom_member m {joins} "
                        f"WHERE m.room_id = ? AND {username_expr} = '';",
                        (room_id,),
                    ).fetchone()
                    unresolved_count = int(unresolved_row[0]) if unresolved_row else 0

                    rows = db.execute(
                        f"""
                        SELECT m.member_id, {username_expr} AS username, {cols_sql}
                        FROM chatroom_member m
                        {joins}
                        WHERE m.room_id = ?
                        ORDER BY m.rowid ASC
                        LIMIT ? OFFSET ?;
                        """,
                        (room_id, limit, offset),
                    ).fetchall()

                    members: List[Dict[str, Any]] = []
                    for r in rows:
                        uname = r["username"] or ""
                        nick = r["nick_name"] or ""
                        remark = r["remark"] or ""
                        alias = r["alias"] or ""
                        display = remark or nick or alias or (
                            self.sender.resolve_display_name(uname) if uname else str(r["member_id"])
                        )
                        members.append(
                            {
                                "member_id": r["member_id"],
                                "username": uname,
                                "nick_name": nick,
                                "remark": remark,
                                "alias": alias,
                                "display_name": display,
                                "is_owner": bool(uname and owner and uname == owner),
                            }
                        )

                    return {
                        "schema": "wechat.core.v1",
                        "group": group,
                        "owner": owner,
                        "members": members,
                        "total": int(total),
                        "unresolved_count": unresolved_count,
                        "offset": offset,
                        "limit": limit,
                        "has_more": (offset + len(members)) < int(total),
                        "freshness": int(time.time()),
                    }
            except Exception as e:
                logger.debug("Error querying group members: %s", e)
                return empty_result

    @consistent_read
    def get_message_by_server_id(
        self, session: str, server_id: Union[int, str]
    ) -> Optional[Dict[str, Any]]:
        """Return an unambiguous, positive server ID only within this session."""
        if not session:
            return None
        try:
            sid = int(str(server_id).strip())
        except (TypeError, ValueError):
            return None
        result = self.get_context(session, server_id=sid, before=0, after=0, compact=False)
        if not result["found"]:
            return None
        message = result["messages"][0]
        return {"session": session, **{k: v for k, v in message.items() if k not in ("is_anchor", "ts", "status")}}

    def media_packed_info(self, session: str, msg: Dict[str, Any]) -> bytes | None:
        """Read optional metadata only for the selected media row, never for chat listings."""
        if not {"local_id", "server_id", "create_time", "type", "shard"} <= msg.keys():
            return None
        table = md5_table(session)
        with self.shards.pinned():
            try:
                for label, conn in self.shards.iter_shard_connections():
                    if label != msg.get("shard"):
                        continue
                    # Qualify main to bypass temporary union views on mixed schema archives.
                    rows = conn.execute(
                        f'SELECT packed_info_data FROM main."{table}" '
                        'WHERE local_id=? AND server_id=? AND create_time=? AND (local_type & 4294967295)=? '
                        "AND typeof(packed_info_data)='blob' AND length(packed_info_data)<=65536 LIMIT 2",
                        (msg["local_id"], msg["server_id"], msg["create_time"], msg["type"]),
                    ).fetchall()
                    return rows[0][0] if len(rows) == 1 else None
            except (sqlite3.Error, FileNotFoundError):
                pass  # Older message tables have no packed_info_data.
        return None

    @consistent_read
    def iter_media_messages(
        self,
        session: str = "",
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
        *,
        visible: Optional[Callable[[dict], bool]] = None,
        allowed_sessions: Optional[Iterable[str]] = None,
        server_ids: Optional[set[int]] = None,
    ) -> List[Dict[str, Any]]:
        """Read recent visible media or verify a batch of exact index sources."""
        if server_ids is not None and (not server_ids or not session):
            return []
        scan_cap = max(1, min(int(limit), 200)) * 4
        if session:
            sessions = [session]
        elif allowed_sessions is not None:
            sessions = list(allowed_sessions)[:25]
        else:
            sessions = [c["username"] for c in self.list_chats(limit=25) if c.get("username")]

        collected: List[Dict[str, Any]] = []
        decomp_fn = _fast_decompress if decompress_content is _ORIG_DECOMPRESS_CONTENT else decompress_content
        with self.shards.pinned():
            try:
                conn = self.shards.get_connection()
            except Exception:
                return []

            if server_ids is not None and not self.shards.inventory_complete():
                return []
            overflow_tables = self.shards.get_overflow_tables()
            for sess in sessions:
                tname = md5_table(sess)
                in_attached = self.shards.table_exists(tname)
                overflow_entries = overflow_tables.get(tname, ())
                if not in_attached and not overflow_entries:
                    continue
                clauses = ["(local_type & 0xFFFFFFFF) IN (3, 34, 43, 49)"]
                params: List[Any] = []
                if since and int(since) > 0:
                    clauses.append("create_time >= ?")
                    params.append(int(since))
                if until is not None:
                    clauses.append("create_time <= ?")
                    params.append(int(until))
                where_sql = " AND ".join(clauses)

                if server_ids is not None:
                    where_sql = "server_id IN (" + ",".join("?" for _ in server_ids) + ")"
                    params = list(server_ids)
                sources = [(c, tname, "NULL", tag) for tag, c in overflow_entries]
                if in_attached:
                    sources.insert(0, (conn, f"v_{tname}", "_shard", "main"))
                for db, table, shard, fallback in sources:
                    try:
                        rows = db.execute(
                            f"SELECT local_id, server_id, local_type, create_time, message_content, "
                            f"compress_content, WCDB_CT_message_content, {shard}, real_sender_id "
                            f'FROM "{table}" WHERE {where_sql} ORDER BY create_time DESC LIMIT ?',
                            (*params, -1 if visible or server_ids is not None else scan_cap),
                        )
                        accepted = 0
                        for r in rows:
                            text = decomp_fn(r[4], r[6], r[5])
                            raw_type = r[2] or 0
                            tag = r[7] or fallback
                            actor, display = self.sender.resolve_message(tag, r[8] or 0, raw_type, text)
                            msg = {
                                "session": sess, "sender_wxid": actor, "sender": display,
                                "local_id": r[0], "server_id": r[1],
                                "type": raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type,
                                "sub_type": (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0,
                                "create_time": r[3] or 0, "content": text, "shard": tag,
                            }
                            if visible and not visible(msg):
                                continue
                            collected.append(msg)
                            accepted += 1
                            if server_ids is None and accepted >= scan_cap:
                                break
                    except sqlite3.OperationalError:
                        if server_ids is not None:
                            return []  # Cannot establish uniqueness across shards.
        if server_ids is not None:
            return collected
        collected.sort(key=lambda item: (item["create_time"], item["server_id"] or 0), reverse=True)
        return collected[:scan_cap]

    @consistent_read
    def fetch_message_keyset_batch(
        self,
        username: str,
        *,
        limit: int = 100,
        since_time: Optional[int] = None,
        until_time: Optional[int] = None,
        type_: Optional[int] = None,
        sender: Optional[str] = None,
        desc: bool = False,
        after_key: Optional[Tuple[int, int, int, int, int, str]] = None,
        initial_offset: int = 0,
        compact: bool = False,
    ) -> Tuple[List[Tuple[Tuple[int, int, int, int, int, str], Dict[str, Any]]], bool]:
        """Fetch one keyset-ordered batch without COUNT(*) using 0.9.0 DB order:
        (create_time, sort_seq, 0, local_id, server_id, shard).
        """
        eff_limit = max(1, min(int(limit), 5000))
        eff_offset = max(0, int(initial_offset)) if after_key is None else 0
        self.sender.reload_if_changed()
        tname = md5_table(username)
        sender_raw = (sender or "").strip()
        sender_low = sender_raw.lower()
        att_order = _message_order(desc, attached=True)
        ov_order = _message_order(desc, attached=False)

        def _row_key(item: Tuple[Any, str]) -> Tuple[int, int, int, int, int, str]:
            row, shard_tag = item
            return (
                int(row[5] or 0),
                int(row[3] or 0),
                0,
                int(row[0] or 0),
                int(row[1] or 0),
                str(shard_tag),
            )

        def _keyset_predicate(
            key: Optional[Tuple[int, int, int, int, int, str]],
            *,
            forced_shard: Optional[str],
        ) -> Tuple[Optional[str], List[Any]]:
            if key is None:
                return None, []
            c_ct, c_ss, c_src, c_lid, c_sid, c_sh = key
            if c_src == 0:
                op = "<" if desc else ">"
                fields = ", ".join((*_ORDER_FIELDS, "COALESCE(_shard, 'main')" if forced_shard is None else "?"))
                prefix = [] if forced_shard is None else [forced_shard]
                return f"({fields}) {op} (?, ?, ?, ?, ?)", [*prefix, c_ct, c_ss, c_lid, c_sid, c_sh]
            op = "<=" if desc else ">"
            return f"(COALESCE(create_time, 0), COALESCE(sort_seq, 0)) {op} (?, ?)", [c_ct, c_ss]

        with self.shards.pinned():
            in_attached = self.shards.table_exists(tname)
            overflow_entries = self.shards.get_overflow_tables().get(tname, ())
            if not in_attached and not overflow_entries:
                return [], False
            try:
                conn = self.shards.get_connection()
            except Exception:
                return [], False

            base_clauses: List[str] = []
            base_params: List[Any] = []
            if since_time is not None:
                base_clauses.append("create_time >= ?")
                base_params.append(int(since_time))
            if until_time is not None:
                base_clauses.append("create_time <= ?")
                base_params.append(int(until_time))
            if type_ is not None:
                base_clauses.append("(local_type & 0xFFFFFFFF) = ?")
                base_params.append(int(type_))

            pushdown_ok = False
            att_pred: Optional[Tuple[str, List[Any]]] = None
            ovf_preds: Dict[str, Tuple[str, List[Any]]] = {}
            skip_shards: set[str] = set()
            if sender_low:
                pushdown_ok, att_pred, ovf_preds, skip_shards = self._resolve_sender_sql_filters(
                    in_attached, overflow_entries, sender_raw, sender_low
                )

            def _fetch_raw_window(
                seek_key: Optional[Tuple[int, int, int, int, int, str]],
                fetch_n: int,
                *,
                sql_offset: int = 0,
                use_sender_pushdown: bool = True,
            ) -> List[Tuple[Any, str]]:
                def _run_src(
                    src_conn: sqlite3.Connection,
                    tbl_expr: str,
                    forced_shard: Optional[str],
                    extra_pred: Optional[Tuple[str, List[Any]]],
                    lim_n: int,
                    off_n: int,
                ) -> List[Tuple[Any, str]]:
                    clauses = list(base_clauses)
                    params = list(base_params)
                    if extra_pred is not None:
                        clauses.append(extra_pred[0])
                        params.extend(extra_pred[1])
                    ks_sql, ks_params = _keyset_predicate(seek_key, forced_shard=forced_shard)
                    if ks_sql:
                        clauses.append(ks_sql)
                        params.extend(ks_params)
                    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                    shard_col = "_shard" if forced_shard is None else "NULL AS _shard"
                    ord_sql = att_order if forced_shard is None else ov_order
                    lim_sql = "LIMIT ? OFFSET ?" if off_n else "LIMIT ?"
                    lim_args = (lim_n, off_n) if off_n else (lim_n,)
                    rows = src_conn.execute(
                        f"""
                        SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                               create_time, status, source, message_content, compress_content,
                               WCDB_CT_message_content, {shard_col}, {voice_column(src_conn, tbl_expr)}
                        FROM {tbl_expr}
                        {where_sql}
                        {ord_sql}
                        {lim_sql};
                        """,
                        (*params, *lim_args),
                    ).fetchall()
                    return [(r, forced_shard or r[11] or "main") for r in rows]

                if not overflow_entries:
                    if not in_attached or (use_sender_pushdown and "__attached__" in skip_shards):
                        return []
                    return _run_src(
                        conn,
                        f'"v_{tname}"',
                        None,
                        att_pred if use_sender_pushdown else None,
                        fetch_n,
                        sql_offset,
                    )

                pool: List[Tuple[Any, str]] = []
                cap = sql_offset + fetch_n
                if in_attached and not (use_sender_pushdown and "__attached__" in skip_shards):
                    pool.extend(
                        _run_src(
                            conn,
                            f'"v_{tname}"',
                            None,
                            att_pred if use_sender_pushdown else None,
                            cap,
                            0,
                        )
                    )
                for shard_tag, oconn in overflow_entries:
                    if use_sender_pushdown and shard_tag in skip_shards:
                        continue
                    pool.extend(
                        _run_src(
                            oconn,
                            f'"{tname}"',
                            shard_tag,
                            ovf_preds.get(shard_tag) if use_sender_pushdown else None,
                            cap,
                            0,
                        )
                    )
                pool.sort(key=_row_key, reverse=desc)
                return pool[sql_offset : sql_offset + fetch_n]

            try:
                if sender_low and not pushdown_ok:
                    resolve_sender = self.sender.resolve
                    matched: List[Tuple[Any, str]] = []
                    need = eff_offset + eff_limit + 1
                    chunk_size = max(eff_limit * 4, 256)
                    seek = after_key
                    while len(matched) < need:
                        raw_chunk = _fetch_raw_window(seek, chunk_size, use_sender_pushdown=False)
                        if not raw_chunk:
                            break
                        for item in raw_chunk:
                            r, shard_tag = item
                            swxid, sname = resolve_sender(shard_tag, r[4] or 0)
                            if _sender_matches(sender_raw, sender_low, swxid, sname):
                                matched.append(item)
                                if len(matched) >= need:
                                    break
                        seek = _row_key(raw_chunk[-1])
                        if len(raw_chunk) < chunk_size:
                            break
                    sliced = matched[eff_offset : eff_offset + eff_limit + 1]
                else:
                    sliced = _fetch_raw_window(
                        after_key,
                        eff_limit + 1,
                        sql_offset=eff_offset,
                        use_sender_pushdown=True,
                    )
            except Exception as e:
                logger.debug("Error in fetch_message_keyset_batch: %s", e)
                return [], False

            has_more = len(sliced) > eff_limit
            page_tagged = sliced[:eff_limit]
            messages, _ = self._rows_to_messages(page_tagged, session=username, compact=compact)
            paired = [(_row_key(item), msg) for item, msg in zip(page_tagged, messages)]
            return paired, has_more

    @consistent_read
    def find_recall_db_rows(
        self,
        username: str,
        server_ids: Iterable[int],
        *,
        tip_timestamps: Iterable[int] = (),
    ) -> Tuple[Dict[int, List[Dict[str, Any]]], List[Dict[str, Any]]]:
        """Look up existing DB rows for recall server_ids and revoke-tip rows at tip_timestamps."""
        unique_ids = sorted({int(sid) for sid in server_ids if isinstance(sid, int) and sid > 0})
        unique_ts = sorted({int(ts) for ts in tip_timestamps if isinstance(ts, int) and ts > 0})
        if not unique_ids and not unique_ts:
            return {}, []
        self.sender.reload_if_changed()
        tname = md5_table(username)
        found: Dict[int, List[Dict[str, Any]]] = {}
        tip_rows: List[Dict[str, Any]] = []

        with self.shards.pinned():
            in_attached = self.shards.table_exists(tname)
            overflow_entries = self.shards.get_overflow_tables().get(tname, ())
            if not in_attached and not overflow_entries:
                return {}, []
            try:
                conn = self.shards.get_connection()
            except Exception:
                return {}, []

            sources: List[Tuple[sqlite3.Connection, str, Optional[str], str]] = []
            if in_attached:
                sources.append((conn, f'"v_{tname}"', None, "_shard"))
            for shard_tag, oconn in overflow_entries:
                sources.append((oconn, f'"{tname}"', shard_tag, "NULL"))

            resolve_sender = self.sender.resolve
            decomp_fn = _fast_decompress if decompress_content is _ORIG_DECOMPRESS_CONTENT else decompress_content
            for idx in range(0, len(unique_ids), 500):
                chunk = unique_ids[idx : idx + 500]
                ph = ", ".join("?" for _ in chunk)
                for src_conn, tbl_expr, forced_shard, shard_col in sources:
                    try:
                        rows = src_conn.execute(
                            f"SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, {shard_col} "
                            f"FROM {tbl_expr} WHERE server_id IN ({ph});",
                            chunk,
                        ).fetchall()
                        for r in rows:
                            sid = int(r[1] or 0)
                            shard_tag = forced_shard or str(r[6] or "main")
                            swxid, sname = resolve_sender(shard_tag, r[4] or 0)
                            raw_type = r[2] or 0
                            base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
                            found.setdefault(sid, []).append(
                                {
                                    "local_id": int(r[0] or 0),
                                    "server_id": sid,
                                    "type": base_type,
                                    "sort_seq": int(r[3] or 0),
                                    "create_time": int(r[5] or 0),
                                    "shard": shard_tag,
                                    "sender_wxid": swxid,
                                    "sender": sname,
                                    "session": username,
                                }
                            )
                    except sqlite3.OperationalError:
                        pass

            for idx in range(0, len(unique_ts), 500):
                chunk = unique_ts[idx : idx + 500]
                ph = ", ".join("?" for _ in chunk)
                for src_conn, tbl_expr, forced_shard, shard_col in sources:
                    try:
                        rows = src_conn.execute(
                            f"SELECT local_id, server_id, local_type, sort_seq, real_sender_id, create_time, "
                            f"message_content, compress_content, WCDB_CT_message_content, {shard_col} "
                            f"FROM {tbl_expr} WHERE create_time IN ({ph}) AND (local_type & 0xFFFFFFFF) IN (10000, 10002);",
                            chunk,
                        ).fetchall()
                        for r in rows:
                            raw_type = r[2] or 0
                            base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
                            shard_tag = forced_shard or str(r[9] or "main")
                            swxid, sname = resolve_sender(shard_tag, r[4] or 0)
                            tip_rows.append(
                                {
                                    "local_id": int(r[0] or 0),
                                    "server_id": int(r[1] or 0),
                                    "type": base_type,
                                    "sort_seq": int(r[3] or 0),
                                    "create_time": int(r[5] or 0),
                                    "content": decomp_fn(r[6], r[8], r[7]),
                                    "shard": shard_tag,
                                    "sender_wxid": swxid,
                                    "sender": sname,
                                    "session": username,
                                }
                            )
                    except sqlite3.OperationalError:
                        pass

        tip_rows.sort(
            key=lambda m: (m["create_time"], m["sort_seq"], m["local_id"], m["server_id"], m["shard"])
        )
        return found, tip_rows

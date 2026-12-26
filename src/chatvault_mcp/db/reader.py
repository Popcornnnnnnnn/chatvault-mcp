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
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple, TypeVar, Union

from chatvault_mcp.db.decompress import (
    MAX_CONTENT_BYTES,
    WCDB_CT_ZSTD,
    ZSTD_MAGIC,
    _decode_content,
    _decompress_zstd_bounded,
    clean_content,
    decompress_content,
    legacy_zstd_truncated_variant,
    truncate_content_text,
    truncate_utf8_bytes,
    zstandard,
)
from chatvault_mcp.db.message_format import (
    extract_match_snippet,
    extract_reply_to_server_id,
    format_message_for_agent,
)
from chatvault_mcp.db.sender import SenderResolver
from chatvault_mcp.db.shadow_search import Coverage, ShadowSearch
from chatvault_mcp.db.shards import ShardManager, SnapshotUnstable, consistent_read, md5_table, sort_seq_bound_ms
from chatvault_mcp.privacy import redact_sensitive, strip_invisible_controls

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
    """Fast-path WCDB decompression using single-pass bounded multi-frame ZSTD."""
    cap = max(1, int(max_bytes))
    if not compress_col:
        if type(content) is str:
            if len(content) * 4 <= cap:
                return content
            return _decode_content(content, wc_ct, compress_col, max_bytes=cap)
        if content is None or content == b"":
            return ""
        if type(content) is bytes and (wc_ct == WCDB_CT_ZSTD or content.startswith(ZSTD_MAGIC)):
            if zstandard is None:
                return "[Decompression Failed]"
            try:
                decomp, truncated = _decompress_zstd_bounded(content, cap)
                if truncated:
                    return truncate_utf8_bytes(decomp, cap) + "... [TRUNCATED]"
                return decomp.decode("utf-8", errors="replace")
            except Exception:
                return _decode_content(content, wc_ct, compress_col, max_bytes=cap)
    return _decode_content(content, wc_ct, compress_col, max_bytes=cap)


_T = TypeVar("_T")
_READ_ATTEMPTS = 4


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


def _ordered_window(
    sources: List[Tuple[sqlite3.Connection, str, Optional[str], str]],
    position: tuple | None,
    size: int,
    *,
    earlier: bool = False,
) -> List[Tuple[Any, str]]:
    """Globally ordered neighbours, with a shard tie-breaker and no OFFSET scan."""
    if not size:
        return []
    pool: List[Tuple[Any, str]] = []
    for db, table, forced, shard in sources:
        where, params = "", ()
        if position is not None:
            fields = ", ".join((*_ORDER_FIELDS, "_shard" if forced is None else "?"))
            where = f"WHERE ({fields}) {'<' if earlier else '>'} (?, ?, ?, ?, ?)"
            params = (() if forced is None else (forced,)) + position
        order = _message_order(earlier, attached=forced is None)
        rows = db.execute(
            f"""
            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                   create_time, status, source, message_content, compress_content,
                   WCDB_CT_message_content, {shard}
            FROM {table} {where} {order} LIMIT ?;
            """,
            (*params, size),
        ).fetchall()
        pool.extend((row, forced or row[11] or "main") for row in rows)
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
        max_chars=max_chars,
    )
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
    ):
        if opt_key in fmt:
            msg_dict[opt_key] = fmt[opt_key]
    return fmt


class HistoryReader:
    """Unified query engine for WeChat decrypted databases.

    Satisfies FastMCP 40 tools, FastAPI REST endpoints, and watcher queries
    across multi-shard SQLite structures without connection leaks.
    """

    def __init__(
        self,
        db_dir: Union[str, Path],
        syncer: Optional[Callable[[], Any]] = None,
    ):
        self.db_dir = Path(db_dir)
        self.syncer = syncer
        self.msg_dir = self.db_dir / "message"
        self.fts_db = self.msg_dir / "message_fts.db"
        self.contact_db = self.db_dir / "contact" / "contact.db"
        self.session_db = self.db_dir / "session" / "session.db"
        self.shards = ShardManager(self.msg_dir)
        self.sender = SenderResolver(self.db_dir)
        self._lock = threading.RLock()
        self._table_to_session: Dict[str, Dict[str, Any]] = {}
        self._active_table_order: List[str] = []
        self._table_map_loaded = False
        self._table_map_source_state: Tuple[Tuple[Path, int, int, int, int], ...] = ()
        self._shadow = ShadowSearch(self.fts_db)
        self._stats_cache: Optional[Tuple[Tuple[Any, ...], Dict[str, Any]]] = None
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
                before = self.sender._source_state, session_state()
                try:
                    result = read()
                except sqlite3.Error:
                    if before == (self.sender._compute_source_state(), session_state()):
                        raise
                    continue
                if before == (self.sender._compute_source_state(), session_state()):
                    if self.shards.pin_is_stale():
                        break
                    return result
            raise SnapshotUnstable("Databases kept changing during the read. Try again.")
        finally:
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
                self._stats_cache = None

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
                            f"{self.session_db.resolve().as_uri()}?mode=ro", uri=True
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
        with self._lock:
            entry = self._table_to_session.get(table_name)
            if entry is not None:
                return dict(entry)
        return {
            "session": None,
            "chat_name": table_name,
            "is_group": False,
            "last_timestamp": 0,
        }

    def _stats_identity(self) -> Optional[Tuple[Any, ...]]:
        return (self._compute_table_map_source_state(), self.shards._shard_state) if self.shards.all_shards_current() else None

    @staticmethod
    def _count_shard_tables_batched(conn: sqlite3.Connection, schema: Optional[str], tables: List[str], batch_size: int = 50) -> Tuple[int, Optional[int], Optional[int], bool]:
        total, min_ts, max_ts, all_ok = 0, None, None, True
        _expr = lambda t: f'SELECT COUNT(*) AS c, MIN(CASE WHEN create_time>0 THEN create_time END) AS mn, MAX(CASE WHEN create_time>0 THEN create_time END) AS mx FROM {f"{schema}." if schema else ""}"{t.replace(chr(34), chr(34) * 2)}"'  # noqa: E731
        for start in range(0, len(tables), batch_size):
            chunk = tables[start : start + batch_size]
            try:
                rows = [conn.execute("SELECT SUM(c), MIN(mn), MAX(mx) FROM (" + " UNION ALL ".join(_expr(t) for t in chunk) + ");").fetchone()]
            except sqlite3.OperationalError:
                rows = []
                for tname in chunk:
                    try:
                        rows.append(conn.execute(_expr(tname) + ";").fetchone())
                    except sqlite3.OperationalError:
                        all_ok = False
            for row in rows:
                if row:
                    total += int(row[0] or 0)
                    if row[1]:
                        min_ts = int(row[1]) if min_ts is None else min(min_ts, int(row[1]))
                    if row[2]:
                        max_ts = int(row[2]) if max_ts is None else max(max_ts, int(row[2]))
        return total, min_ts, max_ts, all_ok

    @consistent_read
    def get_stats(self) -> Dict[str, Any]:
        """Return aggregate statistics across chats, messages, and contacts."""
        with self.shards.pinned():
            discovered_shards = self.shards.discover_shards()
            conn, overflow_tables, all_ok = None, {}, True
            if discovered_shards:
                try:
                    conn, overflow_tables = self.shards.get_connection(), self.shards.get_overflow_tables()
                except Exception as e:
                    all_ok = False
                    logger.debug("Error opening message shards for stats: %s", e)
            stats_ver = self._stats_identity() if conn is not None else None
            if stats_ver is not None and self._stats_cache is not None and self._stats_cache[0] == stats_ver:
                return dict(self._stats_cache[1])
            # 1. Contacts count
            contacts_count = 0
            if self.contact_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            f"{self.contact_db.resolve().as_uri()}?mode=ro", uri=True
                        )
                    ) as db:
                        row = db.execute("SELECT COUNT(*) FROM contact;").fetchone()
                        contacts_count = row[0] if row else 0
                except Exception as e:
                    all_ok = False
                    logger.debug("Failed counting contacts: %s", e)

            # 2. Chats count from session.db or message shards
            chats_count = 0
            if self.session_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            f"{self.session_db.resolve().as_uri()}?mode=ro", uri=True
                        )
                    ) as db:
                        row = db.execute("SELECT COUNT(*) FROM SessionTable;").fetchone()
                        chats_count = row[0] if row else 0
                except Exception as e:
                    all_ok = False
                    logger.debug("Failed counting sessions: %s", e)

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

            # 3. Messages count and time span (direct batched per-shard counts, no TEMP VIEWs)
            total_messages = 0
            msg_min_ts: Optional[int] = None
            msg_max_ts: Optional[int] = None
            timestamps: List[int] = []

            try:
                if conn is None:
                    raise sqlite3.OperationalError("No message shard connection")

                for s_conn, ts_tbl in [(conn, f"{sc}.TimeStamp") for sc in self.shards.attached_schemas()] + [(oc, "TimeStamp") for _, oc in self.shards.iter_overflow_connections()]:
                    with contextlib.suppress(sqlite3.OperationalError):
                        if (ts_row := s_conn.execute(f"SELECT timestamp FROM {ts_tbl} LIMIT 1;").fetchone()) and ts_row[0]:
                            timestamps.append(ts_row[0])

                shard_groups: Dict[Any, Tuple[sqlite3.Connection, Optional[str], List[str]]] = {}
                for tname, schemas in self.shards._table_shards.items():
                    for schema in schemas:
                        shard_groups.setdefault(("a", schema), (conn, schema, []))[2].append(tname)
                for tname, entries in overflow_tables.items():
                    for _label, oconn in entries:
                        shard_groups.setdefault(("o", id(oconn)), (oconn, None, []))[2].append(tname)
                for s_conn, sc, tbls in shard_groups.values():
                    c_p, mn_p, mx_p, ok_p = self._count_shard_tables_batched(s_conn, sc, tbls)
                    total_messages += c_p
                    all_ok = all_ok and ok_p
                    if mn_p is not None:
                        msg_min_ts = mn_p if msg_min_ts is None else min(msg_min_ts, mn_p)
                    if mx_p is not None:
                        msg_max_ts = mx_p if msg_max_ts is None else max(msg_max_ts, mx_p)
            except Exception as e:
                all_ok = False
                logger.debug("Error computing message stats: %s", e)

            from_ts = msg_min_ts if msg_min_ts is not None else (min(timestamps) if timestamps else 0)
            to_ts = msg_max_ts if msg_max_ts is not None else (max(timestamps) if timestamps else int(time.time()))

            result = {
                "chats": chats_count,
                "messages": total_messages,
                "contacts": contacts_count,
                "from": from_ts,
                "to": to_ts,
                "shard_count": len(discovered_shards),
            }
            if all_ok and stats_ver is not None and (msg_max_ts is not None or timestamps) and stats_ver == self._stats_identity():
                self._stats_cache = (stats_ver, dict(result))
            return result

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
        return {
            "username": uname,
            "display_name": self.sender.resolve_display_name(uname),
            "is_group": uname.endswith("@chatroom") if uname else False,
            "type": r["type"],
            "unread_count": r["unread_count"],
            "summary": r["summary"] if summary is None else summary,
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
                            f"{self.session_db.resolve().as_uri()}?mode=ro", uri=True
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
                                f"SELECT username, type, unread_count, summary, last_timestamp, last_msg_sender "
                                f"FROM SessionTable {where_sql} ORDER BY last_timestamp DESC, username ASC;",
                                params,
                            )
                            matched_seen = 0
                            with self.sender._lock:
                                contact_cache = dict(self.sender._contact_cache)
                            for r in cur.fetchall():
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
                            f"SELECT username, type, unread_count, summary, last_timestamp, last_msg_sender "
                            f"FROM SessionTable {where_sql} ORDER BY last_timestamp DESC, username ASC "
                            f"LIMIT ? OFFSET ?;",
                            (*params, limit, offset),
                        )
                        return [self._session_row_dict(r) for r in cur.fetchall()]
                except Exception as e:
                    logger.debug("Error listing sessions from session.db: %s", e)

            # Fallback to chat tables if session.db is not present
            chat_tables = self.shards.list_all_chat_tables()
            if chat_tables and not unread_only:
                conn = self.shards.get_connection()
                attached_tables = set(self.shards.list_chat_tables())
                overflow_tables = self.shards.get_overflow_tables()
                for tname in chat_tables:
                    tinfo = self.resolve_table_info(tname)
                    resolved_uname = tinfo["session"] or tname
                    if allowed_sessions is not None and resolved_uname not in allowed_sessions:
                        continue
                    resolved_disp = tinfo["chat_name"] if tinfo["session"] else tname
                    resolved_group = bool(tinfo["is_group"])
                    if is_group is not None and resolved_group != is_group:
                        continue
                    if q_low and q_low not in resolved_uname.lower() and q_low not in resolved_disp.lower():
                        continue
                    count = 0
                    last_ts = 0
                    if tname in attached_tables and self.shards.ensure_table_view(tname):
                        try:
                            r = conn.execute(
                                f'SELECT COUNT(*) as n, MAX(create_time) as last_time FROM "v_{tname}";'
                            ).fetchone()
                            if r:
                                count += r["n"] or 0
                                last_ts = max(last_ts, r["last_time"] or 0)
                        except Exception:
                            pass
                    for _label, oconn in overflow_tables.get(tname, ()):
                        try:
                            r = oconn.execute(
                                f'SELECT COUNT(*) as n, MAX(create_time) as last_time FROM "{tname}";'
                            ).fetchone()
                            if r:
                                count += r["n"] or 0
                                last_ts = max(last_ts, r["last_time"] or 0)
                        except Exception:
                            pass
                    if since_time is not None and last_ts < int(since_time):
                        continue
                    results.append(
                        {
                            "username": resolved_uname,
                            "display_name": resolved_disp,
                            "is_group": resolved_group,
                            "type": 1,
                            "unread_count": 0,
                            "summary": "",
                            "last_timestamp": last_ts,
                            "last_time": fmt_time(last_ts),
                            "last_msg_sender": "",
                            "count": count,
                        }
                    )
                results.sort(key=lambda x: (-x["last_timestamp"], x["username"]))
                results = results[offset : offset + limit]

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
            uri = f"{self.session_db.resolve().as_uri()}?mode=ro"
            try:
                with contextlib.closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("BEGIN DEFERRED;")
                    try:
                        cur = db.execute(
                            f"SELECT username, type, unread_count, summary, last_timestamp, last_msg_sender "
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
            fallback_rows = self.list_chats(
                limit=1000, offset=0, is_group=is_group, unread_only=unread_only, since_time=since_time
            )
        if fallback_rows:
            yield fallback_rows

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
                            f"{self.session_db.resolve().as_uri()}?mode=ro", uri=True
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

    def _rows_to_messages(
        self,
        tagged_rows: List[Tuple[Any, str]],
        *,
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
            if compact:
                _apply_compact_formatting(
                    msg_dict, text, base_type, sub_type, sender_wxid
                )
            elif base_type == 49:
                reply_sid = extract_reply_to_server_id(text, sender_wxid=sender_wxid)
                if reply_sid:
                    msg_dict["reply_to_server_id"] = reply_sid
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
    ) -> Dict[str, Any]:
        """Fetch messages for a conversation across all shards via TEMP VIEW union."""
        if order not in ("asc", "desc"):
            raise ValueError(f"Invalid order: {order!r}; expected 'asc' or 'desc'")
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)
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
            if not self.shards.discover_shards():
                return empty_result
            try:
                conn = self.shards.get_connection()
            except Exception:
                return empty_result

            owner_schemas = self.shards._table_shards.get(tname, ())
            overflow_entries = self.shards.get_overflow_tables().get(tname, ())
            in_attached = bool(owner_schemas)
            if not in_attached and not overflow_entries:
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

            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

            # Fast path: DESC-only direct per-shard proven sort_seq-indexed top-K fetch
            fetch_cap = offset + limit
            if desc_scan and not sender_low and fetch_cap <= 1000 and not self.shards.table_missing_wcdb_ct(tname):
                direct_cols = "local_id, server_id, local_type, sort_seq, real_sender_id, create_time, status, source, message_content, compress_content, WCDB_CT_message_content"
                fast_sources = [(conn, sc, sc, self.shards._shard_labels.get(sc, sc)) for sc in owner_schemas] + [(oc, tag, None, tag) for tag, oc in overflow_entries]
                fast_tagged, safe_t, sq_clauses, sq_params = [], tname.replace('"', '""'), list(where_clauses), list(params)
                for cond, val in (("sort_seq >= ?", sort_seq_bound_ms(since_time) if since_time is not None and since_time > 0 else None), ("sort_seq <= ?", sort_seq_bound_ms(until_time, upper=True) if until_time is not None else None)):
                    if val is not None:
                        sq_clauses.append(cond)
                        sq_params.append(val)
                sq_where = ("WHERE " + " AND ".join(sq_clauses)) if sq_clauses else ""
                try:
                    total_count = 0
                    for s_conn, skey, sc, slabel in fast_sources:
                        if (sb := self.shards.get_shard_sort_seq_bounds(s_conn, skey, sc, tname)) is None:
                            break
                        ref = f'{sc}."{safe_t}"' if sc else f'"{safe_t}"'
                        if sb != (0, 0) and (since_time is None or since_time <= sb[1]) and (until_time is None or until_time >= sb[0]):
                            rows = s_conn.execute(f"SELECT {direct_cols} FROM {ref} {sq_where} ORDER BY sort_seq DESC LIMIT ?;", (*sq_params, fetch_cap + 1)).fetchall()
                            if len(rows) > fetch_cap:
                                min_ct = min(r[5] for r in rows[:fetch_cap])
                                if rows[fetch_cap][3] < min_ct * 1000:
                                    rows = rows[:fetch_cap]
                                elif (cut_ms := sort_seq_bound_ms(min_ct)) is None:
                                    break
                                else:
                                    rows = s_conn.execute(f"SELECT {direct_cols} FROM {ref} WHERE {' AND '.join([*sq_clauses, 'sort_seq >= ?'])} ORDER BY sort_seq DESC;", (*sq_params, cut_ms)).fetchall()
                            fast_tagged.extend((r, slabel) for r in rows)
                        total_count += s_conn.execute(f"SELECT COUNT(*) FROM {ref} {where_sql};", params).fetchone()[0]
                    else:
                        fast_tagged.sort(key=_message_key, reverse=True)
                        tagged_rows = fast_tagged[offset : offset + limit]
                        messages, batch_max_sid = self._rows_to_messages(list(reversed(tagged_rows)) if (latest and order == "asc") else tagged_rows, compact=compact, max_content_bytes=max_content_bytes)
                        return {"messages": messages, "count": len(messages), "total": total_count, "offset": offset, "limit": limit, "next_since_id": max(since_id, batch_max_sid), "username": username}
                except sqlite3.Error:
                    pass

            if in_attached:
                self.shards.ensure_table_view(tname)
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
                    try:
                        cur = db.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, {shard} AS _shard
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

                query = f"""
                    SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                           create_time, status, source, message_content, compress_content,
                           WCDB_CT_message_content, _shard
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
                    try:
                        total_count += conn.execute(
                            f'SELECT COUNT(*) FROM "v_{tname}" {att_where_sql};', att_params
                        ).fetchone()[0]
                        rows = conn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, _shard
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
                    try:
                        total_count += oconn.execute(
                            f'SELECT COUNT(*) FROM "{tname}" {ov_where_sql};', ov_params
                        ).fetchone()[0]
                        rows = oconn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, NULL AS _shard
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
                tagged_rows, compact=compact, max_content_bytes=max_content_bytes
            )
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

    @consistent_read
    def export_page(
        self, session: str, position: tuple | None, limit: int = 128
    ) -> tuple[list[dict[str, Any]], tuple | None]:
        """Read a bounded transcript page. Reject ties that would skip a row at a page boundary."""
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid export page size")
        table = md5_table(session)
        self.sender.reload_if_changed()
        with self.shards.pinned():
            if not self.shards.inventory_complete():
                raise sqlite3.DatabaseError("Incomplete snapshot")
            sources = [(db, f'"{table}"', tag, "NULL") for tag, db in self.shards.get_overflow_tables().get(table, ())]
            if self.shards.table_exists(table):
                if not self.shards.ensure_table_view(table):
                    raise sqlite3.DatabaseError("Unavailable message view")
                sources.append((self.shards.get_connection(), f'"v_{table}"', None, "_shard"))
            rows = _ordered_window(sources, position, limit + 1)
            next_position = None
            if len(rows) > limit:
                next_position = _message_key(rows[limit - 1])
                if next_position >= _message_key(rows[limit]):
                    raise sqlite3.DatabaseError("Ambiguous export position")
            messages, _ = self._rows_to_messages(rows[:limit], compact=False)
            return messages, next_position

    def message_revision(self) -> tuple:
        """Detect shard replacement or journal changes across related reads."""
        shards = self.shards.discover_shards()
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
                    try:
                        rows = src_conn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, {shard_col}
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
                    for cond, dir_sql in (
                        ("create_time <= ?", _message_order(True, attached=forced_shard is None)),
                        ("create_time >= ?", _message_order(False, attached=forced_shard is None)),
                    ):
                        try:
                            row = src_conn.execute(
                                f"""
                                SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                       create_time, status, source, message_content, compress_content,
                                       WCDB_CT_message_content, {shard_col}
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
            msgs, _ = self._rows_to_messages(combined_tagged, compact=compact)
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

    def _resolve_target_meta(self, tname: str, session: Optional[str]) -> Tuple[Optional[str], str, bool]:
        with self._lock:
            entry = self._table_to_session.get(tname)
        r_sess = (entry["session"] if entry else None) or session
        r_cname = self.sender.resolve_display_name(session) if (not (entry and entry["session"]) and session) else (entry["chat_name"] if entry else tname)
        r_grp = session.endswith("@chatroom") if (not (entry and entry["session"]) and session) else bool(entry["is_group"] if entry else False)
        return r_sess, r_cname, r_grp

    def _build_search_hit(
        self, row: Tuple[Any, ...], *, tname: str, shard_tag: str,
        resolved_session: Optional[str], resolved_chat_name: str, resolved_is_group: bool,
        query: str, query_lower: str, sender_raw: str, sender_low: str, compact: bool, content: str,
    ) -> Optional[Dict[str, Any]]:
        """Construct a search hit dict after 4-arg sender resolution and compact checks."""
        sender_wxid, sender_name = self.sender.resolve_message(shard_tag, row[8] or 0, row[2] or 0, content)
        if not _sender_matches(sender_raw, sender_low, sender_wxid, sender_name):
            return None
        raw_type = row[2] or 0
        base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
        sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
        hit: Dict[str, Any] = {
            "table": tname, "session": resolved_session, "chat_name": resolved_chat_name,
            "is_group": resolved_is_group, "local_id": row[0], "server_id": row[1],
            "type": base_type, "sub_type": sub_type, "type_name": MSG_TYPE_NAMES.get(base_type, f"类型{base_type}"),
            "create_time": row[3], "time": fmt_time(row[3]), "content": content,
            "shard": shard_tag, "sender": sender_name, "sender_wxid": sender_wxid,
        }
        if compact:
            fmt = _apply_compact_formatting(hit, content, base_type, sub_type, sender_wxid)
            if fmt["is_compact_summary"]:
                quoted_c = str(fmt.get("quoted", {}).get("content") or "")
                if query_lower not in fmt["text"].lower() and query_lower not in quoted_c.lower():
                    return None
            hit["snippet"] = extract_match_snippet(content if base_type == 1 else fmt["text"], query)
        return hit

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
            use_fast_decomp = decompress_content is _ORIG_DECOMPRESS_CONTENT
            decomp_fn = _fast_decompress if use_fast_decomp else decompress_content

            def _decode_row(mc: Any, wc_ct: Any, cc: Any) -> str:
                return clean_content(mc) if (use_fast_decomp and not cc and type(mc) is str and len(mc) * 4 <= MAX_CONTENT_BYTES) else decomp_fn(mc, wc_ct, cc)

            global_order = session is None and max_scan_per_chat is None and order_by_recency
            candidates, verify, shadow_state = {}, False, ()
            if global_order and use_fast_decomp:
                shards_list, open_state = self.shards.discover_shards(), self.shards._shard_state
                if self.shards.all_shards_current() and not where_sql and not sender_low:
                    def _sample_counts() -> Dict[str, int]:
                        return {t: c for t in target_tables[:3] if (c := sum(int((s_c.execute(f"SELECT COUNT(*) FROM {ref};").fetchone() or (0,))[0] or 0) for s_c, ref in [(conn, f'{sc}."{t}"') for sc in self.shards._table_shards.get(t, ())] + [(oc, f'"{t}"') for _, oc in overflow_tables.get(t, ())])) > 0}
                    with contextlib.suppress(sqlite3.Error):
                        self._shadow.check_viable(shards_list, _sample_counts, open_state)
                candidates = self._shadow.candidates(shards_list, query_lower, open_state) if self.shards.all_shards_current() else {}
                verify = self.shards.all_shards_current() and not where_sql and not sender_low and self._shadow.needs_coverage()
                shadow_state = self._shadow._state if verify else ()

            top_k = offset + limit
            narrow_cold = global_order and (since_time is not None or until_time is not None) and not self.shards.has_cached_table_time_bounds()
            can_use_fast = not candidates and not verify and not narrow_cold and max_scan_per_chat is None and top_k <= 500 and (global_order or session is not None) and bool(target_tables)
            table_bounds: Mapping[str, Tuple[Optional[int], Optional[int]]] = {}
            if can_use_fast:
                if global_order:
                    table_bounds = self.shards.get_table_time_bounds()
                    can_use_fast = any(b is not None and b[0] is not None for t in target_tables for b in (table_bounds.get(t),))
                else:
                    t0 = target_tables[0]
                    can_use_fast = any(self.shards.get_shard_sort_seq_bounds(s_c, sk, sc, t0) is not None for s_c, sk, sc in [(conn, sc, sc) for sc in self.shards._table_shards.get(t0, ())] + [(oc, lbl, None) for lbl, oc in overflow_tables.get(t0, ())])

            if can_use_fast:
                indexed_tables = list(enumerate(target_tables))
                if global_order and table_bounds:
                    indexed_tables.sort(key=lambda pair: (0, 0, pair[0]) if (b := table_bounds.get(pair[1])) is None or b[0] is None or b[1] is None else (1, -b[1], pair[0]))

                top_heap: List[Tuple[Any, ...]] = []
                hit_seq, heap_bytes, fast_failed = 0, 0, False
                row_cols = "local_id, server_id, local_type, create_time, message_content, compress_content, WCDB_CT_message_content, NULL, real_sender_id, sort_seq"
                for orig_idx, tname in indexed_tables:
                    if fast_failed:
                        break
                    cutoff_ts = top_heap[0][0][0] if len(top_heap) >= top_k else None
                    eff_since = cutoff_ts if (cutoff_ts is not None and cutoff_ts > 0 and (since_time is None or cutoff_ts > since_time)) else since_time
                    if global_order and table_bounds and (b := table_bounds.get(tname)) is not None and b[0] is not None and b[1] is not None:
                        if b == (0, 0) or (until_time is not None and b[0] > until_time):
                            continue
                        if eff_since is not None and b[1] < eff_since:
                            break
                    if self.shards.table_missing_wcdb_ct(tname):
                        fast_failed = True
                        break
                    r_sess, r_cname, r_grp = self._resolve_target_meta(tname, session)
                    shard_entries = sorted(
                        (((0, 0) if sb is None else (1, -sb[1]), s_c, sc, slbl, sb)
                         for s_c, skey, sc, slbl in [(conn, sc, sc, self.shards._shard_labels.get(sc, sc)) for sc in self.shards._table_shards.get(tname, ())] + [(oc, lbl, None, lbl) for lbl, oc in overflow_tables.get(tname, ())]
                         for sb in (self.shards.get_shard_sort_seq_bounds(s_c, skey, sc, tname, assume_fresh=bool(table_bounds)),)),
                        key=lambda x: x[0],
                    )
                    safe_tname = tname.replace('"', '""')
                    for _, s_conn, s_schema, s_label, sb in shard_entries:
                        cur_cutoff = top_heap[0][0][0] if len(top_heap) >= top_k else None
                        if sb == (0, 0) or (sb is not None and ((since_time is not None and sb[1] < since_time) or (cur_cutoff is not None and sb[1] < cur_cutoff) or (until_time is not None and sb[0] > until_time))):
                            continue
                        tbl_ref = f'{s_schema}."{safe_tname}"' if s_schema else f'"{safe_tname}"'
                        s_clauses, s_params = list(where_clauses), list(where_params)
                        low_ts = cur_cutoff if (cur_cutoff is not None and (since_time is None or cur_cutoff > since_time)) else since_time
                        if sb is not None:
                            for cond, val in (("sort_seq >= ?", sort_seq_bound_ms(low_ts) if low_ts is not None and low_ts > 0 else None), ("sort_seq <= ?", sort_seq_bound_ms(until_time, upper=True) if until_time is not None else None)):
                                if val is not None:
                                    s_clauses.append(cond)
                                    s_params.append(val)
                        elif cur_cutoff is not None and cur_cutoff > 0:
                            s_clauses.append("create_time >= ?")
                            s_params.append(int(cur_cutoff))

                        with contextlib.closing(s_conn.cursor()) as cur:
                            cur.row_factory = None
                            try:
                                cur.execute(f"SELECT {row_cols} FROM {tbl_ref} {'WHERE ' + ' AND '.join(s_clauses) if s_clauses else ''} {'ORDER BY sort_seq DESC' if sb is not None else ''};", s_params)
                                for r in cur:
                                    r_ct, r_seq = r[3] or 0, r[9] or 0
                                    if sb is not None and len(top_heap) >= top_k and r_seq < top_heap[0][0][0] * 1000:
                                        break
                                    item_key = (r_ct, r_seq, r[0] or 0, r[1] or 0, s_label, -orig_idx)
                                    if len(top_heap) >= top_k and item_key <= top_heap[0][0]:
                                        continue
                                    content = _decode_row(r[4], r[6], r[5])
                                    if query_lower not in content.lower():
                                        continue
                                    if (hit := self._build_search_hit(r, tname=tname, shard_tag=s_label, resolved_session=r_sess, resolved_chat_name=r_cname, resolved_is_group=r_grp, query=query, query_lower=query_lower, sender_raw=sender_raw, sender_low=sender_low, compact=compact, content=content)) is None:
                                        continue
                                    hit_seq += 1
                                    h_sz = len(str(hit.get("content", "")))
                                    entry = (item_key, -hit_seq, h_sz, hit)
                                    heap_bytes += h_sz - (0 if len(top_heap) < top_k else heapq.heapreplace(top_heap, entry)[2]) if len(top_heap) >= top_k else (heapq.heappush(top_heap, entry) or h_sz)
                                    if heap_bytes > 16 * 1024 * 1024:
                                        fast_failed = True
                                        break
                            except sqlite3.Error:
                                fast_failed = True
                                break
                        if fast_failed:
                            break
                if not fast_failed:
                    top_heap.sort(key=lambda item: (item[0], item[1]), reverse=True)
                    return [item[3] for item in top_heap[offset : offset + limit]]

            def table_hits(tname: str):
                ids = candidates.get(tname)
                if ids is not None and not ids:
                    return
                sql_where = where_sql
                params = where_params
                if ids:
                    sql_where += (" AND " if sql_where else "WHERE ") + "local_id IN (" + ",".join("?" for _ in ids) + ")"
                    params = [*where_params, *ids]
                coverage = Coverage() if verify else None
                resolved_session, resolved_chat_name, resolved_is_group = self._resolve_target_meta(tname, session)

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
                        order = _message_order(True, attached=forced_shard is None)
                        sql = f"""
                            SELECT local_id, server_id, local_type, create_time, message_content,
                                   compress_content, WCDB_CT_message_content, {shard_column}, real_sender_id, sort_seq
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
                        content = _decode_row(r[4], r[6], r[5])
                        normalized = content.lower()
                        if coverage is not None:
                            if type(r[0]) is int:
                                coverage.add(r[0], normalized)
                            else:
                                coverage = None
                        if query_lower not in normalized:
                            continue

                        if (hit := self._build_search_hit(r, tname=tname, shard_tag=shard_tag, resolved_session=resolved_session, resolved_chat_name=resolved_chat_name, resolved_is_group=resolved_is_group, query=query, query_lower=query_lower, sender_raw=sender_raw, sender_low=sender_low, compact=compact, content=content)) is None:
                            continue

                        yield key((r, shard_tag)), hit

                    if coverage is not None and self.shards.all_shards_current() and self._shadow._state == shadow_state:
                        self._shadow.shards[tname] = coverage.digest()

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
                        f"{self.contact_db.resolve().as_uri()}?mode=ro", uri=True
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
                        f"{self.contact_db.resolve().as_uri()}?mode=ro", uri=True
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
                               WCDB_CT_message_content, {shard_col}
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
            messages, _ = self._rows_to_messages(page_tagged, compact=compact)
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

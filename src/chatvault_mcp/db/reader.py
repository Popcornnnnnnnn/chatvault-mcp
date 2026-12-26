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
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from chatvault_mcp.db.decompress import (
    MAX_CONTENT_BYTES,
    WCDB_CT_ZSTD,
    ZSTD_MAGIC,
    decompress_content,
    zstandard,
)
from chatvault_mcp.db.message_format import (
    extract_match_snippet,
    extract_reply_to_server_id,
    format_message_for_agent,
)
from chatvault_mcp.db.sender import SenderResolver
from chatvault_mcp.db.shadow_search import Coverage, ShadowSearch
from chatvault_mcp.db.shards import (
    SORT_SEQ_MAX_DRIFT_SEC,
    ShardManager,
    is_sort_seq_ms_aligned,
    md5_table,
)

logger = logging.getLogger("chatvault_mcp.db.reader")

_ORIG_DECOMPRESS_CONTENT = decompress_content
_ZSTD_THREAD_LOCAL = threading.local()
_UTF8_CAPITAL_I_DOT = "İ".encode("utf-8")
_UTF8_KELVIN_SIGN = "K".encode("utf-8")


def _build_text_prefilter(
    query: str, query_lower: str
) -> Tuple[Optional[str], List[Any], Optional[bytes], bool, bool]:
    """Build Unicode-exact SQLite plain-text prefilter and fast ZSTD byte-match hints.

    Returns (plain_sql_predicate, plain_sql_params, fast_bytes_needle, is_case_invariant, needs_ik_guard).
    Returns (None, [], None, False, False) when query contains non-ASCII cased letters.
    """
    if query_lower == query.upper():
        # Case-invariant (e.g. CJK, digits, symbols): exact match in both SQLite and raw UTF-8 bytes
        return "instr(message_content, ?) > 0", [query], query.encode("utf-8"), True, False
    if query.isascii():
        clauses = ["instr(lower(message_content), ?) > 0"]
        params: List[Any] = [query_lower]
        has_i = "i" in query_lower
        has_k = "k" in query_lower
        if has_i:
            clauses.append("instr(message_content, 'İ') > 0")
        if has_k:
            clauses.append("instr(message_content, 'K') > 0")
        sql_pred = "(" + " OR ".join(clauses) + ")" if len(clauses) > 1 else clauses[0]
        return sql_pred, params, query_lower.encode("ascii"), False, (has_i or has_k)
    return None, [], None, False, False


def _fast_zstd_decompress_and_match(
    content: Any,
    wc_ct: Optional[int],
    compress_col: Optional[bytes],
    query_lower: str,
    fast_needle: Optional[bytes],
    is_case_invariant: bool,
    needs_ik_guard: bool,
    decomp_fn: Callable[..., str],
    use_fast_decomp: bool,
) -> Optional[str]:
    """Decompress and check substring match, avoiding UTF-8 decode on non-matching ZSTD blobs."""
    if use_fast_decomp and not compress_col:
        if type(content) is str:
            if len(content) * 4 <= MAX_CONTENT_BYTES:
                return content if query_lower in content.lower() else None
            text = _ORIG_DECOMPRESS_CONTENT(content, wc_ct, compress_col)
            return text if query_lower in text.lower() else None
        if content is None or content == b"":
            return None
        if (
            fast_needle is not None
            and type(content) is bytes
            and (wc_ct == WCDB_CT_ZSTD or content.startswith(ZSTD_MAGIC))
        ):
            dctx = _get_thread_zstd()
            if dctx is not None:
                try:
                    raw = dctx.decompress(content, max_output_size=MAX_CONTENT_BYTES + 1024)
                    if len(raw) > MAX_CONTENT_BYTES:
                        text = _ORIG_DECOMPRESS_CONTENT(content, wc_ct, compress_col)
                        return text if query_lower in text.lower() else None
                    if is_case_invariant:
                        if fast_needle not in raw:
                            return None
                    else:
                        if fast_needle not in raw.lower():
                            if not needs_ik_guard or (
                                _UTF8_CAPITAL_I_DOT not in raw
                                and _UTF8_KELVIN_SIGN not in raw
                            ):
                                return None
                    text = raw.decode("utf-8", errors="replace")
                    return text if query_lower in text.lower() else None
                except Exception:
                    pass
    text = decomp_fn(content, wc_ct, compress_col)
    return text if query_lower in text.lower() else None


def _get_thread_zstd():
    if zstandard is None:
        return None
    dctx = getattr(_ZSTD_THREAD_LOCAL, "dctx", None)
    if dctx is None:
        dctx = zstandard.ZstdDecompressor()
        _ZSTD_THREAD_LOCAL.dctx = dctx
    return dctx


def _fast_decompress(
    content: Any,
    wc_ct: Optional[int] = None,
    compress_col: Optional[bytes] = None,
) -> str:
    """Fast-path WCDB decompression reusing per-thread ZstdDecompressor."""
    if not compress_col:
        if type(content) is str:
            if len(content) * 4 <= MAX_CONTENT_BYTES:
                return content
            return _ORIG_DECOMPRESS_CONTENT(content, wc_ct, compress_col)
        if content is None or content == b"":
            return ""
        if type(content) is bytes and (wc_ct == WCDB_CT_ZSTD or content.startswith(ZSTD_MAGIC)):
            dctx = _get_thread_zstd()
            if dctx is None:
                return "[Decompression Failed]"
            try:
                decomp = dctx.decompress(content, max_output_size=MAX_CONTENT_BYTES + 1024)
                if len(decomp) > MAX_CONTENT_BYTES:
                    return _ORIG_DECOMPRESS_CONTENT(content, wc_ct, compress_col)
                return decomp.decode("utf-8", errors="replace")
            except Exception:
                return _ORIG_DECOMPRESS_CONTENT(content, wc_ct, compress_col)
    return _ORIG_DECOMPRESS_CONTENT(content, wc_ct, compress_col)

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
        self._stats_cache: Optional[Tuple[Tuple[Tuple[Path, int, int, int, int], ...], Dict[str, Any]]] = None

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
            }
        return None

    def close(self) -> None:
        """Close pooled SQLite shard connections."""
        self.shards.close()

    def __enter__(self) -> "HistoryReader":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def invalidate_caches(self) -> None:
        """Close pooled SQLite handles and clear cached contact/session maps."""
        with self.shards._lock:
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
                logger.error("Syncer execution failed: %s", e)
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

    def _compute_stats_fingerprint(
        self, discovered_shards: List[Path]
    ) -> Tuple[Tuple[Path, int, int, int, int], ...]:
        targets: List[Path] = []
        for p in (self.contact_db, self.session_db, *discovered_shards):
            targets.append(p)
            targets.append(Path(f"{p}-wal"))
            targets.append(Path(f"{p}-journal"))
        return self.shards._shard_fingerprints(targets)

    @staticmethod
    def _count_shard_tables_batched(
        conn: sqlite3.Connection,
        schema: Optional[str],
        tables: List[str],
        batch_size: int = 50,
    ) -> int:
        """Count rows across multiple Msg_* tables without creating TEMP VIEWs."""
        total = 0
        for start in range(0, len(tables), batch_size):
            chunk = tables[start : start + batch_size]
            if not chunk:
                continue
            terms = []
            for tname in chunk:
                safe_t = tname.replace('"', '""')
                ref = f'{schema}."{safe_t}"' if schema else f'"{safe_t}"'
                terms.append(f"(SELECT COUNT(*) FROM {ref})")
            try:
                row = conn.execute("SELECT " + " + ".join(terms) + ";").fetchone()
                if row and row[0]:
                    total += int(row[0])
                continue
            except sqlite3.OperationalError:
                pass
            for tname in chunk:
                safe_t = tname.replace('"', '""')
                ref = f'{schema}."{safe_t}"' if schema else f'"{safe_t}"'
                try:
                    row = conn.execute(f"SELECT COUNT(*) FROM {ref};").fetchone()
                    if row and row[0]:
                        total += int(row[0])
                except sqlite3.OperationalError:
                    pass
        return total

    def get_stats(self) -> Dict[str, Any]:
        """Return aggregate statistics across chats, messages, and contacts."""
        self.sender.reload_if_changed()
        with self.shards._lock:
            discovered_shards = self.shards.discover_shards()
            stats_fp = self._compute_stats_fingerprint(discovered_shards)
            cached = self._stats_cache
            if cached is not None and cached[0] == stats_fp:
                return dict(cached[1])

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

            # 3. Messages count and time span (direct per-shard counts, no TEMP VIEWs)
            total_messages = 0
            timestamps: List[int] = []

            try:
                conn = self.shards.get_connection()
                overflow_tables = self.shards.get_overflow_tables()

                # Check TimeStamp tables across attached and overflow shards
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

                # Group attached tables by schema and count directly in batches
                by_schema: Dict[str, List[str]] = {}
                for tname, schemas in self.shards._table_shards.items():
                    for schema in schemas:
                        by_schema.setdefault(schema, []).append(tname)
                for schema, tbls in by_schema.items():
                    total_messages += self._count_shard_tables_batched(conn, schema, tbls)

                # Group overflow tables by connection and count directly in batches
                by_overflow: Dict[int, Tuple[sqlite3.Connection, List[str]]] = {}
                for tname, entries in overflow_tables.items():
                    for _label, oconn in entries:
                        cid = id(oconn)
                        if cid not in by_overflow:
                            by_overflow[cid] = (oconn, [])
                        by_overflow[cid][1].append(tname)
                for oconn, tbls in by_overflow.values():
                    total_messages += self._count_shard_tables_batched(oconn, None, tbls)
            except Exception as e:
                logger.debug("Error computing message stats: %s", e)

            from_ts = min(timestamps) if timestamps else 0
            to_ts = max(timestamps) if timestamps else int(time.time())

            result = {
                "chats": chats_count,
                "messages": total_messages,
                "contacts": contacts_count,
                "from": from_ts,
                "to": to_ts,
                "shard_count": len(discovered_shards),
            }
            if timestamps and stats_fp == self._compute_stats_fingerprint(discovered_shards):
                self._stats_cache = (stats_fp, dict(result))
            return result

    # Alias for legacy core protocol
    stats = get_stats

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
        with self.shards._lock:
            if self.session_db.exists():
                try:
                    with contextlib.closing(
                        sqlite3.connect(
                            f"{self.session_db.resolve().as_uri()}?mode=ro", uri=True
                        )
                    ) as db:
                        db.row_factory = sqlite3.Row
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

                        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                        if q_low:
                            cur = db.execute(
                                f"""
                                SELECT username, type, unread_count, summary, last_timestamp, last_msg_sender
                                FROM SessionTable
                                {where_sql}
                                ORDER BY last_timestamp DESC, username ASC;
                                """,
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
                                    uname,
                                    display,
                                    info.get("remark", ""),
                                    info.get("nick_name", ""),
                                    info.get("alias", ""),
                                    summary,
                                )
                                if not any(q_low in str(val).lower() for val in haystack if val):
                                    continue
                                matched_seen += 1
                                if matched_seen <= offset:
                                    continue
                                ts = r["last_timestamp"]
                                results.append(
                                    {
                                        "username": uname,
                                        "display_name": display,
                                        "is_group": uname.endswith("@chatroom"),
                                        "type": r["type"],
                                        "unread_count": r["unread_count"],
                                        "summary": summary,
                                        "last_timestamp": ts,
                                        "last_time": fmt_time(ts),
                                        "last_msg_sender": r["last_msg_sender"],
                                    }
                                )
                                if len(results) >= limit:
                                    break
                            return results

                        cur = db.execute(
                            f"""
                            SELECT username, type, unread_count, summary, last_timestamp, last_msg_sender
                            FROM SessionTable
                            {where_sql}
                            ORDER BY last_timestamp DESC, username ASC
                            LIMIT ? OFFSET ?;
                            """,
                            (*params, limit, offset),
                        )
                        for r in cur.fetchall():
                            uname = r["username"]
                            display = self.sender.resolve_display_name(uname)
                            ts = r["last_timestamp"]
                            results.append(
                                {
                                    "username": uname,
                                    "display_name": display,
                                    "is_group": uname.endswith("@chatroom") if uname else False,
                                    "type": r["type"],
                                    "unread_count": r["unread_count"],
                                    "summary": r["summary"],
                                    "last_timestamp": ts,
                                    "last_time": fmt_time(ts),
                                    "last_msg_sender": r["last_msg_sender"],
                                }
                            )
                        return results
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

    # Alias for legacy core protocol
    sessions = list_chats

    def resolve_session(
        self, query: str, limit: int = 10, *, allowed_sessions: frozenset[str] | None = None
    ) -> Dict[str, Any]:
        """Resolve a fuzzy name, remark, alias, or wxid into ranked session candidates."""
        limit = max(1, min(int(limit), 100))
        needle = (query or "").strip()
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
        with self.shards._lock:
            with self.sender._lock:
                contact_cache = dict(self.sender._contact_cache)

            candidates_map: Dict[str, Dict[str, Any]] = {}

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
                fields = (uname, alias, remark, nick, disp)
                if not any(needle_l in f.lower() for f in fields if f):
                    return

                uname_l = uname.lower()
                alias_l = alias.lower()
                remark_l = remark.lower()
                nick_l = nick.lower()
                disp_l = disp.lower()
                if uname == needle:
                    rank = -1
                    match_type = "exact_id"
                elif uname_l == needle_l or (alias_l and alias_l == needle_l):
                    rank = 0
                    match_type = "exact_id"
                elif remark_l == needle_l or nick_l == needle_l or disp_l == needle_l:
                    rank = 1
                    match_type = "exact_name"
                elif any(f.lower().startswith(needle_l) for f in (remark, nick, disp, alias, uname) if f):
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

        ranked = sorted(
            candidates_map.values(),
            key=lambda c: (
                c["_rank"],
                0 if c["has_history"] else 1,
                -c["last_timestamp"],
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
    ) -> Tuple[List[Dict[str, Any]], int]:
        decomp_fn = _fast_decompress if decompress_content is _ORIG_DECOMPRESS_CONTENT else decompress_content
        resolve_sender = self.sender.resolve
        messages: List[Dict[str, Any]] = []
        max_server_id = 0
        for r, shard_tag in tagged_rows:
            sid = r[1] or 0
            if sid > max_server_id:
                max_server_id = sid

            sender_wxid, sender_name = resolve_sender(shard_tag, r[4] or 0)
            text = decomp_fn(r[8], r[10], r[9])

            raw_type = r[2] or 0
            base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
            sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0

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
        """Count a session in one scan per source. Never load message bodies."""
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
        with self.shards.lock:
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
                query = f"SELECT COUNT(*), {columns} FROM {source} {where} GROUP BY {columns}"
                with contextlib.closing(db.execute(query, values)) as counts:
                    for group in counts:
                        actor, display = self.sender.resolve(label or group[2], group[1] or 0)
                        if _sender_matches(raw, low, actor, display) and (
                            include_sender is None or include_sender(actor, display)
                        ):
                            total += group[0]
        return total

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
        include_total: bool = True,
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

        with self.shards._lock:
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

            # Fast path: direct per-shard sort_seq-indexed top-K fetch (no TEMP VIEW, no TEMP B-TREE)
            fetch_cap = offset + limit
            if not sender_low and fetch_cap <= 1000:
                direct_cols = (
                    "local_id, server_id, local_type, sort_seq, real_sender_id, "
                    "create_time, status, source, message_content, compress_content, "
                    "WCDB_CT_message_content"
                )
                fast_tagged: List[Tuple[Any, str]] = []
                all_fast = True
                try:
                    for schema in owner_schemas:
                        shard_label = self.shards._shard_labels.get(schema, schema)
                        s_rows = self.shards.fetch_shard_top_k_by_sort_seq(
                            conn,
                            schema,
                            schema,
                            tname,
                            cols_sql=direct_cols,
                            local_id_idx=0,
                            create_time_idx=5,
                            sort_seq_idx=3,
                            where_clauses=where_clauses,
                            params=params,
                            limit=fetch_cap,
                            descending=desc_scan,
                            since_time=since_time,
                            until_time=until_time,
                        )
                        if s_rows is None:
                            all_fast = False
                            break
                        fast_tagged.extend((r, shard_label) for r in s_rows)
                    if all_fast:
                        for shard_tag, oconn in overflow_entries:
                            s_rows = self.shards.fetch_shard_top_k_by_sort_seq(
                                oconn,
                                shard_tag,
                                None,
                                tname,
                                cols_sql=direct_cols,
                                local_id_idx=0,
                                create_time_idx=5,
                                sort_seq_idx=3,
                                where_clauses=where_clauses,
                                params=params,
                                limit=fetch_cap,
                                descending=desc_scan,
                                since_time=since_time,
                                until_time=until_time,
                            )
                            if s_rows is None:
                                all_fast = False
                                break
                            fast_tagged.extend((r, shard_tag) for r in s_rows)
                except sqlite3.Error as e:
                    logger.debug("Fast sort_seq get_messages fallback for %s: %s", tname, e)
                    all_fast = False

                if all_fast:
                    fast_tagged.sort(key=_message_key, reverse=desc_scan)
                    tagged_rows = fast_tagged[offset : offset + limit]
                    if include_total:
                        total_count = 0
                        safe_t = tname.replace('"', '""')
                        try:
                            for schema in owner_schemas:
                                total_count += conn.execute(
                                    f'SELECT COUNT(*) FROM {schema}."{safe_t}" {where_sql};',
                                    params,
                                ).fetchone()[0]
                            for _shard_tag, oconn in overflow_entries:
                                total_count += oconn.execute(
                                    f'SELECT COUNT(*) FROM "{safe_t}" {where_sql};',
                                    params,
                                ).fetchone()[0]
                        except sqlite3.Error:
                            total_count = len(fast_tagged)
                    else:
                        total_count = len(tagged_rows)
                    if latest and order == "asc":
                        tagged_rows = list(reversed(tagged_rows))
                    messages, batch_max_sid = self._rows_to_messages(
                        tagged_rows, compact=compact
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

            if sender_low and not pushdown_ok:
                resolve_sender = self.sender.resolve
                matched_rows: List[Tuple[Any, str]] = []
                if in_attached:
                    try:
                        cur = conn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, _shard
                            FROM "v_{tname}"
                            {where_sql}
                            {order_sql};
                            """,
                            params,
                        )
                        for r in cur:
                            shard_tag = r[11] or "main"
                            swxid, sname = resolve_sender(shard_tag, r[4] or 0)
                            if _sender_matches(sender_raw, sender_low, swxid, sname):
                                matched_rows.append((r, shard_tag))
                    except Exception as e:
                        logger.debug("Error filtering attached shard messages by sender: %s", e)

                for shard_tag, oconn in overflow_entries:
                    try:
                        cur = oconn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, sort_seq, real_sender_id,
                                   create_time, status, source, message_content, compress_content,
                                   WCDB_CT_message_content, NULL AS _shard
                            FROM "{tname}"
                            {where_sql}
                            {order_sql};
                            """,
                            params,
                        )
                        for r in cur:
                            swxid, sname = resolve_sender(shard_tag, r[4] or 0)
                            if _sender_matches(sender_raw, sender_low, swxid, sname):
                                matched_rows.append((r, shard_tag))
                    except Exception as e:
                        logger.debug("Error filtering overflow shard %s by sender: %s", shard_tag, e)

                if overflow_entries:
                    matched_rows.sort(
                        key=_message_key,
                        reverse=desc_scan,
                    )
                total_count = len(matched_rows)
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
                if include_total:
                    try:
                        count_cur = conn.execute(f'SELECT COUNT(*) FROM "v_{tname}" {att_where_sql};', att_params)
                        total_count = count_cur.fetchone()[0]
                    except Exception as e:
                        logger.debug("Error querying message count: %s", e)
                        return empty_result
                else:
                    total_count = 0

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
                if not include_total:
                    total_count = len(tagged_rows)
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

            messages, batch_max_sid = self._rows_to_messages(tagged_rows, compact=compact)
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

    def export_page(
        self, session: str, position: tuple | None, limit: int = 128
    ) -> tuple[list[dict[str, Any]], tuple | None]:
        """Read a bounded transcript page. Reject ties that would skip a row at a page boundary."""
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid export page size")
        table = md5_table(session)
        self.sender.reload_if_changed()
        with self.shards.lock:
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

        with self.shards._lock:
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

        with self.shards._lock:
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
            resolve_sender = self.sender.resolve
            use_fast_decomp = decompress_content is _ORIG_DECOMPRESS_CONTENT
            decomp_fn = _fast_decompress if use_fast_decomp else decompress_content
            global_order = session is None and max_scan_per_chat is None and order_by_recency
            candidates = {}
            verify = False
            if global_order and use_fast_decomp:
                shards_list = self.shards.discover_shards()
                # Cheap O(1) viability check avoids hashing 2M+ rows when FTS omits non-text rows
                if self._shadow.path.is_file() and self._shadow._viable is None:
                    sample_counts: Dict[str, int] = {}
                    for cand_t in target_tables[:3]:
                        cnt = 0
                        for sc in self.shards._table_shards.get(cand_t, ()):
                            try:
                                r_cnt = conn.execute(f'SELECT COUNT(*) FROM {sc}."{cand_t}";').fetchone()
                                cnt += int(r_cnt[0] or 0) if r_cnt else 0
                            except sqlite3.Error:
                                pass
                        for _lbl, oc in overflow_tables.get(cand_t, ()):
                            try:
                                r_cnt = oc.execute(f'SELECT COUNT(*) FROM "{cand_t}";').fetchone()
                                cnt += int(r_cnt[0] or 0) if r_cnt else 0
                            except sqlite3.Error:
                                pass
                        if cnt > 0:
                            sample_counts[cand_t] = cnt
                    self._shadow.check_viable(shards_list, sample_counts)
                candidates = self._shadow.candidates(shards_list, query_lower)
                verify = not where_sql and not sender_low and self._shadow.needs_coverage()

            # Fast path when ShadowSearch is not active/verifying and page size is bounded:
            # - Timestamp-pruned top-K across tables (skips older tables once top-K is full)
            # - Direct per-shard sort_seq-indexed streaming (no TEMP VIEW, no TEMP B-TREE)
            # - Unicode-exact SQL plain-text prefilter + fast bytes-level ZSTD matching
            top_k = offset + limit
            if (
                not candidates
                and not verify
                and max_scan_per_chat is None
                and top_k <= 10_000
                and (global_order or session is not None)
            ):
                plain_pred_sql, plain_pred_params, fast_needle, is_case_inv, needs_ik_guard = (
                    _build_text_prefilter(query, query_lower)
                    if use_fast_decomp
                    else (None, [], None, False, False)
                )
                content_filter_clause: Optional[str] = None
                content_filter_params: List[Any] = []
                if plain_pred_sql is not None:
                    content_filter_clause = (
                        f"(typeof(message_content) != 'text' "
                        f"OR (compress_content IS NOT NULL AND compress_content != '') "
                        f"OR {plain_pred_sql})"
                    )
                    content_filter_params = plain_pred_params

                table_bounds = (
                    self.shards.get_table_time_bounds()
                    if global_order
                    else {}
                )
                if global_order and table_bounds:
                    def _tbl_priority(tn: str) -> Tuple[int, int]:
                        b = table_bounds.get(tn)
                        if b is None or b[0] is None or b[1] is None:
                            return (0, 0)
                        return (1, -b[1])

                    scan_tables = sorted(target_tables, key=_tbl_priority)
                else:
                    scan_tables = target_tables

                # Min-heap of (sort_key, hit_dict) capped at top_k
                top_heap: List[Tuple[Tuple[int, int, int, int, str], Dict[str, Any]]] = []
                seen_keys: set[Tuple[int, int, int, int, str]] = set()
                table_shards_map = self.shards._table_shards
                shard_labels_map = self.shards._shard_labels

                def _make_hit(
                    r: Any,
                    shard_tag: str,
                    content: str,
                    tname_arg: str,
                    resolved_session: Optional[str],
                    resolved_chat_name: str,
                    resolved_is_group: bool,
                    sender_wxid: str,
                    sender_name: str,
                ) -> Optional[Dict[str, Any]]:
                    raw_type = r[2] or 0
                    base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
                    sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
                    hit: Dict[str, Any] = {
                        "table": tname_arg,
                        "session": resolved_session,
                        "chat_name": resolved_chat_name,
                        "is_group": resolved_is_group,
                        "local_id": r[0],
                        "server_id": r[1],
                        "type": base_type,
                        "sub_type": sub_type,
                        "type_name": MSG_TYPE_NAMES.get(base_type, f"类型{base_type}"),
                        "create_time": r[3],
                        "time": fmt_time(r[3]),
                        "content": content,
                        "shard": shard_tag,
                        "sender": sender_name,
                        "sender_wxid": sender_wxid,
                    }
                    if compact:
                        fmt = _apply_compact_formatting(
                            hit, content, base_type, sub_type, sender_wxid
                        )
                        if fmt["is_compact_summary"]:
                            quoted_c = str(fmt.get("quoted", {}).get("content") or "")
                            if (
                                query_lower not in fmt["text"].lower()
                                and query_lower not in quoted_c.lower()
                            ):
                                return None
                        hit["snippet"] = extract_match_snippet(
                            content if base_type == 1 else fmt["text"], query
                        )
                    return hit

                def _push_hit(item_key: Tuple[int, int, int, int, str], hit_dict: Dict[str, Any]) -> None:
                    if item_key in seen_keys:
                        return
                    if len(top_heap) < top_k:
                        seen_keys.add(item_key)
                        heapq.heappush(top_heap, (item_key, hit_dict))
                    elif item_key > top_heap[0][0]:
                        evicted_key, _ = heapq.heapreplace(top_heap, (item_key, hit_dict))
                        seen_keys.discard(evicted_key)
                        seen_keys.add(item_key)

                for tname in scan_tables:
                    cutoff_ts = top_heap[0][0][0] if len(top_heap) >= top_k else None
                    eff_since = since_time
                    if cutoff_ts is not None and (eff_since is None or cutoff_ts > eff_since):
                        eff_since = cutoff_ts

                    if global_order and table_bounds:
                        b = table_bounds.get(tname)
                        if b is not None and b[0] is not None and b[1] is not None:
                            b_lo, b_hi = b
                            if b == (0, 0):
                                continue
                            if eff_since is not None and b_hi < eff_since:
                                # Remaining bounded tables are sorted by b_hi DESC -> done!
                                break
                            if until_time is not None and b_lo > until_time:
                                continue

                    table_info = self.resolve_table_info(tname)
                    resolved_session = table_info["session"] or session
                    resolved_chat_name = table_info["chat_name"]
                    if not table_info["session"] and session:
                        resolved_chat_name = self.sender.resolve_display_name(session)
                    resolved_is_group = (
                        session.endswith("@chatroom")
                        if (not table_info["session"] and session)
                        else bool(table_info["is_group"])
                    )

                    shard_entries: List[Tuple[sqlite3.Connection, str, Optional[str], str]] = []
                    for sc in table_shards_map.get(tname, ()):
                        shard_entries.append((conn, sc, sc, shard_labels_map.get(sc, sc)))
                    for ov_lbl, ov_conn in overflow_tables.get(tname, ()):
                        shard_entries.append((ov_conn, ov_lbl, None, ov_lbl))

                    # Scan newest shards first so cutoff_ts tightens immediately
                    shard_bounds_list: List[Tuple[Tuple[int, int], sqlite3.Connection, str, Optional[str], str, Optional[Tuple[int, int]]]] = []
                    for s_conn, s_key, s_schema, s_label in shard_entries:
                        sb = self.shards.get_shard_sort_seq_bounds(s_conn, s_key, s_schema, tname)
                        prio = (0, 0) if sb is None else (1, -sb[1])
                        shard_bounds_list.append((prio, s_conn, s_key, s_schema, s_label, sb))
                    if len(shard_bounds_list) > 1:
                        shard_bounds_list.sort(key=lambda x: x[0])

                    safe_tname = tname.replace('"', '""')
                    for _, s_conn, s_key, s_schema, s_label, sb in shard_bounds_list:
                        cur_cutoff = top_heap[0][0][0] if len(top_heap) >= top_k else None
                        shard_since = since_time
                        if cur_cutoff is not None and (shard_since is None or cur_cutoff > shard_since):
                            shard_since = cur_cutoff

                        if sb == (0, 0):
                            continue
                        if sb is not None:
                            if shard_since is not None and sb[1] < shard_since:
                                continue
                            if until_time is not None and sb[0] > until_time:
                                continue

                        tbl_ref = f'{s_schema}."{safe_tname}"' if s_schema else f'"{safe_tname}"'
                        s_clauses: List[str] = []
                        s_params: List[Any] = []
                        if shard_since is not None:
                            s_clauses.append("create_time >= ?")
                            s_params.append(int(shard_since))
                            if sb is not None and shard_since > 0:
                                s_clauses.append("sort_seq >= ?")
                                s_params.append(int(shard_since) * 1000)
                        if until_time is not None:
                            s_clauses.append("create_time <= ?")
                            s_params.append(int(until_time))
                            if sb is not None:
                                s_clauses.append("sort_seq <= ?")
                                s_params.append((int(until_time) + SORT_SEQ_MAX_DRIFT_SEC) * 1000)
                        if type_ is not None:
                            s_clauses.append("(local_type & 0xFFFFFFFF) = ?")
                            s_params.append(int(type_))
                        if content_filter_clause is not None:
                            s_clauses.append(content_filter_clause)
                            s_params.extend(content_filter_params)

                        s_where = ("WHERE " + " AND ".join(s_clauses)) if s_clauses else ""
                        # Use Msg_<H>_SORTSEQ index stream when aligned (zero TEMP B-TREE,
                        # early-breaks once sort_seq < cutoff_ts * 1000); otherwise scan
                        # sequentially with zero SQLite sorting.
                        order_clause = "ORDER BY sort_seq DESC" if sb is not None else ""
                        sql = (
                            "SELECT local_id, server_id, local_type, create_time, message_content, "
                            "compress_content, WCDB_CT_message_content, NULL, real_sender_id, sort_seq "
                            f"FROM {tbl_ref} {s_where} {order_clause};"
                        )

                        def _scan_cursor(use_indexed_break: bool, exec_sql: str, exec_params: List[Any]) -> bool:
                            cur = s_conn.cursor()
                            cur.row_factory = None
                            try:
                                cur.execute(exec_sql, exec_params)
                                for r in cur:
                                    r_ct = r[3] or 0
                                    r_seq = r[9] or 0
                                    if use_indexed_break:
                                        if not is_sort_seq_ms_aligned(r[3], r[9]):
                                            self.shards.mark_sort_seq_unaligned(s_key, tname)
                                            return False
                                        if len(top_heap) >= top_k and r_seq < top_heap[0][0][0] * 1000:
                                            break

                                    sender_wxid: Optional[str] = None
                                    sender_name: Optional[str] = None
                                    if sender_low:
                                        sender_wxid, sender_name = resolve_sender(s_label, r[8] or 0)
                                        if not _sender_matches(
                                            sender_raw, sender_low, sender_wxid, sender_name
                                        ):
                                            continue

                                    content = _fast_zstd_decompress_and_match(
                                        r[4],
                                        r[6],
                                        r[5],
                                        query_lower,
                                        fast_needle,
                                        is_case_inv,
                                        needs_ik_guard,
                                        decomp_fn,
                                        use_fast_decomp,
                                    )
                                    if content is None:
                                        continue

                                    item_key = (r_ct, r_seq, r[0] or 0, r[1] or 0, s_label)
                                    if len(top_heap) >= top_k and item_key <= top_heap[0][0]:
                                        continue

                                    if sender_wxid is None or sender_name is None:
                                        sender_wxid, sender_name = resolve_sender(s_label, r[8] or 0)

                                    hit_dict = _make_hit(
                                        r,
                                        s_label,
                                        content,
                                        tname,
                                        resolved_session,
                                        resolved_chat_name,
                                        resolved_is_group,
                                        sender_wxid,
                                        sender_name,
                                    )
                                    if hit_dict is not None:
                                        _push_hit(item_key, hit_dict)
                                return True
                            except sqlite3.OperationalError:
                                return True
                            finally:
                                cur.close()

                        ok = _scan_cursor(sb is not None, sql, s_params)
                        if not ok:
                            # Shard violated sort_seq ms-alignment mid-scan: rescan without sort_seq assumptions
                            fb_clauses: List[str] = []
                            fb_params: List[Any] = []
                            if since_time is not None:
                                fb_clauses.append("create_time >= ?")
                                fb_params.append(int(since_time))
                            if until_time is not None:
                                fb_clauses.append("create_time <= ?")
                                fb_params.append(int(until_time))
                            if type_ is not None:
                                fb_clauses.append("(local_type & 0xFFFFFFFF) = ?")
                                fb_params.append(int(type_))
                            if content_filter_clause is not None:
                                fb_clauses.append(content_filter_clause)
                                fb_params.extend(content_filter_params)
                            fb_where = ("WHERE " + " AND ".join(fb_clauses)) if fb_clauses else ""
                            fb_sql = (
                                "SELECT local_id, server_id, local_type, create_time, message_content, "
                                "compress_content, WCDB_CT_message_content, NULL, real_sender_id, sort_seq "
                                f"FROM {tbl_ref} {fb_where};"
                            )
                            _scan_cursor(False, fb_sql, fb_params)

                top_heap.sort(key=lambda pair: pair[0], reverse=True)
                return [hit for _, hit in top_heap[offset : offset + limit]]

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
                table_info = self.resolve_table_info(tname)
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
                        sender_wxid: Optional[str] = None
                        sender_name: Optional[str] = None
                        if sender_low:
                            sender_wxid, sender_name = resolve_sender(
                                shard_tag, r[8] or 0
                            )
                            if not _sender_matches(
                                sender_raw, sender_low, sender_wxid, sender_name
                            ):
                                continue

                        mc = r[4]
                        cc = r[5]
                        if (
                            use_fast_decomp
                            and (cc is None or cc == b"")
                            and type(mc) is str
                            and len(mc) * 4 <= MAX_CONTENT_BYTES
                        ):
                            content = mc
                        else:
                            content = decomp_fn(mc, r[6], cc)
                        normalized = content.lower()
                        if coverage is not None:
                            if type(r[0]) is int:
                                coverage.add(r[0], normalized)
                            else:
                                coverage = None
                        if query_lower not in normalized:
                            continue

                        if sender_wxid is None or sender_name is None:
                            sender_wxid, sender_name = resolve_sender(
                                shard_tag, r[8] or 0
                            )

                        raw_type = r[2] or 0
                        base_type = (
                            raw_type & 0xFFFFFFFF
                            if raw_type > 0xFFFFFFFF
                            else raw_type
                        )
                        sub_type = (
                            (raw_type >> 32) & 0xFFFFFFFF
                            if raw_type > 0xFFFFFFFF
                            else 0
                        )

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

                        if compact:
                            fmt = _apply_compact_formatting(
                                hit, content, base_type, sub_type, sender_wxid
                            )
                            if fmt["is_compact_summary"]:
                                quoted_c = str(fmt.get("quoted", {}).get("content") or "")
                                if (
                                    query_lower not in fmt["text"].lower()
                                    and query_lower not in quoted_c.lower()
                                ):
                                    continue
                            hit["snippet"] = extract_match_snippet(
                                content if base_type == 1 else fmt["text"], query
                            )

                        yield key((r, shard_tag)), hit

                    if coverage is not None:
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

    def iter_media_messages(
        self,
        session: str = "",
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Return bounded recent media-bearing messages (image/voice/video/file)."""
        scan_cap = max(1, min(int(limit), 200)) * 4
        if session:
            sessions = [session]
        else:
            sessions = [c["username"] for c in self.list_chats(limit=25) if c.get("username")]

        collected: List[Dict[str, Any]] = []
        decomp_fn = _fast_decompress if decompress_content is _ORIG_DECOMPRESS_CONTENT else decompress_content
        with self.shards._lock:
            try:
                conn = self.shards.get_connection()
            except Exception:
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

                tagged_rows = []
                if in_attached:
                    try:
                        rows = conn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, create_time,
                                   message_content, compress_content, WCDB_CT_message_content, _shard
                            FROM "v_{tname}"
                            WHERE {where_sql}
                            ORDER BY create_time DESC
                            LIMIT ?;
                            """,
                            (*params, scan_cap),
                        ).fetchall()
                        tagged_rows.extend((r, r[7] or "main") for r in rows)
                    except sqlite3.OperationalError:
                        pass

                for shard_tag, oconn in overflow_entries:
                    try:
                        rows = oconn.execute(
                            f"""
                            SELECT local_id, server_id, local_type, create_time,
                                   message_content, compress_content, WCDB_CT_message_content, NULL
                            FROM "{tname}"
                            WHERE {where_sql}
                            ORDER BY create_time DESC
                            LIMIT ?;
                            """,
                            (*params, scan_cap),
                        ).fetchall()
                        tagged_rows.extend((r, shard_tag) for r in rows)
                    except sqlite3.OperationalError:
                        pass

                for r, shard_tag in tagged_rows:
                    text = decomp_fn(r[4], r[6], r[5])
                    raw_type = r[2] or 0
                    base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
                    sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
                    collected.append(
                        {
                            "session": sess,
                            "local_id": r[0],
                            "server_id": r[1],
                            "type": base_type,
                            "sub_type": sub_type,
                            "create_time": r[3] or 0,
                            "content": text,
                            "shard": shard_tag,
                        }
                    )

        collected.sort(key=lambda item: (item["create_time"], item["server_id"] or 0), reverse=True)
        return collected[:scan_cap]

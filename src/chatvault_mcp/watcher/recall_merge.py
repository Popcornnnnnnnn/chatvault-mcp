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

"""Pure read-only loader and inline chronological merger for archived recalled messages."""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from Crypto.Cipher import AES

from chatvault_mcp.cursors import InvalidCursor
from chatvault_mcp.db.message_format import (
    format_message_for_agent,
    strip_group_sender_prefix,
)
from chatvault_mcp.db.reader import MSG_TYPE_NAMES, _apply_compact_formatting, fmt_time
from chatvault_mcp.db.threads import is_noise_message
from chatvault_mcp.watcher.recall import TYPE_REVOKE, TYPE_SYSMSG, RecallArchive, _safe_int

_COMPACT_OPTIONAL_KEYS = (
    "quoted",
    "title",
    "url",
    "file_name",
    "file_size",
    "duration_sec",
    "app_name",
    "location",
)


@dataclass(frozen=True)
class RecalledRecord:
    """Immutable archived recall record loaded read-only from recall-archive.sqlite."""

    server_id: int
    session: str
    sender: str
    sender_wxid: str
    content: str
    created_at: int
    recalled_at: int
    source: str
    seq: int
    media_path: Optional[str] = None
    chatroom_id: Optional[str] = None
    archive_id: int = 0

    @property
    def original_time(self) -> int:
        return self.created_at if self.created_at > 0 else self.recalled_at


def infer_message_type(raw_content: str, *, sender_wxid: Optional[str] = None) -> int:
    """Infer a WeChat message type integer from raw archived message content."""
    body = strip_group_sender_prefix(str(raw_content or ""), sender_wxid=sender_wxid)
    low = body.lower()
    if "<appmsg" in low or "<refermsg" in low:
        return 49
    if "<img" in low:
        return 3
    if "<emoji" in low:
        return 47
    if "<voicemsg" in low:
        return 34
    if "<videomsg" in low:
        return 43
    if "<location" in low:
        return 48
    if "<sysmsg" in low or "<revokemsg" in low:
        return 10000
    if "<voip" in low:
        return 50
    if "<msg" in low and ("nickname=" in low or "username=" in low):
        return 42
    if body.lstrip().startswith("<"):
        return 99
    return 1


@dataclass(frozen=True)
class WindowBounds:
    """Timestamp window bounds supporting both closed and half-open page intervals."""

    low: Optional[int] = None
    high: Optional[int] = None
    low_inclusive: bool = True
    high_inclusive: bool = True

    def contains(self, ts: int) -> bool:
        if self.low is not None:
            if self.low_inclusive:
                if ts < self.low:
                    return False
            elif ts <= self.low:
                return False
        if self.high is not None:
            if self.high_inclusive:
                if ts > self.high:
                    return False
            elif ts >= self.high:
                return False
        return True


def _normalize_window_bounds(
    window_bounds: Optional[WindowBounds | Tuple[Optional[int], Optional[int]]],
) -> Optional[WindowBounds]:
    if window_bounds is None or isinstance(window_bounds, WindowBounds):
        return window_bounds
    w_min, w_max = window_bounds
    return WindowBounds(low=w_min, high=w_max, low_inclusive=True, high_inclusive=True)


def compute_page_window_bounds(
    messages: Sequence[Mapping[str, Any]],
    *,
    order: str = "asc",
    offset: int = 0,
    has_more: bool = False,
    latest: bool = False,
    prev_page_tail_ts: Optional[int] = None,
) -> Optional[WindowBounds]:
    """Compute half-open page timestamp bounds so recalls between pages are neither dropped nor duplicated."""
    ts_vals = [
        _safe_int(m.get("create_time") or m.get("ts"), 0)
        for m in messages
        if _safe_int(m.get("create_time") or m.get("ts"), 0) > 0
    ]
    if not ts_vals:
        if prev_page_tail_ts is not None:
            if order == "desc":
                return WindowBounds(low=None, high=prev_page_tail_ts, high_inclusive=False)
            return WindowBounds(low=prev_page_tail_ts, low_inclusive=False, high=None)
        return None
    min_ts = min(ts_vals)
    max_ts = max(ts_vals)
    if latest:
        return WindowBounds(low=min_ts, low_inclusive=True, high=None) if has_more else None
    if offset == 0 and prev_page_tail_ts is None and not has_more:
        return None
    if order == "desc":
        low = min_ts if has_more else None
        if prev_page_tail_ts is not None:
            return WindowBounds(
                low=low,
                low_inclusive=True,
                high=prev_page_tail_ts,
                high_inclusive=False,
            )
        high = max_ts if offset > 0 else None
        return WindowBounds(low=low, low_inclusive=True, high=high, high_inclusive=True)
    high = max_ts if has_more else None
    if prev_page_tail_ts is not None:
        return WindowBounds(
            low=prev_page_tail_ts,
            low_inclusive=False,
            high=high,
            high_inclusive=True,
        )
    low = min_ts if offset > 0 else None
    return WindowBounds(low=low, low_inclusive=True, high=high, high_inclusive=True)


def load_recalls_readonly(
    archive_path: Path,
    *,
    session: Optional[str] = None,
    since_time: Optional[int] = None,
    until_time: Optional[int] = None,
) -> List[RecalledRecord]:
    """Read archived recalls strictly read-only without ever creating files or directories."""
    path = Path(archive_path)
    if path.is_symlink():
        raise sqlite3.OperationalError("Symlinked recall archive is not permitted")
    if not path.is_file():
        return []

    uri = f"{path.resolve().as_uri()}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as db:
        db.execute("PRAGMA busy_timeout = 5000;")
        cols = {str(r[1]) for r in db.execute("PRAGMA table_info(recalls)").fetchall()}
        if not cols or "server_id" not in cols or "session" not in cols:
            return []

        has_created = "created_at" in cols
        has_sender = "sender" in cols
        has_sender_wxid = "sender_wxid" in cols
        has_source = "source" in cols
        has_seq = "seq" in cols
        has_media = "media_path" in cols
        has_chatroom = "chatroom_id" in cols
        has_id = "id" in cols

        time_expr = "COALESCE(NULLIF(created_at, 0), recalled_at)" if has_created else "recalled_at"
        order_parts = [f"{time_expr} ASC"]
        if has_seq:
            order_parts.append("COALESCE(seq, 0) ASC")
        order_parts.append("COALESCE(server_id, 0) ASC")
        if has_id:
            order_parts.append("id ASC")
        select_cols = [
            "server_id",
            "session",
            "sender" if has_sender else "''",
            "sender_wxid" if has_sender_wxid else "''",
            "content",
            "created_at" if has_created else "0",
            "recalled_at",
            "source" if has_source else "''",
            "seq" if has_seq else "0",
            "media_path" if has_media else "NULL",
            "chatroom_id" if has_chatroom else "NULL",
            "id" if has_id else "rowid",
        ]

        sql = f"SELECT {', '.join(select_cols)} FROM recalls"
        where: List[str] = []
        params: List[Any] = []
        if session:
            if has_chatroom:
                where.append("(session = ? OR chatroom_id = ?)")
                params.extend([session, session])
            else:
                where.append("session = ?")
                params.append(session)
        if since_time is not None:
            where.append(f"{time_expr} >= ?")
            params.append(int(since_time))
        if until_time is not None:
            where.append(f"{time_expr} <= ?")
            params.append(int(until_time))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY " + ", ".join(order_parts)

        rows = db.execute(sql, params).fetchall()

    records: List[RecalledRecord] = []
    for row in rows:
        media_raw = RecallArchive._sanitize_media_path(row[9])
        media_clean = str(media_raw) if isinstance(media_raw, str) and media_raw else None
        chatroom_val = str(row[10]) if row[10] else None
        records.append(
            RecalledRecord(
                server_id=_safe_int(row[0], 0),
                session=str(row[1] or ""),
                sender=str(row[2] or ""),
                sender_wxid=str(row[3] or ""),
                content=str(row[4] or ""),
                created_at=_safe_int(row[5], 0),
                recalled_at=_safe_int(row[6], 0),
                source=str(row[7] or ""),
                seq=_safe_int(row[8], 0),
                media_path=media_clean,
                chatroom_id=chatroom_val,
                archive_id=_safe_int(row[11], 0),
            )
        )
    return records


def _format_recalled_content(
    raw_content: str,
    msg_type: int,
    sender_wxid: str,
    *,
    compact: bool,
) -> Tuple[str, Dict[str, Any]]:
    if not compact:
        return raw_content, {}
    fmt = format_message_for_agent(
        raw_content,
        msg_type,
        0,
        sender_wxid=sender_wxid or None,
    )
    extras: Dict[str, Any] = {
        "content_kind": fmt["kind"],
        "is_compact_summary": fmt["is_compact_summary"],
    }
    for key in _COMPACT_OPTIONAL_KEYS:
        if key in fmt:
            extras[key] = fmt[key]
    return fmt["text"], extras


def _matches_sender_filter(rec: RecalledRecord, sender: Optional[str]) -> bool:
    if sender is None:
        return True
    s_raw = sender.strip()
    if not s_raw:
        return True
    s_low = s_raw.lower()
    return (
        rec.sender_wxid == s_raw
        or s_low in rec.sender_wxid.lower()
        or s_low in rec.sender.lower()
    )


def _matches_session(rec: RecalledRecord, session: Optional[str]) -> bool:
    if session is None:
        return True
    return rec.session == session or rec.chatroom_id == session


def _is_synthetic_sender(val: Any) -> bool:
    s = str(val or "").strip()
    return (not s) or s.isdigit()


def _check_recall_restore(
    msg: Mapping[str, Any],
    rec: RecalledRecord,
    *,
    session: Optional[str],
    inferred_type: int,
    filter_message_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]],
) -> Tuple[bool, str, str, bool]:
    """Validate whether rec.content may be restored onto msg.

    Returns (allow_restore, eff_sender_wxid, eff_sender, drop_row).
    Refuses restoration on sender identity conflict or when either DB or archive sender is excluded.
    """
    db_wxid = str(msg.get("sender_wxid") or "").strip()
    db_name = str(msg.get("sender") or "").strip()
    arc_wxid = str(rec.sender_wxid or "").strip()
    arc_name = str(rec.sender or "").strip()

    db_real = not _is_synthetic_sender(db_wxid)
    arc_real = not _is_synthetic_sender(arc_wxid)

    # Identity conflict: two distinct real senders -> never restore archive body onto DB row
    if db_real and arc_real and db_wxid != arc_wxid:
        return False, db_wxid, db_name, False

    eff_wxid = db_wxid if db_real else (arc_wxid or db_wxid)
    eff_name = (
        db_name
        if (db_real and not _is_synthetic_sender(db_name))
        else (arc_name or arc_wxid or db_name or eff_wxid)
    )

    if filter_message_fn is not None:
        # Check DB sender visibility independently
        if db_real or not _is_synthetic_sender(db_name):
            if filter_message_fn(dict(msg)) is None:
                return False, eff_wxid, eff_name, True
        # Check archive sender visibility independently
        if arc_wxid or arc_name:
            arc_probe: Dict[str, Any] = {
                "session": session or rec.session,
                "sender_wxid": arc_wxid,
                "sender": arc_name or arc_wxid,
                "content": rec.content,
                "type": inferred_type,
            }
            if filter_message_fn(arc_probe) is None:
                # If DB row had no real sender (e.g. real_sender_id=0 -> "0"), drop the row too
                return False, eff_wxid, eff_name, (not db_real)

    return True, eff_wxid, eff_name, False


def _apply_recall_to_db_msg(
    msg: Dict[str, Any],
    rec: RecalledRecord,
    *,
    session: str,
    msg_type: int,
    raw_content: str,
    is_revoke_tip: bool,
    compact: bool,
    filter_message_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]],
) -> Tuple[bool, bool]:
    """Apply recall restoration or annotation to msg in place. Returns (keep_row, already_compacted)."""
    is_revoke_row = msg_type in (TYPE_SYSMSG, TYPE_REVOKE) or is_revoke_tip
    if is_revoke_row and rec.content and rec.content.strip():
        inferred_type = infer_message_type(
            rec.content, sender_wxid=(rec.sender_wxid or msg.get("sender_wxid") or None)
        )
        allow_restore, eff_wxid, eff_name, drop_row = _check_recall_restore(
            msg, rec, session=session, inferred_type=inferred_type, filter_message_fn=filter_message_fn
        )
        if drop_row:
            return False, False
        if allow_restore:
            restored_text, compact_extras = _format_recalled_content(
                rec.content, inferred_type, eff_wxid, compact=compact
            )
            msg["recall_notice"] = raw_content
            msg["content"] = restored_text
            if compact_extras:
                msg.update(compact_extras)
            msg["type"] = inferred_type
            msg["type_name"] = MSG_TYPE_NAMES.get(inferred_type, f"类型{inferred_type}")
            if _is_synthetic_sender(msg.get("sender")) and eff_name:
                msg["sender"] = eff_name
            if _is_synthetic_sender(msg.get("sender_wxid")) and eff_wxid:
                msg["sender_wxid"] = eff_wxid
            msg["recalled"] = True
            msg["recalled_at"] = rec.recalled_at
            msg["recall_source"] = rec.source
            msg["restored_from_recall"] = True
            if rec.media_path and not msg.get("media_path"):
                msg["media_path"] = rec.media_path
            return True, True
        return True, False
    db_wxid = str(msg.get("sender_wxid") or "").strip()
    arc_wxid = str(rec.sender_wxid or "").strip()
    if not (
        not _is_synthetic_sender(db_wxid)
        and not _is_synthetic_sender(arc_wxid)
        and db_wxid != arc_wxid
    ):
        msg["recalled"] = True
        msg["recalled_at"] = rec.recalled_at
        msg["recall_source"] = rec.source
    return True, False


def merge_recalls_inline(
    messages: Sequence[Mapping[str, Any]],
    recalls: Sequence[RecalledRecord],
    *,
    session: Optional[str] = None,
    order: str = "asc",
    compact: bool = False,
    since_time: Optional[int] = None,
    until_time: Optional[int] = None,
    window_bounds: Optional[WindowBounds | Tuple[Optional[int], Optional[int]]] = None,
    sender: Optional[str] = None,
    type_: Optional[int] = None,
    query: Optional[str] = None,
    suppress_revoke_tips: bool = True,
    timeline_sort: bool = False,
    filter_message_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Restore archived recalls in-place at their original chronological position."""
    if not recalls:
        return [dict(m) for m in messages]

    scoped_recalls = [r for r in recalls if _matches_session(r, session)]
    if not scoped_recalls:
        return [dict(m) for m in messages]

    recalls_by_id: Dict[int, RecalledRecord] = {
        r.server_id: r for r in scoped_recalls if r.server_id > 0
    }
    existing_sids: Set[int] = {
        _safe_int(m.get("server_id"), 0)
        for m in messages
        if _safe_int(m.get("server_id"), 0) > 0
    }

    norm_bounds = _normalize_window_bounds(window_bounds)
    q_fold = (query or "").strip().casefold()
    prepared_insertions: Dict[int, Tuple[RecalledRecord, int, str, Dict[str, Any]]] = {}
    prepared_sids: Set[int] = set()
    for idx, rec in enumerate(scoped_recalls):
        if not rec.content or not rec.content.strip():
            continue
        orig_ts = rec.original_time
        if since_time is not None and orig_ts < since_time:
            continue
        if until_time is not None and orig_ts > until_time:
            continue
        if norm_bounds is not None and not norm_bounds.contains(orig_ts):
            continue
        if not _matches_sender_filter(rec, sender):
            continue
        inferred_type = infer_message_type(rec.content, sender_wxid=rec.sender_wxid or None)
        if type_ is not None and inferred_type != type_:
            continue
        formatted_text, compact_extras = _format_recalled_content(
            rec.content, inferred_type, rec.sender_wxid, compact=compact
        )
        if q_fold and (q_fold not in rec.content.casefold() and q_fold not in formatted_text.casefold()):
            continue
        if filter_message_fn is not None:
            arc_probe = {
                "session": session or rec.session,
                "sender_wxid": rec.sender_wxid,
                "sender": rec.sender or rec.sender_wxid,
                "content": formatted_text,
                "type": inferred_type,
            }
            if filter_message_fn(arc_probe) is None:
                continue
        prepared_insertions[idx] = (rec, inferred_type, formatted_text, compact_extras)
        if rec.server_id > 0:
            prepared_sids.add(rec.server_id)

    # Targets that will actually be represented in the merged output (either in-place or inserted).
    visible_target_ids: Set[int] = prepared_sids | (
        existing_sids & set(recalls_by_id.keys())
    )
    allow_tip_suppression = suppress_revoke_tips and (
        type_ is None or type_ not in (TYPE_SYSMSG, TYPE_REVOKE)
    )

    # Compacted revoke tips lose <newmsgid> XML; index visible tip recalls by (session, recalled_at).
    tip_time_targets: Dict[Tuple[str, int], List[int]] = {}
    for tid in visible_target_ids:
        rec = recalls_by_id.get(tid)
        if rec is None or not rec.content.strip():
            continue
        if rec.source == "tip" and rec.recalled_at > 0:
            tip_time_targets.setdefault((rec.session, rec.recalled_at), []).append(tid)
            if rec.chatroom_id and rec.chatroom_id != rec.session:
                tip_time_targets.setdefault((rec.chatroom_id, rec.recalled_at), []).append(tid)

    merged_server_ids: Set[int] = set()
    transferred_anchor_sids: Set[int] = set()
    result: List[Dict[str, Any]] = []

    # Pass 1: annotate or restore rows already present in messages, and drop redundant revoke tips.
    for raw_msg in messages:
        msg = dict(raw_msg)
        sid = _safe_int(msg.get("server_id"), 0)
        msg_type = _safe_int(msg.get("type"), 0)
        raw_content = str(msg.get("content") or "")
        tip_info = RecallArchive._parse_revoke_tip(raw_content)

        if sid > 0 and sid in recalls_by_id:
            merged_server_ids.add(sid)
            keep_row, _ = _apply_recall_to_db_msg(
                msg,
                recalls_by_id[sid],
                session=session or str(msg.get("session") or ""),
                msg_type=msg_type,
                raw_content=raw_content,
                is_revoke_tip=bool(tip_info["is_revoke"]),
                compact=compact,
                filter_message_fn=filter_message_fn,
            )
            if keep_row:
                result.append(msg)
            continue

        if (
            allow_tip_suppression
            and msg_type in (TYPE_SYSMSG, TYPE_REVOKE)
            and (msg_type == TYPE_REVOKE or bool(tip_info["is_revoke"]))
        ):
            target_id = tip_info.get("newmsgid")
            suppress_target: Optional[int] = None
            if (
                target_id
                and target_id in visible_target_ids
                and target_id in recalls_by_id
                and recalls_by_id[target_id].content.strip()
            ):
                suppress_target = target_id
            elif target_id is None:
                tip_ts = _safe_int(msg.get("create_time") or msg.get("ts"), 0)
                msg_sess = str(msg.get("session") or session or "")
                candidates = tip_time_targets.get((msg_sess, tip_ts)) if (msg_sess and tip_ts > 0) else None
                if candidates:
                    suppress_target = candidates.pop(0)

            if suppress_target is not None:
                if msg.get("is_anchor") is True:
                    transferred_anchor_sids.add(suppress_target)
                continue

        result.append(msg)

    # Pass 2: insert deleted messages from recall archive at their original timestamps.
    inserted_any = False
    for idx, rec in enumerate(scoped_recalls):
        if rec.server_id > 0 and rec.server_id in merged_server_ids:
            continue
        prepared = prepared_insertions.get(idx)
        if prepared is None:
            continue
        _, inferred_type, formatted_text, compact_extras = prepared
        restored_msg = _archive_record_to_message(
            rec,
            inferred_type=inferred_type,
            formatted_text=formatted_text,
            compact_extras=compact_extras,
        )
        if rec.server_id > 0 and rec.server_id in transferred_anchor_sids:
            restored_msg["is_anchor"] = True
        result.append(restored_msg)
        if rec.server_id > 0:
            merged_server_ids.add(rec.server_id)
        inserted_any = True

    if transferred_anchor_sids and not inserted_any:
        for msg in result:
            if _safe_int(msg.get("server_id"), 0) in transferred_anchor_sids:
                msg["is_anchor"] = True

    if inserted_any:
        if timeline_sort:
            result.sort(
                key=lambda m: (
                    _safe_int(m.get("create_time") or m.get("ts"), 0),
                    str(m.get("session") or ""),
                    _safe_int(m.get("local_id"), 0),
                    str(m.get("shard") or ""),
                ),
                reverse=(order == "desc"),
            )
        else:
            result.sort(
                key=lambda m: (
                    _safe_int(m.get("create_time") or m.get("ts"), 0),
                    _safe_int(m.get("local_id"), 0),
                    _safe_int(m.get("server_id"), 0),
                ),
                reverse=(order == "desc"),
            )

    return result


# ---------------------------------------------------------------------------
# Unified total-order keyset pagination (DB messages + archived recalls)
# ---------------------------------------------------------------------------

MESSAGE_CURSOR_PREFIX = "mc1_"
MAX_MESSAGE_CURSOR_LEN = 512
DEFAULT_MESSAGE_SCAN_CAP = 2000
_BAD_CURSOR = "Invalid cursor format; omit cursor to restart pagination."
# Process-local in-memory random key for authenticated opaque cursors (never written to disk).
_CURSOR_SECRET_KEY: bytes = os.urandom(32)

# Total-order key matching 0.9.0 DB order:
# (create_time, sort_seq, source_rank, local_id_or_archive_id, server_id, shard)
# source_rank: 0 = DB row, 1 = archive-only recall row
StreamKey = Tuple[int, int, int, int, int, str]


@dataclass(frozen=True)
class ParsedMessageCursor:
    """Decoded authenticated keyset cursor or explicit offset start."""

    start_key: Optional[StreamKey]
    skip_offset: int
    display_offset: int
    seen_before: int = 0


@dataclass(frozen=True)
class UnifiedMessagePage:
    """Result of one bounded unified-stream message page."""

    messages: List[Dict[str, Any]]
    has_more: bool
    next_cursor: Optional[str]
    scan_limit_reached: bool
    total: int
    total_is_exact: bool
    filtered_noise_count: int
    truncated: bool = False
    omitted_count: int = 0
    enrichment_summary: Optional[Dict[str, Any]] = None


def build_message_cursor_aad(
    *,
    session: str,
    direction: str,
    since_time: Optional[int],
    until_time: Optional[int],
    type_: Optional[int],
    sender: Optional[str],
    include_recalls: bool,
    exclude_noise: bool,
) -> bytes:
    """Digest of session, direction, and filter context used as AES-GCM AAD."""
    raw = json.dumps(
        [
            session,
            direction,
            since_time,
            until_time,
            type_,
            (sender or "").strip().lower(),
            bool(include_recalls),
            bool(exclude_noise),
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).digest()


def encode_message_cursor(
    key: StreamKey,
    *,
    aad: bytes,
    offset: int = 0,
    seen_before: int = 0,
    skip_remaining: int = 0,
) -> str:
    """Encrypt and authenticate an opaque keyset cursor with AES-256-GCM."""
    payload: Dict[str, Any] = {
        "v": 1,
        "k": [int(key[0]), int(key[1]), int(key[2]), int(key[3]), int(key[4]), str(key[5])],
        "o": max(0, int(offset)),
        "s": max(0, int(seen_before)),
    }
    if skip_remaining > 0:
        payload["sk"] = int(skip_remaining)
    pt = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    nonce = os.urandom(12)
    cipher = AES.new(_CURSOR_SECRET_KEY, AES.MODE_GCM, nonce=nonce)
    cipher.update(aad)
    ct, tag = cipher.encrypt_and_digest(pt)
    token = base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii").rstrip("=")
    return f"{MESSAGE_CURSOR_PREFIX}{token}"


def decode_message_cursor(
    cursor: Any,
    offset: int,
    *,
    aad: bytes,
) -> ParsedMessageCursor:
    """Validate and decrypt an mc1_* cursor or accept an explicit non-negative offset."""
    eff_offset = max(0, int(offset))
    if cursor is not None and cursor != "" and eff_offset > 0:
        raise InvalidCursor("Use either a snapshot cursor or offset, not both")

    if cursor is None or cursor == "":
        return ParsedMessageCursor(
            start_key=None,
            skip_offset=eff_offset,
            display_offset=eff_offset,
            seen_before=0,
        )

    if (
        not isinstance(cursor, str)
        or len(cursor) > MAX_MESSAGE_CURSOR_LEN
        or cursor != cursor.strip()
        or not cursor.startswith(MESSAGE_CURSOR_PREFIX)
    ):
        raise InvalidCursor(_BAD_CURSOR)

    body = cursor[len(MESSAGE_CURSOR_PREFIX) :]
    if not body or "=" in body:
        raise InvalidCursor(_BAD_CURSOR)

    pad = "=" * (-len(body) % 4)
    try:
        blob = base64.urlsafe_b64decode(body + pad)
        if len(blob) <= 28:
            raise InvalidCursor(_BAD_CURSOR)
        nonce, tag, ct = blob[:12], blob[12:28], blob[28:]
        cipher = AES.new(_CURSOR_SECRET_KEY, AES.MODE_GCM, nonce=nonce)
        cipher.update(aad)
        payload = json.loads(cipher.decrypt_and_verify(ct, tag).decode("utf-8"))
    except Exception as exc:
        raise InvalidCursor(_BAD_CURSOR) from exc

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise InvalidCursor(_BAD_CURSOR)
    raw_k = payload.get("k")
    if not isinstance(raw_k, list) or len(raw_k) != 6:
        raise InvalidCursor(_BAD_CURSOR)
    c_ct, c_ss, c_src, c_lid, c_sid, c_sh = raw_k
    if (
        any(isinstance(x, bool) or not isinstance(x, int) for x in (c_ct, c_ss, c_src, c_lid, c_sid))
        or not isinstance(c_sh, str)
    ):
        raise InvalidCursor(_BAD_CURSOR)
    raw_o = payload.get("o", 0)
    raw_s = payload.get("s", 0)
    raw_sk = payload.get("sk", 0)
    if any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in (raw_o, raw_s, raw_sk)):
        raise InvalidCursor(_BAD_CURSOR)
    return ParsedMessageCursor(
        start_key=(c_ct, c_ss, c_src, c_lid, c_sid, c_sh),
        skip_offset=raw_sk,
        display_offset=raw_o,
        seen_before=raw_s,
    )


def _archive_record_to_message(
    rec: RecalledRecord,
    *,
    inferred_type: int,
    formatted_text: str,
    compact_extras: Mapping[str, Any],
) -> Dict[str, Any]:
    orig_ts = rec.original_time
    is_grp = bool(rec.chatroom_id) or rec.session.lower().endswith(("@chatroom", "@im.chatroom"))
    msg: Dict[str, Any] = {
        "local_id": rec.seq,
        "server_id": rec.server_id,
        "session": rec.session,
        "is_group": is_grp,
        "type": inferred_type,
        "sub_type": 0,
        "type_name": MSG_TYPE_NAMES.get(inferred_type, f"类型{inferred_type}"),
        "create_time": orig_ts,
        "ts": orig_ts,
        "timestamp": orig_ts,
        "time": fmt_time(orig_ts),
        "sender": rec.sender or rec.sender_wxid,
        "sender_wxid": rec.sender_wxid or rec.sender,
        "content": formatted_text,
        "status": 0,
        "shard": "recall_archive",
        "recalled": True,
        "recalled_at": rec.recalled_at,
        "recall_source": rec.source,
        "restored_from_recall": True,
    }
    if compact_extras:
        msg.update(compact_extras)
    if rec.media_path:
        msg["media_path"] = rec.media_path
    return msg


def _db_row_represents_recall(
    row_info: Mapping[str, Any],
    rec: RecalledRecord,
    *,
    since_time: Optional[int],
    until_time: Optional[int],
    sender: Optional[str],
    type_: Optional[int],
    filter_message_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]],
    session: str,
) -> bool:
    """Predict whether a DB-owned recall row will be visibly emitted under query filters."""
    ct = _safe_int(row_info.get("create_time"), 0)
    if since_time is not None and ct < since_time:
        return False
    if until_time is not None and ct > until_time:
        return False
    raw_type = _safe_int(row_info.get("type"), 0)
    if type_ is not None and raw_type != type_:
        return False
    swxid = str(row_info.get("sender_wxid") or "")
    sname = str(row_info.get("sender") or "")
    if sender and sender.strip():
        s_raw = sender.strip()
        s_low = s_raw.lower()
        if not (swxid == s_raw or s_low in swxid.lower() or s_low in sname.lower()):
            return False
    is_revoke = raw_type in (TYPE_SYSMSG, TYPE_REVOKE)
    inferred_type = infer_message_type(rec.content, sender_wxid=(rec.sender_wxid or swxid or None))
    if is_revoke:
        allow_restore, _, _, drop_row = _check_recall_restore(
            row_info,
            rec,
            session=session,
            inferred_type=inferred_type,
            filter_message_fn=filter_message_fn,
        )
        return allow_restore and not drop_row
    if filter_message_fn is not None:
        probe = {"session": session, "sender_wxid": swxid, "sender": sname, "content": "", "type": raw_type}
        if filter_message_fn(probe) is None:
            return False
    return True


def _prepare_session_recalls(
    recalls: Sequence[RecalledRecord],
    db_recall_rows: Mapping[int, Sequence[Mapping[str, Any]]],
    tip_db_rows: Sequence[Mapping[str, Any]],
    *,
    session: str,
    compact: bool,
    since_time: Optional[int],
    until_time: Optional[int],
    sender: Optional[str],
    type_: Optional[int],
    filter_message_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]],
    scan_desc: bool,
) -> Tuple[
    Dict[int, RecalledRecord],
    List[Tuple[StreamKey, Dict[str, Any]]],
    Set[int],
    Set[Tuple[str, int]],
]:
    """Classify session recalls once (page-invariant) into DB-owned vs archive-only items and 1:1 tip suppressions."""
    scoped = [r for r in recalls if _matches_session(r, session)]
    recalls_by_id: Dict[int, RecalledRecord] = {
        r.server_id: r for r in scoped if r.server_id > 0
    }
    archive_items: List[Tuple[StreamKey, Dict[str, Any]]] = []
    represented_target_sids: Set[int] = set()
    seen_archive_sids: Set[int] = set()

    for idx, rec in enumerate(scoped):
        existing_rows = db_recall_rows.get(rec.server_id, ()) if rec.server_id > 0 else ()
        db_owns = False
        if existing_rows:
            has_normal_db = any(
                _safe_int(r.get("type"), 0) not in (TYPE_SYSMSG, TYPE_REVOKE)
                for r in existing_rows
            )
            db_owns = has_normal_db or (type_ is None or type_ in (TYPE_SYSMSG, TYPE_REVOKE))

        if db_owns:
            if rec.content and rec.content.strip():
                if any(
                    _db_row_represents_recall(
                        row_info,
                        rec,
                        since_time=since_time,
                        until_time=until_time,
                        sender=sender,
                        type_=type_,
                        filter_message_fn=filter_message_fn,
                        session=session,
                    )
                    for row_info in existing_rows
                ):
                    represented_target_sids.add(rec.server_id)
            continue

        if rec.server_id > 0:
            if rec.server_id in seen_archive_sids:
                continue
            seen_archive_sids.add(rec.server_id)
        if not rec.content or not rec.content.strip():
            continue
        orig_ts = rec.original_time
        if since_time is not None and orig_ts < since_time:
            continue
        if until_time is not None and orig_ts > until_time:
            continue
        if not _matches_sender_filter(rec, sender):
            continue
        inferred_type = infer_message_type(rec.content, sender_wxid=rec.sender_wxid or None)
        if type_ is not None and inferred_type != type_:
            continue
        formatted_text, compact_extras = _format_recalled_content(
            rec.content, inferred_type, rec.sender_wxid, compact=compact
        )
        arc_msg = _archive_record_to_message(
            rec,
            inferred_type=inferred_type,
            formatted_text=formatted_text,
            compact_extras=compact_extras,
        )
        if filter_message_fn is not None:
            arc_msg_filtered = filter_message_fn(arc_msg)
            if arc_msg_filtered is None:
                continue
            arc_msg = arc_msg_filtered
        row_id = rec.archive_id if rec.archive_id > 0 else (rec.server_id if rec.server_id > 0 else idx + 1)
        arc_key: StreamKey = (int(orig_ts), int(rec.seq), 1, int(row_id), int(rec.server_id), "recall_archive")
        archive_items.append((arc_key, arc_msg))
        if rec.server_id > 0:
            represented_target_sids.add(rec.server_id)

    archive_items.sort(key=lambda pair: pair[0], reverse=scan_desc)

    # B4: 1-to-1 matching of targetless same-second revoke tips in canonical ASC order (cross-page stable)
    tip_time_quota: Dict[int, int] = {}
    for tid in represented_target_sids:
        rec = recalls_by_id.get(tid)
        if rec is not None and rec.content.strip() and rec.source == "tip" and rec.recalled_at > 0:
            tip_time_quota[rec.recalled_at] = tip_time_quota.get(rec.recalled_at, 0) + 1

    suppressed_tip_keys: Set[Tuple[str, int]] = set()
    if tip_time_quota and tip_db_rows:
        for trow in tip_db_rows:
            ts = _safe_int(trow.get("create_time"), 0)
            rem = tip_time_quota.get(ts, 0)
            if rem <= 0:
                continue
            tsid = _safe_int(trow.get("server_id"), 0)
            if tsid > 0 and tsid in recalls_by_id:
                continue
            ttype = _safe_int(trow.get("type"), 0)
            tcontent = str(trow.get("content") or "")
            tinfo = RecallArchive._parse_revoke_tip(tcontent)
            if not (ttype == TYPE_REVOKE or bool(tinfo["is_revoke"])):
                continue
            if tinfo.get("newmsgid") is not None:
                continue
            if filter_message_fn is not None and filter_message_fn(dict(trow)) is None:
                continue
            suppressed_tip_keys.add((str(trow.get("shard") or "main"), _safe_int(trow.get("local_id"), 0)))
            tip_time_quota[ts] = rem - 1

    return recalls_by_id, archive_items, represented_target_sids, suppressed_tip_keys


def _transform_db_message(
    raw_msg: Mapping[str, Any],
    *,
    session: str,
    recalls_by_id: Mapping[int, RecalledRecord],
    represented_target_sids: Set[int],
    suppressed_tip_keys: Set[Tuple[str, int]],
    allow_tip_suppression: bool,
    compact_after_merge: bool,
    filter_message_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]],
) -> Optional[Dict[str, Any]]:
    """Apply recall annotation/in-place restore/tip-suppression, optional compacting, and privacy filter."""
    msg = dict(raw_msg)
    sid = _safe_int(msg.get("server_id"), 0)
    msg_type = _safe_int(msg.get("type"), 0)
    raw_content = str(msg.get("content") or "")
    already_compacted = False

    if recalls_by_id:
        tip_info = RecallArchive._parse_revoke_tip(raw_content)
        if sid > 0 and sid in recalls_by_id:
            keep_row, already_compacted = _apply_recall_to_db_msg(
                msg,
                recalls_by_id[sid],
                session=session,
                msg_type=msg_type,
                raw_content=raw_content,
                is_revoke_tip=bool(tip_info["is_revoke"]),
                compact=compact_after_merge,
                filter_message_fn=filter_message_fn,
            )
            if not keep_row:
                return None
        elif (
            allow_tip_suppression
            and msg_type in (TYPE_SYSMSG, TYPE_REVOKE)
            and (msg_type == TYPE_REVOKE or bool(tip_info["is_revoke"]))
        ):
            target_id = tip_info.get("newmsgid")
            if (
                target_id
                and target_id in represented_target_sids
                and target_id in recalls_by_id
                and recalls_by_id[target_id].content.strip()
            ):
                return None
            if target_id is None:
                row_key = (str(msg.get("shard") or "main"), _safe_int(msg.get("local_id"), 0))
                if row_key in suppressed_tip_keys:
                    return None

    if compact_after_merge and not already_compacted:
        sub_type = _safe_int(msg.get("sub_type"), 0)
        _apply_compact_formatting(
            msg, raw_content, msg_type, sub_type, str(msg.get("sender_wxid") or "")
        )

    if filter_message_fn is not None:
        return filter_message_fn(msg)
    return msg


def paginate_unified_messages(
    *,
    session: str,
    fetch_db_batch: Callable[[Optional[StreamKey], int, int], Tuple[List[Tuple[StreamKey, Dict[str, Any]]], bool]],
    cursor_aad: bytes,
    recalls: Sequence[RecalledRecord] = (),
    db_recall_rows: Mapping[int, Sequence[Mapping[str, Any]]] = {},
    tip_db_rows: Sequence[Mapping[str, Any]] = (),
    order: str = "asc",
    latest: bool = False,
    limit: int = 50,
    compact: bool = False,
    since_time: Optional[int] = None,
    until_time: Optional[int] = None,
    sender: Optional[str] = None,
    type_: Optional[int] = None,
    parsed_cursor: Optional[ParsedMessageCursor] = None,
    filter_message_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]] = None,
    exclude_noise: bool = False,
    max_chars: Optional[int] = None,
    apply_budget_fn: Optional[Callable[[List[Dict[str, Any]], Optional[int], bool], Tuple[List[Dict[str, Any]], bool, int]]] = None,
    enrich_fn: Optional[Callable[[List[Dict[str, Any]]], Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]]] = None,
    scan_cap: int = DEFAULT_MESSAGE_SCAN_CAP,
    count_unfiltered_fn: Optional[Callable[[], int]] = None,
    compact_after_merge: bool = False,
) -> UnifiedMessagePage:
    """Unified ordered stream paginator for asc, desc, latest, recalls, privacy, noise, and max_chars."""
    eff_limit = max(1, min(int(limit), 1000))
    scan_desc = bool(latest or order == "desc")
    cur_info = parsed_cursor or ParsedMessageCursor(
        start_key=None, skip_offset=0, display_offset=0, seen_before=0
    )
    start_key = cur_info.start_key
    skip_remaining = cur_info.skip_offset
    display_offset = cur_info.display_offset
    seen_before = cur_info.seen_before

    recalls_by_id: Dict[int, RecalledRecord] = {}
    archive_items: List[Tuple[StreamKey, Dict[str, Any]]] = []
    represented_target_sids: Set[int] = set()
    suppressed_tip_keys: Set[Tuple[str, int]] = set()
    if recalls:
        recalls_by_id, archive_items, represented_target_sids, suppressed_tip_keys = _prepare_session_recalls(
            recalls,
            db_recall_rows,
            tip_db_rows,
            session=session,
            compact=compact,
            since_time=since_time,
            until_time=until_time,
            sender=sender,
            type_=type_,
            filter_message_fn=filter_message_fn,
            scan_desc=scan_desc,
        )

    has_recalls = bool(recalls_by_id or archive_items)
    allow_tip_suppression = type_ is None or type_ not in (TYPE_SYSMSG, TYPE_REVOKE)

    if start_key is not None and archive_items:
        archive_items = [
            pair for pair in archive_items
            if (pair[0] < start_key if scan_desc else pair[0] > start_key)
        ]

    is_unfiltered_db_only = filter_message_fn is None and not exclude_noise and not has_recalls
    initial_db_offset = 0
    if is_unfiltered_db_only and start_key is None and skip_remaining > 0:
        initial_db_offset = skip_remaining
        skip_remaining = 0

    eff_scan_cap = max(int(scan_cap), eff_limit * 4, 200)
    batch_size = min(1000, max(eff_limit * 2, 64))

    db_buf: List[Tuple[StreamKey, Dict[str, Any]]] = []
    db_idx = 0
    db_exhausted = False
    db_seek_key: Optional[StreamKey] = start_key
    db_first_fetch = True
    arc_idx = 0
    scanned_items = 0

    def _refill_db() -> None:
        nonlocal db_buf, db_idx, db_exhausted, db_seek_key, db_first_fetch, batch_size
        if db_exhausted:
            return
        use_off = initial_db_offset if db_first_fetch else 0
        # After a sparse first batch under heavy filtering, jump to a single batch covering the
        # remaining scan cap so 2,000 hidden rows take 2 SQLite queries instead of 32.
        req_n = batch_size if db_first_fetch else min(2500, max(batch_size, eff_scan_cap - scanned_items + 1))
        db_first_fetch = False
        rows, more = fetch_db_batch(db_seek_key, req_n, use_off)
        if not rows:
            db_buf = []
            db_idx = 0
            db_exhausted = True
            return
        db_buf = rows
        db_idx = 0
        db_seek_key = rows[-1][0]
        if not more:
            db_exhausted = True

    def _peek_db() -> Optional[Tuple[StreamKey, Dict[str, Any]]]:
        if db_idx >= len(db_buf):
            if db_exhausted:
                return None
            _refill_db()
            if db_idx >= len(db_buf):
                return None
        return db_buf[db_idx]

    def _has_any_unprocessed() -> bool:
        return arc_idx < len(archive_items) or db_idx < len(db_buf) or (not db_exhausted and _peek_db() is not None)

    def _next_merged() -> Optional[Tuple[StreamKey, str, Dict[str, Any]]]:
        nonlocal db_idx, arc_idx
        db_head = _peek_db()
        arc_head = archive_items[arc_idx] if arc_idx < len(archive_items) else None
        if db_head is None and arc_head is None:
            return None
        if db_head is None:
            arc_idx += 1
            return arc_head[0], "archive", arc_head[1]
        if arc_head is None:
            db_idx += 1
            return db_head[0], "db", db_head[1]
        take_db = (db_head[0] >= arc_head[0]) if scan_desc else (db_head[0] <= arc_head[0])
        if take_db:
            db_idx += 1
            return db_head[0], "db", db_head[1]
        arc_idx += 1
        return arc_head[0], "archive", arc_head[1]

    collected: List[Tuple[StreamKey, Dict[str, Any], int]] = []
    filtered_noise_count = 0
    trailing_noise_count = 0
    total_visible_seen = 0
    last_processed_key: Optional[StreamKey] = start_key
    has_more = False
    scan_limit_reached = False
    peeking_for_more = False
    found_lookahead_visible = False

    while True:
        if scanned_items >= eff_scan_cap:
            if _has_any_unprocessed():
                has_more = True
                scan_limit_reached = True
            break
        nxt = _next_merged()
        if nxt is None:
            break

        item_key, item_kind, raw_msg = nxt
        scanned_items += 1
        last_processed_key = item_key

        if item_kind == "db":
            transformed = _transform_db_message(
                raw_msg,
                session=session,
                recalls_by_id=recalls_by_id,
                represented_target_sids=represented_target_sids,
                suppressed_tip_keys=suppressed_tip_keys,
                allow_tip_suppression=allow_tip_suppression,
                compact_after_merge=compact_after_merge,
                filter_message_fn=filter_message_fn,
            )
            if transformed is None:
                continue
            if exclude_noise and is_noise_message(transformed):
                if skip_remaining == 0:
                    if peeking_for_more:
                        trailing_noise_count += 1
                    else:
                        filtered_noise_count += 1
                continue
            vis_msg = transformed
        else:
            vis_msg = raw_msg

        total_visible_seen += 1
        if skip_remaining > 0:
            skip_remaining -= 1
            continue

        if not peeking_for_more:
            collected.append((item_key, vis_msg, filtered_noise_count))
            if len(collected) >= eff_limit:
                peeking_for_more = True
        else:
            has_more = True
            found_lookahead_visible = True
            break

    if exclude_noise and (not has_more or (scan_limit_reached and not found_lookahead_visible)):
        filtered_noise_count += trailing_noise_count

    non_lookahead_visible = total_visible_seen - (1 if found_lookahead_visible else 0)
    cumulative_visible = seen_before + non_lookahead_visible

    total_is_exact = False
    if is_unfiltered_db_only:
        if not has_more and initial_db_offset == 0 and start_key is None:
            visible_total = total_visible_seen
            total_is_exact = True
        elif count_unfiltered_fn is not None:
            visible_total = int(count_unfiltered_fn())
            total_is_exact = True
        else:
            visible_total = cumulative_visible
            total_is_exact = not has_more
    else:
        if not has_more and not scan_limit_reached:
            visible_total = cumulative_visible
            total_is_exact = True
        elif start_key is None and cur_info.skip_offset == 0 and db_exhausted:
            extra_visible = 0
            for _, r_msg in db_buf[db_idx:]:
                tr = _transform_db_message(
                    r_msg,
                    session=session,
                    recalls_by_id=recalls_by_id,
                    represented_target_sids=represented_target_sids,
                    suppressed_tip_keys=suppressed_tip_keys,
                    allow_tip_suppression=allow_tip_suppression,
                    compact_after_merge=compact_after_merge,
                    filter_message_fn=filter_message_fn,
                )
                if tr is None or (exclude_noise and is_noise_message(tr)):
                    continue
                extra_visible += 1
            extra_visible += max(0, len(archive_items) - arc_idx)
            visible_total = seen_before + total_visible_seen + extra_visible
            total_is_exact = True
        else:
            visible_total = seen_before + total_visible_seen
            total_is_exact = False

    reversed_for_display = bool(latest and order == "asc")
    display_entries = list(reversed(collected)) if reversed_for_display else list(collected)
    messages_out = [entry[1] for entry in display_entries]
    keys_out = [entry[0] for entry in display_entries]
    noise_cums_out = [entry[2] for entry in display_entries]

    enrichment_summary: Optional[Dict[str, Any]] = None
    if enrich_fn is not None:
        messages_out, enrichment_summary = enrich_fn(messages_out)

    truncated = False
    omitted_count = 0
    if apply_budget_fn is not None and max_chars is not None and max_chars > 0 and messages_out:
        pre_len = len(messages_out)
        messages_out, truncated, omitted_count = apply_budget_fn(
            messages_out, max_chars, reversed_for_display
        )
        if omitted_count > 0:
            if reversed_for_display:
                drop_n = pre_len - len(messages_out)
                keys_out = keys_out[drop_n:]
                noise_cums_out = noise_cums_out[drop_n:]
            else:
                keys_out = keys_out[: len(messages_out)]
                noise_cums_out = noise_cums_out[: len(messages_out)]

    next_cursor: Optional[str] = None
    if truncated and omitted_count > 0:
        has_more = True
        scan_limit_reached = False
        if keys_out:
            cursor_key = keys_out[0] if reversed_for_display else keys_out[-1]
            if exclude_noise:
                filtered_noise_count = noise_cums_out[0] if reversed_for_display else noise_cums_out[-1]
            next_seen = seen_before + (non_lookahead_visible - omitted_count)
            next_cursor = encode_message_cursor(
                cursor_key,
                aad=cursor_aad,
                offset=display_offset + len(messages_out),
                seen_before=next_seen,
            )
    elif has_more:
        if scan_limit_reached and not found_lookahead_visible and last_processed_key is not None:
            next_cursor = encode_message_cursor(
                last_processed_key,
                aad=cursor_aad,
                offset=display_offset + len(messages_out),
                seen_before=cumulative_visible,
                skip_remaining=skip_remaining,
            )
        elif keys_out:
            cursor_key = keys_out[0] if reversed_for_display else keys_out[-1]
            next_cursor = encode_message_cursor(
                cursor_key,
                aad=cursor_aad,
                offset=display_offset + len(messages_out),
                seen_before=cumulative_visible,
            )
        elif last_processed_key is not None:
            next_cursor = encode_message_cursor(
                last_processed_key,
                aad=cursor_aad,
                offset=display_offset,
                seen_before=cumulative_visible,
                skip_remaining=skip_remaining,
            )

    return UnifiedMessagePage(
        messages=messages_out,
        has_more=has_more,
        next_cursor=next_cursor,
        scan_limit_reached=scan_limit_reached,
        total=visible_total,
        total_is_exact=total_is_exact,
        filtered_noise_count=filtered_noise_count,
        truncated=truncated,
        omitted_count=omitted_count,
        enrichment_summary=enrichment_summary,
    )

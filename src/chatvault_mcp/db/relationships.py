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

"""Fast local contact relationship graph and personal CRM signal analytics."""
from __future__ import annotations

import contextlib
import datetime
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
import unicodedata

from chatvault_mcp.db.open_loops import canonical_self_wxids, extract_at_userlist
from chatvault_mcp.db.reader import HistoryReader, _fast_decompress
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.privacy import PrivacyPolicy, redact_text
from chatvault_mcp.privacy_scope import (
    SessionMetaIndex,
    is_session_excluded,
    is_target_excluded,
)

logger = logging.getLogger("chatvault_mcp.db.relationships")

_GROUP_SUFFIXES = ("@chatroom", "@im.chatroom")
_VALID_SORT_BY = ("recency", "volume", "dormant", "shared_groups")
_SYSTEM_USERNAMES = frozenset(
    {
        "filehelper",
        "fmessage",
        "medianote",
        "floatbottle",
        "qmessage",
        "tmessage",
        "qqmail",
        "newsapp",
        "notifymessage",
        "chatroom_session_box",
        "message_fold",
        "weixin",
    }
)
_DEFAULT_DORMANT_DAYS = 30
_MAX_SHARED_GROUPS_PER_CONTACT = 10
_MAX_OVERLAP_WINDOWS = 20
_CO_ACTIVITY_BUCKET_SECONDS = 3600

_APPMSG_TYPE_RE = re.compile(r"<appmsg\b[^>]*>.*?<type>\s*(\d+)\s*</type>", re.DOTALL | re.IGNORECASE)
_APPMSG_TITLE_RE = re.compile(
    r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.DOTALL | re.IGNORECASE
)
_APPMSG_URL_RE = re.compile(
    r"<url>(?:<!\[CDATA\[)?\s*(https?://[^<\]]+)", re.DOTALL | re.IGNORECASE
)
_FILE_EXT_RE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|csv|txt|md|zip|rar|7z|tar|gz|pages|numbers|key|epub)\b",
    re.IGNORECASE,
)
_HTTP_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_REFERMSG_RE = re.compile(r"<refermsg\b[^>]*>.*?</refermsg>", re.DOTALL | re.IGNORECASE)
_AT_DELIMS = frozenset(" \t\r\n\u2005,，:：.。!！?？;；)）]】")


def _norm(val: Any) -> str:
    if val is None:
        return ""
    text = unicodedata.normalize("NFKC", str(val))
    return " ".join(text.strip().split()).casefold()


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    if isinstance(val, bytes):
        val = val.decode("utf-8", errors="replace")
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _is_group_id(username: str) -> bool:
    return username.lower().endswith(_GROUP_SUFFIXES)


def _is_system_account(username: str) -> bool:
    return username.lower() in _SYSTEM_USERNAMES


def _fmt_epoch(ts: Optional[int]) -> str:
    if not ts or ts <= 0:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return str(ts)


def _empty_artifact_bucket() -> Dict[str, Any]:
    return {"count": 0, "latest_server_id_str": None, "latest_at": None}


def _new_artifacts_rollup() -> Dict[str, Any]:
    return {
        "links": _empty_artifact_bucket(),
        "files": _empty_artifact_bucket(),
        "transfers": _empty_artifact_bucket(),
        "total_count": 0,
    }


def _record_artifact(
    rollup: Dict[str, Any],
    kind: str,
    *,
    server_id: int,
    create_time: int,
    count_delta: int = 1,
) -> None:
    bucket = rollup[kind]
    bucket["count"] += count_delta
    rollup["total_count"] += count_delta
    prev_ts = bucket["latest_at"]
    prev_sid = _safe_int(bucket["latest_server_id_str"], 0) if bucket["latest_server_id_str"] else 0
    if (
        prev_ts is None
        or create_time > prev_ts
        or (create_time == prev_ts and server_id > prev_sid)
    ):
        bucket["latest_at"] = create_time
        bucket["latest_server_id_str"] = str(server_id) if server_id else None


def _merge_artifacts(target: Dict[str, Any], other: Dict[str, Any]) -> None:
    for kind in ("links", "files", "transfers"):
        src = other[kind]
        if src["count"] <= 0:
            continue
        _record_artifact(
            target,
            kind,
            server_id=_safe_int(src["latest_server_id_str"], 0),
            create_time=src["latest_at"] or 0,
            count_delta=src["count"],
        )


def _classify_appmsg_artifact(
    sub_type: int,
    raw_content: Any,
    wc_ct: Any,
    compress_col: Any,
) -> Optional[str]:
    """Classify a base_type=49 row into 'files', 'links', 'transfers', or None."""
    if sub_type == 57:
        return None
    if sub_type == 6:
        return "files"
    if sub_type in (4, 5):
        return "links"
    if sub_type in (2000, 2001):
        return "transfers"

    text = _fast_decompress(raw_content, wc_ct, compress_col)
    if not text:
        return None

    low = text.lower()
    if "<refermsg" in low:
        return None

    app_type = 0
    m_type = _APPMSG_TYPE_RE.search(text)
    if m_type:
        app_type = _safe_int(m_type.group(1), 0)

    if app_type == 57:
        return None
    if app_type == 6:
        return "files"
    if app_type in (4, 5):
        return "links"
    if app_type in (2000, 2001) or "<wcpayinfo" in low:
        return "transfers"

    if app_type == 0:
        if "<appattach" in low:
            return "files"
        m_title = _APPMSG_TITLE_RE.search(text)
        if m_title and _FILE_EXT_RE.search(m_title.group(1)):
            return "files"
        if _APPMSG_URL_RE.search(text):
            return "links"

    return None


def _text_mentions_names(text: str, names_cf: Sequence[str]) -> bool:
    if not text or "@" not in text or not names_cf:
        return False
    text_cf = text.casefold()
    for name in names_cf:
        if not name:
            continue
        token = f"@{name}"
        idx = text_cf.find(token)
        while idx >= 0:
            after = idx + len(token)
            if after >= len(text_cf) or text_cf[after] in _AT_DELIMS:
                return True
            idx = text_cf.find(token, idx + 1)
    return False


def _redact_string(val: str) -> str:
    if not val:
        return val
    return redact_text(val, redact_urls=True)[0]


def _inbound_sql_expr(contact_ids: Sequence[int], self_ids: Sequence[int]) -> str:
    """Build deterministic SQL boolean expression identifying inbound DM messages."""
    c_ids = sorted({int(i) for i in contact_ids if isinstance(i, int) and i > 0})
    s_ids = sorted({int(i) for i in self_ids if isinstance(i, int) and i > 0})
    if c_ids and s_ids:
        c_list = ",".join(str(i) for i in c_ids)
        s_list = ",".join(str(i) for i in s_ids)
        return (
            f"CASE WHEN real_sender_id IN ({c_list}) THEN 1 "
            f"WHEN real_sender_id IN ({s_list}) THEN 0 "
            f"WHEN status != 2 THEN 1 ELSE 0 END = 1"
        )
    if c_ids:
        c_list = ",".join(str(i) for i in c_ids)
        return (
            f"CASE WHEN real_sender_id IN ({c_list}) THEN 1 "
            f"WHEN real_sender_id IS NOT NULL AND real_sender_id != 0 THEN 0 "
            f"WHEN status != 2 THEN 1 ELSE 0 END = 1"
        )
    if s_ids:
        s_list = ",".join(str(i) for i in s_ids)
        return (
            f"CASE WHEN real_sender_id IN ({s_list}) THEN 0 "
            f"WHEN real_sender_id IS NOT NULL AND real_sender_id != 0 THEN 1 "
            f"WHEN status != 2 THEN 1 ELSE 0 END = 1"
        )
    return "COALESCE(status, 0) != 2"


def _compute_reciprocity(total_inbound: int, total_outbound: int) -> float:
    hi = max(total_inbound, total_outbound)
    if hi <= 0:
        return 0.0
    lo = min(total_inbound, total_outbound)
    return round(lo / hi, 4)


class RelationshipAnalyzer:
    """Direct-SQL portfolio relationship analytics and personal CRM signal engine."""

    def __init__(
        self,
        reader: HistoryReader,
        *,
        self_wxid: Optional[str] = None,
        privacy_policy: Optional[PrivacyPolicy] = None,
    ) -> None:
        self.reader = reader
        self.self_wxid = (self_wxid or getattr(reader, "wxid", "") or "").strip()
        self._self_wxids_low = {w.lower() for w in canonical_self_wxids(self.self_wxid)}
        self.privacy_policy = privacy_policy

    def _has_active_policy(self) -> bool:
        return self.privacy_policy is not None and not self.privacy_policy.is_empty

    def _load_contacts_and_groups(
        self,
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Set[str]]]:
        """Load contacts, chat rooms, and room->members map from contact.db in a single connection."""
        contacts: Dict[str, Dict[str, Any]] = {}
        rooms: Dict[str, Dict[str, Any]] = {}
        room_members: Dict[str, Set[str]] = {}

        contact_db = getattr(self.reader, "contact_db", None)
        if (
            isinstance(contact_db, Path)
            and not contact_db.is_symlink()
            and not contact_db.parent.is_symlink()
            and contact_db.is_file()
        ):
            try:
                with contextlib.closing(
                    sqlite3.connect(
                        f"{contact_db.resolve().as_uri()}?mode=ro",
                        uri=True,
                        timeout=15.0,
                    )
                ) as db:
                    db.execute("PRAGMA busy_timeout = 15000;")
                    db.row_factory = sqlite3.Row
                    tables = {
                        r[0]
                        for r in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table';"
                        ).fetchall()
                    }

                    # Optional WeChat 4.x contact_label table
                    label_map: Dict[str, str] = {}
                    if "contact_label" in tables:
                        lcols = {
                            r[1] for r in db.execute("PRAGMA table_info(contact_label);").fetchall()
                        }
                        lid_col = "label_id_" if "label_id_" in lcols else ("label_id" if "label_id" in lcols else None)
                        lname_col = "label_name_" if "label_name_" in lcols else ("label_name" if "label_name" in lcols else None)
                        if lid_col and lname_col:
                            for lrow in db.execute(
                                f"SELECT {lid_col}, {lname_col} FROM contact_label;"
                            ).fetchall():
                                lid = str(lrow[0] or "").strip()
                                lname = str(lrow[1] or "").strip()
                                if lid and lname:
                                    label_map[lid] = lname

                    contact_id_to_uname: Dict[int, str] = {}
                    name2id_to_uname: Dict[int, str] = {}

                    if "contact" in tables:
                        cols = {r[1] for r in db.execute("PRAGMA table_info(contact);").fetchall()}
                        has_id = "id" in cols
                        has_tags = "tags" in cols
                        has_label_ids = "label_id_list" in cols
                        select_parts = [
                            "id" if has_id else "rowid AS id",
                            "username",
                            "COALESCE(alias, '') AS alias" if "alias" in cols else "'' AS alias",
                            "COALESCE(remark, '') AS remark" if "remark" in cols else "'' AS remark",
                            "COALESCE(nick_name, '') AS nick_name" if "nick_name" in cols else "'' AS nick_name",
                            "COALESCE(tags, '') AS tags" if has_tags else "'' AS tags",
                            "COALESCE(label_id_list, '') AS label_id_list"
                            if has_label_ids
                            else "'' AS label_id_list",
                        ]
                        for r in db.execute(
                            f"SELECT {', '.join(select_parts)} FROM contact;"
                        ).fetchall():
                            uname = str(r["username"] or "").strip()
                            if not uname:
                                continue
                            cid = _safe_int(r["id"], 0)
                            if cid > 0:
                                contact_id_to_uname[cid] = uname
                            tags: List[str] = []
                            raw_tags = str(r["tags"] or "").strip()
                            if raw_tags:
                                for part in raw_tags.split(","):
                                    cleaned = part.strip()
                                    if cleaned and cleaned not in tags:
                                        tags.append(cleaned)
                            raw_lids = str(r["label_id_list"] or "").strip()
                            if raw_lids and label_map:
                                for part in raw_lids.split(","):
                                    lname = label_map.get(part.strip())
                                    if lname and lname not in tags:
                                        tags.append(lname)
                            remark = str(r["remark"] or "").strip()
                            nick = str(r["nick_name"] or "").strip()
                            alias = str(r["alias"] or "").strip()
                            disp = remark or nick or alias or uname
                            contacts[uname] = {
                                "username": uname,
                                "display_name": disp,
                                "remark": remark,
                                "nick_name": nick,
                                "alias": alias,
                                "tags": tags,
                                "is_group": _is_group_id(uname),
                            }

                    if "name2id" in tables:
                        n2i_cols = {
                            r[1] for r in db.execute("PRAGMA table_info(name2id);").fetchall()
                        }
                        if "username" in n2i_cols:
                            for r in db.execute(
                                "SELECT rowid, username FROM name2id;"
                            ).fetchall():
                                rid = _safe_int(r[0], 0)
                                uname = str(r[1] or "").strip()
                                if rid > 0 and uname:
                                    name2id_to_uname[rid] = uname

                    if {"chat_room", "chatroom_member"}.issubset(tables):
                        room_id_to_uname: Dict[int, str] = {}
                        for r in db.execute("SELECT id, username FROM chat_room;").fetchall():
                            rid = _safe_int(r["id"], 0)
                            runame = str(r["username"] or "").strip()
                            if rid <= 0 or not runame:
                                continue
                            room_id_to_uname[rid] = runame
                            c_info = contacts.get(runame, {})
                            rooms[runame] = {
                                "username": runame,
                                "display_name": c_info.get("display_name") or runame,
                                "remark": c_info.get("remark", ""),
                                "nick_name": c_info.get("nick_name", ""),
                                "alias": c_info.get("alias", ""),
                                "tags": list(c_info.get("tags", [])),
                                "last_timestamp": 0,
                            }
                            room_members.setdefault(runame, set())

                        for r in db.execute(
                            "SELECT room_id, member_id FROM chatroom_member;"
                        ).fetchall():
                            rid = _safe_int(r["room_id"], 0)
                            mid = _safe_int(r["member_id"], 0)
                            runame = room_id_to_uname.get(rid)
                            if not runame or mid <= 0:
                                continue
                            muname = name2id_to_uname.get(mid) or contact_id_to_uname.get(mid)
                            if muname:
                                room_members[runame].add(muname)
            except sqlite3.Error as exc:
                logger.debug("RelationshipAnalyzer contact.db read error: %s", exc)

        return contacts, rooms, room_members

    def _load_session_timestamps(self) -> Dict[str, int]:
        """Load username -> last_timestamp from session.db in one query."""
        session_ts: Dict[str, int] = {}
        session_db = getattr(self.reader, "session_db", None)
        if (
            isinstance(session_db, Path)
            and not session_db.is_symlink()
            and not session_db.parent.is_symlink()
            and session_db.is_file()
        ):
            try:
                with contextlib.closing(
                    sqlite3.connect(
                        f"{session_db.resolve().as_uri()}?mode=ro",
                        uri=True,
                        timeout=15.0,
                    )
                ) as db:
                    db.execute("PRAGMA busy_timeout = 15000;")
                    for uname, ts in db.execute(
                        "SELECT username, last_timestamp FROM SessionTable;"
                    ).fetchall():
                        u = str(uname or "").strip()
                        if u:
                            session_ts[u] = _safe_int(ts, 0)
            except sqlite3.Error as exc:
                logger.debug("RelationshipAnalyzer session.db read error: %s", exc)
        return session_ts

    def _build_shard_context(
        self,
    ) -> Tuple[
        Optional[sqlite3.Connection],
        Dict[str, List[str]],
        Dict[str, str],
        Dict[str, List[Tuple[str, sqlite3.Connection]]],
        Dict[str, Dict[str, List[int]]],
        Dict[str, Dict[int, str]],
    ]:
        """Collect shard table locations and inverted per-shard Name2Id indices.

        Caller MUST hold ``self.reader.shards._lock``.
        """
        shards = getattr(self.reader, "shards", None)
        if shards is None:
            return None, {}, {}, {}, {}, {}
        discovered = shards.discover_shards()
        if not discovered:
            return None, {}, {}, {}, {}, {}

        conn = shards.get_connection()
        table_shards = {k: list(v) for k, v in shards._table_shards.items()}
        shard_labels = dict(shards._shard_labels)
        overflow_tables = shards.get_overflow_tables()

        self.reader.sender.reload_if_changed()
        name2id_snap = self.reader.sender.snapshot_name2id()
        user_to_ids: Dict[str, Dict[str, List[int]]] = {}
        id_to_user: Dict[str, Dict[int, str]] = {}
        for label, mapping in name2id_snap.items():
            inv: Dict[str, List[int]] = {}
            fwd: Dict[int, str] = {}
            for rid, uname in mapping.items():
                if not uname:
                    continue
                irid = _safe_int(rid, 0)
                if irid > 0:
                    inv.setdefault(uname, []).append(irid)
                    fwd[irid] = uname
            user_to_ids[label] = inv
            id_to_user[label] = fwd

        return conn, table_shards, shard_labels, overflow_tables, user_to_ids, id_to_user

    def _table_sources(
        self,
        table_name: str,
        conn: Optional[sqlite3.Connection],
        table_shards: Mapping[str, Sequence[str]],
        shard_labels: Mapping[str, str],
        overflow_tables: Mapping[str, Sequence[Tuple[str, sqlite3.Connection]]],
    ) -> List[Tuple[sqlite3.Connection, Optional[str], str]]:
        sources: List[Tuple[sqlite3.Connection, Optional[str], str]] = []
        if conn is not None:
            for schema in table_shards.get(table_name, ()):
                sources.append((conn, schema, shard_labels.get(schema, schema)))
        for label, oconn in overflow_tables.get(table_name, ()):
            sources.append((oconn, None, label))
        return sources

    def _aggregate_dm_table(
        self,
        contact_username: str,
        sources: Sequence[Tuple[sqlite3.Connection, Optional[str], str]],
        user_to_ids: Mapping[str, Mapping[str, List[int]]],
        *,
        cutoff_30d: int,
        cutoff_90d: int,
    ) -> Dict[str, Any]:
        """Compute DM cadence and artifact rollups across all shards with direct SQL."""
        tname = md5_table(contact_username)
        safe_tname = tname.replace('"', '""')
        total_messages = 0
        total_inbound = 0
        total_outbound = 0
        inbound_30d = 0
        outbound_30d = 0
        inbound_90d = 0
        outbound_90d = 0
        first_seen: Optional[int] = None
        last_seen: Optional[int] = None
        last_inbound_at: Optional[int] = None
        last_outbound_at: Optional[int] = None
        artifacts = _new_artifacts_rollup()

        self_cands = canonical_self_wxids(self.self_wxid)

        for db_conn, schema, shard_label in sources:
            tbl_ref = f'{schema}."{safe_tname}"' if schema else f'"{safe_tname}"'
            shard_inv = user_to_ids.get(shard_label, {})
            contact_ids = shard_inv.get(contact_username, ())
            self_ids: List[int] = []
            for sw in self_cands:
                self_ids.extend(shard_inv.get(sw, ()))

            in_expr = _inbound_sql_expr(contact_ids, self_ids)
            try:
                row = db_conn.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_messages,
                        MIN(create_time) AS first_seen,
                        MAX(create_time) AS last_seen,
                        SUM(CASE WHEN ({in_expr}) THEN 1 ELSE 0 END) AS total_inbound,
                        SUM(CASE WHEN NOT ({in_expr}) THEN 1 ELSE 0 END) AS total_outbound,
                        MAX(CASE WHEN ({in_expr}) THEN create_time END) AS last_inbound_at,
                        MAX(CASE WHEN NOT ({in_expr}) THEN create_time END) AS last_outbound_at,
                        SUM(CASE WHEN create_time >= ? AND ({in_expr}) THEN 1 ELSE 0 END) AS inbound_30d,
                        SUM(CASE WHEN create_time >= ? AND NOT ({in_expr}) THEN 1 ELSE 0 END) AS outbound_30d,
                        SUM(CASE WHEN create_time >= ? AND ({in_expr}) THEN 1 ELSE 0 END) AS inbound_90d,
                        SUM(CASE WHEN create_time >= ? AND NOT ({in_expr}) THEN 1 ELSE 0 END) AS outbound_90d,
                        SUM(CASE WHEN (local_type & 4294967295) = 49 THEN 1 ELSE 0 END) AS appmsg_count,
                        SUM(CASE WHEN (local_type & 4294967295) = 1
                                      AND typeof(message_content) = 'text'
                                      AND (message_content LIKE '%http://%' OR message_content LIKE '%https://%')
                                 THEN 1 ELSE 0 END) AS text_link_count
                    FROM {tbl_ref}
                    WHERE COALESCE(local_type & 4294967295, 1) NOT IN (10000, 10002);
                    """,
                    (cutoff_30d, cutoff_30d, cutoff_90d, cutoff_90d),
                ).fetchone()
            except sqlite3.Error as exc:
                logger.debug("DM aggregate SQL error on %s (%s): %s", tbl_ref, shard_label, exc)
                continue

            if not row:
                continue

            cnt = _safe_int(row[0], 0)
            if cnt <= 0:
                continue

            total_messages += cnt
            fs = _safe_int(row[1], 0) or None
            ls = _safe_int(row[2], 0) or None
            if fs is not None and (first_seen is None or fs < first_seen):
                first_seen = fs
            if ls is not None and (last_seen is None or ls > last_seen):
                last_seen = ls

            total_inbound += _safe_int(row[3], 0)
            total_outbound += _safe_int(row[4], 0)
            li = _safe_int(row[5], 0) or None
            lo = _safe_int(row[6], 0) or None
            if li is not None and (last_inbound_at is None or li > last_inbound_at):
                last_inbound_at = li
            if lo is not None and (last_outbound_at is None or lo > last_outbound_at):
                last_outbound_at = lo

            inbound_30d += _safe_int(row[7], 0)
            outbound_30d += _safe_int(row[8], 0)
            inbound_90d += _safe_int(row[9], 0)
            outbound_90d += _safe_int(row[10], 0)

            appmsg_count = _safe_int(row[11], 0)
            text_link_count = _safe_int(row[12], 0)

            if appmsg_count > 0:
                try:
                    app_rows = db_conn.execute(
                        f"""
                        SELECT server_id, create_time, local_type,
                               message_content, compress_content, WCDB_CT_message_content
                        FROM {tbl_ref}
                        WHERE (local_type & 4294967295) = 49;
                        """
                    ).fetchall()
                    for arow in app_rows:
                        raw_type = _safe_int(arow[2], 49)
                        sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
                        kind = _classify_appmsg_artifact(sub_type, arow[3], arow[5], arow[4])
                        if kind is not None:
                            _record_artifact(
                                artifacts,
                                kind,
                                server_id=_safe_int(arow[0], 0),
                                create_time=_safe_int(arow[1], 0),
                            )
                except sqlite3.Error as exc:
                    logger.debug("DM appmsg scan error on %s: %s", tbl_ref, exc)

            if text_link_count > 0:
                try:
                    latest_link = db_conn.execute(
                        f"""
                        SELECT server_id, create_time
                        FROM {tbl_ref}
                        WHERE (local_type & 4294967295) = 1
                          AND typeof(message_content) = 'text'
                          AND (message_content LIKE '%http://%' OR message_content LIKE '%https://%')
                        ORDER BY create_time DESC, server_id DESC
                        LIMIT 1;
                        """
                    ).fetchone()
                    if latest_link:
                        _record_artifact(
                            artifacts,
                            "links",
                            server_id=_safe_int(latest_link[0], 0),
                            create_time=_safe_int(latest_link[1], 0),
                            count_delta=text_link_count,
                        )
                except sqlite3.Error as exc:
                    logger.debug("DM text-link scan error on %s: %s", tbl_ref, exc)

        return {
            "total_messages": total_messages,
            "total_inbound": total_inbound,
            "total_outbound": total_outbound,
            "inbound_30d": inbound_30d,
            "outbound_30d": outbound_30d,
            "inbound_90d": inbound_90d,
            "outbound_90d": outbound_90d,
            "first_seen": first_seen,
            "last_seen": last_seen,
            "last_inbound_at": last_inbound_at,
            "last_outbound_at": last_outbound_at,
            "artifacts": artifacts,
        }

    def _build_visible_universe(
        self,
    ) -> Tuple[
        SessionMetaIndex,
        Dict[str, Dict[str, Any]],
        Dict[str, Dict[str, Any]],
        Dict[str, Set[str]],
        Dict[str, List[str]],
        Dict[str, int],
    ]:
        """Load contact/group/session graphs and filter out all excluded entities BEFORE analysis."""
        policy = self.privacy_policy
        has_policy = self._has_active_policy()
        meta_index = (
            SessionMetaIndex.build(self.reader, include_chats=True, policy=policy)
            if has_policy
            else SessionMetaIndex.empty()
        )

        raw_contacts, raw_rooms, raw_room_members = self._load_contacts_and_groups()
        session_ts = self._load_session_timestamps()

        # Enrich rooms from session.db in case a chatroom exists in SessionTable
        for uname, ts in session_ts.items():
            if _is_group_id(uname):
                if uname in raw_rooms:
                    raw_rooms[uname]["last_timestamp"] = max(raw_rooms[uname]["last_timestamp"], ts)
            elif uname not in raw_contacts:
                disp = self.reader.sender.resolve_display_name(uname)
                raw_contacts[uname] = {
                    "username": uname,
                    "display_name": disp or uname,
                    "remark": "",
                    "nick_name": "",
                    "alias": "",
                    "tags": [],
                    "is_group": False,
                }

        # 1. Filter contacts strictly BEFORE computing any group membership or counts
        visible_contacts: Dict[str, Dict[str, Any]] = {}
        for uname, info in raw_contacts.items():
            if _is_group_id(uname) or _is_system_account(uname):
                continue
            if self._self_wxids_low and uname.lower() in self._self_wxids_low:
                continue
            if has_policy and policy is not None:
                if is_session_excluded(
                    policy,
                    uname,
                    meta_index,
                    extra_display=info.get("display_name", ""),
                    extra_remark=info.get("remark", ""),
                    extra_nick=info.get("nick_name", ""),
                    extra_alias=info.get("alias", ""),
                    extra_tags=info.get("tags") or None,
                    is_group=False,
                ):
                    continue
            visible_contacts[uname] = info

        # 2. Filter groups strictly BEFORE computing shared_group_count / mutual_groups
        visible_rooms: Dict[str, Dict[str, Any]] = {}
        visible_room_members: Dict[str, Set[str]] = {}
        contact_to_rooms: Dict[str, List[str]] = {}

        for runame, rinfo in raw_rooms.items():
            if has_policy and policy is not None:
                if is_session_excluded(
                    policy,
                    runame,
                    meta_index,
                    extra_display=rinfo.get("display_name", ""),
                    extra_remark=rinfo.get("remark", ""),
                    extra_nick=rinfo.get("nick_name", ""),
                    extra_alias=rinfo.get("alias", ""),
                    extra_tags=rinfo.get("tags") or None,
                    is_group=True,
                ):
                    continue

            raw_members = raw_room_members.get(runame, set())
            if has_policy and policy is not None:
                kept_members: Set[str] = set()
                for m in raw_members:
                    mc = raw_contacts.get(m, {})
                    if is_session_excluded(
                        policy,
                        m,
                        meta_index,
                        extra_display=mc.get("display_name", ""),
                        extra_remark=mc.get("remark", ""),
                        extra_nick=mc.get("nick_name", ""),
                        extra_alias=mc.get("alias", ""),
                        extra_tags=mc.get("tags") or None,
                        is_group=False,
                    ):
                        continue
                    kept_members.add(m)
            else:
                kept_members = set(raw_members)

            r_copy = dict(rinfo)
            r_copy["member_count"] = len(kept_members)
            visible_rooms[runame] = r_copy
            visible_room_members[runame] = kept_members

            for m in kept_members:
                if m in visible_contacts:
                    contact_to_rooms.setdefault(m, []).append(runame)

        # Sort each contact's visible shared groups deterministically by recency desc, username asc
        for m, rlist in contact_to_rooms.items():
            rlist.sort(
                key=lambda rg: (-visible_rooms[rg]["last_timestamp"], rg)
            )

        return (
            meta_index,
            visible_contacts,
            visible_rooms,
            visible_room_members,
            contact_to_rooms,
            session_ts,
        )

    def _resolve_visible_contact(
        self,
        query: str,
        visible_contacts: Mapping[str, Mapping[str, Any]],
    ) -> Optional[str]:
        needle = (query or "").strip()
        if not needle:
            return None
        if needle in visible_contacts:
            return needle
        needle_cf = needle.casefold()
        best: Optional[Tuple[int, str]] = None
        for uname, info in visible_contacts.items():
            u_cf = uname.casefold()
            alias_cf = str(info.get("alias") or "").casefold()
            remark_cf = str(info.get("remark") or "").casefold()
            nick_cf = str(info.get("nick_name") or "").casefold()
            disp_cf = str(info.get("display_name") or "").casefold()

            rank: Optional[int] = None
            if u_cf == needle_cf or (alias_cf and alias_cf == needle_cf):
                rank = 0
            elif needle_cf in (remark_cf, nick_cf, disp_cf):
                rank = 1
            elif any(f.startswith(needle_cf) for f in (remark_cf, nick_cf, disp_cf, alias_cf, u_cf) if f):
                rank = 2
            elif any(needle_cf in f for f in (remark_cf, nick_cf, disp_cf, alias_cf, u_cf) if f):
                rank = 3

            if rank is not None:
                cand = (rank, uname)
                if best is None or cand < best:
                    best = cand
        return best[1] if best is not None else None

    @staticmethod
    def _contact_mention_names(info: Mapping[str, Any]) -> Tuple[str, ...]:
        names: Set[str] = set()
        for key in ("display_name", "remark", "nick_name", "alias"):
            val = str(info.get(key) or "").strip()
            if val:
                names.add(val.casefold())
        return tuple(sorted(names))

    def _analyze_between(
        self,
        between: Sequence[str],
        *,
        limit: int,
        redact: bool,
        now_ts: int,
        meta_index: SessionMetaIndex,
        visible_contacts: Mapping[str, Mapping[str, Any]],
        visible_rooms: Mapping[str, Mapping[str, Any]],
        contact_to_rooms: Mapping[str, Sequence[str]],
    ) -> Dict[str, Any]:
        cleaned = [str(x or "").strip() for x in between if str(x or "").strip()]
        if len(cleaned) != 2:
            raise ValueError("`between` must specify exactly two non-empty contact identifiers")

        raw_a, raw_b = cleaned[0], cleaned[1]
        policy = self.privacy_policy
        has_policy = self._has_active_policy()

        # Fail-closed privacy check on BOTH raw targets before resolving or computing any counts
        if has_policy and policy is not None:
            if is_target_excluded(policy, raw_a, meta_index, is_group=False) or is_target_excluded(
                policy, raw_b, meta_index, is_group=False
            ):
                return {
                    "schema": "wechat.core.v1",
                    "mode": "between",
                    "found": False,
                    "excluded": True,
                    "contacts": [],
                    "mutual_group_count": 0,
                    "mutual_groups": [],
                    "co_activity_count": 0,
                    "co_mention_count": 0,
                    "overlapping_windows": [],
                    "shared_artifacts": _new_artifacts_rollup(),
                    "freshness": now_ts,
                }

        user_a = self._resolve_visible_contact(raw_a, visible_contacts)
        user_b = self._resolve_visible_contact(raw_b, visible_contacts)
        unresolved = []
        if user_a is None:
            unresolved.append(raw_a)
        if user_b is None:
            unresolved.append(raw_b)
        if unresolved or user_a is None or user_b is None:
            return {
                "schema": "wechat.core.v1",
                "mode": "between",
                "found": False,
                "excluded": False,
                "unresolved": unresolved,
                "contacts": [],
                "mutual_group_count": 0,
                "mutual_groups": [],
                "co_activity_count": 0,
                "co_mention_count": 0,
                "overlapping_windows": [],
                "shared_artifacts": _new_artifacts_rollup(),
                "freshness": now_ts,
            }

        info_a = visible_contacts[user_a]
        info_b = visible_contacts[user_b]
        names_a_cf = self._contact_mention_names(info_a)
        names_b_cf = self._contact_mention_names(info_b)

        rooms_a = set(contact_to_rooms.get(user_a, ()))
        rooms_b = set(contact_to_rooms.get(user_b, ()))
        mutual_room_ids = sorted(
            rooms_a & rooms_b,
            key=lambda rg: (-visible_rooms[rg]["last_timestamp"], rg),
        )

        total_co_activity = 0
        total_co_mentions = 0
        all_windows: List[Dict[str, Any]] = []
        total_artifacts = _new_artifacts_rollup()
        mutual_groups_out: List[Dict[str, Any]] = []

        shards_obj = getattr(self.reader, "shards", None)
        lock_ctx = shards_obj._lock if shards_obj is not None else contextlib.nullcontext()
        with lock_ctx:
            (
                conn,
                table_shards,
                shard_labels,
                overflow_tables,
                user_to_ids,
                id_to_user,
            ) = self._build_shard_context()

            for runame in mutual_room_ids:
                rinfo = visible_rooms[runame]
                g_display = (
                    _redact_string(rinfo["display_name"]) if redact else rinfo["display_name"]
                )
                tname = md5_table(runame)
                safe_tname = tname.replace('"', '""')
                sources = self._table_sources(
                    tname, conn, table_shards, shard_labels, overflow_tables
                )

                a_msgs = 0
                b_msgs = 0
                g_co_mentions = 0
                # bucket_idx -> [min_ts, max_ts, ca, cb]
                buckets: Dict[int, List[int]] = {}
                g_artifacts = _new_artifacts_rollup()

                for db_conn, schema, shard_label in sources:
                    tbl_ref = f'{schema}."{safe_tname}"' if schema else f'"{safe_tname}"'
                    shard_inv = user_to_ids.get(shard_label, {})
                    shard_fwd = id_to_user.get(shard_label, {})
                    ids_a = set(shard_inv.get(user_a, ()))
                    ids_b = set(shard_inv.get(user_b, ()))
                    ab_ids = sorted(ids_a | ids_b)

                    # 1. Fast SQL aggregation of A/B activity and 1-hour co-activity buckets
                    if ab_ids:
                        ab_list = ",".join(str(i) for i in ab_ids)
                        a_cond = (
                            f"real_sender_id IN ({','.join(str(i) for i in sorted(ids_a))})"
                            if ids_a
                            else "0"
                        )
                        b_cond = (
                            f"real_sender_id IN ({','.join(str(i) for i in sorted(ids_b))})"
                            if ids_b
                            else "0"
                        )
                        try:
                            b_rows = db_conn.execute(
                                f"""
                                SELECT
                                    (create_time / {_CO_ACTIVITY_BUCKET_SECONDS}) AS bucket,
                                    MIN(create_time) AS min_ts,
                                    MAX(create_time) AS max_ts,
                                    SUM(CASE WHEN {a_cond} THEN 1 ELSE 0 END) AS ca,
                                    SUM(CASE WHEN {b_cond} THEN 1 ELSE 0 END) AS cb
                                FROM {tbl_ref}
                                WHERE real_sender_id IN ({ab_list})
                                  AND COALESCE(local_type & 4294967295, 1) NOT IN (10000, 10002)
                                GROUP BY bucket;
                                """
                            ).fetchall()
                            for brow in b_rows:
                                b_idx = _safe_int(brow[0], 0)
                                b_min = _safe_int(brow[1], 0)
                                b_max = _safe_int(brow[2], 0)
                                ca = _safe_int(brow[3], 0)
                                cb = _safe_int(brow[4], 0)
                                a_msgs += ca
                                b_msgs += cb
                                prev = buckets.get(b_idx)
                                if prev is None:
                                    buckets[b_idx] = [b_min, b_max, ca, cb]
                                else:
                                    prev[0] = min(prev[0], b_min)
                                    prev[1] = max(prev[1], b_max)
                                    prev[2] += ca
                                    prev[3] += cb
                        except sqlite3.Error as exc:
                            logger.debug("Between bucket SQL error on %s: %s", tbl_ref, exc)

                        # 2. Artifacts authored by A or B in this mutual visible group
                        try:
                            app_rows = db_conn.execute(
                                f"""
                                SELECT server_id, create_time, local_type,
                                       message_content, compress_content, WCDB_CT_message_content
                                FROM {tbl_ref}
                                WHERE real_sender_id IN ({ab_list})
                                  AND (
                                      (local_type & 4294967295) = 49
                                      OR (
                                          (local_type & 4294967295) = 1
                                          AND typeof(message_content) = 'text'
                                          AND (message_content LIKE '%http://%' OR message_content LIKE '%https://%')
                                      )
                                  );
                                """
                            ).fetchall()
                            for arow in app_rows:
                                raw_type = _safe_int(arow[2], 0)
                                base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
                                sub_type = (raw_type >> 32) & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else 0
                                if base_type == 49:
                                    kind = _classify_appmsg_artifact(
                                        sub_type, arow[3], arow[5], arow[4]
                                    )
                                elif base_type == 1:
                                    kind = "links"
                                else:
                                    kind = None
                                if kind is not None:
                                    _record_artifact(
                                        g_artifacts,
                                        kind,
                                        server_id=_safe_int(arow[0], 0),
                                        create_time=_safe_int(arow[1], 0),
                                    )
                        except sqlite3.Error as exc:
                            logger.debug("Between artifact SQL error on %s: %s", tbl_ref, exc)

                    # 3. Co-mentions in this mutual visible group (skipping any excluded sender)
                    mention_clauses = [
                        "(typeof(source) = 'text' AND source LIKE '%atuserlist%')",
                        "(typeof(message_content) = 'text' AND message_content LIKE '%@%')",
                    ]
                    try:
                        m_rows = db_conn.execute(
                            f"""
                            SELECT real_sender_id, source, message_content,
                                   compress_content, WCDB_CT_message_content
                            FROM {tbl_ref}
                            WHERE COALESCE(local_type & 4294967295, 1) NOT IN (10000, 10002)
                              AND ({' OR '.join(mention_clauses)});
                            """
                        ).fetchall()
                        for mrow in m_rows:
                            sender_id = _safe_int(mrow[0], 0)
                            sender_wxid = shard_fwd.get(sender_id, "")
                            if has_policy and policy is not None and sender_wxid:
                                if is_session_excluded(
                                    policy, sender_wxid, meta_index, is_group=False
                                ):
                                    continue
                            at_users = {u.lower() for u in extract_at_userlist(mrow[1])}
                            text = _fast_decompress(mrow[2], mrow[4], mrow[3])
                            if text and "<refermsg" in text.lower():
                                text = _REFERMSG_RE.sub("", text)
                            mentions_a = (
                                user_a.lower() in at_users
                                or _text_mentions_names(text, names_a_cf)
                            )
                            mentions_b = (
                                user_b.lower() in at_users
                                or _text_mentions_names(text, names_b_cf)
                            )
                            if (
                                (sender_id in ids_a and mentions_b)
                                or (sender_id in ids_b and mentions_a)
                                or (mentions_a and mentions_b)
                            ):
                                g_co_mentions += 1
                    except sqlite3.Error as exc:
                        logger.debug("Between co-mention SQL error on %s: %s", tbl_ref, exc)

                g_windows = [
                    {
                        "group": runame,
                        "group_display_name": g_display,
                        "start": vals[0],
                        "end": vals[1],
                        "contact_a_messages": vals[2],
                        "contact_b_messages": vals[3],
                    }
                    for vals in buckets.values()
                    if vals[2] > 0 and vals[3] > 0
                ]
                g_windows.sort(key=lambda w: (-w["end"], w["group"]))
                g_co_activity = len(g_windows)

                total_co_activity += g_co_activity
                total_co_mentions += g_co_mentions
                all_windows.extend(g_windows)
                _merge_artifacts(total_artifacts, g_artifacts)

                mutual_groups_out.append(
                    {
                        "username": runame,
                        "display_name": g_display,
                        "member_count": rinfo["member_count"],
                        "last_timestamp": rinfo["last_timestamp"],
                        "contact_a_messages": a_msgs,
                        "contact_b_messages": b_msgs,
                        "co_activity_count": g_co_activity,
                        "co_mention_count": g_co_mentions,
                        "first_overlap_at": min((w["start"] for w in g_windows), default=None),
                        "last_overlap_at": max((w["end"] for w in g_windows), default=None),
                        "artifacts": g_artifacts,
                    }
                )

        all_windows.sort(key=lambda w: (-w["end"], w["group"]))

        def _summary_contact(u: str, info: Mapping[str, Any]) -> Dict[str, Any]:
            disp = str(info.get("display_name") or u)
            tags = list(info.get("tags") or [])
            if redact:
                disp = _redact_string(disp)
                tags = [_redact_string(t) for t in tags]
            return {
                "username": u,
                "display_name": disp,
                "tags": tags,
                "shared_group_count": len(contact_to_rooms.get(u, ())),
            }

        return {
            "schema": "wechat.core.v1",
            "mode": "between",
            "found": True,
            "excluded": False,
            "contacts": [
                _summary_contact(user_a, info_a),
                _summary_contact(user_b, info_b),
            ],
            "mutual_group_count": len(mutual_groups_out),
            "mutual_groups": mutual_groups_out[:limit],
            "co_activity_count": total_co_activity,
            "co_mention_count": total_co_mentions,
            "overlapping_windows": all_windows[:_MAX_OVERLAP_WINDOWS],
            "shared_artifacts": total_artifacts,
            "freshness": now_ts,
        }

    def analyze(
        self,
        *,
        tag: Optional[str] = None,
        dormant_days: Optional[int] = None,
        min_messages: int = 0,
        sort_by: str = "recency",
        limit: int = 50,
        between: Optional[Sequence[str]] = None,
        redact: bool = False,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run portfolio CRM analytics or pairwise `between` relationship analysis."""
        eff_sort = (sort_by or "recency").strip().lower()
        if eff_sort not in _VALID_SORT_BY:
            raise ValueError(
                f"Invalid sort_by: {sort_by!r}; expected one of {', '.join(_VALID_SORT_BY)}"
            )
        eff_limit = max(1, min(_safe_int(limit, 50), 500))
        eff_min_messages = max(0, _safe_int(min_messages, 0))
        eff_dormant_days: Optional[int] = None
        if dormant_days is not None:
            eff_dormant_days = _safe_int(dormant_days, -1)
            if eff_dormant_days < 1:
                raise ValueError("`dormant_days` must be a positive integer")

        eff_now = int(time.time()) if now_ts is None else int(now_ts)
        dormant_threshold = (
            eff_dormant_days if eff_dormant_days is not None else _DEFAULT_DORMANT_DAYS
        )
        cutoff_30d = eff_now - 30 * 86400
        cutoff_90d = eff_now - 90 * 86400

        (
            meta_index,
            visible_contacts,
            visible_rooms,
            _visible_room_members,
            contact_to_rooms,
            session_ts,
        ) = self._build_visible_universe()

        if between is not None:
            return self._analyze_between(
                between,
                limit=eff_limit,
                redact=bool(redact),
                now_ts=eff_now,
                meta_index=meta_index,
                visible_contacts=visible_contacts,
                visible_rooms=visible_rooms,
                contact_to_rooms=contact_to_rooms,
            )

        tag_norm = _norm(tag) if tag and str(tag).strip() else ""

        # Filter by tag BEFORE touching any message shards for fast tag-scoped CRM views
        candidate_users: List[str] = []
        for uname, info in visible_contacts.items():
            if tag_norm:
                user_tags_norm = {_norm(t) for t in info.get("tags", ())}
                if tag_norm not in user_tags_norm:
                    continue
            candidate_users.append(uname)

        rows_out: List[Dict[str, Any]] = []
        referenced_rooms: Set[str] = set()

        shards_obj = getattr(self.reader, "shards", None)
        lock_ctx = shards_obj._lock if shards_obj is not None else contextlib.nullcontext()
        with lock_ctx:
            (
                conn,
                table_shards,
                shard_labels,
                overflow_tables,
                user_to_ids,
                _id_to_user,
            ) = self._build_shard_context()

            for uname in candidate_users:
                info = visible_contacts[uname]
                tname = md5_table(uname)
                sources = self._table_sources(
                    tname, conn, table_shards, shard_labels, overflow_tables
                )

                if sources:
                    dm = self._aggregate_dm_table(
                        uname,
                        sources,
                        user_to_ids,
                        cutoff_30d=cutoff_30d,
                        cutoff_90d=cutoff_90d,
                    )
                else:
                    dm = {
                        "total_messages": 0,
                        "total_inbound": 0,
                        "total_outbound": 0,
                        "inbound_30d": 0,
                        "outbound_30d": 0,
                        "inbound_90d": 0,
                        "outbound_90d": 0,
                        "first_seen": None,
                        "last_seen": None,
                        "last_inbound_at": None,
                        "last_outbound_at": None,
                        "artifacts": _new_artifacts_rollup(),
                    }

                sess_last = session_ts.get(uname, 0) or None
                last_seen = dm["last_seen"]
                if last_seen is None and sess_last is not None:
                    last_seen = sess_last
                elif last_seen is not None and sess_last is not None and sess_last > last_seen:
                    last_seen = sess_last

                first_seen = dm["first_seen"]
                if first_seen is None and last_seen is not None:
                    first_seen = last_seen

                total_messages = dm["total_messages"]
                if total_messages < eff_min_messages:
                    continue

                days_since: Optional[int] = None
                if last_seen is not None and last_seen > 0:
                    days_since = max(0, (eff_now - last_seen) // 86400)

                has_prior_activity = (total_messages > 0) or (last_seen is not None and last_seen > 0)
                is_dormant = bool(
                    has_prior_activity
                    and days_since is not None
                    and days_since >= dormant_threshold
                )

                if eff_dormant_days is not None and not is_dormant:
                    continue

                contact_rooms = contact_to_rooms.get(uname, ())
                shared_groups_list: List[Dict[str, Any]] = []
                for runame in contact_rooms[:_MAX_SHARED_GROUPS_PER_CONTACT]:
                    rinfo = visible_rooms[runame]
                    r_disp = (
                        _redact_string(rinfo["display_name"])
                        if redact
                        else rinfo["display_name"]
                    )
                    shared_groups_list.append(
                        {
                            "username": runame,
                            "display_name": r_disp,
                            "member_count": rinfo["member_count"],
                            "last_timestamp": rinfo["last_timestamp"],
                        }
                    )
                referenced_rooms.update(contact_rooms)

                display_name = str(info.get("display_name") or uname)
                tags_out = list(info.get("tags") or [])
                if redact:
                    display_name = _redact_string(display_name)
                    tags_out = [_redact_string(t) for t in tags_out]

                rows_out.append(
                    {
                        "username": uname,
                        "display_name": display_name,
                        "tags": tags_out,
                        "first_seen": first_seen,
                        "last_seen": last_seen,
                        "last_contact_at": last_seen,
                        "last_inbound_at": dm["last_inbound_at"],
                        "last_outbound_at": dm["last_outbound_at"],
                        "days_since_last_contact": days_since,
                        "days_dormant": days_since,
                        "total_messages": total_messages,
                        "total_inbound": dm["total_inbound"],
                        "total_outbound": dm["total_outbound"],
                        "inbound_30d": dm["inbound_30d"],
                        "outbound_30d": dm["outbound_30d"],
                        "inbound_90d": dm["inbound_90d"],
                        "outbound_90d": dm["outbound_90d"],
                        "reciprocity_ratio": _compute_reciprocity(
                            dm["total_inbound"], dm["total_outbound"]
                        ),
                        "dormant": is_dormant,
                        "shared_group_count": len(contact_rooms),
                        "shared_groups": shared_groups_list,
                        "artifacts": dm["artifacts"],
                    }
                )

        if eff_sort == "recency":
            rows_out.sort(
                key=lambda c: (-(c["last_seen"] or 0), -c["total_messages"], c["username"])
            )
        elif eff_sort == "volume":
            rows_out.sort(
                key=lambda c: (-c["total_messages"], -(c["last_seen"] or 0), c["username"])
            )
        elif eff_sort == "dormant":
            rows_out.sort(
                key=lambda c: (
                    -int(c["dormant"]),
                    -(
                        c["days_since_last_contact"]
                        if c["days_since_last_contact"] is not None
                        else -1
                    ),
                    -c["total_messages"],
                    c["username"],
                )
            )
        elif eff_sort == "shared_groups":
            rows_out.sort(
                key=lambda c: (
                    -c["shared_group_count"],
                    -c["total_messages"],
                    -(c["last_seen"] or 0),
                    c["username"],
                )
            )

        dormant_count = sum(1 for c in rows_out if c["dormant"])
        active_30d_count = sum(
            1 for c in rows_out if (c["inbound_30d"] + c["outbound_30d"]) > 0
        )
        returned = rows_out[:eff_limit]

        return {
            "schema": "wechat.core.v1",
            "mode": "portfolio",
            "total": len(rows_out),
            "returned": len(returned),
            "limit": eff_limit,
            "filters": {
                "tag": tag,
                "dormant_days": eff_dormant_days,
                "min_messages": eff_min_messages,
                "sort_by": eff_sort,
                "redact": bool(redact),
            },
            "summary": {
                "total_contacts": len(rows_out),
                "dormant_count": dormant_count,
                "active_30d_count": active_30d_count,
                "shared_groups_total": len(referenced_rooms),
            },
            "contacts": returned,
            "freshness": eff_now,
        }


def format_relationships_text(payload: Mapping[str, Any]) -> str:
    """Format relationship analytics output for readable CLI display."""
    mode = payload.get("mode", "portfolio")
    if mode == "between":
        if payload.get("excluded"):
            return "Relationship query blocked by privacy policy."
        if not payload.get("found"):
            missing = ", ".join(payload.get("unresolved") or [])
            return f"Could not resolve contact(s): {missing or 'unknown'}"
        contacts = payload.get("contacts") or []
        names = " <-> ".join(
            f"{c.get('display_name') or c.get('username')} ({c.get('username')})"
            for c in contacts
        )
        art = payload.get("shared_artifacts") or {}
        lines = [
            f"Relationship Bridge: {names}",
            f"Mutual Groups: {payload.get('mutual_group_count', 0)} | "
            f"Co-activity Windows: {payload.get('co_activity_count', 0)} | "
            f"Co-mentions: {payload.get('co_mention_count', 0)}",
            f"Shared Artifacts: links={art.get('links', {}).get('count', 0)}, "
            f"files={art.get('files', {}).get('count', 0)}, "
            f"transfers={art.get('transfers', {}).get('count', 0)}",
        ]
        for grp in payload.get("mutual_groups") or []:
            lines.append(
                f"  - {grp.get('display_name')} ({grp.get('username')}): "
                f"A={grp.get('contact_a_messages', 0)}, B={grp.get('contact_b_messages', 0)}, "
                f"co_activity={grp.get('co_activity_count', 0)}, "
                f"co_mentions={grp.get('co_mention_count', 0)}"
            )
        return "\n".join(lines)

    contacts = payload.get("contacts") or []
    summary = payload.get("summary") or {}
    lines = [
        f"Personal CRM Contacts ({payload.get('returned', len(contacts))}/{payload.get('total', len(contacts))}) "
        f"| dormant={summary.get('dormant_count', 0)} | active_30d={summary.get('active_30d_count', 0)}"
    ]
    if not contacts:
        lines.append("No matching contacts.")
        return "\n".join(lines)

    for c in contacts:
        tags = f" [{', '.join(c['tags'])}]" if c.get("tags") else ""
        days_s = (
            f"{c['days_since_last_contact']}d"
            if c.get("days_since_last_contact") is not None
            else "-"
        )
        status = "DORMANT" if c.get("dormant") else "active"
        art = c.get("artifacts") or {}
        lines.append(
            f"- {c.get('display_name')} ({c.get('username')}){tags} | "
            f"last={_fmt_epoch(c.get('last_seen'))} ({days_s}, {status}) | "
            f"30d={c.get('inbound_30d', 0)}in/{c.get('outbound_30d', 0)}out | "
            f"recip={c.get('reciprocity_ratio', 0.0):.2f} | "
            f"groups={c.get('shared_group_count', 0)} | "
            f"artifacts=L{art.get('links', {}).get('count', 0)}/F{art.get('files', {}).get('count', 0)}/T{art.get('transfers', {}).get('count', 0)}"
        )
    return "\n".join(lines)

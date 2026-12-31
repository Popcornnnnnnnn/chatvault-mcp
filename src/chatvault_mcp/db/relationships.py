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
from chatvault_mcp.db.shards import consistent_read, md5_table
from chatvault_mcp.mini_program import MINI_PROGRAM_APP_TYPES
from chatvault_mcp.privacy import PrivacyPolicy, redact_text
from chatvault_mcp.privacy_scope import (
    PrivacyMetadataError,
    SessionMetaIndex,
    filter_session,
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
        "weibo",
        "mphelper",
        "officialaccounts",
        "brandservice",
        "brandsessionholder",
        "service_notification",
        "qbrowser",
        "qqsafe",
        "feedsapp",
        "masssendapp",
        "voiceinputapp",
        "linkedinplugin",
        "shakeapp",
        "lbsapp",
        "readerapp",
        "blogapp",
        "facebookapp",
        "meishiapp",
        "voipapp",
        "voicevoipapp",
        "qqsync",
        "exmail_tool",
        "holder",
        "weixinguanhaozhushou",
    }
)
_NON_PERSON_PREFIXES = ("gh_",)
_NON_PERSON_SUFFIXES = ("@openim", "@app", "@stranger", "@t.qq.com")
_DEFAULT_DORMANT_DAYS = 30
_MAX_SHARED_GROUPS_PER_CONTACT = 10
_MAX_OVERLAP_WINDOWS = 20
_CO_ACTIVITY_BUCKET_SECONDS = 3600
_LOCK_BATCH_SIZE = 16
_SQL_BASE_TYPE = "(local_type & 4294967295)"
_SQL_SUB_TYPE = "((local_type >> 32) & 4294967295)"
_APPMSG_LINK_SUBTYPES = (4, 5, *(int(t) for t in sorted(MINI_PROGRAM_APP_TYPES)))
_APPMSG_LINK_SUBTYPES_SQL = ", ".join(str(t) for t in _APPMSG_LINK_SUBTYPES)
_SQL_TEXT_LINK = (
    "(local_type & 4294967295) = 1 "
    "AND typeof(message_content) = 'text' "
    "AND instr(message_content, '://') > 0 "
    "AND (message_content LIKE '%http://%' OR message_content LIKE '%https://%')"
)
_SQL_PACKED_LATEST = (
    "printf('%012d:%020d', MAX(0, COALESCE(create_time, 0)), MAX(0, COALESCE(server_id, 0)))"
)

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
    low = username.lower()
    return (
        low in _SYSTEM_USERNAMES
        or low.startswith(_NON_PERSON_PREFIXES)
        or low.endswith(_NON_PERSON_SUFFIXES)
    )


def _parse_packed_latest(val: Any) -> Tuple[int, int]:
    if not val or not isinstance(val, str) or ":" not in val:
        return 0, 0
    ct_s, sid_s = val.split(":", 1)
    return _safe_int(ct_s, 0), _safe_int(sid_s, 0)


def _merged_privacy_tags(
    meta_index: SessionMetaIndex,
    entity_id: str,
    local_tags: Optional[Sequence[str]],
) -> Optional[List[str]]:
    """Combine local contact.db tags with SessionMetaIndex tags without clobbering either."""
    entry = meta_index.meta_map.get(entity_id)
    idx_tags = entry.get("tags") if isinstance(entry, Mapping) else None
    if not idx_tags and not local_tags:
        return None
    merged: List[str] = []
    for src in (idx_tags, local_tags):
        if not src:
            continue
        for tag in src:
            cleaned = str(tag or "").strip()
            if cleaned and cleaned not in merged:
                merged.append(cleaned)
    return merged or None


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
    if sub_type in _APPMSG_LINK_SUBTYPES:
        return "links"
    if sub_type in (2000, 2001):
        return "transfers"
    if sub_type != 0:
        return None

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
    if app_type in (4, 5) or str(app_type) in MINI_PROGRAM_APP_TYPES:
        return "links"
    if app_type in (2000, 2001) or "<wcpayinfo" in low:
        return "transfers"

    if app_type == 0:
        if "<appattach" in low:
            return "files"
        if "<weappinfo" in low:
            return "links"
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
            f"WHEN COALESCE(status, 0) != 2 THEN 1 ELSE 0 END = 1"
        )
    if c_ids:
        c_list = ",".join(str(i) for i in c_ids)
        return (
            f"CASE WHEN real_sender_id IN ({c_list}) THEN 1 "
            f"WHEN real_sender_id IS NOT NULL AND real_sender_id != 0 THEN 0 "
            f"WHEN COALESCE(status, 0) != 2 THEN 1 ELSE 0 END = 1"
        )
    if s_ids:
        s_list = ",".join(str(i) for i in s_ids)
        return (
            f"CASE WHEN real_sender_id IN ({s_list}) THEN 0 "
            f"WHEN real_sender_id IS NOT NULL AND real_sender_id != 0 THEN 1 "
            f"WHEN COALESCE(status, 0) != 2 THEN 1 ELSE 0 END = 1"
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
        if isinstance(contact_db, Path) and (contact_db.is_symlink() or contact_db.parent.is_symlink()):
            if self._has_active_policy():
                raise PrivacyMetadataError("Refusing symlink contact.db during privacy evaluation")
            return contacts, rooms, room_members
        if isinstance(contact_db, Path) and contact_db.is_file():
            try:
                with contextlib.closing(
                    sqlite3.connect(
                        f"{contact_db.resolve().as_uri()}?mode=ro",
                        uri=True,
                        timeout=15.0,
                    )
                ) as db:
                    db.execute("PRAGMA busy_timeout = 15000;")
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
                            for lid_raw, lname_raw in db.execute(
                                f"SELECT {lid_col}, {lname_col} FROM contact_label;"
                            ).fetchall():
                                lid = str(lid_raw or "").strip()
                                lname = str(lname_raw or "").strip()
                                if lid and lname:
                                    label_map[lid] = lname

                    contact_id_to_uname: Dict[int, str] = {}
                    name2id_to_uname: Dict[int, str] = {}

                    if "contact" in tables:
                        cols = {r[1] for r in db.execute("PRAGMA table_info(contact);").fetchall()}
                        has_id = "id" in cols
                        has_tags = "tags" in cols
                        has_label_ids = "label_id_list" in cols
                        has_is_friend = "is_friend" in cols
                        has_local_type = "local_type" in cols
                        has_flag = "flag" in cols
                        has_verify_flag = "verify_flag" in cols
                        select_parts = [
                            "id" if has_id else "rowid",
                            "username",
                            "COALESCE(alias, '')" if "alias" in cols else "''",
                            "COALESCE(remark, '')" if "remark" in cols else "''",
                            "COALESCE(nick_name, '')" if "nick_name" in cols else "''",
                            "COALESCE(tags, '')" if has_tags else "''",
                            "COALESCE(label_id_list, '')" if has_label_ids else "''",
                            "is_friend" if has_is_friend else "NULL",
                            "local_type" if has_local_type else "NULL",
                            "flag" if has_flag else "NULL",
                            "COALESCE(verify_flag, 0)" if has_verify_flag else "0",
                        ]
                        for (
                            raw_id,
                            raw_uname,
                            raw_alias,
                            raw_remark,
                            raw_nick,
                            raw_tags_val,
                            raw_lids_val,
                            raw_is_friend,
                            raw_local_type,
                            raw_flag,
                            raw_verify_flag,
                        ) in db.execute(
                            f"SELECT {', '.join(select_parts)} FROM contact;"
                        ).fetchall():
                            uname = str(raw_uname or "").strip()
                            if not uname:
                                continue
                            cid = _safe_int(raw_id, 0)
                            if cid > 0:
                                contact_id_to_uname[cid] = uname
                            tags: List[str] = []
                            raw_tags = str(raw_tags_val or "").strip()
                            if raw_tags:
                                for part in raw_tags.split(","):
                                    cleaned = part.strip()
                                    if cleaned and cleaned not in tags:
                                        tags.append(cleaned)
                            raw_lids = str(raw_lids_val or "").strip()
                            if raw_lids and label_map:
                                for part in raw_lids.split(","):
                                    lname = label_map.get(part.strip())
                                    if lname and lname not in tags:
                                        tags.append(lname)
                            remark = str(raw_remark or "").strip()
                            nick = str(raw_nick or "").strip()
                            alias = str(raw_alias or "").strip()
                            disp = remark or nick or alias or uname
                            if has_is_friend:
                                is_explicit_friend = _safe_int(raw_is_friend, 0) == 1
                            elif has_local_type:
                                is_explicit_friend = _safe_int(raw_local_type, 0) == 1
                            elif has_flag:
                                is_explicit_friend = (_safe_int(raw_flag, 0) & 1) == 1
                            else:
                                is_explicit_friend = bool(remark or tags)
                            is_official = (
                                has_verify_flag and (_safe_int(raw_verify_flag, 0) & 8) != 0
                            )
                            contacts[uname] = {
                                "username": uname,
                                "display_name": disp,
                                "remark": remark,
                                "nick_name": nick,
                                "alias": alias,
                                "tags": tags,
                                "is_group": _is_group_id(uname),
                                "is_explicit_friend": is_explicit_friend,
                                "is_official": is_official,
                            }

                    if "name2id" in tables:
                        n2i_cols = {
                            r[1] for r in db.execute("PRAGMA table_info(name2id);").fetchall()
                        }
                        if "username" in n2i_cols:
                            for rid_raw, uname_raw in db.execute(
                                "SELECT rowid, username FROM name2id;"
                            ).fetchall():
                                rid = _safe_int(rid_raw, 0)
                                uname = str(uname_raw or "").strip()
                                if rid > 0 and uname:
                                    name2id_to_uname[rid] = uname

                    if {"chat_room", "chatroom_member"}.issubset(tables):
                        room_id_to_uname: Dict[int, str] = {}
                        for rid_raw, runame_raw in db.execute(
                            "SELECT id, username FROM chat_room;"
                        ).fetchall():
                            rid = _safe_int(rid_raw, 0)
                            runame = str(runame_raw or "").strip()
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

                        for rid_raw, mid_raw in db.execute(
                            "SELECT room_id, member_id FROM chatroom_member;"
                        ).fetchall():
                            rid = _safe_int(rid_raw, 0)
                            mid = _safe_int(mid_raw, 0)
                            runame = room_id_to_uname.get(rid)
                            if not runame or mid <= 0:
                                continue
                            muname = name2id_to_uname.get(mid) or contact_id_to_uname.get(mid)
                            if muname:
                                room_members[runame].add(muname)
            except sqlite3.Error as exc:
                if self._has_active_policy():
                    raise PrivacyMetadataError(
                        f"Failed to read contact.db for privacy evaluation: {type(exc).__name__}"
                    ) from exc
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

    def _snapshot_shard_inventory(
        self,
    ) -> Tuple[
        bool,
        Set[str],
        Dict[str, Dict[str, List[int]]],
        Dict[str, Dict[int, str]],
    ]:
        """Briefly acquire shards.pinned() to snapshot available Msg_ tables, then read Name2Id."""
        shards = getattr(self.reader, "shards", None)
        if shards is None:
            return False, set(), {}, {}

        with shards.pinned():
            discovered = shards.discover_shards()
            if not discovered:
                return False, set(), {}, {}
            shards.get_connection()
            # Push notifications are not personal interactions, even when the
            # service has a contact entry without the usual official-account flag.
            dm_table_names = {
                table for table, schemas in shards._table_shards.items()
                if any(not shards._shard_labels[s].startswith("biz_") for s in schemas)
            }
            if shards._overflow_shards:
                dm_table_names.update(
                    table for table, entries in shards.get_overflow_tables().items()
                    if any(not label.startswith("biz_") for label, _ in entries)
                )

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

        return True, dm_table_names, user_to_ids, id_to_user

    def _current_shard_maps(
        self,
    ) -> Tuple[
        Optional[sqlite3.Connection],
        Mapping[str, Sequence[str]],
        Mapping[str, str],
        Mapping[str, Sequence[Tuple[str, sqlite3.Connection]]],
    ]:
        """Fetch live shard connection & table maps. Caller MUST hold ``self.reader.shards.pinned()``."""
        shards = getattr(self.reader, "shards", None)
        if shards is None:
            return None, {}, {}, {}
        try:
            conn = shards.get_connection()
        except FileNotFoundError:
            return None, {}, {}, {}
        overflow = shards.get_overflow_tables() if shards._overflow_shards else {}
        return conn, shards._table_shards, shards._shard_labels, overflow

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
        return [src for src in sources if not src[2].startswith("biz_")]

    @staticmethod
    def _empty_dm_stats() -> Dict[str, Any]:
        return {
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

    def _aggregate_dm_table(
        self,
        contact_username: str,
        sources: Sequence[Tuple[sqlite3.Connection, Optional[str], str]],
        user_to_ids: Mapping[str, Mapping[str, List[int]]],
        *,
        cutoff_30d: int,
        cutoff_90d: int,
    ) -> Dict[str, Any]:
        """Compute DM cadence and artifact rollups across all shards with single-pass SQL."""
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
            file_cond = f"{_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} = 6"
            transfer_cond = f"{_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} IN (2000, 2001)"
            link_cond = (
                f"({_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} IN ({_APPMSG_LINK_SUBTYPES_SQL})) "
                f"OR ({_SQL_TEXT_LINK})"
            )
            unknown_appmsg_cond = f"{_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} = 0"
            try:
                row = db_conn.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_messages,
                        MIN(create_time) AS first_seen,
                        MAX(create_time) AS last_seen,
                        SUM(CASE WHEN ({in_expr}) THEN 1 ELSE 0 END) AS total_inbound,
                        MAX(CASE WHEN ({in_expr}) THEN create_time END) AS last_inbound_at,
                        MAX(CASE WHEN NOT ({in_expr}) THEN create_time END) AS last_outbound_at,
                        SUM(CASE WHEN create_time >= ? THEN 1 ELSE 0 END) AS total_30d,
                        SUM(CASE WHEN create_time >= ? AND ({in_expr}) THEN 1 ELSE 0 END) AS inbound_30d,
                        SUM(CASE WHEN create_time >= ? THEN 1 ELSE 0 END) AS total_90d,
                        SUM(CASE WHEN create_time >= ? AND ({in_expr}) THEN 1 ELSE 0 END) AS inbound_90d,
                        SUM(CASE WHEN {file_cond} THEN 1 ELSE 0 END) AS file_count,
                        MAX(CASE WHEN {file_cond} THEN {_SQL_PACKED_LATEST} END) AS file_latest,
                        SUM(CASE WHEN {transfer_cond} THEN 1 ELSE 0 END) AS transfer_count,
                        MAX(CASE WHEN {transfer_cond} THEN {_SQL_PACKED_LATEST} END) AS transfer_latest,
                        SUM(CASE WHEN {link_cond} THEN 1 ELSE 0 END) AS link_count,
                        MAX(CASE WHEN {link_cond} THEN {_SQL_PACKED_LATEST} END) AS link_latest,
                        SUM(CASE WHEN {unknown_appmsg_cond} THEN 1 ELSE 0 END) AS unknown_appmsg_count
                    FROM {tbl_ref}
                    WHERE COALESCE({_SQL_BASE_TYPE}, 1) NOT IN (10000, 10002);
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

            in_cnt = _safe_int(row[3], 0)
            total_inbound += in_cnt
            total_outbound += cnt - in_cnt
            li = _safe_int(row[4], 0) or None
            lo = _safe_int(row[5], 0) or None
            if li is not None and (last_inbound_at is None or li > last_inbound_at):
                last_inbound_at = li
            if lo is not None and (last_outbound_at is None or lo > last_outbound_at):
                last_outbound_at = lo

            cnt_30 = _safe_int(row[6], 0)
            in_30 = _safe_int(row[7], 0)
            inbound_30d += in_30
            outbound_30d += cnt_30 - in_30

            cnt_90 = _safe_int(row[8], 0)
            in_90 = _safe_int(row[9], 0)
            inbound_90d += in_90
            outbound_90d += cnt_90 - in_90

            file_count = _safe_int(row[10], 0)
            if file_count > 0:
                ct, sid = _parse_packed_latest(row[11])
                _record_artifact(
                    artifacts, "files", server_id=sid, create_time=ct, count_delta=file_count
                )

            transfer_count = _safe_int(row[12], 0)
            if transfer_count > 0:
                ct, sid = _parse_packed_latest(row[13])
                _record_artifact(
                    artifacts,
                    "transfers",
                    server_id=sid,
                    create_time=ct,
                    count_delta=transfer_count,
                )

            link_count = _safe_int(row[14], 0)
            if link_count > 0:
                ct, sid = _parse_packed_latest(row[15])
                _record_artifact(
                    artifacts, "links", server_id=sid, create_time=ct, count_delta=link_count
                )

            unknown_appmsg_count = _safe_int(row[16], 0)
            if unknown_appmsg_count > 0:
                try:
                    app_rows = db_conn.execute(
                        f"""
                        SELECT server_id, create_time, local_type,
                               message_content, compress_content, WCDB_CT_message_content
                        FROM {tbl_ref}
                        WHERE {_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} = 0;
                        """
                    ).fetchall()
                    for arow in app_rows:
                        kind = _classify_appmsg_artifact(0, arow[3], arow[5], arow[4])
                        if kind is not None:
                            _record_artifact(
                                artifacts,
                                kind,
                                server_id=_safe_int(arow[0], 0),
                                create_time=_safe_int(arow[1], 0),
                            )
                except sqlite3.Error as exc:
                    logger.debug("DM unknown-appmsg scan error on %s: %s", tbl_ref, exc)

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
        if has_policy:
            session_ts = {}
            for uname, raw in meta_index.sessions.items():
                session = filter_session(policy, raw, meta_index)
                if session is not None and "last_timestamp" in session:
                    session_ts[uname] = _safe_int(session["last_timestamp"], 0)
                elif uname in raw_rooms:
                    raw_rooms[uname].pop("last_timestamp", None)
        else:
            session_ts = self._load_session_timestamps()

        # Enrich rooms from session.db in case a chatroom exists in SessionTable
        for uname, ts in session_ts.items():
            if _is_group_id(uname):
                if uname in raw_rooms:
                    raw_rooms[uname]["last_timestamp"] = max(raw_rooms[uname]["last_timestamp"], ts)
            elif not _is_system_account(uname) and uname not in raw_contacts:
                disp = self.reader.sender.resolve_display_name(uname)
                raw_contacts[uname] = {
                    "username": uname,
                    "display_name": disp or uname,
                    "remark": "",
                    "nick_name": "",
                    "alias": "",
                    "tags": [],
                    "is_group": False,
                    "is_explicit_friend": False,
                    "is_official": False,
                }

        # 1. Filter contacts strictly BEFORE computing any group membership or counts
        visible_contacts: Dict[str, Dict[str, Any]] = {}
        for uname, info in raw_contacts.items():
            if _is_group_id(uname) or _is_system_account(uname) or info.get("is_official"):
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
                    extra_tags=_merged_privacy_tags(meta_index, uname, info.get("tags")),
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
                    extra_tags=_merged_privacy_tags(meta_index, runame, rinfo.get("tags")),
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
                        extra_tags=_merged_privacy_tags(meta_index, m, mc.get("tags")),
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
        for rlist in contact_to_rooms.values():
            if len(rlist) > 1:
                rlist.sort(key=lambda rg: (-visible_rooms[rg].get("last_timestamp", 0), rg))

        return (
            meta_index,
            raw_contacts,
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
        raw_contacts: Mapping[str, Mapping[str, Any]],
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
            key=lambda rg: (-visible_rooms[rg].get("last_timestamp", 0), rg),
        )

        total_co_activity = 0
        total_co_mentions = 0
        all_windows: List[Dict[str, Any]] = []
        total_artifacts = _new_artifacts_rollup()
        mutual_groups_out: List[Dict[str, Any]] = []

        has_shards, dm_table_names, user_to_ids, id_to_user = self._snapshot_shard_inventory()
        shards_obj = getattr(self.reader, "shards", None)
        pinned = shards_obj.pinned if shards_obj is not None else contextlib.nullcontext

        for runame in mutual_room_ids:
            rinfo = visible_rooms[runame]
            g_display = (
                _redact_string(rinfo["display_name"]) if redact else rinfo["display_name"]
            )
            tname = md5_table(runame)
            safe_tname = tname.replace('"', '""')

            a_msgs = 0
            b_msgs = 0
            g_co_mentions = 0
            # bucket_idx -> [min_ts, max_ts, ca, cb]
            buckets: Dict[int, List[int]] = {}
            g_artifacts = _new_artifacts_rollup()

            if has_shards and tname in dm_table_names:
                with pinned():
                    conn, table_shards, shard_labels, overflow_tables = self._current_shard_maps()
                    sources = self._table_sources(
                        tname, conn, table_shards, shard_labels, overflow_tables
                    )
                    file_cond = f"{_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} = 6"
                    transfer_cond = f"{_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} IN (2000, 2001)"
                    link_cond = (
                        f"({_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} IN ({_APPMSG_LINK_SUBTYPES_SQL})) "
                        f"OR ({_SQL_TEXT_LINK})"
                    )
                    unknown_appmsg_cond = f"{_SQL_BASE_TYPE} = 49 AND {_SQL_SUB_TYPE} = 0"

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
                                      AND COALESCE({_SQL_BASE_TYPE}, 1) NOT IN (10000, 10002)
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
                                a_sum = db_conn.execute(
                                    f"""
                                    SELECT
                                        SUM(CASE WHEN {file_cond} THEN 1 ELSE 0 END),
                                        MAX(CASE WHEN {file_cond} THEN {_SQL_PACKED_LATEST} END),
                                        SUM(CASE WHEN {transfer_cond} THEN 1 ELSE 0 END),
                                        MAX(CASE WHEN {transfer_cond} THEN {_SQL_PACKED_LATEST} END),
                                        SUM(CASE WHEN {link_cond} THEN 1 ELSE 0 END),
                                        MAX(CASE WHEN {link_cond} THEN {_SQL_PACKED_LATEST} END),
                                        SUM(CASE WHEN {unknown_appmsg_cond} THEN 1 ELSE 0 END)
                                    FROM {tbl_ref}
                                    WHERE real_sender_id IN ({ab_list})
                                      AND ({_SQL_BASE_TYPE} = 49 OR ({_SQL_TEXT_LINK}));
                                    """
                                ).fetchone()
                                if a_sum:
                                    fc = _safe_int(a_sum[0], 0)
                                    if fc > 0:
                                        ct, sid = _parse_packed_latest(a_sum[1])
                                        _record_artifact(
                                            g_artifacts,
                                            "files",
                                            server_id=sid,
                                            create_time=ct,
                                            count_delta=fc,
                                        )
                                    tc = _safe_int(a_sum[2], 0)
                                    if tc > 0:
                                        ct, sid = _parse_packed_latest(a_sum[3])
                                        _record_artifact(
                                            g_artifacts,
                                            "transfers",
                                            server_id=sid,
                                            create_time=ct,
                                            count_delta=tc,
                                        )
                                    lc = _safe_int(a_sum[4], 0)
                                    if lc > 0:
                                        ct, sid = _parse_packed_latest(a_sum[5])
                                        _record_artifact(
                                            g_artifacts,
                                            "links",
                                            server_id=sid,
                                            create_time=ct,
                                            count_delta=lc,
                                        )
                                    if _safe_int(a_sum[6], 0) > 0:
                                        app_rows = db_conn.execute(
                                            f"""
                                            SELECT server_id, create_time, local_type,
                                                   message_content, compress_content,
                                                   WCDB_CT_message_content
                                            FROM {tbl_ref}
                                            WHERE real_sender_id IN ({ab_list})
                                              AND {unknown_appmsg_cond};
                                            """
                                        ).fetchall()
                                        for arow in app_rows:
                                            kind = _classify_appmsg_artifact(
                                                0, arow[3], arow[5], arow[4]
                                            )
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
                            "(typeof(source) = 'text' AND instr(source, 'atuserlist') > 0)",
                            "(typeof(message_content) = 'text' AND instr(message_content, '@') > 0)",
                        ]
                        try:
                            m_rows = db_conn.execute(
                                f"""
                                SELECT real_sender_id, source, message_content,
                                       compress_content, WCDB_CT_message_content
                                FROM {tbl_ref}
                                WHERE COALESCE({_SQL_BASE_TYPE}, 1) NOT IN (10000, 10002)
                                  AND ({' OR '.join(mention_clauses)});
                                """
                            ).fetchall()
                            for mrow in m_rows:
                                sender_id = _safe_int(mrow[0], 0)
                                sender_wxid = shard_fwd.get(sender_id, "")
                                if has_policy and policy is not None and sender_wxid:
                                    sc = raw_contacts.get(sender_wxid, {})
                                    if is_session_excluded(
                                        policy,
                                        sender_wxid,
                                        meta_index,
                                        extra_display=sc.get("display_name", ""),
                                        extra_remark=sc.get("remark", ""),
                                        extra_nick=sc.get("nick_name", ""),
                                        extra_alias=sc.get("alias", ""),
                                        extra_tags=_merged_privacy_tags(
                                            meta_index, sender_wxid, sc.get("tags")
                                        ),
                                        is_group=False,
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
                    **({"last_timestamp": rinfo["last_timestamp"]} if "last_timestamp" in rinfo else {}),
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

    def _estimate_dm_last_seen(
        self,
        users: Sequence[str],
        has_shards: bool,
        dm_table_names: Set[str],
        session_ts: Mapping[str, int],
    ) -> Dict[str, int]:
        """Fast O(1)/O(log N) estimate of last_seen using session.db + MAX(create_time) fallback."""
        est: Dict[str, int] = {}
        need_sql: List[str] = []
        for u in users:
            s_ts = session_ts.get(u, 0)
            if s_ts > 0:
                est[u] = s_ts
            else:
                est[u] = 0
                if has_shards and md5_table(u) in dm_table_names:
                    need_sql.append(u)

        if not need_sql:
            return est

        shards_obj = getattr(self.reader, "shards", None)
        pinned = shards_obj.pinned if shards_obj is not None else contextlib.nullcontext
        for start in range(0, len(need_sql), _LOCK_BATCH_SIZE):
            chunk = need_sql[start : start + _LOCK_BATCH_SIZE]
            with pinned():
                conn, table_shards, shard_labels, overflow_tables = self._current_shard_maps()
                for u in chunk:
                    tname = md5_table(u)
                    safe_tname = tname.replace('"', '""')
                    max_ct = 0
                    for db_conn, schema, _label in self._table_sources(
                        tname, conn, table_shards, shard_labels, overflow_tables
                    ):
                        tbl_ref = f'{schema}."{safe_tname}"' if schema else f'"{safe_tname}"'
                        try:
                            row = db_conn.execute(
                                f"SELECT MAX(create_time) FROM {tbl_ref};"
                            ).fetchone()
                            if row and row[0]:
                                ct = _safe_int(row[0], 0)
                                if ct > max_ct:
                                    max_ct = ct
                        except sqlite3.Error:
                            continue
                    est[u] = max_ct
        return est

    def _estimate_dm_counts(
        self,
        users: Sequence[str],
        has_shards: bool,
        dm_table_names: Set[str],
    ) -> Dict[str, int]:
        """Fast B-tree COUNT(*) upper bound per contact across shards in short lock chunks."""
        counts: Dict[str, int] = {}
        need_sql: List[str] = []
        for u in users:
            counts[u] = 0
            if has_shards and md5_table(u) in dm_table_names:
                need_sql.append(u)

        if not need_sql:
            return counts

        shards_obj = getattr(self.reader, "shards", None)
        pinned = shards_obj.pinned if shards_obj is not None else contextlib.nullcontext
        for start in range(0, len(need_sql), _LOCK_BATCH_SIZE):
            chunk = need_sql[start : start + _LOCK_BATCH_SIZE]
            with pinned():
                conn, table_shards, shard_labels, overflow_tables = self._current_shard_maps()
                for u in chunk:
                    tname = md5_table(u)
                    safe_tname = tname.replace('"', '""')
                    total_c = 0
                    for db_conn, schema, _label in self._table_sources(
                        tname, conn, table_shards, shard_labels, overflow_tables
                    ):
                        tbl_ref = f'{schema}."{safe_tname}"' if schema else f'"{safe_tname}"'
                        try:
                            row = db_conn.execute(f"SELECT COUNT(*) FROM {tbl_ref};").fetchone()
                            if row and row[0]:
                                total_c += _safe_int(row[0], 0)
                        except sqlite3.Error:
                            continue
                    counts[u] = total_c
        return counts

    def _aggregate_users_chunked(
        self,
        users: Sequence[str],
        *,
        has_shards: bool,
        dm_table_names: Set[str],
        user_to_ids: Mapping[str, Mapping[str, List[int]]],
        cutoff_30d: int,
        cutoff_90d: int,
    ) -> Dict[str, Dict[str, Any]]:
        """Run full DM aggregation for `users`, releasing shards.pinned() between small batches."""
        dm_by_user: Dict[str, Dict[str, Any]] = {}
        need_sql: List[str] = []
        for u in users:
            if has_shards and md5_table(u) in dm_table_names:
                need_sql.append(u)
            else:
                dm_by_user[u] = self._empty_dm_stats()

        if not need_sql:
            return dm_by_user

        shards_obj = getattr(self.reader, "shards", None)
        pinned = shards_obj.pinned if shards_obj is not None else contextlib.nullcontext
        for start in range(0, len(need_sql), _LOCK_BATCH_SIZE):
            chunk = need_sql[start : start + _LOCK_BATCH_SIZE]
            with pinned():
                conn, table_shards, shard_labels, overflow_tables = self._current_shard_maps()
                for u in chunk:
                    tname = md5_table(u)
                    sources = self._table_sources(
                        tname, conn, table_shards, shard_labels, overflow_tables
                    )
                    if sources:
                        dm_by_user[u] = self._aggregate_dm_table(
                            u,
                            sources,
                            user_to_ids,
                            cutoff_30d=cutoff_30d,
                            cutoff_90d=cutoff_90d,
                        )
                    else:
                        dm_by_user[u] = self._empty_dm_stats()
        return dm_by_user

    def _build_portfolio_row(
        self,
        uname: str,
        info: Mapping[str, Any],
        dm: Mapping[str, Any],
        *,
        session_ts: Mapping[str, int],
        contact_to_rooms: Mapping[str, Sequence[str]],
        visible_rooms: Mapping[str, Mapping[str, Any]],
        eff_now: int,
        eff_min_messages: int,
        eff_dormant_days: Optional[int],
        dormant_threshold: int,
        redact: bool,
    ) -> Optional[Dict[str, Any]]:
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
            return None

        days_since: Optional[int] = None
        if last_seen is not None and last_seen > 0:
            days_since = max(0, (eff_now - last_seen) // 86400)

        has_prior_activity = (total_messages > 0) or (last_seen is not None and last_seen > 0)
        is_dormant = bool(
            has_prior_activity and days_since is not None and days_since >= dormant_threshold
        )

        if eff_dormant_days is not None and not is_dormant:
            return None

        contact_rooms = contact_to_rooms.get(uname, ())
        shared_groups_list: List[Dict[str, Any]] = []
        for runame in contact_rooms[:_MAX_SHARED_GROUPS_PER_CONTACT]:
            rinfo = visible_rooms[runame]
            r_disp = (
                _redact_string(rinfo["display_name"]) if redact else rinfo["display_name"]
            )
            shared_groups_list.append(
                {
                    "username": runame,
                    "display_name": r_disp,
                    "member_count": rinfo["member_count"],
                    **({"last_timestamp": rinfo["last_timestamp"]} if "last_timestamp" in rinfo else {}),
                }
            )

        display_name = str(info.get("display_name") or uname)
        tags_out = list(info.get("tags") or [])
        if redact:
            display_name = _redact_string(display_name)
            tags_out = [_redact_string(t) for t in tags_out]

        return {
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

    @consistent_read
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
            raw_contacts,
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
                raw_contacts=raw_contacts,
                visible_contacts=visible_contacts,
                visible_rooms=visible_rooms,
                contact_to_rooms=contact_to_rooms,
            )

        has_shards, dm_table_names, user_to_ids, _id_to_user = self._snapshot_shard_inventory()
        tag_norm = _norm(tag) if tag and str(tag).strip() else ""

        # Filter to portfolio-eligible contacts (DM table, DM session, or explicit friend)
        # and apply tag + exact session-based dormancy pruning BEFORE scanning message shards.
        candidate_users: List[str] = []
        for uname, info in visible_contacts.items():
            has_dm_table = has_shards and (md5_table(uname) in dm_table_names)
            has_dm_session = uname in session_ts
            if not (has_dm_table or has_dm_session or info.get("is_explicit_friend")):
                continue
            if tag_norm:
                user_tags_norm = {_norm(t) for t in info.get("tags", ())}
                if tag_norm not in user_tags_norm:
                    continue
            if eff_dormant_days is not None:
                sess_ts = session_ts.get(uname, 0)
                if sess_ts > 0 and max(0, (eff_now - sess_ts) // 86400) < dormant_threshold:
                    # last_seen = max(dm_last_seen, sess_ts) >= sess_ts, so cannot be dormant
                    continue
                if sess_ts <= 0 and not has_dm_table:
                    # 0-DM contact without session timestamp has no prior activity -> never dormant
                    continue
            candidate_users.append(uname)

        rows_out: List[Dict[str, Any]] = []
        referenced_rooms: Set[str] = set()
        tail_total = 0
        tail_dormant = 0
        tail_active_30d = 0

        shortlist_cap = max(eff_limit * 2, eff_limit + 50)
        can_shortlist_meta = (
            len(candidate_users) > shortlist_cap
            and eff_min_messages == 0
            and eff_sort in ("recency", "dormant", "shared_groups")
        )
        can_shortlist_volume = (
            len(candidate_users) > shortlist_cap
            and eff_min_messages == 0
            and eff_dormant_days is None
            and eff_sort == "volume"
        )

        if can_shortlist_meta or can_shortlist_volume:
            est_last_seen = self._estimate_dm_last_seen(
                candidate_users, has_shards, dm_table_names, session_ts
            )
            est_counts: Dict[str, int] = {}
            if can_shortlist_volume:
                est_counts = self._estimate_dm_counts(
                    candidate_users, has_shards, dm_table_names
                )
                ranked = sorted(
                    candidate_users,
                    key=lambda u: (-est_counts.get(u, 0), -est_last_seen.get(u, 0), u),
                )
                boundary_val = est_counts.get(ranked[shortlist_cap - 1], 0)
                k = shortlist_cap
                if boundary_val > 0:
                    max_k = min(len(ranked), shortlist_cap + 200)
                    while k < max_k and est_counts.get(ranked[k], 0) == boundary_val:
                        k += 1
            elif eff_sort == "recency":
                ranked = sorted(
                    candidate_users,
                    key=lambda u: (-est_last_seen.get(u, 0), u),
                )
                boundary_ts = est_last_seen.get(ranked[shortlist_cap - 1], 0)
                k = shortlist_cap
                if boundary_ts > 0:
                    max_k = min(len(ranked), shortlist_cap + 200)
                    while k < max_k and est_last_seen.get(ranked[k], 0) == boundary_ts:
                        k += 1
            elif eff_sort == "dormant":
                def _dormant_rank_key(u: str) -> Tuple[int, int, str]:
                    ts = est_last_seen.get(u, 0)
                    if ts > 0:
                        days = max(0, (eff_now - ts) // 86400)
                        is_d = days >= dormant_threshold
                    else:
                        days = -1
                        is_d = False
                    return (-int(is_d), -days, u)

                ranked = sorted(candidate_users, key=_dormant_rank_key)
                boundary_key = _dormant_rank_key(ranked[shortlist_cap - 1])[:2]
                k = shortlist_cap
                if boundary_key[0] == -1:
                    max_k = min(len(ranked), shortlist_cap + 200)
                    while k < max_k and _dormant_rank_key(ranked[k])[:2] == boundary_key:
                        k += 1
            else:  # shared_groups
                est_counts = self._estimate_dm_counts(
                    candidate_users, has_shards, dm_table_names
                )

                def _shared_groups_rank_key(u: str) -> Tuple[int, int, int, str]:
                    return (
                        -len(contact_to_rooms.get(u, ())),
                        -est_counts.get(u, 0),
                        -est_last_seen.get(u, 0),
                        u,
                    )

                ranked = sorted(candidate_users, key=_shared_groups_rank_key)
                boundary_sg = _shared_groups_rank_key(ranked[shortlist_cap - 1])[:2]
                k = shortlist_cap
                if boundary_sg[1] < 0:
                    max_k = min(len(ranked), shortlist_cap + 200)
                    while k < max_k and _shared_groups_rank_key(ranked[k])[:2] == boundary_sg:
                        k += 1

            scanned_until = 0
            target_k = k
            while scanned_until < len(ranked):
                batch_slice = ranked[scanned_until:target_k]
                dm_map = self._aggregate_users_chunked(
                    batch_slice,
                    has_shards=has_shards,
                    dm_table_names=dm_table_names,
                    user_to_ids=user_to_ids,
                    cutoff_30d=cutoff_30d,
                    cutoff_90d=cutoff_90d,
                )
                for uname in batch_slice:
                    row = self._build_portfolio_row(
                        uname,
                        visible_contacts[uname],
                        dm_map[uname],
                        session_ts=session_ts,
                        contact_to_rooms=contact_to_rooms,
                        visible_rooms=visible_rooms,
                        eff_now=eff_now,
                        eff_min_messages=eff_min_messages,
                        eff_dormant_days=eff_dormant_days,
                        dormant_threshold=dormant_threshold,
                        redact=bool(redact),
                    )
                    if row is not None:
                        referenced_rooms.update(contact_to_rooms.get(uname, ()))
                        rows_out.append(row)
                scanned_until = target_k
                if scanned_until >= len(ranked):
                    break
                if eff_dormant_days is not None and len(rows_out) < eff_limit:
                    target_k = min(len(ranked), scanned_until + max(eff_limit, _LOCK_BATCH_SIZE))
                    continue
                if eff_sort == "shared_groups" and len(rows_out) >= eff_limit:
                    rows_out.sort(
                        key=lambda c: (
                            -c["shared_group_count"],
                            -c["total_messages"],
                            -(c["last_seen"] or 0),
                            c["username"],
                        )
                    )
                    nth = rows_out[eff_limit - 1]
                    nxt = ranked[scanned_until]
                    nxt_bound = (
                        -len(contact_to_rooms.get(nxt, ())),
                        -est_counts.get(nxt, 0),
                        -est_last_seen.get(nxt, 0),
                        nxt,
                    )
                    nth_key = (
                        -nth["shared_group_count"],
                        -nth["total_messages"],
                        -(nth["last_seen"] or 0),
                        nth["username"],
                    )
                    if nxt_bound < nth_key:
                        target_k = min(
                            len(ranked), scanned_until + max(eff_limit, _LOCK_BATCH_SIZE)
                        )
                        continue
                elif can_shortlist_volume and len(rows_out) >= eff_limit:
                    rows_out.sort(
                        key=lambda c: (
                            -c["total_messages"],
                            -(c["last_seen"] or 0),
                            c["username"],
                        )
                    )
                    nth = rows_out[eff_limit - 1]
                    nxt = ranked[scanned_until]
                    nxt_bound = (-est_counts.get(nxt, 0), -est_last_seen.get(nxt, 0), nxt)
                    nth_key = (
                        -nth["total_messages"],
                        -(nth["last_seen"] or 0),
                        nth["username"],
                    )
                    if nxt_bound < nth_key:
                        target_k = min(
                            len(ranked), scanned_until + max(eff_limit, _LOCK_BATCH_SIZE)
                        )
                        continue
                break

            # Roll up summary counters for the un-scanned tail using session/MAX metadata
            for uname in ranked[scanned_until:]:
                ts = est_last_seen.get(uname, 0)
                days = max(0, (eff_now - ts) // 86400) if ts > 0 else None
                is_d = bool(ts > 0 and days is not None and days >= dormant_threshold)
                if eff_dormant_days is not None and not is_d:
                    continue
                tail_total += 1
                if is_d:
                    tail_dormant += 1
                if ts >= cutoff_30d:
                    tail_active_30d += 1
                referenced_rooms.update(contact_to_rooms.get(uname, ()))
        else:
            scan_users = candidate_users
            if eff_min_messages > 0 and len(candidate_users) > shortlist_cap:
                est_counts = self._estimate_dm_counts(
                    candidate_users, has_shards, dm_table_names
                )
                scan_users = [
                    u for u in candidate_users if est_counts.get(u, 0) >= eff_min_messages
                ]

            dm_map = self._aggregate_users_chunked(
                scan_users,
                has_shards=has_shards,
                dm_table_names=dm_table_names,
                user_to_ids=user_to_ids,
                cutoff_30d=cutoff_30d,
                cutoff_90d=cutoff_90d,
            )
            for uname in scan_users:
                row = self._build_portfolio_row(
                    uname,
                    visible_contacts[uname],
                    dm_map[uname],
                    session_ts=session_ts,
                    contact_to_rooms=contact_to_rooms,
                    visible_rooms=visible_rooms,
                    eff_now=eff_now,
                    eff_min_messages=eff_min_messages,
                    eff_dormant_days=eff_dormant_days,
                    dormant_threshold=dormant_threshold,
                    redact=bool(redact),
                )
                if row is not None:
                    referenced_rooms.update(contact_to_rooms.get(uname, ()))
                    rows_out.append(row)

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

        total_contacts = len(rows_out) + tail_total
        dormant_count = sum(1 for c in rows_out if c["dormant"]) + tail_dormant
        active_30d_count = (
            sum(1 for c in rows_out if (c["inbound_30d"] + c["outbound_30d"]) > 0)
            + tail_active_30d
        )
        returned = rows_out[:eff_limit]

        return {
            "schema": "wechat.core.v1",
            "mode": "portfolio",
            "total": total_contacts,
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
                "total_contacts": total_contacts,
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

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

"""Offline pre-meeting person dossier aggregator with deterministic open-loop cues."""
from __future__ import annotations

import contextlib
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from chatvault_mcp.db.decompress import clean_content
from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES, safe_xml_fromstring
from chatvault_mcp.db.favorites import sanitize_public_url
from chatvault_mcp.db.shards import consistent_read
from chatvault_mcp.privacy import ForwardPreview, PrivacyPolicy
from chatvault_mcp.privacy_scope import (
    SessionMetaIndex,
    filter_favorite,
    filter_moment_post,
    filter_session,
    is_session_excluded,
    recent_visible_messages,
)

logger = logging.getLogger("chatvault_mcp.db.dossier")

_QUESTION_RE = re.compile(
    r"([?？]|请问|能不能|可以吗|行吗|好吗|对吗|是不是|有没有|什么时候|啥时候|多久|多少|能否|是否)"
)
_COMMITMENT_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("will_send", re.compile(r"(我发你|发给你|明天发|回头发|一会儿发|稍后发|等下发)")),
    ("will_follow_up", re.compile(r"(我确认一下|我来跟进|我安排|同步你|帮你看|答应|跟进一下)")),
    ("schedule_cue", re.compile(r"(下周|周[一二三四五六日天]|明早|今晚|明天上午|明天下午)")),
    (
        "en_commitment",
        re.compile(
            r"(?i)\b(i'?ll send|i will send|will send|send over|follow up|let me check|get back to you|by friday|tomorrow)\b"
        ),
    ),
)

_MEDIA_LABEL_BY_TYPE = {
    3: "image",
    34: "voice",
    43: "video",
    49: "file_or_link",
}


def _coerce_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    if isinstance(val, bytes):
        val = val.decode("utf-8", errors="replace")
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _extract_media_title(content: Any, msg_type: int) -> str:
    raw = clean_content(content).strip()
    if not raw:
        return _MEDIA_LABEL_BY_TYPE.get(msg_type, f"type_{msg_type}")
    idx = raw.find("<")
    if idx >= 0:
        try:
            root = safe_xml_fromstring(raw[idx:], max_bytes=MAX_MESSAGE_XML_BYTES)
            title = (
                root.findtext(".//appmsg/title")
                or root.findtext(".//title")
                or root.findtext(".//datatitle")
                or ""
            ).strip()
            if title:
                return title[:160]
        except (ET.ParseError, expat.ExpatError, ValueError, RecursionError):
            pass
    return _MEDIA_LABEL_BY_TYPE.get(msg_type, raw[:120])


def _is_from_contact(msg: Dict[str, Any], contact_username: str, self_wxid: Optional[str] = None) -> bool:
    sender_wxid = str(msg.get("sender_wxid") or "").strip()
    if sender_wxid:
        if sender_wxid == contact_username:
            return True
        if self_wxid and sender_wxid == self_wxid:
            return False
        return False
    if msg.get("is_sender") is not None:
        return not bool(msg.get("is_sender"))
    return msg.get("status") != 2


def _extract_open_loops(
    chronological_messages: List[Dict[str, Any]],
    contact_username: str,
    contact_name: str,
    self_wxid: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Extract deterministic unanswered questions and commitment cues from 1:1 messages."""
    text_msgs = [
        m for m in chronological_messages
        if isinstance(m, dict)
        and _safe_int(m.get("type"), 0) == 1
        and _coerce_text(m.get("content")).strip()
    ]

    unanswered: List[Dict[str, Any]] = []
    commitments: List[Dict[str, Any]] = []
    seen_commitments: set[Tuple[int, str]] = set()

    for idx, msg in enumerate(text_msgs):
        text = _coerce_text(msg.get("content")).strip()
        ts = _safe_int(msg.get("create_time") if msg.get("create_time") is not None else msg.get("ts"), 0)
        from_contact = _is_from_contact(msg, contact_username, self_wxid=self_wxid)

        is_question = bool(_QUESTION_RE.search(text))
        if is_question:
            has_reply = any(
                _is_from_contact(later, contact_username, self_wxid=self_wxid) != from_contact
                for later in text_msgs[idx + 1 :]
            )
            if not has_reply:
                unanswered.append(
                    {
                        "create_time": ts,
                        "direction": "incoming" if from_contact else "outgoing",
                        "speaker": contact_name if from_contact else "self",
                        "text": text[:300],
                    }
                )

        for cue_name, pat in _COMMITMENT_PATTERNS:
            if cue_name == "schedule_cue" and is_question:
                continue
            if pat.search(text):
                key = (ts, text[:120])
                if key not in seen_commitments:
                    seen_commitments.add(key)
                    commitments.append(
                        {
                            "create_time": ts,
                            "who": "contact" if from_contact else "self",
                            "speaker": contact_name if from_contact else "self",
                            "matched_cue": cue_name,
                            "text": text[:300],
                        }
                    )
                break

    unanswered.sort(key=lambda item: item["create_time"], reverse=True)
    commitments.sort(key=lambda item: item["create_time"], reverse=True)
    return {
        "unanswered_questions": unanswered[:20],
        "commitments": commitments[:20],
    }


class DossierBuilder:
    """Offline pre-meeting person dossier across DMs, groups, Moments, files, recalls, and favorites."""

    def __init__(
        self,
        reader: Any,
        *,
        moments_reader: Optional[Any] = None,
        recall_archive: Optional[Any] = None,
        favorites_reader: Optional[Any] = None,
        self_wxid: Optional[str] = None,
        privacy_policy: Optional[PrivacyPolicy] = None,
    ) -> None:
        self.reader = reader
        self.moments_reader = moments_reader
        self.recall_archive = recall_archive
        self.favorites_reader = favorites_reader
        self.self_wxid = self_wxid
        self.privacy_policy = privacy_policy or PrivacyPolicy()

    def resolve_contact(
        self, query: str, limit: int = 10, *, meta: Optional[SessionMetaIndex] = None,
    ) -> Dict[str, Any]:
        """Resolve a contact query (username, remark, nick_name, or alias) into ranked candidates."""
        limit = max(1, min(_safe_int(limit, 10), 200))
        needle = _coerce_text(query).strip()
        if not needle:
            return {"query": query, "found": False, "primary": None, "candidates": []}

        meta = meta or SessionMetaIndex.build(self.reader, policy=self.privacy_policy)
        needle_low = needle.lower()
        candidates_by_user: Dict[str, Dict[str, Any]] = {}

        def _score_candidate(item: Dict[str, Any]) -> Tuple[int, int, str]:
            uname = str(item.get("username") or "").lower()
            alias = str(item.get("alias") or "").lower()
            remark = str(item.get("remark") or "").lower()
            nick = str(item.get("nick_name") or "").lower()
            disp = str(item.get("display_name") or "").lower()
            is_room = "@chatroom" in uname
            room_penalty = 0 if ("@chatroom" in needle_low or not is_room) else 1

            if uname == needle_low or alias == needle_low:
                rank = 0
            elif remark == needle_low or nick == needle_low or disp == needle_low:
                rank = 1
            elif any(f.startswith(needle_low) for f in (remark, nick, disp, alias, uname) if f):
                rank = 2
            else:
                rank = 3
            return (room_penalty, rank, disp or uname)

        list_contacts = getattr(self.reader, "list_contacts", None)
        if callable(list_contacts):
            try:
                for row in list_contacts(query=needle, limit=50):
                    if not isinstance(row, dict):
                        continue
                    uname = _coerce_text(row.get("username")).strip()
                    if not uname:
                        continue
                    disp = (
                        _coerce_text(row.get("display_name"))
                        or _coerce_text(row.get("remark"))
                        or _coerce_text(row.get("nick_name"))
                        or _coerce_text(row.get("alias"))
                        or uname
                    )
                    candidates_by_user[uname] = {
                        "username": uname,
                        "display_name": disp,
                        "remark": _coerce_text(row.get("remark")),
                        "nick_name": _coerce_text(row.get("nick_name")),
                        "alias": _coerce_text(row.get("alias")),
                    }
            except Exception as exc:
                logger.debug("list_contacts error during dossier resolve: %s", exc)

        list_chats = getattr(self.reader, "list_chats", None)
        if callable(list_chats):
            try:
                for chat in list_chats(limit=500):
                    if not isinstance(chat, dict):
                        continue
                    uname = _coerce_text(chat.get("username")).strip()
                    disp = (_coerce_text(chat.get("display_name")) or uname).strip()
                    if not uname:
                        continue
                    if needle_low in uname.lower() or needle_low in disp.lower():
                        existing = candidates_by_user.setdefault(
                            uname,
                            {
                                "username": uname,
                                "display_name": disp,
                                "remark": "",
                                "nick_name": "",
                                "alias": "",
                            },
                        )
                        row = filter_session(self.privacy_policy, chat, meta)
                        if row is not None and ("last_timestamp" in row or self.privacy_policy.is_empty):
                            existing["last_timestamp"] = row.get("last_timestamp") or 0
                            existing["last_summary"] = row.get("summary") or ""
            except Exception as exc:
                logger.debug("list_chats error during dossier resolve: %s", exc)

        ranked = [
            cand
            for cand in sorted(candidates_by_user.values(), key=_score_candidate)
            if filter_session(self.privacy_policy, cand, meta) is not None
        ][:limit]
        return {
            "query": query,
            "found": bool(ranked),
            "primary": ranked[0] if ranked else None,
            "candidates": ranked,
        }

    def _collect_shared_groups(
        self,
        contact_username: str,
        since_ts: Optional[int],
        *,
        index: SessionMetaIndex,
    ) -> List[Dict[str, Any]]:
        contact_db = getattr(self.reader, "contact_db", None)
        if (
            contact_db is None
            or not isinstance(contact_db, Path)
            or contact_db.is_symlink()
            or contact_db.parent.is_symlink()
            or not contact_db.is_file()
        ):
            return []

        chat_meta: Dict[str, Dict[str, Any]] = {}
        list_chats = getattr(self.reader, "list_chats", None)
        if not self.privacy_policy.is_empty:
            chat_meta = index.sessions
        elif callable(list_chats):
            try:
                offset = 0
                for _ in range(20):
                    try:
                        chat_batch = list_chats(limit=1000, offset=offset)
                    except TypeError:
                        chat_batch = list_chats(limit=500) if offset == 0 else []
                    if not chat_batch:
                        break
                    for chat in chat_batch:
                        if not isinstance(chat, dict):
                            continue
                        uname = _coerce_text(chat.get("username"))
                        if uname.endswith(("@chatroom", "@im.chatroom")):
                            chat_meta[uname] = chat
                    if len(chat_batch) < 1000:
                        break
                    offset += len(chat_batch)
            except Exception:
                pass

        groups: List[Dict[str, Any]] = []
        try:
            with contextlib.closing(
                sqlite3.connect(
                    f"{contact_db.resolve().as_uri()}?mode=ro",
                    uri=True,
                )
            ) as db:
                db.row_factory = sqlite3.Row
                tables = {
                    r[0]
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table';"
                    ).fetchall()
                }
                if not {"chat_room", "chatroom_member"}.issubset(tables):
                    return []

                if not tables.intersection({"contact", "name2id"}):
                    return []
                source = "name2id" if "name2id" in tables else "contact"
                column = "rowid" if source == "name2id" else "id"
                unique_ids = [row[0] for row in db.execute(
                    f"SELECT {column} FROM {source} WHERE username = ?", (contact_username,)
                )]
                if not unique_ids:
                    return []

                placeholders = ",".join("?" for _ in unique_ids)
                if "contact" in tables:
                    rows = db.execute(
                        f"""
                        SELECT DISTINCT r.id AS room_id, r.username AS room_username,
                               COALESCE(NULLIF(c.remark, ''), NULLIF(c.nick_name, ''), r.username) AS room_name,
                               COALESCE(c.remark, '') AS room_remark,
                               COALESCE(c.nick_name, '') AS room_nick,
                               (SELECT COUNT(*) FROM chatroom_member cm2 WHERE cm2.room_id = r.id) AS member_count
                        FROM chatroom_member cm
                        JOIN chat_room r ON r.id = cm.room_id
                        LEFT JOIN contact c ON c.username = r.username
                        WHERE cm.member_id IN ({placeholders});
                        """,
                        unique_ids,
                    ).fetchall()
                else:
                    rows = db.execute(
                        f"""
                        SELECT DISTINCT r.id AS room_id, r.username AS room_username,
                               r.username AS room_name,
                               '' AS room_remark,
                               '' AS room_nick,
                               (SELECT COUNT(*) FROM chatroom_member cm2 WHERE cm2.room_id = r.id) AS member_count
                        FROM chatroom_member cm
                        JOIN chat_room r ON r.id = cm.room_id
                        WHERE cm.member_id IN ({placeholders});
                        """,
                        unique_ids,
                    ).fetchall()

                for r in rows:
                    room_uname = _coerce_text(r["room_username"])
                    if not room_uname:
                        continue
                    meta = chat_meta.get(room_uname, {})
                    disp_name = _coerce_text(meta.get("display_name")) or _coerce_text(r["room_name"]) or room_uname
                    session = filter_session(self.privacy_policy, {
                        **meta, "username": room_uname, "display_name": disp_name,
                        "remark": r["room_remark"], "nick_name": r["room_nick"], "is_group": True,
                    }, index)
                    if session is None:
                        continue
                    count = _safe_int(r["member_count"], 0)
                    if not self.privacy_policy.is_empty:
                        count = sum(not is_session_excluded(self.privacy_policy, m[0], index)
                                    for m in db.execute(
                                        f"SELECT u.username FROM chatroom_member cm JOIN {source} u "
                                        f"ON u.{column}=cm.member_id WHERE cm.room_id=?", (r["room_id"],)
                                    ))
                    groups.append(
                        {
                            "username": room_uname,
                            "display_name": disp_name,
                            "member_count": count,
                            **({"last_timestamp": _safe_int(session.get("last_timestamp"), 0)}
                               if "last_timestamp" in session or self.privacy_policy.is_empty else {}),
                            "recent_contact_messages": 0,
                        }
                    )
        except sqlite3.Error as exc:
            logger.debug("Shared groups query error: %s", exc)
            return []

        groups.sort(key=lambda g: g.get("last_timestamp", 0), reverse=True)

        # Sample recent activity from this person in up to top 5 active shared groups
        get_messages = getattr(self.reader, "get_messages", None)
        if callable(get_messages):
            for grp in groups[:5]:
                try:
                    tail = self._fetch_recent_messages(
                        grp["username"], max_messages=60, since_ts=since_ts, index=index
                    )
                    authored = [
                        m for m in tail if m.get("sender_wxid") == contact_username
                    ]
                    grp["recent_contact_messages"] = len(authored)
                    if authored:
                        latest = authored[-1]
                        grp["latest_contact_message"] = {
                            "create_time": _safe_int(latest.get("create_time"), 0),
                            "content": _coerce_text(latest.get("content"))[:160],
                        }
                except Exception:
                    continue

        return groups

    def _fetch_recent_messages(
        self,
        username: str,
        *,
        max_messages: int,
        index: SessionMetaIndex,
        since_ts: Optional[int],
    ) -> List[Dict[str, Any]]:
        get_messages = getattr(self.reader, "get_messages", None)
        if not callable(get_messages):
            return []
        if not self.privacy_policy.is_empty and hasattr(self.reader, "fetch_message_keyset_batch"):
            return recent_visible_messages(
                self.reader, self.privacy_policy, username, index, max_messages, since=since_ts,
            )
        probe = get_messages(username, limit=1, offset=0, since_time=since_ts)
        total = _safe_int(probe.get("total") if isinstance(probe, dict) else 0, 0)
        if total <= 0:
            return []
        visible = []
        while total and len(visible) < max_messages:
            offset = max(0, total - max_messages)
            page = get_messages(username, limit=total - offset, offset=offset, since_time=since_ts)
            rows = page.get("messages") if isinstance(page, dict) else []
            batch = [m for m in (rows or []) if isinstance(m, dict)]
            if self.privacy_policy.is_empty:
                return batch
            visible[:0] = self.privacy_policy.filter_messages(
                batch, index.meta_map, name_index=index.name_index, session=username
            )
            total = offset
        return visible[-max_messages:]

    @consistent_read
    def build(
        self,
        contact_query: str,
        *,
        days: int = 90,
        max_messages: int = 100,
    ) -> Dict[str, Any]:
        """Build a bounded offline person dossier across local decrypted WeChat sources."""
        days = max(0, min(_safe_int(days, 90), 36500))
        max_messages = max(1, min(_safe_int(max_messages, 100), 500))
        since_ts = int(time.time()) - days * 86400 if days > 0 else None

        privacy_meta_index = SessionMetaIndex.build(self.reader, policy=self.privacy_policy)
        resolution = self.resolve_contact(contact_query, meta=privacy_meta_index)
        primary = resolution.get("primary")
        if not primary:
            return {
                "schema": "wechat.core.v1",
                "found": False,
                "query": contact_query,
                "contact": None,
                "candidates": [],
                "window_days": days,
                "relationship": {"dm_count": 0, "first_seen": None, "last_seen": None},
                "direct_messages": [],
                "shared_groups": [],
                "shared_media": [],
                "moments": [],
                "recalls": [],
                "favorites": [],
                "open_loops": {"unanswered_questions": [], "commitments": []},
                "freshness": int(time.time()),
            }

        username = primary["username"]
        display_name = primary["display_name"]
        # 1. Direct Messages (chronological tail up to max_messages)
        if not self.privacy_policy.is_empty and hasattr(self.reader, "count_messages"):
            dm_total_in_window = self.reader.count_messages(
                username, since_time=since_ts,
                include_sender=lambda uid, name: self.privacy_policy.filter_message(
                    {"sender_wxid": uid, "sender": name}, privacy_meta_index.meta_map,
                    _name_index=privacy_meta_index.name_index, session=username,
                ) is not None,
            )
        else:
            probe_all = getattr(self.reader, "get_messages", lambda *a, **k: {"total": 0})(
                username, limit=1, offset=0, since_time=since_ts
            )
            dm_total_in_window = _safe_int(probe_all.get("total") if isinstance(probe_all, dict) else 0, 0)
        chrono_msgs = self._fetch_recent_messages(
            username, max_messages=max_messages, since_ts=since_ts, index=privacy_meta_index
        )
        first_seen = _safe_int(chrono_msgs[0].get("create_time"), 0) if chrono_msgs else None
        last_seen = _safe_int(chrono_msgs[-1].get("create_time"), 0) if chrono_msgs else None

        def dm_content(message: dict) -> str:
            text = _coerce_text(message.get("content"))
            if not self.privacy_policy.is_empty and len(text) > 300 and message.get("type") == 49:
                # Preserve the already checked XML for the final MCP/HTTP policy pass.
                preview = ForwardPreview(text[:300])
                preview.source = text
                return preview
            return text[:300]

        dm_preview = [
            {
                "create_time": _safe_int(m.get("create_time"), 0),
                "time": _coerce_text(m.get("time")),
                "sender": "contact" if _is_from_contact(m, username, self.self_wxid) else "self",
                "sender_name": _coerce_text(m.get("sender")) or display_name,
                "type": _safe_int(m.get("type"), 0),
                "type_name": _coerce_text(m.get("type_name")),
                "content": dm_content(m),
            }
            for m in reversed(chrono_msgs[-30:])
            if isinstance(m, dict)
        ]

        # 2. Deterministic open loops
        open_loops = _extract_open_loops(
            chrono_msgs, username, display_name, self_wxid=self.self_wxid
        )

        # 3. Shared groups
        shared_groups = self._collect_shared_groups(
            username,
            since_ts=since_ts,
            index=privacy_meta_index,
        )

        # 4. Shared media / files
        shared_media: List[Dict[str, Any]] = []
        iter_media = getattr(self.reader, "iter_media_messages", None)
        if callable(iter_media):
            try:
                raw_media = iter_media(session=username, since=since_ts or 0, limit=25)
                for m in raw_media:
                    if len(shared_media) >= 25:
                        break
                    if not isinstance(m, dict):
                        continue
                    if self.privacy_policy is not None and not self.privacy_policy.is_empty:
                        m = self.privacy_policy.filter_message(
                            m,
                            session_meta_map=privacy_meta_index.meta_map,
                            _name_index=privacy_meta_index.name_index,
                        )
                        if m is None:
                            continue
                    m_type = _safe_int(m.get("type"), 0)
                    shared_media.append(
                        {
                            "server_id": m.get("server_id"),
                            "create_time": _safe_int(m.get("create_time"), 0),
                            "type": m_type,
                            "media_kind": _MEDIA_LABEL_BY_TYPE.get(m_type, f"type_{m_type}"),
                            "title": _extract_media_title(m.get("content"), m_type),
                        }
                    )
            except Exception as exc:
                logger.debug("Shared media query error: %s", exc)
        if not shared_media and chrono_msgs:
            for m in reversed(chrono_msgs):
                if not isinstance(m, dict):
                    continue
                m_type = _safe_int(m.get("type"), 0)
                if m_type in _MEDIA_LABEL_BY_TYPE:
                    shared_media.append(
                        {
                            "server_id": m.get("server_id"),
                            "create_time": _safe_int(m.get("create_time"), 0),
                            "type": m_type,
                            "media_kind": _MEDIA_LABEL_BY_TYPE[m_type],
                            "title": _extract_media_title(m.get("content"), m_type),
                        }
                    )
                    if len(shared_media) >= 25:
                        break

        # 5. Moments (apply shared privacy filter + sanitize public URLs including nested LivePhoto)
        moments_list: List[Dict[str, Any]] = []
        if self.moments_reader is not None:
            try:
                has_policy = (
                    self.privacy_policy is not None and not self.privacy_policy.is_empty
                )
                try:
                    if has_policy:
                        res = self.moments_reader.posts(
                            limit=10,
                            user=username,
                            since=since_ts or 0,
                            max_comments=None,
                            max_likes=None,
                            _preserve_privacy_hints=True,
                        )
                    else:
                        res = self.moments_reader.posts(
                            limit=10, user=username, since=since_ts or 0
                        )
                except TypeError:
                    res = self.moments_reader.posts(
                        limit=10, user=username, since=since_ts or 0
                    )
                for raw_post in (res.get("posts") if isinstance(res, dict) else []) or []:
                    if not isinstance(raw_post, dict):
                        continue
                    if has_policy and self.privacy_policy is not None:
                        filtered_post = filter_moment_post(
                            self.privacy_policy, raw_post, privacy_meta_index
                        )
                        if filtered_post is None:
                            continue
                        post = filtered_post
                    else:
                        post = dict(raw_post)
                    if isinstance(post.get("url"), str) and post["url"]:
                        post["url"] = sanitize_public_url(post["url"])
                    raw_media = post.get("media")
                    if isinstance(raw_media, list):
                        clean_media = []
                        for item in raw_media:
                            if isinstance(item, dict):
                                m_copy = dict(item)
                                if m_copy.get("url"):
                                    m_copy["url"] = sanitize_public_url(
                                        str(m_copy["url"]), strip_all_query=True
                                    )
                                if m_copy.get("thumb"):
                                    m_copy["thumb"] = sanitize_public_url(
                                        str(m_copy["thumb"]), strip_all_query=True
                                    )
                                if isinstance(m_copy.get("live_photo"), dict):
                                    lp_copy = dict(m_copy["live_photo"])
                                    if lp_copy.get("url"):
                                        lp_copy["url"] = sanitize_public_url(
                                            str(lp_copy["url"]), strip_all_query=True
                                        )
                                    if lp_copy.get("thumb"):
                                        lp_copy["thumb"] = sanitize_public_url(
                                            str(lp_copy["thumb"]), strip_all_query=True
                                        )
                                    m_copy["live_photo"] = lp_copy
                                clean_media.append(m_copy)
                            else:
                                clean_media.append(item)
                        post["media"] = clean_media
                    moments_list.append(post)
            except Exception as exc:
                logger.debug("Moments query error in dossier: %s", exc)

        # 6. Recalls
        recalls_list: List[Dict[str, Any]] = []
        if self.recall_archive is not None:
            try:
                try:
                    raw_recalls = list(
                        self.recall_archive.list_recalls(
                            limit=15, chatroom=username, since=since_ts, compact=True
                        )
                    )
                except TypeError:
                    raw_recalls = list(
                        self.recall_archive.list_recalls(
                            limit=15, chatroom=username, since=since_ts
                        )
                    )
                from chatvault_mcp.watcher.recall_merge import (
                    collect_known_usernames,
                    filter_recall_dict,
                )

                known_u = collect_known_usernames(self.reader, privacy_meta_index.meta_map)
                recall_db_cache: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
                for rec in raw_recalls:
                    if not isinstance(rec, dict):
                        recalls_list.append(rec)
                        continue
                    if self.privacy_policy is not None and not self.privacy_policy.is_empty:
                        filtered_rec = filter_recall_dict(
                            rec,
                            reader=self.reader,
                            policy=self.privacy_policy,
                            meta_index=privacy_meta_index.meta_map,
                            known_usernames=known_u,
                            db_cache=recall_db_cache,
                        )
                        if filtered_rec is None:
                            continue
                        rec = filtered_rec
                    recalls_list.append(rec)
            except Exception as exc:
                logger.debug("Recalls query error in dossier: %s", exc)

        # 7. Favorites from/in chat
        favorites_list: List[Dict[str, Any]] = []
        if self.favorites_reader is not None and self.favorites_reader.available():
            try:
                fav_resp = self.favorites_reader.list_favorites(limit=200, since=since_ts)
                all_favs = fav_resp.get("favorites", []) if isinstance(fav_resp, dict) else []
                for f in all_favs:
                    if not isinstance(f, dict):
                        continue
                    from_user = _coerce_text(f.get("from_user")).strip()
                    chat_user = _coerce_text(f.get("chat")).strip()
                    if from_user != username and chat_user != username:
                        continue
                    if self.privacy_policy is not None and not self.privacy_policy.is_empty:
                        cleaned_fav = filter_favorite(
                            self.privacy_policy, f, privacy_meta_index
                        )
                        if cleaned_fav is None:
                            continue
                        f = cleaned_fav
                    if is_session_excluded(
                        self.privacy_policy, from_user, privacy_meta_index,
                        extra_display=_coerce_text(f.get("from_name")),
                        is_group=False,
                    ) or is_session_excluded(
                        self.privacy_policy, chat_user, privacy_meta_index,
                        extra_display=_coerce_text(f.get("chat_name")),
                    ):
                        continue
                    favorites_list.append(
                        {
                            "local_id": f.get("local_id"),
                            "type_name": f.get("type_name", ""),
                            "title": f.get("title", ""),
                            "url": f.get("url", ""),
                            "update_time": f.get("update_time", 0),
                        }
                    )
                    if len(favorites_list) >= 15:
                        break
            except Exception as exc:
                logger.debug("Favorites query error in dossier: %s", exc)

        return {
            "schema": "wechat.core.v1",
            "found": True,
            "query": contact_query,
            "contact": primary,
            "candidates": resolution.get("candidates", []),
            "window_days": days,
            "relationship": {
                "dm_count": dm_total_in_window,
                "scanned_messages": len(chrono_msgs),
                "first_seen": first_seen,
                "last_seen": last_seen,
                "shared_group_count": len(shared_groups),
            },
            "direct_messages": dm_preview,
            "shared_groups": shared_groups[:20],
            "shared_media": shared_media,
            "moments": moments_list,
            "recalls": recalls_list,
            "favorites": favorites_list,
            "open_loops": open_loops,
            "freshness": int(time.time()),
        }


def format_dossier_markdown(dossier: Dict[str, Any]) -> str:
    """Format a person dossier dictionary into concise readable Markdown."""
    if not dossier.get("found") or not dossier.get("contact"):
        return f"# Contact Dossier: {dossier.get('query', '')}\n\nNo matching contact found."

    c = dossier["contact"]
    rel = dossier.get("relationship", {})
    loops = dossier.get("open_loops", {})

    lines: List[str] = [
        f"# Person Dossier: {c.get('display_name') or c.get('username')}",
        "",
        f"- **Username**: `{c.get('username')}`",
        f"- **Remark**: {c.get('remark') or '—'} | **Nickname**: {c.get('nick_name') or '—'} | **Alias**: {c.get('alias') or '—'}",
        f"- **Window**: last {dossier.get('window_days', 0)} days | **DMs**: {rel.get('dm_count', 0)} | **Shared groups**: {rel.get('shared_group_count', 0)}",
    ]

    candidates = dossier.get("candidates") or []
    if len(candidates) > 1:
        others = ", ".join(f"{cand.get('display_name')} (`{cand.get('username')}`)" for cand in candidates[1:5])
        lines.append(f"- **Other matches**: {others}")

    unanswered = loops.get("unanswered_questions") or []
    commitments = loops.get("commitments") or []
    lines.extend(["", "## Open Loops"])
    if not unanswered and not commitments:
        lines.append("- None detected in scanned DMs.")
    for q in unanswered[:10]:
        lines.append(f"- [Question · {q.get('direction')}] {q.get('speaker')}: {q.get('text')}")
    for cm in commitments[:10]:
        lines.append(f"- [Commitment · {cm.get('matched_cue')}] {cm.get('speaker')}: {cm.get('text')}")

    dms = dossier.get("direct_messages") or []
    lines.extend(["", f"## Recent Direct Messages ({len(dms)})"])
    if not dms:
        lines.append("- No direct messages in window.")
    for m in dms[:15]:
        lines.append(f"- [{m.get('time') or m.get('create_time')}] **{m.get('sender_name')}**: {m.get('content')}")

    groups = dossier.get("shared_groups") or []
    lines.extend(["", f"## Shared Groups ({len(groups)})"])
    if not groups:
        lines.append("- None observed.")
    for g in groups[:10]:
        lines.append(
            f"- {g.get('display_name')} (`{g.get('username')}`, {g.get('member_count', 0)} members, "
            f"recent msgs: {g.get('recent_contact_messages', 0)})"
        )

    media = dossier.get("shared_media") or []
    if media:
        lines.extend(["", f"## Shared Media & Files ({len(media)})"])
        for item in media[:10]:
            lines.append(f"- [{item.get('media_kind')}] {item.get('title')}")

    moments = dossier.get("moments") or []
    if moments:
        lines.extend(["", f"## Moments ({len(moments)})"])
        for post in moments[:5]:
            text = (post.get("text") or post.get("content") or post.get("title") or "").strip()[:160]
            lines.append(f"- [{post.get('create_time')}] {text}")

    recalls = dossier.get("recalls") or []
    if recalls:
        lines.extend(["", f"## Recalled Messages ({len(recalls)})"])
        for r in recalls[:5]:
            lines.append(f"- [{r.get('recalled_at')}] {r.get('sender')}: {str(r.get('content') or '')[:160]}")

    favs = dossier.get("favorites") or []
    if favs:
        lines.extend(["", f"## Related Favorites ({len(favs)})"])
        for f in favs[:5]:
            lines.append(f"- [{f.get('type_name')}] {f.get('title') or f.get('url')}")

    return "\n".join(lines)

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

"""Read-only queries for local VoIP call records across decrypted sessions."""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from chatvault_mcp.db.reader import fmt_time
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.voice.calls import CallRecord, parse_call_record


def _fallback_record() -> CallRecord:
    return CallRecord(kind="unknown", outcome="unknown", status_text="")


def _direction(sender_wxid: str, self_wxid: str) -> str:
    sender = (sender_wxid or "").strip()
    me = (self_wxid or "").strip()
    if not sender or not me:
        return "unknown"
    return "outbound" if sender == me else "inbound"


def list_call_records(
    reader: Any,
    *,
    since_time: Optional[int] = None,
    until_time: Optional[int] = None,
    missed_only: bool = False,
    session: Optional[str] = None,
    limit: int = 100,
    per_chat_limit: int = 500,
    privacy_policy: Optional[PrivacyPolicy] = None,
) -> List[Dict[str, Any]]:
    """Return recent parsed call records, newest first, without driving any UI."""
    limit = max(1, min(int(limit), 1000))
    per_chat_limit = max(1, min(int(per_chat_limit), 1000))
    self_wxid = str(getattr(reader, "wxid", "") or "")

    raw_chats = [
        dict(c)
        for c in (reader.list_chats(limit=1000, since_time=since_time) or [])
        if isinstance(c, Mapping)
    ]
    meta_map = {
        str(c.get("username") or "").strip(): c
        for c in raw_chats
        if c.get("username")
    }
    chats = raw_chats
    if privacy_policy is not None and not privacy_policy.is_empty:
        chats = privacy_policy.filter_sessions(chats, meta_map)
    if session:
        wanted = str(session).strip()
        chats = [c for c in chats if str(c.get("username") or "").strip() == wanted]
    name_index = (
        privacy_policy.build_name_meta_index(meta_map)
        if privacy_policy is not None and not privacy_policy.is_empty
        else {}
    )

    records: List[Dict[str, Any]] = []
    for chat in chats:
        uname = str(chat.get("username") or "").strip()
        if not uname:
            continue
        disp = str(chat.get("display_name") or uname).strip() or uname
        try:
            resp = reader.get_messages(
                uname,
                limit=per_chat_limit,
                since_time=since_time,
                until_time=until_time,
                type_=50,
                order="desc",
                compact=False,
            )
        except Exception:
            continue
        for msg in resp.get("messages", []) or []:
            if not isinstance(msg, Mapping):
                continue
            sender_wxid = str(msg.get("sender_wxid") or "").strip()
            sender_name = str(msg.get("sender") or "").strip()
            if privacy_policy is not None and not privacy_policy.is_empty:
                if privacy_policy._is_person_excluded(sender_wxid, sender_name, meta_map, name_index):
                    continue
            raw_content = msg.get("content")
            rec = parse_call_record(raw_content, sender_wxid=sender_wxid) or _fallback_record()
            if missed_only and not rec.is_missed:
                continue
            ts = msg.get("create_time")
            item: Dict[str, Any] = {
                "session": uname,
                "session_display_name": disp,
                "is_group": bool(chat.get("is_group")) or uname.lower().endswith(("@chatroom", "@im.chatroom")),
                "server_id": msg.get("server_id"),
                "create_time": ts,
                "time": msg.get("time") or fmt_time(ts),
                "sender": sender_name or sender_wxid,
                "sender_wxid": sender_wxid,
                "direction": _direction(sender_wxid, self_wxid),
                "summary": rec.summary,
            }
            item.update(rec.to_dict())
            records.append(item)

    records.sort(
        key=lambda x: (int(x.get("create_time") or 0), int(x.get("server_id") or 0)),
        reverse=True,
    )
    return records[:limit]


__all__ = ["list_call_records"]

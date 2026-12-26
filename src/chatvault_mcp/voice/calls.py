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

"""Parse local desktop-chat VoIP call records without touching client UI or audio."""
from __future__ import annotations

from dataclasses import dataclass
import re
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES, safe_xml_fromstring
from typing import Optional

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_DURATION_HMS_RE = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})")
_DURATION_MS_RE = re.compile(r"(\d{1,3}):(\d{2})")
_DURATION_SECONDS_RE = re.compile(r"(\d+)\s*(?:秒|sec\b|s\b)", re.IGNORECASE)
_CALL_MARKERS = (
    "通话时长",
    "duration",
    "talked",
    "未接",
    "missed",
    "no answer",
    "拒绝",
    "declined",
    "rejected",
    "取消",
    "cancel",
    "忙线",
    "busy",
)
_MAX_STATUS_CHARS = 80


@dataclass(frozen=True)
class CallRecord:
    """Structured local call-record summary extracted from one type-50 message."""

    kind: str
    outcome: str
    status_text: str
    duration_sec: Optional[int] = None

    @property
    def is_missed(self) -> bool:
        return self.outcome == "missed"

    @property
    def summary(self) -> str:
        label = "视频通话" if self.kind == "video" else "语音通话"
        if not self.status_text:
            return f"[{label}]"
        return f"[{label} · {self.status_text}]"

    def to_dict(self) -> dict:
        out = {
            "call_kind": self.kind,
            "call_outcome": self.outcome,
            "call_status": self.status_text,
        }
        if self.duration_sec is not None:
            out["call_duration_sec"] = self.duration_sec
        return out


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _clean_status(value: object) -> str:
    text = _CTRL_RE.sub(" ", str(value or ""))
    text = " ".join(text.split()).strip()
    return text[:_MAX_STATUS_CHARS]


def _extract_xml_fields(body: str) -> tuple[str, str]:
    """Return (status_text, room_type) from known VoIP bubble fields only.

    Deliberately ignores unrelated elements such as `<aeskey>` so unknown or
    degraded XML never leaks secondary content into a call summary.
    """
    try:
        root = safe_xml_fromstring(body, max_bytes=MAX_MESSAGE_XML_BYTES)
    except (ET.ParseError, expat.ExpatError, ValueError, RecursionError):
        return "", ""
    status = ""
    room_type = ""
    allowed_status_container = root.tag and _local(root.tag).startswith("voip")
    for elem in root.iter():
        name = _local(elem.tag)
        if not status and name == "msg" and elem.text:
            if allowed_status_container:
                status = elem.text
        if name == "voipbubblemsg":
            for child in elem:
                cname = _local(child.tag)
                if cname == "msg" and child.text and not status:
                    status = child.text
                elif cname in ("room_type", "roomtype") and child.text and not room_type:
                    room_type = child.text.strip()
        elif name in ("room_type", "roomtype") and elem.text and not room_type:
            room_type = elem.text.strip()
        elif name == "invitetype" and elem.text and not room_type:
            room_type = elem.text.strip()
    return _clean_status(status), _clean_status(room_type)


def _parse_duration(status: str) -> Optional[int]:
    hms = _DURATION_HMS_RE.search(status)
    if hms:
        return int(hms.group(1)) * 3600 + int(hms.group(2)) * 60 + int(hms.group(3))
    ms = _DURATION_MS_RE.search(status)
    if ms:
        return int(ms.group(1)) * 60 + int(ms.group(2))
    sec = _DURATION_SECONDS_RE.search(status)
    if sec:
        return int(sec.group(1))
    return None


def _classify_outcome(status: str, duration_sec: Optional[int]) -> str:
    low = status.lower()
    if duration_sec is not None or any(marker in low for marker in ("通话时长", "duration", "talked")):
        return "answered"
    if any(marker in low for marker in ("未接", "missed", "no answer", "无人接听", "未应答", "忙线", "busy")):
        return "missed"
    if any(marker in low for marker in ("拒绝", "declined", "rejected")):
        return "declined"
    if any(marker in low for marker in ("取消", "cancel")):
        return "cancelled"
    return "unknown"


def parse_call_record(
    content: object,
    *,
    sender_wxid: Optional[str] = None,
) -> Optional[CallRecord]:
    """Parse one type-50 VoIP message into a compact, non-sensitive call record.

    Returns ``None`` when the payload carries no recognizable call information.
    """
    raw = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content or "")
    body = raw.strip()
    if not body:
        return None
    if sender_wxid:
        prefix = f"{sender_wxid}:\n"
        if body.startswith(prefix):
            body = body[len(prefix) :].strip()

    if body.startswith("<"):
        status, room_type = _extract_xml_fields(body)
    else:
        status, room_type = _clean_status(body), ""
        if not any(marker in status.lower() for marker in _CALL_MARKERS):
            status = ""

    if not status and not room_type:
        return None

    probe = f"{status} {room_type}".lower()
    if room_type == "0" or "视频" in probe or "video" in probe:
        kind = "video"
    else:
        kind = "voice"

    duration_sec = _parse_duration(status)
    outcome = _classify_outcome(status, duration_sec)
    return CallRecord(
        kind=kind,
        outcome=outcome,
        status_text=status,
        duration_sec=duration_sec,
    )

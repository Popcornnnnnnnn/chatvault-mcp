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

"""Read-only reader for decrypted WeChat favorite/favorite.db."""
from __future__ import annotations

import contextlib
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES, safe_xml_fromstring

from chatvault_mcp.db.decompress import clean_content

logger = logging.getLogger("chatvault_mcp.db.favorites")
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_PARAM_SPLIT_RE = re.compile(r"[_-]+")

FAV_TYPE_NAMES: Dict[int, str] = {
    1: "text",
    2: "image",
    3: "voice",
    4: "video",
    5: "link",
    6: "location",
    7: "music",
    8: "file",
    14: "chat_log",
    16: "app_msg",
    17: "chat_record",
    18: "note",
    19: "miniprogram",
}

_FAV_NAME_TO_TYPE: Dict[str, int] = {name: tid for tid, name in FAV_TYPE_NAMES.items()}

_SENSITIVE_QUERY_KEYS = frozenset({
    "token",
    "key",
    "enc_key",
    "aes_key",
    "aeskey",
    "api_key",
    "apikey",
    "thumb_token",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "csrf_token",
    "session_token",
    "auth",
    "authorization",
    "authkey",
    "auth_key",
    "sig",
    "sign",
    "signature",
    "cdn_datakey",
    "cdn_thumbkey",
    "encfilekey",
    "wxfilekey",
    "filekey",
    "pass_ticket",
    "chksm",
    "exportkey",
    "ticket",
    "secret",
    "client_secret",
    "session",
    "session_id",
    "sessionid",
    "sid",
    "uin",
    "wxuin",
    "cookie",
    "password",
    "passwd",
})

_SENSITIVE_KEY_TOKENS = frozenset({
    "token",
    "key",
    "secret",
    "ticket",
    "auth",
    "authkey",
    "sig",
    "sign",
    "signature",
    "chksm",
    "session",
    "uin",
    "wxuin",
    "password",
    "passwd",
})
_CDN_MEDIA_HOST_SUFFIXES = (".qpic.cn", ".qlogo.cn", ".video.qq.com", ".tc.qq.com")


def _is_sensitive_query_key(param_name: str) -> bool:
    raw = param_name.strip()
    if not raw:
        return False
    low = raw.lower()
    if low in _SENSITIVE_QUERY_KEYS:
        return True
    normalized = _CAMEL_BOUNDARY_RE.sub("_", raw).lower()
    if normalized in _SENSITIVE_QUERY_KEYS:
        return True
    tokens = [tok for tok in _PARAM_SPLIT_RE.split(normalized) if tok]
    return any(tok in _SENSITIVE_KEY_TOKENS for tok in tokens)


_INTERNAL_FAV_KEYS = frozenset({
    "_source_from_users",
    "_source_chats",
    "_top_titles",
    "_top_descs",
    "_top_urls",
})


def strip_internal_favorite_fields(fav: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of a favorite dict with internal privacy-hint keys removed."""
    out = {k: v for k, v in fav.items() if k not in _INTERNAL_FAV_KEYS}
    items = out.get("items")
    if isinstance(items, list):
        out["items"] = [
            {k: v for k, v in sub.items() if k not in _INTERNAL_FAV_KEYS}
            if isinstance(sub, dict)
            else sub
            for sub in items
        ]
    return out


def rebuild_favorite_summary_fields(
    fav: Dict[str, Any],
    *,
    drop_top_descs: bool = False,
) -> Dict[str, Any]:
    """Recompute title, description, url, and text from top-level fields and kept items."""
    out = dict(fav)
    items = out.get("items") if isinstance(out.get("items"), list) else []

    titles: List[str] = []
    descs: List[str] = []
    urls: List[str] = []

    def _add_unique(target: List[str], val: Optional[str]) -> None:
        text = (val or "").strip()
        if text and text not in target:
            target.append(text)

    if "_top_titles" in fav and isinstance(fav.get("_top_titles"), list):
        for t in fav["_top_titles"]:
            _add_unique(titles, str(t))
    else:
        _add_unique(titles, str(out.get("title") or ""))

    if not drop_top_descs:
        if "_top_descs" in fav and isinstance(fav.get("_top_descs"), list):
            for d in fav["_top_descs"]:
                _add_unique(descs, str(d))
        elif out.get("description"):
            _add_unique(descs, str(out.get("description") or ""))

    if "_top_urls" in fav and isinstance(fav.get("_top_urls"), list):
        for u in fav["_top_urls"]:
            _add_unique(urls, str(u))
    elif not drop_top_descs and out.get("url"):
        _add_unique(urls, str(out.get("url") or ""))

    for sub in items:
        if not isinstance(sub, dict):
            continue
        _add_unique(titles, str(sub.get("title") or ""))
        _add_unique(descs, str(sub.get("description") or ""))
        _add_unique(urls, str(sub.get("url") or ""))

    title = titles[0] if titles else ""
    desc_parts = [d for d in descs if d != title]
    if len(titles) > 1:
        extra_titles = [t for t in titles[1:] if t not in desc_parts]
        desc_parts = extra_titles + desc_parts
    description = (
        " | ".join(desc_parts)
        if len(desc_parts) > 1
        else (desc_parts[0] if desc_parts else "")
    )
    url = urls[0] if urls else ""

    tags = out.get("tags") if isinstance(out.get("tags"), list) else []
    source_val = str(out.get("source") or "")
    loc = out.get("location") if isinstance(out.get("location"), dict) else None
    url_for_index = _strip_sensitive_url(url, strip_all_query=True) if url else ""

    text_parts: List[str] = []
    for piece in (
        title,
        description,
        " ".join(str(t) for t in tags if str(t).strip()),
        source_val,
        str(loc.get("name", "")) if loc else "",
        str(loc.get("label", "")) if loc else "",
        url_for_index,
    ):
        p = piece.strip()
        if p and p not in text_parts:
            text_parts.append(p)

    out["title"] = title
    out["description"] = description
    out["url"] = url
    out["text"] = "\n".join(text_parts)
    return out


def sanitize_public_url(url: str, *, strip_all_query: bool = False) -> str:
    """Strip sensitive auth/key/session query params and fragments from public URLs."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        drop_query = strip_all_query or any(
            host == sfx.lstrip(".") or host.endswith(sfx)
            for sfx in _CDN_MEDIA_HOST_SUFFIXES
        )
        if drop_query or not parts.query:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        safe_q = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not _is_sensitive_query_key(k)
        ]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(safe_q), ""))
    except Exception:
        return raw.split("?", 1)[0].split("#", 1)[0]


_strip_sensitive_url = sanitize_public_url


def _coerce_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None or isinstance(val, bool) or val == "":
        return default
    if isinstance(val, bytes):
        val = val.decode("utf-8", errors="replace")
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _parse_fav_xml(content: Any, *, legacy: bool = False) -> Dict[str, Any]:
    """Parse WeChat <favitem> XML defensively without exposing CDN/encryption keys."""
    result: Dict[str, Any] = {
        "title": "",
        "description": "",
        "url": "",
        "source_name": "",
        "data_format": "",
        "file_size": None,
        "duration": None,
        "full_md5": "",
        "msg_id": "",
        "from_user": "",
        "chat": "",
        "location": None,
        "inline_tags": [],
        "items": [],
        "top_titles": [],
        "top_descs": [],
        "top_urls": [],
        "parse_error": False,
    }
    raw = (_coerce_text(content) if legacy else clean_content(content)).strip()
    if not raw:
        return result

    xml_body = ""
    if raw.startswith("<"):
        xml_body = raw
    else:
        idx = raw.find("<")
        if idx > 0 and raw[:idx].rstrip().endswith(":"):
            xml_body = raw[idx:]

    if not xml_body:
        result["description"] = raw
        result["top_descs"] = [raw]
        return result

    try:
        root = safe_xml_fromstring(xml_body, max_bytes=MAX_MESSAGE_XML_BYTES)
    except (ET.ParseError, expat.ExpatError, ValueError, RecursionError):
        result["parse_error"] = True
        return result

    top_titles: List[str] = []
    top_descs: List[str] = []
    top_urls: List[str] = []
    titles: List[str] = []
    descs: List[str] = []
    urls: List[str] = []
    inline_tags: List[str] = []

    def _add_unique(target: List[str], val: Optional[str]) -> None:
        text = (val or "").strip()
        if text and text not in target:
            target.append(text)

    def _iter_outside_datalist(node: ET.Element) -> Iterator[ET.Element]:
        for child in node:
            if child.tag == "datalist":
                continue
            yield child
            yield from _iter_outside_datalist(child)

    outside_nodes = list(_iter_outside_datalist(root))

    for tag in ("title", "datatitle", "pagetitle", "poiname"):
        for el in outside_nodes:
            if el.tag == tag:
                _add_unique(top_titles, el.text)
                _add_unique(titles, el.text)

    for tag in ("desc", "datadesc", "pagedesc", "label"):
        for el in outside_nodes:
            if el.tag == tag:
                _add_unique(top_descs, el.text)
                _add_unique(descs, el.text)

    for tag in ("link", "stream_weburl"):
        for el in outside_nodes:
            if el.tag == tag:
                cleaned = _strip_sensitive_url(
                    el.text or "", strip_all_query=(tag == "stream_weburl")
                )
                if cleaned:
                    _add_unique(top_urls, cleaned)
                    _add_unique(urls, cleaned)

    for el in root.findall(".//taglist/tag"):
        _add_unique(inline_tags, el.text)

    for el in outside_nodes:
        val = (el.text or "").strip()
        if not val:
            continue
        if el.tag == "srcdisplayname" and not result["source_name"]:
            result["source_name"] = val
        elif el.tag == "fromusr" and not result["from_user"]:
            result["from_user"] = val
        elif el.tag == "realchatname" and not result["chat"]:
            result["chat"] = val
        elif el.tag == "msgid" and not result["msg_id"]:
            result["msg_id"] = val
        elif el.tag == "fromnewmsgid" and not result["msg_id"]:
            result["msg_id"] = val

    if not result["msg_id"]:
        msg_el = root.find(".//msgid")
        if msg_el is None or not (msg_el.text or "").strip():
            msg_el = root.find(".//fromnewmsgid")
        if msg_el is not None and (msg_el.text or "").strip():
            result["msg_id"] = msg_el.text.strip()

    fmt_el = root.find(".//datafmt")
    if fmt_el is not None and (fmt_el.text or "").strip():
        result["data_format"] = fmt_el.text.strip()

    size_el = root.find(".//fullsize")
    if size_el is not None:
        result["file_size"] = _safe_int(size_el.text)

    dur_val: Optional[int] = None
    for di_dur in root.findall(".//datalist/dataitem/duration"):
        parsed_dur = _safe_int(di_dur.text)
        if parsed_dur is not None and parsed_dur > 0:
            dur_val = parsed_dur
            break
    if dur_val is None:
        dur_el = root.find(".//duration")
        if dur_el is not None:
            parsed_dur = _safe_int(dur_el.text)
            if parsed_dur is not None and parsed_dur > 0:
                dur_val = parsed_dur
    result["duration"] = dur_val

    md5_el = root.find(".//fullmd5")
    if md5_el is not None and (md5_el.text or "").strip():
        result["full_md5"] = md5_el.text.strip()

    loc_el = root.find(".//locitem")
    if loc_el is not None:
        poiname = (loc_el.findtext("poiname") or "").strip()
        label = (loc_el.findtext("label") or "").strip()
        lat = (loc_el.findtext("lat") or "").strip()
        lng = (loc_el.findtext("lng") or "").strip()
        if poiname or label or (lat and lng):
            result["location"] = {
                "name": poiname,
                "label": label,
                "lat": lat,
                "lng": lng,
            }

    sub_items: List[Dict[str, Any]] = []
    for di in root.findall(".//datalist/dataitem"):
        item_title = (di.findtext("datatitle") or di.attrib.get("title") or "").strip()
        item_desc = (di.findtext("datadesc") or "").strip()
        item_fmt = (di.findtext("datafmt") or "").strip()
        item_md5 = (di.findtext("fullmd5") or "").strip()
        item_type = (di.attrib.get("datatype") or "").strip()
        item_size = _safe_int(di.findtext("fullsize"))
        item_dur = _safe_int(di.findtext("duration"))
        if item_dur is not None and item_dur <= 0:
            item_dur = None

        di_from_candidates: List[str] = []
        for raw_cand in (
            di.findtext("fromusr"),
            di.findtext("dataitemsource/fromusr"),
            di.findtext("dataitemsource/hashusername"),
        ):
            _add_unique(di_from_candidates, raw_cand)
        item_from_user = di_from_candidates[0] if di_from_candidates else ""

        di_name_candidates: List[str] = []
        for raw_cand in (
            di.findtext("sourcename"),
            di.findtext("srcdisplayname"),
            di.findtext("dataitemsource/sourcename"),
            di.findtext("dataitemsource/srcdisplayname"),
        ):
            _add_unique(di_name_candidates, raw_cand)
        item_source_name = di_name_candidates[0] if di_name_candidates else ""

        di_chat_candidates: List[str] = []
        for raw_cand in (
            di.findtext("realchatname"),
            di.findtext("dataitemsource/realchatname"),
        ):
            _add_unique(di_chat_candidates, raw_cand)
        item_chat = di_chat_candidates[0] if di_chat_candidates else ""

        item_url = ""
        for url_tag in ("link", "stream_weburl"):
            u_el = di.find(url_tag)
            if u_el is not None and (u_el.text or "").strip():
                cleaned_u = _strip_sensitive_url(
                    u_el.text or "", strip_all_query=(url_tag == "stream_weburl")
                )
                if cleaned_u:
                    if not item_url:
                        item_url = cleaned_u
                    _add_unique(urls, cleaned_u)

        _add_unique(titles, item_title)
        _add_unique(descs, item_desc)

        if (
            item_title
            or item_desc
            or item_fmt
            or item_md5
            or item_type
            or item_size is not None
            or item_dur is not None
            or item_from_user
            or item_source_name
            or item_chat
            or item_url
        ):
            entry: Dict[str, Any] = {
                "title": item_title,
                "description": item_desc,
                "data_format": item_fmt,
                "full_md5": item_md5,
            }
            if item_type:
                entry["data_type"] = item_type
            if item_size is not None:
                entry["file_size"] = item_size
            if item_dur is not None:
                entry["duration"] = item_dur
            if item_from_user:
                entry["from_user"] = item_from_user
            if len(di_from_candidates) > 1:
                entry["_source_from_users"] = di_from_candidates[1:]
            if item_source_name:
                entry["source_name"] = item_source_name
            if item_chat:
                entry["chat"] = item_chat
            if len(di_chat_candidates) > 1:
                entry["_source_chats"] = di_chat_candidates[1:]
            if item_url:
                entry["url"] = item_url
            sub_items.append(entry)

    result["title"] = titles[0] if titles else ""
    desc_parts = [d for d in descs if d != result["title"]]
    if len(titles) > 1:
        extra_titles = [t for t in titles[1:] if t not in desc_parts]
        desc_parts = extra_titles + desc_parts
    result["description"] = " | ".join(desc_parts) if len(desc_parts) > 1 else (desc_parts[0] if desc_parts else "")
    result["url"] = urls[0] if urls else ""
    result["inline_tags"] = inline_tags
    result["items"] = sub_items
    result["top_titles"] = top_titles
    result["top_descs"] = top_descs
    result["top_urls"] = top_urls
    return result


def normalize_favorites_pagination(
    limit: Any,
    offset: Any,
    *,
    max_limit: int = 500,
) -> Tuple[int, int]:
    """Normalize favorites pagination bounds identically for privacy and non-privacy paths."""
    raw_lim = _safe_int(limit, 20)
    raw_off = _safe_int(offset, 0)
    eff_limit = max(1, min(20 if raw_lim is None else raw_lim, max_limit))
    eff_offset = max(0, 0 if raw_off is None else raw_off)
    return eff_limit, eff_offset


class FavoritesReader:
    """Read-only reader for decrypted WeChat favorite/favorite.db."""

    def __init__(
        self,
        decrypted_dir: Union[str, Path],
        sender: Optional[Any] = None,
        reader: Optional[Any] = None,
    ) -> None:
        base = Path(decrypted_dir)
        self.db_path = base if base.suffix == ".db" else base / "favorite" / "favorite.db"
        self.sender = sender if sender is not None else getattr(reader, "sender", None)

    def available(self) -> bool:
        """Return True when decrypted favorite.db exists on disk."""
        return (
            not self.db_path.is_symlink()
            and not self.db_path.parent.is_symlink()
            and self.db_path.is_file()
        )

    def _connect(self) -> sqlite3.Connection:
        if self.db_path.is_symlink() or self.db_path.parent.is_symlink():
            raise sqlite3.OperationalError("Symlinked favorite.db is not permitted")
        conn = sqlite3.connect(
            f"{self.db_path.resolve().as_uri()}?mode=ro",
            uri=True,
        )
        conn.row_factory = sqlite3.Row
        return conn

    def _resolve_type_filter(self, type_filter: Optional[Union[int, str]]) -> Optional[int]:
        if type_filter is None or isinstance(type_filter, bool) or type_filter == "":
            return None
        if isinstance(type_filter, int):
            return type_filter if (_INT64_MIN <= type_filter <= _INT64_MAX) else None
        raw = _coerce_text(type_filter).strip().lower()
        digits = raw[1:] if raw[:1] in ("+", "-") else raw
        if digits and digits.isascii() and digits.isdigit():
            try:
                val = int(raw)
            except ValueError:
                return None
            return val if (_INT64_MIN <= val <= _INT64_MAX) else None
        return _FAV_NAME_TO_TYPE.get(raw)

    def _resolve_name(self, username: str) -> str:
        if not username:
            return ""
        if self.sender is not None and hasattr(self.sender, "resolve_display_name"):
            try:
                return str(self.sender.resolve_display_name(username) or username)
            except Exception:
                return username
        return username

    def _load_tag_map(self, conn: sqlite3.Connection, tables: set[str]) -> Dict[int, List[str]]:
        if "fav_tag_db_item" not in tables or "fav_bind_tag_db_item" not in tables:
            return {}
        tag_map: Dict[int, List[str]] = {}
        try:
            rows = conn.execute(
                """
                SELECT b.fav_local_id, t.name
                FROM fav_bind_tag_db_item b
                JOIN fav_tag_db_item t
                  ON t.local_id = b.tag_local_id
                  OR (b.tag_server_id > 0 AND t.server_id = b.tag_server_id)
                WHERE t.name IS NOT NULL AND t.name != '';
                """
            ).fetchall()
            for r in rows:
                lid = _safe_int(r[0])
                if lid is None:
                    continue
                name = _coerce_text(r[1]).strip()
                if name:
                    bucket = tag_map.setdefault(lid, [])
                    if name not in bucket:
                        bucket.append(name)
        except sqlite3.Error as exc:
            logger.debug("Tag lookup failed on favorite.db: %s", exc)
        return tag_map

    def _load_name_id_map(self, conn: sqlite3.Connection, tables: set[str]) -> Dict[int, str]:
        if "Name2Id" not in tables:
            return {}
        name_map: Dict[int, str] = {}
        try:
            rows = conn.execute("SELECT rowid, user_name FROM Name2Id;").fetchall()
            for r in rows:
                rid = _safe_int(r[0])
                uname = _coerce_text(r[1]).strip()
                if rid is not None and uname:
                    name_map[rid] = uname
        except sqlite3.Error as exc:
            logger.debug("Name2Id lookup failed on favorite.db: %s", exc)
        return name_map

    def _row_to_item(
        self,
        row: sqlite3.Row,
        tag_map: Dict[int, List[str]],
        name_id_map: Optional[Dict[int, str]] = None,
        *,
        legacy: bool = False,
    ) -> Dict[str, Any]:
        cols = set(row.keys())
        local_id = (_safe_int(row["local_id"], 0) or 0) if "local_id" in cols else 0
        server_id = (_safe_int(row["server_id"], 0) or 0) if "server_id" in cols else 0
        fav_type = (_safe_int(row["type"], 0) or 0) if "type" in cols else 0
        type_name = FAV_TYPE_NAMES.get(fav_type, f"type_{fav_type}")
        update_time = (_safe_int(row["update_time"], 0) or 0) if "update_time" in cols else 0
        content = row["content"] if "content" in cols else ""

        parsed = _parse_fav_xml(content, legacy=legacy)
        col_from = _coerce_text(row["fromusr"] if "fromusr" in cols else None).strip()
        n2i_from = ""
        if name_id_map and "fromusr_id" in cols:
            from_id = _safe_int(row["fromusr_id"])
            if from_id is not None:
                n2i_from = name_id_map.get(from_id, "")
        xml_from = parsed["from_user"] or ""
        from_user = col_from or n2i_from or xml_from
        extra_from_users: List[str] = []
        for cand in (col_from, n2i_from, xml_from):
            if cand and cand != from_user and cand not in extra_from_users:
                extra_from_users.append(cand)

        col_chat = _coerce_text(row["realchatname"] if "realchatname" in cols else None).strip()
        n2i_chat = ""
        if name_id_map and "realchatname_id" in cols:
            chat_id = _safe_int(row["realchatname_id"])
            if chat_id is not None:
                n2i_chat = name_id_map.get(chat_id, "")
        xml_chat = parsed["chat"] or ""
        chat = col_chat or n2i_chat or xml_chat
        extra_chats: List[str] = []
        for cand in (col_chat, n2i_chat, xml_chat):
            if cand and cand != chat and cand not in extra_chats:
                extra_chats.append(cand)

        tags = list(tag_map.get(local_id, []))
        for t in parsed["inline_tags"]:
            if t not in tags:
                tags.append(t)

        title = parsed["title"]
        description = parsed["description"]
        url = parsed["url"]
        source_col = _coerce_text(row["source_id"] if "source_id" in cols else None)
        source_val = parsed["source_name"] or source_col
        loc = parsed["location"]

        url_for_index = _strip_sensitive_url(url, strip_all_query=True) if url else ""

        text_parts: List[str] = []
        for piece in (
            title,
            description,
            " ".join(tags),
            source_val,
            loc.get("name", "") if loc else "",
            loc.get("label", "") if loc else "",
            url_for_index,
        ):
            p = (piece or "").strip()
            if p and p not in text_parts:
                text_parts.append(p)

        out: Dict[str, Any] = {
            "local_id": local_id,
            "server_id": server_id,
            "type": fav_type,
            "type_name": type_name,
            "title": title,
            "description": description,
            "text": "\n".join(text_parts),
            "url": url,
            "tags": tags,
            "source": source_val,
            "from_user": from_user,
            "from_name": self._resolve_name(from_user),
            "chat": chat,
            "chat_name": self._resolve_name(chat),
            "update_time": update_time,
            "starred": bool(row["star"]) if "star" in cols else False,
            "data_format": parsed["data_format"],
            "file_size": parsed["file_size"],
            "duration": parsed["duration"],
            "full_md5": parsed["full_md5"],
            "msg_id": parsed["msg_id"],
            "location": loc,
            "items": parsed["items"],
            "parse_error": parsed["parse_error"],
        }
        if extra_from_users:
            out["_source_from_users"] = extra_from_users
        if extra_chats:
            out["_source_chats"] = extra_chats
        if parsed["items"]:
            out["_top_titles"] = list(parsed["top_titles"])
            out["_top_descs"] = list(parsed["top_descs"])
            out["_top_urls"] = list(parsed["top_urls"])
        return out

    def _load_filtered_items(
        self,
        type_filter: Optional[Union[int, str]] = None,
        tag: Optional[str] = None,
        since: Optional[int] = None,
        until: Optional[int] = None,
        *, for_export: bool = False,
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        if not self.available():
            return False, []

        resolved_type = self._resolve_type_filter(type_filter)
        if type_filter is not None and type_filter != "" and resolved_type is None:
            return True, []

        try:
            with contextlib.closing(self._connect()) as conn:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table';"
                    ).fetchall()
                }
                if "fav_db_item" not in tables:
                    return True, []

                col_info = conn.execute("PRAGMA table_info(fav_db_item);").fetchall()
                existing_cols = {r[1] for r in col_info}

                where: List[str] = []
                params: List[Any] = []
                if resolved_type is not None and "type" in existing_cols:
                    where.append("type = ?")
                    params.append(resolved_type)
                since_int = _safe_int(since)
                until_int = _safe_int(until)
                if since_int is not None:
                    if since_int > _INT64_MAX:
                        return True, []
                    since_int = max(_INT64_MIN, since_int)
                if until_int is not None:
                    if until_int < _INT64_MIN:
                        return True, []
                    until_int = min(_INT64_MAX, until_int)
                if since_int is not None and "update_time" in existing_cols:
                    where.append("update_time >= ?")
                    params.append(since_int)
                if until_int is not None and "update_time" in existing_cols:
                    where.append("update_time <= ?")
                    params.append(until_int)

                where_sql = (" WHERE " + " AND ".join(where)) if where else ""
                order_col = "update_time DESC, local_id DESC" if "update_time" in existing_cols else "local_id DESC"
                rows = conn.execute(
                    f"SELECT * FROM fav_db_item{where_sql} ORDER BY {order_col};",
                    params,
                ).fetchall()
                tag_map = self._load_tag_map(conn, tables)
                name_id_map = self._load_name_id_map(conn, tables)
                items = [self._row_to_item(row, tag_map, name_id_map) for row in rows]
                if for_export and "content" in existing_cols:
                    # ID-less favorites used the entire pre-normalization item as the watermark.
                    for row, item in zip(rows, items):
                        if not item["local_id"] and _coerce_text(row["content"]).endswith("\0"):
                            item["_legacy_favorite"] = self._row_to_item(row, tag_map, legacy=True)
        except sqlite3.Error as exc:
            logger.debug("Error reading favorite.db: %s", exc)
            return False, []

        if tag:
            needle = tag.strip().lower()
            items = [
                item
                for item in items
                if any(needle in t.lower() for t in item["tags"])
            ]

        return True, items

    def list_favorites(
        self,
        limit: int = 20,
        offset: int = 0,
        type_filter: Optional[Union[int, str]] = None,
        tag: Optional[str] = None,
        since: Optional[int] = None,
        until: Optional[int] = None,
    ) -> Dict[str, Any]:
        """List saved favorites with optional type, tag, and time filtering."""
        limit, offset = normalize_favorites_pagination(limit, offset, max_limit=500)
        available, items = self._load_filtered_items(
            type_filter=type_filter, tag=tag, since=since, until=until
        )
        total = len(items)
        page = items[offset : offset + limit]
        return {
            "schema": "wechat.core.v1",
            "available": available,
            "favorites": page,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(page)) < total,
            "freshness": int(time.time()),
        }

    @staticmethod
    def matches_query(item: Dict[str, Any], query: str) -> bool:
        """Return True if a (possibly privacy-filtered) favorite item matches query."""
        needle = (query or "").strip().lower()
        if not needle:
            return True
        haystack = "\n".join([
            str(item.get("title") or ""),
            str(item.get("description") or ""),
            " ".join(str(t) for t in (item.get("tags") or [])),
            str(item.get("url") or ""),
            str(item.get("source") or ""),
            str(item.get("from_name") or ""),
            str(item.get("chat_name") or ""),
            str(item.get("text") or ""),
        ]).lower()
        return needle in haystack

    def search_favorites(
        self,
        query: str,
        limit: int = 20,
        offset: int = 0,
        type_filter: Optional[Union[int, str]] = None,
        tag: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Search parsed text, titles, descriptions, tags, URLs, and senders in favorites."""
        limit, offset = normalize_favorites_pagination(limit, offset, max_limit=500)
        if not (query or "").strip():
            return self.list_favorites(limit=limit, offset=offset, type_filter=type_filter, tag=tag)

        available, matched = self.query_all(query=query, type_filter=type_filter, tag=tag)
        total = len(matched)
        page = matched[offset : offset + limit]
        return {
            "schema": "wechat.core.v1",
            "available": available,
            "query": query,
            "favorites": page,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(page)) < total,
            "freshness": int(time.time()),
        }

    def get_by_local_id(self, local_id: int) -> Optional[Dict[str, Any]]:
        """Look up a single favorite row by local_id (including multi-source privacy hints)."""
        if not self.available():
            return None
        lid = _safe_int(local_id)
        if lid is None or lid < _INT64_MIN or lid > _INT64_MAX:
            return None
        try:
            with contextlib.closing(self._connect()) as conn:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table';"
                    ).fetchall()
                }
                if "fav_db_item" not in tables:
                    return None
                row = conn.execute(
                    "SELECT * FROM fav_db_item WHERE local_id = ? LIMIT 1;",
                    (lid,),
                ).fetchone()
                if row is None:
                    return None
                tag_map = self._load_tag_map(conn, tables)
                name_id_map = self._load_name_id_map(conn, tables)
                return self._row_to_item(row, tag_map, name_id_map)
        except sqlite3.Error as exc:
            logger.debug("Error looking up favorite local_id=%s: %s", lid, exc)
            return None

    def query_all(
        self,
        query: str = "",
        *,
        type_filter: Optional[Union[int, str]] = None,
        tag: Optional[str] = None,
        since: Optional[int] = None,
        until: Optional[int] = None,
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        """Load and filter all matching favorites in one pass (for privacy filtering + exact paging)."""
        available, items = self._load_filtered_items(
            type_filter=type_filter, tag=tag, since=since, until=until
        )
        return available, [item for item in items if self.matches_query(item, query)]

    def iter_all(self, batch_size: int = 200, *, for_export: bool = False) -> Iterator[Dict[str, Any]]:
        """Yield all favorite items in single pass for indexing."""
        _available, items = self._load_filtered_items(for_export=for_export)
        for item in items:
            yield item

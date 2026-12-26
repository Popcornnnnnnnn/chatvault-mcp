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
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union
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
    "token", "enc_key", "aes_key", "aeskey", "api_key", "apikey",
    "thumb_token", "thumbtoken", "access_token", "accesstoken",
    "refresh_token", "refreshtoken", "id_token", "idtoken",
    "auth_token", "authtoken", "csrf_token", "csrftoken",
    "session_token", "sessiontoken", "auth", "authorization",
    "authkey", "auth_key", "sig", "sign", "signature",
    "cdn_datakey", "cdn_thumbkey", "encfilekey", "wxfilekey", "filekey",
    "pass_ticket", "chksm", "exportkey", "ticket", "secret",
    "client_secret", "clientsecret", "session", "session_id", "sessionid",
    "sid", "uin", "wxuin", "cookie", "password", "passwd",
})
_SENSITIVE_KEY_TOKENS = frozenset({
    "token", "secret", "ticket", "auth", "authkey", "apikey", "aeskey",
    "sig", "sign", "signature", "chksm", "session", "uin", "wxuin",
    "password", "passwd",
})
_CDN_MEDIA_HOST_SUFFIXES = (".qpic.cn", ".qlogo.cn", ".video.qq.com", ".tc.qq.com")
_WECHAT_AUTH_HOST_SUFFIXES = (".weixin.qq.com", ".wechat.com")


def _is_sensitive_query_key(param_name: str, *, host: str = "") -> bool:
    raw = param_name.strip()
    if not raw:
        return False
    low = raw.lower()
    if low == "key" and any(
        host == sfx.lstrip(".") or host.endswith(sfx)
        for sfx in _WECHAT_AUTH_HOST_SUFFIXES
    ):
        return True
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
    "_source_person_ids",
    "_source_names",
    "_outer_sources",
    "_raw_xml",
})


def _is_group_id(val: str) -> bool:
    from chatvault_mcp.privacy import _GROUP_SUFFIXES

    return val.strip().lower().endswith(_GROUP_SUFFIXES)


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
            if not _is_sensitive_query_key(k, host=host)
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
        "outer_person_ids": [],
        "outer_chat_ids": [],
        "outer_source_name": "",
        "location": None,
        "inline_tags": [],
        "items": [],
        "raw_xml": "",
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
        return result

    result["raw_xml"] = xml_body
    try:
        root = safe_xml_fromstring(xml_body, max_bytes=MAX_MESSAGE_XML_BYTES)
    except (ET.ParseError, expat.ExpatError, ValueError, RecursionError):
        result["parse_error"] = True
        return result

    titles: List[str] = []
    descs: List[str] = []
    urls: List[str] = []
    inline_tags: List[str] = []

    def _add_unique(target: List[str], val: Optional[str]) -> None:
        text = (val or "").strip()
        if text and text not in target:
            target.append(text)

    for tag in ("title", "datatitle", "pagetitle", "poiname"):
        for el in root.iter(tag):
            _add_unique(titles, el.text)

    for tag in ("desc", "datadesc", "pagedesc", "label"):
        for el in root.iter(tag):
            _add_unique(descs, el.text)

    for tag in ("link", "stream_weburl"):
        for el in root.iter(tag):
            cleaned = _strip_sensitive_url(
                el.text or "", strip_all_query=(tag == "stream_weburl")
            )
            _add_unique(urls, cleaned)

    for el in root.findall(".//taglist/tag"):
        _add_unique(inline_tags, el.text)

    def _iter_outside_datalist(node: ET.Element) -> Iterator[ET.Element]:
        for child in node:
            if child.tag == "datalist":
                continue
            yield child
            yield from _iter_outside_datalist(child)

    outer_people: List[str] = []
    outer_chats: List[str] = []
    for el in _iter_outside_datalist(root):
        val = (el.text or "").strip()
        if not val:
            continue
        if el.tag == "srcdisplayname" and not result["outer_source_name"]:
            result["outer_source_name"] = val
        elif el.tag in ("fromusr", "realchatname"):
            _add_unique(outer_chats if _is_group_id(val) else outer_people, val)
        elif el.tag == "tousr" and _is_group_id(val):
            _add_unique(outer_chats, val)
        elif el.tag in ("msgid", "fromnewmsgid") and not result["msg_id"]:
            result["msg_id"] = val

    def _first_text(node: ET.Element, *paths: str) -> str:
        for path in paths:
            val = (node.findtext(path) or "").strip()
            if val:
                return val
        return ""

    result["outer_person_ids"] = outer_people
    result["outer_chat_ids"] = outer_chats
    result["source_name"] = result["outer_source_name"] or _first_text(root, ".//srcdisplayname")
    result["from_user"] = (outer_people[0] if outer_people else "") or next(
        (v for t in ("fromusr", "realchatname") for el in root.iter(t) if (v := (el.text or "").strip()) and not _is_group_id(v)),
        "",
    )
    result["chat"] = (outer_chats[0] if outer_chats else "") or next(
        (v for t in ("fromusr", "tousr", "realchatname") for el in root.iter(t) if (v := (el.text or "").strip()) and _is_group_id(v)),
        "",
    )
    result["msg_id"] = result["msg_id"] or _first_text(root, ".//msgid", ".//fromnewmsgid")
    result["data_format"] = _first_text(root, ".//datafmt")
    if (size_el := root.find(".//fullsize")) is not None:
        result["file_size"] = _safe_int(size_el.text)
    result["duration"] = next(
        (d for el in (*root.findall(".//datalist/dataitem/duration"), *root.findall(".//duration"))
         if (d := _safe_int(el.text)) is not None and d > 0),
        None,
    )
    result["full_md5"] = _first_text(root, ".//fullmd5")
    if (loc_el := root.find(".//locitem")) is not None:
        loc = {k: (loc_el.findtext(t) or "").strip() for k, t in (("name", "poiname"), ("label", "label"), ("lat", "lat"), ("lng", "lng"))}
        if loc["name"] or loc["label"] or (loc["lat"] and loc["lng"]):
            result["location"] = loc

    result["title"] = titles[0] if titles else ""
    desc_parts = [d for d in descs if d != result["title"]]
    if len(titles) > 1:
        extra_titles = [t for t in titles[1:] if t not in desc_parts]
        desc_parts = extra_titles + desc_parts
    result["description"] = " | ".join(desc_parts) if len(desc_parts) > 1 else (desc_parts[0] if desc_parts else "")
    result["url"] = urls[0] if urls else ""
    result["inline_tags"] = inline_tags
    result["items"] = _parse_record_items(root)
    return result


def _parse_record_items(root: ET.Element) -> List[Dict[str, Any]]:
    """Project individual entries from a parsed or privacy-checked record."""
    from chatvault_mcp.privacy import _forward_sources

    sub_items: List[Dict[str, Any]] = []
    for di in root.findall(".//datalist/dataitem"):
        item_title = (di.findtext("datatitle") or di.attrib.get("title") or "").strip()
        item_desc = (di.findtext("datadesc") or "").strip()
        item_fmt = (di.findtext("datafmt") or "").strip()
        item_md5 = (di.findtext("fullmd5") or "").strip()
        item_type = (di.attrib.get("datatype") or "").strip()
        item_size = _safe_int(di.findtext("fullsize"))
        item_dur = _safe_int(di.findtext("duration"))
        item_dur = item_dur if (item_dur is not None and item_dur > 0) else None
        item_url = next(
            (u for p, sq in (("link", False), ("weburlitem/link", False), ("stream_weburl", True), ("weburlitem/stream_weburl", True))
             if (raw_u := (di.findtext(p) or "").strip()) and (u := _strip_sensitive_url(raw_u, strip_all_query=sq))),
            "",
        )
        raw_people, raw_rooms, raw_names = _forward_sources(di)
        di_person_ids: List[str] = []
        di_chat_ids: List[str] = []
        for raw_id in (*raw_people, *raw_rooms):
            target = di_chat_ids if _is_group_id(raw_id) else di_person_ids
            if raw_id and raw_id not in target:
                target.append(raw_id)
        for parent in (di, *di.findall("dataitemsource")):
            for el in parent.findall("tousr"):
                if (tv := (el.text or "").strip()) and _is_group_id(tv) and tv not in di_chat_ids:
                    di_chat_ids.append(tv)
        di_names = list(dict.fromkeys(raw_names))
        if any((item_title, item_desc, item_fmt, item_md5, item_type, item_size is not None, item_dur is not None, item_url, di_person_ids, di_chat_ids, di_names)):
            entry: Dict[str, Any] = {"title": item_title, "description": item_desc, "data_format": item_fmt, "full_md5": item_md5}
            for k, v in (("data_type", item_type), ("url", item_url)):
                if v:
                    entry[k] = v
            if item_size is not None:
                entry["file_size"] = item_size
            if item_dur is not None:
                entry["duration"] = item_dur
            if di_person_ids:
                entry["from_user"], entry["_source_person_ids"] = di_person_ids[0], di_person_ids
            if di_names:
                entry["source_name"], entry["_source_names"] = di_names[0], di_names
            if di_chat_ids:
                entry["chat"], entry["_source_chats"] = di_chat_ids[0], di_chat_ids
            sub_items.append(entry)

    return sub_items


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

        def _col_or_n2i(col: str, id_col: str) -> Tuple[str, str]:
            direct = _coerce_text(row[col] if col in cols else None).strip()
            mapped = ""
            if name_id_map and id_col in cols and (rid := _safe_int(row[id_col])) is not None:
                mapped = name_id_map.get(rid, "")
            return direct, mapped

        outer_people: List[str] = []
        outer_chats: List[str] = []
        for cand in (*_col_or_n2i("fromusr", "fromusr_id"), *_col_or_n2i("realchatname", "realchatname_id")):
            if cand:
                target = outer_chats if _is_group_id(cand) else outer_people
                if cand not in target:
                    target.append(cand)
        for cand in _col_or_n2i("tousr", "tousr_id"):
            if cand and _is_group_id(cand) and cand not in outer_chats:
                outer_chats.append(cand)
        for cand in parsed["outer_person_ids"]:
            if cand and cand not in outer_people:
                outer_people.append(cand)
        for cand in parsed["outer_chat_ids"]:
            if cand and cand not in outer_chats:
                outer_chats.append(cand)

        outer_from = outer_people[0] if outer_people else ""
        outer_chat = outer_chats[0] if outer_chats else ""
        from_user = outer_from or (parsed["from_user"] or "")
        chat = outer_chat or (parsed["chat"] or "")
        extra_from_users = [v for v in outer_people if v != from_user]
        extra_chats = [v for v in outer_chats if v != chat]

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
        if fav_type in (14, 17):
            out["_outer_sources"] = {
                "from_user": outer_from,
                "chat": outer_chat,
                "source_name": parsed["outer_source_name"],
            }
            if parsed["raw_xml"]:
                out["_raw_xml"] = parsed["raw_xml"]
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

    def _page_envelope(
        self, available: bool, items: List[Dict[str, Any]], limit: int, offset: int, query: Optional[str] = None
    ) -> Dict[str, Any]:
        limit = max(1, min(_safe_int(limit, 20) or 20, 500))
        offset = max(0, _safe_int(offset, 0) or 0)
        total = len(items)
        page = items[offset : offset + limit]
        out: Dict[str, Any] = {
            "schema": "wechat.core.v1",
            "available": available,
            "favorites": page,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(page)) < total,
            "freshness": int(time.time()),
        }
        if query is not None:
            out["query"] = query
        return out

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
        return self._page_envelope(available, items, limit, offset)

    @staticmethod
    def matches_query(item: Dict[str, Any], query: str) -> bool:
        """Return True if a (possibly privacy-filtered) favorite item matches query."""
        needle = (query or "").strip().lower()
        if not needle:
            return True
        haystack = "\n".join(
            [
                str(item.get(k) or "")
                for k in ("title", "description", "url", "source", "from_name", "chat_name", "text")
            ]
            + [" ".join(str(t) for t in (item.get("tags") or ()))]
        ).lower()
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
        return self._page_envelope(available, matched, limit, offset, query=query)

    @contextlib.contextmanager
    def open_lookup(self) -> Iterator[Callable[[Sequence[int]], Dict[int, Dict[str, Any]]]]:
        """Open one read-only connection for bounded chunked local_id lookups."""
        if not self.available():
            yield lambda _ids: {}
            return
        try:
            with contextlib.closing(self._connect()) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
                if "fav_db_item" not in tables:
                    yield lambda _ids: {}
                    return
                tag_map = self._load_tag_map(conn, tables)
                name_id_map = self._load_name_id_map(conn, tables)

                def _fetch(ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
                    valid = [lid for raw in ids if (lid := _safe_int(raw)) is not None and _INT64_MIN <= lid <= _INT64_MAX]
                    out: Dict[int, Dict[str, Any]] = {}
                    for i in range(0, len(valid), 500):
                        chunk = valid[i : i + 500]
                        qs = ",".join("?" for _ in chunk)
                        for row in conn.execute(f"SELECT * FROM fav_db_item WHERE local_id IN ({qs});", chunk):
                            item = self._row_to_item(row, tag_map, name_id_map)
                            out[int(item["local_id"])] = item
                    return out

                yield _fetch
        except sqlite3.Error as exc:
            logger.debug("Error opening favorite lookup: %s", exc)
            yield lambda _ids: {}

    def get_by_local_id(self, local_id: int) -> Optional[Dict[str, Any]]:
        """Look up a single favorite row by local_id (including multi-source privacy hints)."""
        lid = _safe_int(local_id)
        if lid is None:
            return None
        with self.open_lookup() as fetch:
            return fetch([lid]).get(lid)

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

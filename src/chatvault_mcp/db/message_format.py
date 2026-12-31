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

"""Agent-first message formatting, XML summarization, and match snippet extraction."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from chatvault_mcp.db.doc_parser import safe_xml_fromstring

from chatvault_mcp.db.decompress import clean_content
from chatvault_mcp.db.emoticons import _extract_recorditem, _sanitize_pagepath
from chatvault_mcp.db.favorites import _strip_sensitive_url
from chatvault_mcp.privacy import (
    CardPreview, ForwardPreview, MiniProgramPreview, NoticePreview, QuotePreview,
    _is_forward, is_forward_message, is_regular_message_shard, mini_program_sources,
)

_MAX_XML_CHARS = 65536
_UNSAFE_XML_DECL_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_GROUP_PREFIX_STRICT_RE = re.compile(r"^([A-Za-z0-9_@.-]+):\r?\n(.*)$", re.DOTALL)
_WXID_LINE_PREFIX_RE = re.compile(r"^wxid_[A-Za-z0-9_-]+:\r?\n(.*)$", re.DOTALL)
_CUSTOM_LINK_TAG_RE = re.compile(r"<_wc_custom_link_[^>]*>(.*?)</_wc_custom_link_>", re.DOTALL)
_XML_TAG_RE = re.compile(r"<[^>]+>")
_SENSITIVE_ATTR_RE = re.compile(
    r"\b(?:aeskey|cdnmidimgurl|cdnthumburl|cdnbigimgurl|cdnfileurl|authkey|tpauthkey)\b",
    re.IGNORECASE,
)
_WEIXIN_ARTICLE_KEEP_PARAMS = ("__biz", "mid", "idx", "sn")


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _optional_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def normalize_server_id_str(val: Any) -> Optional[str]:
    """Normalize a positive WeChat server_id into a canonical decimal string (preserving 64-bit precision)."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return str(val) if val > 0 else None
    text = str(val).strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    parsed = int(text)
    return str(parsed) if parsed > 0 else None


def extract_reply_to_server_id(
    content: Any, *, sender_wxid: Optional[str] = None
) -> Optional[str]:
    """Extract normalized decimal-string ``<refermsg><svrid>`` from appmsg XML without altering raw text."""
    if not content:
        return None
    raw = clean_content(content)
    if "<refermsg" not in raw.lower():
        return None
    body = strip_group_sender_prefix(raw, sender_wxid=sender_wxid)
    root = _safe_parse_xml(body)
    if root is None:
        return None
    appmsg = root.find("appmsg") if root.tag != "appmsg" else root
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    refermsg = appmsg.find("refermsg") if appmsg is not None else root.find(".//refermsg")
    if refermsg is None:
        return None
    return normalize_server_id_str(_findtext_any(refermsg, "svrid"))


def extract_app_type(
    content: Any, sub_type: int = 0, *, sender_wxid: Optional[str] = None
) -> int:
    """Extract WeChat appmsg ``<type>`` from sub_type or XML payload safely."""
    if sub_type and not isinstance(sub_type, bool):
        try:
            st = int(sub_type)
            if st > 0:
                return st
        except (TypeError, ValueError):
            pass
    if not content:
        return 0
    raw = clean_content(content)
    if "<appmsg" not in raw.lower():
        return 0
    body = strip_group_sender_prefix(raw, sender_wxid=sender_wxid)
    root = _safe_parse_xml(body)
    if root is None:
        return 0
    appmsg = root.find("appmsg") if root.tag != "appmsg" else root
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    if appmsg is None:
        return 0
    return _safe_int(appmsg.findtext("type"), 0)


def _human_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return text[:max_chars] + f"... [truncated {omitted} chars]"


def _safe_parse_xml(raw: str) -> Optional[ET.Element]:
    """Safely parse bounded XML content, rejecting XXE/DTD declarations."""
    if not raw or len(raw) > _MAX_XML_CHARS:
        return None
    if _UNSAFE_XML_DECL_RE.search(raw):
        return None
    idx = raw.find("<")
    if idx < 0:
        return None
    # WCDB can retain the terminating NUL after a complete XML document.
    snippet = clean_content(raw[idx:].strip())
    if not snippet.startswith("<"):
        return None
    try:
        return safe_xml_fromstring(snippet, max_bytes=_MAX_XML_CHARS * 4)
    except (ET.ParseError, expat.ExpatError, ValueError, RecursionError):
        return None


def strip_group_sender_prefix(content: str, sender_wxid: Optional[str] = None) -> str:
    """Strip leading group chatroom '<wxid>:\\n' prefix when present."""
    if not isinstance(content, str) or not content:
        return "" if content is None else str(content)
    if sender_wxid:
        for sep in (f"{sender_wxid}:\n", f"{sender_wxid}:\r\n"):
            if content.startswith(sep):
                return content[len(sep) :]
    m_wxid = _WXID_LINE_PREFIX_RE.match(content)
    if m_wxid:
        return m_wxid.group(1)
    m = _GROUP_PREFIX_STRICT_RE.match(content)
    if m and m.group(2).lstrip().startswith("<"):
        return m.group(2)
    return content


def extract_video_sender(content: str) -> str:
    """Recover the video sender only from the outer message envelope."""
    root = _safe_parse_xml(strip_group_sender_prefix(content))
    if root is None or root.tag != "msg":
        return ""
    video = root.find("videomsg")
    sender = video.get("fromusername", "") if video is not None else ""
    return sender if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}(?:@openim)?", sender) else ""


def _findtext_any(el: ET.Element, *paths: str) -> str:
    for path in paths:
        val = el.findtext(path)
        if val and val.strip():
            return val.strip()
    return ""


def _safe_http_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    low = cleaned.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return ""
    try:
        parts = urlsplit(cleaned)
        host = (parts.hostname or "").lower()
        if not host:
            return ""
        try:
            port = parts.port
        except ValueError:
            return ""
        host_fmt = f"[{host}]" if ":" in host else host
        authority = f"{host_fmt}:{port}" if port is not None else host_fmt
        if host == "mp.weixin.qq.com":
            kept = [
                (k, v)
                for k, v in parse_qsl(parts.query, keep_blank_values=False)
                if k in _WEIXIN_ARTICLE_KEEP_PARAMS
            ]
            return urlunsplit((parts.scheme.lower(), authority, parts.path, urlencode(kept), ""))
        sanitized = urlunsplit((parts.scheme.lower(), authority, parts.path, parts.query, ""))
        return _strip_sensitive_url(sanitized)
    except Exception:
        return ""


def _clean_sysmsg(body: str, root: Optional[ET.Element]) -> str:
    if root is not None:
        repl = _findtext_any(root, ".//replacemsg", "replacemsg")
        if repl:
            cleaned = _CUSTOM_LINK_TAG_RE.sub(r"\1", repl)
            cleaned = _XML_TAG_RE.sub("", cleaned).strip()
            if cleaned and not ("<" in body and _SENSITIVE_ATTR_RE.search(cleaned)):
                return cleaned
    cleaned = _CUSTOM_LINK_TAG_RE.sub(r"\1", body)
    cleaned = _XML_TAG_RE.sub("", cleaned).strip()
    if not cleaned or ("<" in body and _SENSITIVE_ATTR_RE.search(cleaned)):
        return "[系统消息]"
    return cleaned


_TRANSFER_SUBTYPE_LABELS: Dict[int, str] = {
    1: "待收款",
    2: "转账中",
    3: "已收款",
    4: "已退还",
    5: "待对方收款",
    7: "已过期退还",
    8: "已收款",
}


def forwarded_items(root: ET.Element) -> list[Dict[str, Any]]:
    """Project only the checked record, bounding compact item expansion across nested records."""
    app = root if root.tag == "appmsg" else root.find("appmsg")
    record = app.find("recorditem") if app is not None else None
    if record is None:
        return []
    items, error = _extract_recorditem(record)
    if error:
        return []
    remaining = 100

    def bound(rows: list) -> bool:
        nonlocal remaining
        remaining -= len(rows)
        if remaining < 0:
            return False
        for item in rows:
            for key, value in item.items():
                if isinstance(value, str):
                    item[key] = _truncate_text(value, 1200)
                elif key == "items" and not bound(value):
                    return False
        return True

    return items if bound(items) else []


def _summarize_forwarded_items(items: list[Dict[str, Any]], *, max_preview: int = 5) -> str:
    snippets: list[str] = []
    for it in items[:max_preview]:
        sender = str(it.get("sender") or "").strip()
        body = str(it.get("text") or it.get("title") or "").strip()
        if not body:
            tname = str(it.get("type_name") or "").strip()
            body = f"[{tname}]" if tname else ""
        body = " ".join(body.split())
        if len(body) > 60:
            body = body[:60] + "…"
        if sender and body:
            snippets.append(f"{sender}: {body}")
        elif body:
            snippets.append(body)
    if not snippets:
        return ""
    more = f" 等共{len(items)}条" if len(items) > max_preview else f" (共{len(items)}条)"
    return " / ".join(snippets) + more


def _format_mmreader_template(
    appmsg: ET.Element,
    mmreader: ET.Element,
    title: str,
    des: str,
) -> Optional[Dict[str, Any]]:
    """Parse service account / payment mmreader template_header and template_detail cards."""
    td = mmreader.find("template_detail")
    th = mmreader.find("template_header")
    if td is None and th is None:
        return None

    header: Dict[str, Any] = {}
    if th is not None:
        h_title = _findtext_any(th, "title")
        h_display = _findtext_any(th, "display_name")
        h_first = _findtext_any(th, "first_data")
        h_desc = _findtext_any(th, "display_name_desc")
        h_pub = _optional_int(th.findtext("pub_time"))
        if h_title:
            header["title"] = h_title
        if h_display:
            header["display_name"] = h_display
        if h_first:
            header["first_data"] = h_first
        if h_desc:
            header["display_name_desc"] = h_desc
        if h_pub:
            header["pub_time"] = h_pub

    topline_dict: Optional[Dict[str, str]] = None
    lines_list: list[Dict[str, str]] = []
    fields: Dict[str, str] = {}
    actions: list[Dict[str, str]] = []
    text_content = ""

    if td is not None:
        text_content = _findtext_any(td, "text_content")
        topline = td.find("line_content/topline")
        if topline is not None:
            tk = _findtext_any(topline, "key/word", "key")
            tv = _findtext_any(topline, "value/word", "value")
            if tk or tv:
                topline_dict = {"key": tk, "value": tv}
                if tk and tv:
                    fields[tk] = tv

        for line in td.findall("line_content/lines/line"):
            lk = _findtext_any(line, "key/word", "key")
            lv = _findtext_any(line, "value/word", "value")
            if not lk and not lv:
                continue
            lines_list.append({"key": lk, "value": lv})
            if lk and lv and lk not in fields:
                fields[lk] = lv

        for op in td.findall("opitems/opitem"):
            word = _findtext_any(op, "word")
            hint = _findtext_any(op, "hint_word")
            op_url = _safe_http_url(_findtext_any(op, "url"))
            weapp_user = _findtext_any(op, "weapp_username")
            weapp_path = _findtext_any(op, "weapp_path")
            if not (word or hint or op_url or weapp_user):
                continue
            act: Dict[str, str] = {}
            if word:
                act["word"] = word
            if hint:
                act["hint"] = hint
            if op_url:
                act["url"] = op_url
            if weapp_user:
                act["weapp_username"] = weapp_user
            if weapp_path:
                act["weapp_path"] = re.split(r"[?#]", weapp_path, maxsplit=1)[0]
            actions.append(act)

    card_title = header.get("title") or title or _findtext_any(mmreader, "category/item/title") or des
    if not (card_title or header or topline_dict or lines_list or actions or text_content):
        return None

    template_fields: Dict[str, Any] = {}
    if header:
        template_fields["header"] = header
    if topline_dict:
        template_fields["topline"] = topline_dict
    if lines_list:
        template_fields["lines"] = lines_list
    if fields:
        template_fields["fields"] = fields
    if actions:
        template_fields["actions"] = actions
    if text_content and not lines_list and not topline_dict:
        template_fields["text_content"] = text_content

    parts: list[str] = []
    label = f"[模板消息] {card_title}" if card_title else "[模板消息]"
    if header.get("display_name") and header["display_name"] not in label:
        label = (
            f"[模板消息:{header['display_name']}] {card_title}"
            if card_title
            else f"[模板消息:{header['display_name']}]"
        )
    parts.append(label)

    if header.get("first_data"):
        parts.append(" ".join(header["first_data"].split()))

    if topline_dict:
        tk, tv = topline_dict.get("key", ""), topline_dict.get("value", "")
        if tk and tv:
            parts.append(f"{tk}: {tv}")
        elif tv or tk:
            parts.append(tv or tk)

    for ln in lines_list:
        lk, lv = ln.get("key", ""), ln.get("value", "")
        if lk and lv:
            parts.append(f"{lk}: {lv}")
        elif lv or lk:
            parts.append(lv or lk)

    if not topline_dict and not lines_list:
        fallback_body = text_content or (des if des and des != card_title else "")
        if fallback_body:
            parts.append(" ".join(fallback_body.split()))

    if actions:
        act_words = [
            f"{a['word']}({a['hint']})" if a.get("word") and a.get("hint") else (a.get("word") or a.get("hint") or "")
            for a in actions
        ]
        act_words = [w for w in act_words if w]
        if act_words:
            parts.append("操作: " + ", ".join(act_words))

    summary_text = " | ".join(parts)
    out: Dict[str, Any] = {
        "text": summary_text,
        "kind": "template_card",
        "is_compact_summary": True,
        "template_fields": template_fields,
    }
    if card_title:
        out["title"] = card_title
    card_url = _safe_http_url(_findtext_any(appmsg, "url", "lowurl"))
    if card_url:
        out["url"] = card_url
    return out


def _extract_mmreader_articles(mmreader: ET.Element) -> list[Dict[str, Any]]:
    """Extract all articles from mmreader/category/item with sanitized URLs."""
    articles: list[Dict[str, Any]] = []
    for item in mmreader.findall("category/item"):
        art_title = _findtext_any(item, "title", "text_title")
        art_url = _safe_http_url(_findtext_any(item, "url", "shorturl", "longurl"))
        art_digest = _findtext_any(item, "digest", "summary")
        art_author = _findtext_any(item, "author")
        art_pub = _optional_int(item.findtext("pub_time"))
        if not (art_title or art_url):
            continue
        entry: Dict[str, Any] = {}
        if art_title:
            entry["title"] = art_title
        if art_url:
            entry["url"] = art_url
        if art_digest:
            entry["digest"] = art_digest
        if art_author:
            entry["author"] = art_author
        if art_pub:
            entry["pub_time"] = art_pub
        articles.append(entry)
    return articles


def _format_appmsg(
    body: str,
    root: Optional[ET.Element],
    sub_type: int,
    *,
    max_chars: int,
    depth: int,
    shard: Optional[str],
) -> Dict[str, Any]:
    if root is None:
        if len(body) > _MAX_XML_CHARS or _UNSAFE_XML_DECL_RE.search(body):
            return {"text": "[应用消息]", "kind": "appmsg", "is_compact_summary": True}
        title_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", body, re.DOTALL)
        des_m = re.search(r"<des>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</des>", body, re.DOTALL)
        fallback_title = (title_m.group(1).strip() if title_m else "") or (
            des_m.group(1).strip() if des_m else ""
        )
        if not fallback_title or "<" in fallback_title or _SENSITIVE_ATTR_RE.search(fallback_title):
            text = "[应用消息]"
        else:
            text = f"[应用消息] {_truncate_text(fallback_title, max_chars)}"
        return {"text": text, "kind": "appmsg", "is_compact_summary": True}

    appmsg = root.find("appmsg") if root.tag != "appmsg" else root
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    if appmsg is None:
        title = _findtext_any(root, ".//title", ".//des")
        text = f"[应用消息] {_truncate_text(title, max_chars)}" if title else "[应用消息]"
        return {"text": text, "kind": "appmsg", "is_compact_summary": True}

    app_type = _safe_int(appmsg.findtext("type"), sub_type or 0)
    title = _findtext_any(appmsg, "title")
    des = _findtext_any(appmsg, "des")
    refermsg = appmsg.find("refermsg")

    # 0. Service account / WeChat Pay mmreader cards: article lists and mini programs
    # take precedence over template_header/template_detail, which are only a fallback.
    mmreader = None if is_regular_message_shard(shard) else appmsg.find("mmreader")
    if mmreader is not None and refermsg is None and app_type not in (19, 57, 62) and not _is_forward(root):
        articles = _extract_mmreader_articles(mmreader)
        if articles:
            first = articles[0]
            fallback_url = _safe_http_url(_findtext_any(appmsg, "url", "lowurl"))
            if len(articles) > 1:
                entries_text = []
                for idx, art in enumerate(articles, start=1):
                    t = art.get("title") or art.get("url") or "文章"
                    u = art.get("url")
                    entries_text.append(f"{idx}. {t} ({u})" if u else f"{idx}. {t}")
                summary_text = f"[图文 x{len(articles)}] " + " | ".join(entries_text)
            else:
                art_title = first.get("title") or title or des or first.get("url") or "文章"
                art_url = first.get("url") or fallback_url
                art_des = first.get("digest") or des
                parts = [f"[图文] {art_title}"]
                if art_des and art_des != art_title:
                    parts.append(f" — {_truncate_text(' '.join(art_des.split()), 120)}")
                if art_url:
                    parts.append(f" ({art_url})")
                summary_text = _truncate_text("".join(parts), max_chars)
            out: Dict[str, Any] = {
                "text": summary_text,
                "kind": "article_list",
                "is_compact_summary": True,
                "articles": articles,
            }
            first_title = first.get("title") or title
            first_url = first.get("url") or (fallback_url if len(articles) == 1 else "")
            if first_title:
                out["title"] = first_title
            if first_url:
                out["url"] = first_url
            return out
        has_weappinfo = appmsg.find("weappinfo") is not None
        if app_type not in (33, 36) and not has_weappinfo:
            tpl = _format_mmreader_template(appmsg, mmreader, title, des)
            if tpl is not None:
                return tpl

    # 1. Quoted reply (never expose raw fromusr/chatusr wxid when displayname is absent)
    if app_type == 57 or refermsg is not None:
        # When already inside a quoted message (depth >= 1), return only that message's
        # own reply text instead of re-inlining a 3rd-party grand-quoted <refermsg>.
        if depth >= 1:
            body_title = _truncate_text(title, max_chars) if title else "[引用消息]"
            return {
                "text": body_title,
                "kind": "quote_reply",
                "is_compact_summary": True,
            }
        q_fromusr = _findtext_any(refermsg, "fromusr") if refermsg is not None else ""
        q_chatusr = _findtext_any(refermsg, "chatusr") if refermsg is not None else ""
        q_sender_wxid = q_chatusr or q_fromusr
        q_sender = _findtext_any(refermsg, "displayname") if refermsg is not None else ""
        q_raw = _findtext_any(refermsg, "content") if refermsg is not None else ""
        q_type = _optional_int(refermsg.findtext("type")) if refermsg is not None else None
        q_svrid_raw = _findtext_any(refermsg, "svrid") if refermsg is not None else ""
        q_svrid = _optional_int(q_svrid_raw)
        q_svrid_str = normalize_server_id_str(q_svrid_raw)
        q_snippet = ""
        if q_raw:
            if depth < 2:
                q_fmt = format_message_for_agent(
                    q_raw,
                    q_type or 1,
                    max_chars=160,
                    shard=shard,
                    _depth=depth + 1,
                )
                q_snippet = " ".join(q_fmt["text"].split())
            else:
                q_snippet = " ".join(_XML_TAG_RE.sub("", q_raw).split())
            q_snippet = _truncate_text(q_snippet, 160)

        head = f"[回复 {q_sender}: {q_snippet}]" if q_sender and q_snippet else (
            f"[回复 {q_sender}]" if q_sender else (f"[回复: {q_snippet}]" if q_snippet else "[回复]")
        )
        body_title = _truncate_text(title, max_chars) if title else ""
        text = f"{head} {body_title}".strip()
        quoted_meta: Dict[str, Any] = {
            "sender": q_sender,
            "content": q_snippet,
            "server_id": q_svrid,
            "type": q_type,
        }
        if q_svrid_str:
            quoted_meta["server_id_str"] = q_svrid_str
        if q_sender_wxid:
            quoted_meta["sender_wxid"] = q_sender_wxid
        out: Dict[str, Any] = {
            "text": _truncate_text(text, max_chars),
            "kind": "quote_reply",
            "is_compact_summary": True,
            "quoted": quoted_meta,
        }
        if q_svrid_str:
            out["reply_to_server_id"] = q_svrid_str
        return out

    if app_type in (8, 53, 62, 87):
        kind, prefix = {
            8: ("sticker", "[表情]"),
            53: ("solitaire", "[接龙]"),
            62: ("pat", "[拍一拍]"),
            87: ("group_announcement", "[群公告]"),
        }[app_type]
        candidates = [title, des]
        if app_type == 87:
            text_ann = _findtext_any(appmsg, "textannouncement")
            if text_ann:
                candidates.insert(0, text_ann)
            record = _safe_parse_xml(_findtext_any(appmsg, "announcement"))
            if record is not None:
                candidates.insert(0, _findtext_any(record, ".//dataitem[@datatype='1']/datadesc"))

        detail = ""
        for label in candidates:
            if not label or label == prefix or _SENSITIVE_ATTR_RE.search(label):
                continue
            # Announcements also use angle brackets around Chinese headings.
            if re.search(r"<[A-Za-z/!?_][^>]*>", label):
                continue
            if app_type == 8 and re.search(r"(?i)\.gif$|^[a-f0-9]{32,}$", label):
                continue
            if app_type == 62 and re.search(r"(?i)wxid_|@chatroom|\$\{|\{\{", label):
                continue
            detail = label
            break
        out: Dict[str, Any] = {
            "text": _truncate_text(f"{prefix} {detail}".strip(), max_chars),
            "kind": kind,
            "is_compact_summary": True,
        }
        if app_type == 87:
            ann_id = _findtext_any(appmsg, "announcement_id")
            ann_meta: Dict[str, str] = {}
            if detail:
                ann_meta["text"] = detail
            if ann_id:
                ann_meta["announcement_id"] = ann_id
            if ann_meta:
                out["announcement"] = ann_meta
        elif app_type == 62:
            patinfo = appmsg.find("patinfo")
            if patinfo is not None:
                pat_suffix = _findtext_any(patinfo, "patsuffix")
                if pat_suffix and not re.search(r"(?i)wxid_|@chatroom|\$\{|\{\{", pat_suffix):
                    out["pat"] = {"suffix": pat_suffix}
        return out

    # 2. File attachment
    if app_type == 6:
        file_name = title or _findtext_any(appmsg, "appattach/title") or "未命名文件"
        file_size = _safe_int(appmsg.findtext("appattach/totallen"), 0)
        size_str = _human_size(file_size)
        text = f"[文件] {file_name} ({size_str})" if size_str else f"[文件] {file_name}"
        out: Dict[str, Any] = {
            "text": _truncate_text(text, max_chars),
            "kind": "file",
            "is_compact_summary": True,
            "file_name": file_name,
        }
        if file_size > 0:
            out["file_size"] = file_size
        return out

    if app_type == 3:
        label = " — ".join(part for part in (title, des) if part)
        return {
            "text": _truncate_text(f"[音乐] {label}".strip(), max_chars),
            "kind": "music",
            "is_compact_summary": True,
        }

    if app_type in (51, 63) or appmsg.find("finderFeed") is not None or appmsg.find("finderLive") is not None:
        live = app_type == 63 or appmsg.find("finderLive") is not None
        node = "finderLive" if live else "finderFeed"
        label = title or _findtext_any(appmsg, f"{node}/desc", f"{node}/nickname") or des
        prefix = "[视频号直播]" if live else "[视频号]"
        return {
            "text": _truncate_text(f"{prefix} {label}".strip(), max_chars),
            "kind": "channels_live" if live else "channels_video",
            "is_compact_summary": True,
        }

    # 3. Link / Article
    if app_type in (4, 5):
        safe_url = _safe_http_url(_findtext_any(appmsg, "url", "lowurl"))
        label = title or des or safe_url or "链接"
        parts = [f"[链接] {label}"]
        if des and des != label:
            parts.append(f" — {_truncate_text(' '.join(des.split()), 120)}")
        if safe_url:
            parts.append(f" ({safe_url})")
        out = {
            "text": _truncate_text("".join(parts), max_chars),
            "kind": "link",
            "is_compact_summary": True,
        }
        if title:
            out["title"] = title
        if safe_url:
            out["url"] = safe_url
        return out

    # 4. Mini-program
    if app_type in (33, 36) or appmsg.find("weappinfo") is not None:
        weapp = appmsg.find("weappinfo")
        app_name = _findtext_any(appmsg, "weappinfo/sourcedisplayname", "sourcedisplayname", "appname")
        weapp_appid = _findtext_any(weapp, "appid") if weapp is not None else ""
        weapp_pagepath = _sanitize_pagepath(_findtext_any(weapp, "pagepath") if weapp is not None else "")
        weapp_username = _findtext_any(weapp, "username") if weapp is not None else ""
        label = title or des or "小程序"
        prefix = f"[小程序:{app_name}]" if app_name else "[小程序]"
        out = {
            "text": _truncate_text(f"{prefix} {label}", max_chars),
            "kind": "mini_program",
            "is_compact_summary": True,
        }
        if title:
            out["title"] = title
        if app_name:
            out["app_name"] = app_name
        mp_meta: Dict[str, str] = {}
        if app_name:
            mp_meta["app_name"] = app_name
        if weapp_appid:
            mp_meta["appid"] = weapp_appid
        if weapp_pagepath:
            mp_meta["pagepath"] = weapp_pagepath
        if weapp_username:
            mp_meta["username"] = weapp_username
        if mp_meta:
            out["mini_program"] = mp_meta
        return out

    # 5. Merged forward chat history
    if app_type == 19:
        label = title or "聊天记录"
        items = forwarded_items(appmsg)
        if items:
            preview = _summarize_forwarded_items(items)
            text = f"[聊天记录] {label} — {preview}" if preview else f"[聊天记录] {label} (共{len(items)}条)"
        else:
            summary = f" ({_truncate_text(' '.join(des.split()), 140)})" if des and des != label else ""
            text = f"[聊天记录] {label}{summary}"
        out = {
            "text": _truncate_text(text, max_chars),
            "kind": "merged_forward",
            "is_compact_summary": True,
        }
        if title:
            out["title"] = title
        if items:
            out["forwarded_items"] = items
            out["item_count"] = len(items)
        return out

    # 6. Transfer / Red packet
    if app_type in (2000, 2001):
        wcpay = appmsg.find("wcpayinfo")
        memo = _findtext_any(appmsg, "wcpayinfo/pay_memo")
        fee = _findtext_any(appmsg, "wcpayinfo/feedesc")
        detail = " ".join(dict.fromkeys(part for part in (memo, fee) if part)) or _findtext_any(
            appmsg,
            "wcpayinfo/receivertitle",
            "wcpayinfo/sendertitle",
        ) or title or des
        text = f"[转账/红包] {detail}" if detail else "[转账/红包]"
        out = {
            "text": _truncate_text(text, max_chars),
            "kind": "transfer_or_red_packet",
            "is_compact_summary": True,
        }
        if detail:
            out["title"] = detail
        if app_type == 2000 and wcpay is not None:
            raw_subtype = _findtext_any(wcpay, "paysubtype")
            pay_sub_type = _optional_int(raw_subtype) if len(raw_subtype) <= 10 else None
            status_label = _TRANSFER_SUBTYPE_LABELS.get(pay_sub_type, "") if pay_sub_type is not None else ""
            transfer_id = _findtext_any(wcpay, "transferid")
            tx_id = _findtext_any(wcpay, "transcationid", "transactionid")
            transfer_meta: Dict[str, Any] = {}
            if fee:
                transfer_meta["amount"] = fee
            if status_label:
                transfer_meta["status"] = status_label
            if pay_sub_type is not None:
                transfer_meta["pay_sub_type"] = pay_sub_type
            if memo:
                transfer_meta["memo"] = memo
            if transfer_id:
                transfer_meta["transfer_id"] = transfer_id
            if tx_id:
                transfer_meta["transaction_id"] = tx_id
            if transfer_meta:
                out["transfer"] = transfer_meta
        elif app_type == 2001 and wcpay is not None:
            sender_title = _findtext_any(wcpay, "sendertitle")
            receiver_title = _findtext_any(wcpay, "receivertitle")
            sender_des = _findtext_any(wcpay, "senderdes")
            receiver_des = _findtext_any(wcpay, "receiverdes")
            scene_text = _findtext_any(wcpay, "scenetext")
            pay_msg_id = _findtext_any(wcpay, "paymsgid")
            greeting = receiver_title or sender_title or title or des
            desc = receiver_des or sender_des or scene_text
            rp_meta: Dict[str, Any] = {}
            if greeting:
                rp_meta["title"] = greeting
            if sender_title:
                rp_meta["sender_title"] = sender_title
            if receiver_title:
                rp_meta["receiver_title"] = receiver_title
            if desc:
                rp_meta["description"] = desc
            if scene_text:
                rp_meta["scene_text"] = scene_text
            if pay_msg_id:
                rp_meta["pay_msg_id"] = pay_msg_id
            if rp_meta:
                out["red_packet"] = rp_meta
        return out

    # 7. Fallback appmsg (Finder/Channels/Pat/Custom)
    label = title or des
    text = f"[应用消息] {label}" if label else "[应用消息]"
    out = {
        "text": _truncate_text(text, max_chars),
        "kind": "appmsg",
        "is_compact_summary": True,
    }
    if title:
        out["title"] = title
    return out


def format_message_for_agent(
    content: Any,
    msg_type: int,
    sub_type: int = 0,
    *,
    sender_wxid: Optional[str] = None,
    max_chars: int = 1200,
    shard: Optional[str] = None,
    _depth: int = 0,
) -> Dict[str, Any]:
    """Convert raw WeChat message content into a compact, token-efficient agent representation."""
    raw = clean_content(content)
    body = strip_group_sender_prefix(raw, sender_wxid=sender_wxid)
    base_type = msg_type & 0xFFFFFFFF if msg_type > 0xFFFFFFFF else msg_type

    if base_type == 1:
        cleaned = _truncate_text(body.strip(), max_chars) if body.strip() else ""
        return {"text": cleaned, "kind": "text", "is_compact_summary": False}

    root = _safe_parse_xml(body)

    if base_type == 49:
        fmt = _format_appmsg(body, root, sub_type, max_chars=max_chars, depth=_depth, shard=shard)
        if "template_fields" in fmt or "articles" in fmt:
            # A preview must not smuggle a second, unbounded copy in its metadata.
            if max_chars > 0:
                if len(fmt["text"]) > max_chars:
                    fmt["text"] = fmt["text"][:max_chars - 1] + "…"
                details = {k: v for k, v in fmt.items() if k not in ("text", "kind", "is_compact_summary")}
                if len(json.dumps(details, ensure_ascii=False, separators=(",", ":"))) > max_chars:
                    for key in details:
                        del fmt[key]
                    fmt["details_truncated"] = True
        if sub_type == 19 or (_is_forward(root) if root is not None else is_forward_message(body)):
            preview = ForwardPreview(fmt["text"])
            preview.source = body
            fmt["text"] = preview
        elif fmt["kind"] == "quote_reply":
            preview = QuotePreview(fmt["text"])
            preview.source = body
            fmt["text"] = preview
        elif not is_regular_message_shard(shard) and "<mmreader" in body.lower():
            preview = CardPreview(fmt["text"])
            preview.source = body
            fmt["text"] = preview
        elif fmt["kind"] == "mini_program" and root is not None:
            preview = MiniProgramPreview(fmt["text"])
            preview.source_ids = mini_program_sources(root, sub_type) or ()
            fmt["text"] = preview
        elif fmt["kind"] in ("pat", "group_announcement", "transfer_or_red_packet"):
            preview = NoticePreview(fmt["text"])
            preview.source = body
            fmt["text"] = preview
        if fmt["kind"] in ("merged_forward", "mini_program", "transfer_or_red_packet"):
            for key in ("title", "app_name"):
                if key in fmt:
                    fmt[key] = _truncate_text(fmt[key], max_chars)
        for field in ("transfer", "red_packet", "mini_program", "pat", "announcement"):
            if field in fmt:
                for key, value in fmt[field].items():
                    if isinstance(value, str):
                        fmt[field][key] = _truncate_text(value, max_chars)
        return fmt

    if base_type == 3:
        dims = ""
        if root is not None:
            img = root.find("img") if root.tag != "img" else root
            if img is not None:
                w = _safe_int(img.attrib.get("hdwidth") or img.attrib.get("width") or img.attrib.get("cdnthumbwidth"), 0)
                h = _safe_int(img.attrib.get("hdheight") or img.attrib.get("height") or img.attrib.get("cdnthumbheight"), 0)
                if w > 0 and h > 0:
                    dims = f" {w}x{h}"
        return {"text": f"[图片{dims}]", "kind": "image", "is_compact_summary": True}

    if base_type == 34:
        ms = 0
        if root is not None:
            voice = root.find("voicemsg") if root.tag != "voicemsg" else root
            if voice is not None:
                ms = _safe_int(voice.attrib.get("voicelength"), 0)
        if ms > 0:
            sec = max(1, round(ms / 1000))
            return {
                "text": f"[语音 {sec}s]",
                "kind": "voice",
                "is_compact_summary": True,
                "duration_sec": round(ms / 1000.0, 1),
            }
        return {"text": "[语音]", "kind": "voice", "is_compact_summary": True}

    if base_type == 43:
        sec = 0
        if root is not None:
            vid = root.find("videomsg") if root.tag != "videomsg" else root
            if vid is not None:
                sec = _safe_int(vid.attrib.get("playlength"), 0)
        if sec > 0:
            return {
                "text": f"[视频 {sec}s]",
                "kind": "video",
                "is_compact_summary": True,
                "duration_sec": sec,
            }
        return {"text": "[视频]", "kind": "video", "is_compact_summary": True}

    if base_type == 47:
        return {"text": "[表情]", "kind": "sticker", "is_compact_summary": True}

    if base_type == 48:
        poiname = ""
        label = ""
        lat = ""
        lng = ""
        if root is not None:
            loc = root.find("location") if root.tag != "location" else root
            if loc is not None:
                poiname = (loc.attrib.get("poiname") or "").strip()
                label = (loc.attrib.get("label") or "").strip()
                lat = (loc.attrib.get("x") or "").strip()
                lng = (loc.attrib.get("y") or "").strip()
        if poiname and label and poiname != label:
            summary = f"[位置] {poiname} ({label})"
        elif poiname or label:
            summary = f"[位置] {poiname or label}"
        else:
            summary = "[位置]"
        out: Dict[str, Any] = {
            "text": _truncate_text(summary, max_chars),
            "kind": "location",
            "is_compact_summary": True,
        }
        loc_meta: Dict[str, str] = {}
        if poiname:
            loc_meta["name"] = poiname
        if label:
            loc_meta["label"] = label
        if lat:
            loc_meta["lat"] = lat
        if lng:
            loc_meta["lng"] = lng
        if loc_meta:
            out["location"] = loc_meta
        return out

    if base_type == 42:
        nickname = ""
        if root is not None:
            card = root if root.tag == "msg" else root.find("msg")
            if card is not None:
                nickname = (card.attrib.get("nickname") or card.attrib.get("alias") or "").strip()
        text = f"[名片] {nickname}" if nickname else "[名片]"
        return {"text": _truncate_text(text, max_chars), "kind": "contact_card", "is_compact_summary": True}

    if base_type == 50:
        from chatvault_mcp.voice.calls import parse_call_record

        rec = parse_call_record(body, sender_wxid=sender_wxid)
        if rec is not None and (rec.status_text or rec.duration_sec is not None):
            return {
                "text": _truncate_text(rec.summary, max_chars),
                "kind": "voip_call",
                "is_compact_summary": True,
                **rec.to_dict(),
            }
        return {"text": "[语音/视频通话]", "kind": "voip_call", "is_compact_summary": True}

    if base_type in (10000, 10002):
        cleaned = _clean_sysmsg(body, root)
        event = root.get("type") if root is not None and root.tag == "sysmsg" else None
        kind = "system"
        if base_type == 10002 or event == "revokemsg" or re.fullmatch(
            r'(?:你|"[^"\n]+"|「[^」\n]+」)\s*(?:撤回|收回)了(?:一条消息|一則訊息|一條訊息)(?:\s*(?:重新编辑|重新編輯))?'
            r'|(?:You|"[^"\n]+") recalled a message\.?(?:\s*Edit again)?', cleaned
        ):
            kind = "revoke"
        elif event == "pat" or re.fullmatch(
            r'(?:你|"[^"\n]+"|「[^」\n]+」)\s*拍了拍.+|(?:You|"[^"\n]+") (?:tickled|patted) .+', cleaned
        ):
            kind = "pat"
        if event == "pat":
            cleaned = "[拍一拍]"
        preview = NoticePreview(_truncate_text(cleaned, max_chars))
        preview.source = body
        return {
            "text": preview,
            "kind": kind,
            "is_compact_summary": "<" in body,
        }

    # Unknown or fallback message types (never expose raw XML or embedded secrets)
    if root is not None:
        title = _findtext_any(root, ".//title", ".//des", ".//replacemsg")
        if title and not _SENSITIVE_ATTR_RE.search(title):
            return {
                "text": _truncate_text(title, max_chars),
                "kind": f"type_{base_type}",
                "is_compact_summary": True,
            }
        return {
            "text": f"[类型{base_type}消息]",
            "kind": f"type_{base_type}",
            "is_compact_summary": True,
        }
    if "<" in body and (
        _SENSITIVE_ATTR_RE.search(body)
        or body.lstrip().startswith(("<msg", "<?xml", "<sysmsg", "<voip"))
    ):
        return {
            "text": f"[类型{base_type}消息]",
            "kind": f"type_{base_type}",
            "is_compact_summary": True,
        }
    return {
        "text": _truncate_text(body.strip(), max_chars),
        "kind": f"type_{base_type}",
        "is_compact_summary": False,
    }


def _find_case_insensitive_span(text: str, needle: str) -> Optional[tuple[int, int]]:
    """Find a lower-cased match while mapping spans back to the original string.

    ``str.lower`` can expand one character into several (for example ``İ``), so
    an offset found in the lowered text cannot be used to slice the original.
    """
    if not text or not needle:
        return None
    low_text = text.lower()
    low_needle = needle.lower()
    start_low = low_text.find(low_needle)
    if start_low < 0:
        return None
    end_low = start_low + len(low_needle)
    if len(low_text) == len(text):
        return start_low, end_low
    orig_start: Optional[int] = None
    orig_end: Optional[int] = None
    low_pos = 0
    for index, char in enumerate(text):
        chunk_len = len(char.lower())
        if orig_start is None and chunk_len and low_pos + chunk_len > start_low:
            orig_start = index
        low_pos += chunk_len
        if orig_start is not None and low_pos >= end_low:
            orig_end = index + 1
            break
    if orig_start is None or orig_end is None:
        return None
    return orig_start, orig_end


def extract_match_snippet(text: str, query: str, *, radius: int = 90) -> str:
    """Return a bounded excerpt centered around the first case-insensitive match."""
    collapsed = " ".join((text or "").split())
    if not collapsed:
        return ""
    radius = max(10, int(radius))
    q_raw = (query or "").strip()
    if not q_raw:
        return collapsed[: 2 * radius] + ("…" if len(collapsed) > 2 * radius else "")
    q = " ".join(q_raw.split())
    span = _find_case_insensitive_span(collapsed, q)
    if span is None:
        return collapsed[: 2 * radius] + ("…" if len(collapsed) > 2 * radius else "")
    idx, match_end = span
    start = max(0, idx - radius)
    end = min(len(collapsed), match_end + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(collapsed) else ""
    return f"{prefix}{collapsed[start:end]}{suffix}"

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

"""Obsidian Markdown, offline HTML transcript, JSONL, and formula-safe CSV exporters."""
from __future__ import annotations

import csv
import datetime
import hashlib
import html as _html
import json
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from chatvault_mcp.db.decompress import clean_content
from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES, safe_xml_fromstring
from chatvault_mcp.db.media import _read_file_safe
from chatvault_mcp.db.message_format import _safe_http_url, strip_group_sender_prefix
from chatvault_mcp.mini_program import (
    extract_mini_program_info,
    is_mini_program_appmsg,
    sanitize_pagepath,
)
from chatvault_mcp.privacy import PrivacyPolicy, map_card_text, redact_sensitive, redact_text
from chatvault_mcp.privacy_scope import is_session_excluded
from chatvault_mcp.private_files import (
    _make_private_directory,
    private_output,
    reject_path_symlinks,
    windows_reserved_name,
)
from chatvault_mcp.reports.html_reports import (
    _esc,
    _extract_msg_text,
    _fmt_ts_utc,
    _is_self_message,
    _msg_id_label,
    _normalize_tags,
    _parse_ts,
    _safe_dt_utc,
    _safe_int,
    _safe_url,
    _wrap_html_document,
)

_UNSAFE_FILENAME_RE = re.compile(r"[\x00-\x1f\x7f/\\:*?\"<>|]+")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_ALLOWED_AUDIO_EXTS = frozenset({".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_MAX_MEDIA_COPY_BYTES = 100 * 1024 * 1024
_WECHAT_XML_PREFIX_RE = re.compile(
    r"^(?:<\?xml\b|<msg\b|<appmsg\b|<recordinfo\b|<sysmsg\b)",
    re.IGNORECASE,
)
_XML_TITLE_SNIPPET_RE = re.compile(
    r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>",
    re.DOTALL | re.IGNORECASE,
)
_XML_TYPE_SNIPPET_RE = re.compile(r"<type>\s*(\d+)\s*</type>", re.IGNORECASE)
_XML_TAG_STRIP_RE = re.compile(r"<[^>]+>")

_STANDARD_CSV_COLUMNS = (
    "local_id",
    "server_id",
    "session",
    "create_time",
    "time",
    "sender",
    "sender_wxid",
    "type",
    "type_name",
    "content",
    "status",
)


def _safe_filename_stem(raw: str, fallback: str = "wechat-session") -> str:
    """Convert an arbitrary session name into a traversal-free single filename stem."""
    cleaned = _UNSAFE_FILENAME_RE.sub("_", str(raw or "")).strip()
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    cleaned = re.sub(r"_+", "_", cleaned).strip("._ ")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    if windows_reserved_name(cleaned):
        cleaned = "_" + cleaned
    # Leave room for extensions and collision suffixes on byte-limited filesystems.
    encoded = cleaned.encode("utf-8")
    if len(cleaned) > 96 or len(encoded) > 210:
        prefix = encoded[:200].decode("utf-8", errors="ignore")[:87]
        return f"{prefix}-{hashlib.sha256(encoded).hexdigest()[:8]}"
    return cleaned


def _vault_file(directory: Path, filename: str) -> Path:
    if Path(filename).name != filename or windows_reserved_name(filename):
        raise ValueError("Unsafe vault filename")
    try:
        return reject_path_symlinks(directory / filename)
    except OSError as exc:
        raise ValueError("Unsafe vault path") from exc


def _redact_export_text(text: str) -> str:
    return redact_text(redact_sensitive(text))[0]


def sanitize_clipping_url(raw_url: Any, *, redact: bool = False) -> str:
    """Validate HTTP(S) URL, strip sensitive query params, and optionally redact embedded PII."""
    safe = _safe_url(raw_url)
    if not safe:
        return ""
    cleaned = _safe_http_url(safe)
    if not cleaned:
        return ""
    if redact:
        parts = urlsplit(cleaned)
        decoded_path = unquote(parts.path)
        redacted_path = _redact_export_text(decoded_path)
        final_path = parts.path if redacted_path == decoded_path else quote(redacted_path, safe="/[]_")
        if parts.query:
            redacted_pairs = [
                (_redact_export_text(k), _redact_export_text(v))
                for k, v in parse_qsl(parts.query, keep_blank_values=True)
            ]
            final_query = urlencode(redacted_pairs, safe="[]_")
        else:
            final_query = ""
        cleaned = urlunsplit((parts.scheme, parts.netloc, final_path, final_query, ""))
        cleaned = _redact_export_text(cleaned)
    return cleaned


def _safe_wikilink_label(raw: str) -> str:
    cleaned = re.sub(r"[\[\]|#\r\n]+", " ", str(raw or "")).strip()
    return cleaned or "Unknown"


def _safe_relative_audio_path(raw_path: Any) -> str:
    """Allow only safe relative audio file paths (no traversal, absolute paths, or URIs)."""
    raw = str(raw_path or "").strip()
    if not raw or re.search(r"[\x00-\x1f\x7f\\?#]", raw):
        return ""
    lowered = raw.lower()
    if "%2e" in lowered or "%2f" in lowered or "%5c" in lowered:
        return ""
    if raw.startswith(("/", "~", "//")) or ":" in raw:
        return ""
    posix = PurePosixPath(raw)
    if posix.is_absolute():
        return ""
    parts = posix.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return ""
    if posix.suffix.lower() not in _ALLOWED_AUDIO_EXTS:
        return ""
    return posix.as_posix()


def _format_byte_limit(limit_bytes: int) -> str:
    if limit_bytes >= 1024 * 1024 and limit_bytes % (1024 * 1024) == 0:
        return f"{limit_bytes // (1024 * 1024)} MiB"
    if limit_bytes >= 1024 and limit_bytes % 1024 == 0:
        return f"{limit_bytes // 1024} KiB"
    return f"{limit_bytes} bytes"


def _extract_safe_xml_title(raw: str) -> str:
    head = raw[:16384]
    m = _XML_TITLE_SNIPPET_RE.search(head)
    if not m:
        return ""
    candidate = _html.unescape(_XML_TAG_STRIP_RE.sub("", m.group(1)))
    candidate = " ".join(candidate.split()).strip()
    return candidate[:160]


def _title_mentions_excluded(
    title: str,
    policy: Optional[PrivacyPolicy],
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]],
) -> bool:
    """Return True if an extracted XML fallback title reveals an excluded contact/group."""
    if not title or policy is None or policy.is_empty:
        return False
    title_cf = title.casefold()
    if policy.is_excluded("", display_name=title, is_group=False) or policy.is_excluded(
        "", display_name=title, is_group=True
    ):
        return True
    for ident in (*policy.excluded_contacts, *policy.excluded_groups):
        cand = str(ident or "").strip().casefold()
        if cand and cand in title_cf:
            return True
    for uname, meta in (session_meta_map or {}).items():
        if not isinstance(meta, Mapping):
            continue
        is_grp = meta.get("is_group") if isinstance(meta.get("is_group"), bool) else None
        if not policy.is_excluded(
            str(meta.get("username") or uname),
            display_name=str(meta.get("display_name") or ""),
            remark=str(meta.get("remark") or ""),
            tags=meta.get("tags"),
            nick_name=str(meta.get("nick_name") or meta.get("nickname") or ""),
            alias=str(meta.get("alias") or ""),
            is_group=is_grp,
        ):
            continue
        for key in ("username", "display_name", "remark", "nick_name", "nickname", "alias"):
            val = str(meta.get(key) or "").strip().casefold()
            if val and val in title_cf:
                return True
    return False


def _xml_fallback_summary(
    raw: str,
    *,
    oversized: bool,
    limit_bytes: int = MAX_MESSAGE_XML_BYTES,
    title_hint: str = "",
    force_merged: bool = False,
    privacy_policy: Optional[PrivacyPolicy] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Tuple[str, str]:
    """Build a readable, raw-XML-free fallback summary for oversized or rejected XML."""
    head = raw[:16384]
    title = title_hint.strip() or _extract_safe_xml_title(raw)
    if _title_mentions_excluded(title, privacy_policy, session_meta_map):
        title = ""
    type_m = _XML_TYPE_SNIPPET_RE.search(head)
    app_type = type_m.group(1) if type_m else ""
    head_low = head.lower()
    is_merged = (
        force_merged
        or app_type == "19"
        or "<recorditem" in head_low
        or "<recordinfo" in head_low
    )
    limit_label = _format_byte_limit(limit_bytes)
    if oversized:
        if is_merged:
            if title:
                return (
                    title,
                    f"[Merged Forward truncated: {title} (exceeded {limit_label} XML limit)]",
                )
            return (
                "Merged Forward",
                f"[Merged Forward truncated (exceeded {limit_label} XML limit)]",
            )
        suffix = f": {title}" if title else ""
        return "", f"[XML message truncated{suffix} (exceeded {limit_label} XML limit)]"
    if is_merged:
        if title:
            return title, f"[Merged Forward unavailable: {title}]"
        return "Merged Forward", "[Merged Forward unavailable]"
    suffix = f": {title}" if title else ""
    return "", f"[XML message unavailable{suffix}]"


def _format_mini_program_text(info: Mapping[str, Any]) -> str:
    app_name = str(info.get("app_name") or "").strip()
    title = str(info.get("title") or "").strip()
    des = str(info.get("description") or "").strip()
    prefix = f"[小程序:{app_name}]" if app_name else "[小程序]"
    label = title or des or "小程序"
    text = f"{prefix} {label}"
    if title and des and des != title:
        text += f" — {des}"
    return text


def _mini_program_detail_line(info: Mapping[str, Any]) -> str:
    parts = []
    for key, label in (("appid", "appid"), ("username", "username"), ("pagepath", "page")):
        value = str(info.get(key) or "").strip()
        if value:
            parts.append(f"{label}: {value}")
    return " · ".join(parts)


def _mini_program_metadata(info: Mapping[str, Any]) -> Dict[str, str]:
    return {
        key: str(info[key]).strip()
        for key in ("title", "description", "app_name", "appid", "username", "pagepath")
        if info.get(key) and str(info[key]).strip()
    }


def _parse_rich_content(
    msg: Dict[str, Any],
    *,
    redact: bool = False,
    privacy_policy: Optional[PrivacyPolicy] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    if privacy_policy and not privacy_policy.is_empty and (msg.get("reply_to") or msg.get("merged_messages")):
        meta = session_meta_map or {}
        index = privacy_policy.build_name_meta_index(meta)

        room = str(msg.get("session") or msg.get("session_id") or msg.get("chat") or "")

        def visible(item: Mapping[str, Any]) -> bool:
            uid = str(item.get("sender_wxid") or "")
            name = str(item.get("speaker") or item.get("sender") or "")
            return not privacy_policy.record_author_hidden(
                [uid] if uid else [], [], [name] if name else [], meta, index, room=room,
            )

        msg = dict(msg)
        reply = msg.get("reply_to")
        if isinstance(reply, dict) and not visible(reply):
            msg.pop("reply_to")
        merged = msg.get("merged_messages")
        if isinstance(merged, (list, tuple)):
            kept = [item for item in merged if isinstance(item, dict) and visible(item)]
            if len(kept) != len(merged):
                msg.update(merged_messages=kept, title="Chat History")
    parsed = _extract_rich_content(msg, privacy_policy=privacy_policy, session_meta_map=session_meta_map)
    if redact:
        # XML decoding can reintroduce sensitive strings after upstream redaction.
        parsed["url"] = sanitize_clipping_url(parsed["url"], redact=True)
        return map_card_text(parsed, _redact_export_text)
    return parsed


def _extract_rich_content(
    msg: Dict[str, Any],
    *,
    privacy_policy: Optional[PrivacyPolicy],
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]],
) -> Dict[str, Any]:
    """Extract structured reply quote, merged-forward items, or link info from XML/dict."""
    raw = clean_content(_extract_msg_text(msg)).strip()
    sender_wxid = str(msg.get("sender_wxid") or "").strip() or None
    xml_candidate = strip_group_sender_prefix(raw, sender_wxid=sender_wxid).strip()
    result: Dict[str, Any] = {
        "text": raw,
        "reply_to": None,
        "merged_title": "",
        "merged_items": [],
        "url": "",
        "mini_program": None,
    }

    if isinstance(msg.get("reply_to"), dict):
        rt = msg["reply_to"]
        result["reply_to"] = {
            "speaker": str(rt.get("speaker") or rt.get("sender") or "Unknown"),
            "quote": str(rt.get("quote") or rt.get("content") or rt.get("text") or ""),
        }

    raw_merged = msg.get("merged_messages")
    if isinstance(raw_merged, Sequence) and not isinstance(raw_merged, (str, bytes)):
        result["merged_title"] = str(msg.get("title") or msg.get("merged_title") or "Chat History")
        for item in raw_merged:
            if isinstance(item, dict):
                result["merged_items"].append(
                    {
                        "speaker": str(item.get("speaker") or item.get("sender") or "Unknown"),
                        "time": str(item.get("time") or ""),
                        "content": str(item.get("content") or item.get("text") or ""),
                    }
                )

    if not xml_candidate.startswith("<"):
        mp_raw = msg.get("mini_program")
        if isinstance(mp_raw, Mapping) or str(msg.get("content_kind") or "").strip().lower() == "mini_program":
            info = {str(k): str(v) for k, v in (mp_raw or {}).items() if v is not None}
            if info.get("pagepath"):
                info["pagepath"] = sanitize_pagepath(info["pagepath"])
            if not info.get("app_name"):
                info["app_name"] = str(msg.get("app_name") or "").strip()
            if not info.get("title"):
                info["title"] = str(msg.get("title") or "").strip()
            meta = _mini_program_metadata(info)
            if meta:
                result["mini_program"] = meta
                result["text"] = _format_mini_program_text(meta)
            url = sanitize_clipping_url(msg.get("url") or "")
            if url:
                result["url"] = url
        return result

    raw_bytes = len(xml_candidate.encode("utf-8"))
    if raw_bytes > MAX_MESSAGE_XML_BYTES:
        m_title, summary = _xml_fallback_summary(
            xml_candidate,
            oversized=True,
            limit_bytes=MAX_MESSAGE_XML_BYTES,
            privacy_policy=privacy_policy,
            session_meta_map=session_meta_map,
        )
        result["merged_title"] = m_title
        result["text"] = summary
        return result

    try:
        root = safe_xml_fromstring(xml_candidate, max_bytes=MAX_MESSAGE_XML_BYTES)
    except (ET.ParseError, expat.ExpatError, ValueError, RecursionError):
        if _WECHAT_XML_PREFIX_RE.match(xml_candidate):
            m_title, summary = _xml_fallback_summary(
                xml_candidate,
                oversized=False,
                limit_bytes=MAX_MESSAGE_XML_BYTES,
                privacy_policy=privacy_policy,
                session_meta_map=session_meta_map,
            )
            result["merged_title"] = m_title
            result["text"] = summary
        return result

    appmsg = root.find(".//appmsg")
    if appmsg is None and root.tag == "appmsg":
        appmsg = root
    if appmsg is None:
        return result

    app_type = (appmsg.findtext("type") or "").strip()
    title = (appmsg.findtext("title") or "").strip()
    des = (appmsg.findtext("des") or "").strip()
    url = sanitize_clipping_url(appmsg.findtext("url") or "")
    if url:
        result["url"] = url

    refer = appmsg.find("refermsg")
    if refer is not None:
        ref_speaker = (
            refer.findtext("displayname")
            or refer.findtext("chatusr")
            or "Unknown"
        ).strip()
        ref_content = (refer.findtext("content") or "").strip()
        result["reply_to"] = {"speaker": ref_speaker, "quote": ref_content}
        result["text"] = title or des or xml_candidate
        return result

    record_xml = (appmsg.findtext("recorditem") or "").strip()
    dataitems = appmsg.findall(".//datalist/dataitem")
    record_truncated = False
    if not dataitems and record_xml.startswith("<"):
        if len(record_xml.encode("utf-8")) > MAX_MESSAGE_XML_BYTES:
            record_truncated = True
        else:
            try:
                rec_root = safe_xml_fromstring(clean_content(record_xml), max_bytes=MAX_MESSAGE_XML_BYTES)
                dataitems = rec_root.findall(".//datalist/dataitem")
            except (ET.ParseError, expat.ExpatError, ValueError, RecursionError):
                dataitems = []

    if app_type == "19" or dataitems or record_truncated:
        if record_truncated:
            m_title, summary = _xml_fallback_summary(
                record_xml,
                oversized=True,
                limit_bytes=MAX_MESSAGE_XML_BYTES,
                title_hint=title,
                force_merged=True,
                privacy_policy=privacy_policy,
                session_meta_map=session_meta_map,
            )
            result["merged_title"] = m_title
            result["text"] = summary
            return result
        result["merged_title"] = title or "Merged Forward"
        result["text"] = title or "Merged Forward"
        for di in dataitems:
            sp = (di.findtext("sourcename") or di.findtext("fromnewmsgid") or "Unknown").strip()
            tm = (di.findtext("sourcetime") or "").strip()
            body = (di.findtext("datadesc") or di.findtext("datatitle") or "").strip()
            if sp or body:
                result["merged_items"].append({"speaker": sp, "time": tm, "content": body})
        return result

    if is_mini_program_appmsg(root):
        meta = _mini_program_metadata(extract_mini_program_info(root))
        result["text"] = _format_mini_program_text(meta) if meta else "[小程序]"
        if meta:
            result["mini_program"] = meta
        return result

    if title:
        result["text"] = f"{title} — {des}" if des else title
    return result


def _visible_messages(
    messages: Sequence[Dict[str, Any]],
    name: str,
    policy: Optional[PrivacyPolicy],
    meta: Optional[Mapping[str, Mapping[str, Any]]],
    session_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Apply the same hide list to library calls as to the CLI, before copying media."""
    if policy and not policy.is_empty:
        if is_session_excluded(policy, session_id or name, meta or {}, extra_display=name):
            raise ValueError("Session is excluded by privacy policy")
        messages = policy.filter_messages(
            (m for m in messages if isinstance(m, dict)), session_meta_map=meta, session=session_id or "",
        )
    indexed: List[Tuple[Tuple[int, int, int, int], Dict[str, Any]]] = []
    for idx, raw in enumerate(messages):
        if not isinstance(raw, dict):
            continue
        ts = _parse_ts(raw.get("create_time") or raw.get("ts") or raw.get("time"))
        sort_seq = _safe_int(raw.get("sort_seq"), 0)
        lid = _safe_int(raw.get("local_id"), 0)
        indexed.append(((ts, sort_seq, lid, idx), dict(raw)))
    indexed.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in indexed]


def _read_export_media(path: Path) -> Optional[bytes]:
    try:
        path = reject_path_symlinks(path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return _read_file_safe(path, _MAX_MEDIA_COPY_BYTES)
    except (OSError, ValueError):
        return None


def _copy_safe_media_file(
    msg: Dict[str, Any],
    attachments_dir: Path,
    idx: int,
    *,
    redact: bool,
) -> Optional[str]:
    raw_path = None
    for key in ("media_path", "file_path", "local_path", "audio_path", "image_path"):
        if msg.get(key):
            raw_path = str(msg[key])
            break
    if not raw_path:
        return None
    src = Path(raw_path)
    data = _read_export_media(src)
    if data is None:
        return None

    ext = src.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
        ext = ""
    stem = _safe_filename_stem(_redact_export_text(src.stem) if redact else src.stem, fallback=f"media_{idx}")
    _make_private_directory(attachments_dir, None)
    for suffix in ("", f"_{idx}", f"_{idx}_{hashlib.sha256(data).hexdigest()[:12]}"):
        dest = _vault_file(attachments_dir, f"{stem}{suffix}{ext}")
        if dest.exists():
            if _read_export_media(dest) == data:
                return dest.name
            continue
        try:
            with private_output(dest, "wb", replace=False) as out:
                out.write(data)
        except FileExistsError:
            continue
        return dest.name
    return None


def export_obsidian_markdown(
    session_name: str,
    messages: Sequence[Dict[str, Any]],
    output_dir: Path | str,
    *,
    tags: Optional[Sequence[str] | str] = None,
    copy_media: bool = False,
    session_id: Optional[str] = None,
    filename_stem: Optional[str] = None,
    redact: bool = False,
    privacy_policy: Optional[PrivacyPolicy] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Export a WeChat session to an Obsidian Markdown note with YAML frontmatter and callouts."""
    out_dir = Path(output_dir)
    _make_private_directory(out_dir, None)
    out_dir_resolved = out_dir.resolve()

    sorted_msgs = _visible_messages(messages, session_name, privacy_policy, session_meta_map, session_id)
    resolved_session = str(
        session_id
        or next((m.get("session") for m in sorted_msgs if m.get("session")), None)
        or session_name
    )
    tags_list = _normalize_tags(tags, default=["wechat"])
    stem = filename_stem or session_name
    if redact:
        session_name = _redact_export_text(session_name)
        tags_list = [_redact_export_text(tag) for tag in tags_list]
        clean_stem = _redact_export_text(stem)
        if clean_stem != stem:
            suffix = hashlib.sha256(resolved_session.encode("utf-8")).hexdigest()[:8]
            stem = f"{clean_stem}-{suffix}"
        resolved_session = _redact_export_text(resolved_session)
    safe_stem = _safe_filename_stem(stem, fallback="wechat-session")
    md_path = _vault_file(out_dir_resolved, f"{safe_stem}.md")
    exported_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    lines: List[str] = [
        "---",
        f"title: {json.dumps(str(session_name), ensure_ascii=False)}",
        f"session: {json.dumps(resolved_session, ensure_ascii=False)}",
        f"exported_at: {json.dumps(exported_at, ensure_ascii=False)}",
        f"message_count: {len(sorted_msgs)}",
        "tags:",
    ]
    if tags_list:
        for tg in tags_list:
            lines.append(f"  - {json.dumps(tg, ensure_ascii=False)}")
    else:
        lines.append("  []")
    heading_title = str(session_name).replace("\r", " ").replace("\n", " ").strip() or "WeChat Chat"
    lines.extend(["---", "", f"# {heading_title}", ""])

    grouped: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for idx, msg in enumerate(sorted_msgs, start=1):
        ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
        dt = _safe_dt_utc(ts)
        date_key = dt.strftime("%Y-%m-%d") if dt is not None else "undated"
        grouped.setdefault(date_key, []).append((idx, msg))

    copied_media: List[str] = []
    attachments_dir = out_dir_resolved / "attachments"
    date_sections = list(grouped.keys())
    msg_count = len(sorted_msgs)
    sorted_msgs.clear()

    with private_output(md_path, "w") as out:
        out.write("\n".join(lines) + "\n")
        lines.clear()
        for date_key in date_sections:
            entries = grouped.pop(date_key)
            out.write(f"## {date_key}\n\n")
            for idx, msg in entries:
                ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
                dt = _safe_dt_utc(ts)
                hm = dt.strftime("%H:%M:%S") if dt is not None else (str(msg.get("time") or "--:--"))
                speaker_raw = str(msg.get("sender") or msg.get("sender_name") or msg.get("sender_wxid") or "Unknown")
                if redact:
                    speaker_raw = _redact_export_text(speaker_raw)
                    hm = _redact_export_text(hm)
                speaker_link = f"[[{_safe_wikilink_label(speaker_raw)}]]"
                recalled_tag = " *(recalled)*" if msg.get("recalled") else ""
                parsed = _parse_rich_content(
                    msg,
                    redact=redact,
                    privacy_policy=privacy_policy,
                    session_meta_map=session_meta_map,
                )
                msg.pop("content", None)
                body_text = parsed["text"].replace("\r\n", "\n").replace("\r", "\n")

                if "\n" in body_text:
                    first_line, rest = body_text.split("\n", 1)
                    out.write(f"- **{hm}** {speaker_link}{recalled_tag}: {first_line}\n")
                    for sub_line in rest.splitlines():
                        out.write(f"  {sub_line}\n")
                else:
                    out.write(f"- **{hm}** {speaker_link}{recalled_tag}: {body_text}\n")

                if parsed["url"]:
                    out.write(f"  - Link: {parsed['url']}\n")

                if parsed.get("mini_program"):
                    mp_line = _mini_program_detail_line(parsed["mini_program"])
                    if mp_line:
                        out.write(f"  - Mini program: {mp_line}\n")

                if parsed["reply_to"]:
                    rt = parsed["reply_to"]
                    ref_link = f"[[{_safe_wikilink_label(rt['speaker'])}]]"
                    out.write(f"> [!quote] Reply to {ref_link}\n")
                    for qline in (rt["quote"] or "").replace("\r\n", "\n").splitlines() or [""]:
                        out.write(f"> {qline}\n")

                if parsed["merged_items"]:
                    mtitle = parsed["merged_title"] or "Merged Forward"
                    out.write(f"> [!quote] Merged Forward: {mtitle}\n")
                    for item in parsed["merged_items"]:
                        sp_link = f"[[{_safe_wikilink_label(item['speaker'])}]]"
                        t_label = f"[{item['time']}] " if item["time"] else ""
                        content_line = item["content"].replace("\r\n", " ").replace("\n", " ")
                        out.write(f"> - {t_label}{sp_link}: {content_line}\n")

                if copy_media:
                    copied_name = _copy_safe_media_file(msg, attachments_dir, idx, redact=redact)
                    if copied_name:
                        copied_media.append(copied_name)
                        prefix = "!" if Path(copied_name).suffix.lower() in _IMAGE_EXTS else ""
                        out.write(f"  {prefix}[[attachments/{copied_name}]]\n")
                parsed = {}

            out.write("\n")

    return {
        "path": str(md_path),
        "filename": md_path.name,
        "title": session_name,
        "session": resolved_session,
        "message_count": msg_count,
        "date_sections": date_sections,
        "copied_media": copied_media,
        "tags": tags_list,
    }


_TRANSCRIPT_CSS = """
.chat-stream { display: flex; flex-direction: column; gap: 10px; }
.msg-row { display: flex; flex-direction: column; max-width: 78%; }
.msg-row.self { align-self: flex-end; align-items: flex-end; }
.msg-row.other { align-self: flex-start; align-items: flex-start; }
.bubble {
  padding: 10px 14px; border-radius: 14px; border: 1px solid var(--border);
  background: var(--bubble-other); white-space: pre-wrap; word-break: break-word;
}
.msg-row.self .bubble {
  background: var(--bubble-self); color: var(--bubble-self-text); border-color: transparent;
}
.msg-row.recalled .bubble {
  border-style: dashed;
}
.msg-meta { font-size: 0.76rem; color: var(--muted); margin-bottom: 3px; display: flex; gap: 6px; align-items: center; }
.recalled-badge {
  display: inline-block; padding: 1px 6px; border-radius: 999px;
  font-size: 0.7rem; font-weight: 600; border: 1px dashed var(--border);
  color: var(--muted); background: var(--surface-alt);
}
.reply-quote {
  font-size: 0.82rem; padding: 6px 10px; margin-bottom: 6px; border-left: 3px solid var(--accent);
  background: var(--surface-alt); border-radius: 0 8px 8px 0; color: var(--muted);
}
details.merged-forward {
  margin-top: 6px; padding: 6px 10px; background: var(--surface-alt);
  border-radius: 8px; border: 1px solid var(--border); font-size: 0.86rem;
}
details.merged-forward summary { cursor: pointer; font-weight: 600; }
.merged-item { padding: 4px 0; border-top: 1px dashed var(--border); }
audio { max-width: 100%; margin-top: 6px; height: 36px; }
"""


def _lookup_audio_for_message(
    msg: Dict[str, Any],
    audio_map: Dict[str, str],
) -> str:
    if not audio_map:
        return ""
    sess = str(msg.get("session") or msg.get("chat") or msg.get("username") or "").strip()
    lid = msg.get("local_id")
    sid = msg.get("server_id")
    candidates: List[str] = []
    if msg.get("msg_id") is not None:
        candidates.append(str(msg["msg_id"]))
    if sess and lid is not None:
        candidates.append(f"{sess}:{lid}")
    if sid is not None and str(sid) not in ("", "0"):
        candidates.append(str(sid))
    if lid is not None:
        candidates.append(str(lid))
    for key in candidates:
        if key in audio_map:
            return _safe_relative_audio_path(audio_map[key])
    return ""


def export_offline_html_transcript(
    session_name: str,
    messages: Sequence[Dict[str, Any]],
    output_path: Path | str,
    *,
    audio_map: Optional[Dict[str, str]] = None,
    self_label: str = "Me",
    redact: bool = False,
    privacy_policy: Optional[PrivacyPolicy] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Path:
    """Export an offline chat-bubble HTML transcript with search, theme toggle, audio, and merged forwards."""
    out_path = Path(output_path)
    doc = render_html_transcript(
        session_name, messages, audio_map=audio_map, self_label=self_label, redact=redact,
        privacy_policy=privacy_policy, session_meta_map=session_meta_map,
    )
    with private_output(out_path, "w") as out:
        out.write(doc)
    return out_path


def render_html_transcript(
    session_name: str,
    messages: Sequence[Dict[str, Any]],
    *,
    audio_map: Optional[Dict[str, str]] = None,
    self_label: str = "Me",
    redact: bool = False,
    privacy_policy: Optional[PrivacyPolicy] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
    title: str | None = None,
    subtitle: str | None = None,
    empty: str = "No messages to display.",
    chinese: bool = False,
    plain_text: bool = False,
    refresh: bool = False,
    steering_status: str | None = None,
    takeover_status: str | None = None,
) -> str:
    """Render the shared bubble view without writing a file."""
    sorted_msgs = _visible_messages(messages, session_name, privacy_policy, session_meta_map)
    resolved_audio_map = dict(audio_map or {})
    if redact:
        session_name = _redact_export_text(session_name)
        title = _redact_export_text(title) if title else title
        subtitle = _redact_export_text(subtitle) if subtitle else subtitle

    rows_html: List[str] = []
    safe_records: List[Dict[str, Any]] = []
    total_msgs = len(sorted_msgs)

    for idx in range(total_msgs):
        msg = sorted_msgs[idx]
        sorted_msgs[idx] = {}
        is_self = _is_self_message(msg, self_label=self_label)
        side_cls = "self" if is_self else "other"
        speaker = str(
            msg.get("sender")
            or msg.get("sender_name")
            or (self_label if is_self else session_name)
        )
        ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
        time_str = str(msg.get("time") or _fmt_ts_utc(ts, "%Y-%m-%d %H:%M:%S"))
        msg_id = _msg_id_label(msg, idx + 1)
        parsed = {
            "text": str(msg.get("content", "")), "reply_to": None, "merged_items": [], "url": "",
            "mini_program": None,
        } if plain_text else _parse_rich_content(
            msg,
            redact=redact,
            privacy_policy=privacy_policy,
            session_meta_map=session_meta_map,
        )
        if redact:
            speaker = _redact_export_text(speaker)
            time_str = _redact_export_text(time_str)
            msg_id = _redact_export_text(msg_id)
            if plain_text:
                parsed["text"] = _redact_export_text(parsed["text"])
        msg.pop("content", None)

        quote_html = ""
        if parsed["reply_to"]:
            rt = parsed["reply_to"]
            quote_html = (
                '<div class="reply-quote" data-search-field>'
                f"<strong>{_esc(rt['speaker'])}</strong>: {_esc(rt['quote'])}"
                "</div>"
            )

        merged_html = ""
        if parsed["merged_items"]:
            item_divs = "".join(
                '<div class="merged-item">'
                f'<strong data-search-field>{_esc(it["speaker"])}</strong> '
                + (
                    f'<span class="badge" data-search-field>{_esc(it["time"])}</span> '
                    if it["time"]
                    else ""
                )
                + f'<div data-search-field>{_esc(it["content"])}</div>'
                "</div>"
                for it in parsed["merged_items"]
            )
            merged_html = (
                '<details class="merged-forward">'
                f'<summary data-search-field>{_esc(parsed["merged_title"])} ({len(parsed["merged_items"])})</summary>'
                f"{item_divs}"
                "</details>"
            )

        link_html = ""
        if parsed["url"]:
            link_html = (
                f'<div data-search-field><a href="{_esc(parsed["url"])}" target="_blank" '
                f'rel="noopener noreferrer">{_esc(parsed["url"])}</a></div>'
            )

        mini_program_html = ""
        if parsed.get("mini_program"):
            mp_line = _mini_program_detail_line(parsed["mini_program"])
            if mp_line:
                mini_program_html = f"<div data-search-field>Mini program: {_esc(mp_line)}</div>"

        audio_rel = _lookup_audio_for_message(msg, resolved_audio_map)
        if redact and _redact_export_text(unquote(audio_rel)) != unquote(audio_rel):
            audio_rel = ""
        audio_html = (
            f'<div><audio controls preload="none" src="{_esc(audio_rel)}"></audio></div>'
            if audio_rel
            else ""
        )

        is_recalled = bool(msg.get("recalled"))
        recalled_cls = " recalled" if is_recalled else ""
        recalled_badge = '<span class="recalled-badge">Recalled</span>' if is_recalled else ""

        search_meta = " ".join(
            part
            for part in (
                speaker,
                time_str,
                f"#{msg_id}" if msg_id else "",
                "recalled" if is_recalled else "",
            )
            if part
        ).lower()

        rows_html.append(
            f'<div class="msg-row {side_cls}{recalled_cls} filterable-item" data-search="{_esc(search_meta)}">'
            '<div class="msg-meta">'
            f"<strong>{_esc(speaker)}</strong>"
            f"<span>{_esc(time_str)}</span>"
            f'<span class="badge">#{_esc(msg_id)}</span>'
            f"{recalled_badge}"
            "</div>"
            '<div class="bubble">'
            f"{quote_html}"
            f"<div data-search-field>{_esc(parsed['text'])}</div>"
            f"{link_html}{mini_program_html}{merged_html}{audio_html}"
            "</div>"
            "</div>"
        )

        record_item: Dict[str, Any] = {
            "msg_id": msg_id,
            "speaker": speaker,
            "time": time_str,
            "is_self": is_self,
            "text": parsed["text"],
            "audio": audio_rel,
        }
        if is_recalled:
            record_item["recalled"] = True
        if parsed.get("mini_program"):
            record_item["mini_program"] = dict(parsed["mini_program"])
        safe_records.append(record_item)
        parsed = {}

    sorted_msgs.clear()
    body_html = (
        '<section class="panel">'
        '<div class="chat-stream">'
        + ("".join(rows_html) if rows_html else f'<div class="empty-note">{_esc(empty)}</div>')
        + "</div>"
        "</section>"
    )
    rows_html.clear()

    doc = _wrap_html_document(
        title=title or f"Transcript · {session_name}",
        subtitle=subtitle or f"{total_msgs} messages · Offline standalone viewer",
        body_html=body_html,
        embedded_json_id="transcript-data",
        embedded_data={} if plain_text else {"session": session_name, "messages": safe_records},
        extra_css=_TRANSCRIPT_CSS,
        chinese=chinese, refresh=refresh, steering_status=steering_status,
        takeover_status=takeover_status,
    )
    body_html = ""
    safe_records.clear()

    return doc


def export_jsonl(messages: Sequence[Dict[str, Any]], output_path: Path | str) -> Path:
    """Export messages atomically as private (0600) UTF-8 JSON Lines."""
    out_path = Path(output_path)
    with private_output(out_path, "wb") as out:
        for msg in messages:
            record = dict(msg) if isinstance(msg, dict) else {"value": msg}
            line = (
                json.dumps(record, ensure_ascii=False, default=str)
                .replace("\u0085", "\\u0085")
                .replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029")
            )
            out.write((line + "\n").encode("utf-8"))
    return out_path


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection payloads in a CSV cell."""
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    for char in text:
        if char in _CSV_FORMULA_PREFIXES or char in "＝＋－＠":
            return f"'{text}"
        if not (char.isspace() or char == "\ufeff"):
            break
    return text


def export_safe_csv(messages: Sequence[Dict[str, Any]], output_path: Path | str) -> Path:
    """Export messages atomically as private (0600) CSV with formula injection neutralized."""
    out_path = Path(output_path)
    rows: List[Dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        row = dict(m)
        if row.get("recalled"):
            raw_content = str(row.get("content") or "")
            if not raw_content.startswith("[Recalled] "):
                row["content"] = f"[Recalled] {raw_content}"
        rows.append(row)

    extra_cols: List[str] = []
    seen_cols = set(_STANDARD_CSV_COLUMNS)
    for row in rows:
        for key in row.keys():
            k = str(key)
            if k not in seen_cols:
                seen_cols.add(k)
                extra_cols.append(k)

    columns = list(_STANDARD_CSV_COLUMNS) + extra_cols

    with private_output(out_path, "w") as out:
        out.reconfigure(newline="")
        writer = csv.writer(out, lineterminator="\r\n")
        writer.writerow([sanitize_csv_cell(col) for col in columns])
        for row in rows:
            writer.writerow([sanitize_csv_cell(row.get(col)) for col in columns])

    return out_path

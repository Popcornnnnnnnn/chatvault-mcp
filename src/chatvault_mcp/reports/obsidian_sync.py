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

"""Incremental watermark-tracked Obsidian Vault sync with media dedup and article clippings."""
from __future__ import annotations

import datetime
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from chatvault_mcp.db.media_crypto import AudioDecoderUnavailableError, MediaDecodeError, UnsupportedWXGFError
from chatvault_mcp.db.message_format import (
    _safe_parse_xml,
    strip_group_sender_prefix,
)
from chatvault_mcp.db.reader import binding_message
from chatvault_mcp.mini_program import MINI_PROGRAM_APP_TYPES
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import PolicyProvider, SessionMetaIndex, filter_favorite, is_session_excluded
from chatvault_mcp.private_files import (
    _make_private_directory,
    _reject_path_symlinks,
    cross_process_file_lock,
    open_private_input,
    private_output,
)
from chatvault_mcp.reports.exporters import (
    _mini_program_detail_line,
    _parse_rich_content,
    _read_export_media,
    _redact_export_text,
    _safe_filename_stem,
    _safe_wikilink_label,
    _vault_file,
    sanitize_clipping_url,
)
from chatvault_mcp.reports.html_reports import (
    _extract_msg_text,
    _normalize_tags,
    _parse_ts,
    _safe_dt_utc,
    _safe_int,
)

logger = logging.getLogger("chatvault_mcp.reports.obsidian_sync")

WATERMARK_SCHEMA = "chatvault.obsidian.sync.v1"
DEFAULT_WATERMARK_FILENAME = ".chatvault-obsidian-state.json"

MANAGED_START = "<!-- chatvault-mcp:start -->"
MANAGED_END = "<!-- chatvault-mcp:end -->"
LEGACY_MANAGED_START = "<!-- wechat-mcp:start -->"
LEGACY_MANAGED_END = "<!-- wechat-mcp:end -->"

_MARKER_PAIRS: Tuple[Tuple[str, str, str], ...] = (
    (MANAGED_START, MANAGED_END, "canonical"),
    (LEGACY_MANAGED_START, LEGACY_MANAGED_END, "legacy"),
)

_EMBED_EXTS = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".svg",
    ".wav",
    ".mp3",
    ".m4a",
    ".ogg",
    ".flac",
    ".aac",
    ".mp4",
    ".webm",
    ".mov",
    ".mkv",
    ".pdf",
})

_SPOOFED_MARKER_RE = re.compile(
    r"<!--(\s*(?:chatvault|wechat)-mcp\s*:\s*(?:start|end)\s*-->)",
    re.IGNORECASE,
)
_DATE_HEADING_RE = re.compile(r"^##\s+(\S+)\s*$", re.MULTILINE)
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(\r?\n|\Z)", re.DOTALL)
_FM_EXPORTED_AT_RE = re.compile(r"^(exported_at\s*:\s*).*$", re.MULTILINE)
_FM_MSG_COUNT_RE = re.compile(r"^(message_count\s*:\s*)(\d+)\s*$", re.MULTILINE)
_FM_MSG_COUNT_ANY_RE = re.compile(r"^(message_count\s*:\s*).*$", re.MULTILINE)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _neutralize_managed_markers(text: str) -> str:
    """Prevent chat message payloads from injecting fake managed-block fences."""
    if not text or "<!--" not in text:
        return text
    text = text.replace("<!-- pending-image:", "&lt;!-- pending-image:")
    return _SPOOFED_MARKER_RE.sub(r"&lt;!--\1", text)


def _safe_obsidian_wikilink_label(raw: Any) -> str:
    """Sanitize a wikilink label and neutralize any spoofed managed-block markers."""
    return _neutralize_managed_markers(_safe_wikilink_label(str(raw or "")))


def _empty_watermark_state() -> Dict[str, Any]:
    return {
        "schema": WATERMARK_SCHEMA,
        "updated_at": "",
        "sessions": {},
        "favorites": {
            "last_update_time": 0,
            "last_local_id": 0,
            "synced_ids": [],
        },
        "clippings": {
            "dedup_keys": {},
        },
    }


def load_obsidian_watermark(watermark_path: Path | str) -> Dict[str, Any]:
    """Load private (0600) incremental Obsidian sync watermark state, failing closed on corruption."""
    path = Path(watermark_path)
    try:
        with open_private_input(path, mode="r") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return _empty_watermark_state()

    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Corrupt Obsidian watermark state file: {path.name}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Invalid Obsidian watermark state format: {path.name}")

    state = _empty_watermark_state()
    sessions_raw = data.get("sessions")
    if sessions_raw is not None:
        if not isinstance(sessions_raw, dict):
            raise ValueError("Invalid 'sessions' mapping in Obsidian watermark state")
        sessions_clean: Dict[str, Dict[str, Any]] = {}
        for k, v in sessions_raw.items():
            if not isinstance(v, dict):
                continue
            entry = dict(v)
            if "last_second_ids" in entry:
                raw_ids = entry.get("last_second_ids")
                if isinstance(raw_ids, list):
                    entry["last_second_ids"] = [
                        str(x) for x in raw_ids if str(x)
                    ]
                else:
                    entry.pop("last_second_ids", None)
            sessions_clean[str(k)] = entry
        state["sessions"] = sessions_clean

    fav_raw = data.get("favorites")
    if isinstance(fav_raw, dict):
        synced_raw = fav_raw.get("synced_ids")
        synced_ids = (
            [str(x) for x in synced_raw if str(x)]
            if isinstance(synced_raw, list)
            else []
        )
        state["favorites"] = {
            "last_update_time": _safe_int(fav_raw.get("last_update_time"), 0),
            "last_local_id": _safe_int(fav_raw.get("last_local_id"), 0),
            "synced_ids": synced_ids,
        }

    clip_raw = data.get("clippings")
    if isinstance(clip_raw, dict):
        dedup_raw = clip_raw.get("dedup_keys")
        if isinstance(dedup_raw, dict):
            state["clippings"]["dedup_keys"] = {
                str(k): str(v) for k, v in dedup_raw.items() if str(k) and str(v)
            }

    state["updated_at"] = str(data.get("updated_at") or "")
    return state


def save_obsidian_watermark(watermark_path: Path | str, state: Mapping[str, Any]) -> Path:
    """Persist Obsidian watermark state atomically with 0600 permissions."""
    path = Path(watermark_path)
    payload = dict(state)
    payload["schema"] = WATERMARK_SCHEMA
    payload["updated_at"] = _utc_now_iso()
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    with private_output(path, "w") as out:
        out.write(serialized)
    return path


def _message_watermark(msg: Mapping[str, Any]) -> Tuple[int, int, int]:
    ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
    sid = _safe_int(msg.get("server_id"), 0)
    lid = _safe_int(msg.get("local_id"), 0)
    return (ts, sid, lid)


def _message_canonical_id(msg: Mapping[str, Any]) -> str:
    """Stable per-message identity for same-second deduplication (hashes full content)."""
    sid = _safe_int(msg.get("server_id"), 0)
    if sid != 0:
        return f"s:{sid}"
    lid = _safe_int(msg.get("local_id"), 0)
    if lid != 0:
        return f"l:{lid}"
    msg = binding_message(dict(msg), truncate_legacy=False)
    ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
    payload = json.dumps(
        {
            "ts": ts,
            "type": _safe_int(msg.get("type"), 0),
            "sender": str(msg.get("sender_wxid") or msg.get("sender") or ""),
            "content": _extract_msg_text(msg),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return f"h:{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]}"


def is_new_sync_message(
    msg: Mapping[str, Any], stored: Optional[Mapping[str, Any]], seen_ids: set[str],
) -> bool:
    """Apply the same inclusive timestamp boundary during CLI paging and note rendering."""
    if not stored:
        return True
    msg_wm = _message_watermark(msg)
    last_ts = _safe_int(stored.get("last_create_time"), 0)
    if msg_wm[0] != last_ts:
        return msg_wm[0] > last_ts
    if isinstance(stored.get("last_second_ids"), list):
        return _message_canonical_id(msg) not in seen_ids
    # Legacy files only tracked the largest server/local ID.
    return msg_wm > (
        last_ts, _safe_int(stored.get("last_server_id"), 0), _safe_int(stored.get("last_local_id"), 0),
    )


def _sort_messages_for_sync(messages: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    indexed: List[Tuple[Tuple[int, int, int, int, int], Dict[str, Any]]] = []
    for idx, raw in enumerate(messages):
        if not isinstance(raw, Mapping):
            continue
        ts, sid, lid = _message_watermark(raw)
        sort_seq = _safe_int(raw.get("sort_seq"), 0)
        indexed.append(((ts, sid, sort_seq, lid, idx), dict(raw)))
    indexed.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in indexed]


def _parse_appmsg_xml(msg: Mapping[str, Any]) -> Tuple[Optional[ET.Element], Optional[ET.Element]]:
    raw = _extract_msg_text(msg)
    sender_wxid = str(msg.get("sender_wxid") or "").strip() or None
    stripped = strip_group_sender_prefix(raw, sender_wxid=sender_wxid).strip()
    if "<" not in stripped:
        return None, None
    root = _safe_parse_xml(stripped)
    if root is None:
        return None, None
    appmsg = root if root.tag == "appmsg" else root.find("appmsg")
    if appmsg is None:
        appmsg = root.find(".//appmsg")
    return root, appmsg


def _find_first_text(el: Optional[ET.Element], *paths: str) -> str:
    if el is None:
        return ""
    for path in paths:
        val = el.findtext(path)
        if val and val.strip():
            return val.strip()
    return ""


def _is_file_attachment_msg(msg: Mapping[str, Any]) -> bool:
    if _safe_int(msg.get("type"), 0) != 49:
        return False
    _, appmsg = _parse_appmsg_xml(msg)
    if appmsg is None:
        return False
    return _safe_int(appmsg.findtext("type"), 0) == 6


def extract_article_clipping(
    msg: Mapping[str, Any],
    *,
    session_name: str = "",
    redact: bool = False,
) -> Optional[Dict[str, Any]]:
    """Extract a structured article clipping from a shared type=49 Official Account / URL card."""
    msg_type = _safe_int(msg.get("type"), 0)
    type_name = str(msg.get("type_name") or "").strip().lower()
    kind = str(msg.get("kind") or "").strip().lower()

    root, appmsg = _parse_appmsg_xml(msg)
    raw_url = ""
    title = ""
    description = ""
    source = ""

    if appmsg is not None:
        app_type = _safe_int(appmsg.findtext("type"), _safe_int(msg.get("sub_type"), 0))
        if (
            app_type in (6, 19, 57, 2000, 2001)
            or str(app_type) in MINI_PROGRAM_APP_TYPES
            or appmsg.find("weappinfo") is not None
            or appmsg.find(".//weappinfo") is not None
            or appmsg.find("refermsg") is not None
            or appmsg.find(".//datalist/dataitem") is not None
        ):
            return None
        if msg_type not in (0, 49) and type_name not in ("appmsg", "link") and kind != "link":
            return None
        if app_type not in (0, 4, 5):
            return None
        raw_url = _find_first_text(appmsg, "url", "lowurl", ".//mmreader/category/item/url")
        title = _find_first_text(appmsg, "title", ".//mmreader/category/item/title")
        description = _find_first_text(appmsg, "des", ".//mmreader/category/item/digest")
        source = _find_first_text(
            appmsg,
            "sourcedisplayname",
            ".//mmreader/publisher/nickname",
            "appinfo/appname",
        ) or _find_first_text(root, "appinfo/appname")
    else:
        if msg_type != 49 and type_name not in ("appmsg", "link") and kind != "link":
            return None
        raw_url = str(msg.get("url") or "").strip()
        title = str(msg.get("title") or "").strip()
        description = str(msg.get("description") or msg.get("des") or "").strip()
        source = str(msg.get("source") or msg.get("source_name") or "").strip()

    if not raw_url:
        raw_url = str(msg.get("url") or "").strip()
    url = sanitize_clipping_url(raw_url, redact=redact)
    if not url:
        return None

    if not source:
        try:
            source = (urlsplit(url).hostname or "").strip()
        except ValueError:
            source = ""

    ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
    dt = _safe_dt_utc(ts)
    shared_at = dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt is not None else ""
    shared_by = str(
        msg.get("sender") or msg.get("sender_name") or msg.get("sender_wxid") or "Unknown"
    ).strip() or "Unknown"
    shared_in = str(session_name or msg.get("session_display_name") or msg.get("session") or "").strip()

    if not title:
        title = description[:80].strip() if description else (source or "Shared Article")

    if redact:
        title = _redact_export_text(title)
        description = _redact_export_text(description)
        source = _redact_export_text(source)
        shared_by = _redact_export_text(shared_by)
        shared_in = _redact_export_text(shared_in)

    dedup_key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return {
        "title": title.replace("\r", " ").replace("\n", " ").strip() or "Shared Article",
        "url": url,
        "description": description.strip(),
        "source": source.replace("\r", " ").replace("\n", " ").strip() or "Web",
        "shared_by": shared_by.replace("\r", " ").replace("\n", " ").strip() or "Unknown",
        "shared_in": shared_in.replace("\r", " ").replace("\n", " ").strip(),
        "shared_at": shared_at,
        "dedup_key": dedup_key,
    }


def _render_clipping_note(
    clipping: Mapping[str, Any],
    *,
    tags: Sequence[str],
    extra_frontmatter: Optional[Mapping[str, Any]] = None,
) -> str:
    title = str(clipping.get("title") or "Shared Article")
    url = str(clipping.get("url") or "")
    source = str(clipping.get("source") or "Web")
    shared_by = str(clipping.get("shared_by") or "Unknown")
    shared_in = str(clipping.get("shared_in") or "")
    shared_at = str(clipping.get("shared_at") or "")
    description = str(clipping.get("description") or "").strip()

    clip_tags = _normalize_tags(list(tags) + ["clipping"], default=["clipping", "wechat"])
    lines: List[str] = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"url: {json.dumps(url, ensure_ascii=False)}",
        f"source: {json.dumps(source, ensure_ascii=False)}",
        f"shared_by: {json.dumps(shared_by, ensure_ascii=False)}",
    ]
    if shared_in:
        lines.append(f"shared_in: {json.dumps(shared_in, ensure_ascii=False)}")
    if shared_at:
        lines.append(f"shared_at: {json.dumps(shared_at, ensure_ascii=False)}")
    if extra_frontmatter:
        for k, v in extra_frontmatter.items():
            if v is None or v == "":
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                lines.append(f"{k}: {v}")
            else:
                lines.append(f"{k}: {json.dumps(str(v), ensure_ascii=False)}")
    lines.append("tags:")
    for tg in clip_tags:
        lines.append(f"  - {json.dumps(tg, ensure_ascii=False)}")
    lines.extend(["---", "", f"# {title}", ""])

    if url:
        lines.append(f"- **URL**: [{url}]({url})")
    lines.append(f"- **Source**: {source}")
    lines.append(f"- **Shared by**: [[{_safe_obsidian_wikilink_label(shared_by)}]]")
    if shared_in and shared_in != shared_by:
        lines.append(f"- **Shared in**: [[{_safe_obsidian_wikilink_label(shared_in)}]]")
    if shared_at:
        lines.append(f"- **Shared at**: {shared_at}")
    if description:
        lines.append("")
        for dline in description.replace("\r\n", "\n").splitlines():
            lines.append(f"> {dline}")
    lines.append("")
    return "\n".join(lines)


def _write_clipping_if_new(
    clipping: Mapping[str, Any],
    clippings_dir: Path,
    out_dir_resolved: Path,
    dedup_keys: Dict[str, str],
    *,
    tags: Sequence[str],
    extra_frontmatter: Optional[Mapping[str, Any]] = None,
) -> Tuple[str, Optional[Path], bool]:
    """Write a deduplicated clipping note under Clippings/; return (stem_rel, path, created)."""
    if clippings_dir.parent != out_dir_resolved:
        raise ValueError("Unsafe clipping output path outside vault")
    dedup_key = str(clipping["dedup_key"])
    existing_rel = dedup_keys.get(dedup_key)
    if existing_rel and Path(existing_rel).parent == Path("Clippings"):
        existing_path = _vault_file(clippings_dir, Path(existing_rel).name)
        if existing_path.is_file():
            return existing_rel[:-3] if existing_rel.endswith(".md") else existing_rel, existing_path, False

    title_stem = _safe_filename_stem(str(clipping.get("title") or "article"), fallback="article")[:72]
    clip_filename = f"{title_stem}-{dedup_key[:8]}.md"
    clip_path = _vault_file(clippings_dir, clip_filename)

    rel_path = f"Clippings/{clip_filename}"
    if clip_path.exists():
        if clip_path.is_symlink() or not clip_path.is_file():
            raise ValueError(f"Refusing non-regular clipping target: {clip_filename}")
        dedup_keys[dedup_key] = rel_path
        return f"Clippings/{clip_path.stem}", clip_path, False

    md_content = _render_clipping_note(clipping, tags=tags, extra_frontmatter=extra_frontmatter)
    with private_output(clip_path, "w", replace=False) as out:
        out.write(md_content)
    dedup_keys[dedup_key] = rel_path
    return f"Clippings/{clip_path.stem}", clip_path, True


def _store_media_by_hash(
    src_path: Path,
    attachments_dir: Path,
) -> Optional[Tuple[str, bool]]:
    """Copy a local regular media file into attachments/<sha256[:16]><ext> without duplicates."""
    data = _read_export_media(src_path)
    if data is None:
        return None

    digest = hashlib.sha256(data).hexdigest()[:16]
    ext = src_path.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
        ext = ""

    _make_private_directory(attachments_dir, None)
    dest = _vault_file(attachments_dir, f"{digest}{ext}")
    if dest.exists():
        return (dest.name, False) if _read_export_media(dest) == data else None

    with private_output(dest, "wb", replace=False) as out:
        out.write(data)
    return dest.name, True


def _resolve_message_media_and_transcript(
    msg: Mapping[str, Any],
    *,
    session_id: str,
    attachments_dir: Path,
    media_manager: Optional[Any],
    multimodal_index: Optional[Any],
    redact: bool,
) -> Tuple[Optional[str], bool, bool, Optional[str]]:
    """Resolve/derive local media into content-hashed attachments/ and look up voice transcripts.

    Returns ``(stored_filename, created_new, media_skipped, voice_transcript)``.
    """
    stored_name: Optional[str] = None
    created_new = False
    media_skipped = False

    # 1. Direct local file paths attached to message dict
    for key in ("media_path", "file_path", "local_path", "audio_path", "image_path"):
        raw_path = msg.get(key)
        if raw_path:
            res = _store_media_by_hash(Path(str(raw_path)), attachments_dir)
            if res is not None:
                stored_name, created_new = res
                break
            media_skipped = True

    msg_type = _safe_int(msg.get("type"), 0)
    source_id = str(msg.get("server_id") or msg.get("local_id") or "").strip()

    # 2. MediaManager derivation for images, voice notes, videos, and file attachments
    if stored_name is None and media_manager is not None and source_id and source_id != "0":
        try:
            derived_path: Optional[Path] = None
            if msg_type == 3:
                derived = media_manager.derive_image("default", session_id, source_id)
                raw_out = derived.get("image_path") or derived.get("path")
                if raw_out:
                    derived_path = Path(str(raw_out))
            elif msg_type == 34:
                derived = media_manager.derive_audio("default", session_id, source_id)
                raw_out = derived.get("wav_path") or derived.get("path")
                if raw_out:
                    derived_path = Path(str(raw_out))
            elif msg_type == 43 or _is_file_attachment_msg(msg):
                derived = media_manager.export_media("default", session_id, source_id)
                raw_out = derived.get("exported_path") or derived.get("path")
                if raw_out:
                    derived_path = Path(str(raw_out))

            if derived_path is not None:
                res = _store_media_by_hash(derived_path, attachments_dir)
                if res is not None:
                    stored_name, created_new = res
                    media_skipped = False
                else:
                    media_skipped = True
        except UnsupportedWXGFError:
            raise
        except (
            FileNotFoundError,
            MediaDecodeError,
            AudioDecoderUnavailableError,
            OSError,
            ValueError,
            RuntimeError,
        ) as exc:
            logger.debug("Skipping unavailable media (%s)", type(exc).__name__)
            media_skipped = True

    # 3. Inline voice transcript (explicit field or MultimodalIndex lookup)
    transcript: Optional[str] = None
    explicit_tr = msg.get("voice_transcript") or msg.get("transcript")
    if isinstance(explicit_tr, str) and explicit_tr.strip():
        transcript = explicit_tr.strip()
    elif msg_type == 34 and multimodal_index is not None and hasattr(multimodal_index, "get_voice_transcript"):
        candidates = [str(msg.get("server_id") or ""), str(msg.get("local_id") or "")]
        found = multimodal_index.get_voice_transcript(session_id, candidates)
        if found:
            transcript = found.strip()

    if transcript and redact:
        transcript = _redact_export_text(transcript)

    return stored_name, created_new, media_skipped, transcript


def _update_frontmatter_metadata(
    text: str,
    *,
    exported_at: str,
    added_count: int,
    total_count: int,
) -> str:
    """Update only exported_at and message_count in existing YAML frontmatter; preserve all other keys verbatim."""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return text

    fm_body = match.group(1)
    newline_sep = "\r\n" if "\r\n" in text[: match.end()] else "\n"
    updated_body = fm_body

    if _FM_EXPORTED_AT_RE.search(updated_body):
        updated_body = _FM_EXPORTED_AT_RE.sub(
            lambda m: f"{m.group(1)}{json.dumps(exported_at, ensure_ascii=False)}",
            updated_body,
            count=1,
        )

    count_match = _FM_MSG_COUNT_RE.search(updated_body)
    if count_match:
        new_count = int(count_match.group(2)) + max(0, int(added_count))
        updated_body = _FM_MSG_COUNT_RE.sub(
            lambda m: f"{m.group(1)}{new_count}",
            updated_body,
            count=1,
        )
    elif _FM_MSG_COUNT_ANY_RE.search(updated_body):
        updated_body = _FM_MSG_COUNT_ANY_RE.sub(
            lambda m: f"{m.group(1)}{int(total_count)}",
            updated_body,
            count=1,
        )

    if updated_body == fm_body:
        return text
    return f"---{newline_sep}{updated_body}{newline_sep}---{match.group(2)}{text[match.end():]}"


def _find_managed_block(text: str) -> Optional[Tuple[int, int, str, str, str]]:
    """Locate the innermost valid managed-block fence pair (canonical or legacy)."""
    for start_marker, end_marker, mode in _MARKER_PAIRS:
        end_idx = text.rfind(end_marker)
        if end_idx < 0:
            continue
        start_idx = text.rfind(start_marker, 0, end_idx)
        if start_idx >= 0:
            return start_idx, end_idx, start_marker, end_marker, mode
    return None


def _last_date_heading(block_text: str) -> Optional[str]:
    matches = _DATE_HEADING_RE.findall(block_text)
    return matches[-1] if matches else None


def merge_managed_block(
    existing_text: str,
    new_block_body: str,
    *,
    exported_at: str,
    added_count: int,
    total_count: int,
) -> Tuple[str, str]:
    """Append rendered messages into an existing note's managed block without clobbering user content."""
    updated_base = _update_frontmatter_metadata(
        existing_text,
        exported_at=exported_at,
        added_count=added_count,
        total_count=total_count,
    )
    found = _find_managed_block(updated_base)
    body_clean = new_block_body.strip()

    if found is None:
        # Safe append fallback: preserve 100% of existing text verbatim (including broken/single markers)
        prefix = updated_base.rstrip("\n")
        sep = "\n\n" if prefix else ""
        merged = f"{prefix}{sep}{MANAGED_START}\n{body_clean}\n{MANAGED_END}\n"
        return merged, "append_fallback"

    start_idx, end_idx, start_marker, end_marker, mode = found
    before = updated_base[:start_idx]
    existing_inner = updated_base[start_idx + len(start_marker) : end_idx]
    after = updated_base[end_idx + len(end_marker) :]

    inner_trimmed = existing_inner.strip("\n")
    if inner_trimmed.strip():
        sep = "\n\n" if body_clean.startswith("## ") else "\n"
        combined_inner = f"\n{inner_trimmed}{sep}{body_clean}\n"
    else:
        combined_inner = f"\n{body_clean}\n"

    merged = f"{before}{start_marker}{combined_inner}{end_marker}{after}"
    return merged, mode


def pending_image_ids(entry: Mapping[str, Any] | None) -> list[int]:
    values = (entry or {}).get("pending_images")
    if not isinstance(values, list):
        return []
    return [v for v in values if type(v) is int and 0 < v < 2**63]


def _pending_image_marker(session: str, msg: Mapping[str, Any]) -> str:
    key = f"{session}:{_message_canonical_id(msg)}"
    return f"<!-- pending-image:{hashlib.sha256(key.encode()).hexdigest()} -->"


def _render_incremental_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    session_id: str,
    session_name: str,
    attachments_dir: Path,
    clippings_dir: Path,
    out_dir_resolved: Path,
    dedup_keys: Dict[str, str],
    tags_list: Sequence[str],
    with_media: bool,
    clippings: bool,
    media_manager: Optional[Any],
    multimodal_index: Optional[Any],
    redact: bool,
    last_existing_date: Optional[str] = None,
    privacy_policy: Optional[PrivacyPolicy] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Render newly arrived messages into Markdown lines and handle media/clippings side effects."""
    pending_images: list[int] = []
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for raw_msg in messages:
        msg = dict(raw_msg)
        ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
        dt = _safe_dt_utc(ts)
        date_key = dt.strftime("%Y-%m-%d") if dt is not None else "undated"
        grouped.setdefault(date_key, []).append(msg)

    lines: List[str] = []
    copied_media: List[str] = []
    reused_media = 0
    skipped_media = 0
    clippings_created: List[str] = []
    clippings_reused = 0

    for idx_date, (date_key, entries) in enumerate(grouped.items()):
        if idx_date == 0 and last_existing_date == date_key:
            pass
        else:
            if lines:
                lines.append("")
            lines.append(f"## {date_key}")
            lines.append("")

        for msg in entries:
            ts = _parse_ts(msg.get("create_time") or msg.get("ts") or msg.get("time"))
            dt = _safe_dt_utc(ts)
            hm = dt.strftime("%H:%M:%S") if dt is not None else str(msg.get("time") or "--:--")
            speaker_raw = str(
                msg.get("sender") or msg.get("sender_name") or msg.get("sender_wxid") or "Unknown"
            )
            if redact:
                speaker_raw = _redact_export_text(speaker_raw)
                hm = _redact_export_text(hm)
            speaker_link = f"[[{_safe_obsidian_wikilink_label(speaker_raw)}]]"
            recalled_tag = " *(recalled)*" if msg.get("recalled") else ""

            # Strip group prefix before rich XML parsing so type=49 cards parse cleanly in groups
            parse_input = dict(msg)
            if isinstance(parse_input.get("content"), str):
                parse_input["content"] = strip_group_sender_prefix(
                    parse_input["content"],
                    sender_wxid=str(msg.get("sender_wxid") or "").strip() or None,
                )
            parsed = _parse_rich_content(
                parse_input,
                redact=redact,
                privacy_policy=privacy_policy,
                session_meta_map=session_meta_map,
            )
            parse_input.clear()
            body_text = parsed["text"].replace("\r\n", "\n").replace("\r", "\n")
            body_text = _neutralize_managed_markers(body_text)

            if "\n" in body_text:
                first_line, rest = body_text.split("\n", 1)
                lines.append(f"- **{hm}** {speaker_link}{recalled_tag}: {first_line}")
                for sub_line in rest.splitlines():
                    lines.append(f"  {sub_line}")
            else:
                lines.append(f"- **{hm}** {speaker_link}{recalled_tag}: {body_text}")

            url = parsed["url"] if redact else sanitize_clipping_url(parsed["url"])
            sanitized_url = _neutralize_managed_markers(url)
            if sanitized_url:
                lines.append(f"  - Link: {sanitized_url}")

            if parsed.get("mini_program"):
                mp_line = _mini_program_detail_line(parsed["mini_program"])
                if mp_line:
                    lines.append(f"  - Mini program: {_neutralize_managed_markers(mp_line)}")

            if clippings:
                clip = extract_article_clipping(msg, session_name=session_name, redact=redact)
                if clip is not None:
                    clip_wikilink, clip_path, created = _write_clipping_if_new(
                        clip,
                        clippings_dir,
                        out_dir_resolved,
                        dedup_keys,
                        tags=tags_list,
                    )
                    if created and clip_path is not None:
                        clippings_created.append(str(clip_path))
                    else:
                        clippings_reused += 1
                    lines.append(f"  - Clipping: [[{clip_wikilink}]]")

            if parsed["reply_to"]:
                rt = parsed["reply_to"]
                ref_quote = _neutralize_managed_markers(rt["quote"] or "")
                ref_link = f"[[{_safe_obsidian_wikilink_label(rt['speaker'])}]]"
                lines.append(f"> [!quote] Reply to {ref_link}")
                for qline in ref_quote.replace("\r\n", "\n").splitlines() or [""]:
                    lines.append(f"> {qline}")

            if parsed["merged_items"]:
                mtitle = parsed["merged_title"] or "Merged Forward"
                mtitle = _neutralize_managed_markers(mtitle)
                lines.append(f"> [!quote] Merged Forward: {mtitle}")
                for item in parsed["merged_items"]:
                    sp_link = f"[[{_safe_obsidian_wikilink_label(item['speaker'])}]]"
                    raw_time = _neutralize_managed_markers(str(item["time"])) if item["time"] else ""
                    t_label = f"[{raw_time}] " if raw_time else ""
                    content_line = item["content"].replace("\r\n", " ").replace("\n", " ")
                    content_line = _neutralize_managed_markers(content_line)
                    lines.append(f"> - {t_label}{sp_link}: {content_line}")

            if with_media:
                try:
                    stored_name, created_new, media_skipped, voice_transcript = (
                        _resolve_message_media_and_transcript(
                            msg,
                            session_id=session_id,
                            attachments_dir=attachments_dir,
                            media_manager=media_manager,
                            multimodal_index=multimodal_index,
                            redact=redact,
                        )
                    )
                except UnsupportedWXGFError:
                    server_id = _safe_int(msg.get("server_id"), 0)
                    if server_id > 0:
                        pending_images.append(server_id)
                        lines.append("  " + _pending_image_marker(session_id, msg))
                    skipped_media += 1
                    continue
                if stored_name:
                    if created_new:
                        copied_media.append(stored_name)
                    else:
                        reused_media += 1
                    prefix = "!" if Path(stored_name).suffix.lower() in _EMBED_EXTS else ""
                    lines.append(f"  {prefix}[[attachments/{stored_name}]]")
                elif media_skipped:
                    skipped_media += 1

                if voice_transcript:
                    safe_tr = _neutralize_managed_markers(voice_transcript)
                    lines.append("  > [!note] Voice Transcript")
                    for tline in safe_tr.replace("\r\n", "\n").splitlines():
                        lines.append(f"  > {tline}")
            msg.pop("content", None)

    return "\n".join(lines), {
        "pending_images": pending_images,
        "copied_media": copied_media,
        "reused_media": reused_media,
        "skipped_media": skipped_media,
        "clippings_created": clippings_created,
        "clippings_reused": clippings_reused,
    }


def _build_new_session_note(
    session_name: str,
    session_id: str,
    exported_at: str,
    message_count: int,
    tags_list: Sequence[str],
    rendered_body: str,
) -> str:
    safe_title = _neutralize_managed_markers(str(session_name))
    safe_sid = _neutralize_managed_markers(str(session_id))
    lines: List[str] = [
        "---",
        f"title: {json.dumps(safe_title, ensure_ascii=False)}",
        f"session: {json.dumps(safe_sid, ensure_ascii=False)}",
        f"exported_at: {json.dumps(exported_at, ensure_ascii=False)}",
        f"message_count: {int(message_count)}",
        "tags:",
    ]
    if tags_list:
        for tg in tags_list:
            lines.append(f"  - {json.dumps(_neutralize_managed_markers(tg), ensure_ascii=False)}")
    else:
        lines.append("  []")
    heading_title = safe_title.replace("\r", " ").replace("\n", " ").strip() or "WeChat Chat"
    lines.extend([
        "---",
        "",
        f"# {heading_title}",
        "",
        MANAGED_START,
        rendered_body.strip(),
        MANAGED_END,
        "",
    ])
    return "\n".join(lines)


def _is_favorite_excluded(
    fav: Mapping[str, Any],
    policy: PrivacyPolicy,
    meta_map: Mapping[str, Mapping[str, Any]],
    name_index: Mapping[str, List[Mapping[str, Any]]],
) -> bool:
    if policy.is_empty:
        return False
    fav_tags = fav.get("tags")
    if fav_tags and policy.is_excluded("", tags=fav_tags):
        return True

    chat_id = str(fav.get("chat") or "").strip()
    chat_name = str(fav.get("chat_name") or "").strip()
    if chat_id or chat_name:
        chat_meta = meta_map.get(chat_id) or {}
        if policy.is_excluded(
            chat_id,
            display_name=chat_name or str(chat_meta.get("display_name") or ""),
            remark=str(chat_meta.get("remark") or ""),
            tags=chat_meta.get("tags"),
            nick_name=str(chat_meta.get("nick_name") or ""),
            alias=str(chat_meta.get("alias") or ""),
            is_group=chat_meta.get("is_group") if isinstance(chat_meta.get("is_group"), bool) else None,
        ):
            return True

    from_user = str(fav.get("from_user") or "").strip()
    from_name = str(fav.get("from_name") or "").strip()
    if from_user or from_name:
        if policy._is_person_excluded(from_user, from_name, meta_map, name_index, chat_id):
            return True
    return False


def _favorite_hash(fav: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(fav, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]


def _sync_favorites_into_vault(
    favorites: Sequence[Mapping[str, Any]],
    *,
    out_dir_resolved: Path,
    clippings_dir: Path,
    state: Dict[str, Any],
    tags_list: Sequence[str],
    clippings: bool,
    privacy_policy: Optional[PrivacyPolicy | PolicyProvider],
    session_meta_map: Mapping[str, Mapping[str, Any]] | SessionMetaIndex,
    redact: bool,
    wm_path: Optional[Path] = None,
    session_meta_index: Optional[SessionMetaIndex] = None,
) -> Dict[str, Any]:
    """Incrementally export PrivacyPolicy-filtered Favorites into Favorites/ (or Clippings/ for URLs)."""
    def _current_policy() -> PrivacyPolicy:
        if isinstance(privacy_policy, PolicyProvider):
            return privacy_policy.get()
        if callable(privacy_policy):
            return privacy_policy()
        return privacy_policy or PrivacyPolicy()

    cached_meta_index: Optional[SessionMetaIndex] = (
        session_meta_index
        if session_meta_index is not None
        else (session_meta_map if isinstance(session_meta_map, SessionMetaIndex) else None)
    )
    raw_meta_map: Mapping[str, Mapping[str, Any]] = (
        cached_meta_index.meta_map if cached_meta_index is not None else session_meta_map
    )

    def _get_meta_index(active_policy: PrivacyPolicy) -> SessionMetaIndex:
        nonlocal cached_meta_index
        if active_policy.is_empty:
            return SessionMetaIndex.empty()
        if cached_meta_index is None:
            meta_copy = dict(raw_meta_map)
            cached_meta_index = SessionMetaIndex(
                meta_copy,
                name_index=active_policy.build_name_meta_index(meta_copy),
            )
        return cached_meta_index

    fav_state = state.setdefault(
        "favorites",
        {"last_update_time": 0, "last_local_id": 0, "synced_ids": []},
    )
    synced_id_set = {str(x) for x in fav_state.get("synced_ids", []) if str(x)}
    last_ut = _safe_int(fav_state.get("last_update_time"), 0)
    last_lid = _safe_int(fav_state.get("last_local_id"), 0)
    dedup_keys: Dict[str, str] = state.setdefault("clippings", {}).setdefault("dedup_keys", {})

    favorites_dir = out_dir_resolved / "Favorites"
    synced_files: List[str] = []
    clipping_files: List[str] = []
    skipped_existing = 0
    changed = False

    # Process chronologically so watermarks advance deterministically
    ordered = sorted(
        (dict(f) for f in favorites if isinstance(f, Mapping)),
        key=lambda item: (
            _safe_int(item.get("update_time") or item.get("create_time"), 0),
            _safe_int(item.get("local_id") or item.get("fav_id"), 0),
        ),
    )

    for raw_fav in ordered:
        policy = _current_policy()
        meta_index = _get_meta_index(policy)
        fav = filter_favorite(policy, raw_fav, meta_index)
        if fav is None:
            continue
        if _is_favorite_excluded(fav, policy, meta_index.meta_map, meta_index.name_index):
            continue

        lid = _safe_int(fav.get("local_id") or fav.get("fav_id"), 0)
        ut = _safe_int(fav.get("update_time") or fav.get("create_time"), 0)
        legacy = fav.pop("_legacy_favorite", None)
        fav_key = str(lid) if lid else _favorite_hash(fav)

        if fav_key in synced_id_set or (not lid and legacy and _favorite_hash(legacy) in synced_id_set):
            skipped_existing += 1
            continue

        raw_title = str(fav.get("title") or "").strip()
        raw_desc = str(fav.get("description") or "").strip()
        raw_text = str(fav.get("text") or "").strip()
        raw_source = str(fav.get("source") or fav.get("source_name") or "").strip()
        raw_from = str(fav.get("from_name") or fav.get("from_user") or "Unknown").strip() or "Unknown"
        raw_chat = str(fav.get("chat_name") or fav.get("chat") or "").strip()
        raw_type = str(fav.get("type_name") or fav.get("type") or "favorite").strip()
        raw_tags = _normalize_tags(fav.get("tags"))
        safe_url = sanitize_clipping_url(fav.get("url") or "", redact=redact)

        if redact:
            raw_title = _redact_export_text(raw_title)
            raw_desc = _redact_export_text(raw_desc)
            raw_text = _redact_export_text(raw_text)
            raw_source = _redact_export_text(raw_source)
            raw_from = _redact_export_text(raw_from)
            raw_chat = _redact_export_text(raw_chat)
            raw_tags = [_redact_export_text(str(t)) for t in raw_tags if str(t).strip()]

        dt = _safe_dt_utc(ut)
        shared_at = dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt is not None else ""
        title = (
            raw_title
            or (raw_desc[:80].strip() if raw_desc else "")
            or (raw_text[:80].strip() if raw_text else "")
            or f"Favorite {fav_key}"
        ).replace("\r", " ").replace("\n", " ").strip()

        if clippings and safe_url:
            clip_item = {
                "title": title,
                "url": safe_url,
                "description": raw_desc or raw_text,
                "source": raw_source or (urlsplit(safe_url).hostname or "Favorites"),
                "shared_by": raw_from,
                "shared_in": raw_chat,
                "shared_at": shared_at,
                "dedup_key": hashlib.sha256(safe_url.encode("utf-8")).hexdigest()[:16],
            }
            _, clip_path, created = _write_clipping_if_new(
                clip_item,
                clippings_dir,
                out_dir_resolved,
                dedup_keys,
                tags=list(tags_list) + raw_tags + ["favorite"],
                extra_frontmatter={"favorite_id": fav_key},
            )
            if created and clip_path is not None:
                clipping_files.append(str(clip_path))
                synced_files.append(str(clip_path))
            else:
                skipped_existing += 1
        else:
            stem = _safe_filename_stem(title, fallback=f"favorite-{fav_key}")[:72]
            fav_filename = f"{stem}-fav{fav_key}.md"
            fav_path = _vault_file(favorites_dir, fav_filename)
            if fav_path.exists():
                if fav_path.is_symlink() or not fav_path.is_file():
                    raise ValueError(f"Refusing non-regular favorite target: {fav_filename}")
                skipped_existing += 1
            else:
                note_tags = _normalize_tags(
                    list(tags_list) + raw_tags + ["favorite"],
                    default=["favorite", "wechat"],
                )
                lines: List[str] = [
                    "---",
                    f"title: {json.dumps(title, ensure_ascii=False)}",
                    f"favorite_id: {json.dumps(fav_key, ensure_ascii=False)}",
                    f"type: {json.dumps(raw_type, ensure_ascii=False)}",
                    f"source: {json.dumps(raw_source or 'Favorites', ensure_ascii=False)}",
                    f"shared_by: {json.dumps(raw_from, ensure_ascii=False)}",
                ]
                if raw_chat:
                    lines.append(f"shared_in: {json.dumps(raw_chat, ensure_ascii=False)}")
                if shared_at:
                    lines.append(f"shared_at: {json.dumps(shared_at, ensure_ascii=False)}")
                if safe_url:
                    lines.append(f"url: {json.dumps(safe_url, ensure_ascii=False)}")
                lines.append("tags:")
                for tg in note_tags:
                    lines.append(f"  - {json.dumps(tg, ensure_ascii=False)}")
                lines.extend(["---", "", f"# {title}", ""])
                if safe_url:
                    lines.append(f"- **URL**: [{safe_url}]({safe_url})")
                lines.append(f"- **From**: [[{_safe_obsidian_wikilink_label(raw_from)}]]")
                if raw_chat and raw_chat != raw_from:
                    lines.append(f"- **Chat**: [[{_safe_obsidian_wikilink_label(raw_chat)}]]")
                if shared_at:
                    lines.append(f"- **Saved at**: {shared_at}")
                body_content = raw_text or raw_desc
                if body_content:
                    lines.extend(["", body_content])
                lines.append("")
                with private_output(fav_path, "w", replace=False) as out:
                    out.write("\n".join(lines))
                synced_files.append(str(fav_path))

        synced_id_set.add(fav_key)
        if (ut, lid) > (last_ut, last_lid):
            last_ut, last_lid = ut, lid
        fav_state["last_update_time"] = last_ut
        fav_state["last_local_id"] = last_lid
        fav_state["synced_ids"] = sorted(synced_id_set)
        changed = True
        if wm_path is not None:
            save_obsidian_watermark(wm_path, state)

    return {
        "changed": changed,
        "synced": len(synced_files),
        "skipped_existing": skipped_existing,
        "files": synced_files,
        "clipping_files": clipping_files,
    }


def _resolve_session_note_path(
    out_dir_resolved: Path,
    session_id: str,
    session_name: str,
    stored_entry: Optional[Mapping[str, Any]],
    used_filenames: set[str],
) -> Path:
    """Resolve a deterministic, traversal-free Markdown filename for a session."""
    if stored_entry and isinstance(stored_entry.get("filename"), str):
        stored_name = stored_entry["filename"].strip()
        if (
            stored_name
            and stored_name.endswith(".md")
            and Path(stored_name).name == stored_name
            and ".." not in stored_name
        ):
            used_filenames.add(stored_name.casefold())
            return _vault_file(out_dir_resolved, stored_name)
        raise ValueError("Invalid session filename in Obsidian watermark")

    base_stem = _safe_filename_stem(session_name, fallback="wechat-session")
    stem = base_stem
    fname = f"{stem}.md"
    if fname.casefold() in used_filenames:
        suffix = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:8]
        stem = f"{base_stem}-{suffix}"
        fname = f"{stem}.md"
        counter = 2
        while fname.casefold() in used_filenames:
            fname = f"{base_stem}-{suffix}-{counter}.md"
            counter += 1
    used_filenames.add(fname.casefold())
    return _vault_file(out_dir_resolved, fname)


def _note_digest(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _recover_note_write(vault: Path, wm_path: Path, pending_path: Path, state: Dict[str, Any]) -> bool:
    """Resolve a crash between publishing a note and committing its watermark."""
    try:
        with open_private_input(pending_path, require_owner=True) as fh:
            pending = json.load(fh)
    except FileNotFoundError:
        return False

    if (
        not isinstance(pending, dict) or pending.get("schema") != WATERMARK_SCHEMA
        or "previous" not in pending or "before" not in pending
        or not isinstance(pending.get("after"), str) or not isinstance(pending.get("clippings"), dict)
    ):
        raise ValueError("Invalid pending Obsidian sync record")
    sid = pending.get("session")
    entry = pending.get("entry")
    if not isinstance(sid, str) or not isinstance(entry, dict) or not entry.get("filename"):
        raise ValueError("Invalid pending Obsidian session")
    note = _resolve_session_note_path(vault, sid, "", entry, set())
    try:
        with open_private_input(note) as fh:
            digest = _note_digest(fh.read())
    except FileNotFoundError:
        digest = None
    applied = False
    current = state["sessions"].get(sid)
    if current != entry:
        if current != pending["previous"]:
            raise ValueError("Watermark changed during interrupted Obsidian sync")
        if digest == pending["after"]:
            state["sessions"][sid] = entry
            state["clippings"]["dedup_keys"].update(pending["clippings"])
            save_obsidian_watermark(wm_path, state)
            applied = True
        elif digest != pending["before"]:
            raise ValueError("Note changed during interrupted Obsidian sync")
    pending_path.unlink()
    return applied


def sync_obsidian_vault(
    sessions_messages: Mapping[str, Sequence[Mapping[str, Any]]],
    output_dir: Path | str,
    *,
    session_names: Optional[Mapping[str, str]] = None,
    watermark_file: Optional[Path | str] = None,
    tags: Optional[Sequence[str] | str] = None,
    with_media: bool = False,
    clippings: bool = False,
    all_favorites: bool = False,
    favorites: Optional[Sequence[Mapping[str, Any]]] = None,
    media_manager: Optional[Any] = None,
    multimodal_index: Optional[Any] = None,
    privacy_policy: Optional[PrivacyPolicy | PolicyProvider] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]] | SessionMetaIndex] = None,
    redact: bool = False,
) -> Dict[str, Any]:
    """Incrementally sync sessions, media, clippings, and favorites into an Obsidian vault.

    Strict no-op idempotency: when no pending image resolves and 0 new messages/clippings/favorites exist past the
    watermark, neither Markdown notes nor the watermark state file are rewritten.
    """
    out_dir = Path(output_dir)
    _make_private_directory(out_dir, None)
    out_dir_resolved = out_dir.resolve()

    wm_path = (
        Path(watermark_file).expanduser()
        if watermark_file is not None
        else (out_dir_resolved / DEFAULT_WATERMARK_FILENAME)
    )
    wm_path = _reject_path_symlinks(wm_path, check_leaf=True)
    with cross_process_file_lock(wm_path):
        return _sync_locked(
            sessions_messages, out_dir_resolved, wm_path, session_names=session_names, tags=tags,
            with_media=with_media, clippings=clippings, all_favorites=all_favorites, favorites=favorites,
            media_manager=media_manager, multimodal_index=multimodal_index, privacy_policy=privacy_policy,
            session_meta_map=session_meta_map, redact=redact,
        )


def _sync_locked(
    sessions_messages: Mapping[str, Sequence[Mapping[str, Any]]],
    out_dir_resolved: Path,
    wm_path: Path,
    *,
    session_names: Optional[Mapping[str, str]],
    tags: Optional[Sequence[str] | str],
    with_media: bool,
    clippings: bool,
    all_favorites: bool,
    favorites: Optional[Sequence[Mapping[str, Any]]],
    media_manager: Optional[Any],
    multimodal_index: Optional[Any],
    privacy_policy: Optional[PrivacyPolicy | PolicyProvider],
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]] | SessionMetaIndex],
    redact: bool,
) -> Dict[str, Any]:
    state = load_obsidian_watermark(wm_path)
    pending_path = wm_path.with_name(f".{wm_path.name}.pending")
    state_dirty = _recover_note_write(out_dir_resolved, wm_path, pending_path, state)

    def _current_policy() -> PrivacyPolicy:
        if isinstance(privacy_policy, PolicyProvider):
            return privacy_policy.get()
        if callable(privacy_policy):
            return privacy_policy()
        return privacy_policy or PrivacyPolicy()

    cached_meta_index: Optional[SessionMetaIndex] = (
        session_meta_map if isinstance(session_meta_map, SessionMetaIndex) else None
    )
    meta_map = dict(cached_meta_index.meta_map if cached_meta_index is not None else (session_meta_map or {}))

    def _get_meta_index(active_policy: PrivacyPolicy) -> SessionMetaIndex:
        nonlocal cached_meta_index
        if active_policy.is_empty:
            return SessionMetaIndex.empty()
        if cached_meta_index is None:
            cached_meta_index = SessionMetaIndex(
                meta_map,
                name_index=active_policy.build_name_meta_index(meta_map),
            )
        return cached_meta_index

    tags_list = _normalize_tags(tags, default=["wechat"])
    if redact:
        tags_list = [_redact_export_text(tag) for tag in tags_list]

    attachments_dir = out_dir_resolved / "attachments"
    clippings_dir = out_dir_resolved / "Clippings"
    dedup_keys: Dict[str, str] = state.setdefault("clippings", {}).setdefault("dedup_keys", {})
    sessions_state: Dict[str, Dict[str, Any]] = state.setdefault("sessions", {})

    used_filenames: set[str] = {
        str(v.get("filename") or "").casefold()
        for v in sessions_state.values()
        if isinstance(v, Mapping) and v.get("filename")
    }

    exported_at = _utc_now_iso()
    file_results: List[Dict[str, Any]] = []
    all_clippings_created: List[str] = []
    total_clippings_reused = 0
    total_media_copied = 0
    total_media_reused = 0
    total_media_skipped = 0
    total_new_messages = 0
    sessions_updated = 0
    sessions_unchanged = 0

    for raw_sid, raw_msgs in sorted(sessions_messages.items(), key=lambda pair: str(pair[0])):
        sid = str(raw_sid or "").strip()
        if not sid:
            continue
        policy = _current_policy()
        meta_index = _get_meta_index(policy)
        s_meta = meta_map.get(sid) or {}
        resolved_name = str(
            (session_names or {}).get(sid)
            or s_meta.get("display_name")
            or next(
                (
                    m.get("session_display_name")
                    for m in raw_msgs
                    if isinstance(m, Mapping) and m.get("session_display_name")
                ),
                None,
            )
            or sid
        )
        if is_session_excluded(policy, sid, meta_index, extra_display=resolved_name):
            continue

        # Filter individual messages fail-closed before watermark check/rendering
        visible_msgs: List[Dict[str, Any]] = []
        for raw_m in raw_msgs:
            if not isinstance(raw_m, Mapping):
                continue
            m_copy = dict(raw_m)
            m_copy.setdefault("session", sid)
            if not policy.is_empty:
                filtered = policy.filter_message(
                    m_copy,
                    session_meta_map=meta_index.meta_map,
                    _name_index=meta_index.name_index,
                )
                if filtered is None:
                    continue
                m_copy = filtered
            visible_msgs.append(m_copy)

        sorted_msgs = _sort_messages_for_sync(visible_msgs)
        display_title = _redact_export_text(resolved_name) if redact else resolved_name
        display_sid = _redact_export_text(sid) if redact else sid
        stored_entry = sessions_state.get(sid)
        if redact and stored_entry:
            stored_name = Path(str(stored_entry.get("filename") or "")).stem
            if _redact_export_text(stored_name) != stored_name:
                raise ValueError("Existing note filename contains personal data. Use a separate redacted vault.")
        raw_stored_ids = stored_entry.get("last_second_ids") if stored_entry else None
        stored_ids: Optional[List[str]] = (
            [str(x) for x in raw_stored_ids if str(x)]
            if isinstance(raw_stored_ids, list)
            else None
        )
        seen_last_second_ids = set(stored_ids or ())
        new_msgs = [m for m in sorted_msgs if is_new_sync_message(m, stored_entry, seen_last_second_ids)]

        # Retry only previously skipped, still-visible images in the managed block.
        repaired = None
        pending = set(pending_image_ids(stored_entry))
        if with_media and media_manager and pending:
            note = _resolve_session_note_path(out_dir_resolved, sid, display_title, stored_entry, used_filenames)
            if note.is_file():
                with open_private_input(note, mode="r") as fh:
                    original = fh.read()
                block = _find_managed_block(original)
                if block:
                    start, end = block[:2]
                    body = original[start:end]
                    for msg in sorted_msgs:
                        server_id = _safe_int(msg.get("server_id"), 0)
                        if msg.get("type") != 3 or server_id not in pending:
                            continue
                        marker = _pending_image_marker(sid, msg)
                        if marker not in body:
                            continue
                        try:
                            name, created, _, _ = _resolve_message_media_and_transcript(
                                msg, session_id=sid, attachments_dir=attachments_dir,
                                media_manager=media_manager, multimodal_index=multimodal_index, redact=redact,
                            )
                        except UnsupportedWXGFError:
                            continue
                        if name:
                            pending.remove(server_id)
                            body = body.replace(marker, f"![[attachments/{name}]]", 1)
                            total_media_copied += int(created)
                            total_media_reused += int(not created)
                    if body != original[start:end]:
                        repaired = original[:start] + body + original[end:]

        if not new_msgs and repaired is None:
            sessions_unchanged += 1
            if stored_entry is not None:
                existing_name = str(stored_entry.get("filename") or "")
                file_results.append(
                    {
                        "path": str(out_dir_resolved / existing_name) if existing_name else "",
                        "filename": existing_name,
                        "title": display_title if redact else str(stored_entry.get("session_name") or resolved_name),
                        "session": display_sid,
                        "new_messages": 0,
                        "total_synced": _safe_int(stored_entry.get("synced_count"), 0),
                        "updated": False,
                        "mode": "unchanged",
                        "copied_media": [],
                        "media_skipped": 0,
                        "clippings_created": 0,
                        "watermark": {
                            "last_create_time": _safe_int(stored_entry.get("last_create_time"), 0),
                            "last_server_id": _safe_int(stored_entry.get("last_server_id"), 0),
                            "last_local_id": _safe_int(stored_entry.get("last_local_id"), 0),
                        },
                    }
                )
            continue

        md_path = _resolve_session_note_path(
            out_dir_resolved,
            sid,
            display_title,
            stored_entry,
            used_filenames,
        )

        if md_path == wm_path:
            raise ValueError("Obsidian watermark and session note must be different files")
        existing_text: Optional[str] = None
        last_existing_date: Optional[str] = None
        if md_path.exists():
            with open_private_input(md_path, mode="r") as fh:
                existing_text = fh.read()
            if repaired is not None:
                if existing_text != original:
                    raise RuntimeError("Note changed during pending image recovery")
                existing_text = repaired
            found_block = _find_managed_block(existing_text)
            if found_block is not None:
                s_idx, e_idx, s_mark, _, _ = found_block
                last_existing_date = _last_date_heading(
                    existing_text[s_idx + len(s_mark) : e_idx]
                )

        rendered_body, render_stats = _render_incremental_messages(
            new_msgs,
            session_id=sid,
            session_name=display_title,
            attachments_dir=attachments_dir,
            clippings_dir=clippings_dir,
            out_dir_resolved=out_dir_resolved,
            dedup_keys=dedup_keys,
            tags_list=tags_list,
            with_media=with_media,
            clippings=clippings,
            media_manager=media_manager,
            multimodal_index=multimodal_index,
            redact=redact,
            last_existing_date=last_existing_date,
            privacy_policy=policy,
            session_meta_map=meta_index.meta_map,
        )

        prev_synced = _safe_int(stored_entry.get("synced_count"), 0) if stored_entry else 0
        total_synced = prev_synced + len(new_msgs)

        if repaired is not None and not new_msgs:
            final_text, mode = repaired, "media_retry"
        elif existing_text is None:
            final_text = _build_new_session_note(
                display_title,
                display_sid,
                exported_at,
                total_synced,
                tags_list,
                rendered_body,
            )
            mode = "created"
        else:
            final_text, mode = merge_managed_block(
                existing_text,
                rendered_body,
                exported_at=exported_at,
                added_count=len(new_msgs),
                total_count=total_synced,
            )

        # Advance watermark monotonically and track canonical IDs seen at max create_time
        prev_ts = _safe_int(stored_entry.get("last_create_time"), 0) if stored_entry else 0
        max_wm = (
            (
                prev_ts,
                _safe_int(stored_entry.get("last_server_id"), 0),
                _safe_int(stored_entry.get("last_local_id"), 0),
            )
            if stored_entry
            else (0, 0, 0)
        )
        if stored_entry is not None:
            if stored_ids is not None:
                next_last_second_ids: List[str] = list(stored_ids)
            else:
                next_last_second_ids = []
                prev_sid = _safe_int(stored_entry.get("last_server_id"), 0)
                prev_lid = _safe_int(stored_entry.get("last_local_id"), 0)
                if prev_sid != 0:
                    next_last_second_ids.append(f"s:{prev_sid}")
                elif prev_lid != 0:
                    next_last_second_ids.append(f"l:{prev_lid}")
                for existing_m in sorted_msgs:
                    existing_wm = _message_watermark(existing_m)
                    if existing_wm[0] == prev_ts and not is_new_sync_message(
                        existing_m, stored_entry, seen_last_second_ids,
                    ):
                        existing_cid = _message_canonical_id(existing_m)
                        if existing_cid not in next_last_second_ids:
                            next_last_second_ids.append(existing_cid)
        else:
            next_last_second_ids = []

        next_last_second_set = set(next_last_second_ids)
        for m in new_msgs:
            cand_wm = _message_watermark(m)
            cand_id = _message_canonical_id(m)
            if cand_wm[0] > max_wm[0]:
                max_wm = cand_wm
                next_last_second_ids = [cand_id]
                next_last_second_set = {cand_id}
            else:
                if cand_wm > max_wm:
                    max_wm = cand_wm
                if cand_wm[0] == max_wm[0] and cand_id not in next_last_second_set:
                    next_last_second_ids.append(cand_id)
                    next_last_second_set.add(cand_id)

        pending.update(render_stats["pending_images"])
        sessions_state[sid] = {
            "session_name": display_title,
            "filename": md_path.name,
            "last_create_time": max_wm[0],
            "last_server_id": max_wm[1],
            "last_local_id": max_wm[2],
            "last_second_ids": next_last_second_ids,
            "synced_count": total_synced,
            **({"pending_images": sorted(pending)} if pending else {}),
        }
        # Each file is replaced atomically. Journal the transition so a retry can
        # recognize either committed version of the note without storing its text.
        with private_output(pending_path, "w", replace=False) as out:
            json.dump({
                "schema": WATERMARK_SCHEMA, "session": sid, "previous": stored_entry,
                "entry": sessions_state[sid], "clippings": dedup_keys if clippings else {},
                "before": _note_digest(original if repaired is not None else existing_text),
                "after": _note_digest(final_text),
            }, out, ensure_ascii=False)
        with private_output(md_path, "w") as out:
            out.write(final_text)
        save_obsidian_watermark(wm_path, state)
        pending_path.unlink()
        state_dirty = True
        sessions_updated += 1
        total_new_messages += len(new_msgs)
        total_media_copied += len(render_stats["copied_media"])
        total_media_reused += int(render_stats["reused_media"])
        total_media_skipped += int(render_stats["skipped_media"])
        all_clippings_created.extend(render_stats["clippings_created"])
        total_clippings_reused += int(render_stats["clippings_reused"])

        file_results.append(
            {
                "path": str(md_path),
                "filename": md_path.name,
                "title": display_title,
                "session": display_sid,
                "new_messages": len(new_msgs),
                "total_synced": total_synced,
                "updated": True,
                "mode": mode,
                "copied_media": render_stats["copied_media"],
                "media_skipped": int(render_stats["skipped_media"]),
                "clippings_created": len(render_stats["clippings_created"]),
                "watermark": {
                    "last_create_time": max_wm[0],
                    "last_server_id": max_wm[1],
                    "last_local_id": max_wm[2],
                },
            }
        )

    fav_summary = {
        "changed": False,
        "synced": 0,
        "skipped_existing": 0,
        "files": [],
        "clipping_files": [],
    }
    if all_favorites and favorites:
        fav_policy = privacy_policy if (isinstance(privacy_policy, PolicyProvider) or callable(privacy_policy)) else _current_policy()
        fav_meta_index = cached_meta_index
        if fav_meta_index is None and not _current_policy().is_empty:
            fav_meta_index = _get_meta_index(_current_policy())
        fav_summary = _sync_favorites_into_vault(
            favorites,
            out_dir_resolved=out_dir_resolved,
            clippings_dir=clippings_dir,
            state=state,
            tags_list=tags_list,
            clippings=clippings,
            privacy_policy=fav_policy,
            session_meta_map=meta_map,
            redact=redact,
            wm_path=wm_path,
            session_meta_index=fav_meta_index,
        )
        if fav_summary["changed"]:
            state_dirty = True
            all_clippings_created.extend(fav_summary["clipping_files"])

    return {
        "output_dir": str(out_dir_resolved),
        "watermark_file": str(wm_path),
        "changed": state_dirty,
        "new_message_count": total_new_messages,
        "sessions_updated": sessions_updated,
        "sessions_unchanged": sessions_unchanged,
        "files": file_results,
        "clippings": {
            "created": len(all_clippings_created),
            "skipped_existing": total_clippings_reused,
            "files": all_clippings_created,
        },
        "favorites": {
            "synced": fav_summary["synced"],
            "skipped_existing": fav_summary["skipped_existing"],
            "files": fav_summary["files"],
        },
        "media": {
            "copied": total_media_copied,
            "reused": total_media_reused,
            "skipped": total_media_skipped,
        },
        "tags": tags_list,
    }


def export_obsidian_incremental(
    session_name: str,
    messages: Sequence[Mapping[str, Any]],
    output_dir: Path | str,
    *,
    session_id: Optional[str] = None,
    watermark_file: Optional[Path | str] = None,
    tags: Optional[Sequence[str] | str] = None,
    with_media: bool = False,
    clippings: bool = False,
    all_favorites: bool = False,
    favorites: Optional[Sequence[Mapping[str, Any]]] = None,
    media_manager: Optional[Any] = None,
    multimodal_index: Optional[Any] = None,
    privacy_policy: Optional[PrivacyPolicy] = None,
    session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
    redact: bool = False,
) -> Dict[str, Any]:
    """Convenience single-session wrapper over ``sync_obsidian_vault``."""
    resolved_sid = str(
        session_id
        or next(
            (m.get("session") for m in messages if isinstance(m, Mapping) and m.get("session")),
            None,
        )
        or session_name
    )
    return sync_obsidian_vault(
        {resolved_sid: messages},
        output_dir,
        session_names={resolved_sid: session_name},
        watermark_file=watermark_file,
        tags=tags,
        with_media=with_media,
        clippings=clippings,
        all_favorites=all_favorites,
        favorites=favorites,
        media_manager=media_manager,
        multimodal_index=multimodal_index,
        privacy_policy=privacy_policy,
        session_meta_map=session_meta_map,
        redact=redact,
    )

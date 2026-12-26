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

"""Privacy hide-list policy and PII/secret text redaction helpers."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import html
import os
from chatvault_mcp.env import get_env_raw
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union
import unicodedata
from xml.parsers.expat import ExpatError
from xml.etree.ElementTree import Element, ParseError

_GROUP_SUFFIXES = ("@chatroom", "@im.chatroom")
_REFERMSG_OPEN_CLOSE_RE = re.compile(r"<(/?)refermsg\b([^>]*)>", re.IGNORECASE)
_QUOTED_REPLY_SPEAKER_RE = re.compile(r"\[回复\s+([^:\[\]：]{1,80})(?:\s*[:：]|\])")


# Strip BiDi embeddings/overrides/isolates (U+202A-U+202E, U+2066-U+2069),
# Arabic Letter Mark (U+061C), LRM/RLM (U+200E-U+200F), Word Joiner (U+2060),
# and zero-width obfuscators (U+200B, U+200C, U+FEFF).
# STRICTLY PRESERVES U+200D (ZWJ) and emoji variation selectors/skin-tone modifiers!
_INVISIBLE_CONTROL_RE = re.compile(
    r"[\u061c\u200b\u200c\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]"
)


def strip_invisible_controls(text: str) -> str:
    """Strip BiDi/zero-width obfuscators while preserving U+200D (ZWJ) and emoji modifiers."""
    if not isinstance(text, str) or not text:
        return text
    return _INVISIBLE_CONTROL_RE.sub("", text)


def _unescape_bounded(text: str, *, max_rounds: int = 6) -> str:
    """Iteratively decode nested HTML-escaped XML payloads with a strict round cap."""
    cur = text
    for _ in range(max_rounds):
        nxt = html.unescape(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


_FORWARD_RE = re.compile(
    r"(?:<|&(?:amp;)*lt;)(?:recorditem\b|recordinfo\b|dataitem\b|"
    r"type(?:>|&(?:amp;)*gt;)\s*(?:<!\[CDATA\[)?19(?:\]\]>)?\s*(?:<|&|$))", re.I
)
_FORWARD_CHAT_TAGS = frozenset({"realchatname", "sourcechatname", "chatroom", "chatroomid"})
_FORWARD_ID_TAGS = _FORWARD_CHAT_TAGS | {
    "sourceusername", "sourceusr", "fromusr", "fromusername", "hashusername", "chatusr", "username",
}
_FORWARD_NAME_TAGS = frozenset({"sourcename", "srcdisplayname", "displayname", "sender"})
_FORWARD_HIDDEN = "[聊天记录] [内容已隐藏]"


class ForwardPreview(str):
    """Keep the original author evidence until filtering, outside serialized compact fields."""

    __slots__ = ("source",)
    source: str


def _summary_hidden(
    line: str, excluded: Callable[[str], bool], verified: Optional[dict[str, set[str]]] = None,
) -> bool:
    # Names themselves can contain colons. Never split datadesc (message body).
    for i, ch in enumerate(line[:256]):
        if ch not in ":：" or not excluded(line[:i]):
            continue
        if verified:
            # Previews may abbreviate a body. Never authorize unrelated lines by name alone.
            bodies = verified.get(_normalize_text(line[:i]), ())
            preview = line[i + 1:].strip().rstrip(".…")
            if preview and any(body.startswith(preview) for body in bodies):
                continue
        return True
    return False


def _forward_sources(node: Element, checked: set[Element]) -> tuple[list[str], list[str], list[str]]:
    """Collect only this item's sources. Room fields cannot establish the speaker."""
    people, rooms, names = [], [], []
    for parent in (node, *node.findall("dataitemsource")):
        for child in parent:
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if tag not in _FORWARD_ID_TAGS and tag not in _FORWARD_NAME_TAGS:
                continue
            checked.add(child)
            value = strip_invisible_controls(_unescape_bounded(child.text or "")).strip()
            if not value:
                continue
            if tag in _FORWARD_NAME_TAGS:
                names.append(value)
            elif tag in _FORWARD_CHAT_TAGS or value.endswith(_GROUP_SUFFIXES):
                rooms.append(value)
            else:
                people.append(value)
    return people, rooms, names


def _forward_needs_redaction(
    text: str,
    excluded: Callable[[str], bool],
    *,
    excluded_id: Optional[Callable[[str], bool]] = None,
    is_favorite: bool = False,
    known_person: Optional[Callable[[str], bool]] = None,
    room_excluded: Optional[Callable[[str, str], bool]] = None,
) -> bool:
    """Check a complete forward or quote, including nested records and duplicated previews."""
    from chatvault_mcp.db.doc_parser import safe_xml_fromstring
    from chatvault_mcp.db.message_format import strip_group_sender_prefix

    check_id = excluded_id or excluded

    def inspect(raw: str, depth: int, *, record: bool = False, previews=None) -> bool:
        if depth > 8:
            return True
        # Decode only the envelope at this level. Globally unescaping would corrupt
        # valid XML text such as a literal '&amp;' in a forwarded message.
        for _ in range(7):
            raw = strip_group_sender_prefix(raw.strip().rstrip("\0"))
            if raw.startswith("<"):
                break
            raw = html.unescape(raw)
        root = safe_xml_fromstring(raw)
        if record and root.tag.lower() not in ("recordinfo", "datalist", "dataitem", "msg", "appmsg"):
            return True
        checked = set()
        verified = {} if previews is None else previews
        summaries = []
        found_item = False
        for node in root.iter():
            tag = node.tag.rsplit("}", 1)[-1].lower()
            value = (node.text or "").strip()
            if tag in ("dataitem", "refermsg"):
                if tag == "dataitem":
                    found_item = True
                people, rooms, names = _forward_sources(node, checked)
                if tag == "dataitem" and not people and not names:
                    return True
                if any(check_id(uid) for uid in people) or any(check_id(room) for room in rooms):
                    return True
                identified = people and (not known_person or any(known_person(uid) for uid in people))
                if not identified:
                    if rooms and room_excluded:
                        if any(room_excluded(name, room) for name in names for room in rooms):
                            return True
                    elif any(excluded(name) for name in names):
                        return True
                elif tag == "dataitem" and names:
                    body = (node.findtext("datadesc") or "").strip()
                    if body:
                        for name in names:
                            verified.setdefault(_normalize_text(name), set()).add(body)
            if node not in checked and value:
                if tag in _FORWARD_ID_TAGS and check_id(value):
                    return True
                if tag in _FORWARD_NAME_TAGS and excluded(value):
                    return True
            if tag == "title" and root.tag.lower() != "refermsg":
                title = _unescape_bounded(value)
                if excluded(title):
                    return True
                if title.endswith("的聊天记录"):
                    names = title.removesuffix("的聊天记录")
                    if excluded(names) or any(excluded(part) for part in re.split(r"和|与|、| and ", names)):
                        return True
            if tag in ("des", "desc"):
                summaries.extend(_unescape_bounded(value).splitlines())
            if tag == "datalist" and any(child.tag.lower() != "dataitem" for child in node):
                return True
            if tag == "recorditem" and not value:
                if not len(node) or any(
                    child.tag.lower() not in ("recordinfo", "datalist", "dataitem") for child in node
                ):
                    return True
            nested_record = tag in ("recorditem", "recordxml")
            if value and (nested_record or "<" in value or "&" in value):
                if nested_record or _FORWARD_RE.search(value) or "refermsg" in value.lower():
                    if inspect(value, depth + 1, record=nested_record, previews=verified if nested_record else None):
                        return True
        if is_favorite and depth == 0 and not found_item:
            return True
        return any(_summary_hidden(line, excluded, verified) for line in summaries)

    try:
        return inspect(text, 0)
    except (ParseError, ExpatError, ValueError, RecursionError):
        return True


def _scrub_refermsg_blocks(
    text: str,
    is_excluded_block: Callable[[str], bool],
) -> Tuple[str, bool]:
    """Replace top-level ``<refermsg>...</refermsg>`` blocks (including literal nested tags) that match *is_excluded_block*."""
    out: List[str] = []
    pos = 0
    redacted = False
    depth = 0
    block_start = -1

    for m in _REFERMSG_OPEN_CLOSE_RE.finditer(text):
        is_close = m.group(1) == "/"
        attrs = m.group(2) or ""
        is_self_closing = (not is_close) and attrs.rstrip().endswith("/")
        if is_self_closing:
            continue
        if not is_close:
            if depth == 0:
                block_start = m.start()
            depth += 1
        else:
            if depth > 0:
                depth -= 1
                if depth == 0 and block_start >= 0:
                    block = text[block_start : m.end()]
                    if is_excluded_block(block):
                        out.append(text[pos:block_start])
                        out.append("<refermsg/>")
                        pos = m.end()
                        redacted = True
                    block_start = -1

    if depth > 0 and block_start >= 0:
        tail_block = text[block_start:]
        if is_excluded_block(tail_block):
            out.append(text[pos:block_start])
            out.append("<refermsg/>")
            pos = len(text)
            redacted = True

    if not redacted:
        return text, False
    out.append(text[pos:])
    return "".join(out), True


def _strip_quoted_reply_prefix(text: str, *, replacement: str = "[回复 已隐藏]") -> str:
    """Replace leading or inline ``[回复 ...]`` blocks (supporting nested brackets like ``[图片]``)."""
    out: List[str] = []
    pos = 0
    n = len(text)
    marker = "[回复"
    while pos < n:
        idx = text.find(marker, pos)
        if idx < 0:
            out.append(text[pos:])
            break
        # Verify the char right after "[回复" is whitespace, ':', or ']' so prose is untouched.
        after_idx = idx + len(marker)
        if after_idx < n and text[after_idx] not in (" ", "\t", ":", "]", "："):
            out.append(text[pos:after_idx])
            pos = after_idx
            continue
        depth = 0
        end = idx
        while end < n:
            ch = text[end]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end += 1
                    break
            end += 1
        out.append(text[pos:idx])
        out.append(replacement)
        pos = end
    return "".join(out)

# Ordered from most specific/structural secrets down to general PII identifiers.
_PEM_BEGIN_RE = re.compile(r"-----BEGIN\s+(?:[A-Z0-9]{1,20}\s+){0,4}PRIVATE\s+KEY-----")
_PEM_END_RE = re.compile(r"-----END\s+(?:[A-Z0-9]{1,20}\s+){0,4}PRIVATE\s+KEY-----")
_SQLCIPHER_KEY_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])x'[0-9a-f]{16,}'")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_API_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"sk-(?:proj-|ant-|live_|test_)?[A-Za-z0-9_-]{12,}|"
    r"gh[pousr]_[A-Za-z0-9]{16,}|"
    r"AIza[0-9A-Za-z_-]{16,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[0-9A-Za-z-]{10,64}"
    r")(?![A-Za-z0-9_])"
)
_URL_RE = re.compile(r"https?://[^\s<>'\"\]]+")
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])"
)
_CN_ID_RE = re.compile(
    r"(?<![0-9A-Za-z_-])(?<!\d\.)"
    r"[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx]"
    r"(?!\.\d)(?![0-9A-Za-z_-])"
)
_CN_MOBILE_RE = re.compile(
    r"(?<![0-9A-Za-z_-])(?<!\d\.)"
    r"(?:(?:\+|00)86[\s-]?)?1[3-9]\d(?:[\s-]?\d{4}){2}"
    r"(?!\.\d)(?![0-9A-Za-z_-])"
)
_INTL_PHONE_RE = re.compile(
    r"(?<![0-9A-Za-z_-])(?:"
    r"\+[1-9]\d{0,2}(?:[\s.-]?\(?\d{1,4}\)?){2,5}|"
    r"\(\d{3}\)\s?\d{3}[\s-]\d{4}"
    r")(?!\.\d)(?![0-9A-Za-z_-])"
)
_CARD_OR_ACCOUNT_RE = re.compile(
    r"(?<![0-9A-Za-z_-])(?<!\d\.)"
    r"(?:\d{13,19}|(?:\d{4,6}[ -]){2,4}\d{1,5})"
    r"(?!\.\d)(?![0-9A-Za-z_-])"
)

_COMPACT_DT14_RE = re.compile(
    r"^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?:[01]\d|2[0-3])[0-5]\d[0-5]\d$"
)
_MESSAGE_TEXT_FIELDS = (
    "content",
    "body",
    "text",
    "summary",
    "title",
    "description",
    "snippet",
    "recall_notice",
)


def _normalize_text(value: Any) -> str:
    """Normalize identifier/display text for exact case-insensitive matching."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return " ".join(text.strip().split()).casefold()


def _parse_entries(raw: Any) -> Tuple[str, ...]:
    """Parse comma-separated strings or iterables into deduplicated clean entries."""
    if raw is None:
        return ()
    items: List[str] = []
    if isinstance(raw, str):
        candidates: Iterable[Any] = raw.split(",")
    elif isinstance(raw, Iterable):
        candidates = raw
    else:
        return ()

    seen_norm: set[str] = set()
    for item in candidates:
        if item is None:
            continue
        cleaned = " ".join(unicodedata.normalize("NFKC", str(item)).strip().split())
        if not cleaned:
            continue
        norm = cleaned.casefold()
        if norm not in seen_norm:
            seen_norm.add(norm)
            items.append(cleaned)
    return tuple(items)


def _is_group_session_id(session_id: str) -> bool:
    low = (session_id or "").strip().lower()
    return low.endswith(_GROUP_SUFFIXES)


def _table_hashes_for_entries(entries: Iterable[str]) -> set[str]:
    hashes: set[str] = set()
    for entry in entries:
        cleaned = entry.strip()
        if not cleaned:
            continue
        for candidate in {cleaned, cleaned.lower()}:
            digest = hashlib.md5(candidate.encode("utf-8")).hexdigest().lower()
            hashes.add(f"msg_{digest}")
    return hashes


def _looks_like_timestamp_digits(digits: str, *, has_separators: bool) -> bool:
    """Guard 13-19 digit runs against ordinary epoch ms/us/ns or compact YYYYMMDDHHMMSS stamps."""
    if has_separators:
        return False
    n = len(digits)
    if n == 13:
        val = int(digits)
        if 1_400_000_000_000 <= val <= 2_200_000_000_000:
            return True
    elif n == 16:
        val = int(digits)
        if 1_400_000_000_000_000 <= val <= 2_200_000_000_000_000:
            return True
    elif n == 19:
        val = int(digits)
        if 1_400_000_000_000_000_000 <= val <= 2_200_000_000_000_000_000:
            return True
    elif n == 14 and _COMPACT_DT14_RE.match(digits):
        return True
    elif n == 17 and _COMPACT_DT14_RE.match(digits[:14]):
        return True
    return False


@dataclass(frozen=True)
class PrivacyPolicy:
    """Privacy exclusion policy hiding specified contacts, groups, or tags."""

    excluded_contacts: Tuple[str, ...] = ()
    excluded_groups: Tuple[str, ...] = ()
    excluded_tags: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        contacts = _parse_entries(self.excluded_contacts)
        groups = _parse_entries(self.excluded_groups)
        tags = _parse_entries(self.excluded_tags)
        object.__setattr__(self, "excluded_contacts", contacts)
        object.__setattr__(self, "excluded_groups", groups)
        object.__setattr__(self, "excluded_tags", tags)
        object.__setattr__(self, "_contacts_norm", frozenset(_normalize_text(x) for x in contacts))
        object.__setattr__(self, "_groups_norm", frozenset(_normalize_text(x) for x in groups))
        object.__setattr__(self, "_tags_norm", frozenset(_normalize_text(x) for x in tags))
        table_hashes = _table_hashes_for_entries(contacts) | _table_hashes_for_entries(groups)
        object.__setattr__(self, "_excluded_table_hashes", frozenset(table_hashes))

    @classmethod
    def from_env_and_config(
        cls,
        config_dict: Optional[Any] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> PrivacyPolicy:
        """Build PrivacyPolicy using precedence: env vars > config_dict > empty defaults."""
        env_map: Mapping[str, str] = os.environ if env is None else env

        def _from_cfg(key: str) -> Any:
            if config_dict is None:
                return None
            if isinstance(config_dict, Mapping):
                if key in config_dict and config_dict[key] is not None:
                    return config_dict[key]
                nested = config_dict.get("privacy")
                if isinstance(nested, Mapping) and key in nested:
                    return nested[key]
                return None
            return getattr(config_dict, key, None)

        def _pick(env_key: str, cfg_key: str) -> Any:
            val = get_env_raw(env_key, env=env_map)
            if val is not None:
                return val
            return _from_cfg(cfg_key)

        return cls(
            excluded_contacts=_parse_entries(_pick("CHATVAULT_EXCLUDED_CONTACTS", "excluded_contacts")),
            excluded_groups=_parse_entries(_pick("CHATVAULT_EXCLUDED_GROUPS", "excluded_groups")),
            excluded_tags=_parse_entries(_pick("CHATVAULT_EXCLUDED_TAGS", "excluded_tags")),
        )

    @property
    def is_empty(self) -> bool:
        """Return True when no contacts, groups, or tags are excluded."""
        return not (self.excluded_contacts or self.excluded_groups or self.excluded_tags)

    def summary(self) -> Dict[str, Any]:
        """Return rule counts only without exposing any excluded names or values."""
        return {
            "active": not self.is_empty,
            "excluded_contacts_count": len(self.excluded_contacts),
            "excluded_groups_count": len(self.excluded_groups),
            "excluded_tags_count": len(self.excluded_tags),
            "total_rules": (
                len(self.excluded_contacts)
                + len(self.excluded_groups)
                + len(self.excluded_tags)
            ),
        }

    def is_excluded(
        self,
        session_id: str,
        display_name: str = "",
        remark: str = "",
        tags: Optional[Union[str, Iterable[str]]] = None,
        *,
        nick_name: str = "",
        alias: str = "",
        is_group: Optional[bool] = None,
    ) -> bool:
        """Return True if the session matches excluded contacts, groups, tags, or Msg_<md5> hashes."""
        if self.is_empty:
            return False

        contacts_norm: frozenset[str] = getattr(self, "_contacts_norm")
        groups_norm: frozenset[str] = getattr(self, "_groups_norm")
        tags_norm: frozenset[str] = getattr(self, "_tags_norm")
        table_hashes: frozenset[str] = getattr(self, "_excluded_table_hashes")

        if tags_norm and tags is not None:
            for tag in _parse_entries(tags):
                if _normalize_text(tag) in tags_norm:
                    return True

        sid_norm = _normalize_text(session_id)
        if sid_norm:
            canonical_table = sid_norm[2:] if sid_norm.startswith("v_msg_") else sid_norm
            if (
                sid_norm in contacts_norm
                or sid_norm in groups_norm
                or canonical_table in table_hashes
            ):
                return True

        group_flag = bool(is_group) if is_group is not None else _is_group_session_id(session_id)
        candidate_names = [
            _normalize_text(val)
            for val in (display_name, remark, nick_name, alias)
            if val
        ]
        if group_flag:
            return any(name in groups_norm for name in candidate_names)
        return any(name in contacts_norm for name in candidate_names)

    def sanitize_session_with_status(
        self,
        sess: Mapping[str, Any],
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
        *,
        _name_index: Optional[Mapping[str, List[Mapping[str, Any]]]] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        """Scrub excluded sender previews and return (sanitized_session, summary_was_hidden)."""
        out = dict(sess)
        if self.is_empty:
            return out, False
        meta_lookup = session_meta_map or {}
        name_index = (
            _name_index if _name_index is not None else self.build_name_meta_index(meta_lookup)
        )
        last_sender = str(out.get("last_msg_sender") or "").strip()
        summary = str(out.get("summary") or "")
        room = str(sess.get("username") or "")
        hide_preview = False
        if last_sender and self._is_person_excluded(
            last_sender, last_sender, meta_lookup, name_index, room
        ):
            hide_preview = True
        known = meta_lookup.get(last_sender)
        if not hide_preview and summary and not (known and known.get("is_contact", True)):
            hide_preview = _summary_hidden(summary, lambda speaker: self._is_person_excluded(
                "", speaker, meta_lookup, name_index, room
            ))
        if not hide_preview and ("<" in summary or "&" in summary):
            clean = self.filter_message({"content": summary}, meta_lookup, _name_index=name_index, session=room)
            hide_preview = not clean or clean["content"] != summary
        if hide_preview:
            if summary:
                out["summary"] = "[已隐藏]"
            if last_sender:
                out["last_msg_sender"] = ""
        return out, hide_preview

    def sanitize_session(
        self,
        sess: Mapping[str, Any],
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
        *,
        _name_index: Optional[Mapping[str, List[Mapping[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Scrub excluded sender names and message previews from a visible session summary."""
        out, _ = self.sanitize_session_with_status(
            sess, session_meta_map=session_meta_map, _name_index=_name_index
        )
        return out

    def filter_sessions(
        self,
        sessions: Iterable[Mapping[str, Any]],
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Filter session dictionaries, removing excluded ones and scrubbing preview leaks."""
        if self.is_empty:
            return [dict(sess) for sess in sessions]
        sess_list = list(sessions)
        if session_meta_map is not None:
            meta_lookup = session_meta_map
        else:
            meta_lookup = {
                str(s.get("username") or s.get("session_id") or s.get("session") or ""): s
                for s in sess_list
                if str(s.get("username") or s.get("session_id") or s.get("session") or "")
            }
        from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_session

        index = SessionMetaIndex(dict(meta_lookup))
        return [row for sess in sess_list if (row := filter_session(self, sess, index)) is not None]

    def build_name_meta_index(
        self, session_meta_map: Optional[Mapping[str, Mapping[str, Any]]]
    ) -> Dict[str, List[Mapping[str, Any]]]:
        """Build an O(1) lowercase lookup index from contact names/ids to metadata rows."""
        meta_lookup = session_meta_map or {}
        name_index: Dict[str, List[Mapping[str, Any]]] = {}
        seen_by_key: Dict[str, set[str]] = {}
        for meta_val in meta_lookup.values():
            if not isinstance(meta_val, Mapping):
                continue
            uname = str(meta_val.get("username") or "").strip()
            dedup_id = uname or str(id(meta_val))
            names = [meta_val.get(key) for key in (
                "username", "display_name", "remark", "nick_name", "nickname", "alias", "group_nickname",
            )]
            names.extend(
                f"{pair[0]}\0{pair[1]}" if isinstance(pair, (tuple, list)) else pair
                for pair in meta_val.get("group_aliases") or ()
            )
            for candidate in names:
                val = _normalize_text(candidate)
                if not val:
                    continue
                seen = seen_by_key.setdefault(val, set())
                if dedup_id in seen:
                    continue
                seen.add(dedup_id)
                name_index.setdefault(val, []).append(meta_val)
        return name_index

    def _is_person_excluded(
        self,
        wxid: str,
        name: str,
        meta_lookup: Mapping[str, Mapping[str, Any]],
        name_index: Mapping[str, List[Mapping[str, Any]]],
        room: str = "",
    ) -> bool:
        """Check whether a sender or quoted author is excluded by id or display name."""
        uid = wxid.strip()
        disp = name.strip()
        if not uid and not disp:
            return False
        if uid:
            meta = meta_lookup.get(uid) or {}
            if self.is_excluded(
                uid,
                display_name=disp or str(meta.get("display_name") or ""),
                remark=str(meta.get("remark") or ""),
                tags=meta.get("tags"),
                nick_name=str(meta.get("nick_name") or meta.get("nickname") or ""),
                alias=str(meta.get("alias") or ""),
                is_group=meta.get("is_group", False),
            ):
                return True
            if meta and meta.get("is_contact", True) and not meta.get("is_group"):
                return False
        if disp:
            if self.is_excluded(disp, display_name=disp, is_group=False):
                return True
            candidates = name_index.get(_normalize_text(disp), ())
            if room:
                candidates = (*candidates, *name_index.get(_normalize_text(f"{room}\0{disp}"), ()))
            for cand in candidates:
                c_uid = str(cand.get("username") or "").strip()
                if self.is_excluded(
                    c_uid,
                    display_name=str(cand.get("display_name") or disp),
                    remark=str(cand.get("remark") or ""),
                    tags=cand.get("tags"),
                    nick_name=str(cand.get("nick_name") or cand.get("nickname") or ""),
                    alias=str(cand.get("alias") or ""),
                    is_group=cand.get("is_group", False),
                ):
                    return True
        return False

    def filter_message(
        self,
        msg: Mapping[str, Any],
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
        *,
        _name_index: Optional[Mapping[str, List[Mapping[str, Any]]]] = None,
        session: str = "",
        query: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Filter one message and redact embedded quotes and forwarded records."""
        if self.is_empty:
            return dict(msg)
        meta_lookup = session_meta_map or {}
        name_index = (
            _name_index if _name_index is not None else self.build_name_meta_index(meta_lookup)
        )

        sid = str(
            msg.get("session")
            or msg.get("session_id")
            or msg.get("username")
            or msg.get("chat")
            or msg.get("chatroom")
            or msg.get("chatroom_id")
            or msg.get("table")
            or session
        )
        meta = meta_lookup.get(sid) or {}
        display = str(
            msg.get("session_display_name")
            or msg.get("display_name")
            or meta.get("display_name")
            or ""
        )
        remark = str(msg.get("remark") or meta.get("remark") or "")
        nick_name = str(
            msg.get("nick_name")
            or msg.get("nickname")
            or meta.get("nick_name")
            or meta.get("nickname")
            or ""
        )
        alias = str(msg.get("alias") or meta.get("alias") or "")
        tags = msg.get("tags") if msg.get("tags") is not None else meta.get("tags")
        is_grp = msg.get("is_group") if msg.get("is_group") is not None else meta.get("is_group")

        if sid and self.is_excluded(
            sid,
            display_name=display,
            remark=remark,
            tags=tags,
            nick_name=nick_name,
            alias=alias,
            is_group=is_grp if isinstance(is_grp, bool) else None,
        ):
            return None

        sender_wxid = str(msg.get("sender_wxid") or "").strip()
        sender_name = str(msg.get("sender") or msg.get("sender_name") or "").strip()
        if self._is_person_excluded(sender_wxid, sender_name, meta_lookup, name_index, sid):
            return None
        if sender_wxid and not sid and self.is_excluded(
            sender_wxid, remark=remark, nick_name=nick_name, alias=alias, tags=tags, is_group=False
        ):
            return None

        out = dict(msg)
        content = out.get("content")
        source = content.source if isinstance(content, ForwardPreview) else content

        def excluded(value: str, uid: str = "", room: str = "") -> bool:
            name = strip_invisible_controls(_unescape_bounded(value)).strip()
            uid = strip_invisible_controls(_unescape_bounded(uid)).strip()
            return self._is_person_excluded(uid, name, meta_lookup, name_index, room or sid)

        def check_xml(xml: str) -> bool:
            def known_person(uid: str) -> bool:
                entry = meta_lookup.get(uid)
                return bool(entry and entry.get("is_contact", True) and not entry.get("is_group"))

            return _forward_needs_redaction(
                xml, excluded, excluded_id=lambda uid: excluded("", uid), known_person=known_person,
                room_excluded=lambda name, room: excluded(name, room=room),
            )

        if isinstance(source, str) and (
            isinstance(content, ForwardPreview) or msg.get("sub_type") in (19, "19")
            or (("<" in source or "&" in source) and (
                _FORWARD_RE.search(source) or ("<appmsg" in source and "</appmsg>" not in source)
            ))
        ):
            if check_xml(source):
                if query and query.strip():
                    return None
                for field in ("snippet", "title", "description", "summary", "quoted", "reply_to_server_id"):
                    out.pop(field, None)
                out["content"] = _FORWARD_HIDDEN
                return out
        if isinstance(content, ForwardPreview):
            out["content"] = str(content)

        quote_redacted = False
        quoted_obj = out.get("quoted")
        if isinstance(quoted_obj, Mapping):
            q_wxid = str(quoted_obj.get("sender_wxid") or "").strip()
            q_name = str(quoted_obj.get("sender") or "").strip()
            q_content = str(quoted_obj.get("content") or "")
            nested_quoted_excluded = False
            if q_content and "[回复" in q_content:
                for sp_m in _QUOTED_REPLY_SPEAKER_RE.finditer(q_content):
                    sp_name = sp_m.group(1).strip()
                    if sp_name and excluded(sp_name):
                        nested_quoted_excluded = True
                        break
            if (
                ((q_wxid or q_name) and excluded(q_name, q_wxid))
                or nested_quoted_excluded
            ):
                out.pop("quoted", None)
                quote_redacted = True

        content_val = out.get("content")
        if isinstance(content_val, str) and "refermsg" in content_val.lower():
            encoded = "<refermsg" not in content_val.lower()

            content_val, xml_redacted = _scrub_refermsg_blocks(
                _unescape_bounded(content_val) if encoded else content_val,
                check_xml,
            )
            if not xml_redacted and encoded:
                content_val = out["content"]
            if xml_redacted:
                quote_redacted = True
            out["content"] = content_val

        if (
            not quote_redacted
            and not (isinstance(quoted_obj, Mapping) and quoted_obj.get("sender_wxid") in meta_lookup)
            and isinstance(out.get("content"), str)
            and "[回复" in out["content"]
        ):
            for sp_m in _QUOTED_REPLY_SPEAKER_RE.finditer(out["content"]):
                sp_name = sp_m.group(1).strip()
                if sp_name and excluded(sp_name):
                    out.pop("quoted", None)
                    quote_redacted = True
                    break

        if quote_redacted:
            out.pop("reply_to_server_id", None)
            if isinstance(out.get("content"), str) and "[回复" in out["content"]:
                out["content"] = _strip_quoted_reply_prefix(out["content"])
            q_str = query.strip() if isinstance(query, str) else ""
            searchable = str(out.get("content") or "").replace("[回复 已隐藏]", "").replace("<refermsg/>", "")
            if q_str and q_str.casefold() not in searchable.casefold():
                return None
            if "snippet" in out and isinstance(out.get("snippet"), str):
                scrubbed_content = str(out.get("content") or "")
                if q_str:
                    from chatvault_mcp.db.message_format import extract_match_snippet

                    out["snippet"] = extract_match_snippet(scrubbed_content, q_str)
                else:
                    out["snippet"] = (
                        scrubbed_content[:200] + "…"
                        if len(scrubbed_content) > 200
                        else scrubbed_content
                    )

        if (is_grp or _is_group_session_id(sid)) and not out.get("restored_from_recall"):
            if out.get("type") in (10000, 10002):
                from chatvault_mcp.watcher.recall_merge import sanitize_anonymous_group_revoke

                sanitized = sanitize_anonymous_group_revoke(out, session=sid, known_usernames=meta_lookup)
                if sanitized is not out:
                    q_str = query.strip() if isinstance(query, str) else ""
                    if q_str and q_str.casefold() not in "撤回了一条消息":
                        return None
                    if "snippet" in sanitized and isinstance(sanitized.get("snippet"), str):
                        sanitized["snippet"] = "撤回了一条消息"
                    out = sanitized

        return out

    def filter_messages(
        self,
        messages: Iterable[Mapping[str, Any]],
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
        *,
        session: str = "",
        query: Optional[str] = None,
        name_index: Optional[Mapping[str, List[Mapping[str, Any]]]] = None,
    ) -> List[Dict[str, Any]]:
        """Filter message dictionaries using message fields and optional session_meta_map."""
        if self.is_empty:
            return [dict(msg) for msg in messages]
        resolved_name_index = (
            name_index
            if name_index is not None
            else self.build_name_meta_index(session_meta_map)
        )
        kept: List[Dict[str, Any]] = []
        for msg in messages:
            filtered = self.filter_message(
                msg,
                session_meta_map=session_meta_map,
                _name_index=resolved_name_index,
                query=query, session=session,
            )
            if filtered is not None:
                kept.append(filtered)
        return kept

    @staticmethod
    def _is_known_direct_chat(hit: Mapping[str, Any], meta_lookup: Mapping[str, Mapping[str, Any]]) -> bool:
        """In a direct chat the session check alone covers both possible senders."""
        session = str(hit.get("session") or "").strip()
        meta = meta_lookup.get(session)
        # An unmapped Msg_<md5> table is listed as non-group although its type is unknown.
        if not isinstance(meta, Mapping) or meta.get("is_group") is not False:
            return False
        names = (session, str(meta.get("username") or session).strip())
        return not any(name.startswith("Msg_") or _is_group_session_id(name) for name in names)

    def is_index_hit_excluded(
        self,
        hit: Mapping[str, Any],
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
        *,
        _name_index: Optional[Mapping[str, List[Mapping[str, Any]]]] = None,
    ) -> bool:
        """Return True if a multimodal index entry belongs to an excluded contact, group, or tag."""
        if self.is_empty:
            return False
        meta_lookup = session_meta_map or {}
        name_index = (
            _name_index if _name_index is not None else self.build_name_meta_index(meta_lookup)
        )
        meta = hit.get("metadata") if isinstance(hit.get("metadata"), Mapping) else {}
        for tag_src in (hit.get("tags"), meta.get("tags")):
            if tag_src and self.is_excluded("", tags=tag_src):
                return True
        # Older index entries may predate sender recovery and contain only a snippet.
        if str(meta.get("type")) == "43" and hit.get("source_kind") == "chat":
            actor = str(meta.get("sender_wxid") or "").strip()
            if (not actor or actor.isdigit()) and not self._is_known_direct_chat(hit, meta_lookup):
                return True
        sess_id = str(hit.get("session") or meta.get("table") or "").strip()
        if sess_id:
            s_meta = meta_lookup.get(sess_id) or {}
            if self.is_excluded(
                sess_id,
                display_name=str(s_meta.get("display_name") or ""),
                remark=str(s_meta.get("remark") or ""),
                tags=s_meta.get("tags"),
                nick_name=str(s_meta.get("nick_name") or s_meta.get("nickname") or ""),
                alias=str(s_meta.get("alias") or ""),
                is_group=s_meta.get("is_group"),
            ):
                return True
        for wk, nk in (("sender_wxid", "sender"), ("from_user", "from_name")):
            uid = str(meta.get(wk) or "").strip()
            uname = str(meta.get(nk) or "").strip()
            if (uid or uname) and self._is_person_excluded(
                uid, uname, meta_lookup, name_index, sess_id
            ):
                return True
        for disp_key in ("chat_name", "session_display_name"):
            disp = str(hit.get(disp_key) or meta.get(disp_key) or "").strip()
            if disp and self.is_excluded("", display_name=disp, is_group=None):
                return True
        return False

    def filter_index_results(
        self,
        hits: Iterable[Mapping[str, Any]],
        session_meta_map: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Filter multimodal index search hits against excluded sessions and contacts."""
        if self.is_empty:
            return [dict(h) for h in hits]
        from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_index_hit

        meta = SessionMetaIndex(dict(session_meta_map or {}))
        return [clean for hit in hits if (clean := filter_index_hit(self, hit, meta)) is not None]


def _record_hit(counts: Dict[str, int], category: str) -> None:
    counts[category] = counts.get(category, 0) + 1


def _redact_pem_blocks(text: str, counts: Dict[str, int]) -> str:
    """Linear-time O(N) scan for PEM private key blocks without backtracking."""
    out: List[str] = []
    pos = 0
    while True:
        begin = _PEM_BEGIN_RE.search(text, pos)
        if begin is None:
            break
        end = _PEM_END_RE.search(text, begin.end())
        if end is None:
            break
        nxt_begin = _PEM_BEGIN_RE.search(text, begin.end())
        if nxt_begin is not None and nxt_begin.start() < end.start():
            out.append(text[pos : nxt_begin.start()])
            pos = nxt_begin.start()
            continue
        out.append(text[pos : begin.start()])
        out.append("[REDACTED_PRIVATE_KEY]")
        _record_hit(counts, "private_key")
        pos = end.end()
    if pos == 0:
        return text
    out.append(text[pos:])
    return "".join(out)


def redact_text(text: Any, *, redact_urls: bool = False) -> Tuple[str, Dict[str, int]]:
    """Redact PII, phones, emails, CN IDs, card/account runs, and secrets from text.

    Returns ``(redacted_text, counts_by_category)``.
    """
    if text is None:
        return "", {}
    out = text if isinstance(text, str) else str(text)
    if not out:
        return "", {}

    counts: Dict[str, int] = {}
    out = _redact_pem_blocks(out, counts)

    def _sub_sqlcipher(_match: re.Match[str]) -> str:
        _record_hit(counts, "sqlcipher_key")
        return "[REDACTED_KEY]"

    out = _SQLCIPHER_KEY_RE.sub(_sub_sqlcipher, out)

    if redact_urls:
        def _sub_url(match: re.Match[str]) -> str:
            raw = match.group(0)
            trailing = ""
            while raw and raw[-1] in ".,;:!?)" and (raw[-1] != ")" or raw.count(")") > raw.count("(")):
                trailing = raw[-1] + trailing
                raw = raw[:-1]
            _record_hit(counts, "url")
            return "[REDACTED_URL]" + trailing

        out = _URL_RE.sub(_sub_url, out)

    def _sub_bearer(_match: re.Match[str]) -> str:
        _record_hit(counts, "token")
        return "Bearer [REDACTED_TOKEN]"

    out = _BEARER_TOKEN_RE.sub(_sub_bearer, out)

    def _sub_token(_match: re.Match[str]) -> str:
        _record_hit(counts, "token")
        return "[REDACTED_TOKEN]"

    out = _API_TOKEN_RE.sub(_sub_token, out)

    def _sub_email(match: re.Match[str]) -> str:
        val = match.group(0)
        if val.lower().endswith(".chatroom"):
            return val
        _record_hit(counts, "email")
        return "[REDACTED_EMAIL]"

    out = _EMAIL_RE.sub(_sub_email, out)

    def _sub_cn_id(_match: re.Match[str]) -> str:
        _record_hit(counts, "cn_id")
        return "[REDACTED_ID]"

    out = _CN_ID_RE.sub(_sub_cn_id, out)

    def _sub_cn_mobile(_match: re.Match[str]) -> str:
        _record_hit(counts, "phone")
        return "[REDACTED_PHONE]"

    out = _CN_MOBILE_RE.sub(_sub_cn_mobile, out)

    def _sub_intl_phone(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = "".join(ch for ch in raw if ch.isdigit())
        if not (8 <= len(digits) <= 15):
            return raw
        _record_hit(counts, "phone")
        return "[REDACTED_PHONE]"

    out = _INTL_PHONE_RE.sub(_sub_intl_phone, out)

    def _sub_card(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = "".join(ch for ch in raw if ch.isdigit())
        if not (13 <= len(digits) <= 19):
            return raw
        has_sep = any(ch in (" ", "-") for ch in raw)
        if _looks_like_timestamp_digits(digits, has_separators=has_sep):
            return raw
        _record_hit(counts, "card")
        return "[REDACTED_CARD]"

    out = _CARD_OR_ACCOUNT_RE.sub(_sub_card, out)

    return out, counts


_PATH_PATTERN = re.compile(r"/Users/[^/\s'\"]+")
_HOME_PATH_PATTERN = re.compile(r"/home/[^/\s'\"]+")
_WIN_PATH_PATTERN = re.compile(r"[A-Za-z]:\\Users\\[^\\\s'\"]+")
_WXID_PATTERN = re.compile(r"wxid_[a-zA-Z0-9_-]{6,}")
_ERR_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+\S+")
_QUERY_TOKEN_PATTERN = re.compile(r"(?i)([?&](?:token|key|access_token|auth)=)[^&\s'\"]+")


def redact_sensitive(text: str) -> str:
    """Redact personal WeChat IDs, private paths, and authentication tokens."""
    if not text:
        return ""
    text = _WXID_PATTERN.sub("[REDACTED_WXID]", text)
    text = _PATH_PATTERN.sub("/Users/[USER]", text)
    text = _HOME_PATH_PATTERN.sub("/home/[USER]", text)
    text = _WIN_PATH_PATTERN.sub(r"C:\\Users\\[USER]", text)
    text = _ERR_BEARER_PATTERN.sub("Bearer [REDACTED_TOKEN]", text)
    text = _QUERY_TOKEN_PATTERN.sub(r"\1[REDACTED]", text)
    return text


def redact_data(data: Any) -> Any:
    """Recursively redact sensitive strings within collections and values."""
    if isinstance(data, str):
        return redact_sensitive(data)
    if isinstance(data, dict):
        return {
            (redact_sensitive(k) if isinstance(k, str) else k): redact_data(v)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [redact_data(item) for item in data]
    if isinstance(data, tuple):
        return tuple(redact_data(item) for item in data)
    if isinstance(data, set):
        return {redact_data(item) for item in data}
    return data


def redact_message(
    msg: Mapping[str, Any],
    *,
    redact_urls: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Return a deep-copied message dict with text payload fields redacted."""
    copied: Dict[str, Any] = copy.deepcopy(dict(msg))
    total_counts: Dict[str, int] = {}

    for field_name in _MESSAGE_TEXT_FIELDS:
        val = copied.get(field_name)
        if isinstance(val, str) and val:
            redacted_val, field_counts = redact_text(val, redact_urls=redact_urls)
            copied[field_name] = redacted_val
            for k, v in field_counts.items():
                total_counts[k] = total_counts.get(k, 0) + v

    media_text = copied.get("media_text")
    if isinstance(media_text, dict):
        mt_val = media_text.get("text")
        if isinstance(mt_val, str) and mt_val:
            redacted_mt, mt_counts = redact_text(mt_val, redact_urls=redact_urls)
            media_text["text"] = redacted_mt
            for k, v in mt_counts.items():
                total_counts[k] = total_counts.get(k, 0) + v

    return copied, total_counts

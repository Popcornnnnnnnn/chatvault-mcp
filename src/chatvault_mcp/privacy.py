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
from itertools import islice
import hashlib
import html
import json
import os
from chatvault_mcp.env import get_env_raw
from chatvault_mcp.mini_program import MINI_PROGRAM_APP_TYPES, is_mini_program_appmsg
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union
import unicodedata
from xml.parsers.expat import ExpatError
from xml.etree.ElementTree import Element, ParseError, tostring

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


_FORWARD_RE = re.compile(r"<(?:recorditem\b|type>\s*(?:<!\[CDATA\[)?19(?:\]\]>)?\s*(?:<|$))", re.I)
_EMPTY_RECORD = frozenset(("", "(null)"))
_INVALID_XML = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f]|&#(?:0*(?:[0-8]|1[124-9]|2\d|3[01])|x0*(?:[0-8bce-f]|1[\da-f]));"
    r"|<\?xml\s[^?]*\?>", re.I,
)
_NOTICE_APP_RE = re.compile(r"<patinfo\b|<type>\s*(?:<!\[CDATA\[)?(?:62|87|2000|2001)(?:\]\]>)?\s*<", re.I)
_MINI_PROGRAM_RE = re.compile(
    r"<type>\s*(?:<!\[CDATA\[)?(?:33|36|40|44)(?:\]\]>)?\s*<|<weappinfo\b", re.I
)
_MINI_PROGRAM_SUBTYPES = tuple(sorted(MINI_PROGRAM_APP_TYPES))
_NOTICE_QUOTED_RE = re.compile('"([^"]*)"|「([^」]*)」|“([^”]*)”')
_NOTICE_LIST_RE = re.compile("[、,]")
_NOTICE_TAG_RE = re.compile(r"</?\w[^>]*>")
# Words WeChat itself uses in notices. A person with such a name is matched only inside quotes or by ID.
_NOTICE_WORDS = frozenset(
    "你 自己 群 群聊 群主 管理员 群管理员 红包 群收款 消息 链接 二维码 公告 群公告 you group chat message members".split()
) | {"group chat"}
_NOTICE_RENAME_RE = re.compile(r"修改了?群(?:聊)?名(?:称)?为|changed (?:the )?group name to")
_BARE_AMP = re.compile(r"&(?!#(?:\d+|x[\da-fA-F]+);|(?:amp|gt|lt|apos|quot);)")
_FORWARD_ID_TAGS = {
    "realchatname", "sourcechatname", "chatroom", "chatroomid", "tousr",
    "sourceusername", "sourceusr", "fromusr", "fromusername", "hashusername", "chatusr", "username",
}
_FORWARD_NAME_TAGS = frozenset({"sourcename", "srcdisplayname", "displayname", "sender"})
_FORWARD_HIDDEN = "[聊天记录] [内容已隐藏]"


class ForwardSummary(str):
    """Mark a SessionTable 49/19 preview without adding public fields."""


class ForwardPreview(str):
    """Keep the original author evidence until filtering, outside serialized compact fields."""

    __slots__ = ("source",)
    source: str


class QuotePreview(str):
    """Retain the full reference until the compact reply is authorized."""

    __slots__ = ("source",)
    source: str


class PaymentInfo(dict):
    """Bind displayed payment parties to their IDs without serializing private identifiers."""

    parties: dict[str, str]


class CardPreview(str):
    """Keep the original card for policy checks even when the preview was truncated."""

    __slots__ = ("source",)
    source: str


class NoticePreview(str):
    """Keep participant IDs of a system notice until the compact text is authorized."""

    __slots__ = ("source",)
    source: str


class MiniProgramPreview(str):
    """Preserve explicit sources without carrying the share URL or raw XML."""

    __slots__ = ("source_ids",)
    source_ids: tuple[str, ...]


def mini_program_sources(root: Element, subtype: Any = 0) -> tuple[str, ...] | None:
    """Only direct source fields identify an author. Share text and page parameters do not."""
    app = root if root.tag == "appmsg" else root.find(".//appmsg")
    if app is None or not is_mini_program_appmsg(root, subtype):
        return None
    parents = (root, app) if root is not app else (app,)
    sources = (
        strip_invisible_controls(child.text).strip()
        for parent in (*parents, *app.findall(".//weappinfo"))
        for child in parent
        if child.text and (
            child.tag in ("fromusername", "sourceusername", "sourceusr", "fromusr")
            or parent.tag == "weappinfo" and child.tag == "username"
        )
    )
    return tuple(dict.fromkeys(uid for uid in sources if uid))


def _forward_sources(node: Element) -> tuple[list[str], list[str], list[str]]:
    """Collect only this item's sources. Room fields cannot establish the speaker."""
    people, rooms, names = [], [], []
    for parent in (node, *node.findall("dataitemsource")):
        for child in parent:
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if tag not in _FORWARD_ID_TAGS and tag not in _FORWARD_NAME_TAGS:
                continue
            value = strip_invisible_controls(_unescape_bounded(child.text or "")).strip()
            if not value:
                continue
            if tag in _FORWARD_NAME_TAGS:
                names.append(value)
            elif _is_group_session_id(value):
                rooms.append(value)
            else:
                people.append(value)
    return people, rooms, names


def _parse_envelope(raw: str) -> Element:
    from chatvault_mcp.db.decompress import clean_content
    from chatvault_mcp.db.doc_parser import safe_xml_fromstring
    from chatvault_mcp.db.message_format import strip_group_sender_prefix

    for _ in range(7):
        raw = strip_group_sender_prefix(clean_content(raw.strip())).strip()
        if raw.startswith("<"):
            break
        raw = html.unescape(raw)
    try:
        return safe_xml_fromstring(raw)
    except ExpatError:
        # WCDB can contain a second declaration, illegal controls, or bare URL ampersands.
        repaired = _BARE_AMP.sub("&amp;", _INVALID_XML.sub("", raw))
        if repaired == raw:
            raise
        return safe_xml_fromstring(repaired)


def _plain_text(value: Any) -> str:
    return _normalize_text(strip_invisible_controls(str(value or "")))


def _notice_parts(source: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Return a notice's (ID, name) participants and its normalized text parts."""
    people = []
    try:
        root = _parse_envelope(source)
    except (ParseError, ExpatError, ValueError, RecursionError):
        raw = [_unescape_bounded(source)]
    else:
        for announcement in root.findall(".//announcement"):
            nested = (announcement.text or "").strip()
            if nested.startswith("<"):
                try:
                    record = _parse_envelope(nested)
                except (ParseError, ExpatError, ValueError, RecursionError):
                    continue
                announcement.text = None
                announcement.append(record)
        raw = [text for text in root.itertext() if not text.strip().isdecimal()]
        for parent in root.iter():
            if parent.tag == "dataitem":
                ids, rooms, authors = _forward_sources(parent)
                people.extend((uid, "") for uid in (*ids, *rooms))
                if not ids:
                    people.extend(("", name) for name in authors)
            name = parent.findtext("nickname", "").strip()
            uids = [(child.text or "").strip() for child in parent if child.tag.endswith("username")]
            people.extend((uid, name) for uid in uids or [""] if (uid or name) and not _is_group_session_id(uid))
    texts = []
    for text in raw:
        # The text after a rename is the new group name, not a person.
        head, *renamed = _NOTICE_RENAME_RE.split(_plain_text(_NOTICE_TAG_RE.sub("", text)), maxsplit=1)
        texts.append(head)
        if renamed:
            break
    return people, texts


def _person_names(row: Mapping[str, Any]) -> list[str]:
    """Return a contact's normalized names; group nicknames are prefixed with their group."""
    names = [row.get(key) for key in (
        "username", "display_name", "remark", "nick_name", "nickname", "alias", "group_nickname",
    )]
    for pair in row.get("group_aliases") or ():
        if isinstance(pair, (tuple, list)):
            names.extend((f"{pair[0]}\0{pair[1]}", f"\0{pair[1]}"))
        else:
            names.append(pair)
    return [name for name in map(_normalize_text, names) if name]


def _names_in_room(keys: Iterable[str], room: str) -> set[str]:
    """Drop nicknames used only in other groups; an unknown group accepts any of them."""
    parts = (key.rpartition("\0") for key in keys)
    names = {_plain_text(name) for prefix, sep, name in parts if not sep or prefix == _normalize_text(room)}
    return names - {""}


def _find_name(name: str, text: str) -> Optional[re.Match]:
    """Find a name in unquoted text, but not a fixed notice word or part of a longer Latin word."""
    if name not in text or name in _NOTICE_WORDS or not name.strip("\"“”「」、,:.。"):
        return None
    if len(name) == 1:
        # A single character is common inside other words, so it must stand between separators or verbs.
        before, after = r"(?<![^\s\"、,:拍请了])", r"(?![^\s\"、,:拍支参邀加发的])"
        if name == "a":
            after += r"(?! (?:group|chat|message|new|red|gift|qr)\b)"
    else:
        before = r"(?<![0-9a-z_])" if re.match("[0-9a-z_]", name) else ""
        after = r"(?![0-9a-z_])" if re.search("[0-9a-z_]$", name) else ""
    return re.search(before + re.escape(name) + after, text)


def _names_hidden_person(text: str, hidden: set[str], visible: Iterable[set[str]]) -> bool:
    """Look for hidden names after each visible participant has accounted for one mention."""
    known = hidden.union(*visible)
    mentions = []
    for groups in _NOTICE_QUOTED_RE.findall(text):
        name = "".join(groups).strip()
        mentions.extend([name] if name in known else (part.strip() for part in _NOTICE_LIST_RE.split(name)))
    rest = _NOTICE_QUOTED_RE.sub('"', text)
    # Longest first, so a short name cannot take part of a longer one.
    for name in sorted(known, key=len, reverse=True):
        while found := _find_name(name, rest):
            mentions.append(name)
            rest = rest[:found.start()] + '"' + rest[found.end():]
    # "You" stands for the account owner, who may share the hidden name, so nobody can account for it.
    has_pronoun = re.search(r"[你我]|\byou\b", rest)
    for names in visible:
        if has_pronoun:
            names = names - hidden
        # A name nobody hidden shares identifies this person best.
        if mine := min(names.intersection(mentions), key=lambda name: (name in hidden, -len(name)), default=None):
            mentions.remove(mine)
    # Quotes or separators inside a name make splitting unreliable.
    return not hidden.isdisjoint(mentions) or any(
        len(name) > 1 and name in text and re.search('["“”「」、,]', name) for name in hidden
    )


def _has_record_items(scope: Element) -> bool:
    return any(len(item) or (item.text or "").strip() not in _EMPTY_RECORD for item in scope.findall("recorditem"))


def _is_forward(root: Element) -> bool:
    app = root if root.tag == "appmsg" else root.find("appmsg")
    if app is None:
        return _has_record_items(root)
    return app.findtext("type", "").strip() == "19" or _has_record_items(app)


def is_forward_message(text: str) -> bool:
    """Look at the outer envelope only. Ordinary app messages have empty recorditem fields."""
    if "<" not in text and "&" not in text:
        return False
    candidate = text if "<" in text else _unescape_bounded(text)
    if not _FORWARD_RE.search(candidate):
        return False
    try:
        return _is_forward(_parse_envelope(text))
    except (ParseError, ExpatError, ValueError, RecursionError):
        return True


def _record_preview(root: Element) -> str:
    bodies = (item.findtext("datadesc") or item.findtext("datatitle") or "" for item in root.iter("dataitem"))
    return " | ".join(islice((body.strip() for body in bodies if body.strip()), 3))[:140]


def _clean_record_xml(
    text: str, hidden: Callable[[Element], bool], *, reference: bool = False,
) -> tuple[Optional[Element], bool]:
    """Validate all records. Return the original quote bytes unless a nested payload changed."""
    def parse(raw: str, depth: int, require_items: bool, *, note: bool = False) -> tuple[Element, bool]:
        if depth > 8:
            raise ValueError
        root = _parse_envelope(raw)
        changed = False
        app = root if root.tag == "appmsg" else root.find("appmsg")
        note_shell = app is not None and app.findtext("type") in ("24", "87")
        for shell in root.iter():
            if shell.tag in ("recordinfo", "favitem") or (shell.tag == "appmsg" and _is_forward(shell)):
                for child in shell:
                    if child.tag in ("title", "des", "desc"):
                        child.clear()
                        if child.tag == "title":
                            child.text = "聊天记录"
                changed = True
        for node in list(root.iter()):
            tag = node.tag.rsplit("}", 1)[-1].lower()
            if tag == "refermsg":
                body = node.find("content")
                people, _, names = _forward_sources(node)
                if not people and not names:
                    if body is None or (not len(body) and not (body.text or "").strip()):
                        continue
                    if reference and node is not root:
                        node.clear()
                        changed = True
                        continue
            # A note's own text, links and file blocks belong to its already checked publisher.
            authored_block = tag == "dataitem" and note and not any(_forward_sources(node))
            if tag in ("dataitem", "refermsg") and not authored_block and hidden(node):
                raise ValueError
            value = (node.text or "").strip()
            record = tag in ("recorditem", "recordxml")
            if record and value in _EMPTY_RECORD and not len(node):
                continue
            if tag == "datalist" and (
                not len(node) or value or node.get("count", str(len(node))).strip() != str(len(node))
                or any(child.tag.lower() != "dataitem" or (child.tail or "").strip() for child in node)
            ):
                raise ValueError
            if not value or not (record or "<" in value or "&" in value):
                continue
            nested = record or is_forward_message(value) or value.startswith("<recordinfo")
            if nested or "refermsg" in value.lower():
                if not nested:
                    # Some quoted messages append plain punctuation after a complete XML envelope.
                    before, end, suffix = value.rpartition("</msg>")
                    if end and "<" not in suffix and "&" not in suffix:
                        value = before + end
                elif reference and tag == "content" and "dataitem" not in value.lower():
                    # A quote can carry just a type-19 title/summary, without the underlying items.
                    node.text = _FORWARD_HIDDEN
                    changed = True
                    continue
                inner, modified = parse(value, depth + 1, nested, note=record and note_shell)
                if not modified:
                    continue
                if nested and require_items:
                    node.text = None
                    node.append(inner)
                else:
                    if nested:
                        quoted_app = inner if inner.tag == "appmsg" else inner.find("appmsg")
                        if quoted_app is not None and (summary := quoted_app.find("des")) is not None:
                            summary.text = _record_preview(inner)
                    node.text = tostring(inner, encoding="unicode")
                changed = True
        if require_items and next(root.iter("dataitem"), None) is None:
            raise ValueError
        return root, changed

    try:
        return parse(text, 0, not reference)
    except (ParseError, ExpatError, ValueError, RecursionError):
        return None, True


def _scrub_refermsg_blocks(text: str, clean_block: Callable[[str], Optional[str]]) -> tuple[str, bool]:
    """Rewrite changed quotes only, preserving untouched bytes and visible outer references."""
    out = []
    pos = depth = 0
    removed = False
    for m in _REFERMSG_OPEN_CLOSE_RE.finditer(text):
        if (m.group(2) or "").rstrip().endswith("/"):
            continue
        if not m.group(1):
            if depth == 0:
                start = m.start()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                block = text[start:m.end()]
                clean = clean_block(block)
                if clean != block:
                    removed |= clean is None
                    out.extend((text[pos:start], clean or "<refermsg/>"))
                    pos = m.end()
    if depth:
        out.extend((text[pos:start], "<refermsg/>"))
        return "".join(out), True
    return ("".join(out) + text[pos:] if out else text), removed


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
    "voice_transcript",
    "app_name",
    "reply_to",
    "merged_title",
    "merged_messages",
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


def is_regular_message_shard(shard: Any) -> bool:
    """Only known file labels establish that a share belongs to ordinary history."""
    return isinstance(shard, str) and (shard == "main" or re.fullmatch(r"shard_[0-9]+", shard) is not None)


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


def _parse_group_member_rules(raw: Any) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
    """Parse per-group member exclusions from a mapping, pair iterable, or JSON object string."""
    if raw is None or raw == () or raw == {} or raw == "":
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        try:
            raw = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid excluded_group_members JSON") from exc
    if isinstance(raw, Mapping):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        items = []
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("Invalid excluded_group_members entry")
            items.append((item[0], item[1]))
    else:
        raise ValueError("Invalid excluded_group_members configuration")

    grouped: Dict[str, list[Any]] = {}
    order: List[str] = []
    for group, members in items:
        if not isinstance(group, str) or not group.strip():
            raise ValueError("Invalid excluded_group_members group")
        clean_group = " ".join(unicodedata.normalize("NFKC", group).strip().split())
        if not clean_group:
            raise ValueError("Invalid excluded_group_members group")
        if isinstance(members, str):
            member_entries = _parse_entries(members)
        elif isinstance(members, Iterable) and not isinstance(members, (bytes, bytearray)):
            entries = list(members)
            if not all(isinstance(item, str) for item in entries):
                raise ValueError("Invalid excluded_group_members member")
            member_entries = _parse_entries(entries)
        else:
            raise ValueError("Invalid excluded_group_members members")
        if not member_entries:
            continue
        group_norm = _normalize_text(clean_group)
        if group_norm not in grouped:
            grouped[group_norm] = [clean_group, [], set()]
            order.append(group_norm)
        _, existing, seen = grouped[group_norm]
        for member in member_entries:
            member_norm = _normalize_text(member)
            if member_norm not in seen:
                seen.add(member_norm)
                existing.append(member)
    return tuple((grouped[key][0], tuple(grouped[key][1])) for key in order)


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
    excluded_group_members: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()

    def __post_init__(self) -> None:
        contacts = _parse_entries(self.excluded_contacts)
        groups = _parse_entries(self.excluded_groups)
        tags = _parse_entries(self.excluded_tags)
        group_members = _parse_group_member_rules(self.excluded_group_members)
        object.__setattr__(self, "excluded_contacts", contacts)
        object.__setattr__(self, "excluded_groups", groups)
        object.__setattr__(self, "excluded_tags", tags)
        object.__setattr__(self, "excluded_group_members", group_members)
        object.__setattr__(self, "_contacts_norm", frozenset(_normalize_text(x) for x in contacts))
        object.__setattr__(self, "_groups_norm", frozenset(_normalize_text(x) for x in groups))
        object.__setattr__(self, "_tags_norm", frozenset(_normalize_text(x) for x in tags))
        group_norm: Dict[str, set[str]] = {}
        for group, members in group_members:
            group_norm.setdefault(_normalize_text(group), set()).update(
                _normalize_text(member) for member in members
            )
        object.__setattr__(
            self, "_group_members_norm", {key: frozenset(value) for key, value in group_norm.items()}
        )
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
            excluded_group_members=_pick("CHATVAULT_EXCLUDED_GROUP_MEMBERS", "excluded_group_members"),
        )

    @property
    def is_empty(self) -> bool:
        """Return True when no contacts, groups, tags, or group members are excluded."""
        return not (
            self.excluded_contacts
            or self.excluded_groups
            or self.excluded_tags
            or self.excluded_group_members
        )

    @property
    def has_sender_exclusions(self) -> bool:
        """Return True when filtering must check each message sender."""
        return bool(self.excluded_contacts or self.excluded_tags or self.excluded_group_members)

    def summary(self) -> Dict[str, Any]:
        """Return rule counts only without exposing any excluded names or values."""
        group_member_count = sum(len(members) for _, members in self.excluded_group_members)
        result = {
            "active": not self.is_empty,
            "excluded_contacts_count": len(self.excluded_contacts),
            "excluded_groups_count": len(self.excluded_groups),
            "excluded_tags_count": len(self.excluded_tags),
            "total_rules": (
                len(self.excluded_contacts)
                + len(self.excluded_groups)
                + len(self.excluded_tags)
                + group_member_count
            ),
        }
        if self.excluded_group_members:
            result["excluded_group_members_count"] = group_member_count
        return result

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
        """Return the safe session and whether its activity metadata must be suppressed."""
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
        room_names = (
            str(out.get("display_name") or ""),
            str(out.get("remark") or ""),
            str(out.get("nick_name") or out.get("nickname") or ""),
            str(out.get("alias") or ""),
        )
        group = sess.get("is_group") or _is_group_session_id(room)
        unknown = group and (
            not last_sender or last_sender.isdecimal() or _is_group_session_id(last_sender)
            or (meta_lookup.get(last_sender) or {}).get("is_group")
        )
        if unknown:
            hide_preview = any(
                self._is_person_excluded(
                    "", summary[:i].strip(), meta_lookup, name_index, room, room_names=room_names
                )
                for i, char in enumerate(summary[:256]) if char in ":：" and summary[i + 1:i + 2].isspace()
            )
            if not hide_preview:
                out.pop("summary", None)
                return out, False
        else:
            hide_preview = self._is_person_excluded(
                last_sender, last_sender, meta_lookup, name_index, room, room_names=room_names
            )
        if not hide_preview and (isinstance(sess.get("summary"), ForwardSummary) or (
            str(sess.get("last_msg_type")) == "49" and str(sess.get("last_msg_sub_type")) == "19"
        )):
            out["summary"] = "[聊天记录]"
            return out, False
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
            if meta_val.get("is_group") or _is_group_session_id(uname):
                continue
            dedup_id = uname or str(id(meta_val))
            for val in _person_names(meta_val):
                seen = seen_by_key.setdefault(val, set())
                if dedup_id in seen:
                    continue
                seen.add(dedup_id)
                name_index.setdefault(val, []).append(meta_val)
        return name_index

    def _group_rule_members(
        self,
        room: str,
        meta_lookup: Mapping[str, Mapping[str, Any]],
        room_names: Iterable[str] = (),
    ) -> frozenset[str]:
        rules = getattr(self, "_group_members_norm", {})
        if not rules or not room:
            return frozenset()
        candidates: set[str] = set()

        def add(value: Any) -> None:
            norm = _normalize_text(value)
            if norm:
                candidates.add(norm)

        add(room)
        for name in room_names:
            add(name)
        meta = meta_lookup.get(room) if isinstance(meta_lookup, Mapping) else None
        if isinstance(meta, Mapping):
            for field in ("username", "display_name", "remark", "nick_name", "nickname", "alias", "group_nickname"):
                add(meta.get(field))
        matched: set[str] = set()
        for ident in candidates:
            members = rules.get(ident)
            if members:
                matched.update(members)
            table = ident[2:] if ident.startswith("v_msg_") else ""
            if table:
                members = rules.get(table)
                if members:
                    matched.update(members)
        return frozenset(matched)

    def _person_matches_group_rule(
        self,
        uid: str,
        disp: str,
        meta_lookup: Mapping[str, Mapping[str, Any]],
        rule_members: frozenset[str],
        room: str,
        name_index: Mapping[str, List[Mapping[str, Any]]],
    ) -> bool:
        if not rule_members:
            return False
        room_norm = _normalize_text(room)
        names: set[str] = set()

        def add(value: Any) -> None:
            norm = _normalize_text(value)
            if not norm:
                return
            names.add(norm)
            prefix, sep, suffix = norm.rpartition("\0")
            if sep and suffix and (not prefix or prefix == room_norm):
                names.add(suffix)

        add(uid)
        add(disp)
        meta = meta_lookup.get(uid) if uid and isinstance(meta_lookup, Mapping) else None
        if isinstance(meta, Mapping):
            for field in ("username", "display_name", "remark", "nick_name", "nickname", "alias", "group_nickname"):
                add(meta.get(field))
            for pair in meta.get("group_aliases") or ():
                if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                    prefix = _normalize_text(pair[0])
                    if not prefix or prefix == room_norm:
                        add(pair[1])
        if disp and isinstance(name_index, Mapping):
            for candidate in name_index.get(_normalize_text(disp), ()):
                if not isinstance(candidate, Mapping):
                    continue
                for field in ("username", "display_name", "remark", "nick_name", "nickname", "alias"):
                    add(candidate.get(field))
        return bool(names & rule_members)

    def _is_person_excluded(
        self,
        wxid: str,
        name: str,
        meta_lookup: Mapping[str, Mapping[str, Any]],
        name_index: Mapping[str, List[Mapping[str, Any]]],
        room: str = "",
        *,
        room_names: Iterable[str] = (),
    ) -> bool:
        """Check whether a sender or quoted author is excluded by id, display name, or group rule."""
        uid = wxid.strip()
        disp = name.strip()
        if not uid and not disp:
            return False
        if room:
            rule_members = self._group_rule_members(room, meta_lookup, room_names)
            if self._person_matches_group_rule(uid, disp, meta_lookup, rule_members, room, name_index):
                return True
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
            if self.is_excluded("", display_name=disp, is_group=False):
                return True
            candidates = name_index.get(_normalize_text(disp), ())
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

    def record_author_hidden(self, people, rooms, names, meta, index, *, room: str = "") -> bool:
        """A room identifies the source chat, never the author of an item or quote."""
        if any(self._is_person_excluded(uid, "", meta, index, room) for uid in (*people, *rooms)):
            return True
        if people and all(
            uid in meta and meta[uid].get("is_contact", True) and not meta[uid].get("is_group") for uid in people
        ):
            return False
        if rooms:
            context_rooms = tuple(dict.fromkeys(rooms))
        else:
            context_rooms = tuple(dict.fromkeys(([room] if room else []) + [""]))
        return not names or any(
            self._is_person_excluded("", name, meta, index, context_room)
            for name in names for context_room in context_rooms
        )

    def _notice_hidden(self, source: str, meta, index, room: str) -> bool:
        """System notices have no author, so any hidden participant hides the whole notice."""
        return self.participants_hidden(*_notice_parts(source), meta, index, room)

    def participants_hidden(self, people, texts, meta, index, room: str) -> bool:
        """Match known participants and remaining plain-text mentions in a group record."""
        if any(self._is_person_excluded(uid, name, meta, index, room) for uid, name in people):
            return True
        hidden = self._hidden_names(index, meta, room)
        if not hidden:
            return False
        visible: Dict[str, set[str]] = {}
        for uid, name in people:
            if uid in meta:
                visible.setdefault(uid, _names_in_room(_person_names(meta[uid]), room)).add(_plain_text(name) or uid)
        return any(_names_hidden_person(text, hidden, visible.values()) for text in texts)

    def _hidden_names(self, index, meta, room: str) -> set[str]:
        cached = getattr(self, "_hidden_keys", None)
        if cached is None or cached.get("index") is not index:
            cached = {"index": index, "rooms": {}}
            object.__setattr__(self, "_hidden_keys", cached)
        if room not in cached["rooms"]:
            keys = {
                key for key in index if self._is_person_excluded("", key, meta, index, room)
            }
            cached["rooms"][room] = keys | getattr(self, "_contacts_norm")
        return _names_in_room(cached["rooms"][room], room)

    def _card_hidden(self, source: str, meta, index, sid: str) -> bool:
        """Treat a notification as one unit, including fields omitted from its preview."""
        from chatvault_mcp.db.message_format import _safe_parse_xml

        root = _safe_parse_xml(source)
        if root is None:
            return True
        hidden = self._hidden_names(index, meta, sid) | set(self._groups_norm)
        for node in root.iter():
            for value in (node.text, node.tail, *node.attrib.values()):
                if not value or not value.strip():
                    continue
                text = _plain_text(_unescape_bounded(value))
                # A verified service can share its display name with a hidden contact.
                if (node.tag == "display_name" and value == node.text and sid in meta
                        and text in _person_names(meta[sid])):
                    continue
                if text in hidden or _names_hidden_person(text, hidden, ()):
                    return True
        return False

    def filter_record_xml(self, text: str, meta, index, *, room: str = "") -> Optional[Element]:
        return _clean_record_xml(
            text,
            lambda node: self.record_author_hidden(*_forward_sources(node), meta, index, room=room),
        )[0]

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
        sid_names = (display, remark, nick_name, alias)
        if self._is_person_excluded(sender_wxid, sender_name, meta_lookup, name_index, sid, room_names=sid_names):
            return None
        if sender_wxid and not sid and self.is_excluded(
            sender_wxid, remark=remark, nick_name=nick_name, alias=alias, tags=tags, is_group=False
        ):
            return None

        if msg.get("voice_transcript") and (not sender_wxid or sender_wxid.isdecimal()) and not (
            self._is_known_direct_chat({"session": sid}, meta_lookup)
        ):
            return None
        for key in ("transfer", "red_packet"):
            payment = msg.get(key)
            if isinstance(payment, PaymentInfo) and any(
                self._is_person_excluded(uid, name, meta_lookup, name_index, sid, room_names=sid_names)
                for uid, name in payment.parties.items()
            ):
                return None
        if str(msg.get("shard") or "").startswith("biz_"):
            if (
                not meta or not meta.get("is_contact", True)
                or str(meta.get("username") or sid).startswith("Msg_")
                or not sender_wxid or not getattr(msg.get("sender_wxid"), "verified", sender_wxid in meta_lookup)
            ):
                return None

        out = dict(msg)
        content = out.get("content")
        source = content.source if isinstance(content, (ForwardPreview, CardPreview, QuotePreview)) else content
        # Only confirmed mini programs use source IDs instead of a whole-card check.
        source_ids = None
        if isinstance(content, MiniProgramPreview):
            source_ids = content.source_ids
        elif (
            out.get("type") in (49, "49", None)
            and isinstance(content, str)
            and not isinstance(content, (ForwardPreview, QuotePreview))
            and (
                str(out.get("sub_type")) in _MINI_PROGRAM_SUBTYPES
                or out.get("sub_type") in (None, 0, "0") and _MINI_PROGRAM_RE.search(source)
                or out.get("sub_type") in (5, "5") and "<mmreader" in source and "<weappinfo" in source
            )
        ):
            try:
                source_ids = mini_program_sources(_parse_envelope(source), out.get("sub_type"))
            except (ParseError, ExpatError, ValueError, RecursionError):
                return None
        # A restored message inherits the revoke row's label, not its source.
        shard = None if msg.get("restored_from_recall") else msg.get("shard")
        if (
            not is_regular_message_shard(shard)
            and isinstance(source, str)
            and "<mmreader" in source.lower()
            and source_ids is None
        ):
            if self._card_hidden(source, meta_lookup, name_index, sid):
                return None
        elif "template_fields" in msg or "articles" in msg:
            return None  # Service-only fields require the original card evidence.
        source = content.source if isinstance(content, ForwardPreview) else content

        def excluded(value: str) -> bool:
            name = strip_invisible_controls(_unescape_bounded(value)).strip()
            return self._is_person_excluded("", name, meta_lookup, name_index, sid, room_names=sid_names)

        if isinstance(source, str) and (
            isinstance(content, ForwardPreview) or "forwarded_items" in out
            or msg.get("sub_type") in (19, "19") or is_forward_message(source)
        ):
            root = self.filter_record_xml(source, meta_lookup, name_index, room=sid)
            for field in ("snippet", "title", "description", "summary", "quoted", "reply_to_server_id",
                          "forwarded_items", "item_count", "transfer", "red_packet", "mini_program", "pat", "announcement"):
                out.pop(field, None)
            if root is None:
                if query and query.strip():
                    return None
                out["content"] = _FORWARD_HIDDEN
            else:
                xml = tostring(root, encoding="unicode")
                if query and query.strip().casefold() not in xml.casefold():
                    return None
                if isinstance(content, ForwardPreview):
                    # Recall merging can run the policy again on the compact projection.
                    preview = ForwardPreview("[聊天记录] " + _record_preview(root))
                    preview.source = xml
                    out["content"] = preview
                    if "forwarded_items" in msg:
                        from chatvault_mcp.db.message_format import forwarded_items

                        items = forwarded_items(root)
                        if items:
                            out.update(forwarded_items=items, item_count=len(items))
                else:
                    out["content"] = xml
                if "title" in msg:
                    out["title"] = "聊天记录"
            return out

        def clean_quote(block: str) -> Optional[str]:
            root, changed = _clean_record_xml(
                block,
                lambda node: self.record_author_hidden(*_forward_sources(node), meta_lookup, name_index, room=sid),
                reference=True,
            )
            if root is None:
                return None
            return tostring(root, encoding="unicode") if changed else block

        quote_redacted = quote_modified = False
        quoted_obj = out.get("quoted")
        if isinstance(content, QuotePreview):
            from chatvault_mcp.db.message_format import format_message_for_agent

            source, quote_redacted = _scrub_refermsg_blocks(content.source, clean_quote)
            out["content"] = str(content)
            if source != content.source:
                quote_modified = True
                fmt = format_message_for_agent(source, 49, 57, shard=shard)
                out["content"] = str(fmt["text"])
                if not quote_redacted and quoted_obj is not None:
                    out["quoted"] = fmt.get("quoted")
        elif isinstance(quoted_obj, Mapping):
            q_wxid = strip_invisible_controls(_unescape_bounded(str(quoted_obj.get("sender_wxid") or ""))).strip()
            q_name = strip_invisible_controls(_unescape_bounded(str(quoted_obj.get("sender") or ""))).strip()
            q_content = str(quoted_obj.get("content") or "")
            nested_quoted_excluded = False
            if q_content and "[回复" in q_content:
                for sp_m in _QUOTED_REPLY_SPEAKER_RE.finditer(q_content):
                    sp_name = sp_m.group(1).strip()
                    if sp_name and excluded(sp_name):
                        nested_quoted_excluded = True
                        break
            if (
                self.record_author_hidden(
                    [q_wxid] if q_wxid and not _is_group_session_id(q_wxid) else [],
                    [q_wxid] if _is_group_session_id(q_wxid) else [],
                    [q_name] if q_name else [], meta_lookup, name_index, room=sid,
                )
                or nested_quoted_excluded
            ):
                out.pop("quoted", None)
                quote_redacted = True

        content_val = out.get("content")
        if isinstance(content_val, str) and "refermsg" in content_val.lower():
            encoded = "<refermsg" not in content_val.lower()

            original = _unescape_bounded(content_val) if encoded else content_val
            cleaned, removed = _scrub_refermsg_blocks(original, clean_quote)
            if original != cleaned:
                out["content"] = cleaned
                quote_modified = True
                quote_redacted |= removed
                if not removed and isinstance(quoted_obj, Mapping):
                    from chatvault_mcp.db.message_format import format_message_for_agent

                    out["quoted"] = format_message_for_agent(cleaned, 49, 57, shard=shard).get("quoted")

        if (
            not quote_redacted
            and not isinstance(content, QuotePreview)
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
            out.pop("quoted", None)
            out.pop("reply_to_server_id", None)
            if isinstance(out.get("content"), str) and "[回复" in out["content"]:
                out["content"] = _strip_quoted_reply_prefix(out["content"])
        if quote_redacted or quote_modified:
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
                    return sanitized
        if source_ids is not None:
            if any(
                self._is_person_excluded(uid, "", meta_lookup, name_index, sid, room_names=sid_names)
                for uid in source_ids
            ):
                return None
            return out

        source = content.source if isinstance(content, (CardPreview, NoticePreview)) else str(content or "")
        is_notice = (
            isinstance(content, NoticePreview) or str(out.get("sub_type")) in ("62", "87", "2000", "2001")
            or str(out.get("type")) != "1" and _NOTICE_APP_RE.search(source)
            or (is_grp or _is_group_session_id(sid)) and out.get("type") in (10000, 10002)
        )
        if is_notice and (not out.get("restored_from_recall") or str(out.get("type")) == "49") and (
            self._notice_hidden(source, meta_lookup, name_index, sid)
        ):
            return None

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
        if str(meta.get("type")) in ("34", "43") and hit.get("source_kind") == "chat":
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

    out = _QUERY_TOKEN_PATTERN.sub(lambda match: match[1] + _sub_token(match), out)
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


_USER_PATH_PATTERN = re.compile(
    r"""(?i)(/home/|(?:[a-z]:)?[/\\]{1,2}users[/\\]{1,2})[^/\\\r\n'"]+"""
)
_WXID_PATTERN = re.compile(r"(?i)wxid_[a-z0-9_-]+")
_ROOM_PATTERN = re.compile(r"(?i)(?<![a-z0-9_-])[a-z0-9_-]+@(?:im\.)?chatroom\b")
_ERR_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+\S+")
_SECRET_FIELD = re.compile(
    r"(?i)(?:^|[_-])(?:authorization|(?:api|access|refresh|id|auth|bearer|bot|session)[_-]?token|token|"
    r"(?:api|private|secret|encryption)[_-]?key|password|passphrase|client[_-]?secret|secret|cookie)$"
)
_QUERY_TOKEN_PATTERN = re.compile(
    r"(?i)([?&](?:token|key|api[_-]?key|access_token|refresh_token|auth|signature|password)=)"
    r"""(?!\[REDACTED(?:_TOKEN)?\](?:[&\s'"<>]|\]\]>|$))[^&\s'"<>]+?(?=\]\]>|[&\s'"<>]|$)"""
)


def redact_sensitive(text: str) -> str:
    """Redact personal WeChat IDs, private paths, and authentication tokens."""
    if not text:
        return ""
    text = _redact_pem_blocks(text, {})
    text = _SQLCIPHER_KEY_RE.sub("[REDACTED_KEY]", text)
    text = _QUERY_TOKEN_PATTERN.sub(r"\1[REDACTED]", text)
    text = _API_TOKEN_RE.sub("[REDACTED_TOKEN]", text)
    text = _ROOM_PATTERN.sub("[REDACTED_GROUP]", text)
    text = _WXID_PATTERN.sub("[REDACTED_WXID]", text)
    text = _USER_PATH_PATTERN.sub(r"\1[USER]", text)
    text = _ERR_BEARER_PATTERN.sub("Bearer [REDACTED_TOKEN]", text)
    return text


def redact_data(data: Any) -> Any:
    """Recursively redact sensitive strings within collections and values."""
    if isinstance(data, str):
        return redact_sensitive(data)
    if isinstance(data, dict):
        return {
            (redact_sensitive(k) if isinstance(k, str) else k): (
                "[REDACTED]" if isinstance(k, str) and _SECRET_FIELD.search(k) else redact_data(v)
            )
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [redact_data(item) for item in data]
    if isinstance(data, tuple):
        return tuple(redact_data(item) for item in data)
    if isinstance(data, set):
        return {redact_data(item) for item in data}
    return data


def map_card_text(value: Any, transform: Callable[[str], str], *, dynamic_keys: bool = False) -> Any:
    """Visit all external strings, including the template's user-defined field names."""
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, list):
        return [map_card_text(item, transform) for item in value]
    if isinstance(value, dict):
        return {
            (transform(key) if dynamic_keys else key): map_card_text(item, transform, dynamic_keys=key == "fields")
            for key, item in value.items()
        }
    return value


def redact_message(
    msg: Mapping[str, Any],
    *,
    redact_urls: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Return a deep-copied message dict with text payload fields redacted."""
    copied: Dict[str, Any] = copy.deepcopy(dict(msg))
    total_counts: Dict[str, int] = {}

    def scrub(value: Any) -> Any:
        if isinstance(value, str) and value:
            value, counts = redact_text(value, redact_urls=redact_urls)
            for key, n in counts.items():
                total_counts[key] = total_counts.get(key, 0) + n
        elif isinstance(value, dict):
            for key, item in value.items():
                value[key] = scrub(item)
        elif isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    for field in (*_MESSAGE_TEXT_FIELDS, "forwarded_items", "transfer", "red_packet", "mini_program",
                  "pat", "announcement", "quoted"):
        if field in copied:
            copied[field] = scrub(copied[field])

    for key in ("template_fields", "articles", "url"):
        if key in copied:
            copied[key] = map_card_text(copied[key], scrub)

    media_text = copied.get("media_text")
    if isinstance(media_text, dict) and "text" in media_text:
        media_text["text"] = scrub(media_text["text"])

    return copied, total_counts

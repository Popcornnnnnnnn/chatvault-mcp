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

"""Read-only readers for decrypted group solitaires (solitaire.db) and friend requests (general.db)."""

from __future__ import annotations

import contextlib
import heapq
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any, Dict, Iterator, Optional
from xml.parsers.expat import ExpatError

from chatvault_mcp.db.doc_parser import safe_xml_fromstring
from chatvault_mcp.db.media import _protobuf_bytes
from chatvault_mcp.db.shards import SnapshotUnstable, md5_table
from chatvault_mcp.privacy import (
    PrivacyPolicy,
    _plain_text,
    _unescape_bounded,
    redact_sensitive,
    redact_text,
    strip_invisible_controls,
)
from chatvault_mcp.privacy_scope import (
    PrivacyMetadataError,
    SessionMetaIndex,
    _load_contact_metadata,
    is_session_excluded,
)

_MAX_BYTES = 65536

_SOLITAIRE_TABLE_RE = re.compile(r"^Solitaire_([0-9a-fA-F]{32})$")

_FMESSAGE_SCENE_LABELS: Dict[int, str] = {
    1: "qq_search",
    3: "wechat_id_search",
    6: "friend_verify",
    10: "mobile_contacts",
    13: "mobile_contacts",
    14: "group_chat",
    15: "phone_search",
    17: "contact_card",
    18: "nearby",
    25: "drift_bottle",
    30: "qr_code",
}


def _coerce_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _fmt_time(ts: int) -> str:
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
    except (OverflowError, OSError, ValueError):
        return ""


def _extract_fmessage_detail_text(buf: Any) -> str:
    """Read only field 1.2 and reject malformed or ambiguous protobufs."""
    if not isinstance(buf, bytes) or len(buf) > _MAX_BYTES:
        return ""
    try:
        return _protobuf_bytes(_protobuf_bytes(buf, 1), 2).decode().strip()
    except (IndexError, ValueError):
        return ""


def _text(value: Any, redact: bool = False) -> str:
    text = strip_invisible_controls(_coerce_text(value)).strip()
    return redact_sensitive(redact_text(text)[0]) if redact else text


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        return db
    except sqlite3.Error:
        db.close()
        raise


def _file_state(path: Path) -> Optional[tuple[int, ...]]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextlib.contextmanager
def _snapshot(path: Path, *, privacy: bool = False) -> Iterator[Optional[sqlite3.Connection]]:
    """Only a missing optional snapshot is empty. Never forward SQLite diagnostics to MCP."""
    wal = path.with_name(path.name + "-wal")
    try:
        if path.parent.is_symlink() or path.parent.parent.is_symlink():
            raise OSError
        before = _file_state(path)
        if before is None:
            if privacy:
                raise PrivacyMetadataError("Contact directory required for privacy filtering is missing.")
            yield None
            return
        before_wal = _file_state(wal)
        with contextlib.closing(_connect(path)) as db:
            db.execute("BEGIN")
            yield db
        if before != _file_state(path) or before_wal != _file_state(wal):
            raise SnapshotUnstable
    except SnapshotUnstable:
        raise SnapshotUnstable("Databases changed during the read. Try again.") from None
    except (sqlite3.Error, OSError, OverflowError) as exc:
        if privacy:
            raise PrivacyMetadataError("Cannot read the contact directory for privacy filtering.") from None
        if isinstance(exc, (sqlite3.OperationalError, OSError)):
            raise sqlite3.OperationalError("Cannot read the local archive. Check access and retry.") from None
        raise sqlite3.DatabaseError("The local archive is damaged or has an unsupported schema.") from None


def _contacts(root: Path, policy: PrivacyPolicy) -> SessionMetaIndex:
    """Use the local contact snapshot only. Never substitute a hash for a group name."""
    path = root / "contact/contact.db"
    with _snapshot(path, privacy=not policy.is_empty) as db:
        if db is None:
            return SessionMetaIndex.empty()
        cols = {r[1] for r in db.execute("PRAGMA table_info(contact)")}
        if not cols and policy.is_empty:
            return SessionMetaIndex.empty()
        name_fields = ("nick_name", "remark", "alias")
        names = [c for c in name_fields if c in cols]
        if not policy.is_empty and ("username" not in cols or len(names) != len(name_fields)):
            raise PrivacyMetadataError("Contact directory is incomplete for privacy filtering.")
        if policy.excluded_tags and "tags" not in cols:
            raise PrivacyMetadataError("Contact tags required for privacy filtering are unavailable.")
        if "username" not in cols or not names:
            raise sqlite3.DatabaseError
        meta = {}
        fields = ["username", *names]
        # An incomplete directory cannot safely resolve name- or tag-based exclusions.
        if db.execute(f"SELECT 1 FROM contact WHERE NOT ({_bounded(fields)}) LIMIT 1").fetchone():
            if not policy.is_empty:
                raise PrivacyMetadataError("Contact directory exceeds the field size limit for privacy filtering.")
            raise sqlite3.DatabaseError
        tags, aliases = ({}, {}) if policy.is_empty else _load_contact_metadata(path)
        for uid, *values in db.execute(f"SELECT {', '.join(fields)} FROM contact"):
            uid = _text(uid)
            if not policy.is_empty and (not uid or uid in meta):
                raise PrivacyMetadataError("Contact directory has missing or ambiguous identities.")
            if not uid:
                continue
            info = dict(zip(names, map(_text, values)))
            display = info.get("remark") or info.get("nick_name") or info.get("alias")
            meta[uid] = dict(
                info,
                username=uid,
                display_name=display or uid,
                is_group=uid.endswith(("@chatroom", "@im.chatroom")),
                tags=tags.get(uid),
                group_aliases=aliases.get(uid),
            )
        if not meta and not policy.is_empty:
            raise PrivacyMetadataError("Contact directory required for privacy filtering is empty.")
        for uid in aliases.keys() - meta.keys():
            meta[uid] = dict(username=uid, group_aliases=aliases[uid], is_contact=False)
    return SessionMetaIndex(meta, name_index={} if policy.is_empty else None, all_name_index={})


def _page(key: str, limit: int, offset: int, redact: bool) -> dict:
    return {
        "schema": "wechat.core.v1",
        key: [],
        "total": 0,
        "limit": max(1, min(int(limit), 200)),
        "offset": max(0, int(offset)),
        "has_more": False,
        "freshness": int(time.time()),
        "redacted": redact,
    }


def _bounded(columns: list[str]) -> str:
    # Only caller-owned, allowlisted column names reach this projection.
    return " AND ".join(f"coalesce(length(CAST({c} AS BLOB)),0) <= {_MAX_BYTES}" for c in columns)


def _solitaire_body(
    xml: str, content: str, header: str, footer: str, room: str, policy: PrivacyPolicy, meta: SessionMetaIndex
) -> str:
    people = []
    texts = [header, footer]
    if not xml.startswith("<") and _unescape_bounded(xml).lstrip().startswith("<"):
        xml = _unescape_bounded(xml).lstrip()
    if xml.startswith("<"):
        try:
            root = safe_xml_fromstring(xml, max_bytes=_MAX_BYTES)
        except (ValueError, ExpatError, RecursionError):
            return ""
        if root.tag != "solitaire" or len(root.findall("content")) != 1 or len(root.findall("au")) > 1:
            return ""
        # Weixin stores the organizer in au and each signup in content/i/{u,c}.
        people.append((_text(root.findtext("au")), ""))
        entries = root.findall("content/i")
        if not entries or len(entries) > 1000:
            return ""
        for entry in entries:
            if len(entry.findall("u")) != 1 or len(entry.findall("c")) > 1 or len(entry.find("u")):
                return ""
            people.append((_text(entry.findtext("u")), ""))
            texts.append(_text(entry.findtext("c")))
        if not policy.is_empty and any(not uid for uid, _ in people):
            return ""
        body = content or "\n".join(texts[2:])
    else:
        body = xml or content
    if not policy.is_empty and policy.participants_hidden(
        people,
        (_plain_text(_unescape_bounded(t)) for t in (*texts, content, body) if t),
        meta.meta_map,
        meta.name_index,
        room,
    ):
        return ""
    return body


class SolitaireReader:
    """Read-only reader for decrypted WeChat group solitaires."""

    def __init__(self, decrypted_dir: Optional[Path | str]) -> None:
        self.decrypted_dir = Path(decrypted_dir) if decrypted_dir else None

    def list_solitaires(
        self,
        *,
        chat: Optional[str] = None,
        query: Optional[str] = None,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        policy: PrivacyPolicy = PrivacyPolicy(),
        redact: bool = False,
    ) -> Dict[str, Any]:
        page = _page("solitaires", limit, offset, redact)
        if self.decrypted_dir is None:
            return page
        start = page["offset"]
        stop = start + page["limit"]
        with _snapshot(self.decrypted_dir / "solitaire/solitaire.db") as db:
            if db is None:
                return page
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not any(_SOLITAIRE_TABLE_RE.fullmatch(table) for table in tables):
                return page
            meta = _contacts(self.decrypted_dir, policy)
            records = self._records(
                db, tables, meta, policy, redact, _text(chat).casefold(), _text(query).casefold(), since, until
            )

            def counted():
                for item in records:
                    page["total"] += 1
                    yield item

            newest = heapq.nlargest(stop, counted(), key=lambda item: (item["active_time"], item["chatroom"]))
            page["solitaires"] = newest[start:]
            page["has_more"] = page["total"] > stop
        return page

    def _records(self, db, tables, meta, policy, redact, chat, query, since, until) -> Iterator[dict]:
        groups = {
            md5_table(uid)[4:]: uid
            for uid, info in meta.meta_map.items()
            if info.get("is_group") and info["display_name"] != uid
        }
        for table in sorted(tables):
            match = _SOLITAIRE_TABLE_RE.fullmatch(table)
            if not match:
                continue
            digest = match[1].lower()
            room = groups.get(digest)
            if not room or is_session_excluded(policy, room, meta, is_group=True):
                continue
            name = _text(meta.meta_map[room]["display_name"], redact)
            room_id = "[REDACTED_GROUP]" if redact else room
            if chat and chat not in room_id.casefold() and chat not in name.casefold():
                continue
            cols = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            if "active_time" not in cols or not cols.intersection(("content", "solitaire_string")):
                raise sqlite3.DatabaseError
            fields = [c for c in ("header", "footer", "content", "solitaire_string", "active_time", "sid") if c in cols]
            # These two tables have group-wide metadata, with no reliable link to a visible entry.
            extra = {} if not policy.is_empty else self._group_details(db, tables, digest, redact)
            sql = f'SELECT {", ".join(fields)} FROM "{table}" WHERE {_bounded(fields)} ORDER BY active_time DESC'
            for row in db.execute(sql):
                values = dict(zip(fields, row))
                try:
                    ts = int(values["active_time"])
                except (TypeError, ValueError, OverflowError):
                    continue
                if ts < since or (until is not None and ts > until):
                    continue
                header, footer, content, xml = (
                    _text(values.get(c)) for c in ("header", "footer", "content", "solitaire_string")
                )
                body = _solitaire_body(xml, content, header, footer, room, policy, meta)
                if not body:
                    continue
                header, footer, body = (_text(t, redact) for t in (header, footer, body))
                if query and query not in " ".join([room_id, name, header, footer, body]).casefold():
                    continue
                lines = [line.strip() for line in body.splitlines() if line.strip()]
                if len(lines) > 1000:
                    continue
                item = dict(
                    chatroom=room_id,
                    chat_name=name,
                    header=header,
                    footer=footer,
                    content=body,
                    items=lines,
                    item_count=len(lines),
                    active_time=ts,
                    time=_fmt_time(ts),
                    **extra,
                )
                if not redact and policy.is_empty:
                    item["table_hash"] = digest
                    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid := _text(values.get("sid"))):
                        item["sid"] = sid
                yield item

    @staticmethod
    def _group_details(db, tables, digest, redact):
        valid, fold = f"SolitaireValid_{digest}", f"SolitaireFold_{digest}"
        entries = []
        count = 0
        if valid in tables:
            for title, flag, local_id, ts in db.execute(
                f'SELECT title, valid, local_id, create_time FROM "{valid}" '
                "WHERE length(CAST(title AS BLOB)) <= 1024 ORDER BY create_time DESC LIMIT 50"
            ):
                if all(isinstance(v, int) for v in (flag, local_id, ts)):
                    entries.append(
                        dict(
                            title=_text(title, redact),
                            valid=bool(flag),
                            local_id=local_id,
                            create_time=ts,
                            time=_fmt_time(ts),
                        )
                    )
        if fold in tables:
            count = db.execute(f'SELECT count(*) FROM "{fold}"').fetchone()[0]
        return dict(valid_entries=entries, fold_count=count)


class FriendRequestReader:
    """Read-only reader for friend requests in FMessageTable."""

    def __init__(self, decrypted_dir: Optional[Path | str]) -> None:
        self.decrypted_dir = Path(decrypted_dir) if decrypted_dir else None

    def list_requests(
        self,
        *,
        direction: str = "all",
        query: Optional[str] = None,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        policy: PrivacyPolicy = PrivacyPolicy(),
        redact: bool = False,
    ) -> Dict[str, Any]:
        direction = direction.strip().lower()
        if direction not in ("all", "incoming", "outgoing"):
            raise ValueError("Expected direction all, incoming or outgoing")
        page = _page("requests", limit, offset, redact)
        if self.decrypted_dir is None:
            return page
        with _snapshot(self.decrypted_dir / "general/general.db") as db:
            if db is None:
                return page
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='FMessageTable'").fetchone():
                return page
            cols = {r[1] for r in db.execute("PRAGMA table_info(FMessageTable)")}
            if not {"user_name_", "timestamp_", "is_sender_"} <= cols:
                raise sqlite3.DatabaseError
            meta = _contacts(self.decrypted_dir, policy)
            fields = [
                c
                for c in (
                    "user_name_",
                    "type_",
                    "timestamp_",
                    "content_",
                    "is_sender_",
                    "scene_",
                    "remark_",
                    "nick_name_",
                    "nickname_",
                    "fmessage_detail_buf_",
                )
                if c in cols
            ]
            db.text_factory = bytes
            # Outgoing rows can copy the encrypted identity into user_name_. Compare
            # inside SQLite so no auth column is returned to Python, even on error.
            predicates = [_bounded(fields)]
            for secret in ("ticket_", "encrypt_user_name_"):
                if secret in cols:
                    checks = " AND ".join(
                        f"coalesce(instr(CAST({c} AS BLOB), CAST({secret} AS BLOB)), 0) = 0" for c in fields
                    )
                    predicates.append(f"(coalesce(length({secret}), 0) = 0 OR ({checks}))")
            sql = (
                f"SELECT {', '.join(fields)} FROM FMessageTable WHERE {' AND '.join(predicates)} "
                "ORDER BY timestamp_ DESC, rowid DESC"
            )
            query = _text(query).casefold()
            for row in db.execute(sql):
                item = self._request(dict(zip(fields, row)), meta, policy, redact)
                if not item or (direction != "all" and item["direction"] != direction):
                    continue
                if item["timestamp"] < since or (until is not None and item["timestamp"] > until):
                    continue
                if query and not any(
                    query in item[k].casefold() for k in ("username", "display_name", "remark", "content", "scene_name")
                ):
                    continue
                if page["offset"] <= page["total"] < page["offset"] + page["limit"]:
                    page["requests"].append(item)
                page["total"] += 1
            page["has_more"] = page["total"] > page["offset"] + page["limit"]
        return page

    @staticmethod
    def _request(row, meta, policy, redact):
        try:
            ts = int(row["timestamp_"])
            sender = int(row["is_sender_"])
            scene = int(row.get("scene_") or 0)
            kind = int(row.get("type_") or 0)
        except (TypeError, ValueError, OverflowError):
            return None
        uid = _text(row["user_name_"])
        remark = _text(row.get("remark_"))
        nick = _text(row.get("nick_name_"))
        nickname = _text(row.get("nickname_"))
        if (
            not uid
            or uid.endswith("@stranger")
            or sender not in (0, 1)
            or is_session_excluded(
                policy, uid, meta, extra_remark=remark, extra_nick=nick, extra_display=nickname, is_group=False
            )
        ):
            return None
        content = _text(row.get("content_")) or _extract_fmessage_detail_text(row.get("fmessage_detail_buf_"))
        display = remark or nick or nickname or meta.meta_map.get(uid, {}).get("display_name") or uid
        # Some snapshots contain verification envelopes instead of greeting text.
        if any(
            re.search(r"(?i)<(?:\?xml|msg\b)|(?:ticket_?|encrypt_user_name_?)\s*[\"']?\s*[:=]", text)
            for text in map(_unescape_bounded, (content, display, remark, uid))
        ):
            return None
        if redact:
            if display == uid:
                display = "[REDACTED_WXID]"
            uid = "[REDACTED_WXID]"
        return dict(
            username=uid,
            display_name=_text(display, redact),
            direction="outgoing" if sender else "incoming",
            is_sender=bool(sender),
            content=_text(content, redact),
            remark=_text(remark, redact),
            scene=scene,
            scene_name=_FMESSAGE_SCENE_LABELS.get(scene, f"scene_{scene}"),
            type=kind,
            timestamp=ts,
            time=_fmt_time(ts),
        )

# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Allowlisted fields from registered local copies. No account discovery or remote media resolution."""

from __future__ import annotations

import re
import sqlite3
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from contextlib import closing
from pathlib import Path
from typing import Literal

from chatvault_mcp.db.decompress import clean_content
from chatvault_mcp.db.doc_parser import MAX_MESSAGE_XML_BYTES, safe_xml_fromstring
from chatvault_mcp.db.favorites import FavoritesReader
from chatvault_mcp.media_jobs.source import View
from chatvault_mcp.messaging.model import digest
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.privacy_scope import filter_favorite, is_moment_author_excluded
from chatvault_mcp.social.records import Attachment, Comment, Contact, Data, Favorite, Group, Member, Post, Tag

_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_@.:-]{0,191}")
_KINDS = ("person", "group", "official", "service")
Section = Literal["directory", "groups", "timeline", "favorites"]
_FIELDS = (
    "username",
    "local_type",
    "account_kind",
    "remark",
    "nick_name",
    "alias",
    "pinyin",
    "quan_pin",
    "country",
    "province",
    "city",
    "region",
    "gender",
    "phone",
    "email",
    "tags",
    "is_friend",
    "starred",
    "blocked",
    "chat_only",
    "hide_my_moments",
    "hide_their_moments",
)


def _text(value) -> str:
    return redact_sensitive(value.strip()) if isinstance(value, str) else ""


def _id(value) -> str:
    return value if isinstance(value, str) and _ID.fullmatch(value) else ""


def _flag(value) -> bool | None:
    return bool(value) if type(value) is int and value in (0, 1) else None


def _version(*fields) -> int:
    # Registered copies lack a monotonic counter. Keep this fingerprint within JSON's safe integer range.
    return int(digest(*fields)[:13], 16) + 1


def _open(path: Path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    return db


def _fields(db: sqlite3.Connection, table: str, allowed: tuple[str, ...]) -> list[str]:
    found = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
    return [name for name in allowed if name in found]


def _directory(data: Data, view: View, *, groups: bool) -> None:
    if not view.rooms:
        return
    with closing(_open(view.reader.contact_db)) as db:
        fields = _fields(db, "contact", _FIELDS)
        if "username" not in fields:
            raise sqlite3.DatabaseError("Contact identity unavailable")
        data.supported.extend(["person", "group"])
        if "account_kind" in fields:
            data.supported.extend(["official", "service"])
        placeholders = ",".join("?" for _ in view.rooms)
        sql = f"SELECT {','.join(fields)} FROM contact WHERE username IN ({placeholders})"
        tags: dict[str, set[str]] = {}
        duplicates = set()
        for row in db.execute(sql, sorted(view.rooms)):
            rec = dict(row)
            who = _id(rec["username"])
            if not who or who in duplicates:
                continue
            if who in data.contacts:
                duplicates.add(who)
                del data.contacts[who]
                continue
            kind = rec.get("account_kind")
            if who.endswith("@chatroom"):
                kind = "group"
            elif kind not in _KINDS or kind == "group":
                kind = "person" if rec.get("local_type") == 1 and not who.startswith("gh_") else "unknown"
            region = _text(rec.get("region")) or " / ".join(
                filter(None, (_text(rec.get(k)) for k in ("country", "province", "city")))
            )
            gender = rec.get("gender")
            gender = {1: "male", 2: "female"}.get(gender, "") if type(gender) is int else _text(gender)
            profile = Contact(
                id=who,
                kind=kind,
                name=_text(rec.get("nick_name")),
                alias=_text(rec.get("alias")),
                remark=_text(rec.get("remark")),
                pinyin=_text(rec.get("pinyin") or rec.get("quan_pin")),
                region=region,
                gender=gender,
                phone=_text(rec.get("phone")),
                email=_text(rec.get("email")),
                friend=_flag(rec.get("is_friend")),
                **{
                    k: _flag(rec.get(k))
                    for k in ("starred", "blocked", "chat_only", "hide_my_moments", "hide_their_moments")
                },
            )
            data.contacts[who] = profile.model_copy(
                update={"revision": _version(profile.model_dump(exclude={"phone", "email"}))}
            )
            for name in _text(rec.get("tags")).split(","):
                if name.strip():
                    tags.setdefault(name.strip(), set()).add(who)
        if duplicates:
            data.gaps.append("ambiguous_contacts")
            data.ambiguous.extend(sorted(duplicates))
        for name, members in tags.items():
            members -= duplicates
            if not members:
                continue
            ident = "label-" + digest(name)[:20]
            data.tags[ident] = Tag(id=ident, name=name, members=sorted(members), revision=_version(sorted(members)))
        if not groups:
            return
        for contact in data.contacts.values():
            if contact.kind == "group":
                group = _group(db, view, contact)
                if group:
                    data.groups[group.id] = group


def _group(db, view, contact: Contact) -> Group | None:
    fields = _fields(
        db,
        "chat_room",
        (
            "id",
            "username",
            "owner",
            "announcement",
            "announcement_rich",
            "join_approval",
            "muted",
            "nickname",
            "show_names",
            "save_to_contacts",
        ),
    )
    if not {"id", "username", "owner"}.issubset(fields):
        return None
    rows = db.execute(f"SELECT {','.join(fields)} FROM chat_room WHERE username=? LIMIT 2", (contact.id,)).fetchall()
    if len(rows) != 1:
        return None
    info = dict(rows[0])
    owner = _id(info["owner"]) or None
    columns = _fields(db, "chatroom_member", ("room_id", "member_id", "role", "is_admin", "alias", "pinyin"))
    if not {"room_id", "member_id"}.issubset(columns):
        return None
    extras = {}
    for row in db.execute(f"SELECT {','.join(columns)} FROM chatroom_member WHERE room_id=?", (info["id"],)):
        if row["member_id"] in extras:
            return None
        extras[row["member_id"]] = dict(row)
    people = {}
    complete = True
    for offset in range(0, len(extras), 1000):
        page = view.reader.get_group_members(contact.id, limit=1000, offset=offset)
        if page["total"] != len(extras) or not page["members"]:
            complete = False
            break
        for record in page["members"]:
            who = _id(record["username"])
            extra = extras.get(record["member_id"])
            if not who or extra is None or who in people:
                complete = False
                continue
            role = extra.get("role")
            if who == owner:
                role = "owner"
            elif role not in ("admin", "member"):
                role = {True: "admin", False: "member"}.get(_flag(extra.get("is_admin")), "unknown")
            people[who] = Member(id=who, role=role, alias=_text(extra.get("alias")), pinyin=_text(extra.get("pinyin")))
    complete = complete and len(people) == len(extras) and (owner is None or owner in people)
    group = Group(
        id=contact.id,
        name=contact.display,
        members=list(people.values()),
        complete=complete,
        owner=owner,
        announcement=_text(info.get("announcement")) if isinstance(info.get("announcement"), str) else None,
        rich=_flag(info.get("announcement_rich")),
        approval=_flag(info.get("join_approval")),
        muted=_flag(info.get("muted")),
        save_to_contacts=_flag(info.get("save_to_contacts")),
        show_names=_flag(info.get("show_names")),
        nickname=_text(info.get("nickname")),
    )
    return group.model_copy(update={"revision": _version(group.model_dump())})


def _attachment(node: ET.Element, index: int, *, note: bool) -> Attachment:
    fmt = _text(node.findtext("datafmt")).lower()
    raw = _text(node.findtext("type"))
    kind = (
        {"png": "image", "jpg": "image", "jpeg": "image", "mp4": "video"}.get(fmt, "file")
        if note
        else {"1": "image", "2": "image", "6": "video", "image": "image", "video": "video"}.get(raw, "unknown")
    )
    sha = _text(node.findtext("sha256"))
    length = node.findtext("fullsize" if note else "size") or ""
    variant = node.findtext("variant")
    return Attachment(
        name=_text(node.findtext("datatitle") or node.get("title")) or f"item-{index}",
        kind=kind,
        size=int(length) if re.fullmatch(r"[0-9]{1,12}", length) else None,
        sha256=sha if re.fullmatch(r"[a-f0-9]{64}", sha) else None,
        variant=variant if variant in ("original", "standard", "thumbnail") else "unknown",
    )


def _favorites(data: Data, view: View) -> None:
    reader = FavoritesReader(view.reader.db_dir, reader=view.reader)
    if not reader.available():
        data.gaps.append("favorites_unavailable")
        return
    with closing(reader._connect()) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        labels = reader._load_tag_map(db, tables)
        name_ids = reader._load_name_id_map(db, tables)
        for row in db.execute("SELECT * FROM fav_db_item"):
            try:
                raw_item = reader._row_to_item(row, labels, name_ids)
                extra_sources = [
                    u
                    for u in (
                        list(raw_item.get("_source_from_users") or ())
                        + list(raw_item.get("_source_chats") or ())
                    )
                    if u
                ]
                item = filter_favorite(view.privacy, raw_item, view.meta)
            except (ET.ParseError, ValueError, LookupError, RecursionError):
                data.gaps.append("incomplete_favorites")
                continue
            if not item:
                continue
            origin = _id(item["chat"] or item["from_user"])
            if origin not in view.rooms:
                continue
            if any(_id(src) not in view.rooms for src in extra_sources):
                continue
            if item["parse_error"] or item["local_id"] <= 0 or (item["from_user"] and not _id(item["from_user"])):
                data.gaps.append("incomplete_favorites")
                continue
            identity = str(item["server_id"]) if item["server_id"] > 0 else f"local-{item['local_id']}"
            if identity in data.favorites:
                raise sqlite3.DatabaseError("Ambiguous favorite identity")
            attachments = []
            if item["type"] == 18:
                content = clean_content(row["content"])
                if isinstance(content, str) and "<" in content:
                    try:
                        tree = safe_xml_fromstring(content[content.index("<") :], max_bytes=MAX_MESSAGE_XML_BYTES)
                    except (ET.ParseError, expat.ExpatError, ValueError, LookupError):
                        data.gaps.append("incomplete_favorites")
                        continue
                    attachments = [
                        _attachment(node, i, note=True) for i, node in enumerate(tree.findall(".//datalist/dataitem"))
                    ]
            note = Favorite(
                id=identity,
                origin=origin,
                author=_id(item["from_user"]) or None,
                kind=item["type_name"],
                title=_text(item["title"]),
                text=_text(item["description"]),
                updated=item["update_time"],
                labels=sorted(set(filter(None, map(_text, item["tags"])))),
                attachments=attachments,
            )
            data.favorites[identity] = note.model_copy(update={"revision": _version(note.model_dump())})


def _location(node: ET.Element) -> str | None:
    if name := _text(node.get("name") or node.get("poiName")):
        return name
    lat, lon = node.get("latitude"), node.get("longitude")
    if lat is None and lon is None:
        return None
    if not lat or not lon or not (-90 <= float(lat) <= 90 and -180 <= float(lon) <= 180):
        raise ValueError("Invalid location")
    return f"{lat}, {lon}" if float(lat) or float(lon) else None


def _comments(node: ET.Element) -> list[Comment]:
    items = [
        Comment(id=c.get("id"), author=c.get("author"), text=_text(c.text), parent=c.get("replyTo"))
        for c in node.findall("comment")
    ]
    if len(items) != len({c.id for c in items}):
        raise ValueError("Ambiguous comment ID")
    return items


def _local_comments(node: ET.Element) -> list[Comment]:
    items: list[Comment] = []
    for c in node.findall("user_comment"):
        if (c.findtext("b_deleted") or "0").strip() != "0":
            continue
        cid64 = (c.findtext("comment_64id") or "").strip()
        cid = cid64 if cid64 and cid64 != "0" else (c.findtext("comment_id") or "").strip()
        author = _id(c.findtext("username"))
        ref64 = (c.findtext("ref_comment_64id") or "").strip()
        ref = ref64 if ref64 and ref64 != "0" else (c.findtext("ref_comment_id") or "").strip()
        parent = _id(ref) if ref and ref != "0" else None
        if not cid or not author:
            raise ValueError("Invalid local comment")
        items.append(Comment(id=cid, author=author, text=_text(c.findtext("content")), parent=parent))
    if len(items) != len({c.id for c in items}):
        raise ValueError("Ambiguous comment ID")
    return items


def _likes(node: ET.Element) -> list[str]:
    authors = [_id(like.get("author")) for like in node.findall("like")]
    if not all(authors) or len(authors) != len(set(authors)):
        raise ValueError("Invalid like")
    return authors


def _local_likes(node: ET.Element) -> list[str]:
    authors: list[str] = []
    seen: set[str] = set()
    for like in node.findall("user_comment"):
        if (like.findtext("b_deleted") or "0").strip() != "0":
            continue
        author = _id(like.findtext("username"))
        if not author:
            raise ValueError("Invalid local like")
        if author not in seen:
            seen.add(author)
            authors.append(author)
    return authors


def _moments(data: Data, view: View) -> int:
    path = Path(view.reader.db_dir) / "sns/sns.db"
    with closing(_open(path)) as db:
        # Snapshot observation is an estimate, distinct from any post's timestamp.
        data.gaps.append("timeline_snapshot_only")
        data_time = int(max(p.stat().st_mtime for p in (path, Path(str(path) + "-wal")) if p.is_file()))
        for tid, user, content in db.execute("SELECT tid,user_name,content FROM SnsTimeLine"):
            if user not in view.rooms:
                continue
            try:
                root = safe_xml_fromstring(clean_content(content), max_bytes=MAX_MESSAGE_XML_BYTES)
                obj = root.find("TimelineObject")
                if obj is None:
                    raise ValueError
                ident = _id(obj.findtext("id") or str(tid))
                author = _id(obj.findtext("username") or user)
                if not ident or author != user:
                    raise ValueError
                if is_moment_author_excluded(
                    view.privacy, {"user_name": author, "nickname": root.findtext("LocalExtraInfo/nickname")}, view.meta
                ):
                    continue
                created = int(obj.findtext("createTime") or 0)
                # Invalid optional metadata cannot erase a separately attributable post.
                fields = {}
                for key, parser in (("location", _location), ("comments", _comments), ("likes", _likes)):
                    if (node := obj.find(key)) is not None:
                        try:
                            fields[key] = parser(node)
                        except (ValueError, TypeError, OverflowError):
                            data.gaps.append("incomplete_timeline")
                local = root.find("LocalExtraInfo")
                if local is not None:
                    for key, tag, parser in (
                        ("comments", "comment_user_list", _local_comments),
                        ("likes", "like_user_list", _local_likes),
                    ):
                        if key not in fields and (node := local.find(tag)) is not None:
                            try:
                                fields[key] = parser(node)
                            except (ValueError, TypeError, OverflowError):
                                data.gaps.append("incomplete_timeline")
                if "likes" in fields and isinstance(fields["likes"], list):
                    fields["likes"] = [
                        who
                        for who in fields["likes"]
                        if who in view.rooms
                        and not is_moment_author_excluded(
                            view.privacy, {"user_name": who}, view.meta
                        )
                    ]
                if "comments" in fields and isinstance(fields["comments"], list):
                    raw_c = fields["comments"]
                    by_id = {c.id: c for c in raw_c}
                    allowed_c = {}
                    for c in raw_c:
                        path_seen = set()
                        cur = c.id
                        while cur and cur not in allowed_c and cur not in path_seen:
                            path_seen.add(cur)
                            node = by_id.get(cur)
                            if (
                                not node
                                or node.author not in view.rooms
                                or is_moment_author_excluded(
                                    view.privacy, {"user_name": node.author}, view.meta
                                )
                            ):
                                break
                            cur = node.parent
                        include = not cur or allowed_c.get(cur, False)
                        allowed_c.update(dict.fromkeys(path_seen, include))
                    fields["comments"] = [c for c in raw_c if allowed_c.get(c.id, False)]
                post = Post(
                    id=ident,
                    author=author,
                    created=created,
                    text=_text(obj.findtext("contentDesc")),
                    **fields,
                    media=[
                        _attachment(node, i, note=False) for i, node in enumerate(obj.findall(".//mediaList/media"))
                    ],
                )
            except (ET.ParseError, expat.ExpatError, TypeError, ValueError, OverflowError, LookupError):
                data.gaps.append("incomplete_timeline")
                continue
            if post.id in data.posts:
                raise sqlite3.DatabaseError("Ambiguous post identity")
            data.posts[post.id] = post.model_copy(update={"revision": _version(post.model_dump())})

        return data_time


def snapshot(view: View, section: Section) -> Data:
    """Always resolve identity and privacy metadata, then read only the requested collection."""
    data = Data()
    try:
        _directory(data, view, groups=section == "groups")
    except (sqlite3.Error, ValueError, TypeError, LookupError, OSError):
        data = Data(gaps=["directory_unavailable"])
    try:
        if section == "timeline":
            data = data.model_copy(update={"observed": _moments(data, view)})
        elif section == "favorites":
            _favorites(data, view)
    except (sqlite3.Error, ValueError, TypeError, LookupError, ET.ParseError, expat.ExpatError, OSError, OverflowError):
        data.posts.clear()
        data.favorites.clear()
        data.gaps.append(section + "_unavailable")
    return Data.model_validate({**data.model_dump(), "gaps": sorted(set(data.gaps))})

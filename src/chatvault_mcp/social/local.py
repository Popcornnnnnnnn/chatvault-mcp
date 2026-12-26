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
from chatvault_mcp.privacy_scope import (
    filter_favorite,
    is_moment_author_excluded,
    is_moment_finder_excluded,
    is_session_excluded,
    is_target_excluded,
    resolve_meta_matches_by_name,
)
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


def _load_contact_name_lookup(view: View) -> dict[str, set[str]]:
    """Map normalized display/nick/remark/alias -> set of usernames from contact.db."""
    lookup: dict[str, set[str]] = {}
    contact_db = getattr(view.reader, "contact_db", None)
    if contact_db is None or not Path(contact_db).is_file():
        return lookup
    try:
        with closing(_open(Path(contact_db))) as cdb:
            cols = _fields(cdb, "contact", ("username", "remark", "nick_name", "alias"))
            if "username" not in cols:
                return lookup
            for row in cdb.execute(f"SELECT {','.join(cols)} FROM contact"):
                uname = _id(row["username"])
                if not uname:
                    continue
                for col in cols:
                    val = row[col]
                    if isinstance(val, str) and val.strip():
                        lookup.setdefault(val.strip().casefold(), set()).add(uname)
    except (sqlite3.Error, OSError):
        return lookup
    return lookup


def _favorites(data: Data, view: View) -> None:
    reader = FavoritesReader(view.reader.db_dir, reader=view.reader)
    if not reader.available():
        data.gaps.append("favorites_unavailable")
        return
    contact_name_lookup: dict[str, set[str]] | None = None

    def _source_allowed_in_rooms(src: str) -> bool:
        nonlocal contact_name_lookup
        cleaned_id = _id(src)
        if cleaned_id and cleaned_id in view.rooms:
            return True
        if is_target_excluded(view.privacy, src, view.meta):
            return False
        resolved_ids: set[str] = set()
        for entry in resolve_meta_matches_by_name(src, view.meta):
            uname = _id(entry.get("username"))
            if uname:
                resolved_ids.add(uname)
        if not resolved_ids:
            if contact_name_lookup is None:
                contact_name_lookup = _load_contact_name_lookup(view)
            resolved_ids.update(contact_name_lookup.get(src.strip().casefold(), ()))
        if not resolved_ids:
            return False
        if any(
            is_session_excluded(view.privacy, uid, view.meta)
            for uid in resolved_ids
        ):
            return False
        return all(uid in view.rooms for uid in resolved_ids)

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
            if any(not _source_allowed_in_rooms(src) for src in extra_sources):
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


def _local_comments(node: ET.Element) -> list[tuple[str, str, str, str, str | None, str, str]]:
    """Parse LocalExtraInfo/comment_user_list row-by-row, preserving ref_username and legacy idless rows.

    Returns tuples of ``(cid, author, nickname, text, parent_id, ref_username, create_time)``.
    """
    rows: list[tuple[str, str, str, str, str | None, str, str]] = []
    seen_cids: set[str] = set()
    for c in node.findall("user_comment"):
        if (c.findtext("b_deleted") or "0").strip() != "0":
            continue
        author = _id(c.findtext("username"))
        if not author:
            continue
        cid64 = (c.findtext("comment_64id") or "").strip()
        cid_raw = cid64 if cid64 and cid64 != "0" else (c.findtext("comment_id") or "").strip()
        cid = _id(cid_raw) if cid_raw and cid_raw != "0" else ""
        if cid:
            if cid in seen_cids:
                raise ValueError("Ambiguous comment ID")
            seen_cids.add(cid)
        ref64 = (c.findtext("ref_comment_64id") or "").strip()
        ref = ref64 if ref64 and ref64 != "0" else (c.findtext("ref_comment_id") or "").strip()
        parent = _id(ref) if ref and ref != "0" else None
        ref_user = (c.findtext("ref_username") or "").strip()
        nick = (c.findtext("nickname") or "").strip()
        ct = (c.findtext("create_time") or "").strip()
        rows.append((cid, author, nick, _text(c.findtext("content")), parent, ref_user, ct))
    return rows


def _likes(node: ET.Element) -> list[str]:
    authors = [_id(like.get("author")) for like in node.findall("like")]
    if not all(authors) or len(authors) != len(set(authors)):
        raise ValueError("Invalid like")
    return authors


def _local_likes(node: ET.Element) -> list[tuple[str, str]]:
    authors: list[tuple[str, str]] = []
    seen: set[str] = set()
    for like in node.findall("user_comment"):
        if (like.findtext("b_deleted") or "0").strip() != "0":
            continue
        author = _id(like.findtext("username"))
        if not author:
            continue
        if author not in seen:
            seen.add(author)
            authors.append((author, (like.findtext("nickname") or "").strip()))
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
                raw_local_comments = None
                raw_local_likes = None
                if local is not None:
                    if "comments" not in fields and (node := local.find("comment_user_list")) is not None:
                        try:
                            raw_local_comments = _local_comments(node)
                        except (ValueError, TypeError, OverflowError):
                            data.gaps.append("incomplete_timeline")
                    if "likes" not in fields and (node := local.find("like_user_list")) is not None:
                        try:
                            raw_local_likes = _local_likes(node)
                        except (ValueError, TypeError, OverflowError):
                            data.gaps.append("incomplete_timeline")

                if raw_local_likes is not None:
                    fields["likes"] = [
                        who
                        for who, nick in raw_local_likes
                        if who in view.rooms
                        and not is_moment_author_excluded(
                            view.privacy, {"user_name": who, "nickname": nick}, view.meta
                        )
                    ]
                elif "likes" in fields and isinstance(fields["likes"], list):
                    fields["likes"] = [
                        who
                        for who in fields["likes"]
                        if who in view.rooms
                        and not is_moment_author_excluded(
                            view.privacy, {"user_name": who}, view.meta
                        )
                    ]

                if raw_local_comments is not None:
                    def _ref_user_blocked(ref_user: str) -> bool:
                        if not ref_user:
                            return False
                        if is_target_excluded(view.privacy, ref_user, view.meta, is_group=False):
                            return True
                        if is_session_excluded(view.privacy, ref_user, view.meta, is_group=False):
                            return True
                        ref_id = _id(ref_user)
                        return bool(ref_id and ref_id not in view.rooms)

                    by_cid = {row[0]: row for row in raw_local_comments if row[0]}
                    allowed_by_cid: dict[str, bool] = {}

                    def _cid_visible(cid_val: str) -> bool:
                        if cid_val in allowed_by_cid:
                            return allowed_by_cid[cid_val]
                        path_seen: set[str] = set()
                        cur: str | None = cid_val
                        while cur and cur not in allowed_by_cid and cur not in path_seen:
                            path_seen.add(cur)
                            node_row = by_cid.get(cur)
                            if (
                                node_row is None
                                or node_row[1] not in view.rooms
                                or is_moment_author_excluded(
                                    view.privacy,
                                    {"user_name": node_row[1], "nickname": node_row[2]},
                                    view.meta,
                                )
                                or _ref_user_blocked(node_row[5])
                            ):
                                break
                            cur = node_row[4]
                        ok = not cur or allowed_by_cid.get(cur, False)
                        allowed_by_cid.update(dict.fromkeys(path_seen, ok))
                        return ok

                    vis_comments: list[Comment] = []
                    anon_seq = 0
                    for cid, c_author, c_nick, c_text, c_parent, c_ref_user, c_ct in raw_local_comments:
                        if cid:
                            if not _cid_visible(cid):
                                continue
                            vis_comments.append(
                                Comment(id=cid, author=c_author, text=c_text, parent=c_parent)
                            )
                        else:
                            if (
                                c_author not in view.rooms
                                or is_moment_author_excluded(
                                    view.privacy,
                                    {"user_name": c_author, "nickname": c_nick},
                                    view.meta,
                                )
                                or _ref_user_blocked(c_ref_user)
                                or (c_parent is not None and not _cid_visible(c_parent))
                            ):
                                continue
                            anon_seq += 1
                            synth_id = f"anon-{digest(c_author, c_text, c_ct, anon_seq)[:12]}"
                            vis_comments.append(
                                Comment(id=synth_id, author=c_author, text=c_text, parent=c_parent)
                            )
                    fields["comments"] = vis_comments
                elif "comments" in fields and isinstance(fields["comments"], list):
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

                cobj = obj.find("ContentObject")
                finder_excluded = False
                finder_media_nodes: set[ET.Element] = set()
                if cobj is not None:
                    ff = cobj.find("finderFeed")
                    fl = cobj.find("finderLive")
                    finder_info = None
                    if ff is not None:
                        finder_info = {
                            "username": (ff.findtext("username") or "").strip(),
                            "nickname": (ff.findtext("nickname") or "").strip(),
                        }
                        finder_media_nodes = set(ff.findall(".//mediaList/media"))
                    elif fl is not None:
                        finder_info = {
                            "username": (fl.findtext("finderUsername") or "").strip(),
                            "nickname": (fl.findtext("nickname") or "").strip(),
                        }
                    if finder_info is not None and is_moment_finder_excluded(
                        view.privacy, finder_info, view.meta
                    ):
                        finder_excluded = True

                ctype_str = (cobj.findtext("type") or "").strip() if cobj is not None else ""
                media_nodes = [
                    node
                    for node in obj.findall(".//mediaList/media")
                    if not (
                        finder_excluded
                        and (node in finder_media_nodes or ctype_str in ("28", "34"))
                    )
                ]
                post = Post(
                    id=ident,
                    author=author,
                    created=created,
                    text=_text(obj.findtext("contentDesc")),
                    **fields,
                    media=[_attachment(node, i, note=False) for i, node in enumerate(media_nodes)],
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

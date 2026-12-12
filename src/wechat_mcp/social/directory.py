# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Privacy-filtered directory projections shared by the picker, CLI and stdio tools."""

from __future__ import annotations

import base64
import hashlib
import time
import unicodedata
from typing import Literal

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.privacy import redact_sensitive
from wechat_mcp.social.records import Category, Contact
from wechat_mcp.social.scope import Access, Visible, require

FieldName = Literal[
    "alias", "remark", "region", "gender", "labels", "phone", "email", "permissions", "starred", "blocked"
]
KINDS = ("person", "group", "official", "service", "unknown")


def normalize(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def matches(query: str, *fields: str) -> bool:
    require(len(query) <= 256, "invalid_query")
    term = normalize(query)
    return not term or any(term in normalize(field) for field in fields)


def page(rows: list, offset: int, limit: int) -> dict:
    require(type(offset) is int and type(limit) is int and offset >= 0 and 1 <= limit <= 100, "invalid_page")
    items = rows[offset : offset + limit]
    return {
        "items": items,
        "count_scope": "visible",
        "count": len(items),
        "total": len(rows),
        "offset": offset,
        "has_more": offset + len(items) < len(rows),
    }


def summary(person: Contact) -> dict:
    return {
        "id": person.id,
        "kind": person.kind,
        "display": person.display,
        "revision": person.revision,
        **({"friend": person.friend} if person.friend is not None else {}),
    }


def label_rows(view: Visible) -> list[dict]:
    labels = []
    for key in view.data.tags:
        try:
            tag = view.tag(key)
        except ConnectionProblem:
            continue
        members = [m for m in tag.members if m in view.allowed and m in view.data.contacts]
        labels.append({"id": tag.id, "revision": tag.revision, "name": tag.name, "count": len(set(members))})
    return sorted(labels, key=lambda r: (normalize(r["name"]), r["id"]))


class Directory:
    def __init__(self, access: Access):
        self.access = access

    def search(
        self,
        login: Login,
        query: str = "",
        kind: Category | None = None,
        tag_id: str | None = None,
        friends_only: bool = False,
        offset: int = 0,
        limit: int = 25,
    ) -> dict:
        with self.access.read(login) as view:
            tag = view.tag(tag_id) if tag_id is not None else None
            found = []
            sections = {k: 0 for k in KINDS}
            for contact in view.data.contacts.values():
                if contact.id not in view.allowed or (tag and contact.id not in tag.members):
                    continue
                if friends_only and contact.friend is not True:
                    continue
                if not matches(query, contact.id, contact.remark, contact.alias, contact.name, contact.pinyin):
                    continue
                sections[contact.kind] += 1
                if kind is None or kind == contact.kind:
                    found.append(summary(contact))
            found.sort(key=lambda row: (KINDS.index(row["kind"]), normalize(row["display"]), row["id"]))
            return {
                **page(found, offset, limit),
                "sections": sections,
                "unsupported": [k for k in KINDS[:-1] if k not in view.data.supported],
                "gaps": [g for g in view.data.gaps if g in ("directory_unavailable", "ambiguous_contacts")],
            }

    def profile(self, login: Login, contact_id: str, fields: list[FieldName] | None = None) -> dict:
        with self.access.read(login) as view:
            contact = view.contact(contact_id)
            row = summary(contact)
            for field in fields or []:
                if field == "labels":
                    row["labels"] = [t for t in label_rows(view) if contact_id in view.data.tags[t["id"]].members]
                elif field == "permissions":
                    permissions = {
                        k: getattr(contact, k)
                        for k in ("chat_only", "hide_my_moments", "hide_their_moments")
                        if getattr(contact, k) is not None
                    }
                    if permissions:
                        row["permissions"] = permissions
                elif field in ("alias", "remark", "region", "gender", "phone", "email", "starred", "blocked"):
                    value = getattr(contact, field)
                    if value is not None and value != "":
                        row[field] = value
                else:
                    raise ConnectionProblem("invalid_profile_field")
            return row

    def tags(self, login: Login, tag_id: str | None = None, offset: int = 0, limit: int = 25) -> dict:
        with self.access.read(login) as view:
            if tag_id is None:
                return page(label_rows(view), offset, limit)
            tag = view.tag(tag_id)
            contacts = [
                summary(view.contact(who))
                for who in sorted(set(tag.members))
                if who in view.allowed and who in view.data.contacts
            ]
            return {**page(contacts, offset, limit), "id": tag.id, "name": tag.name, "revision": tag.revision}

    def group(self, login: Login, group_id: str, query: str = "", offset: int = 0, limit: int = 50) -> dict:
        with self.access.read(login, section="groups") as view:
            group = view.group(group_id, active=False)
            if group.left:
                return {"id": group.id, "revision": group.revision, "left": True, **page([], offset, limit)}
            people = []
            visible = view.visible_members(group)
            for person in group.members:
                if person.id not in visible:
                    continue
                contact = view.data.contacts.get(person.id)
                alias, name, pinyin = person.alias, person.id, person.pinyin
                fields = [alias, name, pinyin]
                if contact:
                    name = contact.display
                    fields.extend((name, contact.name, contact.alias, contact.pinyin))
                if matches(query, *fields):
                    people.append({"id": person.id, "display": name, "alias": alias, "role": person.role})
            people.sort(key=lambda r: r["id"])
            preferences = {
                key: value
                for key in ("muted", "show_names", "nickname", "save_to_contacts")
                if (value := getattr(group, key)) is not None
            }
            return {
                **page(people, offset, limit),
                "id": group_id,
                "revision": group.revision,
                "name": group.name,
                "owner": group.owner if group.owner in visible else None,
                "roster_resolved": group.complete,
                "approval": group.approval,
                "preferences": preferences,
                "announcement": group.announcement,
                "rich": group.rich,
                "left": False,
                "pinned": [sid for sid in group.pins if self._can_view(view, group_id, sid)],
                "invited": [who for who in group.invited if who in view.allowed],
            }

    @staticmethod
    def _can_view(view: Visible, session: str, sid: str) -> bool:
        try:
            view.scope.view.exact(session, sid)
            return True
        except ConnectionProblem:
            return False

    def shared(self, login: Login, contact_id: str, offset: int = 0, limit: int = 50) -> dict:
        with self.access.read(login, section="groups") as view:
            person = view.contact(contact_id)
            require(
                person.kind == "person" and view.actor in view.allowed and contact_id != view.actor, "person_required"
            )
            rows = []
            for group in view.data.groups.values():
                members = view.visible_members(group)
                if (
                    group.id in view.allowed
                    and not group.left
                    and group.complete
                    and {view.actor, contact_id} <= members
                ):
                    rows.append({"id": group.id, "name": group.name, "revision": group.revision})
            return page(sorted(rows, key=lambda r: r["id"]), offset, limit)

    def requests(self, login: Login, offset: int = 0, limit: int = 25) -> dict:
        with self.access.read(login) as view:
            view.check_actor()
            rows = [
                {
                    "id": r.id,
                    "revision": r.revision,
                    "subject": r.subject,
                    "expires": r.expires,
                    "greeting": redact_sensitive(r.greeting),
                    "expired": r.expires <= time.time(),
                }
                for r in view.data.requests.values()
                if r.subject in view.allowed and not r.accepted
            ]
            return page(sorted(rows, key=lambda r: r["id"]), offset, limit)

    def group_code(self, login: Login, group_id: str) -> dict:
        from wechat_mcp.social.demo import TEAM, sample_code

        with self.access.read(login, media=True) as view:
            actor = view.check_actor()
            group = view.group(group_id)
            require(group.id == TEAM and group.complete and actor in view.visible_members(group), "code_unavailable")
            raw = sample_code()
            require(group.qr_expires and time.time() < group.qr_expires, "code_expired")
            return {
                "group_id": group.id,
                "expires": group.qr_expires,
                "joinable": False,
                "format": "png",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "base64": base64.b64encode(raw).decode("ascii"),
            }

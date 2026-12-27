# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Consistent, privacy-filtered access to the selected snapshot and login."""

from __future__ import annotations

import heapq
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from chatvault_mcp.companion.manager import ConnectionManager, Route
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.db.favorites import FavoritesReader
from chatvault_mcp.db.media import MediaManager
from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.media_jobs.model import Login
from chatvault_mcp.messaging.model import Target, digest
from chatvault_mcp.privacy import PrivacyPolicy, redact_sensitive
from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_favorite, is_session_excluded
from chatvault_mcp.reply.receipts import server_id

if TYPE_CHECKING:
    from chatvault_mcp.mcp.connection import Snapshot


def describe(message: dict) -> dict:
    summary = format_message_for_agent(
        message["content"],
        message["type"],
        message["sub_type"],
        sender_wxid=message["sender_wxid"],
        shard=message.get("shard"),
        max_chars=max(1200, len(message["content"]) + 1),
    )
    return {
        "source_id": server_id(message["server_id"]),
        "time": message["create_time"],
        "sender": redact_sensitive(message["sender"]),
        "kind": summary["kind"],
        "text": redact_sensitive(summary["text"]),
    }


def _revision(reader: HistoryReader) -> str:
    # Include WALs, contact labels and media indexes. Never hash a transient SHM file.
    parts = [tuple(str(n) for n in key) for key in reader.message_revision()]
    for name in ("contact", "session", "hardlink", "favorite", "message"):
        folder = Path(reader.db_dir) / name
        if not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            if path.name.endswith((".db", ".db-wal", ".db-journal")):
                info = path.lstat()
                parts.append((str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return digest(parts)


def _identity(path: Path) -> tuple:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def _scope(reader: HistoryReader, privacy: PrivacyPolicy, identities: list[tuple]) -> str:
    db = Path(reader.db_dir)
    privacy_sources = []
    if not privacy.is_empty:
        for folder in ("contact", "session"):
            privacy_sources.extend(
                (path.name, _identity(path))
                for path in sorted((db / folder).glob("*.db*"))
                if not path.name.endswith("-shm")
            )
    return digest(
        _identity(db)[:2],
        _identity(db / "binding.json"),
        asdict(privacy),
        privacy_sources,
        identities,
    )


class View:
    def __init__(self, reader: HistoryReader, privacy: PrivacyPolicy, base: Path | None, routes: dict[str, Route]):
        self.reader = reader
        self.media = MediaManager(reader, wechat_base_dir=base)
        self.privacy = privacy
        self.meta = SessionMetaIndex.build(reader, policy=privacy)
        self.rooms = {session for session in routes if not is_session_excluded(privacy, session, self.meta)}
        self.scope = _scope(
            reader, privacy, sorted((s, r.stream, sorted(r.instance.grants)) for s, r in routes.items())
        )
        self.revision = _revision(reader)
        self._inputs: dict[Path, tuple] = {}

    def watch(self, path: Path) -> None:
        self._inputs.setdefault(path, _identity(path))

    def validate(self) -> None:
        """Recheck metadata only, without a database query, pipe call or snapshot lock."""
        if self.revision != _revision(self.reader):
            raise ConnectionProblem("snapshot_changed")
        for path, signature in self._inputs.items():
            if _identity(path) != signature:
                raise ConnectionProblem("policy_changed" if path.name == "policy.json" else "source_changed")

    def clean(self, session: str, msg: dict) -> dict | None:
        if session not in self.rooms:
            return None
        return self.privacy.filter_message(
            {**msg, "session": session}, session_meta_map=self.meta.meta_map, _name_index=self.meta.name_index
        )

    def exact(self, session: str, sid: str) -> dict:
        raw = self.reader.get_message_by_server_id(session, sid)
        message = self.clean(session, raw) if raw else None
        if not message or server_id(message["server_id"]) != sid:
            raise ConnectionProblem("source_unavailable")
        return message

    def page(
        self,
        session: str,
        cursor: tuple | None,
        size: int = 128,
        *,
        message_type: int | None = None,
    ) -> tuple[list[dict], tuple | None]:
        if session not in self.rooms:
            raise ConnectionProblem("permission_denied")
        rows, position = self.reader.export_page(session, cursor, size, message_type=message_type)
        return [msg for row in rows if (msg := self.clean(session, row)) is not None], position

    def count(self, session: str) -> int:
        def visible(actor: str, display: str) -> bool:
            return self.clean(session, {"sender_wxid": actor, "sender": display}) is not None

        return self.reader.count_messages(session, include_sender=visible if not self.privacy.is_empty else None)

    def hits(self, query: str) -> Iterator[dict]:
        for session in sorted(self.rooms):
            cursor = None
            while True:
                messages, cursor = self.page(session, cursor, 500)
                for message in messages:
                    view = describe(message)
                    ref = self.media.parse_media_reference(message)
                    attachment = ref["media_type"] == "file"
                    text = redact_sensitive(ref["title"]) if attachment else view["text"]
                    snippet = _match(text, query)
                    if snippet:
                        yield {
                            "source": "file" if attachment else "chat",
                            "session": session,
                            "time": view["time"],
                            "source_id": view["source_id"],
                            "snippet": snippet,
                            "local_id": str(message["local_id"]),
                            "shard": message["shard"],
                        }
                if cursor is None:
                    break

        for fav in FavoritesReader(self.reader.db_dir, reader=self.reader).iter_all():
            # A group favorite must be bound to the group, never the contact who shared it.
            session = fav["chat"] or fav["from_user"]
            if session not in self.rooms or fav["parse_error"]:
                continue
            item = filter_favorite(self.privacy, fav, self.meta)
            if item and (snippet := _match(redact_sensitive(item["text"]), query)):
                yield {
                    "source": "favorite",
                    "session": session,
                    "time": item["update_time"],
                    "favorite_id": server_id(item["server_id"]),
                    "local_id": str(item["local_id"]),
                    "source_id": server_id(item["msg_id"]),
                    "snippet": snippet,
                }


def _match(value: str, query: str) -> str:
    start = value.casefold().find(query)
    return value[max(0, start - 100) : start + len(query) + 150] if start >= 0 else ""


class Sources:
    def __init__(self, manager: ConnectionManager, snapshot: Snapshot):
        if snapshot.profile is not manager.profile:
            raise ConnectionProblem("profile_mismatch")
        self.manager = manager
        self.snapshot = snapshot
        self.profile = manager.profile

    def _routes(self, target: Target | Login) -> dict[str, Route]:
        if isinstance(target, Login):
            return self.manager.media_routes(target.instance, target.generation)
        route = self.manager.resolve(target.session, "media", instance=target.instance, generation=target.generation)
        return {target.session: route}

    @contextmanager
    def open(self, target: Target | Login) -> Iterator[View]:
        session = target.session if isinstance(target, Target) else None
        routes = self._routes(target)
        with self.snapshot.media_reader(session) as (reader, privacy, base):
            view = View(reader, privacy, base, routes)
            if session is not None and session not in view.rooms:
                raise ConnectionProblem("permission_denied")
            view.watch(self.profile.root / "instances.json")
            view.watch(self.profile.root / "policy.json")
            view.watch(Path(reader.db_dir) / "binding.json")
            yield view
            view.validate()
        # Handles are process-bound. Only the persistent stream and grants go into the durable scope.
        if {s: r.handle for s, r in routes.items()} != {s: r.handle for s, r in self._routes(target).items()}:
            raise ConnectionProblem("scope_changed")

    @contextmanager
    def progress(self, target: Target, scope: str) -> Iterator[None]:
        """Only authorize opaque progress and cancellation during a temporary transport outage."""

        def identity():
            return self.manager.progress_identity(target.session, target.instance, target.generation)

        before = identity()
        with self.snapshot.media_reader(target.session) as (reader, privacy, _):
            if _scope(reader, privacy, [before]) != scope:
                raise ConnectionProblem("scope_changed")
            yield
            if _scope(reader, privacy, [before]) != scope or before != identity():
                raise ConnectionProblem("scope_changed")

    def search(self, login: Login, query: str, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        needle = query.strip().casefold()
        if not 1 <= len(needle) <= 256 or not 1 <= limit <= 100 or not 0 <= offset <= 10000:
            raise ConnectionProblem("invalid_search")
        with self.open(login) as view:
            results = heapq.nlargest(offset + limit + 1, view.hits(needle), key=lambda item: item["time"])
            page = results[offset : offset + limit]
            return {"results": page, "count": len(page), "has_more": len(results) > offset + limit, "offset": offset}

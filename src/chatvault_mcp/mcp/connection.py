# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Narrow FastMCP surface for one explicitly bound, read-only connection profile."""

from __future__ import annotations

import asyncio
import math
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal

from mcp.server.fastmcp import FastMCP

from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import ConnectionProblem, Profile, checked_directory, read_json
from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.mcp.errors import safe_error
from chatvault_mcp.mcp.metadata import CONNECTION_SERVER_INSTRUCTIONS, tool_annotation_for
from chatvault_mcp.mcp.protocol import ChatVaultMCP, parse_snapshot_cursor
from chatvault_mcp.mcp.push import install_event_push
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.mcp.spotlighting import (
    apply_spotlighting,
    resolve_spotlighting_enabled,
    resolve_spotlighting_mode,
)
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import PolicyProvider, SessionMetaIndex, is_session_excluded, is_target_excluded
from chatvault_mcp.reply.receipts import account_scope
from chatvault_mcp.reply.receipts import server_id as parse_server_id


def _error(problem: ConnectionProblem) -> dict[str, Any]:
    return safe_error(problem.code, error_type="ConnectionUnavailable", code=problem.code)


class Snapshot:
    """Only bind an explicitly labelled local snapshot. No config or account autodiscovery."""

    def __init__(self, profile: Profile):
        self.profile = profile
        self._lock = threading.RLock()
        self.reader: HistoryReader | None = None
        self._server: FastMCP | None = None
        self._identity: tuple[int, int] | None = None
        self._privacy = PolicyProvider()
        self._media_base: Path | None = None

    def _open(self, root: Path, synthetic: bool) -> FastMCP:
        db = checked_directory(root / "decrypted")
        info = db.stat()
        identity = info.st_dev, info.st_ino
        if self._server is not None:
            if self._identity != identity:
                raise ConnectionProblem("snapshot_changed")
            return self._server

        if synthetic:
            from chatvault_mcp.demo import _build_demo_config

            cfg = _build_demo_config(root)
            actor = read_json(root / ".demo-ready.json").get("wxid")
            if isinstance(actor, str) and account_scope(actor) == self.profile.account:
                cfg.wxid = actor
        else:
            cfg = Config(
                db_dir=db,
                decrypted_dir=db,
                wechat_base_dir=root / "media",
                decoded_image_dir=root / "decoded_images",
                runtime_dir=root / "runtime",
                keys_file=root / "unused",
                wxid="",
            )
        reader = HistoryReader(db)
        try:
            privacy = PolicyProvider(cfg)
            server = create_mcp_server(
                cfg,
                reader=reader,
                core_only=True,
                toolsets="core",
                read_only=False,
                demo_mode=synthetic,
            )
        except BaseException:
            reader.close()
            raise
        self.reader, self._privacy, self._server = reader, privacy, server
        self._identity = identity
        self._media_base = cfg.wechat_base_dir
        return self._server

    @contextmanager
    def media_reader(self, session: str | None) -> Iterator[tuple[HistoryReader, PrivacyPolicy, Path | None]]:
        with self.scoped_reader(session, media=True) as result:
            yield result

    @contextmanager
    def scoped_reader(
        self, session: str | None, *, media: bool
    ) -> Iterator[tuple[HistoryReader, PrivacyPolicy, Path | None]]:
        """Hold the snapshot lock for one bounded local read. The caller filters each row."""
        with self._lock:
            policy = self.profile.policy()
            policy.check("read", session)
            if media:
                policy.check("media", session)
            root = self.profile.snapshot()
            self._open(root, policy.source == "synthetic")
            reader, privacy = self.reader, self._privacy.get()
            if reader is None or not reader.shards.inventory_complete():
                raise ConnectionProblem("incomplete_snapshot")
            yield reader, privacy, self._media_base if media else None
            if policy != self.profile.policy() or privacy != self._privacy.get() or root != self.profile.snapshot():
                raise ConnectionProblem("policy_changed")
            db = (root / "decrypted").stat()
            if self._identity != (db.st_dev, db.st_ino) or not reader.shards.inventory_complete():
                raise ConnectionProblem("snapshot_changed")

    def _resolve(self, conversations: list[str], query: str, limit: int) -> dict[str, Any]:
        assert self.reader is not None
        policy = self._privacy.get()
        allowed = frozenset(conversations)
        if not policy.is_empty:
            index = SessionMetaIndex.build(self.reader, include_chats=True, policy=policy)
            allowed = frozenset(name for name in allowed if not is_session_excluded(policy, name, index))
        result = self.reader.resolve_session(query, limit, allowed_sessions=allowed)
        result.pop("query", None)
        result["candidates"] = [
            {field: record[field] for field in ("username", "display_name", "match_type", "is_group")}
            for record in result["candidates"]
        ]
        return apply_spotlighting(
            {"schema": "wechat.core.v1", **result},
            enabled=resolve_spotlighting_enabled(),
            mode=resolve_spotlighting_mode(),
        )

    def _sessions(
        self, conversations: list[str], *, limit: int = 50, offset: int = 0, unread_only: bool = False
    ) -> dict[str, Any]:
        assert self.reader is not None
        policy = self._privacy.get()
        allowed = frozenset(conversations)
        index = None
        if not policy.is_empty:
            index = SessionMetaIndex.build(self.reader, include_chats=True, policy=policy)
            allowed = frozenset(name for name in allowed if not is_session_excluded(policy, name, index))
        # A profile admits at most 128 conversations. Filter the complete allowed set
        # before computing the total or exposing a continuation.
        rows = self.reader.list_chats(limit=128, allowed_sessions=allowed, unread_only=unread_only)
        if index is not None:
            rows = [
                clean
                for row in rows
                if (
                    clean := policy.sanitize_session(row, session_meta_map=index.meta_map, _name_index=index.name_index)
                )
                is not None
            ]
        page = rows[offset : offset + limit]
        return apply_spotlighting(
            {
                "schema": "wechat.core.v1",
                "sessions": page,
                "total": len(rows),
                "count": len(page),
                "offset": offset,
                "has_more": offset + len(page) < len(rows),
            },
            enabled=resolve_spotlighting_enabled(),
            mode=resolve_spotlighting_mode(),
        )

    def _count(self, args: dict[str, Any]) -> dict[str, Any]:
        """Filter per-shard sender counts without decoding or paging history."""
        assert self.reader is not None
        session = args["session"]
        sender = args.get("sender")
        policy = self._privacy.get()
        result = {"schema": "wechat.core.v1", "session": session, "count": 0}
        index = None
        if not policy.is_empty:
            index = SessionMetaIndex.build(self.reader, include_chats=True, policy=policy)
            if is_session_excluded(policy, session, index) or (
                sender and is_target_excluded(policy, sender, index, is_group=False)
            ):
                return result

        def include_sender(actor: str, display: str) -> bool:
            # With no keyword, quote redaction can change text but only
            # session and author visibility can remove an entire row.
            assert index is not None
            return (
                policy.filter_message(
                    {"sender_wxid": actor, "sender": display},
                    session_meta_map=index.meta_map,
                    _name_index=index.name_index,
                )
                is not None
            )

        count = self.reader.count_messages(
            session,
            sender=sender,
            type_=args.get("type_"),
            since_time=args.get("since") or None,
            until_time=args.get("until"),
            include_sender=include_sender if index else None,
        )
        return {**result, "count": count}

    def call(self, name: str, session: str | None, **args: Any) -> dict[str, Any]:
        try:
            with self._lock:
                policy = self.profile.policy()
                policy.check("read", session)
                if not 1 <= args.get("limit", 1) <= 1000 or not all(
                    0 <= args.get(key, 0) <= 100 for key in ("before", "after")
                ):
                    return safe_error("Requested page exceeds profile bounds", error_type="ValidationError")
                if name == "sessions":
                    if args.get("offset", 0) < 0:
                        return safe_error("Invalid offset", error_type="ValidationError")
                elif name == "resolve_session":
                    if args.get("limit", 10) > 100:
                        return safe_error("Too many session candidates", error_type="ValidationError")
                elif not session:
                    raise ConnectionProblem("permission_denied")
                elif name == "media_status":
                    policy.check("media", session)
                    args["group"] = session
                elif name in ("messages", "context", "search", "message_count"):
                    args["session"] = session
                    if name in ("messages", "search") and args.get("cursor"):
                        try:
                            parse_snapshot_cursor(args["cursor"])
                        except ValueError as exc:
                            return safe_error(exc, error_type="InvalidCursor", code="invalid_cursor")
                    if name in ("messages", "context"):
                        args.setdefault("include_recalls", False)
                    if name == "context" and args.get("server_id") is not None:
                        sid = parse_server_id(args["server_id"])
                        if not sid:
                            raise ConnectionProblem("invalid_server_id")
                        args["server_id"] = int(sid)
                elif name == "group_members" and policy.source == "synthetic":
                    args["group"] = session
                else:
                    raise ConnectionProblem("unsupported_capability")
                root = self.profile.snapshot()
                core = self._open(root, policy.source == "synthetic")
                if name in ("messages", "message_count", "context", "search", "media_status"):
                    if not self.reader or not self.reader.shards.inventory_complete():
                        raise ConnectionProblem("incomplete_snapshot")
                if name == "resolve_session":
                    result = self._resolve(policy.conversations, args["query"], args.get("limit", 10))
                elif name == "sessions":
                    result = self._sessions(policy.conversations, **args)
                elif name == "message_count":
                    result = self._count(args)
                else:
                    result = core.call_tool_sync("wechat_core_" + name, args)
                # Do not release a result obtained while the owner revoked the scope.
                if self.profile.policy() != policy or self.profile.snapshot() != root:
                    raise ConnectionProblem("policy_changed")
                current = (root / "decrypted").stat()
                if self._identity != (current.st_dev, current.st_ino):
                    raise ConnectionProblem("snapshot_changed")
                if result.get("error_type"):
                    return safe_error("Snapshot read failed", error_type="SnapshotUnavailable")
                for message in result.get("messages", result.get("results", [])):
                    message["server_id_str"] = parse_server_id(message.get("server_id"))
                return {**result, "source": "local_snapshot", "live": False}
        except ConnectionProblem as problem:
            return _error(problem)
        except Exception:
            return safe_error("Snapshot is unavailable", error_type="SnapshotUnavailable")

    def close(self) -> None:
        with self._lock:
            if self.reader is not None:
                self.reader.close()
                self.reader = self._server = None


def create_connection_server(manager: ConnectionManager, snapshot: Snapshot, *, message_tools: bool = False) -> FastMCP:
    """A separate tool registry prevents prompts, aliases and global reads escaping a grant."""
    server = ChatVaultMCP("wechat-connection", instructions=CONNECTION_SERVER_INSTRUCTIONS)

    @server.tool(annotations=tool_annotation_for("wechat_core_health"))
    async def wechat_core_health() -> dict:
        """Inspect negotiated capabilities, snapshot availability and per-instance diagnostics."""
        return await asyncio.to_thread(manager.status)

    @server.tool(annotations=tool_annotation_for("wechat_core_instances"))
    async def wechat_core_instances() -> dict:
        """Discover only explicitly registered instances for this account."""
        view = await asyncio.to_thread(manager.status)
        return {key: view[key] for key in ("schema", "state", "instances", "protocol")}

    @server.tool(annotations=tool_annotation_for("wechat_core_resolve_session"))
    async def wechat_core_resolve_session(query: str, limit: int = 10) -> dict:
        """Rank permitted contacts and chats. Use the stable identifier after resolving ambiguity."""
        return await asyncio.to_thread(snapshot.call, "resolve_session", None, query=query, limit=limit)

    @server.tool(annotations=tool_annotation_for("wechat_core_resolve_instance"))
    async def wechat_core_resolve_instance(
        session: str,
        capability: Literal["read", "events", "media"] = "read",
        instance: str | None = None,
        generation: int | None = None,
    ) -> dict:
        """Resolve one exact conversation. A fresh login or changed grant invalidates handles."""
        try:
            route = await asyncio.to_thread(
                manager.resolve, session, capability, instance=instance, generation=generation
            )
            return {
                "schema": "wechat.connection.route.v1",
                "status": "ok",
                "instance": route.instance.id,
                "generation": route.instance.generation,
                "capability": capability,
                "handle": route.handle,
            }
        except ConnectionProblem as problem:
            return _error(problem)

    if message_tools:

        @server.tool(annotations=tool_annotation_for("wechat_core_sessions"))
        async def wechat_core_sessions(limit: int = 50, offset: int = 0, unread_only: bool = False) -> dict:
            """List permitted snapshot conversations with unread counts and last previews."""
            return await asyncio.to_thread(
                snapshot.call, "sessions", None, limit=limit, offset=offset, unread_only=unread_only
            )

        @server.tool(annotations=tool_annotation_for("wechat_core_message_count"))
        async def wechat_core_message_count(
            session: str, since: int = 0, until: int | None = None, type_: int | None = None, sender: str | None = None
        ) -> dict:
            """Count visible local messages over an inclusive Unix-time interval."""
            return await asyncio.to_thread(
                snapshot.call, "message_count", session, since=since, until=until, type_=type_, sender=sender
            )

    @server.tool(annotations=tool_annotation_for("wechat_core_messages"))
    async def wechat_core_messages(
        session: str,
        limit: int = 50,
        cursor: str | None = None,
        latest: bool = False,
        compact: bool = True,
        since: int = 0,
        until: int | None = None,
        sender: str | None = None,
        type_: int | None = None,
        order: Literal["asc", "desc"] = "asc",
    ) -> dict:
        """Read one permitted snapshot conversation, even while the Companion is offline."""
        return await asyncio.to_thread(
            snapshot.call,
            "messages",
            session,
            limit=limit,
            cursor=cursor,
            latest=latest,
            compact=compact,
            since=since,
            until=until,
            sender=sender,
            type_=type_,
            order=order,
        )

    @server.tool(annotations=tool_annotation_for("wechat_core_context"))
    async def wechat_core_context(session: str, server_id: str | int, before: int = 10, after: int = 10) -> dict:
        """Read local context for an exact conversation and message identifier."""
        return await asyncio.to_thread(
            snapshot.call, "context", session, server_id=server_id, before=before, after=after
        )

    @server.tool(annotations=tool_annotation_for("wechat_core_search"))
    async def wechat_core_search(
        session: str,
        query: str,
        limit: int = 20,
        cursor: str | None = None,
        since: int = 0,
        until: int | None = None,
        sender: str | None = None,
        type_: int | None = None,
    ) -> dict:
        """Search only the selected conversation in the bound snapshot."""
        return await asyncio.to_thread(
            snapshot.call,
            "search",
            session,
            query=query,
            limit=limit,
            cursor=cursor,
            compact=True,
            since=since,
            until=until,
            sender=sender,
            type_=type_,
        )

    @server.tool(annotations=tool_annotation_for("wechat_core_media_status"))
    async def wechat_core_media_status(group: str, source_server_id: str) -> dict:
        """Check local availability with a separate media grant. Never download or export."""
        return await asyncio.to_thread(snapshot.call, "media_status", group, source_server_id=source_server_id)

    @server.tool(annotations=tool_annotation_for("wechat_core_events"))
    async def wechat_core_events(
        group: str,
        cursor: str | None = None,
        limit: int = 100,
        wait_seconds: float = 0,
        handle: str | None = None,
    ) -> dict:
        """Read scoped change hints. Keep next_cursor after processing. A gap needs explicit recovery."""
        if not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 30:
            return safe_error("wait_seconds must be between 0 and 30", error_type="ValidationError")
        clock = asyncio.get_running_loop().time
        end = clock() + wait_seconds
        try:
            while True:
                result = await asyncio.to_thread(manager.events, group, cursor, limit, handle=handle)
                remaining = end - clock()
                if result["gap"] or result["events"] or remaining <= 0:
                    return result
                await asyncio.sleep(min(0.5, remaining))
        except ConnectionProblem as problem:
            return _error(problem)

    install_event_push(server, journal=manager, scoped=True, interval=0.5)
    return server

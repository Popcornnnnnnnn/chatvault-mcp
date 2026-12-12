# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Narrow FastMCP surface for one explicitly bound, read-only connection profile."""

from __future__ import annotations

import asyncio
import math
import threading
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.companion.profile import ConnectionProblem, Profile, checked_directory
from wechat_mcp.config import Config
from wechat_mcp.db.reader import HistoryReader
from wechat_mcp.mcp.errors import safe_error
from wechat_mcp.mcp.push import install_event_push
from wechat_mcp.mcp.server import create_mcp_server
from wechat_mcp.privacy_scope import PolicyProvider, SessionMetaIndex, is_session_excluded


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

    def _open(self, root: Path, synthetic: bool) -> FastMCP:
        db = checked_directory(root / "decrypted")
        info = db.stat()
        identity = info.st_dev, info.st_ino
        if self._server is not None:
            if self._identity != identity:
                raise ConnectionProblem("snapshot_changed")
            return self._server

        if synthetic:
            from wechat_mcp.demo import _build_demo_config

            cfg = _build_demo_config(root)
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
            server = create_mcp_server(cfg, reader=reader, core_only=True, demo_mode=synthetic)
        except BaseException:
            reader.close()
            raise
        self.reader, self._privacy, self._server = reader, privacy, server
        self._identity = identity
        return self._server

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
        return {"schema": "wechat.core.v1", **result}

    def call(self, name: str, session: str | None, **args: Any) -> dict[str, Any]:
        try:
            with self._lock:
                policy = self.profile.policy()
                policy.check("read", session)
                if not 1 <= args.get("limit", 1) <= 1000 or not all(
                    0 <= args.get(key, 0) <= 100 for key in ("before", "after")
                ):
                    return safe_error("Requested page exceeds profile bounds", error_type="ValidationError")
                if name == "resolve_session":
                    if args.get("limit", 10) > 100:
                        return safe_error("Too many session candidates", error_type="ValidationError")
                elif not session:
                    raise ConnectionProblem("permission_denied")
                elif name == "media_status":
                    policy.check("media", session)
                    args["group"] = session
                elif name in ("messages", "context", "search"):
                    args["session"] = session
                else:
                    raise ConnectionProblem("unsupported_capability")
                root = self.profile.snapshot()
                core = self._open(root, policy.source == "synthetic")
                if name == "resolve_session":
                    result = self._resolve(policy.conversations, args["query"], args.get("limit", 10))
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


def create_connection_server(manager: ConnectionManager, snapshot: Snapshot) -> FastMCP:
    """A separate tool registry prevents prompts, aliases and global reads escaping a grant."""
    server = FastMCP("wechat-connection")

    @server.tool()
    async def wechat_core_health() -> dict:
        """Inspect negotiated capabilities, snapshot availability and per-instance diagnostics."""
        return await asyncio.to_thread(manager.status)

    @server.tool()
    async def wechat_core_instances() -> dict:
        """Discover only explicitly registered instances for this account."""
        view = await asyncio.to_thread(manager.status)
        return {key: view[key] for key in ("schema", "state", "instances", "protocol")}

    @server.tool()
    async def wechat_core_resolve_session(query: str, limit: int = 10) -> dict:
        """Rank permitted contacts and chats. Use the stable identifier after resolving ambiguity."""
        return await asyncio.to_thread(snapshot.call, "resolve_session", None, query=query, limit=limit)

    @server.tool()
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

    @server.tool()
    async def wechat_core_messages(
        session: str,
        limit: int = 50,
        cursor: str | None = None,
        latest: bool = False,
        compact: bool = True,
    ) -> dict:
        """Read one permitted snapshot conversation, even while the Companion is offline."""
        return await asyncio.to_thread(
            snapshot.call, "messages", session, limit=limit, cursor=cursor, latest=latest, compact=compact
        )

    @server.tool()
    async def wechat_core_context(session: str, server_id: int, before: int = 10, after: int = 10) -> dict:
        """Read local context for an exact conversation and message identifier."""
        return await asyncio.to_thread(
            snapshot.call, "context", session, server_id=server_id, before=before, after=after
        )

    @server.tool()
    async def wechat_core_search(session: str, query: str, limit: int = 20, cursor: str | None = None) -> dict:
        """Search only the selected conversation in the bound snapshot."""
        return await asyncio.to_thread(
            snapshot.call, "search", session, query=query, limit=limit, cursor=cursor, compact=True
        )

    @server.tool()
    async def wechat_core_media_status(group: str, source_server_id: str) -> dict:
        """Check local availability with a separate media grant. Never download or export."""
        return await asyncio.to_thread(snapshot.call, "media_status", group, source_server_id=source_server_id)

    @server.tool()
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

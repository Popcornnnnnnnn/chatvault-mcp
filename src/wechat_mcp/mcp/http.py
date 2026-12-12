# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Explicit loopback-only, authenticated Streamable HTTP for FastMCP."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from wechat_mcp.companion.profile import ConnectionProblem, private_bytes


def http_address(host: str, port: int) -> str:
    if host not in ("127.0.0.1", "::1") or not 1 <= port <= 65535:
        raise ConnectionProblem("loopback_address_required")
    return f"[::1]:{port}" if host == "::1" else f"{host}:{port}"


def read_token(path: Path) -> bytes:
    value = private_bytes(path, 512).removesuffix(b"\n")
    if not re.fullmatch(rb"[a-zA-Z0-9_-]{32,128}", value):
        raise ConnectionProblem("invalid_http_token")
    return value


def restrict_demo_tools(server: FastMCP) -> None:
    """Keep file imports, writes, exports, external lookups and future tools off the HTTP demo."""
    reads = {
        "health",
        "sessions",
        "stats",
        "contacts",
        "group_members",
        "resolve_session",
        "messages",
        "context",
        "unread",
        "dossier",
        "favorites",
        "timeline",
        "recalls",
        "recall_stats",
        "search",
        "moments",
        "moments_search",
        "events",
        "media_status",
        "media_inbox",
        "media_retention",
    }
    allowed = {"wechat_core_" + name for name in reads}
    allowed.update(
        {
            "wechat_stats",
            "wechat_chats",
            "wechat_messages",
            "wechat_search",
            "wechat_contacts",
            "wechat_moments",
            "wechat_moments_search",
        }
    )
    # Filter a snapshot of the SDK registry, including tools with no argument metadata.
    for tool in server._tool_manager.list_tools():
        if tool.name not in allowed:
            server.remove_tool(tool.name)


class LocalHTTP:
    """Validate every HTTP request, including GET streams and DELETE session teardown."""

    def __init__(self, server: FastMCP, authority: str, token_file: Path):
        self.authority = authority
        self.token_file = token_file
        self._rotation = anyio.Lock()
        self._principal: str | None = None
        self._streams: dict[tuple[str, str], tuple[anyio.CancelScope, anyio.Event]] = {}
        self._requests: dict[anyio.CancelScope, anyio.Event] = {}
        self._sessions: dict[anyio.CancelScope, anyio.Event] = {}
        lifespan = server._mcp_server.lifespan

        @asynccontextmanager
        async def owned_session(app: Any):
            # One SDK lifespan per session, including idle sessions with no open GET.
            # Let the SDK release its own slots and run resource teardown on cancellation.
            done = anyio.Event()
            with anyio.CancelScope() as cancel:
                self._sessions[cancel] = done
                try:
                    async with lifespan(app) as context:
                        yield context
                finally:
                    self._sessions.pop(cancel, None)
                    done.set()

        server._mcp_server.lifespan = owned_session
        self.app = server.streamable_http_app()

    async def _refresh(self, token: bytes | None = None) -> bool:
        # Only one credential is valid for this profile. Block admission while draining
        # the previous credential's requests, then its SDK sessions (including idle ones).
        async with self._rotation:
            try:
                expected = await anyio.to_thread.run_sync(read_token, self.token_file)
            except ConnectionProblem:
                expected = None
            principal = hashlib.sha256(expected).hexdigest() if expected else None
            if principal != self._principal:
                self._principal = principal
                with anyio.CancelScope(shield=True):
                    for active in (self._requests, self._sessions):
                        pending = list(active.items())
                        for cancel, _ in pending:
                            cancel.cancel()
                        with anyio.move_on_after(6):
                            for _, done in pending:
                                await done.wait()
            return bool(token and expected and hmac.compare_digest(token, expected))

    async def _watch_credential(self) -> None:
        while True:
            await anyio.sleep(1)
            if self._requests or self._sessions:
                await self._refresh()

    async def _valid(self, token: bytes) -> bool:
        try:
            expected = await anyio.to_thread.run_sync(read_token, self.token_file)
            return hmac.compare_digest(token, expected)
        except ConnectionProblem:
            return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(self._watch_credential)
                try:
                    await self.app(scope, receive, send)
                finally:
                    tasks.cancel_scope.cancel()
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)

        async def deny(code: int) -> None:
            auth = {"WWW-Authenticate": "Bearer"} if code == 401 else {}
            await Response(status_code=code, headers={**auth, "Cache-Control": "no-store"})(scope, receive, send)

        if headers.getlist("host") != [self.authority]:
            await deny(421)
            return
        if headers.getlist("origin") not in ([], [f"http://{self.authority}"]):
            await deny(403)
            return
        if scope["path"] != "/mcp" or scope.get("query_string"):
            await deny(404)
            return
        if any(len(headers.getlist(k)) > 1 for k in ("mcp-session-id", "mcp-protocol-version")):
            await deny(400)
            return
        authorization = headers.getlist("authorization")
        match = (
            re.fullmatch(r"(?i:Bearer) ([a-zA-Z0-9_-]{32,128})", authorization[0]) if len(authorization) == 1 else None
        )
        if not match or not await self._refresh(match[1].encode()):
            await deny(401)
            return
        token = match[1].encode()
        # The SDK only compares the authenticated principal when reusing a session.
        # Its context gets a non-secret fingerprint. Never forward the credential to a tool.
        principal = hashlib.sha256(token).hexdigest()
        key = principal, headers.get("mcp-session-id", "")
        scope = {
            **scope,
            "user": AuthenticatedUser(AccessToken(token="", client_id=principal, scopes=["read"])),
            "headers": [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"],
        }
        started = finished = revoked = False
        done = anyio.Event()

        async def guarded_send(message: Message) -> None:
            nonlocal started, finished, revoked
            if revoked or not await self._valid(token):
                revoked = True
                cancel.cancel()
                await anyio.lowlevel.checkpoint()
                return
            # Complete the current ASGI frame before stream cancellation takes effect.
            with anyio.fail_after(5, shield=True):
                if message["type"] == "http.response.start":
                    if scope["method"] == "GET" and message["status"] == 200 and key[1]:
                        self._streams[key] = cancel, done
                    message = {**message, "headers": [*message.get("headers", []), (b"cache-control", b"no-store")]}
                await send(message)
                if message["type"] == "http.response.start":
                    started = True
                elif message["type"] == "http.response.body":
                    finished = not message.get("more_body")

        try:
            with anyio.CancelScope() as cancel:
                self._requests[cancel] = done
                if scope["method"] == "DELETE" and key in self._streams:
                    version = headers.get("mcp-protocol-version")
                    if version is None or version in SUPPORTED_PROTOCOL_VERSIONS:
                        # Drain only this principal's GET before SDK teardown.
                        stream, drained = self._streams[key]
                        stream.cancel()
                        with anyio.move_on_after(1):
                            await drained.wait()
                await self.app(scope, receive, guarded_send)
            if cancel.cancel_called and not finished:
                if not started:
                    await deny(401 if revoked or principal != self._principal else 404)
                else:
                    await send({"type": "http.response.body", "body": b""})
        finally:
            self._requests.pop(cancel, None)
            if self._streams.get(key) == (cancel, done):
                self._streams.pop(key)
            done.set()


def http_app(server: FastMCP, host: str, port: int, token_file: Path) -> LocalHTTP:
    authority = http_address(host, port)
    read_token(token_file)
    server.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[authority],
        allowed_origins=[f"http://{authority}"],
    )
    server.settings.streamable_http_path = "/mcp"
    server.settings.stateless_http = False
    server.settings.max_request_body_size = 1024 * 1024
    server.settings.max_sessions = 32
    server.settings.session_idle_timeout = 300.0
    return LocalHTTP(server, authority, token_file)


def run_http(server: FastMCP, host: str, port: int, token_file: Path) -> None:
    _serve(http_app(server, host, port, token_file), host, port)


def run_sse(server: FastMCP, host: str, port: int) -> None:
    """Use uvicorn's main-thread signal handling and avoid logging SSE session URLs."""
    server.settings.host = host
    server.settings.port = port
    _serve(server.sse_app(), host, port)


def _serve(app: ASGIApp, host: str, port: int) -> None:
    import uvicorn

    # The SDK's normal INFO messages include session identifiers.
    for name in (
        "mcp.server.streamable_http",
        "mcp.server.streamable_http_manager",
        "mcp.server.lowlevel.server",
        "mcp.server.sse",
    ):
        logging.getLogger(name).setLevel(logging.ERROR)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        proxy_headers=False,
        access_log=False,
        ws="none",
        timeout_graceful_shutdown=3,
    )

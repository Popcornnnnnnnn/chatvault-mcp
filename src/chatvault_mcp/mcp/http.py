# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Explicit loopback-only, authenticated Streamable HTTP and legacy SSE for FastMCP."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import stat
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import anyio
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from chatvault_mcp.api.server import _parse_loopback_authority
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.env import get_env
from chatvault_mcp.platform.paths import get_app_dirs, get_user_home
from chatvault_mcp.private_files import private_output, reject_path_symlinks

_BEARER_RE = re.compile(r"(?i:Bearer) ([a-zA-Z0-9_-]{32,128})")


def http_address(host: str, port: int) -> str:
    if host not in ("127.0.0.1", "::1") or not 1 <= port <= 65535:
        raise ConnectionProblem("loopback_address_required")
    return f"[::1]:{port}" if host == "::1" else f"{host}:{port}"


def _read_private_token_bytes(path: Path, limit: int = 512) -> bytes:
    """Read a bounded regular token file with POSIX ownership/mode checks when available."""
    try:
        reject_path_symlinks(path, check_leaf=True)
        open_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(path, open_flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ConnectionProblem("private_file_required")
            geteuid = getattr(os, "geteuid", None)
            if geteuid is not None and os.name != "nt" and sys.platform != "win32":
                if info.st_uid != geteuid() or (info.st_mode & 0o077) or info.st_nlink != 1:
                    raise ConnectionProblem("private_file_required")
            if info.st_size > limit:
                raise ConnectionProblem("input_too_large")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ConnectionProblem("input_too_large")
            return raw
        finally:
            os.close(fd)
    except OSError:
        raise ConnectionProblem("input_unavailable") from None


def read_token(path: Path) -> bytes:
    raw = _read_private_token_bytes(path, 512)
    value = raw.removesuffix(b"\r\n") if raw.endswith(b"\r\n") else raw.removesuffix(b"\n")
    if not re.fullmatch(rb"[a-zA-Z0-9_-]{32,128}", value):
        raise ConnectionProblem("invalid_http_token")
    return value


def default_runtime_dir(config: Any = None) -> Path:
    """Resolve the local runtime directory respecting config and CHATVAULT_*/WECHAT_* env vars."""
    if config is not None and getattr(config, "runtime_dir", None) is not None:
        return Path(config.runtime_dir)
    env_runtime = get_env("CHATVAULT_RUNTIME_DIR")
    if env_runtime:
        return Path(env_runtime).expanduser()
    return get_app_dirs(home=get_user_home()).runtime_dir


def ensure_http_token_file(path: Path) -> Path:
    """Create an owner-only (0600) MCP HTTP/SSE bearer token file on first use and validate it."""
    try:
        read_token(path)
        return path
    except ConnectionProblem as exc:
        if exc.code != "input_unavailable" or path.exists() or path.is_symlink():
            raise
    existed = False
    try:
        with private_output(path, "wb", replace=False) as stream:
            stream.write((secrets.token_urlsafe(32) + "\n").encode("ascii"))
    except FileExistsError:
        existed = True  # Another process initialized the runtime token file first.
    except OSError:
        raise ConnectionProblem("input_unavailable") from None
    for attempt in range(3 if existed else 1):
        try:
            read_token(path)
            return path
        except ConnectionProblem as exc:
            if not existed or exc.code != "private_file_required" or attempt == 2:
                raise
            time.sleep(0.02 * (attempt + 1))
    return path


def _allowed_authorities(authority: str) -> list[str]:
    parsed = _parse_loopback_authority(authority)
    if parsed is None:
        return [authority.strip().lower()]
    host_part, port_num = parsed
    out: list[str] = [f"{host_part}:{port_num}"]
    if port_num == 80:
        out.append(host_part)
    if host_part == "[::1]":
        out.append(f"localhost:{port_num}")
        if port_num == 80:
            out.append("localhost")
    return out


def _transport_security(authority: str) -> TransportSecuritySettings:
    allowed = _allowed_authorities(authority)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed,
        allowed_origins=[f"http://{h}" for h in allowed],
    )


async def _deny(scope: Scope, receive: Receive, send: Send, code: int) -> None:
    auth = {"WWW-Authenticate": "Bearer"} if code == 401 else {}
    await Response(status_code=code, headers={**auth, "Cache-Control": "no-store"})(scope, receive, send)


def _check_host_origin(headers: Headers, authority: str) -> int | None:
    allowed_hosts = frozenset(_allowed_authorities(authority))
    hosts = headers.getlist("host")
    if len(hosts) != 1 or hosts[0].strip().lower() not in allowed_hosts:
        return 421
    origins = headers.getlist("origin")
    if origins:
        allowed_origins = frozenset(f"http://{h}" for h in allowed_hosts)
        if len(origins) != 1 or origins[0].strip().lower() not in allowed_origins:
            return 403
    return None


def _extract_bearer_token(headers: Headers) -> bytes | None:
    authorization = headers.getlist("authorization")
    if len(authorization) != 1:
        return None
    match = _BEARER_RE.fullmatch(authorization[0])
    return match[1].encode() if match else None


def _strip_authorization_header(scope: Scope) -> list[tuple[bytes, bytes]]:
    return [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"]


def _with_no_store(message: Message) -> Message:
    if message["type"] != "http.response.start":
        return message
    return {**message, "headers": [*message.get("headers", []), (b"cache-control", b"no-store")]}


def _is_allowed_sse_route(path: str, query_string: bytes) -> bool:
    if path == "/sse":
        return not query_string
    if path == "/messages/":
        if not query_string:
            return True
        try:
            decoded = query_string.decode("ascii")
            params = parse_qsl(decoded, keep_blank_values=True, strict_parsing=True)
        except (UnicodeDecodeError, ValueError):
            return False
        return len(params) == 1 and params[0][0] == "session_id"
    return False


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
        denied = _check_host_origin(headers, self.authority)
        if denied is not None:
            await _deny(scope, receive, send, denied)
            return
        if scope["path"] != "/mcp" or scope.get("query_string"):
            await _deny(scope, receive, send, 404)
            return
        if any(len(headers.getlist(k)) > 1 for k in ("mcp-session-id", "mcp-protocol-version")):
            await _deny(scope, receive, send, 400)
            return
        token = _extract_bearer_token(headers)
        if token is None or not await self._refresh(token):
            await _deny(scope, receive, send, 401)
            return
        # The SDK only compares the authenticated principal when reusing a session.
        # Its context gets a non-secret fingerprint. Never forward the credential to a tool.
        principal = hashlib.sha256(token).hexdigest()
        key = principal, headers.get("mcp-session-id", "")
        scope = {
            **scope,
            "user": AuthenticatedUser(AccessToken(token="", client_id=principal, scopes=["read"])),
            "headers": _strip_authorization_header(scope),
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
                    message = _with_no_store(message)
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
                    await _deny(scope, receive, send, 401 if revoked or principal != self._principal else 404)
                else:
                    await send({"type": "http.response.body", "body": b""})
        finally:
            self._requests.pop(cancel, None)
            if self._streams.get(key) == (cancel, done):
                self._streams.pop(key)
            done.set()


class LocalSSE:
    """Validate every legacy SSE request (Host/Origin DNS-rebinding, route, and Bearer auth)."""

    def __init__(self, server: FastMCP, authority: str, token_file: Path | None):
        self.authority = authority
        self.token_file = token_file
        self._rotation = anyio.Lock()
        self._principal: str | None = None
        self._requests: dict[anyio.CancelScope, anyio.Event] = {}
        self.app = server.sse_app()

    async def _refresh(self, token: bytes | None = None) -> bool:
        if self.token_file is None:
            return False
        async with self._rotation:
            try:
                expected = await anyio.to_thread.run_sync(read_token, self.token_file)
            except ConnectionProblem:
                expected = None
            principal = hashlib.sha256(expected).hexdigest() if expected else None
            if principal != self._principal:
                self._principal = principal
                with anyio.CancelScope(shield=True):
                    pending = list(self._requests.items())
                    for cancel, _ in pending:
                        cancel.cancel()
                    with anyio.move_on_after(6):
                        for _, done in pending:
                            await done.wait()
            return bool(token and expected and hmac.compare_digest(token, expected))

    async def _watch_credential(self) -> None:
        while True:
            await anyio.sleep(1)
            if self._requests:
                await self._refresh()

    async def _valid(self, token: bytes) -> bool:
        if self.token_file is None:
            return False
        try:
            expected = await anyio.to_thread.run_sync(read_token, self.token_file)
            return hmac.compare_digest(token, expected)
        except ConnectionProblem:
            return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            if self.token_file is None:
                await self.app(scope, receive, send)
                return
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
        denied = _check_host_origin(headers, self.authority)
        if denied is not None:
            await _deny(scope, receive, send, denied)
            return
        if not _is_allowed_sse_route(scope["path"], scope.get("query_string") or b""):
            await _deny(scope, receive, send, 404)
            return

        if self.token_file is None:
            scope = {**scope, "headers": _strip_authorization_header(scope)}

            async def send_no_store(message: Message) -> None:
                await send(_with_no_store(message))

            await self.app(scope, receive, send_no_store)
            return

        token = _extract_bearer_token(headers)
        if token is None or not await self._refresh(token):
            await _deny(scope, receive, send, 401)
            return
        principal = hashlib.sha256(token).hexdigest()
        scope = {
            **scope,
            "user": AuthenticatedUser(AccessToken(token="", client_id=principal, scopes=["read"])),
            "headers": _strip_authorization_header(scope),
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
            with anyio.fail_after(5, shield=True):
                message = _with_no_store(message)
                await send(message)
                if message["type"] == "http.response.start":
                    started = True
                elif message["type"] == "http.response.body":
                    finished = not message.get("more_body")

        try:
            with anyio.CancelScope() as cancel:
                self._requests[cancel] = done
                await self.app(scope, receive, guarded_send)
            if cancel.cancel_called and not finished:
                if not started:
                    await _deny(scope, receive, send, 401 if revoked or principal != self._principal else 404)
                else:
                    await send({"type": "http.response.body", "body": b""})
        finally:
            self._requests.pop(cancel, None)
            done.set()


def http_app(server: FastMCP, host: str, port: int, token_file: Path) -> LocalHTTP:
    authority = http_address(host, port)
    read_token(token_file)
    server.settings.host = host
    server.settings.port = port
    server.settings.transport_security = _transport_security(authority)
    server.settings.streamable_http_path = "/mcp"
    server.settings.stateless_http = False
    server.settings.max_request_body_size = 1024 * 1024
    server.settings.max_sessions = 32
    server.settings.session_idle_timeout = 300.0
    return LocalHTTP(server, authority, token_file)


def sse_app(
    server: FastMCP,
    host: str,
    port: int,
    token_file: Path | None = None,
    *,
    insecure_no_auth: bool = False,
) -> LocalSSE:
    authority = http_address(host, port)
    if insecure_no_auth:
        if token_file is not None:
            raise ConnectionProblem("conflicting_auth_options")
    else:
        if token_file is None:
            raise ConnectionProblem("http_token_required")
        read_token(token_file)
    server.settings.host = host
    server.settings.port = port
    server.settings.sse_path = "/sse"
    server.settings.message_path = "/messages/"
    server.settings.transport_security = _transport_security(authority)
    server.settings.max_request_body_size = 1024 * 1024
    return LocalSSE(server, authority, None if insecure_no_auth else token_file)


def run_http(server: FastMCP, host: str, port: int, token_file: Path) -> None:
    _serve(http_app(server, host, port, token_file), host, port)


def run_sse(
    server: FastMCP,
    host: str,
    port: int,
    token_file: Path | None = None,
    *,
    insecure_no_auth: bool = False,
) -> None:
    """Use uvicorn's main-thread signal handling with DNS-rebinding checks and Bearer auth."""
    _serve(sse_app(server, host, port, token_file, insecure_no_auth=insecure_no_auth), host, port)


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

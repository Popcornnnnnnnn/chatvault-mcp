# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Opt-in stdio tools for a synthetic action workspace only."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.mcp.metadata import tool_annotation_for
from chatvault_mcp.messaging.model import Confirmation, Intent, Key, Target
from chatvault_mcp.messaging.sandbox import ActionSandbox, envelope
from chatvault_mcp.voice.control import CallControl, CallError, Seconds


async def _call(method: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> dict:
    try:
        return await asyncio.to_thread(method, *args, **kwargs)
    except ConnectionProblem as exc:
        return envelope(state="unavailable", code=exc.code, retry_unknown=False)
    except (sqlite3.Error, OSError, ValueError, TypeError, LookupError):
        return envelope(state="unavailable", code="fixture_unavailable", retry_unknown=False)


def install_sandbox(server: FastMCP, sandbox: ActionSandbox) -> None:
    @server.tool(annotations=tool_annotation_for("wechat_sandbox_state"))
    async def wechat_sandbox_state(target: Target) -> dict:
        """Inspect only synthetic changes, unread count and exact member IDs. No client access."""
        return await _call(sandbox.state, target)

    @server.tool(annotations=tool_annotation_for("wechat_sandbox_preview"))
    async def wechat_sandbox_preview(intent: Intent) -> dict:
        """Review one synthetic intent and its bound source/asset. No external execution."""
        return await _call(sandbox.preview, intent)

    @server.tool(annotations=tool_annotation_for("wechat_sandbox_simulate"))
    async def wechat_sandbox_simulate(intent: Intent, confirmation: Confirmation) -> dict:
        """Apply one reviewed intent only to the synthetic database. No live send or client change."""
        return await _call(sandbox.simulate, intent, confirmation)

    @server.tool(annotations=tool_annotation_for("wechat_sandbox_operation_get"))
    async def wechat_sandbox_operation_get(target: Target, idempotency_key: Key) -> dict:
        """Inspect a sandbox receipt by original key, session, instance and login generation."""
        return await _call(sandbox.get, target, idempotency_key)

    @server.tool(annotations=tool_annotation_for("wechat_sandbox_reconcile"))
    async def wechat_sandbox_reconcile(target: Target, idempotency_key: Key) -> dict:
        """Read independent fixture evidence for an uncertain action. Never replay any action."""
        return await _call(sandbox.get, target, idempotency_key, reconcile=True)


def create_call_server(control: CallControl) -> FastMCP:
    """Separate stdio catalog. An MCP client cannot approve its own preview."""
    if control.adapter.synthetic is not True:
        raise CallError("Synthetic adapter required")
    server = FastMCP("chatvault-call-sandbox")

    async def invoke(method, *args) -> dict:
        try:
            return await asyncio.to_thread(method, *args)
        except CallError as exc:
            raise ValueError(str(exc)) from None
        except (OSError, ValueError):
            raise ValueError("Call receipt unavailable") from None

    @server.tool(annotations=tool_annotation_for("wechat_sandbox_call_preview"))
    async def wechat_sandbox_call_preview(
        attempt_key: Key, target: str, hangup_after: Seconds | None = None
    ) -> dict[str, Any]:
        """Preview a synthetic call. Review the target and authorize the timeout separately in the CLI."""
        return await invoke(control.preview, attempt_key, target, hangup_after)

    @server.tool(annotations=tool_annotation_for("wechat_sandbox_call_status"))
    async def wechat_sandbox_call_status(attempt_key: Key) -> dict[str, Any]:
        """Read the synthetic receipt without advancing or repeating a call."""
        return await invoke(control.status, attempt_key)

    return server

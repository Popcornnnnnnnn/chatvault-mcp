# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Opt-in stdio tools for a synthetic action workspace only."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.messaging.model import Confirmation, Intent, Key, Target
from wechat_mcp.messaging.sandbox import ActionSandbox, envelope


async def _call(method: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> dict:
    try:
        return await asyncio.to_thread(method, *args, **kwargs)
    except ConnectionProblem as exc:
        return envelope(state="unavailable", code=exc.code, retry_unknown=False)
    except (sqlite3.Error, OSError, ValueError, TypeError, LookupError):
        return envelope(state="unavailable", code="fixture_unavailable", retry_unknown=False)


def install_sandbox(server: FastMCP, sandbox: ActionSandbox) -> None:
    @server.tool()
    async def wechat_sandbox_state(target: Target) -> dict:
        """Inspect only synthetic changes, unread count and exact member IDs. No client access."""
        return await _call(sandbox.state, target)

    @server.tool()
    async def wechat_sandbox_preview(intent: Intent) -> dict:
        """Review one synthetic intent and its bound source/asset. No external execution."""
        return await _call(sandbox.preview, intent)

    @server.tool()
    async def wechat_sandbox_simulate(intent: Intent, confirmation: Confirmation) -> dict:
        """Apply one reviewed intent only to the synthetic database. No live send or client change."""
        return await _call(sandbox.simulate, intent, confirmation)

    @server.tool()
    async def wechat_sandbox_operation_get(target: Target, idempotency_key: Key) -> dict:
        """Inspect a sandbox receipt by original key, session, instance and login generation."""
        return await _call(sandbox.get, target, idempotency_key)

    @server.tool()
    async def wechat_sandbox_reconcile(target: Target, idempotency_key: Key) -> dict:
        """Read independent fixture evidence for an uncertain action. Never replay any action."""
        return await _call(sandbox.get, target, idempotency_key, reconcile=True)

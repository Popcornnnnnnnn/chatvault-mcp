# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Session cleanup and bounded recovery with actual SDK handlers and synthetic data."""

from __future__ import annotations

import asyncio
import contextvars
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx
from mcp.types import SubscribeRequest, SubscribeRequestParams

from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.companion.profile import ConnectionProblem, read_json, write_json
from wechat_mcp.mcp.connection import Snapshot
from wechat_mcp.mcp.push import EventPush, install_event_push

URI = "wechat-core://events/wxid_alice"


@pytest.mark.asyncio
async def test_no_leaked_subscription_after_separately_scheduled_worker():
    server = FastMCP("fixture")
    push = install_event_push(server)
    low = server._mcp_server
    request = SubscribeRequest(params=SubscribeRequestParams(uri=URI))
    handler = low.request_handlers[SubscribeRequest]

    async def register(state, session):
        token = request_ctx.set(SimpleNamespace(lifespan_context=state, session=session))
        try:
            await handler(request)
        finally:
            request_ctx.reset(token)

    one, two = Mock(), Mock()
    async with low.lifespan(low) as state:
        worker = contextvars.Context().run(asyncio.create_task, register(state, one))
        await worker
        assert push.subscription_count == 1
        with pytest.raises(ValueError):
            await register(state, None)
        async with low.lifespan(low) as other:
            await register(other, two)
            assert push.subscription_count == 2
        assert push.subscription_count == 1
    assert push.subscription_count == 0
    with pytest.raises(ValueError):
        await register(state, one)


@pytest.mark.asyncio
async def test_interrupted_subscription_signals_recovery_but_never_follows_new_scope():
    journal = Mock(spec=["head"])
    condition = {"state": "ok", "stream": "first"}

    def current(_group):
        if condition["state"] != "ok":
            raise ConnectionProblem(condition["state"])
        return {"change_token": "same", "subscription_scope": condition["stream"]}

    journal.head.side_effect = current
    push = EventPush(journal, interval=0.02, scoped=True)
    session = Mock()
    delivered = asyncio.Event()
    session.send_resource_updated = AsyncMock(side_effect=lambda _uri: delivered.set())
    try:
        await push.subscribe(session, URI)
        condition["state"] = "timeout"
        await asyncio.sleep(0.15)
        assert push.subscription_count == 1
        session.send_resource_updated.assert_not_called()
        condition["state"] = "ok"
        await asyncio.wait_for(delivered.wait(), 2)
        condition["stream"] = "another"
        await asyncio.sleep(0.1)
        assert push.subscription_count == 0
        session.send_resource_updated.assert_awaited_once()
    finally:
        await push.aclose()


def test_read_coalescing_never_hides_policy_or_registry_changes(profile, binary, monkeypatch):
    with closing(ConnectionManager(profile, binary)) as manager:
        client = manager._client
        exchange = Mock(wraps=client._exchange)
        monkeypatch.setattr(client, "_exchange", exchange)
        for _ in range(8):
            assert manager.head("wxid_alice")["head_cursor"]
        assert [c.args[0] for c in exchange.call_args_list] == ["hello", "discover"]
        registry = profile.root / "instances.json"
        doc = read_json(registry)
        doc["instances"][0]["enabled"] = False
        write_json(registry, doc, replace=True)
        assert manager.status()["state"] == "disabled"
        assert exchange.call_count == 3
        profile.update(enabled=False)
        with pytest.raises(ConnectionProblem, match="disabled"):
            manager.head("wxid_alice")
        assert exchange.call_count == 3


def test_snapshot_bounds_checked_before_read(profile):
    with closing(Snapshot(profile)) as snapshot:
        assert snapshot.call("messages", "wxid_alice", limit=1001)["error_type"] == "ValidationError"
        assert snapshot.call("context", "wxid_alice", before=-1)["error_type"] == "ValidationError"
        assert snapshot.call("context", "wxid_alice", after=101)["error_type"] == "ValidationError"
        assert snapshot.reader is None

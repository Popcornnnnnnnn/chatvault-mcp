# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Session cleanup and bounded recovery with actual SDK handlers and synthetic data."""

from __future__ import annotations

import asyncio
import contextvars
import threading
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
async def test_teardown_during_initial_head_does_not_leave_an_orphan():
    server = FastMCP("fixture")
    journal = Mock(spec=["head"])
    started, resume = threading.Event(), threading.Event()

    def slow_head(group):
        started.set()
        assert resume.wait(5)
        return {"change_token": "a", "subscription_scope": "scope"}

    journal.head.side_effect = slow_head
    push = install_event_push(server, journal=journal, scoped=True)
    low = server._mcp_server
    try:
        async with low.lifespan(low) as state:
            token = request_ctx.set(SimpleNamespace(lifespan_context=state, session=Mock()))
            try:
                req = SubscribeRequest(params=SubscribeRequestParams(uri=URI))
                worker = asyncio.create_task(low.request_handlers[SubscribeRequest](req))
                assert await asyncio.to_thread(started.wait, 3)
            finally:
                request_ctx.reset(token)
        resume.set()
        with pytest.raises(ValueError):
            await worker
        assert not push.subscription_count
    finally:
        resume.set()
        await push.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["timeout", "no_eligible_instance", "ambiguous_instance", "stale_registration"])
async def test_interrupted_subscription_signals_recovery_but_never_follows_new_scope(problem):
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
        condition["state"] = problem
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


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": False},
        {"connected": False, "enabled": False},
        {"grants": ["read"]},
        {"logged_in": False},
        {"generation": 2},
        {"conversations": []},
    ],
)
def test_subscription_batch_distinguishes_temporary_loss_from_revocation(profile, binary, monkeypatch, change):
    path = profile.root / "instances.json"
    instance = read_json(path)["instances"][0]

    def publish(**fields):
        write_json(path, {"version": 1, "instances": [{**instance, **fields}]}, replace=True)

    with closing(ConnectionManager(profile, binary)) as manager:
        groups = profile.policy().conversations
        assert len(groups) > 1
        heads = [manager.head(group) for group in groups]
        requests = [(group, head["subscription_scope"]) for group, head in zip(groups, heads)]
        inventory = Mock(wraps=manager._inventory)
        monkeypatch.setattr(manager, "_inventory", inventory)
        assert manager.poll_heads(requests) == heads
        inventory.assert_called_once()
        publish(connected=False)
        assert all(item.code == "no_eligible_instance" for item in manager.poll_heads(requests))
        publish()
        assert manager.poll_heads(requests) == heads
        publish(**change)
        assert all(item.code == "scope_changed" for item in manager.poll_heads(requests))


@pytest.mark.asyncio
async def test_notification_batch_rechecks_after_slow_consumer(profile, binary):
    path = profile.root / "instances.json"
    groups = profile.policy().conversations[:2]
    session = Mock()
    first, release = asyncio.Event(), asyncio.Event()

    async def blocked(_uri):
        first.set()
        await release.wait()

    session.send_resource_updated = AsyncMock(side_effect=blocked)
    with closing(ConnectionManager(profile, binary)) as manager:
        push = EventPush(manager, interval=0.04, scoped=True)
        try:
            for group in groups:
                await push.subscribe(session, f"wechat-core://events/{group}")
            doc = read_json(path)
            for room in doc["instances"][0]["conversations"]:
                room["head"] = 2
                room["events"].append({"seq": 2, "kind": "snapshot_changed"})
            write_json(path, doc, replace=True)
            await asyncio.wait_for(first.wait(), 4)
            profile.update(grants=["read"])
            release.set()
            for _ in range(100):
                if not push.subscription_count:
                    break
                await asyncio.sleep(0.02)
            assert not push.subscription_count
            session.send_resource_updated.assert_awaited_once()
        finally:
            release.set()
            await push.aclose()


def test_snapshot_bounds_checked_before_read(profile):
    with closing(Snapshot(profile)) as snapshot:
        assert snapshot.call("messages", "wxid_alice", limit=1001)["error_type"] == "ValidationError"
        assert snapshot.call("context", "wxid_alice", before=-1)["error_type"] == "ValidationError"
        assert snapshot.call("context", "wxid_alice", after=101)["error_type"] == "ValidationError"
        assert snapshot.reader is None


def test_reader_is_closed_on_failed_server_construction(profile, monkeypatch):
    reader = Mock()
    with closing(Snapshot(profile)) as snapshot:
        with monkeypatch.context() as patch:
            patch.setattr("wechat_mcp.mcp.connection.HistoryReader", Mock(return_value=reader))
            patch.setattr("wechat_mcp.mcp.connection.create_mcp_server", Mock(side_effect=ValueError))
            result = snapshot.call("messages", "wxid_alice")
            assert result["error_type"] == "SnapshotUnavailable"
            reader.close.assert_called_once()
            assert snapshot.reader is None
        assert snapshot.call("messages", "wxid_alice")["count"] > 0

# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Use the printed CLI profile in a separate MCP process. All state is synthetic."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import asynccontextmanager, closing

import pytest
from click.testing import CliRunner
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.companion.test_transports import isolated_env
from chatvault_mcp.cli import main
from chatvault_mcp.companion.profile import initialize_registered
from chatvault_mcp.db.shards import md5_table


def create(folder, name, binary):
    runner = CliRunner()
    result = runner.invoke(main, ["companion", "init-demo", "--with-actions", "--name", name, "--profile", str(folder)])
    assert result.exit_code == 0 and json.loads(result.output)["action_sandbox"]
    command = runner.invoke(
        main, ["companion", "client-config", "--action-sandbox", "--profile", str(folder), "--companion", str(binary)]
    )
    assert command.exit_code == 0
    assert (folder / "http-token").read_text().strip() not in command.output
    entry = next(iter(json.loads(command.output)["mcpServers"].values()))
    assert "--action-sandbox" in entry["args"]
    return StdioServerParameters(**entry, env=isolated_env(folder.parent))


@asynccontextmanager
async def client(params):
    async with stdio_client(params) as streams, ClientSession(*streams) as sdk:
        await sdk.initialize()
        yield sdk


async def run(sdk, name, **args):
    result = await sdk.call_tool("wechat_sandbox_" + name, args)
    assert not result.isError, result.content[0].text[:135]
    data = json.loads(result.content[0].text)
    assert data["simulation"] and data["delivery"] == "not_applicable" and not data["external_dispatch"]
    assert not data["native_verified"] and not data["live"]
    return data


@pytest.mark.skipif(sys.platform != "darwin", reason="Subprocess CLI enforces macOS-only companion executable_path")
@pytest.mark.asyncio
async def test_dual_profiles_same_references_are_never_interchangeable(tmp_path, binary):
    roots = [tmp_path / "alpha", tmp_path / "bravo"]
    entries = [create(root, root.name, binary) for root in roots]
    for root in roots:
        with closing(sqlite3.connect(root / "snapshot/decrypted/message/message_0.db")) as db, db:
            table = md5_table("wxid_alice")
            db.execute(f'UPDATE "{table}" SET message_content=? WHERE server_id=5000', ("identical",))
            db.execute(
                f'INSERT INTO "{table}" SELECT 9,9007199254740993,local_type,sort_seq,real_sender_id,create_time,status,source,message_content,compress_content,WCDB_CT_message_content,WCDB_CT_source FROM "{table}" WHERE server_id=5000'
            )
    one, two = [dict(session="wxid_alice", instance="demo-" + r.name, generation=1) for r in roots]
    request = dict(
        **one, idempotency_key="unique", action="reply", source_id="9007199254740993", body="synthetic response"
    )
    other = {**request, **two}
    async with client(entries[0]) as alpha, client(entries[1]) as bravo:
        names = {tool.name for tool in (await alpha.list_tools()).tools}
        assert (
            len(names) == 16
            and not {"wechat_core_send_text", "wechat_core_reply_quote", "wechat_core_queue_control"} & names
        )
        assert len([name for name in names if name.startswith("wechat_sandbox_")]) == 5
        a, b = await asyncio.gather(run(alpha, "preview", intent=request), run(bravo, "preview", intent=other))
        assert a["state"] == b["state"] == "previewed"
        assert a["confirmation"] != b["confirmation"] and a["preview"]["account"] != b["preview"]["account"]
        assert not (await run(alpha, "state", target=one))["items"]
        assert (await run(bravo, "simulate", intent=other, confirmation=a["confirmation"]))[
            "code"
        ] == "wrong_confirmation"
        assert (await run(alpha, "preview", intent={**request, "source_id": "5000"}))["code"] == "intent_conflict"
        receipt = await run(alpha, "simulate", intent=request, confirmation=a["confirmation"])
        assert receipt["state"] == "simulated" and receipt["receipt"]["fixture_verified"]
        assert "synthetic response" not in json.dumps(receipt)
        items = (await run(alpha, "state", target=one))["items"]
        assert len(items) == 1 and items[0]["parent_id"] == request["source_id"] and not items[0]["draft"]
        assert not (await run(bravo, "state", target=two))["items"]
        assert (await run(bravo, "simulate", intent=other, confirmation=b["confirmation"]))["state"] == "simulated"
    async with client(entries[0]) as restarted:
        for tool in ("operation_get", "reconcile"):
            assert await run(restarted, tool, target=one, idempotency_key="unique") == receipt
        assert await run(restarted, "simulate", intent=request, confirmation=a["confirmation"]) == receipt
        assert len((await run(restarted, "state", target=one))["items"]) == 1
    for root in roots:
        assert not (root / "reply-queue.sqlite").exists()


@pytest.mark.parametrize("transport", ["sse", "streamable-http"])
def test_sandbox_has_no_http_mode(tmp_path, binary, transport):
    folder = tmp_path / "alpha"
    result = CliRunner().invoke(
        main,
        [
            "mcp",
            "--action-sandbox",
            "--connection-profile",
            str(folder),
            "--companion",
            str(binary),
            "--transport",
            transport,
        ],
    )
    assert result.exit_code == 2 and not folder.exists()


def test_registered_profile_and_unconfigured_demo_cannot_use_sandbox(tmp_path, binary, profile, monkeypatch):
    def disallow(*a, **kw):
        pytest.fail("No default client or launch on invalid configuration")

    monkeypatch.setattr("chatvault_mcp.cli._load_cli_config_strict", disallow)
    monkeypatch.setattr("chatvault_mcp.companion.client.CompanionClient._start", disallow)
    runner = CliRunner()
    other = initialize_registered(tmp_path / "registered", "fixture", "build")
    other.update(enabled=True, grants=["read", "write"])
    args = ["mcp", "--action-sandbox", "--companion", str(binary)]
    assert runner.invoke(main, args).exit_code == 2
    for owner in (profile, other):
        for cmd, flag in ((["mcp"], "--connection-profile"), (["companion", "client-config"], "--profile")):
            result = runner.invoke(main, [*cmd, *args[1:], flag, str(owner.root)])
            assert result.exit_code == 1
        assert not (owner.root / "action-sandbox").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Subprocess CLI enforces macOS-only companion executable_path")
@pytest.mark.asyncio
async def test_same_profile_two_mcp_processes_compete_for_one_request(tmp_path, binary):
    params = create(tmp_path / "alpha", "alpha", binary)
    target = dict(session="wxid_alice", instance="demo-alpha", generation=1)
    item = dict(**target, idempotency_key="concurrent", action="reply", body="fixture", source_id="5000")
    async with client(params) as first, client(params) as second:
        previews = await asyncio.gather(*(run(peer, "preview", intent=item) for peer in (first, second)))
        assert len({rec["confirmation"] for rec in previews}) == 1
        calls = [
            run(peer, "simulate", intent=item, confirmation=previews[0]["confirmation"]) for peer in (first, second) * 6
        ]
        replies = await asyncio.gather(*calls)
        assert {rec["state"] for rec in replies} <= {"applying", "simulated"}
        assert {rec["operation_id"] for rec in replies} == {previews[0]["operation_id"]}
        assert len((await run(second, "state", target=target))["items"]) == 1
        receipt = await run(first, "operation_get", target=target, idempotency_key="concurrent")
        assert receipt["state"] == "simulated" and receipt["attempts"] == 1


@pytest.mark.parametrize("after_effect", [False, True])
def test_process_exit_between_independent_commits(tmp_path, binary, sandbox, after_effect):
    import subprocess
    import sys

    from tests.messaging.test_actions import ROOM, intent

    item = intent("reply", source_id="5000")
    reviewed = sandbox.preview(item)
    program = """
import os,sys,json
from pathlib import Path
if os.name == "posix" and sys.platform != "darwin":
    import chatvault_mcp.companion.client as _cc
    _cc.executable_path = lambda p: Path(p).resolve(strict=True)
from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import Profile
from chatvault_mcp.mcp.connection import Snapshot
from chatvault_mcp.messaging.model import Intent
from chatvault_mcp.messaging.sandbox import ActionSandbox
payload=json.load(sys.stdin)
owner=Profile(Path(sys.argv[1]))
manager=ConnectionManager(owner,Path(sys.argv[2]))
snapshot=Snapshot(owner)
worker=ActionSandbox(manager,snapshot)
request=Intent.model_validate(payload["request"])
def exit_early(_):
    manager.close()
    snapshot.close()
    os._exit(73)
if payload["after"]:
    worker._observe=exit_early
    worker.simulate(request,payload["confirmation"])
else:
    _, won=worker.ledger.claim(request,payload["confirmation"])
    assert won
    exit_early(None)
raise AssertionError("Expected the worker to exit at a commit boundary")
"""
    data = {"after": after_effect, "request": item.model_dump(), "confirmation": reviewed["confirmation"]}
    completed = subprocess.run(
        [sys.executable, "-c", program, str(sandbox.profile.root), str(binary)],
        input=json.dumps(data),
        text=True,
        env=isolated_env(tmp_path),
        capture_output=True,
        timeout=45,
        cwd=tmp_path,
    )
    assert completed.returncode == 73 and "Traceback" not in completed.stderr
    assert sandbox.get(ROOM, item.idempotency_key)["state"] == "applying"
    with sandbox.workspace.open("operations", write=True) as db:
        db.execute("UPDATE operations SET started=0")
    assert sandbox.simulate(item, reviewed["confirmation"])["state"] == "unknown"
    check = sandbox.get(ROOM, item.idempotency_key, reconcile=True)
    assert check["state"] == ("simulated" if after_effect else "unknown")
    assert check["attempts"] == 1 and len(sandbox.state(ROOM)["items"]) == int(after_effect)


@pytest.mark.asyncio
async def test_profile_http_can_read_without_rehearsal_even_with_action_files(tmp_path, binary):
    from tests.companion.test_transports import call, running, session
    from chatvault_mcp.companion.profile import Profile

    root = tmp_path / "alpha"
    create(root, "alpha", binary)
    owner = Profile(root)
    with running(tmp_path, "--transport", "streamable-http", "--connection-profile", root, "--message-tools") as (
        address,
        _,
    ):
        async with session(address, owner) as (sdk, _):
            names = {t.name for t in (await sdk.list_tools()).tools}
            assert len(names) == 11 and not any(n.startswith("wechat_sandbox_") for n in names)
            assert (await call(sdk, "message_count", session="wxid_alice", type_=1))["count"] == 2
            owner.update(conversations=["wxid_bob"])
            assert (await call(sdk, "sessions"))["total"] == 1
            assert (await call(sdk, "messages", session="wxid_alice"))["code"] == "permission_denied"

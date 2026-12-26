# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Drive the installed MCP SDK over real pipes. Never use a configured server or phone."""

import asyncio
import base64
import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp import StdioServerParameters

import chatvault_mcp
from tests.companion.test_transports import isolated_env
from tests.messaging.test_action_stdio import client
from chatvault_mcp.cli import main
from chatvault_mcp.companion.profile import initialize_registered
from chatvault_mcp.demo import _make_demo_png


def cli(*args, payload=None):
    result = CliRunner().invoke(main, list(map(str, args)), input=json.dumps(payload) if payload else None)
    assert result.exit_code == 0, result.output
    assert not result.stderr
    return json.loads(result.stdout)


def entry(root, binary, actions=False):
    init = ["companion", "init-demo", "--with-media", "--profile", root, "--name", root.name]
    opts = ["companion", "client-config", "--media-tools", "--profile", root, "--companion", binary]
    if actions:
        init.append("--with-actions")
        opts.append("--action-sandbox")
    assert cli(*init)["media_tools"]
    config = cli(*opts)["mcpServers"]
    env = isolated_env(root.parent)
    env["PYTHONPATH"] = str(Path(chatvault_mcp.__file__).resolve().parents[1])
    return StdioServerParameters(**next(iter(config.values())), env=env)


async def invoke(sdk, method, **args):
    response = await sdk.call_tool("wechat_media_" + method, args)
    assert not response.isError, response.content[0].text[:150]
    data = json.loads(response.content[0].text)
    assert data["synthetic"] and not data["native_verified"] and not data["network_used"]
    assert data["schema"] == "wechat.media.jobs.v1"
    assert "/Users/" not in json.dumps(data)
    return data


@pytest.mark.skipif(sys.platform != "darwin", reason="Subprocess CLI enforces macOS-only companion executable_path")
async def test_two_live_stdio_workers_keep_overlapping_ids_and_acquisitions_separate(tmp_path, binary):
    root = tmp_path / "alpha"
    one, two = entry(root, binary), entry(tmp_path / "bravo", binary, True)
    a, b = [dict(session="wxid_alice", instance="demo-" + name, generation=1) for name in ("alpha", "bravo")]
    ref = {"source_id": "5302"}
    request = dict(method="acquire", target=a, reference=ref, idempotency_key="original")
    owner = ["companion", "media-job", "--profile", root, "--companion", binary]
    async with client(one) as alpha, client(two) as bravo:
        names = {tool.name for tool in (await alpha.list_tools()).tools}
        assert len(names) == 21
        assert {n.removeprefix("wechat_media_") for n in names if n.startswith("wechat_media_")} == {
            "search",
            "info",
            "stickers",
            "sticker_preview",
            "scan",
            "job_start",
            "job_run",
            "job_get",
            "job_cancel",
            "job_read",
        }
        assert not any("authorize" in n or "save" in n or "send" in n for n in names)
        assert len((await bravo.list_tools()).tools) == 26
        before = await invoke(alpha, "info", target=a, reference=ref)
        assert before["can_acquire"] and {v["variant"] for v in before["variants"]} == {"standard", "thumb"}
        assert (await invoke(alpha, "job_start", request=request))["code"] == "authorization_required"
        grant = cli(*owner, "authorize", payload={"request": request})
        assert grant["state"] == "authorized" and not grant["network_used"] and "permit" not in grant
        queued = await invoke(alpha, "job_start", request=request)
        key = queued["job_id"]
        assert (await invoke(bravo, "job_run", job_id=key))["code"] == "job_unavailable"
        assert (await invoke(bravo, "job_start", request={**request, "target": b}))["code"] == "authorization_required"
        assert (await invoke(alpha, "info", target=b, reference=ref))["state"] == "unavailable"
        assert (await invoke(alpha, "job_get", job_id=key))["state"] == "queued"

    async with client(one) as resumed, client(one) as another:
        results = await asyncio.gather(*(invoke(c, "job_run", job_id=key) for c in (resumed, another)))
        assert {r["state"] for r in results} == {"completed"}
        output = results[0]["items"][0]
        read = await invoke(resumed, "job_read", job_id=key, name=output["name"])
        assert base64.b64decode(read["base64"]) == _make_demo_png(48, 48)
        assert not (await invoke(resumed, "info", target=a, reference=ref))["can_acquire"]
        assert (await invoke(another, "job_cancel", job_id=key))["state"] == "completed"
        assert (await invoke(another, "stickers", target=a))["total"] == 4
        assert (await invoke(another, "sticker_preview", target=a, sticker_id="blink"))["frames"] == 2
        hits = await invoke(another, "search", login={"instance": "demo-alpha", "generation": 1}, query="checklist")
        assert {row["source"] for row in hits["results"]} == {"favorite", "chat", "file"}
        assert (await invoke(another, "scan", target=a))["code"] == "rule_unavailable"
        cli(*owner, "rule", payload={"rule": dict(target=a, file=300)})
        pending = await invoke(another, "scan", target=a)
        filejob = next(item["job_id"] for item in pending["items"] if "job_id" in item)
        assert (await invoke(resumed, "job_cancel", job_id=filejob))["state"] == "cancelled"
        replay = await invoke(another, "scan", target=a, advance=True, offset=1, limit=1)
        assert replay["items"][0]["state"] == "cancelled" and replay["has_more"]
        cli(*owner, "rule", payload={"rule": dict(target=a, note_image=2048, note_video=512)})
        automatic = await invoke(another, "scan", target=a, advance=True, offset=4, limit=2)
        assert [r["state"] for r in automatic["items"]] == ["completed", "completed"]
        assert all(r["reason"] == "" for r in automatic["items"])
    result = cli(*owner, "save", payload={"job_id": key})
    assert (Path(result["directory"]) / output["name"]).read_bytes() == _make_demo_png(48, 48)
    assert not (root / "action-sandbox").exists()
    assert not (root / "reply-queue.sqlite").exists()


@pytest.mark.parametrize("transport", ["sse", "streamable-http"])
def test_media_tools_not_on_http(transport, tmp_path, binary):
    path = tmp_path / "unconfigured"
    result = CliRunner().invoke(
        main,
        [
            "mcp",
            "--transport",
            transport,
            "--media-tools",
            "--connection-profile",
            str(path),
            "--companion",
            str(binary),
        ],
    )
    assert result.exit_code == 2 and not path.exists()


def test_unconfigured_no_implicit_store_or_companion(profile, tmp_path, binary, monkeypatch):
    def forbid(*args):
        pytest.fail("No default config, helper or service access")

    monkeypatch.setattr("chatvault_mcp.cli._load_cli_config_strict", forbid)
    monkeypatch.setattr("chatvault_mcp.companion.client.CompanionClient._start", forbid)
    args = ["--media-tools", "--companion", str(binary)]
    runner = CliRunner()
    assert runner.invoke(main, ["mcp", *args]).exit_code == 2
    for command, flag in [(["mcp"], "--connection-profile"), (["companion", "client-config"], "--profile")]:
        result = runner.invoke(main, [*command, *args, flag, str(profile.root)])
        assert result.exit_code == 1 and not (profile.root / "media-jobs").exists()
    other = initialize_registered(tmp_path / "local", "fixture", "build")
    assert cli("companion", "init-media", "--profile", other.root)["source"] == "registered"
    assert not (other.root / "media-jobs/inbox").exists()
    assert runner.invoke(main, ["companion", "init-media", "--profile", str(other.root)]).exit_code == 1

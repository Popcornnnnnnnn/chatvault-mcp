# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Run the exact owner-generated stdio command through the local SDK on isolated fixture data."""

import asyncio
import base64
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp import StdioServerParameters

import wechat_mcp
from tests.companion.test_transports import isolated_env
from tests.messaging.test_action_stdio import client
from tests.social.conftest import LOGIN
from tests.social.helpers import approve, request
from wechat_mcp.cli import main
from wechat_mcp.social.api import ACTIONS, ARCHIVE, DEMO, READ
from wechat_mcp.social.demo import ALICE, BOB, TEAM


def cli(*args, payload=None):
    result = CliRunner().invoke(main, list(map(str, args)), input=json.dumps(payload) if payload is not None else None)
    assert result.exit_code == 0, result.output
    assert not result.stderr
    return json.loads(result.stdout)


def initialize(root, *, together=False):
    flags = ["--with-actions", "--with-media"] if together else []
    info = cli("companion", "init-demo", "--profile", root, "--name", root.name, "--with-social", *flags)
    assert info["social_sandbox"] and not info["native_send"]


def config(root, binary, *opts):
    entry = cli("companion", "client-config", "--profile", root, "--companion", binary, *opts)
    assert (root / "http-token").read_text().strip() not in json.dumps(entry)
    env = isolated_env(root.parent)
    env["PYTHONPATH"] = str(Path(wechat_mcp.__file__).resolve().parents[1])
    return StdioServerParameters(**next(iter(entry["mcpServers"].values())), env=env)


async def call(sdk, method, synthetic=True, **args):
    result = await sdk.call_tool("wechat_social_" + method, args)
    assert not result.isError, result.content[0].text[:140]
    data = json.loads(result.content[0].text)
    assert data["schema"] == "wechat.social.v1" and data["synthetic"] == synthetic
    assert data["source"] == ("synthetic" if synthetic else "local_snapshot")
    assert not any(data[key] for key in ("live", "network_used", "native_verified", "external_dispatch"))
    assert data["delivery"] == "not_applicable" and "/Users/" not in result.content[0].text
    return data


async def catalog(sdk, count, expected):
    listed = (await sdk.list_tools()).tools
    assert len(listed) == count
    social = {t.name.removeprefix("wechat_social_"): t for t in listed if t.name.startswith("wechat_social_")}
    assert set(social) == set(expected)
    for item in social.values():
        assert item.description and "self" not in item.inputSchema["properties"]
    return social


async def test_registered_catalog_is_read_only_and_uses_only_bound_snapshot(registered, binary):
    profile = registered.profile
    entry = config(profile.root, binary, "--social-tools")
    async with client(entry) as sdk:
        await catalog(sdk, 21, {**READ, **ARCHIVE})
        data = await call(sdk, "search", synthetic=False, login=LOGIN.model_dump())
        assert data["sections"]["person"] == 2
        profile.update(enabled=False)
        denied = await call(sdk, "timeline", synthetic=False, login=LOGIN.model_dump())
        assert denied["state"] == "unavailable" and "items" not in denied
    assert not (profile.root / "social").exists()


async def test_default_and_read_only_synthetic_tool_catalogs(tmp_path, binary):
    root = tmp_path / "alpha"
    initialize(root)
    async with client(config(root, binary)) as plain:
        await catalog(plain, 9, {})
    login = LOGIN.model_dump()
    async with client(config(root, binary, "--social-tools")) as sdk:
        await catalog(sdk, 24, {**READ, **ARCHIVE, **DEMO})
        for method, kwargs, key in (
            ("search", {"query": "Alice"}, "sections"),
            ("profile", {"contact_id": ALICE}, "display"),
            ("tags", {}, "total"),
            ("group", {"group_id": TEAM}, "owner"),
            ("shared", {"contact_id": BOB}, "items"),
            ("requests", {}, "items"),
            ("group_code", {"group_id": TEAM}, "expires"),
            ("assets", {}, "items"),
            ("timeline", {}, "snapshot_age_seconds"),
            ("post", {"post_id": "8001"}, "comments"),
            ("favorites", {}, "items"),
            ("note", {"note_id": "9003"}, "attachments"),
            ("attachment", {"source": "note", "source_id": "9003", "revision": 1, "index": 0}, "sha256"),
        ):
            result = await call(sdk, method, login=login, **kwargs)
            assert key in result, (method, result["state"])
        saved = await call(sdk, "archive", selection={"login": login, "include_media": True})
        assert saved["state"] == "partial" and saved["missing"] == 1 and "path" not in saved
        offset = 0
        content = bytearray()
        while offset is not None:
            block = await call(sdk, "archive_read", login=login, handle=saved["handle"], offset=offset, limit=1024)
            content.extend(base64.b64decode(block["base64"]))
            offset = block["next_offset"]
        assert hashlib.sha256(content).hexdigest() == saved["sha256"]
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            assert len(json.loads(z.read("manifest.json"))["posts"]) == 3


async def test_two_stdio_accounts_and_cross_catalog_compatibility(tmp_path, binary):
    alpha, bravo = tmp_path / "alpha", tmp_path / "bravo"
    initialize(alpha, together=True)
    initialize(bravo)
    one = config(alpha, binary, "--social-sandbox", "--action-sandbox", "--media-tools")
    two = config(bravo, binary, "--social-sandbox")
    first = request("contact_remark", ALICE, text="Private alias").model_dump()
    second = {**first, "login": {"instance": "demo-bravo", "generation": 1}}
    async with client(one) as a, client(two) as b:
        tools = await catalog(a, 44, {**READ, **ARCHIVE, **DEMO, **ACTIONS})
        await catalog(b, 27, tools)
        assert set(tools["simulate"].inputSchema["required"]) == {"request", "approval"}
        assert (await call(b, "preview", request=first))["state"] == "unavailable"
        previews = await asyncio.gather(call(a, "preview", request=first), call(b, "preview", request=second))
        assert previews[0]["confirmation"] != previews[1]["confirmation"]
        assert previews[0]["preview"]["actor"] != previews[1]["preview"]["actor"]
        confirmation = approve(previews[0]).model_dump()
        refused = await call(b, "simulate", request=second, approval=confirmation)
        assert refused["code"] == "wrong_confirmation"
        result = await call(a, "simulate", request=first, approval=confirmation)
        assert result["state"] == "simulated" and result["fixture_verified"]
        assert (await call(b, "profile", login=second["login"], contact_id=ALICE))["display"] == "Alice"
        assert (await call(a, "profile", login=first["login"], contact_id=ALICE))["display"] == "Private alias"
        for method, field in (("wechat_media_stickers", "stickers"), ("wechat_sandbox_state", "items")):
            answer = await a.call_tool(method, {"target": {"session": ALICE, **first["login"]}})
            assert not answer.isError and field in json.loads(answer.content[0].text)
        assert "save" not in tools
    async with client(one) as restarted:
        loaded = await call(
            restarted, "operation_get", login=first["login"], idempotency_key=first["idempotency_key"], reconcile=True
        )
        assert loaded == result


@pytest.mark.parametrize("flag", ["--social-tools", "--social-sandbox"])
def test_disallowed_combinations_never_create_profiles(tmp_path, binary, flag):
    root = tmp_path / "missing"
    runner = CliRunner()
    for args in (
        [flag],
        [flag, "--demo"],
        [flag, "--connection-profile", str(root)],
        [flag, "--companion", str(binary), "--connection-profile", str(root), "--transport", "streamable-http"],
    ):
        assert runner.invoke(main, ["mcp", *args]).exit_code == 2
    assert not root.exists()


def test_reject_registered_sandbox_and_uninitialized_demo(registered, profile, binary):
    for bound in (registered.profile, profile):
        for args in (["mcp", "--connection-profile"], ["companion", "client-config", "--profile"]):
            result = CliRunner().invoke(main, [*args, str(bound.root), "--companion", str(binary), "--social-sandbox"])
            assert result.exit_code == 1
            assert (
                "synthetic_profile_required" if bound == registered.profile else "profile_unavailable"
            ) in result.output
            assert not (bound.root / "social").exists()

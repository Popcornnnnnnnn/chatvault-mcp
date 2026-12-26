# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from tests.companion.test_connections import publish, rows
from tests.desk.helpers import update
from tests.messaging.test_action_stdio import client
from tests.social.conftest import LOGIN
from tests.social.test_stdio import cli, config
from chatvault_mcp.cli import main
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.desk.api import READ, Local
from chatvault_mcp.desk.window import Windows
from chatvault_mcp.social.demo import ALICE, TEAM


def args(root, binary):
    return ["companion", "desk", "--profile", str(root), "--companion", str(binary)]


async def tool(sdk, method, **args):
    result = await sdk.call_tool("wechat_desktop_" + method, args)
    assert not result.isError, result.content[0].text[:90]
    data = json.loads(result.content[0].text)
    assert data["schema"] == "wechat.desktop.v1" and data["delivery"] == "not_applicable"
    assert not any(data[k] for k in ("network_used", "live", "external_dispatch", "native_verified"))
    return data


@pytest.mark.skipif(sys.platform != "darwin", reason="Subprocess CLI enforces macOS-only companion executable_path")
async def test_stdio_is_explicit_and_never_advances_reveals_or_activates(tmp_path, binary):
    root = tmp_path / "alpha"
    init = cli("companion", "init-demo", "--profile", root, "--name", "alpha", "--with-desktop")
    owner = args(root, binary)
    login = init["login"]
    payload = {"login": login}
    cli(*owner, "examples", payload=payload)
    req = {"key": "enable", "revision": 1, "change": {"kind": "enable", "row": "launch", "enabled": True}}
    preview = cli(*owner, "review", payload={**payload, "intent": req})
    decision = dict(confirmation=preview["confirmation"], approved=True)
    assert cli(*owner, "confirm", payload={**payload, "intent": req, "approval": decision})["revision"] == 2
    observed = dict(event="message", event_id="m1", sender=ALICE, peer=TEAM, occurred=1700100000, text="Checklist")
    result = cli(*owner, "observe", payload={**payload, "observation": observed})
    async with client(config(root, binary)) as plain:
        assert len((await plain.list_tools()).tools) == 9
    async with client(config(root, binary, "--desktop-tools")) as sdk:
        discovered = await sdk.call_tool("wechat_core_instances", {})
        (row,) = json.loads(discovered.content[0].text)["instances"]
        assert login == dict(instance=row["id"], generation=row["generation"])
        names = {t.name for t in (await sdk.list_tools()).tools}
        assert len(names) == 17
        assert {name.removeprefix("wechat_desktop_") for name in names if name.startswith("wechat_desktop_")} == set(
            READ
        )
        assert (await tool(sdk, "status", login=login))["enabled"] == 1
        outcome = await tool(sdk, "evaluate", login=login, message={**observed, "event_id": "other"})
        assert "preview" not in outcome and outcome["status"] == "preview"
        receipt = await tool(sdk, "receipt", login=login, operation_id=result["operation_id"])
        assert receipt["state"] == "queued" and all(row["state"] == "pending" for row in receipt["parts"])
        assert (await tool(sdk, "decisions", login=login, query="queued"))["total"] == 1
        assert (await tool(sdk, "recalls", login=login))["total"] == 3
        money = await tool(sdk, "payments", login=login)
        assert "amount_minor" not in str(money) and "totals_minor" not in money
        assert all(row == {"private": True} for row in (await tool(sdk, "notices", login=login))["items"])
        link = await tool(sdk, "route", login=login, url="https://reading.invalid/page?private=one", kind="article")
        assert link["host"] == "reading.invalid" and "private" not in str(link)
        assert (await tool(sdk, "status", login={**login, "generation": 2}))["code"] == "wrong_login"
    view = cli(*owner, "dashboard", payload=payload)
    assert view["operations"][0]["state"] == "queued" and not view["visits"]


def test_mcp_profile_flags_fail_before_side_effects(tmp_path, binary):
    root = str(tmp_path / "not-created")
    runner = CliRunner()
    for flags in (
        [],
        ["--connection-profile", root],
        ["--connection-profile", root, "--companion", str(binary), "--transport", "streamable-http"],
    ):
        assert runner.invoke(main, ["mcp", "--desktop-tools", *flags]).exit_code == 2
    assert not Path(root).exists()


def test_ambiguous_inputs_owner_only_controls_and_unreadable_policy(desk, social, profile, binary):
    cmd = args(profile.root, binary)
    for text in ('{"login":{},"login":{}}', '{"path":"/private-value"}', '{"login":42}', "{" + " " * 65536 + "}"):
        result = CliRunner().invoke(main, [*cmd, "dashboard"], input=text)
        assert result.exit_code == 2 and not result.stdout and "private-value" not in result.output
    controller = Windows([Local(social)])
    for raw in (b'{"op":"dashboard"}', b'{"op":"profiles","op":"profiles"}', b'{"op":"review","profile":"wrong"}'):
        assert json.loads(controller.answer(raw))["state"] == "unavailable"
    (profile.root / "policy.json").write_text("invalid")
    with pytest.raises(ConnectionProblem):
        desk.examples(LOGIN)
    assert not list((profile.root / "desktop").glob("*-journal"))


def initialize_copy(registered, binary):
    profile = registered.profile
    marker = profile.snapshot() / ".demo-ready.json"
    assert not marker.exists()
    import sqlite3
    from contextlib import closing

    from chatvault_mcp.reply.receipts import account_scope

    with closing(sqlite3.connect(profile.snapshot() / "decrypted/contact/contact.db")) as db:
        actor = next(i[0] for i in db.execute("SELECT username FROM contact") if account_scope(i[0]) == profile.account)
    profile.update(grants=["read", "events"], conversations=profile.policy().conversations + [actor])
    (item,) = rows(profile)
    item["conversations"].append({"id": actor, "head": 0, "events": []})
    publish(profile, item)
    flags = ["--profile", str(profile.root), "--companion", str(binary)]
    assert cli("companion", "init-desktop", *flags, "--instance", LOGIN.instance, "--generation", 1)["desktop"]
    return profile


def test_registered_copy_only_records_local_decisions(registered, binary):
    initialize_copy(registered, binary)
    local = Local(registered)
    desk = local.desk
    update(
        desk,
        "create",
        binding={"id": "test", "recipe": "test", "enabled": True},
        recipe={
            "id": "test",
            "title": "Local",
            "candidates": [{"id": "one", "parts": [{"kind": "text", "text": "Hello"}]}],
        },
    )
    result = local.run(
        "observe",
        dict(
            login=LOGIN.model_dump(),
            observation=dict(
                event="message", sender=ALICE, peer=ALICE, text="Test", event_id="hello", occurred=1711111111
            ),
        ),
    )
    assert result["status"] == "local_only" and not result["synthetic"]
    assert "operation_id" not in result
    with desk.store.open(LOGIN) as ctx:
        assert not ctx.db.execute("SELECT * FROM operations").fetchall()
        assert not ctx.db.execute("SELECT * FROM archive").fetchall()
    with pytest.raises(ConnectionProblem, match="synthetic_profile_required"):
        desk.examples(LOGIN)
    with pytest.raises(ConnectionProblem, match="synthetic_profile_required"):
        update(desk, "repeat", source=ALICE, record="anything", destination=ALICE, representation="text")


def test_registered_roster_uses_published_sequence_across_restarts(registered, binary):
    import sqlite3
    from contextlib import closing

    from chatvault_mcp.desk.api import connect
    from chatvault_mcp.social.demo import BOB

    profile = initialize_copy(registered, binary)
    (item,) = rows(profile)
    room = next(r for r in item["conversations"] if r["id"] == TEAM)
    start = room["head"]
    db_path = profile.snapshot() / "decrypted/contact/contact.db"
    update(Local(registered).desk, "settings", departures={"enabled": True})

    def refresh(sequence, member):
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DELETE FROM chatroom_member WHERE room_id=4 AND member_id=3")
            if member:
                db.execute("INSERT INTO chatroom_member(room_id,member_id) VALUES(4,3)")
        room.update(head=sequence, events=[])
        publish(profile, item)
        # A new process has no in-memory event high-water mark.
        with connect(profile.root, binary) as owner:
            return Local(owner).desk.refresh(LOGIN, TEAM)

    assert refresh(start, True)["baseline"]
    assert not refresh(start, False)["complete"]  # content changed at a fixed sequence
    assert refresh(start + 1, True)["baseline"]
    assert refresh(start + 2, False)["notices"] == 1
    assert not refresh(start, True)["complete"]  # rollback with a new reader
    assert refresh(start + 3, True)["baseline"]
    assert refresh(start + 4, False)["notices"] == 1
    with connect(profile.root, binary) as owner:
        notices = Local(owner).desk.dashboard(LOGIN)["notices"]
        assert [n["profile"] for n in notices] == [BOB, BOB]

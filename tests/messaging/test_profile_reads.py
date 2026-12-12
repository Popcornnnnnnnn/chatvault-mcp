# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""CLI and real SDK checks for the opt-in, scoped read extensions."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest
from click.testing import CliRunner
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.companion.test_transports import call, isolated_env
from wechat_mcp.cli import main
from wechat_mcp.companion.profile import initialize_demo
from wechat_mcp.db.shards import md5_table
from wechat_mcp.mcp.connection import Snapshot

ALICE = "wxid_alice"
BOB = "wxid_bob"
GROUP = "demo_team@chatroom"


def test_snapshot_actor_identity_and_redaction(tmp_path, profile, monkeypatch):
    for owner, name in [(profile, "alpha"), (initialize_demo(tmp_path / "b", "beta"), "beta")]:
        with closing(Snapshot(owner)) as snapshot:
            entries = snapshot.call("messages", ALICE)["messages"]
            assert [row["sender_wxid"] for row in entries] == [ALICE] * 3 + ["wxid_test_" + name]
            assert snapshot.call("message_count", ALICE, type_=1, sender=ALICE)["count"] == 1
            assert snapshot.call("message_count", ALICE, type_=1, sender="wxid_test_" + name)["count"] == 1
    profile.update(conversations=[BOB, GROUP])
    with closing(Snapshot(profile)) as snapshot:
        summary = snapshot.call("sessions", None, limit=1)
        assert summary["total"] == 2 and summary["has_more"]
        assert summary["sessions"][0]["username"] == GROUP and ALICE not in json.dumps(summary)
        assert snapshot.call("sessions", None, limit=1, offset=1)["sessions"][0]["username"] == BOB
        assert snapshot.call("message_count", ALICE)["code"] == "permission_denied"
        assert snapshot.call("sessions", None, unread_only=True)["count"] == 0
        monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
        rows = snapshot.call("sessions", None)
        assert rows["total"] == 1 and BOB not in json.dumps(rows)
        assert snapshot.call("message_count", BOB)["count"] == 0
        profile.update(conversations=[])
        assert not snapshot.call("sessions", None)["sessions"]


@pytest.mark.asyncio
async def test_printed_stdio_profile_reads_before_and_after_revocation(tmp_path, profile):
    folder = profile.snapshot() / "decrypted"
    large = "9007199254740993"
    with closing(sqlite3.connect(folder / "message/message_0.db")) as db, db:
        db.execute(f'UPDATE "{md5_table(ALICE)}" SET server_id=? WHERE server_id=5000', (int(large),))
        ts = db.execute(f'SELECT create_time FROM "{md5_table(ALICE)}" WHERE server_id=?', (int(large),)).fetchone()[0]
    with closing(sqlite3.connect(folder / "session/session.db")) as db:
        summary = db.execute(
            "SELECT unread_count,last_timestamp,summary FROM SessionTable WHERE username=?", (ALICE,)
        ).fetchone()
    config = CliRunner().invoke(main, ["companion", "client-config", "--profile", str(profile.root), "--message-tools"])
    assert config.exit_code == 0
    entry = next(iter(json.loads(config.output)["mcpServers"].values()))
    async with (
        stdio_client(StdioServerParameters(**entry, env=isolated_env(tmp_path))) as streams,
        ClientSession(*streams) as sdk,
    ):
        await sdk.initialize()
        tools = {t.name for t in (await sdk.list_tools()).tools}
        assert len(tools) == 11 and "wechat_core_send_text" not in tools
        unread = await call(sdk, "sessions", unread_only=True)
        assert unread["count"] == 1
        assert tuple(unread["sessions"][0][k] for k in ("unread_count", "last_timestamp", "summary")) == summary
        criteria = dict(session=ALICE, since=ts, until=ts, type_=1, sender=ALICE)
        assert (await call(sdk, "message_count", **criteria))["count"] == 1
        assert (await call(sdk, "message_count", session=ALICE, since=ts - 100, until=ts - 1))["count"] == 0
        found = await call(sdk, "search", query="Coffee", **criteria)
        assert found["matches"] == 1 and found["results"][0]["server_id_str"] == large
        assert (await call(sdk, "messages", **criteria))["messages"][0]["server_id_str"] == large
        ctx = await call(sdk, "context", session=ALICE, server_id=large, before=0, after=0)
        assert ctx["found"] and ctx["messages"][0]["server_id_str"] == large
        assert (await call(sdk, "messages", session=ALICE, limit=1, latest=True))["messages"][0][
            "server_id_str"
        ] == "5004"
        profile.update(conversations=[BOB])
        assert (await call(sdk, "message_count", session=ALICE))["code"] == "permission_denied"
        assert (await call(sdk, "sessions"))["total"] == 1


def test_privacy_exclusion_covers_direct_reads_and_counts(profile, monkeypatch):
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", ALICE)
    with closing(Snapshot(profile)) as snap:
        for name, options, result_key in (
            ("messages", {}, "messages"),
            ("search", {"query": "Coffee"}, "results"),
            ("context", {"server_id": "5000"}, "messages"),
            ("media_status", {"source_server_id": "5001"}, "resources"),
        ):
            result = snap.call(name, ALICE, **options)
            assert result.get("excluded") and not result.get(result_key)
        assert snap.call("message_count", ALICE)["count"] == 0
        assert snap.call("message_count", GROUP, sender=ALICE)["count"] == 0
        assert snap.call("message_count", GROUP)["count"] == 1


def test_privacy_count_never_materializes_message_bodies(profile, monkeypatch):
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", BOB)
    path = profile.snapshot() / "decrypted/message/message_0.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            f'INSERT INTO "{md5_table(GROUP)}" VALUES(?, ?, 1, ?, ?, ?, 2, "", "fixture", NULL, 0, 0)',
            [(i, 50000 + i, i, 1 if i % 2 else 3, 1700000000) for i in range(1000, 2100)],
        )
    with closing(Snapshot(profile)) as snap:
        assert snap.call("message_count", GROUP)["count"] == 552
        assert snap.call("message_count", GROUP, type_=1)["count"] == 551
        assert snap.call("message_count", GROUP, until=1)["count"] == 0

        def no_pages(*_args, **_kwargs):
            pytest.fail("Counts must not page or materialize message bodies")

        monkeypatch.setattr(snap.reader, "get_messages", no_pages)
        assert snap.call("message_count", GROUP, sender=ALICE, type_=1)["count"] == 551
        assert snap.call("message_count", GROUP, sender=BOB)["count"] == 0

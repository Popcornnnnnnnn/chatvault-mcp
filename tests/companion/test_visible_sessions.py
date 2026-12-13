# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import json
import os
import time

import pytest

from tests.companion.test_session_counts import fixture, prepare
from wechat_mcp.companion.visible_sessions import VisibleSessions
from wechat_mcp.maintenance.common import MaintenanceError

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX owner pipe")


@pytest.fixture
def observation(tmp_path):
    _, source, _ = fixture(tmp_path / "owner")
    cfg = prepare(tmp_path, source)
    return cfg, {
        "version": 1,
        "observed_at": int(time.time()),
        "visible_rows": 4,
        "red_badges": 1,
        "session_binding": json.loads(cfg.read_text())["session_binding"],
    }


def publish(cfg, data):
    reader, writer = os.pipe()
    with os.fdopen(writer, "wb") as out:
        out.write(json.dumps(data).encode())
    return VisibleSessions(cfg, reader)


def test_bound_sample_never_becomes_a_snapshot(observation, monkeypatch):
    from wechat_mcp.companion.session_counts import SessionCounts

    cfg, sample = observation
    observer = publish(cfg, sample)
    row = observer.read()
    assert row["scope"] == "visible_rows_only"
    assert (row["visible_rows"], row["red_badges"]) == (4, 1)
    assert not row["account_totals_verified"] and not row["native_verified"] and not row["external_dispatch"]
    assert not row.keys() & {"sessions", "unread_messages", "unread_sessions", "session_binding"}
    assert SessionCounts(cfg).read()["code"] == "awaiting_snapshot"
    monkeypatch.setattr(time, "monotonic", lambda: observer.started + 31)
    assert observer.read()["code"] == "expired_sample" and "visible_rows" not in observer.read()


@pytest.mark.parametrize(
    "override",
    [
        {"visible_rows": False},
        {"red_badges": -1},
        {"red_badges": 5},
        {"version": 2},
        {"observed_at": 0},
        {"observed_at": 10**12},
        {"session_binding": [1, 2, 3, 4]},
        {"text": "private"},
    ],
)
def test_invalid_or_foreign_observations(observation, override):
    cfg, data = observation
    with pytest.raises(MaintenanceError):
        publish(cfg, data | override)


def test_unfinished_pipe_file_and_revocation(observation):
    cfg, data = observation
    with cfg.open("rb") as f, pytest.raises(MaintenanceError, match="invalid_sample_pipe"):
        VisibleSessions(cfg, f.fileno())
    reader, writer = os.pipe()
    try:
        os.write(writer, json.dumps(data).encode())
        with pytest.raises(MaintenanceError, match="incomplete_sample"):
            VisibleSessions(cfg, reader)
    finally:
        os.close(writer)
    observer = publish(cfg, data)
    cfg.unlink()
    value = observer.read()
    assert value["code"] == "binding_changed" and "red_badges" not in value


@pytest.mark.asyncio
async def test_stdio_owner_only_pipe(observation, tmp_path):
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from tests.companion.test_transports import isolated_env

    cfg, _ = observation
    program = """
import json, os, sys, time
from pathlib import Path
from wechat_mcp.cli import main
path = Path(sys.argv[1])
binding = json.loads(path.read_text())["session_binding"]
r, w = os.pipe()
with os.fdopen(w, "w") as output:
    json.dump(dict(version=1, session_binding=binding, observed_at=int(time.time()),
                   visible_rows=4, red_badges=1), output)
main(["companion", "visible-sessions", "--config", str(path), "--sample-fd", str(r), "--stdio"])
"""
    params = StdioServerParameters(command=sys.executable, args=["-c", program, str(cfg)], env=isolated_env(tmp_path))
    diagnostic = tmp_path / "stderr"
    with diagnostic.open("w") as log:
        async with stdio_client(params, errlog=log) as st, ClientSession(*st) as client:
            caps = (await client.initialize()).capabilities
            assert not caps.resources and not caps.prompts
            (tool,) = (await client.list_tools()).tools
            assert tool.name == "wechat_visible_sessions" and tool.annotations.readOnlyHint
            assert not tool.inputSchema["properties"] and not tool.inputSchema["additionalProperties"]
            for args in [{"refresh": True}, {"config": "private override"}, {"sample_fd": 3}]:
                assert (await client.call_tool(tool.name, args)).isError
            report = (await client.call_tool(tool.name, {})).structuredContent
            assert report["visible_rows"] == 4 and report["red_badges"] == 1
            assert report == (await client.call_tool(tool.name, {})).structuredContent
            cfg.unlink()
            assert (await client.call_tool(tool.name, {})).structuredContent["code"] == "binding_changed"
    assert not any(s in diagnostic.read_text() for s in ("private", "WARNING", "ERROR", "Traceback"))

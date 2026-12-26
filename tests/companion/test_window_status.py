# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""The owner-only observer is exercised with a synthetic desktop executable."""

from __future__ import annotations

import json
import os
import shlex
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import chatvault_mcp
from tests.companion.test_transports import isolated_env
from chatvault_mcp.cli import main
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.companion.window_status import SCHEMA, TOOL, Survey
from chatvault_mcp.maintenance import diagnostics
from chatvault_mcp.maintenance.common import MaintenanceError

WINDOWS = {"standard": 1, "dialogs": 1, "other": 0, "instances_with_standard_windows": 1}
OBSERVED = {
    "state": "observed",
    "version": "1.2.3",
    "build": "123",
    "schema": SCHEMA,
    "instances": 1,
    "window_access": "observed",
    "windows": WINDOWS,
}


@pytest.fixture
def sample(tmp_path, monkeypatch):
    # Tests of the decoder and concurrency are platform-independent.
    helper = tmp_path / "wechat-desk"
    helper.write_text("synthetic")
    monkeypatch.setattr("chatvault_mcp.companion.window_status.executable_path", lambda p: p)
    monkeypatch.setattr(diagnostics, "component", lambda *args: None)

    def observe(data):
        def result(_path, *, window_status, timeout):
            assert window_status and timeout > 0
            return data if isinstance(data, bytes) else json.dumps(data).encode()

        monkeypatch.setattr(diagnostics, "component_report", result)
        return Survey(helper)

    return observe


def test_window_counts_are_never_account_routing_evidence(sample):
    for n, standard in [(0, 0), (1, 2), (2, 2)]:
        windows = dict(WINDOWS, standard=standard, dialogs=0, instances_with_standard_windows=n)
        result = sample(dict(OBSERVED, instances=n, windows=windows)).read()
        assert result["state"] == "observed" and result["instances"] == n and result["windows"] == windows
        assert result["verified_accounts"] is None
        assert all(result[key] is False for key in ("message_access", "native_send", "external_dispatch"))


@pytest.mark.parametrize(
    "changes",
    [
        {"instances": True},
        {"instances": 9},
        {"instances": 0},
        {"instances": -1},
        {"windows": dict(WINDOWS, dialogs=64)},
        {"windows": dict(WINDOWS, standard=2, instances_with_standard_windows=2)},
        {"windows": dict(WINDOWS, instances_with_standard_windows=0)},
        {"windows": None},
        {"windows": dict(WINDOWS, other=False)},
        {"window_access": "permission_required"},
        {"windows": dict(WINDOWS, title="private detail")},
        {"version": "private detail"},
        {"build": "123\nprivate detail"},
        {"schema": "other"},
        {"native_send": True},
        {"account": "private detail"},
        {"state": "ready"},
        {"verified_accounts": 2},
    ],
)
def test_malformed_counts_or_private_fields_are_never_forwarded(sample, changes):
    result = sample({**OBSERVED, **changes}).read()
    assert result["state"] == "unavailable" and result["code"] == "probe_unavailable"
    assert "windows" not in result and "instances" not in result and "private" not in json.dumps(result)


def test_denied_access_and_unstable_observations_do_not_invent_windows(sample):
    data = dict(OBSERVED, window_access="permission_required")
    del data["windows"]
    result = sample(data).read()
    assert "windows" not in result and result["window_access"] == "permission_required"
    unknown = sample({"schema": SCHEMA, "state": "unavailable", "code": "process_or_windows_changed"}).read()
    assert unknown["code"] == "process_or_windows_changed" and "instances" not in unknown
    for value in (
        b'{"state":"ok","state":"new"}',
        b"\xff",
        b" " * 4097,
        {"schema": SCHEMA, "state": "unavailable", "code": "private detail"},
    ):
        assert sample(value).read()["code"] == "probe_unavailable"


@pytest.mark.parametrize(
    "failure",
    [
        "access_changed",
        "too_many_instances",
        "unverified_instance",
        "unverified_installation",
        "probe_unavailable",
        "process_or_windows_changed",
    ],
)
def test_native_failures_carry_no_window_or_account_claim(sample, failure):
    result = sample({"schema": SCHEMA, "state": "unavailable", "code": failure}).read()
    assert result["code"] == failure and result["verified_accounts"] is None
    assert "windows" not in result and "instances" not in result


def test_untrusted_binary_and_replaced_binary_remain_distinct(sample, monkeypatch):
    handler = sample(OBSERVED)

    def reject(path):
        raise ConnectionProblem("untrusted_executable")

    monkeypatch.setattr("chatvault_mcp.companion.window_status.executable_path", reject)
    assert handler.read()["code"] == "desktop_unavailable"


def test_replacement_and_concurrent_calls_fail_closed(sample, monkeypatch, tmp_path):
    handler = sample(OBSERVED)
    started = threading.Event()
    finish = threading.Event()

    def delayed(*args, **kwargs):
        started.set()
        assert finish.wait(3)
        return json.dumps(OBSERVED).encode()

    monkeypatch.setattr(diagnostics, "component_report", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(handler.read)
        try:
            assert started.wait(2)
            assert handler.read()["code"] == "busy"
            swap = tmp_path / "replacement"
            swap.write_text("different")
            os.replace(swap, tmp_path / "wechat-desk")
        finally:
            finish.set()
        assert task.result()["code"] == "desktop_changed"
    monkeypatch.setattr(diagnostics, "component_report", lambda *a, **k: pytest.fail("executed a replacement"))
    assert handler.read()["code"] == "desktop_changed"


def test_unavailable_desktop_errors_are_bounded(sample, monkeypatch):
    handler = sample(OBSERVED)

    def failed(*args, **kwargs):
        raise MaintenanceError("private detail")

    monkeypatch.setattr(diagnostics, "component_report", failed)
    assert handler.read()["code"] == "probe_unavailable"


@pytest.fixture
def fixture_app(tmp_path):
    if os.name != "posix":
        pytest.skip("Owner executable checks require POSIX")
    helper = (tmp_path / "wechat-desk").resolve()
    info = {"product": "wechat-desk", "version": chatvault_mcp.__version__, "protocol": "1"}
    helper.write_text(f"""#!/bin/sh
set -eu
test "$#" = 1
case "$1" in
    --build-info) echo {shlex.quote(json.dumps(info))} ;;
    --window-status) echo {shlex.quote(json.dumps(OBSERVED))} ;;
    *) exit 7 ;;
esac
""")
    helper.chmod(0o700)
    return helper


def test_cli_needs_an_owner_selected_trusted_desktop(fixture_app, tmp_path):
    runner = CliRunner()
    cmd = ["companion", "window-status"]
    assert runner.invoke(main, cmd).exit_code == 2
    link = tmp_path / "link"
    link.symlink_to(fixture_app)
    for path in (link, Path("relative/wechat-desk")):
        result = runner.invoke(main, [*cmd, "--app", str(path)])
        assert result.exit_code and "untrusted_executable" in result.output
    result = runner.invoke(main, [*cmd, "--app", str(fixture_app)])
    assert result.exit_code == 0 and not result.stderr
    assert json.loads(result.stdout)["windows"] == WINDOWS
    fixture_app.chmod(0o777)
    with pytest.raises(ConnectionProblem, match="untrusted_executable"):
        Survey(fixture_app)


@pytest.mark.skipif(sys.platform != "darwin", reason="Subprocess CLI enforces macOS-only executable_path")
@pytest.mark.asyncio
async def test_real_stdio_protocol_has_one_observation_and_no_control(fixture_app, tmp_path):
    env = isolated_env(tmp_path)
    env["PYTHONPATH"] = str(Path(chatvault_mcp.__file__).resolve().parents[1])
    params = StdioServerParameters(
        command=sys.executable,
        env=env,
        args=["-m", "chatvault_mcp.cli", "companion", "window-status", "--app", str(fixture_app), "--stdio"],
    )
    diagnostic = tmp_path / "stderr"
    with diagnostic.open("w") as errors:
        async with stdio_client(params, errlog=errors) as streams, ClientSession(*streams) as session:
            hello = await session.initialize()
            assert hello.capabilities.tools is not None
            assert hello.capabilities.resources is None and hello.capabilities.prompts is None
            (tool,) = (await session.list_tools()).tools
            assert tool.name == TOOL and tool.inputSchema == {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            }
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            for name, options in [
                ("unknown_private_method", {}),
                (TOOL, {"app": "private_argument"}),
                (TOOL, {"profile": "other"}),
            ]:
                denied = await session.call_tool(name, options)
                assert denied.isError and denied.content[0].text == "invalid_observation_request"
            output = await session.call_tool(TOOL, {})
            assert not output.isError and output.structuredContent == json.loads(output.content[0].text)
            assert (
                output.structuredContent["windows"] == WINDOWS and output.structuredContent["verified_accounts"] is None
            )
    assert not any(
        word in diagnostic.read_text() for word in ("unknown_private_method", "private_argument", "WARNING", "ERROR")
    )

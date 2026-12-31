# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Exercise the real subprocess boundary with synthetic contacts and no desktop access."""

import json
import os
import shlex
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.mcp import sandbox
from chatvault_mcp.voice import command, control

ENV = "CHATVAULT_CALL_ADAPTER_CMD"
PREVIEW = ["preview", "--key", "trial", "--target", "Alice"]
STATUS = ["status", "--key", "trial"]
HANDLE = {"attempt_key": "trial", "target_id": "demo-alice"}

HELPER = r'''
import json, os, sys, time
from pathlib import Path

assert sys.argv[1:] == ["private argument", "$literal"]
req = json.load(sys.stdin)
with Path(__file__).with_suffix(".log").open("a") as log:
    print(json.dumps(req), file=log)
op = req["op"]
fault = os.environ.get("FAKE_FAULT")
if fault == op:
    print("private error", file=sys.stderr)
    print("private output")
    sys.exit(1)
if op == "matches":
    contact = dict(target_id="demo-alice", display_name="Alice")
    if fault == "changed":
        contact["display_name"] = "Other"
    print(json.dumps({"matches": [contact]}))
    sys.exit()
result = dict(attempt_key=req["attempt_key"], target_id=req["target_id"])
if op == "dial":
    if fault == "bad-json":
        sys.exit(print("private output"))
    if fault == "slow":
        time.sleep(10)
    if fault == "switched":
        result["attempt_key"] = "another"
elif op == "wait":
    result.update(ended=req["timeout"] in (None, 0), elapsed=6 if req["timeout"] == 0 else 5)
    if fault == "other-call":
        result["target_id"] = "demo-other"
    if fault == "early":
        result["elapsed"] = 4
    if fault == "bad-elapsed":
        result["elapsed"] = True
    if fault == "unconfirmed":
        result["ended"] = False
elif op == "hangup":
    result["ok"] = fault != "rejected"
    if fault == "other-hangup":
        result["attempt_key"] = "unrelated"
else:
    sys.exit(2)
if fault != "unverified":
    result["native_verified"] = True
print(json.dumps(result))
'''


@pytest.fixture
def helper(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv("FAKE_FAULT", raising=False)
    path = tmp_path / "fake helper.py"
    path.write_text("#!/usr/bin/env python3\n" + HELPER)
    path.chmod(0o700)
    cmd = shlex.join([sys.executable, str(path), "private argument", "$literal"])
    base = ["call-control", "--sandbox", str(tmp_path)]
    runner = CliRunner()

    def invoke(*args, expected=0, adapter=cmd):
        options = ["--adapter-cmd", adapter] if adapter is not None else []
        result = runner.invoke(main, [*base, *options, *args])
        assert result.exit_code == expected, result.output
        assert "private " not in result.output
        return json.loads(result.output) if not expected else result.output

    def requests():
        return [json.loads(line) for line in path.with_suffix(".log").read_text().splitlines()]

    return invoke, requests, cmd


def test_timed_call_cli_protocol_and_no_replay(helper, monkeypatch, tmp_path):
    invoke, requests, cmd = helper
    monkeypatch.setenv(ENV, cmd + " changed")
    preview = invoke(*PREVIEW, "--hangup-after", "5")
    lookup = [{"op": "matches", "target": target} for target in ("Alice", "demo-alice")]
    assert requests() == lookup
    assert preview["state"] == "queued" and not preview["native_verified"]
    assert preview["schema"] == "wechat.call.v1"
    assert preview["external_dispatch"] and not preview["simulation"]
    assert "command_hash" not in preview
    approve = ["approve", "--key", "trial", "--preview-id", preview["preview_id"]]
    assert "authorization" in invoke(*approve, expected=1)
    assert "adapter" in invoke(*approve, "--authorize-hangup-after", "5", adapter=None, expected=1)
    assert requests() == lookup
    monkeypatch.setenv(ENV, cmd)
    approve.extend(["--authorize-hangup-after", "5"])
    receipt = invoke(*approve, adapter=None)
    assert receipt["result"] == "timeout" and receipt["native_verified"]
    assert receipt["connected_seconds"] == 6
    assert receipt == invoke(*approve) == invoke(*STATUS, adapter=None)
    assert requests() == lookup * 2 + [
        {"op": "dial", **HANDLE},
        {"op": "wait", **HANDLE, "timeout": 5},
        {"op": "hangup", **HANDLE},
        {"op": "wait", **HANDLE, "timeout": 0},
    ]
    saved, = (tmp_path / "call-attempts").glob("*.json")
    assert "private argument" not in saved.read_text()


def test_mode_binding_and_unverified_peer_end(helper, monkeypatch):
    invoke, requests, cmd = helper
    synthetic = invoke(*PREVIEW, adapter=None)
    assert synthetic["schema"] == "wechat.sandbox.call.v1"
    assert synthetic["simulation"] and not synthetic["external_dispatch"]
    assert "expires_at" not in synthetic
    assert "adapter" in invoke("approve", "--key", "trial", "--preview-id", synthetic["preview_id"], expected=1)
    monkeypatch.setenv(ENV, cmd)
    monkeypatch.setenv("FAKE_FAULT", "unverified")
    preview = invoke("preview", "--key", "other", "--target", "Alice", adapter=None)
    monkeypatch.delenv(ENV)
    approve = ["approve", "--key", "other", "--preview-id", preview["preview_id"]]
    assert "adapter" in invoke(*approve, adapter=None, expected=1)
    result = invoke(*approve)
    assert result["result"] == "peer_ended" and result["native_verified"] is False
    assert [r["op"] for r in requests()] == ["matches"] * 4 + ["dial", "wait"]
    assert requests()[-1]["timeout"] is None


def test_mcp_is_synthetic_even_with_helper_in_environment(helper, monkeypatch, tmp_path):
    invoke, _, cmd = helper
    external = control.CallControl(sandbox=tmp_path, adapter=command.CommandAdapter(cmd))
    with pytest.raises(control.CallError, match="Synthetic"):
        sandbox.create_call_server(external)
    factory = Mock()
    monkeypatch.setattr(sandbox, "create_call_server", factory)
    monkeypatch.setenv(ENV, cmd)
    assert "simulation only" in invoke("mcp", expected=2)
    factory.assert_not_called()
    result = CliRunner().invoke(main, ["call-control", "--sandbox", str(tmp_path), "mcp"])
    assert result.exit_code == 0, result.output
    assert isinstance(factory.call_args.args[0].adapter, control.SyntheticAdapter)


def test_relative_adapter_cannot_be_rebound(helper, monkeypatch, tmp_path):
    invoke, requests, cmd = helper
    monkeypatch.chdir(tmp_path)
    argv = shlex.split(cmd)
    argv[1] = "fake helper.py"
    relative = shlex.join(argv)
    preview = invoke(*PREVIEW, adapter=relative)
    monkeypatch.chdir(tmp_path.parent)
    error = invoke("approve", "--key", "trial", "--preview-id", preview["preview_id"], adapter=relative, expected=1)
    assert "adapter" in error and len(requests()) == 2


@pytest.mark.skipif(os.name != "posix", reason="Executable Python shebang")
def test_path_cannot_substitute_another_executable(helper, monkeypatch, tmp_path):
    invoke, requests, cmd = helper
    argv = shlex.split(cmd)
    adapter = shlex.join(["fake helper.py", *argv[2:]])
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    preview = invoke(*PREVIEW, adapter=adapter)
    other = tmp_path / "other"
    other.mkdir()
    (other / "fake helper.py").symlink_to(argv[1])
    monkeypatch.setenv("PATH", str(other), prepend=os.pathsep)
    error = invoke("approve", "--key", "trial", "--preview-id", preview["preview_id"], adapter=adapter, expected=1)
    assert "adapter" in error and len(requests()) == 2


def test_preflight_refusals_and_expiry_during_recheck(helper, monkeypatch):
    invoke, requests, _ = helper
    assert "Invalid" in invoke(*PREVIEW, adapter="'private command", expected=2)
    monkeypatch.setenv("FAKE_FAULT", "matches")
    assert "lookup failed" in invoke(*PREVIEW, expected=1)
    assert "Unknown attempt" in invoke(*STATUS, expected=1)
    monkeypatch.delenv("FAKE_FAULT")
    preview = invoke(*PREVIEW)
    approve = ["approve", "--key", "trial", "--preview-id", preview["preview_id"]]
    monkeypatch.setenv("FAKE_FAULT", "changed")
    assert "Unverified" in invoke(*approve, expected=1)
    monkeypatch.delenv("FAKE_FAULT")
    expiry = preview["expires_at"]
    monkeypatch.setattr(control, "time", SimpleNamespace(time=Mock(side_effect=[expiry - 1, expiry, expiry + 1])))
    assert "expired" in invoke(*approve, expected=1)
    assert preview == invoke(*PREVIEW) == invoke(*STATUS)
    assert "expired" in invoke(*approve, expected=1)
    assert all(req["op"] == "matches" for req in requests())


@pytest.mark.parametrize("fault,last_op", [
    ("dial", "dial"), ("bad-json", "dial"), ("switched", "dial"), ("slow", "dial"),
    ("other-call", "wait"), ("early", "wait"), ("bad-elapsed", "wait"),
    ("rejected", "hangup"), ("other-hangup", "hangup"), ("unconfirmed", "wait"),
])
def test_uncertainty_consumes_claim_and_redacts_errors(helper, monkeypatch, fault, last_op):
    invoke, requests, _ = helper
    preview = invoke(*PREVIEW, "--hangup-after", "5")
    monkeypatch.setenv("FAKE_FAULT", fault)
    if fault == "slow":
        monkeypatch.setattr(command, "COMMAND_TIMEOUT", 1)
    approve = ["approve", "--key", "trial", "--preview-id", preview["preview_id"], "--authorize-hangup-after", "5"]
    result = invoke(*approve)
    assert result["state"] == result["result"] == "unknown"
    assert not result["native_verified"]
    assert result == invoke(*approve) == invoke(*STATUS)
    ops = [req["op"] for req in requests()]
    assert ops.count("dial") == 1 and ops[-1] == last_op
    assert ops.count("hangup") == int(fault in ("rejected", "other-hangup", "unconfirmed"))

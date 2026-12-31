# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Synthetic call handles, private receipts and isolated CLI/stdio surfaces."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from unittest.mock import Mock

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.mcp.sandbox import create_call_server
from chatvault_mcp.voice.control import CallControl, CallError, SyntheticAdapter, SyntheticCall


@pytest.fixture
def control(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    adapter = SyntheticAdapter()
    adapter.dial = Mock(wraps=adapter.dial)
    return CallControl(sandbox=tmp_path, adapter=adapter)


@pytest.mark.parametrize("target,reason", [("Sam", "Ambiguous"), ("Ali", "Unknown"), ("", "Unknown")])
def test_exact_identity_only(control, target, reason):
    with pytest.raises(CallError, match=reason):
        control.preview("key", target)
    assert not control.directory.exists()
    control.adapter.dial.assert_not_called()


def test_unique_name_cannot_hide_a_duplicate_id(control):
    control.adapter.directory = (("shared", "Alice"), ("shared", "Sam"))
    with pytest.raises(CallError, match="Unverified"):
        control.preview("key", "Alice")
    control.adapter.dial.assert_not_called()


def test_preview_required_and_target_rechecked(control):
    with pytest.raises(CallError, match="Preview required"):
        control.approve("key", "unseen")
    preview = control.preview("key", "Alice")
    assert preview["target_id"] == "demo-alice"
    assert preview["state"] == "queued" and not preview["hangup_authorized"]
    assert control.preview("key", "Alice") == control.status("key") == preview
    other = control.preview("other", "demo-sam-2")
    with pytest.raises(CallError, match="Preview ID"):
        control.approve("key", other["preview_id"])
    with pytest.raises(CallError, match="already bound"):
        control.preview("key", "demo-sam-2")
    with pytest.raises(CallError, match="already bound"):
        control.preview("key", "Alice", 5)
    control.adapter.directory = (("replacement", "Alice"),)
    with pytest.raises(CallError, match="changed"):
        control.approve("key", preview["preview_id"])
    assert control.status("key") == preview
    control.adapter.dial.assert_not_called()


def test_approval_bound_to_saved_plan(control):
    preview = control.preview("original", "Alice", 10)
    path, = control.directory.glob("*.json")
    data = json.loads(path.read_text())
    data["plan"].update(target="Sam", target_id="demo-sam-1", display_name="Sam")
    path.write_text(json.dumps(data))
    with pytest.raises(CallError, match="Preview ID mismatch"):
        control.approve("original", preview["preview_id"], authorize_hangup_after=10)
    control.adapter.dial.assert_not_called()


def test_disabled_or_missing_call_state_fails_closed(tmp_path):
    with pytest.raises(CallError, match="Synthetic adapter required"):
        CallControl(sandbox=tmp_path, adapter=Mock(synthetic=False))
    sandbox = CallControl(sandbox=tmp_path)
    with pytest.raises(CallError, match="Unknown attempt"):
        sandbox.status("missing")
    with pytest.raises(CallError, match="Invalid attempt"):
        sandbox.preview("../key", "Alice")
    assert not sandbox.directory.exists()


@pytest.mark.parametrize("seconds", [False, True, 0, -1, 3601, 1.5, "5"])
def test_timeout_requires_bounded_integer(control, seconds):
    with pytest.raises(ValueError):
        control.preview("key", "Alice", seconds)
    assert not control.directory.exists()


@pytest.mark.parametrize("requested,approved", [(1, True), (1, None), (2, 1), (None, 5)])
def test_hangup_requires_exact_separate_authorization(control, requested, approved):
    preview = control.preview("key", "Alice", requested)
    with pytest.raises(CallError, match="authorization"):
        control.approve("key", preview["preview_id"], authorize_hangup_after=approved)
    assert control.status("key") == preview
    control.adapter.dial.assert_not_called()


@pytest.mark.parametrize("seconds", [None, 1, 59, 60, 3600])
def test_authorized_timeout_and_peer_end_are_distinct(control, seconds):
    preview = control.preview("key", "demo-sam-1", seconds)
    call = SyntheticCall("demo-sam-1", "key")
    call.hang_up = Mock(wraps=call.hang_up)
    control.adapter.dial = Mock(return_value=call)
    result = control.approve("key", preview["preview_id"], authorize_hangup_after=seconds)
    timed_out = seconds is not None and seconds < 60
    assert result["hangup_authorized"] is (seconds is not None)
    assert result["connected_seconds"] == (seconds if timed_out else 60)
    assert result["result"] == ("timeout" if timed_out else "peer_ended")
    assert result["events"] == ["queued", "dialing", "connected"] + (["hangup"] if timed_out else []) + ["ended"]
    assert result["state"] == "ended" and call.ended
    assert call.hang_up.call_count == int(timed_out)
    assert control.approve("key", preview["preview_id"], authorize_hangup_after=seconds) == result
    assert control.preview("key", "demo-sam-1", seconds) == control.status("key") == result
    control.adapter.dial.assert_called_once_with("demo-sam-1", "key")


def test_concurrent_approval_and_readback_across_controllers(control, tmp_path):
    preview_id = control.preview("key", "Alice")["preview_id"]
    other = CallControl(sandbox=tmp_path, adapter=control.adapter)
    started, release = Event(), Event()

    def dial(target_id, key):
        started.set()
        release.wait(5)
        return SyntheticCall(target_id, key)

    control.adapter.dial.side_effect = dial
    with ThreadPoolExecutor() as pool:
        first = pool.submit(control.approve, "key", preview_id)
        try:
            assert started.wait(5)
            assert other.status("key")["state"] == "dialing"
            assert other.approve("key", preview_id)["state"] == "dialing"
        finally:
            release.set()
        assert first.result()["state"] == "ended"
    assert other.status("key") == other.approve("key", preview_id) == first.result()
    control.adapter.dial.assert_called_once()


def test_interrupted_dial_is_not_reclaimed(control, tmp_path):
    preview_id = control.preview("key", "Alice")["preview_id"]
    control.adapter.dial.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        control.approve("key", preview_id)
    restarted = CallControl(sandbox=tmp_path, adapter=control.adapter)
    assert restarted.approve("key", preview_id)["state"] == "dialing"
    control.adapter.dial.assert_called_once()


@pytest.mark.parametrize("fault", ["early", "switched", "unconfirmed", "error"])
def test_no_blind_hangup_or_false_success(control, fault):
    preview_id = control.preview("key", "Alice", 5)["preview_id"]
    call = SyntheticCall("demo-alice", "key")

    observed = []

    def wait(timeout):
        observed.append(control.status("key")["state"])
        if fault == "error":
            raise RuntimeError("private detail")
        if fault == "switched":
            call.attempt_key = "unrelated"
        call.elapsed = 4 if fault == "early" else 5
        return False

    call.wait_for_end = wait
    call.hang_up = Mock()
    control.adapter.dial = Mock(return_value=call)
    result = control.approve("key", preview_id, authorize_hangup_after=5)
    assert result["state"] == result["result"] == "unknown"
    assert observed == (["connected", "hangup"] if fault == "unconfirmed" else ["connected"])
    assert "private detail" not in str(result)
    assert control.approve("key", preview_id, authorize_hangup_after=5) == result
    control.adapter.dial.assert_called_once()
    assert call.hang_up.call_count == int(fault == "unconfirmed")


async def test_opt_in_mcp_preview_cli_approval_and_status(control, tmp_path):
    runner = CliRunner()
    assert runner.invoke(main, ["call-control", "preview", "--key", "k", "--target", "Alice"]).exit_code == 2
    assert not control.directory.exists()
    server = create_call_server(control)
    tools = {tool.name: tool for tool in await server.list_tools()}
    preview, status = "wechat_sandbox_call_preview", "wechat_sandbox_call_status"
    assert set(tools) == {preview, status}
    assert tools[status].annotations.readOnlyHint and not tools[preview].annotations.readOnlyHint
    args = {"attempt_key": "k", "target": "Alice", "hangup_after": 7}
    _, queued = await server.call_tool(preview, args)
    assert queued["state"] == "queued"
    cli = ["call-control", "--sandbox", str(tmp_path)]
    approve = [*cli, "approve", "--key", "k", "--preview-id", queued["preview_id"]]
    assert runner.invoke(main, approve).exit_code == 1
    approved = runner.invoke(main, [*approve, "--authorize-hangup-after", "7"])
    assert approved.exit_code == 0, approved.output
    _, result = await server.call_tool(status, {"attempt_key": "k"})
    assert result == json.loads(approved.output)
    assert result["result"] == "timeout"
    for receipt in (queued, result):
        assert receipt["simulation"] is True
        assert receipt["external_dispatch"] is receipt["native_verified"] is False

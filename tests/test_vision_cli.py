# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Exercise the CLI without screen access, accounts, a compiler or a network."""

import json
import os
from pathlib import Path
import sys

from click.testing import CliRunner
import pytest

from chatvault_mcp import cli, update
from chatvault_mcp.vision import runtime


def box(text, y, side="left"):
    return {"x": 0.1, "y": y, "width": 0.2, "height": 0.04, "text": text, "side": side, "confidence": 0.6}


def frame(*boxes):
    return {"status": "ok", "boxes": list(boxes), "frame_hash": "private-frame"}


@pytest.fixture
def probe(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.sys, "platform", "darwin")
    monkeypatch.setattr(runtime.platform, "mac_ver", lambda: ("14.0", "", ""))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(runtime, "_helper", lambda cache: cache / "synthetic")
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: pytest.fail("Unexpected DB access"))
    assert "vision" in update.SKIP_SUBCOMMANDS
    commands = []

    def run(payloads, *args, code=0):
        def stream(command, timeout):
            commands.append(command[1:])
            yield from payloads

        monkeypatch.setattr(runtime, "_stream", stream)
        monkeypatch.setattr(runtime, "run_helper", lambda cmd, timeout: next(stream(cmd, timeout)))
        result = CliRunner().invoke(cli.main, ["vision", *args])
        assert result.exit_code == code, result.exception
        assert "private-frame" not in result.output
        return [json.loads(line) for line in result.output.splitlines()], commands[-1]

    return run


def test_once_is_redacted_without_state_or_db(probe, tmp_path):
    rows, flags = probe([frame(box("synthetic line", 0.1))])
    assert flags == ["--ocr"]
    assert rows[0]["schema_version"] == 1
    assert rows[0]["status"] == "updated" and rows[0]["resynced"]
    assert rows[0]["messages"] == [{"sender": "peer", "confidence": 0.6, "low_confidence": True}]
    assert "synthetic line" not in str(rows)
    assert all(p.stat().st_size == 0 for p in tmp_path.rglob("*") if p.is_file())


def test_watch_preserves_empty_baseline_and_distinct_appends(probe):
    a, b = box("first", 0.1), box("reply", 0.4, "right")
    rows, flags = probe(
        [frame(a), {"status": "unchanged"}, frame(), frame(a, b), frame(a, b, box("reply", 0.7, "right")), frame(a)],
        "--watch",
        "--interval",
        "3",
        "--max-polls",
        "6",
        "--window-id",
        "42",
        "--viewport",
        "0.2",
        "0.1",
        "0.9",
        "0.8",
        "--show-text",
    )
    assert flags == [
        "--ocr",
        "--watch",
        "--interval-ms",
        "3000",
        "--max-polls",
        "6",
        "--window-id",
        "42",
        "--viewport",
        "0.2,0.1,0.9,0.8",
        "--show-text",
    ]
    assert [row["poll"] for row in rows] == list(range(1, 7))
    assert [row["status"] for row in rows] == ["updated", "unchanged", "empty", "updated", "updated", "updated"]
    assert [[m["text"] for m in row["messages"]] for row in rows] == [
        ["first"],
        [],
        [],
        ["reply"],
        ["reply"],
        [],
    ]
    assert rows[3]["messages"][0]["sender"] == "self"
    assert not rows[3]["resynced"] and rows[5]["resynced"]


def test_diagnostics_redact_unknown_fields_and_do_not_request_permission(probe):
    rows, flags = probe([{"screen_recording": False}], "--check", code=1)
    assert flags == ["--check-permission"]
    assert rows[0]["reason"] == "permission_denied" and "System Settings" in rows[0]["hint"]
    rows, flags = probe([{"screen_recording": True}], "--check")
    assert rows == [{"schema_version": 1, "status": "ready", "screen_recording": True}]
    window = {"window_id": 42, "width_pt": 700, "height_pt": 500}
    rows, flags = probe([{"status": "ok", "windows": [{**window, "title": "private"}]}], "--list-windows")
    assert flags == ["--list-windows"]
    assert rows[0]["windows"] == [window]


@pytest.mark.parametrize(
    "payload,reason",
    [
        ({"status": "permission_denied"}, "permission_denied"),
        ({"status": "window_not_found"}, "window_not_found"),
        ({"status": "black_screen"}, "black_screen"),
        ({"status": "private"}, "helper_failed"),
        (frame({"text": "private"}), "helper_failed"),
    ],
)
def test_capture_failure_is_safe_json(probe, payload, reason):
    rows, _ = probe([{**payload, "error": "private"}], "--once", code=1)
    assert rows[0]["reason"] == reason and "private" not in str(rows)


def test_watch_does_not_silently_succeed_on_early_eof(probe):
    rows, flags = probe([frame()], "--watch", code=1)
    assert flags[-2:] == ["--max-polls", "0"]
    assert rows[-1]["reason"] == "helper_failed"


def test_help_unsupported_platform_and_invalid_options_are_lazy(monkeypatch):
    monkeypatch.setattr(runtime.sys, "platform", "linux")
    monkeypatch.setattr(runtime, "_helper", lambda cache: pytest.fail("Unexpected Swift invocation"))
    runner = CliRunner()
    assert runner.invoke(cli.main, ["vision", "--help"]).exit_code == 0
    for args in (
        ["--once", "--watch"],
        ["--check", "--show-text"],
        ["--max-polls", "3"],
        ["--watch", "--interval", "0"],
        ["--viewport", "0", "0", "nan", "1"],
    ):
        assert runner.invoke(cli.main, ["vision", *args]).exit_code == 2
    result = runner.invoke(cli.main, ["vision"])
    assert result.exit_code == 1 and json.loads(result.output)["reason"] == "unsupported_platform"


@pytest.mark.skipif(os.name != "posix", reason="Swift helper streams over POSIX pipes")
def test_helper_pipe_nonzero_error_and_invalid_output_do_not_leak(tmp_path, monkeypatch):
    # Use a real process for the JSON pipe, including nonzero exits, stderr and malformed output.
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(runtime.sys, "platform", "darwin")
    monkeypatch.setattr(runtime.platform, "mac_ver", lambda: ("14.0", "", ""))
    script = tmp_path / "synthetic.py"
    original = runtime._stream
    monkeypatch.setattr(runtime, "_helper", lambda cache: Path(sys.executable))
    monkeypatch.setattr(runtime, "_stream", lambda cmd, timeout: original([cmd[0], str(script)], timeout))
    for data, reason in [('{"status":"permission_denied"}', "permission_denied"), ("private", "helper_failed")]:
        script.write_text(f"import sys\nprint('private', file=sys.stderr)\nprint({data!r})\nsys.exit(2)\n")
        result = CliRunner().invoke(cli.main, ["vision", "--once"])
        assert result.exit_code == 1 and "private" not in result.output
        assert json.loads(result.output)["reason"] == reason


def test_watch_holds_lock_until_interrupted_and_releases_on_exit(monkeypatch, tmp_path, probe):
    lock_path = tmp_path / "Library" / "Caches" / "chatvault-mcp" / "vision" / "capture"

    def interrupted(command, timeout):
        with pytest.raises(runtime.CaptureBusyError):
            with runtime.CaptureLock(lock_path):
                pytest.fail("A second capture acquired the lock")
        yield frame()
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime, "_stream", interrupted)
    result = CliRunner().invoke(cli.main, ["vision", "--watch"])
    assert result.exit_code == 130 and json.loads(result.output)["status"] == "empty"
    rows, _ = probe([frame()], "--once")
    assert rows[0]["status"] == "empty"


@pytest.mark.skipif(os.name != "posix", reason="Swift toolchain requires POSIX")
def test_helper_compilation_is_local_cached_and_versioned(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(runtime, "__file__", str(tmp_path / "runtime.py"))
    source = tmp_path / "sck_ocr_probe.swift"
    source.write_text("// synthetic")
    calls = []

    def compile_probe(command, **kwargs):
        calls.append(command[0])
        if command[0] == "/usr/bin/swiftc":
            assert str(source) in command
            Path(command[-1]).write_text("synthetic")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runtime.subprocess, "run", compile_probe)
    monkeypatch.setattr(runtime.platform, "machine", lambda: "test")
    first = runtime._helper(tmp_path)
    assert first.stat().st_mode & 0o777 == 0o700
    assert runtime._helper(tmp_path) == first
    assert calls == ["/usr/bin/xcode-select", "/usr/bin/swiftc"]
    source.write_text("// changed")
    assert runtime._helper(tmp_path) != first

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


def test_offline_reconciliation_is_isolated_redacted_and_repeatable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: pytest.fail("Unexpected DB access"))
    monkeypatch.setattr(runtime, "run_vision", lambda *args: pytest.fail("Unexpected capture"))
    perceived = tmp_path / "perceived.jsonl"
    existing = tmp_path / "existing.jsonl"
    common = {"session": "private-chat", "sender": "peer", "text": "Private line"}
    snapshot = {**common, "message_id": "private-id", "timestamp": 1000}
    existing.write_text(json.dumps(snapshot) + "\n" + json.dumps(snapshot), encoding="utf-8")
    event = {**common, "observed_at": 1001, "confidence": 0.75}
    rows = [
        {**event, "session": "other-chat"},
        {**event, "observed_at": 1002, "confidence": 0.2},
        {**event, "text": "  private   LINE ", "confidence": 0.6},
        {**event, "observed_at": 1000, "text": "Different private line"},
        {**event, "sender": "self", "confidence": 0.4},
        {**event, "observed_at": 1400},
        {**event, "session": "other-chat", "observed_at": 1010},
    ]
    perceived.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    for path in (perceived, existing):
        path.chmod(0o644)

    def files():
        return {p: (p.read_bytes(), p.stat().st_mode) for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    args = ["vision", "--reconcile", str(perceived), str(existing)]
    first = CliRunner().invoke(cli.main, args)
    assert first.exit_code == 0, first.output
    assert first.output == CliRunner().invoke(cli.main, args).output
    assert files() == before
    assert "private" not in first.output.lower() and "other-chat" not in first.output
    result = json.loads(first.output)
    assert result["schema_version"] == 1 and result["status"] == "preview"
    assert result["counts"] == {"matched": 1, "new": 3, "duplicate": 2, "conflict": 1}
    candidates = result["candidates"]
    assert [c["perceived_line"] for c in candidates] == list(range(1, 8))
    assert [c["status"] for c in candidates] == [
        "new", "duplicate", "matched", "conflict", "new", "new", "duplicate",
    ]
    assert [c.get("existing_line") for c in candidates] == [None, None, 1, 1, None, None, None]
    assert [c.get("duplicate_of") for c in candidates] == [None, 3, None, None, None, None, 1]
    assert [c["confidence"] for c in candidates] == [r["confidence"] for r in rows]
    assert [c["low_confidence"] for c in candidates] == [False, True, True, False, True, False, False]


def test_preview_repeated_text_preserves_distinct_snapshot_occurrences(tmp_path):
    perceived, existing = tmp_path / "events", tmp_path / "snapshot"
    common = {"session": "sample", "sender": "self", "text": "hello"}
    perceived.write_text((json.dumps({**common, "observed_at": 1000, "confidence": 1}) + "\n") * 3)
    existing.write_text("\n".join(
        json.dumps({**common, "message_id": key, "timestamp": ts})
        for key, ts in [("far", 700), ("near", 1001)]
    ))
    result = CliRunner().invoke(cli.main, ["vision", "--reconcile", str(perceived), str(existing)])
    assert result.exit_code == 0
    rows = json.loads(result.output)["candidates"]
    assert [c.get("existing_line") for c in rows] == [2, 1, None]
    assert rows[-1]["duplicate_of"] == 2


@pytest.mark.parametrize("bad", [
    b"private-invalid", b"\xff", b"[]", b'{"session":"private"}',
    b'{"session":"a","sender":"peer","text":"private","observed_at":1,"confidence":NaN}',
    b'{"session":"a","sender":"peer","text":"private","observed_at":1,"confidence":1.1}',
    b'{"session":" ","sender":"peer","text":"private","observed_at":1,"confidence":1}',
    b'{"session":"a","session":"b","sender":"peer","text":"private","observed_at":1,"confidence":1}',
    br'{"session":"a","sender":"peer","text":"\ud800","observed_at":1,"confidence":1}',
])
def test_preview_rejects_invalid_inputs_without_partial_output_or_diagnostics(tmp_path, bad):
    perceived, existing = tmp_path / "private-events", tmp_path / "private-snapshot"
    existing.touch()
    perceived.write_bytes(b'{"session":"a","sender":"peer","text":"private","observed_at":1,"confidence":1}\n' + bad)
    args = ["vision", "--reconcile", str(perceived), str(existing)]
    result = CliRunner().invoke(cli.main, args)
    assert result.exit_code == 1 and "private" not in result.output
    error = json.loads(result.output)
    assert error["reason"] == "invalid_perceived" and "candidates" not in error


def test_preview_snapshot_identity_is_scoped_to_session(tmp_path):
    perceived, existing = tmp_path / "events", tmp_path / "private-snapshot"
    perceived.touch()
    row = {"session": "a", "message_id": "private-id", "sender": "self", "text": "hello", "timestamp": 10}
    args = ["vision", "--reconcile", str(perceived), str(existing)]
    for session in (None, "a", "b"):
        if session:
            existing.write_text(json.dumps(row) + "\n" + json.dumps({**row, "session": session, "text": "other"}))
        result = CliRunner().invoke(cli.main, args)
        assert "private" not in result.output
        if session == "b":
            assert result.exit_code == 0 and json.loads(result.output)["candidates"] == []
        else:
            assert result.exit_code == 1 and json.loads(result.output)["reason"] == "invalid_existing"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="Requires POSIX access checks")
def test_preview_unreadable_input_never_echoes_path(tmp_path):
    path = tmp_path / "private-name"
    path.touch(mode=0)
    result = CliRunner().invoke(cli.main, ["vision", "--reconcile", str(path), str(path)])
    assert result.exit_code == 1 and "private" not in result.output
    assert json.loads(result.output)["reason"] == "invalid_perceived"


def test_preview_cannot_mix_capture_options_or_omit_inputs():
    runner = CliRunner()
    for extra in (["--watch"], ["--show-text"], ["--window-id", "1"], ["--interval", "1"], ["--check"]):
        assert runner.invoke(cli.main, ["vision", "--reconcile", "a", "b", *extra]).exit_code == 2
    assert runner.invoke(cli.main, ["vision", "--reconcile", "a"]).exit_code == 2
    assert runner.invoke(cli.main, ["vision", "--poll-session", "sample"]).exit_code == 2
    assert runner.invoke(
        cli.main, ["vision", "--poll-session", "sample", "--reconcile", "a", "b", "--watch"]
    ).exit_code == 2


def _poll_record(*, poll=1, observed_at=1001.0, status="updated", messages=(), resynced=True):
    return {
        "schema_version": 1,
        "status": status,
        "poll": poll,
        "observed_at": observed_at,
        "resynced": resynced,
        "messages": list(messages),
    }


def _poll_message(text, *, sender="peer", confidence=0.9, low_confidence=False):
    return {"sender": sender, "confidence": confidence, "low_confidence": low_confidence, "text": text}


def test_poll_reconciliation_expands_multipoll_with_source_references(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: pytest.fail("Unexpected DB access"))
    monkeypatch.setattr(runtime, "run_vision", lambda *args: pytest.fail("Unexpected capture"))
    polls = tmp_path / "private-polls.jsonl"
    existing = tmp_path / "private-existing.jsonl"
    snapshot = [
        {"session": "private-session", "message_id": "private-m1", "sender": "peer", "text": "Ready?", "timestamp": 1000},
        {"session": "private-session", "message_id": "private-m2", "sender": "peer", "text": "Room 8", "timestamp": 1004},
    ]
    existing.write_text("\n".join(map(json.dumps, snapshot)), encoding="utf-8")
    poll_rows = [
        _poll_record(poll=1, observed_at=1001, resynced=True, messages=[
            _poll_message("Ready?", confidence=0.93),
            _poll_message("Private aside", confidence=0.6, low_confidence=True),
        ]),
        _poll_record(poll=2, observed_at=1002, status="unchanged", resynced=False),
        _poll_record(poll=3, observed_at=1002, resynced=False, messages=[
            _poll_message("  ready?  ", confidence=0.89),
            _poll_message("Private reply", sender="self", confidence=0.4, low_confidence=True),
        ]),
        _poll_record(poll=4, observed_at=1004, resynced=False, messages=[
            _poll_message("Room 9", confidence=0.95),
        ]),
        _poll_record(poll=5, observed_at=1005, status="empty", resynced=False),
        _poll_record(poll=6, observed_at=1005, resynced=False, messages=[
            _poll_message("  private   reply ", sender="self", confidence=0.88),
        ]),
    ]
    polls.write_text("\n".join(map(json.dumps, poll_rows)), encoding="utf-8")
    for path in (polls, existing):
        path.chmod(0o644)

    def files():
        return {p: (p.read_bytes(), p.stat().st_mode) for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    args = ["vision", "--poll-session", "private-session", "--reconcile", str(polls), str(existing)]
    first = CliRunner().invoke(cli.main, args)
    assert first.exit_code == 0, first.output
    assert first.output == CliRunner().invoke(cli.main, args).output
    assert files() == before
    for private in (
        "Ready", "Room", "Private", "private-session", "private-m1", "private-m2",
        str(tmp_path), polls.name, existing.name,
    ):
        assert private.lower() not in first.output.lower()
    result = json.loads(first.output)
    assert result["schema_version"] == 1 and result["status"] == "preview"
    assert result["counts"] == {"matched": 1, "new": 2, "duplicate": 2, "conflict": 1}
    candidates = result["candidates"]
    assert [(c["poll_line"], c["poll_message"]) for c in candidates] == [
        (1, 1), (1, 2), (3, 1), (3, 2), (4, 1), (6, 1),
    ]
    assert [c["status"] for c in candidates] == [
        "matched", "new", "duplicate", "new", "conflict", "duplicate",
    ]
    assert candidates[0]["existing_line"] == 1
    assert candidates[1]["confidence"] == 0.6 and candidates[1]["low_confidence"] is True
    assert candidates[2]["duplicate_of"] == {"poll_line": 1, "poll_message": 1}
    assert candidates[3]["confidence"] == 0.4 and candidates[3]["low_confidence"] is True
    assert candidates[4]["existing_line"] == 2
    assert candidates[5]["duplicate_of"] == {"poll_line": 3, "poll_message": 2}
    assert all("perceived_line" not in candidate for candidate in candidates)


def test_poll_session_rejects_blank_label_without_leaks(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: pytest.fail("Unexpected DB access"))
    monkeypatch.setattr(runtime, "run_vision", lambda *args: pytest.fail("Unexpected capture"))
    polls = tmp_path / "private-polls.jsonl"
    existing = tmp_path / "private-existing.jsonl"
    polls.touch()
    existing.touch()
    for label in ("", "   ", "\t"):
        result = CliRunner().invoke(
            cli.main,
            ["vision", "--poll-session", label, "--reconcile", str(polls), str(existing)],
        )
        assert result.exit_code == 1 and "private" not in result.output.lower()
        assert json.loads(result.output)["reason"] == "invalid_perceived"


def test_poll_reconciliation_rejects_redacted_poll_without_leaks(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: pytest.fail("Unexpected DB access"))
    monkeypatch.setattr(runtime, "run_vision", lambda *args: pytest.fail("Unexpected capture"))
    polls = tmp_path / "private-polls.jsonl"
    existing = tmp_path / "private-existing.jsonl"
    existing.touch()
    redacted = _poll_record(messages=[
        {"sender": "peer", "confidence": 0.9, "low_confidence": False},
    ])
    polls.write_text(json.dumps(redacted), encoding="utf-8")
    result = CliRunner().invoke(
        cli.main,
        ["vision", "--poll-session", "private-session", "--reconcile", str(polls), str(existing)],
    )
    assert result.exit_code == 1 and "private" not in result.output.lower()
    error = json.loads(result.output)
    assert error["reason"] == "invalid_perceived" and "candidates" not in error


@pytest.mark.parametrize("bad", [
    b"private-invalid",
    b"\xff",
    b"[]",
    b"{\"schema_version\":1,\"status\":\"updated\",\"poll\":1,\"observed_at\":1,\"resynced\":true,\"messages\":[]",
    json.dumps({**_poll_record(), "schema_version": 2}).encode(),
    json.dumps({**_poll_record(), "schema_version": True}).encode(),
    json.dumps({**_poll_record(), "schema_version": 1.0}).encode(),
    json.dumps({**_poll_record(status="error")}).encode(),
    json.dumps({**_poll_record(poll=0)}).encode(),
    json.dumps({**_poll_record(observed_at=-1)}).encode(),
    json.dumps({**_poll_record(resynced="false")}).encode(),
    json.dumps({**_poll_record(status="empty", messages=[_poll_message("private")])}).encode(),
    json.dumps({**_poll_record(messages=[_poll_message("private", confidence=1.1)])}).encode(),
    json.dumps({**_poll_record(messages=[_poll_message("private", confidence=float("nan"))])}).encode(),
    json.dumps({**_poll_record(messages=[_poll_message(" ")])}).encode(),
    json.dumps({**_poll_record(messages=[_poll_message("private", sender="other")])}).encode(),
    json.dumps({**_poll_record(), "private": "field"}).encode(),
    b'{"schema_version":1,"schema_version":1,"status":"updated","poll":1,"observed_at":1,"resynced":true,"messages":[]}',
    br'{"schema_version":1,"status":"updated","poll":1,"observed_at":1,"resynced":true,"messages":[{"sender":"peer","confidence":1,"low_confidence":false,"text":"\ud800"}]}',
])
def test_poll_reconciliation_rejects_malformed_polls_without_partial_output(tmp_path, monkeypatch, bad):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: pytest.fail("Unexpected DB access"))
    monkeypatch.setattr(runtime, "run_vision", lambda *args: pytest.fail("Unexpected capture"))
    polls = tmp_path / "private-polls.jsonl"
    existing = tmp_path / "private-existing.jsonl"
    existing.touch()
    valid = json.dumps(_poll_record(messages=[_poll_message("private")])).encode()
    polls.write_bytes(valid + b"\n" + bad)
    result = CliRunner().invoke(
        cli.main,
        ["vision", "--poll-session", "private-session", "--reconcile", str(polls), str(existing)],
    )
    assert result.exit_code == 1 and "private" not in result.output.lower()
    error = json.loads(result.output)
    assert error["reason"] == "invalid_perceived" and "candidates" not in error


@pytest.mark.parametrize("mode", ["bytes", "lines", "expanded"])
def test_poll_reconciliation_enforces_file_and_expansion_limits(tmp_path, monkeypatch, mode):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: pytest.fail("Unexpected DB access"))
    monkeypatch.setattr(runtime, "run_vision", lambda *args: pytest.fail("Unexpected capture"))
    polls = tmp_path / "private-polls.jsonl"
    existing = tmp_path / "private-existing.jsonl"
    existing.touch()
    if mode == "bytes":
        polls.write_bytes(b" " * (8 * 1024 * 1024 + 1))
    elif mode == "lines":
        line = json.dumps(_poll_record(status="unchanged", resynced=False)).encode()
        polls.write_bytes((line + b"\n") * 10_001)
    else:
        messages = [_poll_message(f"line {index}") for index in range(10_001)]
        polls.write_text(json.dumps(_poll_record(messages=messages)), encoding="utf-8")
    result = CliRunner().invoke(
        cli.main,
        ["vision", "--poll-session", "private-session", "--reconcile", str(polls), str(existing)],
    )
    assert result.exit_code == 1 and "private" not in result.output.lower()
    assert json.loads(result.output)["reason"] == "invalid_perceived"

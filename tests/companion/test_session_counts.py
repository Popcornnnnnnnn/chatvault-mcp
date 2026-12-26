# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import timedelta
import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest
from click.testing import CliRunner
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.companion.test_transports import isolated_env
from chatvault_mcp.cli import main
from chatvault_mcp.crypto.sync import _write_syncstate

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX snapshot permissions and shared locks")
TOOL = "wechat_session_counts"


def fixture(folder: Path, counts=(0, 3, 1)):
    folder.mkdir(mode=0o700)
    db = folder / "db_storage"
    out = folder / "decrypted"
    for base in db, out:
        base.mkdir(mode=0o700)
        (base / "session").mkdir(mode=0o700)
    src = db / "session/session.db"
    src.write_bytes(b"no plaintext or keys required")
    src.chmod(0o600)
    dest = out / "session/session.db"
    with closing(sqlite3.connect(dest)) as con, con:
        con.execute("CREATE TABLE SessionTable(unread_count INTEGER, summary TEXT)")
        con.executemany("INSERT INTO SessionTable VALUES(?, 'private preview')", [(n,) for n in counts])
    dest.chmod(0o600)
    dest.with_name(".session.db.lock").touch(mode=0o600)
    _write_syncstate(dest, src.stat(), b"S" * 16)
    cfg = folder / "private.json"
    cfg.write_text(json.dumps({"db_dir": str(db), "decrypted_dir": str(out)}))
    cfg.chmod(0o600)
    return cfg, src, dest


def test_cli_aggregate_only_and_explicit_selection(tmp_path):
    cfg, src, dest = fixture(tmp_path / "left")
    runner = CliRunner()
    cmd = ["companion", "session-counts"]
    assert runner.invoke(main, cmd).exit_code == 2
    before = {p: p.stat().st_ctime_ns for p in cfg.parent.rglob("*")}
    call = runner.invoke(main, [*cmd, "--config", str(cfg)])
    assert call.exit_code == 0, call.output
    assert json.loads(call.stdout) == {
        "schema": "wechat.session-counts.v1",
        "state": "observed",
        "sessions": 3,
        "unread_sessions": 2,
        "unread_messages": 4,
        "snapshot_at": dest.stat().st_mtime_ns // 10**9,
        "native_verified": False,
        "external_dispatch": False,
    }
    assert {p: p.stat().st_ctime_ns for p in cfg.parent.rglob("*")} == before
    assert src.is_file()


@asynccontextmanager
async def serve(cfg, stderr):
    params = StdioServerParameters(
        command=sys.executable,
        env=isolated_env(cfg.parent),
        args=["-m", "chatvault_mcp.cli", "companion", "session-counts", "--config", str(cfg), "--stdio"],
    )
    async with (
        stdio_client(params, errlog=stderr) as streams,
        ClientSession(*streams, read_timeout_seconds=timedelta(seconds=20)) as session,
    ):
        cap = (await session.initialize()).capabilities
        assert cap.resources is None and cap.prompts is None
        (tool,) = (await session.list_tools()).tools
        assert tool.name == TOOL and tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
        assert tool.inputSchema == {"type": "object", "properties": {}, "additionalProperties": False}
        yield session


@pytest.mark.asyncio
async def test_two_readers_never_switch_sources_or_accept_paths(tmp_path):
    a, *_ = fixture(tmp_path / "left")
    b, *_ = fixture(tmp_path / "right", [7, 0])
    left_diag = tmp_path / "left.stderr"
    right_diag = tmp_path / "right.stderr"

    async def get(session):
        reply = await session.call_tool(TOOL, {})
        assert not reply.isError and reply.structuredContent == json.loads(reply.content[0].text)
        return reply.structuredContent

    with left_diag.open("w") as left_log, right_diag.open("w") as right_log:
        async with serve(a, left_log) as left, serve(b, right_log) as right:
            one, two = await asyncio.gather(get(left), get(right))
            assert [one["unread_messages"], two["unread_messages"]] == [4, 7]
            denied = await left.call_tool(TOOL, {"path": "private override"})
            assert denied.isError and denied.content[0].text == "invalid_observation_request"
            a.write_bytes(b.read_bytes())
            changed = await get(left)
            assert changed["code"] == "config_changed" and "sessions" not in changed
            assert await get(right) == two
    combined_diag = left_diag.read_text() + right_diag.read_text()
    assert not any(s in combined_diag for s in ("private", "WARNING", "ERROR", "Traceback"))


def test_no_fallback_to_default_or_crossed_receipt(tmp_path, monkeypatch):
    from chatvault_mcp.companion.session_counts import SessionCounts

    left, src, dest = fixture(tmp_path / "first")
    right, *_ = fixture(tmp_path / "second", (29,))
    other = json.loads(right.read_text())
    other["decrypted_dir"] = str(dest.parents[1])
    right.write_text(json.dumps(other))
    assert SessionCounts(right).read()["code"] == "snapshot_mismatch"
    reader = SessionCounts(left)
    monkeypatch.setenv("WECHAT_EXCLUDED_GROUPS", "restricted")
    assert reader.read()["code"] == "privacy_filter_required"
    monkeypatch.delenv("WECHAT_EXCLUDED_GROUPS")
    monkeypatch.setenv("WECHAT_DB_DIR", str(src.parents[1]))
    assert reader.read()["code"] == "ambiguous_source"
    monkeypatch.delenv("WECHAT_DB_DIR")
    cmd = ["companion", "session-counts", "--config", str(left)]
    runner = CliRunner()
    result = runner.invoke(main, ["--config", str(right), *cmd])
    assert result.exit_code == 1 and "ambiguous_source" in result.output
    for obj, code in [
        ({"decrypted_dir": str(dest.parents[1])}, "explicit_paths_required"),
        ({**other, "privacy": {"excluded_contacts": ["hidden"]}}, "privacy_filter_required"),
        ({**other, "wxid": "first"}, "account_mismatch"),
    ]:
        left.write_text(json.dumps(obj))
        result = runner.invoke(main, cmd)
        assert result.exit_code == 1 and code in result.output and "hidden" not in result.output


@pytest.mark.parametrize("kind", ["missing_lock", "locked", "journal", "wal", "receipt", "symlink", "hardlink"])
def test_busy_or_untrusted_output_never_returns_counts(tmp_path, kind):
    import fcntl
    from chatvault_mcp.companion.session_counts import SessionCounts

    cfg, _, dest = fixture(tmp_path / "first", ())
    reader = SessionCounts(cfg)
    empty = reader.read()
    assert empty["state"] == "observed" and empty["sessions"] == empty["unread_messages"] == 0
    lock = dest.with_name(".session.db.lock")
    with lock.open("rb") as stream:
        if kind == "missing_lock":
            lock.unlink()
        elif kind == "locked":
            fcntl.flock(stream, fcntl.LOCK_EX)
        elif kind in {"journal", "wal"}:
            sidecar = dest.with_name(dest.name + "-" + kind)
            sidecar.write_bytes(b"unpublished")
            sidecar.chmod(0o600)
        elif kind == "receipt":
            dest.with_suffix(".db.syncstate.json").unlink()
        elif kind == "symlink":
            moved = dest.rename(dest.with_name("backup"))
            dest.symlink_to(moved)
        else:
            os.link(dest, dest.with_name("backup"))
        report = reader.read()
        assert report["state"] == "unavailable" and "sessions" not in report
        if kind in {"journal", "wal", "locked"}:
            assert report["code"] == "snapshot_busy"
        if kind == "missing_lock":
            assert not lock.exists()


def test_changing_source_or_unpaired_output_discards_results(tmp_path, monkeypatch):
    from chatvault_mcp.companion import session_counts as counts

    cfg, src, dest = fixture(tmp_path / "work")
    reader = counts.SessionCounts(cfg)
    other = fixture(tmp_path / "other", (20,))[2]
    original = counts._totals

    def shift(file):
        rows = original(file)
        src.write_bytes(b"a later revision")
        return rows

    monkeypatch.setattr(counts, "_totals", shift)
    assert reader.read()["code"] == "snapshot_stale"
    monkeypatch.setattr(counts, "_totals", original)
    dest.touch()
    _write_syncstate(dest, src.stat(), b"S" * 16)
    assert reader.read()["unread_messages"] == 4
    newer = dest.stat().st_mtime_ns + 10**9
    wal = src.with_name("session.db-wal")
    wal.write_bytes(b"unpublished")
    os.utime(wal, ns=(newer, newer))
    assert reader.read()["code"] == "snapshot_stale"
    wal.unlink()
    os.replace(other, dest)
    assert reader.read()["code"] == "unpaired_snapshot"
    replacement = src.with_name("new")
    replacement.write_bytes(b"other")
    os.replace(replacement, src)
    assert reader.read()["code"] == "binding_changed"


@pytest.mark.parametrize("invalid", [-1, None, "unknown", 1.3, 2**53])
def test_invalid_counts_cannot_silently_become_zero(tmp_path, invalid):
    from chatvault_mcp.companion.session_counts import SessionCounts

    cfg, _, _ = fixture(tmp_path / "empty", [invalid])
    result = SessionCounts(cfg).read()
    assert result["code"] == "invalid_counts" and "unread_messages" not in result


def test_view_and_derived_columns_cannot_read_summary(tmp_path):
    from chatvault_mcp.companion.session_counts import SessionCounts

    cfg, src, dest = fixture(tmp_path / "front")
    reader = SessionCounts(cfg)
    for sql in (
        "ALTER TABLE SessionTable RENAME TO Items; CREATE VIEW SessionTable AS SELECT length(summary) AS unread_count FROM Items",
        "DROP VIEW SessionTable; CREATE TABLE SessionTable(summary TEXT, unread_count INT AS (length(summary)))",
    ):
        with closing(sqlite3.connect(dest)) as db:
            db.executescript(sql)
        _write_syncstate(dest, src.stat(), b"S" * 16)
        assert reader.read()["code"] == "unsupported_snapshot"


def prepare(tmp_path, src):
    work = tmp_path / "second-reader"
    args = ["companion", "init-session-source", "--directory", str(work)]
    result = CliRunner().invoke(main, args, input=str(src.parents[1]) + "\n")
    assert result.exit_code == 0, result.output
    assert str(tmp_path) not in result.stdout + result.stderr
    assert json.loads(result.stdout)["code"] == "awaiting_snapshot"
    return work / "source.json"


@pytest.mark.asyncio
async def test_independent_reader_waits_for_own_publication(tmp_path):
    from chatvault_mcp.maintenance.isolation import compare_storage

    a, _, _ = fixture(tmp_path / "first")
    _, src, _ = fixture(tmp_path / "second", ())
    cfg = prepare(tmp_path, src)
    assert compare_storage(a, cfg)["state"] == "ready"
    assert cfg.stat().st_mode & 0o777 == 0o600
    assert cfg.parent.stat().st_mode & 0o777 == 0o700
    out = cfg.parent / "decrypted/session"
    assert list(out.iterdir()) == []
    with (tmp_path / "stderr").open("w") as log:
        async with serve(cfg, log) as session:

            async def check():
                reply = await session.call_tool(TOOL, {})
                assert not reply.isError and str(tmp_path) not in reply.content[0].text
                return reply.structuredContent

            waiting = await check()
            assert waiting == {
                "state": "unavailable",
                "code": "awaiting_snapshot",
                "native_verified": False,
                "schema": "wechat.session-counts.v1",
                "external_dispatch": False,
                "source_updated_at": src.stat().st_mtime_ns // 10**9,
            }
            assert not list(out.iterdir())
            # Publish the other account first. Never interpret its rows as local.
            foreign = json.loads(a.read_text())["decrypted_dir"]
            for f in (Path(foreign) / "session").iterdir():
                f.rename(out / f.name)
            assert (await check())["code"] == "snapshot_mismatch"
            dest = out / "session.db"
            with closing(sqlite3.connect(dest)) as db, db:
                db.execute("DELETE FROM SessionTable")
            _write_syncstate(dest, src.stat(), b"S" * 16)
            ready = await check()
            assert ready["state"] == "observed" and ready["sessions"] == ready["unread_messages"] == 0


def test_persistent_binding_refuses_reuse_or_substitution(tmp_path):
    from chatvault_mcp.companion.session_counts import SessionCounts
    from chatvault_mcp.maintenance.common import MaintenanceError

    _, src, _ = fixture(tmp_path / "own")
    _, other, _ = fixture(tmp_path / "foreign")
    cfg = prepare(tmp_path, src)
    initial = cfg.read_bytes()
    command = ["companion", "init-session-source", "--directory"]
    for target in (cfg.parent, src.parents[1] / "inside"):
        result = CliRunner().invoke(
            main,
            [*command, str(target)],
            input=str(other.parents[1] if target == cfg.parent else src.parents[1]) + "\n",
        )
        assert result.exit_code and cfg.read_bytes() == initial
    assert not (src.parents[1] / "inside").exists()
    active = SessionCounts(cfg)
    os.replace(other, src)
    assert active.read()["code"] == "binding_changed"
    with pytest.raises(MaintenanceError, match="binding_changed"):
        SessionCounts(cfg)


def test_waiting_reader_uses_live_file_metadata_only_and_respects_revocation(tmp_path, monkeypatch):
    from chatvault_mcp.companion.session_counts import SessionCounts

    _, src, _ = fixture(tmp_path / "account")
    cfg = prepare(tmp_path, src)
    reader = SessionCounts(cfg)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("empty output must not open SQLite"))
    wal = src.with_name("session.db-wal")
    original = src.stat().st_mtime_ns // 10**9
    os.utime(src, (original - 100, original - 100))
    wal.touch()
    assert reader.read()["source_updated_at"] == original - 100
    wal.write_bytes(b"activity")
    os.utime(wal, (original - 5, original - 5))
    assert reader.read()["source_updated_at"] == original - 5
    wal.unlink()
    wal.symlink_to(src)
    assert reader.read()["code"] == "snapshot_unavailable"
    wal.unlink()
    cfg.unlink()
    denied = reader.read()
    assert denied["state"] == "unavailable" and "source_updated_at" not in denied


def test_init_requires_unambiguous_input_and_rolls_back_empty_dirs(tmp_path, monkeypatch):
    from chatvault_mcp.companion import session_counts

    _, src, _ = fixture(tmp_path / "source")
    target = tmp_path / "profile"
    args = ["companion", "init-session-source", "--directory", str(target)]
    valid = str(src.parents[1]) + "\n"
    for value in ("", "db_storage", valid * 2):
        assert CliRunner().invoke(main, args, input=value).exit_code
        assert not target.exists()
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "private")
    assert "privacy_filter_required" in CliRunner().invoke(main, args, input=valid).output
    assert not target.exists()
    monkeypatch.delenv("WECHAT_EXCLUDED_CONTACTS")

    def fail(*a, **kw):
        raise OSError("private input")

    monkeypatch.setattr(session_counts, "write_json", fail)
    result = CliRunner().invoke(main, args, input=valid)
    assert result.exit_code and "private input" not in result.output and not target.exists()

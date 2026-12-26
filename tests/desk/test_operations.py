# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Race and stop only the test workers that use private generated profiles."""

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

import chatvault_mcp
from tests.desk.helpers import LOGIN, message, update
from tests.social.conftest import connect
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.desk.service import Desk
from chatvault_mcp.desk.store import Store


def queued(desk, clock):
    update(desk, "enable", row="launch", enabled=True)
    return desk.observe(LOGIN, message(clock))["operation_id"]


def test_two_workers_can_only_commit_one_effect_per_ordinal(desk, clock, profile, binary):
    update(desk, "enable", row="launch", enabled=True)
    barrier = Barrier(3)
    msg = message(clock)

    def run(_):
        with connect(profile, binary) as access:
            current = Desk(Store(access, clock))
            barrier.wait(timeout=20)
            item = current.observe(LOGIN, msg)
            barrier.wait(timeout=20)
            result = current.operations.advance(LOGIN, item["operation_id"], 8)
            assert result["state"] in ("simulated", "unknown")
            return item

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, range(3)))
    assert sum(not r["duplicate"] for r in results) == 1
    assert len({r["operation_id"] for r in results}) == 1
    assert desk.receipt(LOGIN, results[0]["operation_id"])["state"] == "simulated"
    with desk.store.open(LOGIN) as ctx:
        assert ctx.db.execute("SELECT count(*) FROM effects").fetchone()[0] == 2
        assert ctx.db.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1
        assert ctx.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


_CHILD = """
import os,sys
from pathlib import Path
if os.name == "posix" and sys.platform != "darwin":
    import chatvault_mcp.companion.client as _cc
    _cc.executable_path = lambda p: Path(p).resolve(strict=True)
from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import Profile
from chatvault_mcp.desk.store import Store
from chatvault_mcp.desk.operations import Operations
from chatvault_mcp.media_jobs.source import Sources
from chatvault_mcp.mcp.connection import Snapshot
from chatvault_mcp.social.scope import Access
root,binary,op,point=sys.argv[1:]
p=Profile(Path(root))
store=Store(Access(Sources(ConnectionManager(p,Path(binary)),Snapshot(p))))
ops=Operations(store)
token,_=ops._reserve(store.login,op)
assert token
if point=="committed":
    ops._apply(store.login,op,token)
os._exit(41)
"""


@pytest.mark.parametrize("stage", ["reserved", "committed"])
def test_exit_between_parts_never_advances_unknown(desk, clock, profile, binary, stage):
    op = queued(desk, clock)
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(profile.root), str(binary), op, stage],
        capture_output=True,
        env={**os.environ, "PYTHONPATH": str(Path(chatvault_mcp.__file__).resolve().parents[1])},
        timeout=30,
    )
    assert proc.returncode == 41, proc.stderr[:150]
    with connect(profile, binary) as access:
        other = Desk(Store(access))
        first = other.operations.advance(LOGIN, op, 8)
        assert first["state"] == "unknown" and not first["retry_unknown"]
        assert [x["state"] for x in first["parts"]] == ["unknown", "pending"]
        proof = other.operations.get(LOGIN, op, True)
        if stage == "reserved":
            assert proof == first
        else:
            assert proof["state"] == "queued" and proof["parts"][1]["state"] == "pending"
            assert other.operations.advance(LOGIN, op, 8)["fixture_verified"]
        with other.store.open(LOGIN) as ctx:
            assert ctx.db.execute("SELECT count(*) FROM effects").fetchone()[0] == (2 if stage == "committed" else 0)


def test_mismatched_bytes_are_not_a_receipt(desk, clock):
    op = queued(desk, clock)
    claim, _ = desk.operations._reserve(LOGIN, op)
    desk.operations._apply(LOGIN, op, claim)
    with desk.store.open(LOGIN, write=True) as ctx:
        ctx.db.execute("UPDATE effects SET content=?", (b"incorrect",))
    result = desk.operations.get(LOGIN, op, True)
    assert result["reason"] == "evidence_mismatch" and result["state"] == "unknown"
    assert result == desk.operations.advance(LOGIN, op, 8)
    assert result["parts"][1]["state"] == "pending"


def test_replaced_attachment_cannot_be_substituted(desk, clock, social):
    op = queued(desk, clock)
    with social.read(LOGIN) as view:
        path = view.scope.folder / view.data.assets["file"].sha256
    desk.operations.advance(LOGIN, op)
    path.write_bytes(b"changed")
    result = desk.operations.advance(LOGIN, op)
    assert result["state"] == "blocked" and result["reason"] == "media_changed"
    assert [item["state"] for item in result["parts"]] == ["simulated", "blocked"]


def test_revoked_grant_cannot_read_or_continue(desk, clock, profile):
    op = queued(desk, clock)
    profile.update(grants=["read", "events", "media"])
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        desk.operations.advance(LOGIN, op)
    with pytest.raises(ConnectionProblem, match="operation_unavailable"):
        desk.receipt(LOGIN, op)
    profile.update(grants=["read", "events", "media", "write"])
    assert desk.status(LOGIN)["enabled"] == 0
    with pytest.raises(ConnectionProblem, match="scope_changed"):
        desk.observe(LOGIN, message(clock))

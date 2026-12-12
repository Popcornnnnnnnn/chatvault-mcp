# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import hashlib
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from wechat_mcp.companion.profile import ConnectionProblem, initialize_registered
from wechat_mcp.media_jobs.model import Output, Reference, Request
from wechat_mcp.media_jobs.store import Batch, Plan, Store, initialize


@pytest.fixture
def store(tmp_path):
    if os.name != "posix":
        pytest.skip("Connection profiles require POSIX")
    bound = initialize_registered(tmp_path / "local", "synthetic_owner", "offline")
    initialize(bound)
    return Store(bound)


@pytest.fixture
def job(store, target):
    return store.create(Request(target=target, idempotency_key="test", method="chat"), Plan("scope", "pin", 2))


def test_cancellation_wins_over_inflight_batch_and_restart(store, job):
    first = store.commit(job, Batch(1, False, (Output("x", {}, b"partial"),), text=b"text"), revision=1)
    assert store.describe(job.id)["processed"] == 1
    assert store.describe(job.id)["items"] == []
    with pytest.raises(ConnectionProblem, match="artifact_unavailable"):
        store.file(job.id, "x")
    reopened = Store(store.profile)
    reopened.stop(first, "caller", cancel=True)
    assert store.commit(first, Batch(1, True, text=b"more"), revision=1).state == "cancelled"
    assert reopened.get(job.id).state == "cancelled"
    with store.open() as db:
        for table in ["chunks", "files", "blocks", "cache"]:
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_competing_workers_publish_one_complete_file(store, job):
    with ThreadPoolExecutor(4) as pool:
        attempts = list(pool.map(lambda n: store.commit(job, Batch(1, False, text=b"first\n"), revision=1), range(8)))
    assert all(j.done == 1 for j in attempts)
    reopened = Store(store.profile)
    assert reopened.commit(attempts[0], Batch(1, True, text=b"second\n"), revision=1).state == "completed"
    assert store.file(job.id, "chat.jsonl").data == b"first\nsecond\n"
    assert store.stop(job, "caller", cancel=True).state == "completed"
    with store.open(write=True) as db:
        db.execute("UPDATE blocks SET data=?", (b"corrupt",))
    with pytest.raises(ConnectionProblem, match="artifact_changed"):
        store.file(job.id, "chat.jsonl")


def test_expiry_discards_bytes_and_key_cannot_replay(store, job, target):
    store.commit(job, Batch(1, False, text=b"first"), revision=1)
    with store.open(write=True) as db:
        db.execute("UPDATE jobs SET deadline=0")
    assert store.describe(job.id)["state"] == "timed_out"
    request = Request(target=target, idempotency_key="test", method="chat")
    assert store.create(request, job.plan).state == "timed_out"
    with pytest.raises(ConnectionProblem, match="idempotency_conflict"):
        store.create(request.model_copy(update={"format": "txt"}), job.plan)
    assert store.describe(job.id)["published_bytes"] == 0


def test_permit_pinned_consumed_once_and_cache_compare_and_swap(profile, target):
    initialize(profile)
    store = Store(profile)
    ref = Reference(source_id="2")
    spec = Request(target=target, idempotency_key="item", method="acquire", reference=ref)
    plan = Plan("scope", "pin", 1, "cache-key", 5)
    store.authorize(spec, plan)
    with pytest.raises(ConnectionProblem, match="authorization_required"):
        store.create(spec, Plan("scope", "other", 1, "cache-key", 5))
    first = store.create(spec, plan)
    assert store.create(spec, plan) == first
    other = spec.model_copy(update={"idempotency_key": "other"})
    with pytest.raises(ConnectionProblem, match="authorization_required"):
        store.create(other, plan)
    store.authorize(other, plan)
    second = store.create(other, plan)
    step = Batch(1, True, (Output("item", {"source_sha256": hashlib.sha256(b"hello").hexdigest()}, b"hello"),))
    assert store.commit(first, step, revision=1).state == "completed"
    assert store.commit(second, step, revision=1).reason == "already_cached"
    assert store.cached(plan.cache_key).data == b"hello"
    assert store.describe(second.id)["items"] == []


@pytest.mark.parametrize("committed", [False, True])
def test_worker_exit_during_or_after_sqlite_commit_has_one_durable_outcome(store, job, committed):
    import subprocess
    import sys

    # Large enough to dirty the database before the rollback journal is finalized.
    script = """
import os, sys
from pathlib import Path
from wechat_mcp.companion.profile import Profile
from wechat_mcp.media_jobs.store import Batch, Store

storage = Store(Profile(Path(sys.argv[1])))
job = storage.get(sys.argv[2])
batch = Batch(1, False, text=b't' * (4 * 1024 * 1024))
storage.commit(job, batch, revision=1, validate=None if sys.argv[3] == 'True' else lambda: os._exit(73))
os._exit(73)
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(store.profile.root), job.id, str(committed)],
        timeout=30,
        check=False,
    )
    assert child.returncode == 73
    if not committed:
        assert store.path.with_suffix(".sqlite-journal").is_file()
    reopened = Store(store.profile)
    current = reopened.get(job.id)
    assert current.done == int(committed)
    assert reopened.describe(job.id)["items"] == []
    with reopened.open() as db:
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == int(committed)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM chunks")
    duplicate = reopened.commit(job, Batch(1, False, text=b"resume"), revision=1)
    assert duplicate.done == duplicate.step == 1
    finished = reopened.commit(duplicate, Batch(1, True, text=b"\n"), revision=1)
    expected = b"t" * (4 * 1024 * 1024) if committed else b"resume"
    assert reopened.file(finished.id, "chat.jsonl").data == expected + b"\n"


def test_bounded_unaligned_artifact_ranges_and_missing_block(store, job):
    from wechat_mcp.media_jobs.model import MAX_READ

    raw = bytes(range(197)) * 3000
    halfway = store.commit(job, Batch(1, False, text=raw[:99000]), revision=1)
    store.commit(halfway, Batch(1, True, text=raw[99000:]), revision=1)
    for offset in (0, 10, MAX_READ - 1, MAX_READ, len(raw) - 3, len(raw)):
        block, size, checksum = store.read_range(job.id, "chat.jsonl", offset, MAX_READ)
        assert block == raw[offset : offset + MAX_READ] and size == len(raw)
        assert checksum == hashlib.sha256(raw).hexdigest()
    with store.open(write=True) as db:
        db.execute("DELETE FROM blocks WHERE position=?", (MAX_READ,))
    with pytest.raises(ConnectionProblem, match="artifact_changed"):
        store.read_range(job.id, "chat.jsonl", MAX_READ - 1, 2)
    with pytest.raises(ConnectionProblem, match="invalid_range"):
        store.read_range(job.id, "chat.jsonl", 1, MAX_READ + 1)


def test_final_transcript_budget_includes_staged_pages_and_recovers(store, job, monkeypatch):
    from wechat_mcp.media_jobs import store as storage
    from wechat_mcp.media_jobs.model import RESERVE

    first = store.commit(job, Batch(1, False, text=b"X" * 10000), revision=1)
    free = RESERVE + 100
    monkeypatch.setattr(storage, "_bytes_free", lambda _: free)
    paused = store.commit(first, Batch(1, True, text=b"Y"), revision=1)
    assert paused.state == "paused" and paused.reason == "low_disk" and paused.done == 1
    free = RESERVE + 50000
    completed = store.commit(paused, Batch(1, True, text=b"Y"), revision=1)
    assert completed.state == "completed"
    assert store.read_range(job.id, "chat.jsonl", 9999, 2)[0] == b"XY"

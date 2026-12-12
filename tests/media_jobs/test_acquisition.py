# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from tests.media_jobs.conftest import connect
from tests.media_jobs.test_exports import collect, start
from wechat_mcp.companion.profile import ConnectionProblem, write_json
from wechat_mcp.db.shards import md5_table
from wechat_mcp.demo import _make_demo_png
from wechat_mcp.media_jobs import store
from wechat_mcp.media_jobs.catalog import Catalog
from wechat_mcp.media_jobs.demo import _clip
from wechat_mcp.media_jobs.model import RESERVE, Reference, Request, Rule
from wechat_mcp.media_jobs.service import Jobs


def intent(target, sid="5302", key="fetch", **kwargs):
    return Request(target=target, method="acquire", reference=Reference(source_id=sid), idempotency_key=key, **kwargs)


def path(jobs, profile, sid="5302"):
    row = Catalog.read(profile, jobs.store.root).find("wxid_alice", sid)
    return jobs.store.root / "inbox" / row.asset.sha256


@pytest.mark.parametrize(
    "sid,expected,variant",
    [
        ("5302", _make_demo_png(48, 48), "original"),
        ("5303", b"published separately\n", "file"),
        ("5304", _clip(b"inbox"), "video"),
    ],
)
def test_authorized_acquisition_reopens_exact_bytes_and_source(jobs, profile, target, binary, sid, expected, variant):
    req = intent(target, sid)
    assert jobs.inspect(target, req.reference)["can_acquire"]
    with pytest.raises(ConnectionProblem, match="authorization_required"):
        jobs.start(req)
    grant = jobs.authorize(req)
    assert set(grant) == {"sha256", "size", "expires_in", "state"}
    assert grant["sha256"] == hashlib.sha256(expected).hexdigest() and grant["size"] == len(expected)
    with pytest.raises(ConnectionProblem, match="authorization_required"):
        jobs.start(req.model_copy(update={"idempotency_key": "other"}))
    receipt = jobs.start(req)
    assert receipt["state"] == "queued"
    assert jobs.start(req) == receipt
    assert jobs.inspect(target, req.reference)["can_acquire"]
    with connect(profile, binary) as sources:
        worker = Jobs(sources)
        result = worker.run(receipt["job_id"])
        assert result["state"] == "completed" and result["published_bytes"] == len(expected)
        item = result["items"][0]
        assert item["source"] == "synthetic_cache" and item["variant"] == variant
        assert item["source_id"] == sid and item["fixture_verified"] and not item["original_verified"]
        assert collect(worker, result["job_id"], item["name"]) == expected
        assert not worker.inspect(target, req.reference)["can_acquire"]
        with pytest.raises(ConnectionProblem, match="already_cached"):
            worker.authorize(intent(target, sid, key="repeat"))
    assert jobs.start(req) == result
    media_job = start(jobs, target, "media", sid=sid, variant="original" if variant == "original" else "default")
    reread = jobs.run(media_job)
    assert reread["items"][0]["sha256"] == grant["sha256"]
    assert collect(jobs, media_job, reread["items"][0]["name"]) == expected


def test_pending_publish_timeout_cancel_or_arrival(jobs, profile, target, monkeypatch):
    origin = path(jobs, profile)
    held = origin.with_name("held")
    origin.rename(held)
    now = store.time.time()
    monkeypatch.setattr(store.time, "time", lambda: now)
    for i, expected in enumerate(["timed_out", "cancelled", "completed"]):
        req = intent(target, key=str(i), timeout_seconds=3)
        jobs.authorize(req)
        job = jobs.start(req)["job_id"]
        waiting = jobs.run(job)
        assert waiting["state"] == "waiting" and not waiting["items"]
        if i == 0:
            now += 4
        elif i == 1:
            jobs.cancel(job)
        else:
            held.rename(origin)
        receipt = jobs.run(job)
        assert receipt["state"] == expected
        if i != 2:
            assert not receipt["items"] and not receipt["published_bytes"]
            assert jobs.start(req)["state"] == expected
            assert jobs.inspect(target, req.reference)["can_acquire"]


@pytest.mark.parametrize("change", ["replace", "truncate", "substitute", "symlink", "message", "catalog", "late"])
def test_changed_sources_cannot_complete_acquisition(jobs, target, profile, change, monkeypatch):
    req = intent(target)
    jobs.authorize(req)
    job = jobs.start(req)["job_id"]
    origin = path(jobs, profile)
    data = origin.read_bytes()
    if change == "replace":
        origin.unlink()
        origin.write_bytes(data)
        origin.chmod(0o600)
    elif change == "truncate":
        origin.write_bytes(data[:-1])
    elif change == "substitute":
        origin.write_bytes(b"x" * len(data))
    elif change == "symlink":
        held = origin.with_name("held")
        origin.rename(held)
        origin.symlink_to(held)
    elif change == "message":
        with closing(sqlite3.connect(profile.snapshot() / "decrypted/message/message_0.db")) as db, db:
            db.execute(
                f'UPDATE "{md5_table(target.session)}" SET message_content=? WHERE server_id=5302', ("replaced",)
            )
    elif change == "catalog":
        row = Catalog.read(profile, jobs.store.root).model_dump()
        row["offers"][0]["asset"]["size"] += 1
        write_json(jobs.store.root / "catalog.json", row, replace=True)
    else:
        commit = jobs.store.commit

        def changed_during_publish(*args, **kwargs):
            origin.write_bytes(b"y" * len(data))
            return commit(*args, **kwargs)

        monkeypatch.setattr(jobs.store, "commit", changed_during_publish)
    receipt = jobs.run(job)
    assert receipt["state"] == "failed"
    assert receipt["items"] == [] and receipt["published_bytes"] == 0
    with jobs.store.open() as db:
        assert db.execute("SELECT count(*) FROM cache").fetchone()[0] == 0


def test_exact_owner_grant_and_expiry(jobs, target, profile, monkeypatch):
    req = intent(target)
    jobs.authorize(req)
    with pytest.raises(ConnectionProblem, match="authorization_required"):
        jobs.start(intent(target, sid="5303"))
    now = store.time.time() + 121
    monkeypatch.setattr(store.time, "time", lambda: now)
    with pytest.raises(ConnectionProblem, match="authorization_required"):
        jobs.start(req)
    jobs.authorize(req)
    profile.update(grants=["read"])
    profile.update(grants=["read", "media"])
    with pytest.raises(ConnectionProblem, match="authorization_required"):
        jobs.start(req)


def mapped(jobs, target):
    return {(r["reference"]["source_id"], r["reference"].get("index")): r for r in jobs.scan(target)["items"]}


def test_per_person_group_and_note_rules_with_independent_budgets(jobs, target):
    group = target.model_copy(update={"session": "demo_team@chatroom"})
    with pytest.raises(ConnectionProblem, match="rule_unavailable"):
        jobs.scan(target)
    jobs.configure(Rule(target=target, image=32, video=128, file=32, note_video=128, note_image=100))
    with pytest.raises(ConnectionProblem, match="rule_unavailable"):
        jobs.scan(group)
    jobs.configure(Rule(target=group, image=4096))
    alice = mapped(jobs, target)
    assert alice["5302", None]["state"] == "ineligible"
    assert alice["5303", None]["state"] == alice["5304", None]["state"] == "queued"
    assert [alice["5305", i]["state"] for i in range(4)] == ["ineligible", "ineligible", "queued", "ineligible"]
    team = mapped(jobs, group)
    assert list(team) == [("5401", None)] and team["5401", None]["state"] == "queued"
    assert jobs.run(team["5401", None]["job_id"])["state"] == "completed"
    for row in alice.values():
        if row["state"] == "queued":
            assert jobs.run(row["job_id"])["state"] == "completed"
    same = mapped(jobs, target)
    assert same["5305", 2]["job_id"] == alice["5305", 2]["job_id"]
    note = Reference(source_id="5305", revision=1)
    status = jobs.inspect(target, note)
    assert [v["source"] for v in status["items"]] == [
        "synthetic_library",
        "missing",
        "synthetic_cache",
        "synthetic_library",
    ]
    job = start(jobs, target, "note", reference=note)
    assert jobs.run(job, steps=5)["state"] == "partial"
    assert collect(jobs, job, "item-0002.mp4") == _clip(b"note")


def test_low_disk_resume_and_rule_change_never_revive_old_job(jobs, target, monkeypatch):
    rule = Rule(target=target, video=200, image=12000, file=100, note_image=5000, note_video=1000)
    jobs.configure(rule)
    rows = mapped(jobs, target)
    waiting = rows["5305", 1]["job_id"]
    other = rows["5302", None]["job_id"]
    free = RESERVE
    monkeypatch.setattr(store, "_bytes_free", lambda _: free)
    for key in [waiting, other]:
        paused = jobs.run(key)
        assert paused["state"] == "paused" and paused["reason"] == "low_disk" and not paused["items"]
    free += 100000
    assert jobs.run(waiting)["state"] == "completed"
    jobs.configure(Rule(target=target, video=200))
    assert jobs.run(other)["state"] == "cancelled"
    assert jobs.get(other)["reason"] == "rule_changed"
    assert mapped(jobs, target)["5302", None]["state"] == "ineligible"
    jobs.configure(rule)
    assert jobs.run(other)["state"] == "cancelled"
    assert mapped(jobs, target)["5302", None]["job_id"] != other


def test_two_workers_cannot_overspend_budget_or_grant(jobs, target, profile, binary):
    jobs.configure(Rule(target=target, budget=100, file=50, video=99, note_video=99))
    rows = mapped(jobs, target)
    keys = [rows["5304", None]["job_id"], rows["5305", 2]["job_id"]]
    with connect(profile, binary) as other:
        second = Jobs(other)
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(service.run, key) for service, key in zip((jobs, second), keys)]
            outcomes = [f.result() for f in futures]
    assert sorted(r["state"] for r in outcomes) == ["completed", "paused"]
    assert {r["reason"] for r in outcomes} == {"", "budget_exhausted"}
    smaller = jobs.run(rows["5303", None]["job_id"])
    assert smaller["state"] == "completed"
    assert sum(r["published_bytes"] for r in outcomes + [smaller]) <= 100


def test_cache_proof_is_reopened_and_tampering_is_not_reported_as_success(jobs, target):
    req = intent(target)
    jobs.authorize(req)
    first = jobs.start(req)
    assert not first["synthetic_cache_verified"]
    receipt = jobs.run(first["job_id"])
    assert receipt["synthetic_cache_verified"] and receipt["state"] == "completed"
    with jobs.store.open(write=True) as db:
        db.execute("UPDATE blocks SET data=zeroblob(length(data)) WHERE job=?", (first["job_id"],))
    for read in [lambda: jobs.get(first["job_id"]), lambda: jobs.inspect(target, req.reference)]:
        with pytest.raises(ConnectionProblem, match="artifact_changed"):
            read()


def test_one_rule_cycle_is_paged_resumable_and_does_not_reauthorize(jobs, target, monkeypatch):
    jobs.configure(Rule(target=target, image=7100, video=1, file=128, note_image=4096, note_video=100))
    free = RESERVE + 400
    monkeypatch.setattr(store, "_bytes_free", lambda _: free)
    first = jobs.scan(target, advance=True, limit=3)
    assert first["has_more"] and first["offset"] == 0
    assert [row["state"] for row in first["items"]] == ["paused", "completed", "ineligible"]
    next_page = jobs.scan(target, advance=True, offset=3)
    assert [row["state"] for row in next_page["items"]] == ["ineligible", "paused", "completed", "ineligible"]
    assert not next_page["has_more"]
    free += 50000
    recovered = jobs.scan(target, advance=True)
    assert [item["state"] for item in recovered["items"]].count("completed") == 4
    assert [item.get("job_id") for item in first["items"] + next_page["items"]] == [
        item.get("job_id") for item in recovered["items"]
    ]
    with jobs.store.open() as db:
        assert db.execute("SELECT count(*) FROM cache").fetchone()[0] == 4
    with pytest.raises(ConnectionProblem, match="invalid_page"):
        jobs.scan(target, advance=True, limit=101)

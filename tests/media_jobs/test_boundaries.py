# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import shutil
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from tests.companion.test_connections import publish, rows
from tests.media_jobs.conftest import connect
from tests.media_jobs.test_acquisition import intent
from tests.media_jobs.test_exports import collect, start
from wechat_mcp.companion.profile import ConnectionProblem, initialize_registered
from wechat_mcp.demo import _build_demo_config
from wechat_mcp.media_jobs.model import Login, Reference, Rule
from wechat_mcp.media_jobs.service import Jobs
from wechat_mcp.media_jobs.store import Store, initialize
from wechat_mcp.messaging.workspace import synthetic_actor


def test_registered_copy_can_export_existing_files_but_cannot_acquire_or_invent_transcripts(
    jobs, target, profile, binary, tmp_path
):
    owner = initialize_registered(tmp_path / "offline-copy", synthetic_actor(profile), profile.policy().build)
    selected = profile.policy()
    owner.update(enabled=True, grants=selected.grants, conversations=selected.conversations)
    publish(owner, *rows(profile))
    snap = owner.root / "snapshot"
    shutil.copytree(profile.snapshot() / "decrypted", snap / "decrypted")
    shutil.copytree(_build_demo_config(profile.snapshot()).wechat_base_dir / "msg", snap / "media/msg")
    initialize(owner)
    with connect(owner, binary) as source:
        local = Jobs(source)
        assert not local.synthetic
        key = start(local, target, "media", sid="5300")
        assert local.run(key)["state"] == "completed"
        assert collect(local, key, "media.bin") == b"local offline checklist\n"
        assert local.inspect(target, Reference(source_id="5002"))["transcript"]["origin"] == "absent"
        assert not local.inspect(target, Reference(source_id="5302"))["can_acquire"]
        for attempt in (
            lambda: local.configure(Rule(target=target, image=2048)),
            lambda: local.authorize(intent(target)),
            lambda: local.start(intent(target)),
            lambda: local.stickers(target),
        ):
            with pytest.raises(ConnectionProblem, match="synthetic_profile_required"):
                attempt()
        assert not (local.store.root / "inbox").exists()


def test_excluded_author_cannot_leak_through_scan_export_or_counts(jobs, target, monkeypatch):
    team = target.model_copy(update={"session": "demo_team@chatroom"})
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "wxid_alice")
    jobs.configure(Rule(target=team, image=0))
    assert jobs.scan(team)["items"] == []
    with pytest.raises(ConnectionProblem, match="source_unavailable"):
        jobs.inspect(team, Reference(source_id="5401"))
    key = start(jobs, team, "chat", include_media=True)
    result = jobs.run(key, 10)
    assert result["total"] == result["processed"] == 1
    text = collect(jobs, key, "chat.jsonl").decode()
    assert "Benchmark" in text and "5401" not in text and "Alice" not in text


def test_revocation_before_publish_discards_all_progress(jobs, target, profile, monkeypatch):
    job = start(jobs, target, "chat", include_media=True)
    assert jobs.run(job)["processed"] == 8
    original = jobs.store.commit

    def revoke(*args, **kw):
        profile.update(grants=["read"])
        return original(*args, **kw)

    monkeypatch.setattr(jobs.store, "commit", revoke)
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        jobs.run(job)
    assert jobs.store.get(job).state == "failed"
    profile.update(grants=["read", "media"])
    with pytest.raises(ConnectionProblem, match="scope_changed"):
        jobs.get(job)
    assert jobs.store.describe(job)["published_bytes"] == 0
    with jobs.store.open() as db:
        assert not db.execute("SELECT 1 FROM chunks").fetchone()
        assert not db.execute("SELECT 1 FROM files").fetchone()


def test_login_epoch_and_instance_binding(jobs, target, profile):
    job = start(jobs, target, "media", sid="5300")
    instance = rows(profile)[0]
    publish(profile, {**instance, "id": "other"})
    with pytest.raises(ConnectionProblem, match="no_eligible_instance"):
        jobs.run(job)
    publish(profile, {**instance, "generation": 2})
    with pytest.raises(ConnectionProblem, match="stale_login"):
        jobs.run(job)
    assert not jobs.store.describe(job)["items"]
    with pytest.raises(ConnectionProblem, match="stale_login"):
        jobs.sources.search(Login(instance=target.instance, generation=1), "checklist")


def test_cross_profile_store_or_link_is_not_adopted(jobs, profile, tmp_path):
    with jobs.store.open(write=True) as db:
        db.execute("UPDATE owner SET scope='wrong'")
    with pytest.raises(ConnectionProblem, match="media_owner_mismatch"):
        Store(profile)
    p = jobs.store.path
    p.unlink()
    with pytest.raises(ConnectionProblem, match="missing_media_store"):
        Store(profile)
    external = tmp_path / "unrelated"
    external.write_bytes(b"untouched")
    p.symlink_to(external)
    with pytest.raises((ConnectionProblem, OSError)):
        Store(profile)
    assert external.read_bytes() == b"untouched"


def test_cancellation_between_read_and_commit_from_another_worker(jobs, target, profile, binary, monkeypatch):
    req = intent(target)
    jobs.authorize(req)
    job = jobs.start(req)["job_id"]
    ready, release = Event(), Event()
    original = jobs.store.commit

    def delayed(*args, **kw):
        ready.set()
        assert release.wait(10)
        return original(*args, **kw)

    monkeypatch.setattr(jobs.store, "commit", delayed)
    with connect(profile, binary) as other, ThreadPoolExecutor(1) as pool:
        worker = pool.submit(jobs.run, job)
        try:
            assert ready.wait(10)
            assert Jobs(other).cancel(job)["state"] == "cancelled"
        finally:
            release.set()
        assert worker.result()["state"] == "cancelled"
    assert jobs.inspect(target, req.reference)["can_acquire"]


def test_policy_command_discards_staged_work_without_a_worker(jobs, target, profile):
    from click.testing import CliRunner

    from wechat_mcp.cli import main

    job = start(jobs, target, "chat", include_media=True)
    assert jobs.run(job)["state"] == "running"
    with jobs.store.open() as db:
        assert db.execute("SELECT 1 FROM blocks").fetchone()
    command = CliRunner().invoke(main, ["companion", "policy", "--profile", str(profile.root), "--grants", "read"])
    assert command.exit_code == 0 and "unavailable" not in command.output
    with jobs.store.open() as db:
        assert db.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0] == "failed"
        for table in ("chunks", "files", "blocks"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    with pytest.raises(ConnectionProblem, match="permission_denied"):
        jobs.cancel(job)


def test_redacted_quote_stays_counted_and_has_no_hidden_text(jobs, target, profile, monkeypatch):
    import json
    import sqlite3
    from contextlib import closing

    from wechat_mcp.db.shards import md5_table

    team = target.model_copy(update={"session": "demo_team@chatroom"})
    body = (
        "<msg><appmsg><type>57</type><title>visible answer</title><refermsg>"
        "<fromusr>wxid_alice</fromusr><displayname>Alice</displayname>"
        "<content>private needle</content></refermsg></appmsg></msg>"
    )
    with closing(sqlite3.connect(profile.snapshot() / "decrypted/message/message_0.db")) as db, db:
        db.execute(
            f'UPDATE "{md5_table(team.session)}" SET local_type=49,message_content=? WHERE server_id=5102', (body,)
        )
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "wxid_alice")
    job = start(jobs, team, "chat")
    result = jobs.run(job)
    assert result["processed"] == result["total"] == 1 and result["state"] == "completed"
    text = json.loads(collect(jobs, job, "chat.jsonl"))
    assert "visible answer" in text["text"] and "private needle" not in text["text"]
    assert not jobs.sources.search(Login(instance=team.instance, generation=1), "private needle")["results"]


def test_missing_original_inbox_keeps_thumbnail_and_normal_images(jobs, target):
    with jobs.library(target) as lib:
        data = lib.view.media.media_inbox(session=target.session)
        assert "5302" in {row["server_id"] for row in data["items"]}
        assert "5001" not in {row["server_id"] for row in data["items"]}


def test_progress_and_cancel_survive_disconnection_without_exposing_files(jobs, target, profile):
    from tests.media_jobs.test_stdio import cli

    job_id = start(jobs, target, "chat", include_media=True)
    assert jobs.run(job_id)["state"] == "running"
    published = start(jobs, target, "media", sid="5300")
    assert jobs.run(published)["state"] == "completed"
    reg = rows(profile)[0]
    publish(profile, {**reg, "connected": False})
    info = jobs.get(job_id)
    assert info["progress_only"] and info["processed"] == 8 and info["items"] == []
    assert jobs.get(published)["items"] == []
    with pytest.raises(ConnectionProblem, match="no_eligible_instance"):
        jobs.read(published, "media.bin")
    with pytest.raises(ConnectionProblem, match="no_eligible_instance"):
        jobs.save(published)
    assert jobs.run(job_id)["state"] == "paused"
    assert jobs.cancel(job_id)["state"] == "cancelled"
    offline = cli("companion", "media-job", "get", "--profile", profile.root, payload={"job_id": job_id})
    assert offline["progress_only"] and offline["state"] == "cancelled"
    publish(profile, reg)
    assert jobs.get(job_id)["published_bytes"] == 0
    assert jobs.get(published)["items"][0]["name"] == "media.bin"


@pytest.mark.parametrize(
    "change",
    [
        {"logged_in": False},
        {"enabled": False},
        {"generation": 2},
        {"observed_at": 1},
        {"grants": ["read"]},
        {"conversations": []},
    ],
)
def test_offline_progress_does_not_revive_revoked_registrations(jobs, profile, target, change):
    job_id = start(jobs, target, "chat")
    jobs.sources.manager.close()
    publish(profile, {**rows(profile)[0], **change})
    for read in (jobs.get, jobs.cancel):
        with pytest.raises(ConnectionProblem):
            read(job_id)
    assert jobs.store.get(job_id).state == "queued"


@pytest.mark.parametrize("replace", [False, True])
def test_only_its_own_interrupted_save_is_reclaimed(jobs, target, profile, replace):
    import subprocess
    import sys
    from pathlib import Path

    job = start(jobs, target, "media", sid="5300")
    assert jobs.run(job)["state"] == "completed"
    script = """
import os,sys
from pathlib import Path
from wechat_mcp.companion.profile import Profile
from wechat_mcp.media_jobs.store import Store
from wechat_mcp.media_jobs.materialize import destination

store=Store(Profile(Path(sys.argv[1])))
with destination(store,store.get(sys.argv[2])) as (stage,dest):
    with os.fdopen(os.open(stage/"media.bin", os.O_WRONLY | os.O_CREAT | os.O_EXCL,0o600),"wb") as output:
        output.write(b"interrupted")
    os._exit(77)
"""
    process = subprocess.run([sys.executable, "-c", script, str(profile.root), job], timeout=15, check=False)
    assert process.returncode == 77
    stage = jobs.store.root / (".export-" + job)
    assert (stage / "media.bin").read_bytes() == b"interrupted"
    assert not (jobs.store.root / job).exists()
    if replace:
        stage.rename(stage.with_name("old-copy"))
        stage.mkdir(mode=0o700)
        (stage / "media.bin").write_bytes(b"unrelated")
        with pytest.raises(ConnectionProblem, match="unrecognized_stage"):
            jobs.save(job)
        assert (stage / "media.bin").read_bytes() == b"unrelated"
        assert not (jobs.store.root / job).exists()
    else:
        materialized = jobs.save(job)
        assert not stage.exists()
        assert (Path(materialized["directory"]) / "media.bin").read_bytes() == b"local offline checklist\n"
        with jobs.store.open() as db:
            assert not db.execute("SELECT 1 FROM saving").fetchone()

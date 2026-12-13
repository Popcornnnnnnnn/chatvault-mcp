# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""A revoked permission must not revive work, even when later settings look identical."""

import json
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from tests.desk.helpers import LOGIN, approve, intent, message, update
from tests.desk.test_alerts import entry
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.desk.api import Local
from wechat_mcp.desk.window import Windows
from wechat_mcp.social.demo import ALICE, BOB


def test_disabling_then_reenabling_never_restores_the_old_queue(desk, clock):
    update(desk, "enable", row="launch", enabled=True)
    a = desk.observe(LOGIN, message(clock, 1))["operation_id"]
    b = desk.observe(LOGIN, message(clock, 2))["operation_id"]
    token, _ = desk.operations._reserve(LOGIN, b)
    assert token
    update(desk, "settings", appearance={"theme": "dark"})
    assert desk.receipt(LOGIN, a)["state"] == "queued"
    stop = intent(desk, "enable", row="launch", enabled=False)
    preview = desk.review(LOGIN, stop)
    assert preview["plan"]["affected_operations"] == 2
    desk.confirm(LOGIN, stop, approve(preview))
    update(desk, "enable", row="launch", enabled=True)
    assert desk.operations.advance(LOGIN, a)["state"] == "blocked"
    with pytest.raises(ConnectionProblem, match="stale_grant"):
        desk.operations._apply(LOGIN, b, token)
    assert desk.operations.get(LOGIN, b, True)["state"] == "unknown"
    with desk.store.open(LOGIN) as ctx:
        assert ctx.db.execute("SELECT count(*) FROM effects").fetchone()[0] == 0


def test_restricted_event_cannot_appear_in_an_echo_part(desk, clock):
    rule = desk.settings(LOGIN)["settings"]["book"]["recipes"]["launch"]
    rule["candidates"] = [{"id": "echo", "parts": [{"kind": "text", "text": "Received {text}"}]}]
    update(desk, "edit", recipe=rule)
    update(desk, "enable", row="launch", enabled=True)
    update(desk, "settings", recalls={"enabled": True, "kinds": ["text"], "deny": [ALICE]})
    phrase = "Checklist with unique private sentence"
    blocked = desk.observe(LOGIN, message(clock, text=phrase))
    assert blocked["reason"] == "source_not_retained" and "operation_id" not in blocked
    with desk.store.open(LOGIN) as ctx:
        assert phrase not in "\n".join(ctx.db.iterdump())
    other = desk.observe(LOGIN, message(clock, 2, text=phrase, sender=BOB))
    assert other["status"] == "queued"
    update(desk, "settings", recalls={"enabled": False})
    assert desk.receipt(LOGIN, other["operation_id"])["state"] == "retired"
    with desk.store.open(LOGIN) as ctx:
        assert phrase not in "\n".join(ctx.db.iterdump())


def test_intake_window_checks_both_occurrence_and_processing(desk, clock):
    update(desk, "enable", row="launch", enabled=True)
    update(desk, "settings", schedule={"timezone": "UTC", "window": {"start": 540, "end": 1020}})
    clock.now = int(datetime(2026, 11, 20, 8, tzinfo=timezone.utc).timestamp())
    delayed = message(clock, 1)
    skipped = desk.observe(LOGIN, message(clock, 2))
    assert skipped["reason"] == "outside_window"
    clock.now += 3600
    assert desk.observe(LOGIN, delayed)["reason"] == "outside_window"
    assert desk.observe(LOGIN, message(clock, 2).model_copy(update={"occurred": delayed.occurred}))["duplicate"]
    permitted = desk.observe(LOGIN, message(clock, 3))
    clock.now += 8 * 3600
    assert desk.operations.advance(LOGIN, permitted["operation_id"])["state"] == "blocked"


def test_override_can_replace_default_pause_but_not_account_pause(desk, clock):
    settings = {"enabled": True, "default": {"pause_until": clock.now + 300}, "overrides": {BOB: {"pause_until": 0}}}
    update(desk, "settings", payments=settings)
    desk.observe(LOGIN, entry(clock, "paused-default", ALICE, ALICE))
    desk.observe(LOGIN, entry(clock, "open", BOB, BOB))
    assert [item["peer"] for item in desk.dashboard(LOGIN)["notices"]] == [BOB]
    update(desk, "settings", payments={**settings, "pause_until": clock.now + 300})
    desk.observe(LOGIN, entry(clock, "account-pause", BOB, BOB))
    assert len(desk.notices(LOGIN)["items"]) == 1
    assert desk.payments(LOGIN)["total"] == 3


def test_explicit_history_scope_and_policy_replacement(desk, clock, profile):
    update(desk, "settings", recalls={"enabled": False})
    prior = message(clock, 1)
    old = desk.observe(LOGIN, prior)
    assert "record" not in old
    profile.update(grants=["read", "events", "write"])
    assert desk.status(LOGIN)["rules"] == 0
    assert not desk.settings(LOGIN)["settings"]["recalls"]["enabled"]
    assert "record" not in desk.observe(LOGIN, message(clock, 2))
    assert update(desk, "clear", collection="decisions")["removed"] == 1
    assert desk.decisions(LOGIN)["total"] == 0
    assert update(desk, "clear", collection="decisions", all_epochs=True)["removed"] == 1
    with pytest.raises(ConnectionProblem, match="scope_changed"):
        desk.observe(LOGIN, prior)


def test_view_stamps_block_outdated_observations_and_controls(desk, clock, social, profile):
    local = Local(social)
    window = Windows([local])
    ref = local.desk.store.id

    def run(op, **fields):
        return json.loads(window.answer(json.dumps({"op": op, "profile": ref, **fields}).encode()))

    stamp = run("dashboard")["view_stamp"]
    assert run("reveal")["code"] == "view_required"
    assert run("status", view=stamp)["state"] == "ok"
    assert run("review", view=stamp, args={"intent": {"bad": True}})["code"] == "invalid_input"
    update(desk, "enable", row="launch", enabled=True)
    stale = run("observe", view=stamp, args={"observation": message(clock).model_dump()})
    assert stale["code"] == "view_changed" and not desk.decisions(LOGIN)["total"]
    stamp = run("dashboard")["view_stamp"]
    profile.update(grants=["read", "events"])
    assert run("status", view=stamp)["code"] == "view_changed"
    assert run("status", view=run("dashboard")["view_stamp"])["state"] == "ok"
    profile.update(enabled=False)
    assert run("dashboard")["state"] == "unavailable"


def test_crashed_writer_leaves_no_partial_alerts_for_first_reader(desk, clock):
    desk.observe(LOGIN, entry(clock))
    path = desk.store.path
    crash = """
import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=2")
db.execute("BEGIN IMMEDIATE")
db.execute("DELETE FROM alerts")
db.execute("UPDATE owner SET binding='incomplete'")
db.executemany("INSERT INTO retired VALUES(?)",[(str(i)*500,) for i in range(256)])
os._exit(29)
"""
    proc = subprocess.run([sys.executable, "-I", "-S", "-c", crash, str(path)], capture_output=True, timeout=15)
    assert proc.returncode == 29
    journal = path.with_name(path.name + "-journal")
    assert journal.is_file()
    assert desk.notices(LOGIN)["items"] == [{"private": True}]
    with desk.store.open(LOGIN) as ctx:
        assert not ctx.db.execute("SELECT * FROM retired").fetchall()
        assert ctx.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not journal.exists()


def test_owner_can_try_one_disabled_rule_without_altering_a_cursor(desk, clock):
    from wechat_mcp.desk.api import READ

    assert "try_rule" not in READ
    event = message(clock)
    assert desk.evaluate(LOGIN, event)["reason"] == "no_match"
    before = desk.dashboard(LOGIN)
    trial = desk.try_rule(LOGIN, event, "launch")
    assert trial["status"] == "preview" and trial["candidate"] == "first"
    assert trial["parts"] == ["text", "file"]
    assert desk.dashboard(LOGIN) == before
    with pytest.raises(ConnectionProblem, match="rule_unavailable"):
        desk.try_rule(LOGIN, event, "gone")
    update(desk, "enable", row="launch", enabled=True)
    assert desk.observe(LOGIN, event)["candidate"] == "first"


def test_review_that_expires_inside_commit_must_roll_back(desk, clock, monkeypatch):
    from wechat_mcp.desk import owner

    req = intent(desk, "enable", row="launch", enabled=True)
    approval = approve(desk.review(LOGIN, req))
    real = owner._project

    def slow(*args, **kwargs):
        result = real(*args, **kwargs)
        clock.now += owner.TTL
        return result

    monkeypatch.setattr(owner, "_project", slow)
    with pytest.raises(ConnectionProblem, match="preview_expired"):
        desk.confirm(LOGIN, req, approval)
    assert desk.status(LOGIN)["enabled"] == 0


def test_committed_unknown_only_closes_its_own_part_after_disable(desk, clock):
    update(desk, "enable", row="launch", enabled=True)
    op = desk.observe(LOGIN, message(clock))["operation_id"]
    token, _ = desk.operations._reserve(LOGIN, op)
    desk.operations._apply(LOGIN, op, token)
    update(desk, "enable", row="launch", enabled=False)
    update(desk, "enable", row="launch", enabled=True)
    result = desk.operations.get(LOGIN, op, True)
    assert result["state"] == "blocked"
    assert [part["state"] for part in result["parts"]] == ["simulated", "blocked"]
    assert desk.operations.advance(LOGIN, op) == result


def test_unsafe_name_after_render_is_a_single_skipped_decision(desk, social, clock):
    from tests.social.conftest import change

    with social.read(LOGIN) as view:
        contact = view.contact(ALICE)
    change(social, contacts={ALICE: contact.changed(remark="wxid_" + "synthetic_demo_name")})
    update(desk, "enable", row="launch", enabled=True)
    event = message(clock)
    first = desk.observe(LOGIN, event)
    assert first["status"] == "skipped" and first["reason"] == "unsafe_rendered_text"
    assert desk.observe(LOGIN, event)["duplicate"]
    assert desk.decisions(LOGIN)["total"] == 1
    with desk.store.open(LOGIN) as ctx:
        assert ctx.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0


def test_closed_first_match_never_falls_through_to_a_generic_reply(desk, clock):
    clock.now = int(datetime(2026, 12, 1, 18, tzinfo=timezone.utc).timestamp())
    update(desk, "settings", schedule={"timezone": "UTC"})
    book = desk.settings(LOGIN)["settings"]["book"]
    update(
        desk,
        "edit",
        recipe={**book["recipes"]["follow"], "match": {"mode": "any"}, "window": {"start": 540, "end": 1020}},
    )
    update(desk, "enable", row="follow", enabled=True)
    update(desk, "enable", row="hello", enabled=True)
    event = message(clock, peer=ALICE, text="Hello")
    assert desk.try_rule(LOGIN, event, "hello")["status"] == "preview"
    result = desk.observe(LOGIN, event)
    assert result["rule"] == "follow" and result["reason"] == "outside_window" and "operation_id" not in result


def test_uninitialized_store_and_duplicate_instances_never_expose_a_path(profile, binary):
    from click.testing import CliRunner

    from tests.companion.test_connections import rows
    from wechat_mcp.cli import main
    from wechat_mcp.companion.client import Registration

    (item,) = rows(profile)
    data = {"version": 1, "instances": [item, dict(item, generation=2)]}
    with pytest.raises(ConnectionProblem, match="invalid_registration"):
        Registration.decode(json.dumps(data).encode())
    flags = ["--profile", str(profile.root), "--companion", str(binary)]
    for cmd in (["client-config", "--desktop-tools"], ["desk", "status"]):
        result = CliRunner().invoke(main, ["companion", *cmd, *flags], input=json.dumps({"login": LOGIN.model_dump()}))
        assert result.exit_code == 1 and str(profile.root) not in result.output
        assert "Traceback" not in result.output and not result.stdout
    assert not (profile.root / "desktop").exists()

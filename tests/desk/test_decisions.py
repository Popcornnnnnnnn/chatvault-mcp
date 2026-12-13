# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import pytest

from tests.desk.helpers import LOGIN, approve, intent, message, update
from wechat_mcp.companion.profile import ConnectionProblem


def test_one_decision_and_separate_ordered_parts(desk, clock):
    assert desk.status(LOGIN)["enabled"] == 0
    update(desk, "enable", row="launch", enabled=True)
    msg = message(clock, kind="tap", triggers=["mention", "all", "tap"])
    assert desk.evaluate(LOGIN, msg)["parts"] == ["text", "file"]
    assert desk.decisions(LOGIN)["total"] == 0
    result = desk.observe(LOGIN, msg)
    assert result["status"] == "queued"
    op = result["operation_id"]
    assert desk.observe(LOGIN, msg.model_copy(update={"triggers": []}))["operation_id"] == op
    assert desk.decisions(LOGIN)["total"] == 1
    one = desk.operations.advance(LOGIN, op)
    assert [p["state"] for p in one["parts"]] == ["simulated", "pending"]
    final = desk.operations.advance(LOGIN, op, steps=8)
    assert final["state"] == "simulated" and final["fixture_verified"]
    assert desk.receipt(LOGIN, op) == final
    with desk.store.open(LOGIN) as ctx:
        items = ctx.db.execute("SELECT content FROM effects ORDER BY position").fetchall()
    assert items[0][0].endswith(b"Alice.") and items[1][0] == b"offline attachment\n"


def test_preview_required_and_stale_does_not_enable(desk, clock):
    req = intent(desk, "enable", row="launch", enabled=True)
    plan = desk.review(LOGIN, req)
    assert desk.status(LOGIN)["enabled"] == 0
    with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
        desk.confirm(LOGIN, req, approve(plan, approved=False))
    update(desk, "enable", row="hello", enabled=True)
    with pytest.raises(ConnectionProblem, match="stale_revision"):
        desk.confirm(LOGIN, req, approve(plan))
    new = intent(desk, "enable", row="launch", enabled=True)
    approval = approve(desk.review(LOGIN, new))
    clock.now += 120
    with pytest.raises(ConnectionProblem, match="preview_expired"):
        desk.confirm(LOGIN, new, approval)


def test_share_clone_split_reorder_undo_and_exact_priority(desk, clock):
    from wechat_mcp.social.demo import ALICE, BOB, PEER

    def current():
        return desk.settings(LOGIN)["settings"]["book"]

    update(desk, "share", row="follow", new_id="shared", peers=[PEER])
    update(desk, "clone", row="follow", new_id="copy", peers=[ALICE])
    update(desk, "split", row="follow", new_id="separate", peers=[BOB])
    binding = {item["id"]: item for item in current()["rows"]}
    assert binding["follow"]["peers"] == [ALICE] and binding["shared"]["recipe"] == "follow"
    assert binding["separate"]["recipe"] == "separate"
    original = current()["recipes"]["follow"]
    update(desk, "edit", recipe={**original, "title": "Shared update", "match": {"mode": "any"}})
    book = current()
    assert book["recipes"]["copy"]["title"] == book["recipes"]["separate"]["title"] == original["title"]
    assert book["recipes"][binding["shared"]["recipe"]]["title"] == "Shared update"
    for key in ["hello", "copy", "shared", "follow"]:
        update(desk, "enable", row=key, enabled=True)
    incoming = message(clock, peer=ALICE, text="Update please")
    order = [r["id"] for r in current()["rows"]]
    assert desk.evaluate(LOGIN, incoming)["rule"] == "follow"
    assert desk.evaluate(LOGIN, message(clock, peer=PEER, sender=PEER, text="Hello"))["rule"] == "shared"
    update(desk, "reorder", rows=order[::-1])
    assert desk.evaluate(LOGIN, incoming)["rule"] == "copy"
    update(desk, "remove", row="copy")
    assert desk.evaluate(LOGIN, incoming)["rule"] == "follow"
    update(desk, "undo")
    assert [r["id"] for r in current()["rows"]] == order[::-1]
    assert desk.observe(LOGIN, incoming)["rule"] == "copy"
    assert desk.decisions(LOGIN)["total"] == 1
    with pytest.raises(ConnectionProblem, match="incomplete_order"):
        desk.review(LOGIN, intent(desk, "reorder", rows=["copy"]))


def test_default_exclusions_self_loop_and_decision_purge(desk, clock):
    from wechat_mcp.social.demo import ALICE, BOB, TEAM

    update(desk, "enable", row="launch", enabled=True)
    with desk.store.open(LOGIN) as ctx:
        actor = ctx.actor
    for i, (who, origin) in enumerate([(actor, "incoming"), (ALICE, "desk"), (BOB, "automated"), (BOB, "self")]):
        assert desk.observe(LOGIN, message(clock, i, sender=who, origin=origin))["reason"] == "loop_prevented"
    update(desk, "settings", schedule={"exclude": [ALICE]})
    assert desk.observe(LOGIN, message(clock, 10))["reason"] == "excluded"
    msg = message(clock, 11, text="Checklist hidden body", sender=BOB)
    op = desk.observe(LOGIN, msg)["operation_id"]
    assert desk.decisions(LOGIN, status="queued", peer=TEAM)["total"] == 1
    assert desk.decisions(LOGIN, query="loOP")["total"] == 4
    assert "hidden body" not in str(desk.decisions(LOGIN))
    with desk.store.open(LOGIN) as ctx:
        assert "hidden body" not in str([tuple(row) for row in ctx.db.execute("SELECT * FROM decisions")])
    assert update(desk, "clear", collection="decisions")["removed"] == 6
    assert desk.decisions(LOGIN)["total"] == 0
    assert desk.observe(LOGIN, msg)["duplicate"] is True
    assert desk.observe(LOGIN, msg)["operation_id"] == op
    assert desk.decisions(LOGIN)["total"] == 0
    with pytest.raises(ConnectionProblem, match="event_conflict"):
        desk.observe(LOGIN, msg.model_copy(update={"text": "new body"}))


def test_restart_preserves_independent_cursors_and_peer_overrides(desk, clock, profile, binary):
    from tests.social.conftest import connect
    from wechat_mcp.desk.service import Desk
    from wechat_mcp.desk.store import Store
    from wechat_mcp.social.demo import ALICE, BOB

    def delay(seconds):
        return {"mode": "fixed", "seconds": seconds}

    recipe = {
        "id": "follow",
        "title": "Test",
        "delay": delay(5),
        "interval": 4,
        "candidates": [
            {"id": key, "enabled": key != "disabled", "parts": [{"kind": "text", "text": key}]}
            for key in ["a", "disabled", "b"]
        ],
    }
    update(desk, "edit", recipe=recipe)
    update(desk, "enable", row="follow", enabled=True)
    update(desk, "settings", schedule={"delay": delay(7), "peers": {BOB: {"delay": delay(2), "interval": 10}}})
    incoming = message(clock, peer=ALICE)
    first = desk.observe(LOGIN, incoming)
    assert first["candidate"] == "a" and first["due_at"] == clock.now + 5
    assert desk.operations.advance(LOGIN, first["operation_id"])["state"] == "queued"
    with connect(profile, binary) as access:
        fresh = Desk(Store(access, clock))
        second = fresh.observe(LOGIN, message(clock, 2, peer=ALICE))
        assert second["candidate"] == "b" and second["due_at"] == clock.now + 9
        bob = fresh.observe(LOGIN, message(clock, peer=BOB, sender=BOB))
        assert bob["candidate"] == "a" and bob["due_at"] == clock.now + 2
        assert fresh.observe(LOGIN, message(clock, 2, peer=BOB, sender=BOB))["due_at"] == clock.now + 12
        clock.now -= 1
        assert fresh.observe(LOGIN, message(clock, 3, peer=BOB, sender=BOB))["reason"] == "clock_regression"
        clock.now += 6
        assert fresh.operations.advance(LOGIN, first["operation_id"])["state"] == "simulated"
        update(fresh, "enable", row="follow", enabled=False)
        clock.now += 7
        assert fresh.operations.advance(LOGIN, second["operation_id"])["state"] == "blocked"


def test_account_delay_random_choice_and_peer_stop(desk, clock):
    from wechat_mcp.social.demo import TEAM

    book = desk.settings(LOGIN)["settings"]["book"]
    update(desk, "edit", recipe={**book["recipes"]["launch"], "order": "random"})
    update(desk, "enable", row="launch", enabled=True)
    update(desk, "settings", schedule={"delay": {"mode": "random", "seconds": 2, "maximum": 9}})
    event = message(clock)
    preview = desk.evaluate(LOGIN, event)
    saved = desk.observe(LOGIN, event)
    assert saved["candidate"] == preview["candidate"]
    assert clock.now + 2 <= saved["due_at"] == preview["due_at"] <= clock.now + 9
    update(desk, "settings", schedule={"peers": {TEAM: {"enabled": False}}})
    assert desk.observe(LOGIN, message(clock, 2))["reason"] == "excluded"

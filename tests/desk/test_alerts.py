# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import json
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from tests.desk.helpers import LOGIN, approve, intent, update
from tests.social.conftest import change
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.desk.events import Payment
from wechat_mcp.social.demo import ALICE, BOB, GUEST, TEAM


def entry(
    clock,
    key="one",
    peer=TEAM,
    sender=ALICE,
    kind="packet",
    *,
    outcome="unknown",
    amount=None,
    event=None,
    evidence_id=None,
    currency="CNY",
    event_id=None,
):
    event = event or ("arrival" if outcome == "unknown" else "outcome")
    return Payment(
        event=event,
        peer=peer,
        sender=sender,
        kind=kind,
        event_id=event_id or f"{key}-{event}",
        transaction_id=key,
        occurred=clock.now,
        outcome=outcome,
        amount_minor=amount,
        evidence_id=evidence_id,
        currency=currency,
    )


def test_arrival_and_evidenced_totals_by_currency(desk, clock):
    desk.observe(LOGIN, entry(clock))
    assert desk.payments(LOGIN)["counts"] == {"unknown": 1}
    assert desk.reveal(LOGIN)["totals_minor"] == {}
    for kwargs in (
        {"outcome": "unknown", "amount": 100},
        {"outcome": "received", "amount": 100},
        {"outcome": "returned", "amount": 100, "evidence_id": "ref"},
        {"outcome": "received", "amount": 1.4, "evidence_id": "ref"},
    ):
        with pytest.raises(ValidationError):
            entry(clock, **kwargs)
    cash = entry(clock, outcome="received", amount=45721, evidence_id="ref1")
    result = desk.observe(LOGIN, cash)
    assert desk.observe(LOGIN, cash)["duplicate"]
    desk.observe(
        LOGIN,
        entry(
            clock,
            key="two",
            peer=BOB,
            sender=BOB,
            kind="transfer",
            outcome="received",
            amount=123,
            currency="HKD",
            evidence_id="ref2",
        ),
    )
    desk.observe(LOGIN, entry(clock, key="three", outcome="returned", evidence_id="ref3"))
    desk.observe(LOGIN, entry(clock, key="four", outcome="received", evidence_id="ref4"))
    assert desk.reveal(LOGIN)["totals_minor"] == {"CNY": 45721, "HKD": 123}
    assert desk.reveal(LOGIN, TEAM)["totals_minor"] == {"CNY": 45721}
    assert desk.payments(LOGIN)["counts"] == {"received": 3, "returned": 1}
    assert "amount_minor" not in json.dumps(desk.dashboard(LOGIN))
    assert "totals_minor" not in desk.payments(LOGIN)
    assert all(item == {"private": True} for item in desk.notices(LOGIN)["items"])
    assert len(desk.notices(LOGIN)["items"]) == 5
    with pytest.raises(ConnectionProblem, match="duplicate_evidence"):
        desk.observe(LOGIN, entry(clock, key="five", outcome="received", amount=200, evidence_id="ref1"))
    with pytest.raises(ConnectionProblem, match="outcome_conflict"):
        desk.observe(LOGIN, entry(clock, event_id="edited", outcome="received", amount=999, evidence_id="ref1"))
    with pytest.raises(ConnectionProblem, match="transaction_conflict"):
        desk.observe(LOGIN, entry(clock, peer=BOB, sender=BOB))
    assert update(desk, "clear", collection="payments", record=result["record"])["removed"] == 1
    assert desk.reveal(LOGIN)["totals_minor"] == {"HKD": 123}
    assert len(desk.notices(LOGIN)["items"]) == 3
    assert desk.observe(LOGIN, entry(clock, event_id="again"))["status"] == "ignored"
    with pytest.raises(ConnectionProblem, match="duplicate_evidence"):
        desk.observe(LOGIN, entry(clock, key="six", outcome="received", amount=5, evidence_id="ref1"))


def test_pause_quiet_overrides_exclusion_and_approval(desk, clock):
    clock.now = int(datetime(2026, 12, 1, 16, 30, tzinfo=timezone.utc).timestamp())
    quiet = {"start": 1320, "end": 420}
    policy = dict(
        enabled=True,
        dm={"title": "Direct"},
        group={"title": "Room", "quiet": quiet},
        overrides={BOB: {"title": "Personal", "body": "{kind} {outcome}", "destination": ALICE}},
        deny=[GUEST],
    )
    update(desk, "settings", payments=policy)
    desk.observe(LOGIN, entry(clock))
    assert desk.payments(LOGIN)["total"] == 1 and not desk.notices(LOGIN)["items"]
    assert desk.observe(LOGIN, entry(clock, key="guest", sender=GUEST))["status"] == "ignored"
    desk.observe(LOGIN, entry(clock, "direct", ALICE, ALICE))
    observed = desk.observe(
        LOGIN, entry(clock, "bob", BOB, BOB, "transfer", outcome="received", amount=4103, evidence_id="ok")
    )
    notices = desk.dashboard(LOGIN)["notices"]
    assert {n["title"] for n in notices} == {"Personal", "Direct"}
    assert not any("4103" in n["body"] for n in notices)
    args = dict(source=BOB, destination=ALICE, record=observed["record"], representation="payment_notice")
    with pytest.raises(ConnectionProblem, match="forward_denied"):
        desk.review(LOGIN, intent(desk, "forward_payment", **{**args, "destination": TEAM}))
    op = update(desk, "forward_payment", **args)["operation_id"]
    assert desk.operations.advance(LOGIN, op)["state"] == "simulated"
    with desk.store.open(LOGIN) as ctx:
        assert ctx.db.execute("SELECT content FROM effects").fetchone()[0] == b"transfer received"
    policy["pause_until"] = clock.now + 60
    update(desk, "settings", payments=policy)
    desk.observe(LOGIN, entry(clock, "paused", BOB, BOB))
    assert len(desk.notices(LOGIN)["items"]) == 2
    with pytest.raises(ConnectionProblem, match="alerts_paused"):
        desk.review(LOGIN, intent(desk, "forward_payment", **args))
    clock.now += 60
    desk.observe(LOGIN, entry(clock, "active", BOB, BOB))
    assert len(desk.notices(LOGIN)["items"]) == 3
    assert update(desk, "clear", collection="payments", peer=BOB)["removed"] == 3
    assert desk.payments(LOGIN)["total"] == 2
    assert desk.receipt(LOGIN, op)["state"] == "retired"


def test_changed_cleanup_set_rejects_stale_confirmation(desk, clock):
    desk.observe(LOGIN, entry(clock))
    clean = intent(desk, "clear", collection="payments")
    decision = approve(desk.review(LOGIN, clean))
    desk.observe(LOGIN, entry(clock, key="next"))
    with pytest.raises(ConnectionProblem, match="stale_preview"):
        desk.confirm(LOGIN, clean, decision)
    assert desk.payments(LOGIN)["total"] == 2


def test_only_adjacent_complete_group_observations_report_departures(desk, social):
    update(desk, "settings", departures={"enabled": True, "notice": "{sender} left {peer}"})
    first = desk.refresh(LOGIN, TEAM)
    assert first["baseline"] and first["notices"] == 0
    with social.read(LOGIN) as view:
        origin = view.group(TEAM)
    minus = [r for r in origin.members if r.id != GUEST]
    partial = origin.changed(complete=False, members=minus)
    change(social, groups={TEAM: partial})
    assert not desk.refresh(LOGIN, TEAM)["complete"]
    complete = partial.changed(complete=True)
    change(social, groups={TEAM: complete})
    assert desk.refresh(LOGIN, TEAM)["baseline"]
    assert desk.notices(LOGIN)["items"] == []
    less = complete.changed(members=[r for r in minus if r.id != BOB])
    change(social, groups={TEAM: less})
    assert desk.refresh(LOGIN, TEAM)["notices"] == 1 and desk.refresh(LOGIN, TEAM)["notices"] == 0
    (alert,) = desk.dashboard(LOGIN)["notices"]
    assert "Bob left Launch Squad" in alert["body"]
    assert desk.profile(LOGIN, alert["profile"])["id"] == BOB
    assert desk.notices(LOGIN)["items"] == [{"private": True}]
    assert update(desk, "clear", collection="departures")["removed"] == 1


def test_group_badges_follow_actual_roles_and_selected_colors(desk, social):
    def roles():
        team = next(g for g in desk.dashboard(LOGIN)["groups"] if g["id"] == TEAM)
        return {i["id"]: i.get("color") for i in team["members"]}

    update(desk, "settings", appearance={"owner": "rose", "admin": "jade"})
    with social.read(LOGIN) as view:
        group = view.group(TEAM)
        actor = view.actor
    assert roles()[actor] == "jade" and roles()[ALICE] == "rose" and roles()[BOB] is None
    members = [
        m.model_copy(update={"role": "admin" if m.id == BOB else "member"}) if m.id in (actor, BOB) else m
        for m in group.members
    ]
    change(social, groups={TEAM: group.changed(members=members)})
    assert roles()[actor] is None and roles()[BOB] == "jade"

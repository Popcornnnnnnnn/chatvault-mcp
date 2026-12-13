# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import json

import pytest

from tests.desk.helpers import LOGIN, approve, intent, message, update
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.desk.events import KINDS, Recall
from wechat_mcp.social.demo import ALICE, BOB, TEAM


def tip(clock, n, kind="text", sender=ALICE, event="recall", peer=TEAM):
    return Recall(
        event_id=f"{event}-{n}",
        event=event,
        peer=peer,
        sender=sender,
        occurred=clock.now,
        original_id=f"id-{n}",
        kind=kind,
    )


def test_own_other_disappearance_and_notice_only_are_distinct(desk, clock):
    with desk.store.open(LOGIN) as ctx:
        actor = ctx.actor
    desk.observe(LOGIN, message(clock, 1, sender=actor))
    desk.observe(LOGIN, message(clock, 2))
    desk.observe(LOGIN, tip(clock, 1, sender=actor))
    desk.observe(LOGIN, tip(clock, 2, event="missing"))
    desk.observe(LOGIN, tip(clock, 3))
    rows = desk.recalls(LOGIN)["items"]
    assert {r["state"] for r in rows} == {"retained", "missing_snapshot", "notice_only"}
    assert all("text" not in r for r in rows)
    assert next(r for r in rows if r["own"])["has_content"]
    desk.observe(LOGIN, message(clock, 3, text="Late text must never reconstruct a recall"))
    assert not next(r for r in desk.recalls(LOGIN)["items"] if r["state"] == "notice_only")["has_content"]
    desk.observe(LOGIN, tip(clock, 2))
    assert sum(i["has_content"] for i in desk.recalls(LOGIN)["items"]) == 2


def test_kind_matrix_and_distinct_forward_representations(desk, clock):
    grants = [k for k in KINDS if k != "unknown"]
    settings = desk.settings(LOGIN)["settings"]["recalls"]
    settings["forwards"] = [dict(source=TEAM, destination=BOB, kinds=grants)]
    update(desk, "settings", recalls=settings)
    assets = dict(image="photo", video="video", voice="voice", file="file", sticker="animation")
    for n, kind in enumerate(KINDS):
        desk.observe(LOGIN, message(clock, n, kind=kind, asset=assets.get(kind), text="Sample"))
        ref = desk.observe(LOGIN, tip(clock, n, kind))["record"]
        fields = dict(source=TEAM, record=ref, destination=BOB, representation=kind)
        if kind == "unknown":
            with pytest.raises(ConnectionProblem, match="forward_denied"):
                desk.review(LOGIN, intent(desk, "forward_recall", **fields))
            continue
        receipt = update(desk, "forward_recall", **fields)
        result = desk.operations.advance(LOGIN, receipt["operation_id"])
        assert result["state"] == "simulated" and result["parts"][0]["kind"] == kind
    assert {r["kind"] for r in desk.recalls(LOGIN)["items"]} == set(KINDS)
    with desk.store.open(LOGIN) as ctx:
        records = dict(ctx.db.execute("SELECT kind,content FROM effects"))
    assert records["sticker"].startswith(b"GIF") and records["voice"].startswith(b"RIFF")
    assert "unknown" not in records and len(records) == len(KINDS) - 1


def test_source_destination_kind_denial_and_scrub_on_exclusion(desk, clock):
    desk.observe(LOGIN, message(clock, 1, text="retained until excluded", kind="quote"))
    ref = desk.observe(LOGIN, tip(clock, 1, "quote"))["record"]
    fields = dict(source=TEAM, record=ref, destination=BOB, representation="quote")
    with pytest.raises(ConnectionProblem, match="forward_denied"):
        desk.review(LOGIN, intent(desk, "forward_recall", **fields))
    settings = desk.settings(LOGIN)["settings"]["recalls"]
    settings.update(mask=False, forwards=[dict(source=TEAM, destination=BOB, kinds=["quote"])])
    update(desk, "settings", recalls=settings)
    assert desk.dashboard(LOGIN)["recalls"][0]["text"] == "retained until excluded"
    for wrong in ({"destination": ALICE}, {"source": BOB}, {"representation": "link"}):
        with pytest.raises(ConnectionProblem):
            desk.review(LOGIN, intent(desk, "forward_recall", **{**fields, **wrong}))
    op = update(desk, "forward_recall", **fields)["operation_id"]
    assert desk.operations.advance(LOGIN, op)["state"] == "simulated"
    settings["deny"] = [TEAM]
    req = intent(desk, "settings", recalls=settings)
    preview = desk.review(LOGIN, req)
    assert preview["plan"]["purge_count"] == 1
    desk.confirm(LOGIN, req, approve(preview))
    assert desk.receipt(LOGIN, op)["state"] == "retired"
    assert not desk.recalls(LOGIN)["items"] and not desk.notices(LOGIN)["items"]
    result = desk.observe(LOGIN, message(clock, 2, text="never retain this"))
    assert "record" not in result
    with desk.store.open(LOGIN) as ctx:
        assert not ctx.db.execute("SELECT 1 FROM effects").fetchone()
        assert not ctx.db.execute("SELECT 1 FROM archive").fetchone()
        assert ctx.db.execute("SELECT payload FROM parts").fetchone()[0] is None
        dump = "".join(ctx.db.iterdump())
        assert "never retain this" not in dump and "retained until excluded" not in dump


def test_mask_temporary_hide_restore_and_dependent_alert_deletion(desk, clock):
    desk.observe(LOGIN, message(clock, 1, text="Sensitive data"))
    record = desk.observe(LOGIN, tip(clock, 1))["record"]
    initial = desk.dashboard(LOGIN)
    assert "Sensitive data" not in json.dumps(initial)
    assert desk.notices(LOGIN) == {"locked": True, "items": [{"private": True}]}
    assert desk.profile(LOGIN, initial["notices"][0]["profile"])["id"] == ALICE
    update(desk, "hide", record=record, seconds=5)
    assert not desk.recalls(LOGIN)["items"] and not desk.notices(LOGIN)["items"]
    assert desk.dashboard(LOGIN)["recalls"][0]["state"] == "hidden"
    update(desk, "unhide", record=record)
    update(desk, "hide", record=record, seconds=5)
    clock.now += 5
    assert desk.recalls(LOGIN)["total"] == 1
    assert update(desk, "clear", collection="recalls", record=record)["removed"] == 1
    assert not desk.recalls(LOGIN)["items"] and not desk.notices(LOGIN)["items"]
    assert "record" not in desk.observe(LOGIN, tip(clock, 1).model_copy(update={"event_id": "another"}))


def test_authorized_voice_and_text_repeat_never_change_representation(desk, clock):
    assert desk.examples(LOGIN)["new"] > 0
    assert desk.examples(LOGIN)["new"] == 0
    inbox = desk.dashboard(LOGIN)["inbox"]
    voice = next(i for i in inbox if i["kind"] == "voice")
    text = next(i for i in inbox if i["kind"] == "text")
    for item, action, dest in ((voice, "repeat", ALICE), (voice, "forward_voice", BOB), (text, "repeat", text["peer"])):
        req = intent(
            desk, action, source=item["peer"], destination=dest, record=item["id"], representation=item["kind"]
        )
        review = desk.review(LOGIN, req)
        assert review["plan"]["destination"] == dest and review["plan"]["representation"] == item["kind"]
        result = desk.confirm(LOGIN, req, approve(review))
        assert desk.operations.advance(LOGIN, result["operation_id"])["parts"][0]["kind"] == item["kind"]
    for kind, destination in (("file", ALICE), ("voice", BOB)):
        with pytest.raises(ConnectionProblem):
            desk.review(
                LOGIN,
                intent(desk, "repeat", record=voice["id"], source=ALICE, destination=destination, representation=kind),
            )

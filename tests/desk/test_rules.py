# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import subprocess
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.desk.events import Message
from wechat_mcp.desk.rules import Candidate, Match, Part, Recipe
from wechat_mcp.desk.timing import Delay, Window, due_at
from wechat_mcp.social.demo import ALICE, TEAM


def note(text=" Ｈello  工位   ７  ", **fields):
    return Message(event_id="one", peer=TEAM, sender=ALICE, text=text, occurred=1720000000, **fields)


@pytest.mark.parametrize(
    ("mode", "words", "hit"),
    [
        ("any", [], True),
        ("prefix", ["heLLo 工"], True),
        ("prefix", ["7"], False),
        ("contains", ["工 位"], False),
        ("exact", ["hello 工位 7"], True),
        ("regex", [r"^heL+o\s+工位 [0-9]$"], True),
        ("exact", ["hello"], False),
    ],
)
def test_modes_and_unicode(mode, words, hit):
    assert Match(mode=mode, keywords=words).matches(note()) == hit


def test_tokens_triggers_and_whitespace():
    combined = note(kind="tap", triggers=["all", "mention", "tap"])
    assert combined.signals == {"text", "tap", "all", "mention"}
    for action in combined.signals:
        assert Match(triggers=[action]).matches(combined)
    assert Match(mode="contains", keywords=["工 位", "absent"], whitespace="remove").matches(combined)
    assert not Match(mode="contains", keywords=["hello", "absent"], combine="all").matches(combined)
    assert not Match(mode="prefix", keywords=["hello"], case_sensitive=True).matches(combined)
    assert not Match(mode="exact", keywords=["Hello 工位 7"], whitespace="keep").matches(combined)
    assert not Match(omit=["工位 7"]).matches(combined)
    assert Match(mode="exact", keywords=["STRASSE"]).matches(note("Straße"))


def test_bad_inputs_stop_before_a_decision(monkeypatch):
    for expr in ["[", "a{9999999999999999999999}", ""]:
        with pytest.raises(ValidationError):
            Match(mode="regex", keywords=[expr])
    for text in ("{sender.__class__}", "{text:>20000}", "{kind!s}", "{}"):
        with pytest.raises(ValidationError):
            Part(kind="text", text=text)

    def interrupted(*args, **kwargs):
        raise subprocess.TimeoutExpired("isolated", 1)

    monkeypatch.setattr(subprocess, "run", interrupted)
    with pytest.raises(ConnectionProblem, match="expression_unavailable"):
        Match(mode="regex", keywords=["ok"]).matches(note())


def test_disabled_candidates_are_never_selected():
    items = [Candidate(id=s, enabled=s != "off", parts=[Part(kind="text", text=s)]) for s in ("first", "off", "next")]
    rule = Recipe(id="g", title="Group", candidates=items)
    assert rule.choose(None, 5).id == "first"
    assert rule.choose("first", 0).id == "next"
    assert rule.choose("off", 0).id == "next"
    random = rule.model_copy(update={"order": "random"})
    assert [random.choose(None, i).id for i in range(4)] == ["first", "next"] * 2


def test_midnight_end_exclusive_and_daylight_transitions():
    def utc(month, day, hour, minute=0):
        return int(datetime(2026, month, day, hour, minute, tzinfo=timezone.utc).timestamp())

    zone = "America/New_York"
    # Saturday night through Sunday. Both folds are in the window.
    schedule = Window(start=22 * 60, end=2 * 60, days=[5])
    assert all(schedule.contains(utc(11, 1, h, 30), zone) for h in (5, 6))
    assert not schedule.contains(utc(11, 1, 7), zone)
    assert not schedule.contains(utc(11, 2, 5), zone)
    spring = Window(start=60, end=180, days=[6])
    assert spring.contains(utc(3, 8, 6, 59), zone) and not spring.contains(utc(3, 8, 7), zone)
    with pytest.raises(ConnectionProblem, match="outside_window"):
        due_at(utc(3, 8, 6, 59), Delay(mode="fixed", seconds=60), 0, None, 0, spring, zone)
    random = Delay(mode="random", seconds=2, maximum=5)
    assert {random.sample(i) for i in range(100)} == set(range(2, 6))
    assert due_at(100, random, 0, 102, 5, None, "UTC") == 107
    with pytest.raises(ValidationError):
        Window(start=120, end=120)

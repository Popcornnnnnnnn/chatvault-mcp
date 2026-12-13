# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Exercise the native pipe under isolated homes and synthetic logins."""

import json
import os

import pytest

from tests.desk.test_desktop import init
from tests.maintenance.test_cache import saved
from wechat_mcp import update
from wechat_mcp.desk.api import Local, connect, reads
from wechat_mcp.desk.window import Windows
from wechat_mcp.maintenance import cache, releases
from wechat_mcp.maintenance.window import ACTIONS

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Private owner controls require POSIX")


def ask(window, op, profile=None, view=None, **args):
    data = {"op": op, "profile": profile, "view": view, "args": args}
    return json.loads(window.answer(json.dumps(data).encode()))


def test_review_is_unique_to_the_current_profile_window_and_view(home, tmp_path, binary):
    a, b = tmp_path / "first", tmp_path / "other"
    init(a, "alpha")
    init(b, "bravo")
    target = saved()
    with connect(a, binary) as first, connect(b, binary) as second:
        left, right = Local(first), Local(second)
        window = Windows([left, right])
        assert not ACTIONS.intersection(reads(left.desk))
        info = ask(window, "profiles")
        assert not info["maintenance"]["can_check"]
        one, two = [entry["id"] for entry in info["profiles"]]
        assert ask(window, "startup", one)["state"] in ("ready", "warning")
        alpha = ask(window, "dashboard", one)["view_stamp"]
        beta = ask(window, "dashboard", two)["view_stamp"]
        assert ask(window, "maintenance_state", one)["code"] == "view_required"
        assert ask(window, "maintenance_state", one, beta)["code"] == "view_changed"
        assert ask(window, "maintenance_state", one, alpha)["items"][0]["state"] == "ready"
        plan = ask(window, "maintenance_preview", one, alpha, kind="release")["plan"]
        for ui, who, stamp in [(window, two, beta), (Windows([left]), one, alpha)]:
            assert ask(ui, "maintenance_clear", who, stamp, plan=plan, approved=True)["code"] == "cache_changed"
        assert ask(window, "maintenance_clear", one, alpha, plan=plan, approved=1)["code"] == "confirmation_required"
        assert (
            ask(window, "maintenance_clear", one, alpha, plan=cache.review("release"), approved=True)["code"]
            == "cache_changed"
        )
        assert target.exists()
        result = ask(window, "maintenance_clear", one, alpha, plan=plan, approved=True)
        assert result["state"] == "cleared" and not target.exists() and result["release"]["state"] == "not_checked"
        assert ask(window, "maintenance_clear", one, alpha, plan=plan, approved=True)["code"] == "cache_changed"
        saved()
        plan = ask(window, "maintenance_preview", one, alpha, kind="release")["plan"]
        first.profile.update(enabled=False)
        assert ask(window, "maintenance_clear", one, alpha, plan=plan, approved=True)["state"] == "unavailable"
        assert ask(window, "startup", one)["state"] == "blocked"
        assert target.is_file()


def test_offscreen_disallows_maintenance_side_effects_and_skips_user_cache(home, tmp_path, binary, monkeypatch):
    path = tmp_path / "demo"
    init(path, "alpha")
    with connect(path, binary) as access:
        window = Windows([Local(access)], online=True, verification=True)
        info = ask(window, "profiles")
        assert not info["maintenance"]["can_check"]
        one = info["profiles"][0]["id"]
        stamp = ask(window, "dashboard", one)["view_stamp"]

        def reject(*args, **kwargs):
            pytest.fail("unexpected cache or network use")

        monkeypatch.setattr(cache, "inventory", reject)
        monkeypatch.setattr(releases, "cached", reject)
        monkeypatch.setattr(releases, "fetch", reject)
        for op in ("maintenance_refresh", "maintenance_preview", "maintenance_clear", "confirm", "examples", "reveal"):
            assert ask(window, op, one, stamp, approved=True)["code"] == "verification_read_only"
        assert not ask(window, "maintenance_state", one, stamp)["items"]


def test_refresh_requires_local_opt_in_consent_and_current_policy(home, tmp_path, binary, monkeypatch):
    path = tmp_path / "demo"
    init(path, "alpha")
    calls = []

    def fetch():
        from tests.maintenance.test_updates import published

        calls.append(True)
        return published()

    monkeypatch.setattr(releases, "fetch", fetch)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(update.ENV_DISABLE, raising=False)
    with connect(path, binary) as access:
        local = Local(access)
        default = Windows([local])
        online = Windows([local], online=True)
        info = ask(online, "profiles")
        assert info["maintenance"]["can_check"]
        one = info["profiles"][0]["id"]
        stamp = ask(online, "dashboard", one)["view_stamp"]

        def check(ui, **args):
            return ask(ui, "maintenance_refresh", one, stamp, **args)

        assert check(default, approved=True)["code"] == "updates_disabled"
        for options in [{}, {"approved": 1}, {"approved": False}, {"approved": True, "url": "custom"}]:
            assert check(online, **options)["code"] == "updates_disabled"
        monkeypatch.setenv(update.ENV_DISABLE, "true")
        assert check(online, approved=True)["code"] == "updates_disabled"
        assert not calls
        monkeypatch.delenv(update.ENV_DISABLE)
        assert check(online, approved=True)["release"]["cached"]
        access.profile.update(enabled=False)
        assert check(online, approved=True)["state"] == "unavailable" and calls == [True]


@pytest.mark.parametrize("variable", ["CI", update.ENV_DISABLE])
def test_parent_cannot_upgrade_a_disabled_window_later(variable, monkeypatch):
    from wechat_mcp.maintenance.window import Controls

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv(update.ENV_DISABLE, raising=False)
    monkeypatch.setenv(variable, "1")
    controls = Controls(online=True)
    assert not controls.capabilities()["can_check"]
    monkeypatch.delenv(variable)
    assert not controls.capabilities()["can_check"]
    assert Controls(online=True).capabilities()["can_check"]

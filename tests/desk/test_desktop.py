# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Owner-only desktop behavior against new private demo directories."""

import base64
import json
import struct

import pytest
from pydantic import ValidationError

from tests.desk.helpers import LOGIN, approve, intent, update
from tests.social.conftest import change
from tests.social.test_stdio import cli
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.desk.api import Local, connect
from wechat_mcp.desk.demo import preview_clip
from wechat_mcp.desk.routing import Routes
from wechat_mcp.desk.window import Windows
from wechat_mcp.messaging.assets import media_type
from wechat_mcp.social.demo import ALICE, TEAM


def init(path, name):
    return cli("companion", "init-demo", "--profile", path, "--name", name, "--with-desktop")


def test_two_workspaces_share_peer_ids_but_never_views_or_effects(tmp_path, binary):
    a, b = tmp_path / "a", tmp_path / "b"
    init(a, "alpha")
    init(b, "bravo")
    with connect(a, binary) as first, connect(b, binary) as second:
        left, right = Local(first), Local(second)
        window = Windows([left, right])
        with pytest.raises(ConnectionProblem, match="invalid_profiles"):
            Windows([left, left])

        def send(op, who=None, **options):
            req = {"op": op, **options}
            if who:
                req["profile"] = who["id"]
            return json.loads(window.answer(json.dumps(req).encode()))

        one, two = send("profiles")["profiles"]
        assert one["account"] != two["account"] and one["id"] != two["id"]
        first_view = send("dashboard", one)
        other_view = send("dashboard", two)
        assert first_view["actor"] != other_view["actor"]
        assert first_view["contacts"][0]["id"] == other_view["contacts"][0]["id"]
        stamp = first_view["view_stamp"]
        assert send("examples", two, view=stamp)["code"] == "view_changed"
        assert send("examples", one, view=stamp)["new"] > 0
        assert not send("dashboard", two)["inbox"]
        assert send("reveal", one, view=stamp, args={"login": two})["code"] == "login_already_bound"
        request = {"kind": "enable", "row": "hello", "enabled": True}
        preview = send("review", one, view=stamp, args={"intent": {"key": "demo", "revision": 1, "change": request}})
        options = {"intent": preview["intent"], "approval": {"approved": True, "confirmation": preview["confirmation"]}}
        assert send("confirm", two, view=other_view["view_stamp"], args=options)["code"] == "preview_required"
        assert send("confirm", one, view=stamp, args=options)["state"] == "applied"
        assert send("status", two, view=other_view["view_stamp"])["enabled"] == 0
        assert send("status", one, view=stamp)["code"] == "view_changed"


def test_reviewed_appearance_long_aliases_pins_timestamps_navigation_and_reset(desk, social):
    desk.examples(LOGIN)
    with social.read(LOGIN) as view:
        actor = view.actor
        old = view.contact(ALICE)
        user = view.contact(actor)
    long = "Very long team name · 账号 {title} " * 3
    change(
        social,
        contacts={
            ALICE: old.changed(name="", alias="", remark=""),
            actor: user.changed(name=long, alias="", remark=""),
        },
    )
    proposed = dict(
        language="en",
        theme="dark",
        avatar="circle",
        timestamps=False,
        menu_title="Inbox",
        status_prefix="Demo",
        menu_template="{prefix} · {account} · {title}",
        sender_template="{peer} / {sender}",
        pinned=[TEAM],
        pins="bottom",
        navigation=["games", "channels"],
        badges=False,
        hints=False,
    )
    request = intent(desk, "settings", appearance=proposed)
    review = desk.review(LOGIN, request)
    assert desk.dashboard(LOGIN)["menu"] == "WeChat MCP"
    assert review["plan"]["settings"]["appearance"]["navigation"] == ["games", "channels"]
    desk.confirm(LOGIN, request, approve(review))
    page = desk.dashboard(LOGIN)
    assert page["menu"] == f"Demo · {long} · Inbox"
    assert page["inbox"][-1]["pinned"] and not page["inbox"][0]["pinned"]
    assert any(item["display"] == f"{ALICE} / {ALICE}" for item in page["inbox"])
    assert all("color" not in member for room in page["groups"] for member in room["members"])
    assert not page["settings"]["appearance"]["timestamps"]
    update(desk, "reset_appearance")
    restored = desk.dashboard(LOGIN)
    assert restored["menu"] == "WeChat MCP" and restored["settings"]["appearance"]["timestamps"]
    assert page["settings"]["book"] == restored["settings"]["book"]
    for invalid in [{"sender_template": "{peer}"}, {"menu_title": "alpha\nbeta"}, {"navigation": ["search", "search"]}]:
        with pytest.raises(ValidationError):
            intent(desk, "settings", appearance=invalid)


def test_visibility_and_authorized_movie_bytes_use_separate_defaults(tmp_path, binary):
    path = tmp_path / "one"
    init(path, "alpha")
    with connect(path, binary) as access:
        local = Local(access)
        desk = local.desk
        desk.examples(LOGIN)
        initial = desk.dashboard(LOGIN)
        assert {s["classification"] for s in initial["stories"]} == {"ad", "enterprise", "unknown"}
        video = next(row for row in initial["inbox"] if row["kind"] == "video")
        with pytest.raises(ConnectionProblem, match="content_unavailable"):
            desk.video(LOGIN, "chat", video["id"])
        settings = initial["settings"]
        skin = dict(settings["appearance"], hide_ads=True, hide_enterprise=True, mute_moments=False, mute_chat=True)
        update(desk, "settings", appearance=skin, recalls={**settings["recalls"], "mask": False})
        remaining = desk.dashboard(LOGIN)["stories"]
        assert [row["id"] for row in remaining] == ["8002"]
        for area, record, muted in [("chat", video["id"], True), ("moments", "8002", False)]:
            clip = desk.video(LOGIN, area, record)
            assert clip["muted"] is muted and base64.b64decode(clip["base64"]) == preview_clip()
        with pytest.raises(ConnectionProblem, match="content_unavailable"):
            desk.video(LOGIN, "moments", "8001")
        update(desk, "settings", appearance=dict(skin, classifications={"8002": "enterprise"}))
        with pytest.raises(ConnectionProblem, match="content_unavailable"):
            desk.video(LOGIN, "moments", "8002")
        with access.read(LOGIN) as view:
            media = view.scope.folder / view.data.assets["video"].sha256
        media.write_bytes(b"replacement")
        with pytest.raises(ConnectionProblem, match="media_changed"):
            desk.video(LOGIN, "chat", video["id"])


def test_extended_iso_boxes_require_complete_size_and_payload():
    assert media_type("video", "sample.mp4", preview_clip()) == "video/mp4"
    ftyp = struct.pack(">I4s8s", 16, b"ftyp", b"isom")
    for extension in [b"", b"\1", struct.pack(">Q", 8), struct.pack(">Q", 17), b"\xff" * 8]:
        with pytest.raises(ConnectionProblem, match="invalid_video"):
            media_type("video", "sample.mp4", ftyp + struct.pack(">I4s", 1, b"mdat") + extension)


def test_import_domain_choices_override_toggle_count_and_private_history(desk):
    url = "https://News.example.invalid:443/a?term=private#more"
    assert desk.route(LOGIN, url, "article")["destination"] == "side"
    assert desk.route(LOGIN, url, "website")["destination"] == "browser"
    assert not desk.dashboard(LOGIN)["visits"]
    rows = [{"host": "NEWS.example.invalid.", "destination": "window"}, {"host": "例子.invalid", "destination": "side"}]
    update(desk, "settings", routes={"sites": rows})
    first = desk.visit(LOGIN, url, "website")
    assert first == dict(
        host="news.example.invalid", site_override=True, destination="window", kind="website", opened=False
    )
    assert desk.route(LOGIN, "https://例子.invalid", "website")["site_override"]
    assert not desk.route(LOGIN, "https://a.news.example.invalid", "website")["site_override"]
    rows[0]["enabled"] = False
    update(desk, "settings", routes={"sites": rows})
    assert not desk.visit(LOGIN, url, "article")["site_override"]
    assert desk.dashboard(LOGIN)["visits"] == {"news.example.invalid": 2}
    with desk.store.open(LOGIN) as ctx:
        assert "term=private" not in "\n".join(ctx.db.iterdump())
    with pytest.raises(ValidationError):
        Routes(sites=[*rows, dict(rows[0], host="news.example.invalid")])
    for url in (
        "file:///tmp",
        "mailto:test@demo.invalid",
        "javascript:void(0)",
        "http://[z",
        "http://localhost",
        "https://a.b:42",
        "https://a.b:invalid",
        "https://a.b:",
        "http://127.0.0.1",
        "https://user@a.b",
        "https://a.b\\bad",
        "https://a.b/\n",
        "https://" + "c" * 64 + ".invalid",
    ):
        with pytest.raises(ConnectionProblem, match="invalid_link"):
            desk.visit(LOGIN, url, "website")
    assert desk.dashboard(LOGIN)["visits"] == {"news.example.invalid": 2}

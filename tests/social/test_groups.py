# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import pytest
from pydantic import ValidationError

from tests.social.conftest import LOGIN, change
from tests.social.helpers import approve, request, run
from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.social.actions import Actions
from wechat_mcp.social.demo import ALICE, BOB, EMPTY, GUEST, OWNED, PEER, TEAM
from wechat_mcp.social.directory import Directory


def test_membership_is_distinct_from_pending_invitation_and_protected_roles(social):
    actions = Actions(social)
    directory = Directory(social)
    invite = request("group_invite", TEAM, members=[PEER, BOB, "wxid_test_social_other"])
    preview = actions.preview(invite)
    with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
        actions.simulate(invite, approve(preview, affected=[PEER]))
    result = run(social, invite, state="partial")
    assert [i["reason"] for i in result["items"]] == ["invitation_pending", "already_member", "ineligible"]
    group = directory.group(LOGIN, TEAM)
    assert group["invited"] == [PEER] and PEER not in {i["id"] for i in group["items"]}
    retry = run(social, request("group_invite", TEAM, 2, members=[PEER]), state="rejected")
    assert retry["items"][0]["reason"] == "already_invited"
    removed = run(
        social, request("group_remove", TEAM, 2, members=[ALICE, BOB, social.workspace.actor, PEER]), state="partial"
    )
    assert [i["reason"] for i in removed["items"]] == ["protected", "removed", "protected", "not_member"]
    group = directory.group(LOGIN, TEAM)
    assert BOB not in {i["id"] for i in group["items"]} and group["invited"] == [PEER]


def test_pin_current_group_and_message_only(social):
    actions = Actions(social)
    directory = Directory(social)
    with pytest.raises(ValidationError):
        request("group_pin", TEAM, message_id=5101)
    with pytest.raises(ConnectionProblem, match="source_unavailable"):
        actions.preview(request("group_pin", TEAM, message_id="5201"))
    with pytest.raises(ConnectionProblem, match="pin_state_changed"):
        actions.preview(request("group_unpin", TEAM, message_id="5101"))
    run(social, request("group_pin", TEAM, message_id="5101"))
    assert directory.group(LOGIN, TEAM)["pinned"] == ["5101"]
    run(social, request("group_unpin", TEAM, 2, message_id="5101"))
    assert not directory.group(LOGIN, TEAM)["pinned"]


def test_rename_plain_notice_and_separate_preferences(social):
    actions = Actions(social)
    directory = Directory(social)
    with pytest.raises(ConnectionProblem, match="rich_announcement_protected"):
        actions.preview(request("group_announcement", OWNED, text="Plain"))
    req = request("group_announcement", TEAM, text="Draft")
    stale = actions.preview(req)
    run(social, request("group_rename", TEAM, name="Milestone"))
    assert directory.search(LOGIN, "milestone")["items"][0]["id"] == TEAM
    assert actions.simulate(req, approve(stale))["reason"] == "revision_changed"
    run(social, request("group_announcement", TEAM, 2, text="Approved"))
    run(social, request("group_nickname", TEAM, 3, text="Example"))
    assert directory.group(LOGIN, TEAM, query="Example")["items"][0]["id"] == social.workspace.actor
    for n, (setting, enabled) in enumerate(
        (("approval", True), ("muted", True), ("save_to_contacts", True), ("show_names", False)), 4
    ):
        before = directory.group(LOGIN, TEAM)
        run(social, request("group_setting", TEAM, n, setting=setting, enabled=enabled))
        if setting == "approval":
            before[setting] = enabled
        else:
            before["preferences"][setting] = enabled
        before["revision"] += 1
        assert directory.group(LOGIN, TEAM) == before
    assert before["announcement"] == "Approved" and before["preferences"]["nickname"] == "Example"


def test_revoked_role_and_missing_ownership_stop_management(social):
    actions = Actions(social)
    with pytest.raises(ConnectionProblem, match="ownership_unavailable"):
        actions.preview(request("group_leave", EMPTY, retain_history=True))
    req = request("group_setting", TEAM, setting="approval", enabled=True)
    preview = actions.preview(req)
    with social.read(LOGIN) as view:
        group = view.group(TEAM)
    roster = [m.model_copy(update={"role": "member"}) if m.id == social.workspace.actor else m for m in group.members]
    # Even if a bad source reuses a revision, privileges are checked again.
    change(social, groups={TEAM: group.model_copy(update={"members": roster})})
    result = actions.simulate(req, approve(preview))
    assert result["state"] == "rejected" and result["reason"] == "role_required"
    assert not Directory(social).group(LOGIN, TEAM)["approval"]
    run(social, request("group_setting", TEAM, key="personal", setting="muted", enabled=True))


def test_leave_ordinary_group_retains_history_and_expires_access(social):
    actions = Actions(social)
    directory = Directory(social)
    with pytest.raises(ConnectionProblem, match="owner_cannot_leave"):
        actions.preview(request("group_leave", OWNED, retain_history=True))
    req = request("group_leave", TEAM, retain_history=True)
    assert actions.preview(req)["preview"]["details"]["history_count"] > 0
    result = run(social, req)
    assert result["history_preserved"] and directory.group(LOGIN, TEAM)["left"]
    assert directory.shared(LOGIN, GUEST)["total"] == 1
    with pytest.raises(ConnectionProblem, match="group_unavailable"):
        directory.group_code(LOGIN, TEAM)
    with social.read(LOGIN) as view:
        assert view.scope.view.exact(TEAM, "5101")

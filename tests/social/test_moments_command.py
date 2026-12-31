# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Exercise the command boundary with an executable that only records synthetic JSON."""

import json
import os
import shlex
import subprocess
import sys

import pytest
from pydantic import ValidationError

from tests.messaging.test_action_stdio import client
from tests.social.conftest import LOGIN
from tests.social.helpers import approve, request, run
from tests.social.test_cli import args
from tests.social.test_recovery import _CHILD
from tests.social.test_stdio import cli, config
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.social import command
from chatvault_mcp.social.actions import Actions
from chatvault_mcp.social.demo import ALICE, BOB
from chatvault_mcp.social.feed import Feed
from chatvault_mcp.social.intents import Request


@pytest.fixture
def helper(tmp_path, monkeypatch):
    executable = tmp_path / "fake helper"
    log = tmp_path / "helper calls"
    executable.write_text(
        """#!/usr/bin/env python3
import json, sys, time
path, response = sys.argv[1:]
with open(path, 'a') as log:
    print(json.dumps(json.load(sys.stdin)), file=log)
if response == 'timeout':
    time.sleep(10)
if response == 'exit':
    print('{"ok":true,"native_verified":true}')
    sys.exit(5)
print(response)
"""
    )
    executable.chmod(0o700)

    def configure(response='{"ok":true,"native_verified":true}'):
        monkeypatch.setenv(command.COMMAND_ENV, shlex.join([str(executable), str(log), response]))
        return log

    return configure


def adapted(*args, **kwargs):
    original = request(*args, **kwargs)
    return Request(**{**original.model_dump(), "moments_adapter": "command"})


def test_only_explicit_command_and_same_review_can_dispatch(social, helper, monkeypatch):
    actions = Actions(social)
    with pytest.raises(ValidationError):
        adapted("post_delete", "8001")
    req = adapted("post_like", "8001", enabled=True)
    monkeypatch.delenv(command.COMMAND_ENV, raising=False)
    for value, error in [(None, "missing"), ("   ", "missing"), ("''", "invalid"), ("'bad", "invalid")]:
        if value is not None:
            monkeypatch.setenv(command.COMMAND_ENV, value)
        with pytest.raises(ConnectionProblem, match=f"moments_adapter_command_{error}"):
            actions.preview(req)
    log = helper()
    review = actions.preview(req)
    with pytest.raises(ConnectionProblem, match="wrong_confirmation"):
        actions.simulate(req, approve(review, approved=False))
    with pytest.raises(ConnectionProblem, match="intent_conflict"):
        actions.simulate(req.model_copy(update={"moments_adapter": "synthetic"}), approve(review))
    with monkeypatch.context() as patch:
        patch.setattr("time.time", lambda: review["expires_at"])
        with pytest.raises(ConnectionProblem, match="preview_expired"):
            actions.simulate(req, approve(review))
    helper('{"ok":true}')
    stale = actions.simulate(req, approve(review))
    assert stale["state"] == "rejected" and stale["reason"] == "stale_preview"
    run(social, request("post_like", "8001", key="default", enabled=True))
    run(social, adapted("post_like", "8001", 2, enabled=False).model_copy(update={"moments_adapter": "synthetic"}))
    assert not log.exists()


@pytest.mark.parametrize(
    "action,kind,fields",
    [
        ("like", "post_like", {"enabled": True}),
        ("unlike", "post_like", {"enabled": False}),
        ("comment", "post_comment", {"text": "Sample $(echo test)\n你好"}),
        ("reply", "post_comment", {"text": "Reply", "parent": "comment-one"}),
    ],
)
def test_interaction_dispatch_once(social, helper, action, kind, fields):
    log = helper()
    actions, feed = Actions(social), Feed(social)
    revision = 1
    if action == "unlike":
        run(social, request("post_like", "8001", enabled=True))
        revision += 1
    req = adapted(kind, "8001", revision, **fields)
    review = actions.preview(req)
    facts = review["preview"]["details"]
    assert "external command" in facts["summary"]
    assert review == actions.preview(req) and not log.exists()
    assert feed.post(LOGIN, "8001")["revision"] == revision
    decision = approve(review)
    result = actions.simulate(req, decision)
    assert result["state"] == "dispatched" and result["fixture_verified"]
    assert result["adapter"] == "command" and result["external_dispatch"] and result["native_verified"]
    assert result["interaction"] == facts["expected"]
    assert result["interaction"]["adapter"] == "command" and result["interaction"]["revision"] == revision + 1
    assert actions.simulate(req, decision) == actions.preview(req) == result
    assert actions.get(LOGIN, req.idempotency_key, reconcile=True) == result
    expected = dict(
        action=action,
        operation_id=review["operation_id"],
        target="8001",
        post_id="8001",
        revision=revision,
        actor=social.workspace.actor,
        author=ALICE,
        account=feed.timeline(LOGIN)["account"],
        **fields,
    )
    if kind == "post_comment":
        new_id = result["result_id"]
        assert new_id == result["interaction"]["comment_id"]
        expected.update(
            comment_id=new_id,
            new_id=new_id,
            parent=fields.get("parent"),
            destination=BOB if action == "reply" else None,
        )
    assert json.loads(log.read_text()) == expected


@pytest.mark.skipif(sys.platform != "darwin", reason="Companion CLI requires macOS")
def test_cli_publication_dispatch_with_expanded_audience(social, profile, binary, helper):
    log = helper('{"ok":true,"native_verified":false}')
    cmd = args(profile.root, binary)
    req = adapted(
        "post_publish",
        audience="selected",
        labels=["tag-work"],
        mentions=[ALICE],
        text="Draft",
        assets=["photo-2", "photo"],
    )
    review = cli(*cmd, "preview", "--sandbox", payload={"request": req.model_dump()})
    assert not review["external_dispatch"] and not log.exists()
    args_in = {"request": req.model_dump(), "approval": approve(review).model_dump()}
    receipt = cli(*cmd, "simulate", "--sandbox", payload=args_in)
    assert receipt["state"] == "dispatched" and receipt["fixture_verified"]
    assert receipt["publication"]["adapter"] == "command"
    assert receipt["external_dispatch"] and receipt["native_verified"] is False
    assert cli(*cmd, "simulate", "--sandbox", payload=args_in) == receipt
    data = json.loads(log.read_text())
    assert data["action"] == "publish" and data["text"] == "Draft" and data["revision"] == 1
    assert data["actor"] == data["author"] == social.workspace.actor
    assert data["target"] == data["post_id"] == data["new_id"] == receipt["result_id"]
    assert data["audience"] == "selected" and data["recipients"] == review["preview"]["confirm"]["affected"]
    assert data["labels"] == ["tag-work"] and data["mentions"] == [ALICE]
    assert data["assets"] == req.change.assets and data["media"] == review["preview"]["details"]["assets"]
    assert Feed(social).post(LOGIN, data["post_id"])["recipients"] == data["recipients"]


@pytest.mark.parametrize(
    "reply",
    [
        "exit",
        "timeout",
        "bad json",
        '{"ok":true,"x":NaN}',
        '{"ok":true,"operation_id":"wrong"}',
        "[]",
        "{}{}",
        '{"ok":false}',
        '{"ok":true,"native_verified":"true"}',
        '{"ok":false,"ok":true}',
    ],
)
def test_ambiguous_dispatch_never_reconciles_as_rollback(social, helper, monkeypatch, reply):
    log = helper(reply)
    if reply == "timeout":
        monkeypatch.setattr(command, "TIMEOUT", 1)
    actions = Actions(social)
    req = adapted("post_comment", "8001", text="Sample")
    review = actions.preview(req)
    decision = approve(review)
    result = actions.simulate(req, decision)
    assert result["state"] == "unknown" and result["attempts"] == 1 and not result["retry_unknown"]
    assert result["external_dispatch"] is None and not result["native_verified"] and not result["fixture_verified"]
    assert "interaction" not in result and Feed(social).post(LOGIN, "8001")["revision"] == 1
    monkeypatch.setattr("time.time", lambda: review["expires_at"] + 1)
    helper()
    assert actions.get(LOGIN, req.idempotency_key, reconcile=True) == result
    assert actions.simulate(req, decision) == actions.preview(req) == result
    assert len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_worker_crash_after_helper_acknowledgement(social, profile, binary, helper, monkeypatch, stage):
    log = helper('{"ok":true}')
    actions = Actions(social)
    req = adapted("post_like", "8001", enabled=True)
    review = actions.preview(req)
    decision = approve(review)
    child = subprocess.run(
        [sys.executable, "-c", _CHILD, str(profile.root), str(binary), stage],
        input=json.dumps({"req": req.model_dump(), "approval": decision.model_dump()}),
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert child.returncode == 17, child.stderr[:300]
    monkeypatch.setattr("time.time", lambda: review["expires_at"] + 1)
    result = actions.get(LOGIN, req.idempotency_key, reconcile=True)
    assert result["state"] == ("unknown" if stage == "before_commit" else "dispatched")
    assert result["native_verified"] is False and not result["rollback_verified"]
    assert actions.simulate(req, decision) == result
    assert len(log.read_text().splitlines()) == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="Companion CLI requires macOS")
async def test_stdio_surfaces_external_action_and_verification(social, profile, binary, helper):
    log = helper()
    entry = config(profile.root, binary, "--social-sandbox")
    entry.env[command.COMMAND_ENV] = os.environ[command.COMMAND_ENV]
    req = adapted("post_like", "8001", enabled=True).model_dump()
    async with client(entry) as sdk:
        tools = {t.name: t for t in (await sdk.list_tools()).tools}
        assert tools["wechat_social_simulate"].annotations.openWorldHint
        review = await sdk.call_tool("wechat_social_preview", {"request": req})
        assert not log.exists()
        approval = approve(json.loads(review.content[0].text)).model_dump()
        result = await sdk.call_tool("wechat_social_simulate", {"request": req, "approval": approval})
        receipt = json.loads(result.content[0].text)
        assert receipt["external_dispatch"] and receipt["native_verified"] and receipt["adapter"] == "command"
        assert len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize("cause", ["revocation", "expiry"])
def test_lost_authority_after_dispatch_cannot_report_a_rollback(social, profile, helper, monkeypatch, cause):
    log = helper()
    actions = Actions(social)
    req = adapted("post_like", "8001", enabled=True)
    review = actions.preview(req)
    approval = approve(review)
    replace = actions.store.replace

    def invalidate(*args):
        replace(*args)
        if cause == "revocation":
            profile.update(grants=["read"])
        else:
            monkeypatch.setattr("time.time", lambda: review["expires_at"])

    monkeypatch.setattr(actions.store, "replace", invalidate)
    receipt = actions.simulate(req, approval)
    assert receipt["state"] == "unknown" and receipt["external_dispatch"] is None
    assert not receipt["native_verified"] and not receipt["rollback_verified"]
    if cause == "revocation":
        with pytest.raises(ConnectionProblem, match="permission_denied"):
            actions.simulate(req, approval)
    else:
        assert actions.simulate(req, approval) == receipt
        assert actions.get(LOGIN, req.idempotency_key, reconcile=True) == receipt
    assert len(log.read_text().splitlines()) == 1

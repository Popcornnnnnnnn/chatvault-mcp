# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from tests.social.conftest import LOGIN
from wechat_mcp.social.actions import Actions
from wechat_mcp.social.intents import Approval, Request


def request(kind, subject=None, revision=1, *, key=None, **kwargs):
    if subject is not None:
        kwargs.update(subject=subject, revision=revision)
    return Request(login=LOGIN, idempotency_key=key or f"{kind}-{revision}", change=dict(kind=kind, **kwargs))


def approve(preview, **overrides):
    fields = {"confirmation": preview["confirmation"], "approved": True, **preview["preview"]["confirm"]}
    fields.update(overrides)
    return Approval(**fields)


def run(access, req, *, state="simulated"):
    actions = Actions(access)
    preview = actions.preview(req)
    result = actions.simulate(req, approve(preview))
    assert result["state"] == state and result["fixture_verified"], result
    assert result["operation_id"] == preview["operation_id"] and result["attempts"] == 1
    assert actions.get(req.login, req.idempotency_key) == result
    return result

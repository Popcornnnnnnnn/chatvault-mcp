# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import secrets

from tests.social.conftest import LOGIN
from wechat_mcp.desk.changes import Approval, Intent
from wechat_mcp.desk.events import Message
from wechat_mcp.social.demo import ALICE, TEAM


def message(clock, n=1, peer=TEAM, sender=ALICE, text="Checklist", **fields):
    return Message(peer=peer, sender=sender, text=text, event_id=f"id-{n}", occurred=clock.now, **fields)


def intent(desk, kind, *, key=None, **options):
    return Intent(
        key=key or secrets.token_hex(8), revision=desk.status(LOGIN)["revision"], change=dict(kind=kind, **options)
    )


def approve(result, **changes):
    return Approval(**{"confirmation": result["confirmation"], "approved": True, **changes})


def update(desk, kind, **options):
    edit = intent(desk, kind, **options)
    plan = desk.review(LOGIN, edit)
    approval = approve(plan)
    result = desk.confirm(LOGIN, edit, approval)
    assert desk.confirm(LOGIN, edit, approval) == result
    return result

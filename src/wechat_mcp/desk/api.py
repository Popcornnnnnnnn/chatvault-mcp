# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""An explicit read allowlist and a separate owner-only command surface."""

from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path

from pydantic import validate_call

from wechat_mcp.companion.client import executable_path
from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.companion.profile import Profile
from wechat_mcp.desk.service import Desk, envelope
from wechat_mcp.desk.store import Store
from wechat_mcp.mcp.connection import Snapshot
from wechat_mcp.media_jobs.source import Sources
from wechat_mcp.social.scope import Access, require

READ = {
    "status": "Inspect the selected login and number of reviewed local rules.",
    "evaluate": "Dry-run one normalized event. Returns a decision without the reply body or any action.",
    "decisions": "Filter local decision metadata by query, status and conversation. No message bodies.",
    "recalls": "Inspect authorized recall evidence and gaps. The text always remains private.",
    "payments": "Inspect masked local arrival and outcome counts. No amounts or financial actions.",
    "notices": "Count private notification placeholders without actors, amounts or contents.",
    "receipt": "Read the ordered state of an existing synthetic operation. Never advances work.",
    "route": "Check a link policy. Returns the normalized domain and destination without opening it.",
}


def reads(desk: Desk):
    return {key: getattr(desk, key) for key in READ}


def commands(desk: Desk):
    return {
        **reads(desk),
        "dashboard": desk.dashboard,
        "video": desk.video,
        "try_rule": desk.try_rule,
        "settings": desk.settings,
        "profile": desk.profile,
        "visit": desk.visit,
        "review": desk.review,
        "confirm": desk.confirm,
        "observe": desk.observe,
        "refresh": desk.refresh,
        "reveal": desk.reveal,
        "examples": desk.examples,
        "advance": desk.operations.advance,
        "get": desk.operations.get,
    }


@contextmanager
def connect(path: Path, companion: Path):
    profile = Profile(path)
    with (
        closing(ConnectionManager(profile, executable_path(companion))) as manager,
        closing(Snapshot(profile)) as snapshot,
    ):
        yield Access(Sources(manager, snapshot))


class Local:
    def __init__(self, access: Access):
        self.desk = Desk(Store(access))
        self.methods = {key: validate_call(f, config={"strict": True}) for key, f in commands(self.desk).items()}

    def run(self, op: str, args: dict) -> dict:
        method = require(self.methods.get(op), "unknown_operation")
        return envelope(self.desk, method(**args))

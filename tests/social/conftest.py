# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import shutil
from contextlib import closing, contextmanager

import pytest

from tests.companion.test_connections import publish, rows
from tests.fixtures.companion import binary as binary
from tests.fixtures.companion import profile as profile
from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.companion.profile import initialize_registered
from wechat_mcp.mcp.connection import Snapshot
from wechat_mcp.media_jobs.model import Login
from wechat_mcp.media_jobs.source import Sources
from wechat_mcp.messaging.workspace import synthetic_actor
from wechat_mcp.social.scope import Access
from wechat_mcp.social.workspace import initialize

LOGIN = Login(instance="demo-alpha", generation=1)


@contextmanager
def connect(profile, binary, *, sandbox=True):
    with closing(ConnectionManager(profile, binary)) as manager, closing(Snapshot(profile)) as snapshot:
        yield Access(Sources(manager, snapshot), sandbox=sandbox)


@pytest.fixture
def social(profile, binary):
    initialize(profile)
    with connect(profile, binary) as access:
        yield access


@pytest.fixture
def registered(profile, binary, tmp_path):
    owner = initialize_registered(tmp_path / "registered", synthetic_actor(profile), "demo-v1")
    owner.update(enabled=True, grants=["read", "media"], conversations=profile.policy().conversations)
    publish(owner, *rows(profile))
    shutil.copytree(profile.snapshot() / "decrypted", owner.root / "snapshot/decrypted")
    with connect(owner, binary, sandbox=False) as access:
        yield access


def change(access, **collections):
    with access.workspace.open(LOGIN, write=True) as db:
        revision, data = access.workspace.read(db)
        for name, values in collections.items():
            getattr(data, name).update(values)
        access.workspace.replace(db, revision, data)

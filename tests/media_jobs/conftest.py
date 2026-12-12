# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from contextlib import closing, contextmanager

import pytest

from tests.fixtures.companion import binary as binary
from tests.fixtures.companion import profile as profile
from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.mcp.connection import Snapshot
from wechat_mcp.media_jobs.source import Sources
from wechat_mcp.messaging.model import Target


@pytest.fixture
def target():
    return Target(session="wxid_alice", instance="demo-alpha", generation=1)


@contextmanager
def connect(bound, executable):
    with closing(ConnectionManager(bound, executable)) as manager, closing(Snapshot(bound)) as snapshot:
        yield Sources(manager, snapshot)


@pytest.fixture
def sources(profile, binary):
    with connect(profile, binary) as result:
        yield result


@pytest.fixture
def jobs(profile, sources):
    from wechat_mcp.media_jobs.service import Jobs
    from wechat_mcp.media_jobs.store import initialize

    initialize(profile)
    return Jobs(sources)

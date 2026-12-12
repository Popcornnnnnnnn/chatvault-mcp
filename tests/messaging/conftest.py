# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from contextlib import closing

import pytest

from tests.fixtures.companion import binary as binary
from tests.fixtures.companion import profile as profile
from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.mcp.connection import Snapshot
from wechat_mcp.messaging.sandbox import ActionSandbox
from wechat_mcp.messaging.workspace import initialize_workspace


@pytest.fixture
def sandbox(profile, binary):
    initialize_workspace(profile)
    with closing(ConnectionManager(profile, binary)) as manager, closing(Snapshot(profile)) as snapshot:
        yield ActionSandbox(manager, snapshot)

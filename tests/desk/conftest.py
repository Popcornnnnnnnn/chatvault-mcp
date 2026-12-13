# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import time

import pytest

from tests.fixtures.companion import binary as binary
from tests.fixtures.companion import profile as profile
from tests.social.conftest import registered as registered
from tests.social.conftest import social as social
from wechat_mcp.desk.service import Desk
from wechat_mcp.desk.store import Store, initialize


class Clock:
    def __init__(self):
        self.now = int(time.time())

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def desk(social, clock):
    initialize(social.profile)
    return Desk(Store(social, clock))

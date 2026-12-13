# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from __future__ import annotations

import pytest

from tests.fixtures.companion import binary as binary
from tests.fixtures.companion import profile as profile


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.delenv("WECHAT_MCP_CACHE_DIR", raising=False)
    return folder

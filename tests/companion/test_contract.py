# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Check the independent capability inventory against this phase's executable contract."""

from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path

import pytest

from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.mcp.connection import Snapshot, create_connection_server

DOCS = Path(__file__).resolve().parents[2] / "docs"


def test_every_phase_two_outcome_has_an_acceptance_gate():
    matrix = (DOCS / "FEATURE_MATRIX.md").read_text(encoding="utf8")
    plan = (DOCS / "ACCEPTANCE.md").read_text(encoding="utf8")
    rows = [line.split("|") for line in matrix.splitlines() if re.match(r"^\| [A-Z]+\d+ ", line)]
    expected = {row[1].strip() for row in rows if row[4].strip().startswith("P2 ")}
    section = plan.split("## P2 — connection profiles")[1].split("## Runbook")[0]
    observed = re.findall(r"^\| ([A-Z]+\d+) ", section, re.MULTILINE)
    assert expected and len(observed) == len(set(observed))
    assert set(observed) == expected


@pytest.mark.asyncio
async def test_connection_profile_matches_published_tools(profile):
    catalog = (DOCS / "TOOLS.md").read_text(encoding="utf8")
    section = catalog.split("## Connection profile")[1].split("## Core FastMCP Tools")[0]
    documented = set(re.findall(r"^\| `(wechat_core_\w+)` ", section, re.MULTILINE))
    with closing(ConnectionManager(profile)) as manager, closing(Snapshot(profile)) as snapshot:
        server = create_connection_server(manager, snapshot)
        assert {tool.name for tool in await server.list_tools()} == documented
        assert len(await server.list_resource_templates()) == 1
        assert await server.list_resources() == []
        assert await server.list_prompts() == []

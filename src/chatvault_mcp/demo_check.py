# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""Verify a fresh, local stdio demo without reading client configuration."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from chatvault_mcp.mcp.metadata import resolve_allowed_tools


_HINTS = {
    "start": "Check that the installation can start Python and write to the temporary directory.",
    "tools": "Check the installed version. The demo requires the read-only triage catalog.",
    "health": "Demo isolation or database readiness was not confirmed. No conversations were queried.",
    "sessions": "The demo should contain three conversations. Check the installation and available disk space.",
    "search": "The sample meeting was not found in Alice's conversation. Check the installed package version.",
    "cleanup": "Check permissions on the temporary directory before retrying.",
}


async def _query(session: ClientSession, name: str, **args) -> dict:
    reply = await session.call_tool("wechat_core_" + name, args)
    if reply.isError:
        raise ValueError(name)
    return reply.structuredContent or json.loads(reply.content[0].text)


async def _check() -> dict:
    result = {"schema": "wechat.core.demo_check.v1", "ok": False}
    stage = "start"
    try:
        with TemporaryDirectory(prefix="chatvault-demo-") as root, open(os.devnull, "w") as errors:
            env = dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR"), root)
            env.update(PYTHONUTF8="1", CHATVAULT_MCP_NO_UPDATE_CHECK="1")
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "chatvault_mcp.cli", "mcp", "--demo", "--demo-dir", str(Path(root) / "data"),
                      "--read-only", "--toolsets", "triage"],
                cwd=root, env=env,
            )
            async with stdio_client(params, errlog=errors) as streams, ClientSession(
                *streams, read_timeout_seconds=timedelta(seconds=20)
            ) as session:
                await session.initialize()
                stage = "tools"
                catalog = await session.list_tools()
                tools = catalog.tools
                expected = resolve_allowed_tools("triage", read_only=True)
                if (catalog.nextCursor or len(tools) != len(expected) or {t.name for t in tools} != expected
                        or not all(t.annotations and t.annotations.readOnlyHint is True for t in tools)):
                    raise ValueError(stage)
                stage = "health"
                health = await _query(session, "health")
                if (health.get("demo_mode") is not True or health.get("db_available") is not True
                        or health.get("send_scope") != "disabled"):
                    raise ValueError(stage)
                stage = "sessions"
                chats = (await _query(session, "sessions", limit=10))["sessions"]
                if len(chats) != 3:
                    raise ValueError(stage)
                stage = "search"
                alice = await _query(session, "resolve_session", query="Alice")
                if not alice["found"] or alice["ambiguous"]:
                    raise ValueError(stage)
                rows = (await _query(session, "search_all", query="Coffee Lab"))["results"]
                if not any(row["session"] == alice["session"] and "明天下午三点在 Coffee Lab" in row["content"]
                           for row in rows):
                    raise ValueError(stage)
                stage = "cleanup"
    except Exception:
        # Never print raw child errors, paths, or message contents.
        return {**result, "stage": stage, "hint": _HINTS[stage]}
    return {**result, "ok": True, "demo_mode": True, "send_scope": "disabled",
            "read_only_tools": len(tools), "sessions": len(chats), "meeting_found": True}


def check_demo() -> dict:
    return asyncio.run(_check())

# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Opt-in stdio tools. Preserve the same bound signatures the owner CLI validates."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Callable
from functools import wraps

from mcp.server.fastmcp import FastMCP

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.mcp.metadata import EXTERNAL_ACTION, tool_annotation_for
from chatvault_mcp.privacy_scope import PrivacyMetadataError
from chatvault_mcp.social.api import ACTIONS, ARCHIVE, DEMO, READ, envelope, methods
from chatvault_mcp.social.command import COMMAND_ENV
from chatvault_mcp.social.scope import Access


def _tool(access: Access, method: Callable):
    @wraps(method)
    async def invoke(**args) -> dict:
        try:
            result = await asyncio.to_thread(method, **args)
        except ConnectionProblem as exc:
            result = {"state": "unavailable", "code": exc.code}
        except (
            OSError,
            sqlite3.Error,
            TypeError,
            ValueError,
            LookupError,
            PrivacyMetadataError,
            OverflowError,
            RecursionError,
        ):
            result = {"state": "unavailable", "code": "social_unavailable"}
        return envelope(access, result)

    return invoke


def install_social(server: FastMCP, access: Access) -> None:
    descriptions = {**READ, **ARCHIVE, **DEMO, **ACTIONS}
    for name, method in methods(access).items():
        tool_name = f"wechat_social_{name}"
        annotations = tool_annotation_for(tool_name)
        if name == "simulate" and os.getenv(COMMAND_ENV):
            annotations = EXTERNAL_ACTION
        server.add_tool(
            _tool(access, method),
            name=tool_name,
            description=descriptions[name],
            annotations=annotations,
        )

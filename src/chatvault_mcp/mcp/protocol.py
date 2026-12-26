# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Wire conventions shared by the main and scoped FastMCP catalogs."""
from __future__ import annotations

import json
from typing import Any, Callable

from mcp import types
from mcp.server.fastmcp import FastMCP

from chatvault_mcp.mcp.errors import ERROR_SCHEMA


def parse_snapshot_cursor(cursor: str | int) -> int:
    if isinstance(cursor, str):
        try:
            value = int(cursor.strip().removeprefix("cursor_"))
        except ValueError as exc:
            raise ValueError("Invalid cursor format; use next_cursor from the previous page") from exc
    elif type(cursor) is int:
        value = cursor
    else:
        raise ValueError(f"Invalid cursor type: {type(cursor).__name__}")
    if value < 0:
        raise ValueError("Cursor offset must be non-negative")
    if value > 2**63 - 1:
        raise ValueError("Cursor offset exceeds the snapshot range")
    return value


_HINTS = {
    "cursor": "Reuse next_cursor with the same filters.",
    "offset": "Rows to skip. Omit with cursor.",
    "latest": "Use false when paging with cursor.",
    "order": "asc oldest first, desc newest first.",
    "enrich_media": "auto derives locally. Read-only uses cache.",
    "session": "Exact resolved session ID.",
    "idempotency_key": "One key per operation. Reuse only for the same request.",
}


class ChatVaultMCP(FastMCP):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.sync_handlers: dict[str, Callable[..., Any]] = {}

    def remove_tool(self, name: str) -> None:
        super().remove_tool(name)
        self.sync_handlers.pop(name, None)

    async def list_resources(self) -> list[types.Resource]:
        resources = await super().list_resources()
        push = getattr(self, "_wechat_event_push", None)
        if push and push.privacy_active and push.privacy_active():
            # Group names themselves are private. This also handles a policy
            # enabled after the static resources were initially registered.
            resources = [
                r for r in resources
                if str(r.uri) not in push.resources or await push.discoverable(r.uri)
            ]
        return resources

    async def list_tools(self) -> list[types.Tool]:
        tools = await super().list_tools()
        for tool in tools:
            if not tool.name.startswith("wechat_core_") and tool.name not in ("wechat_messages", "wechat_search"):
                continue
            props = tool.inputSchema.get("properties", {})
            for key, hint in _HINTS.items():
                if key not in props:
                    continue
                if key == "offset" and "cursor" not in props:
                    continue
                if key == "session" and key not in tool.inputSchema.get("required", []):
                    continue
                if key == "cursor" and tool.name == "wechat_core_events":
                    hint = "Opaque next_cursor. Check gap." if "handle" in props else "Journal sequence (decimal)."
                props[key].setdefault("description", hint)
            if "refresh" in props and tool.name in (
                "wechat_core_messages", "wechat_core_sessions", "wechat_core_search", "wechat_core_search_all",
                "wechat_core_context", "wechat_core_threads", "wechat_messages", "wechat_search",
            ):
                props["refresh"].setdefault("description", "Refresh local history before reading.")
            if tool.name == "wechat_core_recalls":
                props["refresh"]["description"] = "Scan the specified session for recalls outside read-only demo mode."
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        result = await super().call_tool(name, arguments)
        # Keep the SDK's exact serialized text, including all redaction and hints.
        # Only a top-level error envelope is an error, never quoted chat content.
        if isinstance(result, list) and len(result) == 1 and isinstance(result[0], types.TextContent):
            text = result[0].text
            if ERROR_SCHEMA in text:
                try:
                    payload = json.loads(text)
                except ValueError:
                    return result
                if isinstance(payload, dict) and payload.get("schema") == ERROR_SCHEMA:
                    return types.CallToolResult(content=result, isError=True)
        return result

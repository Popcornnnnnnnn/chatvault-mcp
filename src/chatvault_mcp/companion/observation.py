# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One fixed read-only operation over stdio, selected by the local owner."""

import asyncio
import json
from collections.abc import Callable


async def serve_observation(tool: str, description: str, observe: Callable[[], dict]) -> None:
    """Expose no profile, configuration, paths or general WeChat tools in this process."""
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    server = Server(tool.replace("_", "-"))

    @server.list_tools()
    async def tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=tool,
                description=description,
                inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
                annotations=types.ToolAnnotations(
                    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
                ),
            )
        ]

    # Route this zero-argument request before the SDK logs unrecognized tool
    # names or echoes rejected arguments. The peer cannot supply a command.
    async def call(request: types.CallToolRequest) -> types.ServerResult:
        params = request.params
        if params.name != tool or params.arguments:
            reply = types.CallToolResult(
                content=[types.TextContent(type="text", text="invalid_observation_request")], isError=True
            )
        else:
            data = await asyncio.to_thread(observe)
            reply = types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(data))], structuredContent=data
            )
        return types.ServerResult(reply)

    server.request_handlers[types.CallToolRequest] = call
    async with stdio_server() as (read, write):
        try:
            await server.run(read, write, server.create_initialization_options())
        finally:
            await write.aclose()

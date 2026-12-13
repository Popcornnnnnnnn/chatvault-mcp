# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""A separate, explicitly selected macOS window census. Never authorize a login from it."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, model_validator

from wechat_mcp.companion.client import executable_path
from wechat_mcp.companion.profile import ConnectionProblem, StrictRecord
from wechat_mcp.maintenance import diagnostics
from wechat_mcp.maintenance.common import MaintenanceError, document

SCHEMA = "wechat.window-survey.v1"
TOOL = "wechat_window_status"
Count = Annotated[int, Field(ge=0, le=512)]


class Windows(StrictRecord):
    standard: Count
    dialogs: Count
    other: Count
    instances_with_standard_windows: Count


class Observed(StrictRecord):
    state: Literal["observed"]
    version: str = Field(pattern=r"^[0-9]{1,6}(\.[0-9]{1,6}){1,3}$")
    build: str = Field(pattern=r"^[0-9]{1,10}$")
    instances: int = Field(ge=0, le=8)
    window_access: Literal["observed", "permission_required", "unavailable"]
    windows: Windows | None = None

    @model_validator(mode="after")
    def consistent(self) -> Observed:
        if (self.windows is not None) != (self.window_access == "observed"):
            raise ValueError("Missing or unexpected counts")
        w = self.windows
        if w is not None:
            hosts = w.instances_with_standard_windows
            if not (
                hosts <= self.instances
                and hosts <= w.standard <= 64 * hosts
                and w.standard + w.dialogs + w.other <= 64 * self.instances
            ):
                raise ValueError("Impossible window counts")
        return self


class Unavailable(StrictRecord):
    state: Literal["unavailable"]
    code: Literal[
        "process_or_windows_changed",
        "access_changed",
        "too_many_instances",
        "unverified_instance",
        "unverified_installation",
        "probe_unavailable",
        "desktop_changed",
        "desktop_unavailable",
        "busy",
    ]


_report = TypeAdapter(Annotated[Observed | Unavailable, Field(discriminator="state")])


def _decode(raw: bytes) -> dict:
    report = document(raw, 4096)
    if report.pop("schema", None) != SCHEMA:
        raise ValueError("Unexpected schema")
    return report


def _envelope(**details) -> dict:
    return {
        "schema": SCHEMA,
        "source": "macos_window_observation",
        **_report.validate_python(details).model_dump(exclude_none=True),
        "verified_accounts": None,
        "message_access": False,
        "native_send": False,
        "external_dispatch": False,
    }


class Survey:
    """One trusted owner-selected desktop binary, pinned for the lifetime of this session."""

    def __init__(self, app: Path):
        self._lock = threading.Lock()
        self._path = executable_path(app)
        self._stamp = self._identity()
        try:
            diagnostics.component(self._path, "wechat-desk")
        except (MaintenanceError, OSError, subprocess.SubprocessError, ValueError):
            raise ConnectionProblem("desktop_unavailable") from None
        self._verify()

    def _identity(self) -> tuple[int, ...]:
        info = executable_path(self._path).stat()
        return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size

    def _verify(self) -> None:
        if self._identity() != self._stamp:
            raise ConnectionProblem("desktop_changed")

    def read(self) -> dict:
        if not self._lock.acquire(blocking=False):
            return _envelope(state="unavailable", code="busy")
        try:
            self._verify()
            report = _decode(diagnostics.component_report(self._path, window_status=True, timeout=8))
            self._verify()
            return _envelope(**report)
        except ConnectionProblem as exc:
            code = "desktop_changed" if exc.code == "desktop_changed" else "desktop_unavailable"
            return _envelope(state="unavailable", code=code)
        except (
            OSError,
            MaintenanceError,
            subprocess.SubprocessError,
            ValueError,
            TypeError,
            OverflowError,
            RecursionError,
        ):
            return _envelope(state="unavailable", code="probe_unavailable")
        finally:
            self._lock.release()


async def serve(observer: Survey) -> None:
    """Expose no profile, configuration, paths or general WeChat tools in this process."""
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    server = Server("wechat-window-status")

    @server.list_tools()
    async def tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=TOOL,
                description="Count signed native Mac WeChat instances and top-level windows. Cannot verify logins or access messages.",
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
        if params.name != TOOL or params.arguments:
            reply = types.CallToolResult(
                content=[types.TextContent(type="text", text="invalid_observation_request")], isError=True
            )
        else:
            data = await asyncio.to_thread(observer.read)
            reply = types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(data))], structuredContent=data
            )
        return types.ServerResult(reply)

    server.request_handlers[types.CallToolRequest] = call
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())

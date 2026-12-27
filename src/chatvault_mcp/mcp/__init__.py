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

"""FastMCP Server module exposing configurable tools, resource push, and safe error envelopes."""
from __future__ import annotations

from chatvault_mcp.mcp.errors import ERROR_SCHEMA, redact_sensitive, safe_error
from chatvault_mcp.mcp.metadata import (
    TOOLSET_PRESETS,
    TOOLSETS,
    VALID_TOOLSET_NAMES,
    is_read_only_tool,
    parse_toolsets,
    resolve_allowed_tools,
)
from chatvault_mcp.mcp.push import EventPush, install_event_push
from chatvault_mcp.mcp.server import TOOL_REQUIRED, create_mcp_server
from chatvault_mcp.mcp.spotlighting import (
    ToxicFlowGuard,
    ToxicFlowVerdict,
    apply_spotlighting,
    sanitize_untrusted_text,
)

__all__ = [
    "create_mcp_server",
    "safe_error",
    "redact_sensitive",
    "TOOL_REQUIRED",
    "TOOLSETS",
    "TOOLSET_PRESETS",
    "VALID_TOOLSET_NAMES",
    "is_read_only_tool",
    "parse_toolsets",
    "resolve_allowed_tools",
    "EventPush",
    "install_event_push",
    "ERROR_SCHEMA",
    "ToxicFlowGuard",
    "ToxicFlowVerdict",
    "apply_spotlighting",
    "sanitize_untrusted_text",
]

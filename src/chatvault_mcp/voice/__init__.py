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

"""Local voice-call records and conservative call-screening orchestration."""

from chatvault_mcp.voice.calls import CallRecord, parse_call_record
from chatvault_mcp.voice.queries import list_call_records
from chatvault_mcp.voice.screening import (
    DEFAULT_DISCLOSURE,
    CallScreeningBackend,
    ScreeningDecision,
    ScreeningOutcome,
    ScreeningPolicy,
    VoiceCallScreener,
    decide_incoming_call,
)

__all__ = [
    "CallRecord",
    "CallScreeningBackend",
    "DEFAULT_DISCLOSURE",
    "ScreeningDecision",
    "ScreeningOutcome",
    "ScreeningPolicy",
    "VoiceCallScreener",
    "decide_incoming_call",
    "list_call_records",
    "parse_call_record",
]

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

"""Read-only, bounded handoff summary for one saved call transcript."""
from __future__ import annotations

import re

from chatvault_mcp.privacy import strip_invisible_controls
from chatvault_mcp.voice.transcripts import Conversation

MAX_EXCERPT_CHARS = 200
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(_CTRL_RE.sub(" ", strip_invisible_controls(value)).split())


def _bounded(text: str, limit: int = MAX_EXCERPT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = (limit - 1) // 2
    tail = limit - 1 - head
    return text[:head] + "…" + text[-tail:], True


def _last_turn(turns: list[dict], role: str) -> dict | None:
    turn = max((t for t in turns if t.get("role") == role), key=lambda t: t["index"], default=None)
    if turn is None or not (text := _clean_text(turn.get("text"))):
        return None
    excerpt, truncated = _bounded(text)
    return {"role": role, "turn": turn["index"], "text": excerpt, "truncated": truncated}


def handoff_summary(call: Conversation) -> dict:
    """Summarize observed transcript evidence without inferring intent or urgency."""
    turns = call.turns
    if any(type(t["index"]) is not int or t["index"] < 0 for t in turns):
        raise ValueError("Invalid transcript index")
    caller_request = _last_turn(turns, "caller")
    assistant_response = _last_turn(turns, "assistant")
    precedes = None
    if caller_request is not None and assistant_response is not None:
        precedes = assistant_response["turn"] < caller_request["turn"]
    incomplete = call.save_error == "incomplete"
    missing = []
    if caller_request is None:
        missing.append("caller_request")
    if assistant_response is None:
        missing.append("assistant_response")
    elif precedes:
        missing.append("assistant_response_after_caller_request")
    if incomplete:
        missing.append("end_state")
    return {
        "schema": "chatvault.call.handoff.v1",
        "id": call.id,
        "engine": _clean_text(call.engine)[:80],
        "started": call.started,
        "turn_count": len(turns),
        "observed": {
            "taken_over": call.taken_over,
            "ended": not incomplete,
            "incomplete": incomplete,
        },
        "caller_request": caller_request,
        "assistant_response": assistant_response,
        "assistant_response_precedes_caller_request": precedes,
        "missing_evidence": missing,
    }


def render_handoff(summary: dict) -> str:
    observed = summary.get("observed") or {}
    state = ["taken over" if observed.get("taken_over") else "not taken over"]
    if observed.get("ended"):
        state.append("ended")
    else:
        state.append("end not observed (transcript may be incomplete)")
    lines = [
        "Call handoff summary",
        f"ID: {summary.get('id') or 'unknown'}",
        f"Engine: {summary.get('engine') or 'unknown'}",
        "Observed state: " + "; ".join(state),
    ]
    for key, label in (("caller_request", "Caller request"), ("assistant_response", "Assistant response")):
        entry = summary.get(key)
        if entry is None:
            lines.append(f"{label}: missing (no recorded text)")
            continue
        turn = entry.get("turn")
        ref = f"turn {turn}" if turn is not None else "unknown turn"
        suffix = "; truncated" if entry.get("truncated") else ""
        lines.append(f"{label} ({ref}{suffix}): {entry.get('text', '')}")
    if summary.get("assistant_response_precedes_caller_request"):
        lines.append("Order: the last assistant response precedes the caller request; "
                     "no response after that request was recorded.")
    missing = summary.get("missing_evidence") or []
    if missing:
        lines.append("Missing evidence: " + ", ".join(missing))
    return "\n".join(lines)

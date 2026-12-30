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

MAX_EXCERPT_CHARS = 200
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(_CTRL_RE.sub(" ", value).split()).strip()


def _bounded(text: str, limit: int = MAX_EXCERPT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = (limit - 1) // 2
    tail = limit - 1 - head
    return text[:head] + "…" + text[-tail:], True


def _last_turn(call: object, role: str) -> tuple[dict | None, int | None]:
    turns = getattr(call, "turns", None)
    if not isinstance(turns, list):
        return None, None
    for position in range(len(turns) - 1, -1, -1):
        turn = turns[position]
        if not isinstance(turn, dict) or turn.get("role") != role:
            continue
        text = _clean_text(turn.get("text"))
        if not text:
            return None, None
        index = turn.get("index")
        turn_ref = index if type(index) is int and index >= 0 else None
        bounded, truncated = _bounded(text)
        return {"role": role, "turn": turn_ref, "text": bounded, "truncated": truncated}, position
    return None, None


def _assistant_precedes(caller: dict, caller_pos: int, assistant: dict, assistant_pos: int) -> bool:
    caller_turn, assistant_turn = caller.get("turn"), assistant.get("turn")
    if isinstance(caller_turn, int) and isinstance(assistant_turn, int) and caller_turn != assistant_turn:
        return assistant_turn < caller_turn
    return assistant_pos < caller_pos


def handoff_summary(call: object) -> dict:
    """Summarize observed transcript evidence without inferring intent or urgency."""
    caller_request, caller_pos = _last_turn(call, "caller")
    assistant_response, assistant_pos = _last_turn(call, "assistant")
    precedes = None
    if caller_request is not None and assistant_response is not None:
        precedes = _assistant_precedes(caller_request, caller_pos, assistant_response, assistant_pos)
    incomplete = getattr(call, "save_error", None) == "incomplete"
    missing = []
    if caller_request is None:
        missing.append("caller_request")
    if assistant_response is None:
        missing.append("assistant_response")
    elif precedes:
        missing.append("assistant_response_after_caller_request")
    if incomplete:
        missing.append("end_state")
    turns = getattr(call, "turns", None)
    return {
        "schema": "chatvault.call.handoff.v1",
        "id": getattr(call, "id", None),
        "engine": getattr(call, "engine", None),
        "started": getattr(call, "started", None),
        "turn_count": len(turns) if isinstance(turns, list) else 0,
        "observed": {
            "taken_over": bool(getattr(call, "taken_over", False)),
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

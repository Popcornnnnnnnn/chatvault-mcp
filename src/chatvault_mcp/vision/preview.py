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

"""Offline comparison of explicit JSONL files. Only source references leave the preview."""

from __future__ import annotations

from collections import defaultdict
from io import BytesIO
import json
import os
from pathlib import Path
import stat
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from chatvault_mcp.private_files import reject_path_symlinks
from .ocr import Box, Bubble, canonical_text
from .reconcile import BubbleEvent, DBMessage, Sender, WINDOW_SECONDS, reconcile

_MAX_BYTES = 8 * 1024 * 1024
_MAX_ROWS = 10_000


def _require_nonblank(value: str) -> str:
    value.encode("utf-8")  # JSON escapes can contain unpaired surrogates.
    if not canonical_text(value):
        raise ValueError("Expected nonblank text")
    return value


class _Message(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True, extra="forbid")

    session: str
    sender: Sender
    text: str

    @field_validator("session", "text", "message_id", check_fields=False)
    @classmethod
    def nonblank(cls, value: str) -> str:
        return _require_nonblank(value)


class _Perceived(_Message):
    observed_at: float = Field(ge=0)
    confidence: float = Field(ge=0, le=1)

    def event(self) -> BubbleEvent:
        side = "right" if self.sender == "self" else "left"
        return BubbleEvent(Bubble(side, (self.text,), (), Box(0, 0, 0, 0), self.confidence), self.observed_at)


class _Existing(_Message):
    message_id: str
    timestamp: float = Field(ge=0)


class _PollMessage(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True, extra="forbid")

    sender: Sender
    confidence: float = Field(ge=0, le=1)
    low_confidence: bool
    text: str

    @field_validator("text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        return _require_nonblank(value)


class _Poll(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, hide_input_in_errors=True, extra="forbid")

    schema_version: int
    status: Literal["updated", "unchanged", "empty"]
    poll: int = Field(ge=1)
    observed_at: float = Field(ge=0)
    resynced: bool
    messages: list[_PollMessage]

    @field_validator("schema_version")
    @classmethod
    def supported_version(cls, value: int) -> int:
        if value != 1:
            raise ValueError("Unsupported poll schema")
        return value

    @model_validator(mode="after")
    def _empty_status_has_no_messages(self) -> "_Poll":
        if self.status != "updated" and self.messages:
            raise ValueError("Expected no messages for this poll status")
        return self


_Row = TypeVar("_Row", bound=_Message)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Ambiguous JSONL fields")
    return fields


def _read_bytes(path: Path) -> bytes:
    # open_private_input tightens permissions, which a preview must leave untouched.
    path = reject_path_symlinks(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Expected a regular file")
        data = stream.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("Preview file too large")
    return data


def _read(path: Path, model: type[_Row]) -> dict[str, list[tuple[int, _Row]]]:
    data = _read_bytes(path)
    groups: dict[str, list[tuple[int, _Row]]] = defaultdict(list)
    seen: dict[tuple[str, str], _Existing] = {}
    for line, raw in enumerate(BytesIO(data), 1):
        if line > _MAX_ROWS:
            raise ValueError("Too many preview rows")
        row = model.model_validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields))
        if isinstance(row, _Existing):
            key = row.session, row.message_id
            if key in seen:
                if seen[key] != row:
                    raise ValueError("Inconsistent snapshot message ID")
                continue
            seen[key] = row
        groups[row.session].append((line, row))
    return groups


def _poll_session(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected a session string")
    return _require_nonblank(value)


def _read_polls(path: Path, session: str) -> list[tuple[int, int, _Perceived]]:
    data = _read_bytes(path)
    observations: list[tuple[int, int, _Perceived]] = []
    for line, raw in enumerate(BytesIO(data), 1):
        if line > _MAX_ROWS:
            raise ValueError("Too many poll rows")
        poll = _Poll.model_validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields))
        for index, message in enumerate(poll.messages, 1):
            if len(observations) >= _MAX_ROWS:
                raise ValueError("Too many expanded poll messages")
            observations.append(
                (
                    line,
                    index,
                    _Perceived(
                        session=session,
                        sender=message.sender,
                        text=message.text,
                        observed_at=poll.observed_at,
                        confidence=message.confidence,
                    ),
                )
            )
    return observations


def _session_preview(
    observations: list[tuple[int, int, _Perceived]],
    snapshot: list[tuple[int, _Existing]],
    *,
    poll_mode: bool,
) -> list[dict]:
    by_id = {}
    by_time = {}
    messages = []
    for line, row in snapshot:
        by_id[row.message_id] = line
        by_time.setdefault((row.sender, row.timestamp), line)
        messages.append(DBMessage(row.message_id, row.sender, row.text, row.timestamp))

    observations.sort(key=lambda item: (item[2].observed_at, item[0], item[1]))
    result = reconcile([row.event() for _, _, row in observations], messages)
    previous = {}
    candidates = []
    for (line, message_index, _), annotation in zip(observations, result.ocr_annotations, strict=True):
        key = annotation.sender, annotation.content_hash
        at = annotation.observed_at
        prior = previous.get(key)
        if poll_mode:
            candidate = {
                "poll_line": line,
                "poll_message": message_index,
                "confidence": annotation.confidence,
                "low_confidence": annotation.low_confidence,
            }
        else:
            candidate = {
                "perceived_line": line,
                "confidence": annotation.confidence,
                "low_confidence": annotation.low_confidence,
            }
        # Each snapshot occurrence gets first claim, even when the text repeats.
        if annotation.message_id is not None:
            candidate.update(status="matched", existing_line=by_id[annotation.message_id])
        elif prior and at - prior[0] <= WINDOW_SECONDS:
            duplicate_of = (
                {"poll_line": prior[1], "poll_message": prior[2]}
                if poll_mode
                else prior[1]
            )
            candidate.update(status="duplicate", duplicate_of=duplicate_of)
        elif (annotation.sender, at) in by_time:
            candidate.update(status="conflict", existing_line=by_time[annotation.sender, at])
        else:
            candidate.update(status="new")
        if candidate["status"] in ("matched", "new"):
            previous[key] = at, line, message_index
        candidates.append(candidate)
    return candidates


def preview(perceived: Path, existing: Path, *, poll_session: str | None = None) -> dict:
    try:
        if poll_session is not None:
            session = _poll_session(poll_session)
            poll_observations = _read_polls(perceived, session)
            events = None
        else:
            poll_observations = None
            session = ""
            events = _read(perceived, _Perceived)
    except (OSError, ValueError, RecursionError):
        return {"status": "error", "reason": "invalid_perceived"}
    try:
        snapshots = _read(existing, _Existing)
    except (OSError, ValueError, RecursionError):
        return {"status": "error", "reason": "invalid_existing"}

    if events is None:
        assert poll_observations is not None
        candidates = _session_preview(poll_observations, snapshots.get(session, []), poll_mode=True)
    else:
        candidates = []
        for session_label, observations in events.items():
            rows = [(line, 0, row) for line, row in observations]
            candidates.extend(_session_preview(rows, snapshots.get(session_label, []), poll_mode=False))
    candidates.sort(
        key=lambda item: (item["poll_line"], item["poll_message"])
        if poll_session is not None
        else item["perceived_line"]
    )
    counts = dict.fromkeys(("matched", "new", "duplicate", "conflict"), 0)
    for candidate in candidates:
        counts[candidate["status"]] += 1
    return {"status": "preview", "counts": counts, "candidates": candidates}

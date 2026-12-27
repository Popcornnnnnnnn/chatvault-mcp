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

"""Merge OCR bubble events into DB messages with DB priority and restart-safe dedup.

DB is the source of truth. OCR only annotates existing rows (sender + canonical text
hash within a ±5 minute window) and supplies fallback messages for the gap where the
DB has not caught up yet. Persisted state holds hashes and geometry, never message text.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Literal, Mapping, Sequence

from chatvault_mcp.private_files import open_private_input, private_output
from chatvault_mcp.vision.ocr import (
    Box,
    Bubble,
    LOW_CONFIDENCE_THRESHOLD,
    text_hash,
)

Sender = Literal["self", "peer"]
Source = Literal["db", "vision_fallback"]

WINDOW_SECONDS = 300.0
SIDE_TO_SENDER: dict[str, Sender] = {"left": "peer", "right": "self"}
STATE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class DBMessage:
    message_id: str
    sender: Sender
    text: str
    timestamp: float

    @property
    def content_hash(self) -> str:
        return text_hash(self.text)


@dataclass(frozen=True)
class BubbleEvent:
    bubble: Bubble
    observed_at: float


@dataclass(frozen=True)
class OCRAnnotation:
    message_id: str | None
    fallback_key: str | None
    sender: Sender
    content_hash: str
    confidence: float
    low_confidence: bool
    bbox: Box
    observed_at: float
    status: str


@dataclass(frozen=True)
class ReconciledMessage:
    key: str
    message_id: str | None
    sender: Sender
    text: str
    timestamp: float
    source: Source
    confidence: float | None = None
    low_confidence: bool = False
    bbox: Box | None = None
    ocr_confirmed: bool = False


@dataclass(frozen=True)
class SeenRecord:
    sender: Sender
    content_hash: str
    timestamp: float
    confidence: float
    low_confidence: bool
    bbox: Box | None = None

    def to_dict(self) -> dict:
        return {
            "sender": self.sender,
            "content_hash": self.content_hash,
            "timestamp": self.timestamp,
            "confidence": self.confidence,
            "low_confidence": self.low_confidence,
            "bbox": _bbox_to_list(self.bbox),
        }


def _bbox_to_list(box: Box | None) -> list[float] | None:
    return [box.x, box.y, box.width, box.height] if box is not None else None


def _bbox_from_list(value: object) -> Box | None:
    if isinstance(value, (list, tuple)) and len(value) == 4:
        try:
            return Box(*(float(item) for item in value))
        except (TypeError, ValueError):
            return None
    return None


@dataclass(frozen=True)
class ReconcileState:
    session: str = ""
    seen: tuple[SeenRecord, ...] = ()
    last_bubble_keys: tuple[str, ...] = ()
    last_frame_hash: str = ""
    schema_version: int = STATE_SCHEMA_VERSION

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "session": self.session,
            "seen": [record.to_dict() for record in self.seen],
            "last_bubble_keys": list(self.last_bubble_keys),
            "last_frame_hash": self.last_frame_hash,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "ReconcileState":
        if not isinstance(payload, dict) or payload.get("schema_version") != STATE_SCHEMA_VERSION:
            raise ValueError("unsupported reconcile state schema")
        session = str(payload.get("session", ""))
        last_frame_hash = str(payload.get("last_frame_hash", ""))
        raw_seen = payload.get("seen", [])
        seen: list[SeenRecord] = []
        if isinstance(raw_seen, list):
            for item in raw_seen:
                if not isinstance(item, dict):
                    continue
                sender = item.get("sender")
                if sender not in ("self", "peer"):
                    continue
                content_hash = str(item.get("content_hash", ""))
                if not content_hash:
                    continue
                try:
                    record = SeenRecord(
                        sender=sender,
                        content_hash=content_hash,
                        timestamp=float(item.get("timestamp", 0.0)),
                        confidence=float(item.get("confidence", 0.0)),
                        low_confidence=bool(item.get("low_confidence", False)),
                        bbox=_bbox_from_list(item.get("bbox")),
                    )
                except (TypeError, ValueError):
                    continue
                seen.append(record)
        raw_keys = payload.get("last_bubble_keys", [])
        keys = tuple(str(key) for key in raw_keys) if isinstance(raw_keys, list) else ()
        return cls(
            session=session,
            seen=tuple(seen),
            last_bubble_keys=keys,
            last_frame_hash=last_frame_hash,
        )

    def save(self, path: Path | str) -> None:
        destination = Path(path)
        with private_output(destination, "w") as handle:
            json.dump(self.to_dict(), handle, ensure_ascii=False, sort_keys=True)

    @classmethod
    def load(cls, path: Path | str) -> "ReconcileState":
        source = Path(path)
        if not source.is_file():
            return cls()
        try:
            with open_private_input(source) as handle:
                payload = json.load(handle)
        except (OSError, ValueError, TypeError):
            return cls()
        try:
            return cls.from_dict(payload)
        except (ValueError, TypeError, KeyError):
            return cls()


@dataclass(frozen=True)
class ReconcileResult:
    merged: tuple[ReconciledMessage, ...]
    new_fallback: tuple[ReconciledMessage, ...]
    ocr_annotations: tuple[OCRAnnotation, ...]
    suppressed_low_confidence: int
    state: ReconcileState


@dataclass
class _Slot:
    kind: str
    ref: object
    ts: float
    matched_seen: bool = False
    matched_event: bool = False


def _fallback_key(sender: Sender, content_hash: str, index: int, observed_at: float) -> str:
    return f"vision:{sender}:{content_hash[:16]}:{int(observed_at)}:{index}"


def _fallback_stub_key(sender: Sender, content_hash: str) -> str:
    return f"vision:{sender}:{content_hash[:16]}"


def _closest_slot(candidates: Sequence[_Slot], target: float, window_seconds: float) -> _Slot | None:
    best: _Slot | None = None
    best_key: tuple[float, int, float] | None = None
    for slot in candidates:
        distance = abs(slot.ts - target)
        if distance > window_seconds:
            continue
        key = (distance, 0 if slot.kind == "db" else 1, slot.ts)
        if best_key is None or key < best_key:
            best = slot
            best_key = key
    return best


def reconcile(
    events: Sequence[BubbleEvent],
    db_messages: Sequence[DBMessage],
    state: ReconcileState | None = None,
    *,
    window_seconds: float = WINDOW_SECONDS,
    low_confidence_threshold: float = LOW_CONFIDENCE_THRESHOLD,
    match_seen: bool = True,
) -> ReconcileResult:
    """Merge OCR events into DB rows; emit only unseen fallback messages as new changes."""
    current_state = state if state is not None else ReconcileState()

    unique_db: list[DBMessage] = []
    db_ids: set[str] = set()
    for message in db_messages:
        if message.message_id in db_ids:
            continue
        db_ids.add(message.message_id)
        unique_db.append(message)

    db_groups: dict[tuple[Sender, str], list[_Slot]] = {}
    for message in unique_db:
        slot = _Slot("db", message.message_id, message.timestamp)
        db_groups.setdefault((message.sender, message.content_hash), []).append(slot)

    kept_seen: list[SeenRecord] = []
    seen_slots: dict[tuple[Sender, str], list[_Slot]] = {}
    for record in current_state.seen:
        group = db_groups.get((record.sender, record.content_hash), [])
        db_match = _closest_slot(
            [slot for slot in group if not slot.matched_seen], record.timestamp, window_seconds
        )
        if db_match is not None:
            db_match.matched_seen = True
            continue
        index = len(kept_seen)
        kept_seen.append(record)
        seen_slots.setdefault((record.sender, record.content_hash), []).append(
            _Slot("seen", index, record.timestamp)
        )

    annotations: list[OCRAnnotation] = []
    new_fallback: list[ReconciledMessage] = []
    new_seen: list[SeenRecord] = []
    seen_updates: dict[int, SeenRecord] = {}
    suppressed = 0

    for event in events:
        bubble = event.bubble
        sender = SIDE_TO_SENDER[bubble.side]
        content_hash = text_hash(bubble.text)
        group_key = (sender, content_hash)
        low = bubble.confidence < low_confidence_threshold
        db_candidates = [slot for slot in db_groups.get(group_key, []) if not slot.matched_event]
        seen_candidates = [slot for slot in seen_slots.get(group_key, []) if not slot.matched_event] if match_seen else []
        chosen = _closest_slot(db_candidates + seen_candidates, event.observed_at, window_seconds)
        shared = {
            "sender": sender,
            "content_hash": content_hash,
            "confidence": bubble.confidence,
            "low_confidence": low,
            "bbox": bubble.bbox,
            "observed_at": event.observed_at,
        }
        if chosen is not None and chosen.kind == "db":
            chosen.matched_event = True
            annotations.append(
                OCRAnnotation(
                    message_id=str(chosen.ref),
                    fallback_key=None,
                    status="db_confirmed",
                    **shared,
                )
            )
            if low:
                suppressed += 1
        elif chosen is not None:
            chosen.matched_event = True
            seen_index = int(chosen.ref)
            original = kept_seen[seen_index]
            seen_updates[seen_index] = replace(
                original,
                timestamp=event.observed_at,
                confidence=max(original.confidence, bubble.confidence),
                bbox=bubble.bbox,
            )
            annotations.append(
                OCRAnnotation(
                    message_id=None,
                    fallback_key=_fallback_stub_key(sender, content_hash),
                    status="seen_repeat",
                    **shared,
                )
            )
            if low:
                suppressed += 1
        else:
            key = _fallback_key(sender, content_hash, len(new_fallback), event.observed_at)
            new_fallback.append(
                ReconciledMessage(
                    key=key,
                    message_id=None,
                    sender=sender,
                    text=bubble.text,
                    timestamp=event.observed_at,
                    source="vision_fallback",
                    confidence=bubble.confidence,
                    low_confidence=low,
                    bbox=bubble.bbox,
                )
            )
            new_seen.append(
                SeenRecord(
                    sender=sender,
                    content_hash=content_hash,
                    timestamp=event.observed_at,
                    confidence=bubble.confidence,
                    low_confidence=low,
                    bbox=bubble.bbox,
                )
            )
            annotations.append(
                OCRAnnotation(
                    message_id=None,
                    fallback_key=key,
                    status="new_fallback",
                    **shared,
                )
            )

    db_annotations = {
        annotation.message_id: annotation
        for annotation in annotations
        if annotation.message_id is not None
    }
    merged: list[ReconciledMessage] = []
    for message in unique_db:
        annotation = db_annotations.get(message.message_id)
        merged.append(
            ReconciledMessage(
                key=f"db:{message.message_id}",
                message_id=message.message_id,
                sender=message.sender,
                text=message.text,
                timestamp=message.timestamp,
                source="db",
                confidence=annotation.confidence if annotation else None,
                low_confidence=annotation.low_confidence if annotation else False,
                bbox=annotation.bbox if annotation else None,
                ocr_confirmed=annotation is not None,
            )
        )
    merged.extend(new_fallback)
    merged.sort(key=lambda item: (item.timestamp, 0 if item.source == "db" else 1, item.key))

    final_seen = [
        seen_updates.get(index, record) for index, record in enumerate(kept_seen)
    ] + new_seen
    final_state = ReconcileState(
        session=current_state.session,
        seen=tuple(final_seen),
        last_bubble_keys=current_state.last_bubble_keys,
        last_frame_hash=current_state.last_frame_hash,
    )
    return ReconcileResult(
        merged=tuple(merged),
        new_fallback=tuple(new_fallback),
        ocr_annotations=tuple(annotations),
        suppressed_low_confidence=suppressed,
        state=final_state,
    )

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

"""OCR result structures, left/right bubble aggregation, and suffix diffing.

Box coordinates are normalized to the recognized (cropped) image, origin top-left.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
from typing import Literal, Protocol, Sequence
import unicodedata

from chatvault_mcp.vision.capture import CHAT_VIEWPORT, Frame, Viewport, run_helper

Side = Literal["left", "right"]

LOW_CONFIDENCE_THRESHOLD = 0.75
GREEN_DELTA = 18
GREEN_MIN = 80
BUBBLE_GAP_RATIO = 0.6
ROW_OVERLAP_RATIO = 0.5
DEFAULT_CENTER_SPLIT = 0.5

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    width: float
    height: float

    def __post_init__(self) -> None:
        if not all(math.isfinite(value) for value in (self.x, self.y, self.width, self.height)):
            raise ValueError("box coordinates must be finite")
        if self.width < 0 or self.height < 0:
            raise ValueError("box width/height must be non-negative")

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def cx(self) -> float:
        return self.x + self.width / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.height / 2.0


def union_boxes(boxes: Sequence[Box]) -> Box:
    if not boxes:
        raise ValueError("cannot union an empty box sequence")
    x0 = min(box.x for box in boxes)
    y0 = min(box.y for box in boxes)
    x1 = max(box.right for box in boxes)
    y1 = max(box.bottom for box in boxes)
    return Box(x0, y0, x1 - x0, y1 - y0)


@dataclass(frozen=True)
class OCRBox:
    text: str
    confidence: float
    box: Box
    background_rgb: tuple[int, int, int] | None = None
    side_hint: Side | None = None


@dataclass(frozen=True)
class OCRResult:
    boxes: tuple[OCRBox, ...] = ()
    frame_hash: str = ""
    backend: str = "vision"


class VisionBackendError(RuntimeError):
    pass


class OCREngine(Protocol):
    def recognize(self, frame: Frame) -> OCRResult: ...


@dataclass(frozen=True)
class Bubble:
    side: Side
    lines: tuple[str, ...]
    boxes: tuple[OCRBox, ...]
    bbox: Box
    confidence: float
    low_confidence: bool = False

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    @property
    def key(self) -> str:
        return f"{self.side}:{text_hash(self.text)}"


@dataclass(frozen=True)
class BubbleDiff:
    new: tuple[Bubble, ...] = ()
    matched_prefix: int = 0
    resynced: bool = False


def normalize_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    return " ".join(normalized.split())


def canonical_text(text: str) -> str:
    return normalize_text(text).casefold()


def text_hash(text: str) -> str:
    return hashlib.sha256(canonical_text(text).encode("utf-8")).hexdigest()


def classify_side(item: OCRBox, *, center_split: float = DEFAULT_CENTER_SPLIT) -> Side:
    """WeChat owns right-side green bubbles; left-side bubbles are grey."""
    if item.side_hint in ("left", "right"):
        return item.side_hint
    if item.background_rgb is not None:
        r, g, b = item.background_rgb
        if g >= GREEN_MIN and g - max(r, b) >= GREEN_DELTA:
            return "right"
        return "left"
    return "right" if item.box.cx >= center_split else "left"


def _vertical_overlap_ratio(a: Box, b: Box) -> float:
    overlap = max(0.0, min(a.bottom, b.bottom) - max(a.y, b.y))
    denominator = min(a.height, b.height)
    if denominator <= 0:
        return 0.0
    return overlap / denominator


def _same_row(a: Box, b: Box) -> bool:
    if _vertical_overlap_ratio(a, b) >= ROW_OVERLAP_RATIO:
        return True
    minimum_height = min(a.height, b.height)
    if minimum_height <= 0:
        return False
    return abs(a.cy - b.cy) <= 0.5 * minimum_height


@dataclass(frozen=True)
class _Row:
    side: Side
    boxes: tuple[OCRBox, ...]
    text: str
    box: Box
    confidence: float


def _group_rows(items: Sequence[OCRBox], side: Side) -> list[_Row]:
    ordered = sorted(items, key=lambda item: (item.box.cy, item.box.x))
    clusters: list[list[OCRBox]] = []
    for item in ordered:
        target = None
        for cluster in clusters:
            if any(_same_row(item.box, member.box) for member in cluster):
                target = cluster
                break
        if target is None:
            clusters.append([item])
        else:
            target.append(item)
    rows: list[_Row] = []
    for cluster in clusters:
        cluster.sort(key=lambda item: item.box.x)
        parts = [" ".join(item.text.split()) for item in cluster if normalize_text(item.text)]
        text = " ".join(part for part in parts if part)
        box = union_boxes([item.box for item in cluster])
        confidence = min(item.confidence for item in cluster)
        rows.append(_Row(side=side, boxes=tuple(cluster), text=text, box=box, confidence=confidence))
    rows.sort(key=lambda row: (row.box.y, row.box.x))
    return rows


def _build_bubbles(
    rows: Sequence[_Row], *, low_confidence_threshold: float, gap_ratio: float
) -> list[Bubble]:
    grouped: list[list[_Row]] = []
    for row in rows:
        if grouped:
            current = grouped[-1]
            previous_box = current[-1].box
            gap = row.box.y - previous_box.bottom
            if gap <= gap_ratio * max(row.box.height, previous_box.height):
                current.append(row)
                continue
        grouped.append([row])
    bubbles: list[Bubble] = []
    for bubble_rows in grouped:
        boxes = tuple(item for row in bubble_rows for item in row.boxes)
        box = union_boxes([row.box for row in bubble_rows])
        confidence = min(row.confidence for row in bubble_rows)
        bubbles.append(
            Bubble(
                side=bubble_rows[0].side,
                lines=tuple(row.text for row in bubble_rows),
                boxes=boxes,
                bbox=box,
                confidence=confidence,
                low_confidence=confidence < low_confidence_threshold,
            )
        )
    return bubbles


def aggregate_bubbles(
    boxes: Sequence[OCRBox],
    *,
    center_split: float = DEFAULT_CENTER_SPLIT,
    low_confidence_threshold: float = LOW_CONFIDENCE_THRESHOLD,
    bubble_gap_ratio: float = BUBBLE_GAP_RATIO,
) -> tuple[Bubble, ...]:
    """Group same-side OCR boxes into rows and stacked rows into bubbles."""
    grouped: dict[Side, list[OCRBox]] = {"left": [], "right": []}
    for item in boxes:
        if not normalize_text(item.text):
            continue
        grouped[classify_side(item, center_split=center_split)].append(item)
    bubbles: list[Bubble] = []
    for side in ("left", "right"):
        if not grouped[side]:
            continue
        rows = _group_rows(grouped[side], side)
        bubbles.extend(
            _build_bubbles(
                rows,
                low_confidence_threshold=low_confidence_threshold,
                gap_ratio=bubble_gap_ratio,
            )
        )
    bubbles.sort(key=lambda bubble: (bubble.bbox.y, bubble.bbox.x, 0 if bubble.side == "left" else 1))
    return tuple(bubbles)


def bubble_keys(bubbles: Sequence[Bubble]) -> tuple[str, ...]:
    return tuple(bubble.key for bubble in bubbles)


def diff_bubbles(previous_keys: Sequence[str], current: Sequence[Bubble]) -> BubbleDiff:
    """Match the previous sequence tail against the current prefix and emit appended bubbles."""
    if not current:
        return BubbleDiff()
    if not previous_keys:
        return BubbleDiff(new=tuple(current), matched_prefix=0, resynced=True)
    current_keys = [bubble.key for bubble in current]
    max_overlap = min(len(previous_keys), len(current_keys))
    matched = 0
    for size in range(max_overlap, 0, -1):
        if list(previous_keys[-size:]) == current_keys[:size]:
            matched = size
            break
    if matched == 0:
        return BubbleDiff(new=tuple(current), matched_prefix=0, resynced=True)
    return BubbleDiff(new=tuple(current[matched:]), matched_prefix=matched, resynced=False)


def parse_ocr_json(payload: dict) -> OCRResult:
    """Parse boxes emitted by the Swift helper (coordinates relative to the cropped viewport)."""
    raw_boxes = payload.get("boxes", [])
    items: list[OCRBox] = []
    if isinstance(raw_boxes, list):
        for entry in raw_boxes:
            if not isinstance(entry, dict):
                continue
            try:
                box = Box(
                    float(entry["x"]),
                    float(entry["y"]),
                    float(entry["width"]),
                    float(entry["height"]),
                )
                confidence = float(entry.get("confidence", 0.0))
                text = entry["text"]
                if not isinstance(text, str) or not text.strip() or not math.isfinite(confidence):
                    continue
            except (KeyError, TypeError, ValueError):
                continue
            background: tuple[int, int, int] | None = None
            raw_background = entry.get("background_rgb")
            if isinstance(raw_background, (list, tuple)) and len(raw_background) == 3:
                try:
                    background = (
                        int(raw_background[0]),
                        int(raw_background[1]),
                        int(raw_background[2]),
                    )
                except (TypeError, ValueError):
                    background = None
            raw_side = entry.get("side")
            side_hint: Side | None = raw_side if raw_side in ("left", "right") else None
            items.append(
                OCRBox(
                    text=text,
                    confidence=max(0.0, min(1.0, confidence)),
                    box=box,
                    background_rgb=background,
                    side_hint=side_hint,
                )
            )
    return OCRResult(
        boxes=tuple(items),
        frame_hash=str(payload.get("frame_hash", "")),
        backend=str(payload.get("backend", "vision")),
    )


class SubprocessOCREngine:
    """Crop the viewport and run Vision OCR through the Swift helper."""

    def __init__(
        self,
        binary: Path | str,
        *,
        window_id: int | None = None,
        bundle_id: str | None = None,
        viewport: Viewport = CHAT_VIEWPORT,
        show_text: bool = False,
        timeout: float = 20.0,
    ) -> None:
        self.binary = str(binary)
        self.window_id = window_id
        self.bundle_id = bundle_id
        self.viewport = viewport
        self.show_text = show_text
        self.timeout = timeout

    def _selector(self) -> list[str]:
        if self.window_id is not None:
            return ["--window-id", str(self.window_id)]
        if self.bundle_id:
            return ["--bundle-id", self.bundle_id]
        raise ValueError("window_id or bundle_id is required")

    def recognize(self, frame: Frame) -> OCRResult:
        if frame.width_px <= 0 or frame.height_px <= 0:
            raise VisionBackendError("empty_frame")
        viewport = self.viewport
        command = [
            self.binary,
            "--ocr",
            "--json",
            "--viewport",
            f"{viewport.left},{viewport.top},{viewport.right},{viewport.bottom}",
            *self._selector(),
        ]
        if self.show_text:
            command.append("--show-text")
        payload = run_helper(command, self.timeout)
        status = str(payload.get("status", "ok"))
        if status != "ok":
            allowed = {
                "permission_denied",
                "window_not_found",
                "unavailable",
                "helper_failed",
            }
            raise VisionBackendError(status if status in allowed else "unavailable")
        return parse_ocr_json(payload)

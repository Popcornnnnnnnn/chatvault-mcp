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

"""Experimental ScreenCaptureKit + Vision OCR fallback for the zero-key-access case."""

from chatvault_mcp.vision.capture import (
    CHAT_VIEWPORT,
    CaptureAdapter,
    CaptureBusyError,
    CaptureLock,
    CaptureResult,
    Frame,
    FrameChangeDetector,
    FrameDecision,
    FrameGate,
    PixelRect,
    SubprocessCaptureAdapter,
    Viewport,
    crop_viewport,
    parse_capture_json,
    viewport_rect,
)
from chatvault_mcp.vision.ocr import (
    Box,
    Bubble,
    BubbleDiff,
    LOW_CONFIDENCE_THRESHOLD,
    OCRBox,
    OCREngine,
    OCRResult,
    SubprocessOCREngine,
    VisionBackendError,
    aggregate_bubbles,
    bubble_keys,
    canonical_text,
    classify_side,
    diff_bubbles,
    normalize_text,
    parse_ocr_json,
    text_hash,
    union_boxes,
)
from chatvault_mcp.vision.pipeline import PipelineResult, VisionFallbackPipeline
from chatvault_mcp.vision.reconcile import (
    WINDOW_SECONDS,
    BubbleEvent,
    DBMessage,
    OCRAnnotation,
    ReconcileResult,
    ReconcileState,
    ReconciledMessage,
    SeenRecord,
    reconcile,
)

__all__ = [
    "Box",
    "Bubble",
    "BubbleDiff",
    "BubbleEvent",
    "CHAT_VIEWPORT",
    "CaptureAdapter",
    "CaptureBusyError",
    "CaptureLock",
    "CaptureResult",
    "DBMessage",
    "Frame",
    "FrameChangeDetector",
    "FrameDecision",
    "FrameGate",
    "LOW_CONFIDENCE_THRESHOLD",
    "OCRAnnotation",
    "OCRBox",
    "OCREngine",
    "OCRResult",
    "PipelineResult",
    "PixelRect",
    "ReconcileResult",
    "ReconcileState",
    "ReconciledMessage",
    "SeenRecord",
    "SubprocessCaptureAdapter",
    "SubprocessOCREngine",
    "Viewport",
    "VisionBackendError",
    "VisionFallbackPipeline",
    "WINDOW_SECONDS",
    "aggregate_bubbles",
    "bubble_keys",
    "canonical_text",
    "classify_side",
    "crop_viewport",
    "diff_bubbles",
    "normalize_text",
    "parse_capture_json",
    "parse_ocr_json",
    "reconcile",
    "text_hash",
    "union_boxes",
    "viewport_rect",
]

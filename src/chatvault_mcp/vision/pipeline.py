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

"""Deterministic poll -> gate -> frame diff -> crop -> OCR -> reconcile pipeline."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import time
from typing import Callable, Sequence

from chatvault_mcp.vision.capture import (
    CaptureAdapter,
    CaptureLock,
    CHAT_VIEWPORT,
    FrameChangeDetector,
    FrameGate,
    Viewport,
    crop_viewport,
)
from chatvault_mcp.vision.ocr import (
    Bubble,
    LOW_CONFIDENCE_THRESHOLD,
    OCREngine,
    OCRResult,
    VisionBackendError,
    aggregate_bubbles,
    bubble_keys,
    diff_bubbles,
)
from chatvault_mcp.vision.reconcile import (
    BubbleEvent,
    DBMessage,
    ReconcileResult,
    ReconcileState,
    WINDOW_SECONDS,
    reconcile,
)


@dataclass(frozen=True)
class PipelineResult:
    status: str
    reason: str | None = None
    bubbles: tuple[Bubble, ...] = ()
    new_bubbles: tuple[Bubble, ...] = ()
    resynced: bool = False
    reconcile: ReconcileResult | None = None
    ocr_invoked: bool = False
    cropped: bool = False


class VisionFallbackPipeline:
    """One deterministic tick per poll(); capture, OCR, clock, and paths are injected."""

    def __init__(
        self,
        *,
        capture: CaptureAdapter,
        ocr: OCREngine,
        session: str,
        state_path: Path | str | None = None,
        lock_path: Path | str | None = None,
        gate: FrameGate | None = None,
        viewport: Viewport = CHAT_VIEWPORT,
        window_seconds: float = WINDOW_SECONDS,
        low_confidence_threshold: float = LOW_CONFIDENCE_THRESHOLD,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.capture = capture
        self.ocr = ocr
        self.session = session
        self.state_path = Path(state_path) if state_path is not None else None
        self.lock_path = Path(lock_path) if lock_path is not None else None
        self.gate = gate if gate is not None else FrameGate()
        self.viewport = viewport
        self.window_seconds = window_seconds
        self.low_confidence_threshold = low_confidence_threshold
        self._clock = clock
        loaded = ReconcileState.load(self.state_path) if self.state_path is not None else ReconcileState()
        if loaded.session != session:
            loaded = ReconcileState(session=session)
        self.state = loaded
        self.change_detector = FrameChangeDetector()
        if loaded.last_frame_hash:
            self.change_detector.restore(loaded.last_frame_hash)

    def poll(self, db_messages: Sequence[DBMessage] = ()) -> PipelineResult:
        now = float(self._clock())
        lock: CaptureLock | None = None
        if self.lock_path is not None:
            lock = CaptureLock(self.lock_path)
            if not lock.acquire():
                return PipelineResult(status="busy", reason="capture_busy")
        try:
            captured = self.capture.capture()
            if captured.status != "ok" or captured.frame is None:
                return PipelineResult(status="unavailable", reason=captured.status)
            frame = captured.frame
            decision = self.gate.evaluate(frame)
            if not decision.usable:
                return PipelineResult(status="rejected", reason=decision.reason)
            previous_fingerprint = self.change_detector.last_fingerprint
            if not self.change_detector.changed(frame):
                return PipelineResult(status="unchanged")
            cropped = crop_viewport(frame, self.viewport)
            try:
                ocr_result = self.ocr.recognize(cropped)
            except VisionBackendError as exc:
                self.change_detector.restore(previous_fingerprint)
                return PipelineResult(status="unavailable", reason=str(exc))
            result = reconcile_frame(
                ocr_result, self.state, now, db_messages,
                window_seconds=self.window_seconds,
                low_confidence_threshold=self.low_confidence_threshold,
            )
            if result.reconcile is not None:
                next_state = replace(result.reconcile.state, last_frame_hash=FrameChangeDetector.fingerprint(frame))
                if self.state_path is not None:
                    next_state.save(self.state_path)
                self.state = next_state
            else:
                self.change_detector.restore(previous_fingerprint)
            return result
        finally:
            if lock is not None:
                lock.release()


def reconcile_frame(
    ocr: OCRResult,
    state: ReconcileState,
    now: float,
    db_messages: Sequence[DBMessage] = (),
    *,
    window_seconds: float = WINDOW_SECONDS,
    low_confidence_threshold: float = LOW_CONFIDENCE_THRESHOLD,
) -> PipelineResult:
    """Shared by the single-capture Swift stream and injected Python adapters."""
    bubbles = aggregate_bubbles(ocr.boxes, low_confidence_threshold=low_confidence_threshold)
    if not bubbles:
        # A blank pane or transient OCR miss must not erase the scroll baseline.
        return PipelineResult(status="empty", ocr_invoked=True, cropped=True)
    diff = diff_bubbles(state.last_bubble_keys, bubbles)
    events = tuple(BubbleEvent(bubble=bubble, observed_at=now) for bubble in diff.new)
    recent = tuple(record for record in state.seen if record.timestamp >= now - window_seconds)
    reconciled = reconcile(
        events,
        db_messages,
        replace(state, seen=recent),
        window_seconds=window_seconds,
        low_confidence_threshold=low_confidence_threshold,
        # An aligned append is a new occurrence even if its text repeats.
        match_seen=diff.resynced,
    )
    next_state = replace(reconciled.state, last_bubble_keys=bubble_keys(bubbles))
    return PipelineResult(
        status="updated",
        bubbles=bubbles,
        new_bubbles=diff.new,
        resynced=diff.resynced,
        reconcile=replace(reconciled, state=next_state),
        ocr_invoked=True,
        cropped=True,
    )

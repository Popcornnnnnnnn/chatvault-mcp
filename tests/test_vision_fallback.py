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

"""Synthetic tests for the ScreenCaptureKit + Vision OCR fallback prototype."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

import pytest

from chatvault_mcp.vision import (
    Box,
    Bubble,
    BubbleEvent,
    CaptureBusyError,
    CaptureLock,
    CaptureResult,
    DBMessage,
    Frame,
    FrameGate,
    OCRBox,
    OCRResult,
    ReconcileState,
    SubprocessCaptureAdapter,
    SubprocessOCREngine,
    VisionBackendError,
    VisionFallbackPipeline,
    aggregate_bubbles,
    bubble_keys,
    classify_side,
    crop_viewport,
    diff_bubbles,
    parse_capture_json,
    parse_ocr_json,
    reconcile,
    text_hash,
    viewport_rect,
)

GREEN = (120, 220, 100)
GREY = (240, 240, 240)


class FakeCaptureAdapter:
    def __init__(self, results: list[CaptureResult]):
        self._results = list(results)
        self._last: CaptureResult | None = None
        self.calls = 0

    def push(self, result: CaptureResult) -> None:
        self._results.append(result)

    def capture(self) -> CaptureResult:
        self.calls += 1
        if self._results:
            self._last = self._results.pop(0)
        if self._last is None:
            raise AssertionError("no capture result configured")
        return self._last


class FakeOCREngine:
    def __init__(self, results: list[OCRResult] | None = None):
        self._results = list(results) if results else []
        self._last: OCRResult | None = None
        self.frames: list[Frame] = []
        self.error: str | None = None

    def recognize(self, frame: Frame) -> OCRResult:
        self.frames.append(frame)
        if self.error is not None:
            raise VisionBackendError(self.error)
        if self._results:
            self._last = self._results.pop(0)
        return self._last if self._last is not None else OCRResult()


def make_frame(
    *,
    width_pt: float = 600.0,
    height_pt: float = 500.0,
    scale: float = 2.0,
    pixel_hash: str | None = None,
    black_ratio: float = 0.0,
) -> Frame:
    width_px = int(width_pt * scale)
    height_px = int(height_pt * scale)
    return Frame(
        width_px=width_px,
        height_px=height_px,
        scale=scale,
        pixel_hash=pixel_hash if pixel_hash is not None else f"frame-{width_px}x{height_px}",
        black_ratio=black_ratio,
    )


def frame_with_pixels(width_pt: float = 300.0, height_pt: float = 300.0, shade: int = 200) -> Frame:
    width_px = int(width_pt)
    height_px = int(height_pt)
    pixels = bytes([shade, shade, shade, 255]) * (width_px * height_px)
    return Frame(
        width_px=width_px,
        height_px=height_px,
        scale=1.0,
        pixel_hash="",
        black_ratio=0.0,
        pixels=pixels,
    )


def otext(
    text: str,
    *,
    confidence: float = 0.95,
    x: float = 0.1,
    y: float = 0.1,
    width: float = 0.2,
    height: float = 0.05,
    background: tuple[int, int, int] | None = None,
    side: str | None = None,
) -> OCRBox:
    return OCRBox(
        text=text,
        confidence=confidence,
        box=Box(x, y, width, height),
        background_rgb=background,
        side_hint=side if side in ("left", "right") else None,
    )


def make_bubble(side: str, text: str, *, y: float = 0.1, confidence: float = 0.95) -> Bubble:
    box = Box(0.05 if side == "left" else 0.65, y, 0.25, 0.05)
    return Bubble(
        side=side,
        lines=tuple(text.split("\n")),
        boxes=(),
        bbox=box,
        confidence=confidence,
        low_confidence=confidence < 0.75,
    )


def test_minimized_thumbnail_is_rejected_without_ocr() -> None:
    tiny = Frame(width_px=92, height_px=184, scale=2.0, pixel_hash="minimized-46x92pt")
    capture = FakeCaptureAdapter([CaptureResult(tiny)])
    ocr = FakeOCREngine([OCRResult((otext("should not run"),))])
    pipeline = VisionFallbackPipeline(capture=capture, ocr=ocr, session="sess")

    result = pipeline.poll()

    assert result.status == "rejected"
    assert result.reason == "minimized_or_too_small"
    assert result.ocr_invoked is False
    assert ocr.frames == []
    assert pipeline.state.last_bubble_keys == ()


def test_black_screen_and_empty_frames_are_gated() -> None:
    black = make_frame(pixel_hash="black", black_ratio=1.0)
    empty = Frame(width_px=0, height_px=0, scale=2.0, pixel_hash="empty")
    capture = FakeCaptureAdapter([CaptureResult(black), CaptureResult(empty)])
    ocr = FakeOCREngine([OCRResult((otext("never"),))])
    pipeline = VisionFallbackPipeline(capture=capture, ocr=ocr, session="sess")

    first = pipeline.poll()
    second = pipeline.poll()

    assert first.status == "rejected" and first.reason == "black_screen"
    assert second.status == "rejected" and second.reason == "empty_frame"
    assert ocr.frames == []
    gate = FrameGate()
    assert gate.evaluate(make_frame(width_pt=150.0, height_pt=400.0)).reason == "minimized_or_too_small"
    assert gate.evaluate(make_frame(width_pt=400.0, height_pt=150.0)).reason == "minimized_or_too_small"


def test_unchanged_frame_skips_ocr() -> None:
    frame = make_frame(pixel_hash="frame-A")
    capture = FakeCaptureAdapter([CaptureResult(frame)])
    ocr = FakeOCREngine([OCRResult((otext("hello", x=0.05, y=0.1),))])
    pipeline = VisionFallbackPipeline(capture=capture, ocr=ocr, session="sess", clock=lambda: 1000.0)

    first = pipeline.poll()
    second = pipeline.poll()
    third = pipeline.poll()

    assert first.status == "updated" and first.ocr_invoked is True
    assert second.status == "unchanged" and second.ocr_invoked is False
    assert third.status == "unchanged"
    assert len(ocr.frames) == 1
    assert capture.calls == 3


def test_changed_frame_triggers_viewport_crop_and_ocr() -> None:
    frame_a = frame_with_pixels(shade=200)
    frame_b = frame_with_pixels(shade=201)
    capture = FakeCaptureAdapter([CaptureResult(frame_a), CaptureResult(frame_b)])
    ocr = FakeOCREngine([OCRResult((otext("line", x=0.05, y=0.1),))])
    pipeline = VisionFallbackPipeline(capture=capture, ocr=ocr, session="sess", clock=lambda: 2000.0)

    first = pipeline.poll()
    second = pipeline.poll()

    rect = viewport_rect(frame_a)
    assert first.status == "updated" and first.cropped is True
    assert rect.width < frame_a.width_px and rect.height < frame_a.height_px
    assert len(ocr.frames) == 2
    assert ocr.frames[0].width_px == rect.width
    assert ocr.frames[0].height_px == rect.height
    assert ocr.frames[0].pixels is not None
    assert len(ocr.frames[0].pixels) == rect.width * rect.height * 4
    assert ocr.frames[0].pixel_hash == hashlib.sha256(ocr.frames[0].pixels).hexdigest()
    assert second.status == "updated"

    cropped = crop_viewport(frame_a)
    assert cropped.width_px == rect.width and cropped.height_px == rect.height
    black = crop_viewport(frame_with_pixels(shade=0))
    assert black.black_ratio == pytest.approx(1.0)


def test_color_and_geometry_classify_left_right_bubbles() -> None:
    assert classify_side(otext("green", x=0.05, background=GREEN)) == "right"
    assert classify_side(otext("grey", x=0.80, background=GREY)) == "left"
    assert classify_side(otext("right geometry", x=0.80)) == "right"
    assert classify_side(otext("left geometry", x=0.10)) == "left"
    assert classify_side(otext("hint wins", x=0.80, background=GREEN, side="left")) == "left"
    assert classify_side(otext("barely green", x=0.80, background=(200, 210, 190))) == "left"


def test_multiline_and_same_row_bubbles_are_aggregated() -> None:
    boxes = [
        otext("first line", confidence=0.9, x=0.05, y=0.10, width=0.25, height=0.04),
        otext("second line", confidence=0.8, x=0.05, y=0.15, width=0.25, height=0.04),
        otext("hello", x=0.05, y=0.30, width=0.10, height=0.04),
        otext("world", x=0.17, y=0.30, width=0.10, height=0.04),
        otext("right side", x=0.70, y=0.10, width=0.20, height=0.04, background=GREEN),
    ]

    bubbles = aggregate_bubbles(boxes)

    left = [bubble for bubble in bubbles if bubble.side == "left"]
    right = [bubble for bubble in bubbles if bubble.side == "right"]
    assert len(left) == 2 and len(right) == 1
    multiline = next(bubble for bubble in left if bubble.lines == ("first line", "second line"))
    assert multiline.text == "first line\nsecond line"
    assert multiline.confidence == pytest.approx(0.8)
    assert multiline.low_confidence is False
    assert len(multiline.boxes) == 2
    same_row = next(bubble for bubble in left if bubble.text == "hello world")
    assert same_row.lines == ("hello world",)
    assert right[0].text == "right side"
    assert bubbles == tuple(sorted(bubbles, key=lambda bubble: (bubble.bbox.y, bubble.bbox.x)))

    low = aggregate_bubbles([otext("quiet", x=0.05, confidence=0.4, y=0.1)], low_confidence_threshold=0.75)
    assert low[0].low_confidence is True


def test_common_suffix_diff_emits_only_appended_bubbles() -> None:
    one = make_bubble("left", "one", y=0.1)
    two = make_bubble("left", "two", y=0.2)
    three = make_bubble("right", "three", y=0.3)
    four = make_bubble("left", "four", y=0.4)
    five = make_bubble("left", "five", y=0.5)
    previous = bubble_keys([one, two, three, four])

    scrolled = diff_bubbles(previous, [two, three, four, five])
    assert scrolled.resynced is False
    assert scrolled.matched_prefix == 3
    assert tuple(bubble.key for bubble in scrolled.new) == (five.key,)

    appended = diff_bubbles(bubble_keys([one]), [one, three])
    assert appended.matched_prefix == 1 and appended.resynced is False
    assert tuple(bubble.key for bubble in appended.new) == (three.key,)

    repeated = diff_bubbles(bubble_keys([one]), [one, one])
    assert repeated.matched_prefix == 1
    assert len(repeated.new) == 1

    disjoint = diff_bubbles(bubble_keys([one]), [three])
    assert disjoint.resynced is True
    assert tuple(bubble.key for bubble in disjoint.new) == (three.key,)

    empty = diff_bubbles(previous, [])
    assert empty.new == () and empty.resynced is False


def test_reconcile_matches_db_by_sender_hash_and_window() -> None:
    db = [
        DBMessage("db1", "peer", "Hello there", 1000.0),
        DBMessage("db2", "self", "On my way", 1100.0),
        DBMessage("db3", "peer", "Old message", 600.0),
    ]
    events = [
        BubbleEvent(make_bubble("left", "hello there"), 1010.0),
        BubbleEvent(make_bubble("right", "on my way"), 1120.0),
        BubbleEvent(make_bubble("left", "old message"), 1000.0),
        BubbleEvent(make_bubble("right", "hello there"), 1010.0),
        BubbleEvent(make_bubble("left", "brand new"), 1200.0),
    ]

    result = reconcile(events, db, ReconcileState(session="sess"))

    by_id = {message.message_id: message for message in result.merged if message.source == "db"}
    assert set(by_id) == {"db1", "db2", "db3"}
    assert by_id["db1"].ocr_confirmed is True and by_id["db1"].confidence == pytest.approx(0.95)
    assert by_id["db2"].ocr_confirmed is True
    assert by_id["db3"].ocr_confirmed is False
    assert by_id["db1"].bbox is not None
    assert [message.timestamp for message in result.merged] == sorted(
        message.timestamp for message in result.merged
    )

    assert [message.text for message in result.new_fallback] == ["old message", "hello there", "brand new"]
    assert [message.sender for message in result.new_fallback] == ["peer", "self", "peer"]
    assert result.suppressed_low_confidence == 0
    statuses = [annotation.status for annotation in result.ocr_annotations]
    assert statuses == ["db_confirmed", "db_confirmed", "new_fallback", "new_fallback", "new_fallback"]
    assert len({message.key for message in result.new_fallback}) == 3


def test_low_confidence_only_reports_changes() -> None:
    db = [DBMessage("d1", "peer", "db msg", 1000.0)]
    state = ReconcileState(session="sess")

    matched = reconcile(
        [BubbleEvent(make_bubble("left", "db msg", confidence=0.5), 1000.0)], db, state
    )
    assert matched.new_fallback == ()
    assert matched.suppressed_low_confidence == 1
    assert matched.ocr_annotations[0].status == "db_confirmed"
    assert matched.merged[0].ocr_confirmed is True
    assert matched.merged[0].low_confidence is True
    assert matched.state.seen == ()

    low_event = BubbleEvent(make_bubble("left", "new low", confidence=0.5), 1100.0)
    fresh = reconcile([low_event], db, matched.state)
    assert len(fresh.new_fallback) == 1
    assert fresh.new_fallback[0].low_confidence is True
    assert fresh.new_fallback[0].confidence == pytest.approx(0.5)
    assert fresh.ocr_annotations[0].status == "new_fallback"
    assert fresh.suppressed_low_confidence == 0
    assert len(fresh.state.seen) == 1

    repeat = reconcile([low_event], db, fresh.state)
    assert repeat.new_fallback == ()
    assert repeat.suppressed_low_confidence == 1
    assert repeat.ocr_annotations[0].status == "seen_repeat"
    assert len(repeat.state.seen) == 1

    high = reconcile(
        [BubbleEvent(make_bubble("left", "db msg", confidence=0.95), 1000.0)], db, state
    )
    assert high.new_fallback == () and high.suppressed_low_confidence == 0

    stricter = reconcile(
        [BubbleEvent(make_bubble("left", "db msg", confidence=0.85), 1000.0)],
        db,
        state,
        low_confidence_threshold=0.9,
    )
    assert stricter.suppressed_low_confidence == 1


def test_reconcile_dedups_duplicate_db_and_repeated_events() -> None:
    db = [
        DBMessage("d1", "peer", "dup", 100.0),
        DBMessage("d1", "peer", "dup", 100.0),
    ]
    merged = reconcile((), db, ReconcileState())
    assert len(merged.merged) == 1

    event = BubbleEvent(make_bubble("left", "again"), 500.0)
    first = reconcile([event, event], [], ReconcileState(session="sess"))
    assert len(first.new_fallback) == 2
    assert first.new_fallback[0].key != first.new_fallback[1].key
    assert len(first.state.seen) == 2

    second = reconcile([event, event], [], first.state)
    assert second.new_fallback == ()
    assert [annotation.status for annotation in second.ocr_annotations] == [
        "seen_repeat",
        "seen_repeat",
    ]
    assert len(second.state.seen) == 2


def test_db_priority_replaces_fallback_after_db_catches_up() -> None:
    state = ReconcileState(session="sess")
    event = BubbleEvent(make_bubble("left", "catch up"), 1000.0)
    fallback = reconcile([event], [], state)
    assert len(fallback.new_fallback) == 1
    assert len(fallback.state.seen) == 1

    db = [DBMessage("d9", "peer", "catch up", 1005.0)]
    caught_up = reconcile([BubbleEvent(make_bubble("left", "catch up"), 1005.0)], db, fallback.state)
    assert caught_up.new_fallback == ()
    assert caught_up.state.seen == ()
    assert len(caught_up.merged) == 1
    winner = caught_up.merged[0]
    assert winner.source == "db" and winner.message_id == "d9" and winner.ocr_confirmed is True
    assert caught_up.ocr_annotations[0].status == "db_confirmed"

    again = reconcile([BubbleEvent(make_bubble("left", "catch up"), 1005.0)], db, caught_up.state)
    assert again.new_fallback == ()
    assert again.merged[0].message_id == "d9"


def test_state_persistence_restores_dedup_and_frame_baseline_without_text(tmp_path: Path) -> None:
    state_path = tmp_path / "vision" / "state.json"
    frame_a = make_frame(pixel_hash="frame-A")
    box = otext("secret text", x=0.05, y=0.1, width=0.25, height=0.04)
    capture1 = FakeCaptureAdapter([CaptureResult(frame_a)])
    ocr1 = FakeOCREngine([OCRResult((box,))])
    pipeline1 = VisionFallbackPipeline(
        capture=capture1,
        ocr=ocr1,
        session="sess",
        state_path=state_path,
        clock=lambda: 1000.0,
    )

    first = pipeline1.poll()
    assert first.status == "updated"
    assert first.reconcile is not None
    assert [message.text for message in first.reconcile.new_fallback] == ["secret text"]
    assert state_path.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600

    raw = state_path.read_text(encoding="utf-8")
    assert "secret text" not in raw
    assert text_hash("secret text") in raw
    assert "frame-A" in raw

    loaded = ReconcileState.load(state_path)
    assert loaded.session == "sess"
    assert loaded.last_frame_hash == "frame-A"
    assert len(loaded.seen) == 1
    assert loaded.last_bubble_keys == (make_bubble("left", "secret text").key,)

    dedup = reconcile([BubbleEvent(make_bubble("left", "secret text"), 1000.0)], [], loaded)
    assert dedup.new_fallback == ()
    assert dedup.ocr_annotations[0].status == "seen_repeat"

    capture2 = FakeCaptureAdapter([CaptureResult(make_frame(pixel_hash="frame-A"))])
    ocr2 = FakeOCREngine([OCRResult((box,))])
    pipeline2 = VisionFallbackPipeline(
        capture=capture2,
        ocr=ocr2,
        session="sess",
        state_path=state_path,
        clock=lambda: 1005.0,
    )
    assert pipeline2.change_detector.last_fingerprint == "frame-A"
    unchanged = pipeline2.poll()
    assert unchanged.status == "unchanged"
    assert ocr2.frames == []

    capture2.push(CaptureResult(make_frame(pixel_hash="frame-B")))
    changed = pipeline2.poll()
    assert changed.status == "updated"
    assert len(ocr2.frames) == 1
    assert changed.new_bubbles == ()
    assert changed.reconcile is not None
    assert changed.reconcile.new_fallback == ()

    capture3 = FakeCaptureAdapter([CaptureResult(make_frame(pixel_hash="frame-A"))])
    ocr3 = FakeOCREngine([OCRResult((box,))])
    pipeline3 = VisionFallbackPipeline(
        capture=capture3,
        ocr=ocr3,
        session="other",
        state_path=state_path,
        clock=lambda: 1010.0,
    )
    assert pipeline3.state.session == "other"
    assert pipeline3.state.seen == ()
    assert pipeline3.state.last_bubble_keys == ()
    assert pipeline3.change_detector.last_fingerprint is None


def test_state_load_tolerates_corrupt_and_unknown_schema(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("not-json", encoding="utf-8")
    assert ReconcileState.load(corrupt) == ReconcileState()

    unsupported = tmp_path / "unsupported.json"
    unsupported.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
    assert ReconcileState.load(unsupported) == ReconcileState()

    missing = tmp_path / "missing.json"
    assert ReconcileState.load(missing) == ReconcileState()


def test_single_instance_lock_blocks_concurrent_capture(tmp_path: Path) -> None:
    lock_path = tmp_path / "capture.lock"
    holder = CaptureLock(lock_path)
    assert holder.acquire() is True
    try:
        with pytest.raises(CaptureBusyError):
            with CaptureLock(lock_path):
                pass
        capture = FakeCaptureAdapter([CaptureResult(make_frame(pixel_hash="frame-A"))])
        ocr = FakeOCREngine([OCRResult((otext("hello", x=0.05, y=0.1),))])
        pipeline = VisionFallbackPipeline(
            capture=capture,
            ocr=ocr,
            session="sess",
            lock_path=lock_path,
            clock=lambda: 1000.0,
        )
        busy = pipeline.poll()
        assert busy.status == "busy" and busy.reason == "capture_busy"
        assert capture.calls == 0
        assert ocr.frames == []
    finally:
        holder.release()

    second = CaptureLock(lock_path)
    assert second.acquire() is True
    third = CaptureLock(lock_path)
    assert third.acquire() is False
    second.release()
    assert third.acquire() is True
    third.release()

    after = pipeline.poll()
    assert after.status == "updated"
    assert capture.calls == 1
    assert len(ocr.frames) == 1


def test_ocr_failure_does_not_advance_frame_baseline() -> None:
    frame_a = make_frame(pixel_hash="frame-A")
    frame_b = make_frame(pixel_hash="frame-B")
    capture = FakeCaptureAdapter([CaptureResult(frame_a)])
    ocr = FakeOCREngine([OCRResult((otext("hello", x=0.05, y=0.1),))])
    ocr.error = "permission_denied"
    pipeline = VisionFallbackPipeline(capture=capture, ocr=ocr, session="sess", clock=lambda: 1000.0)

    failed = pipeline.poll()
    assert failed.status == "unavailable" and failed.reason == "permission_denied"
    assert pipeline.change_detector.last_fingerprint is None
    assert len(ocr.frames) == 1

    ocr.error = None
    updated = pipeline.poll()
    assert updated.status == "updated"
    assert len(ocr.frames) == 2
    assert len(updated.new_bubbles) == 1

    capture.push(CaptureResult(frame_b))
    ocr.error = "unavailable"
    failed_again = pipeline.poll()
    assert failed_again.status == "unavailable"
    assert pipeline.change_detector.last_fingerprint == "frame-A"
    ocr.error = None
    retried = pipeline.poll()
    assert retried.status == "updated"
    assert len(ocr.frames) == 4


def test_helper_json_parsers_and_subprocess_error_paths(tmp_path: Path) -> None:
    parsed = parse_capture_json(
        {
            "status": "ok",
            "frame": {
                "width_px": 1200,
                "height_px": 1000,
                "scale": 2.0,
                "pixel_hash": "abc",
                "black_ratio": 0.15,
            },
        }
    )
    assert parsed.status == "ok" and parsed.frame is not None
    assert parsed.frame.width_pt == pytest.approx(600.0)
    assert parsed.frame.pixel_hash == "abc"
    assert parsed.frame.black_ratio == pytest.approx(0.15)

    denied = parse_capture_json({"status": "permission_denied"})
    assert denied.frame is None and denied.status == "permission_denied"
    assert parse_capture_json({"status": "ok", "frame": {"width_px": 0, "height_px": 10}}).status == "empty_frame"
    assert parse_capture_json({"status": "ok", "frame": "broken"}).status == "unavailable"

    payload = {
        "frame_hash": "fh",
        "backend": "vision",
        "boxes": [
            {
                "text": "hello",
                "confidence": 0.91,
                "x": 0.1,
                "y": 0.2,
                "width": 0.2,
                "height": 0.05,
                "side": "left",
                "background_rgb": [240, 240, 240],
            },
            {
                "text": "yo",
                "confidence": 1.7,
                "x": 0.7,
                "y": 0.2,
                "width": 0.2,
                "height": 0.05,
                "background_rgb": [120, 220, 100],
            },
            {"text": "bad"},
            "not-a-dict",
        ],
    }
    result = parse_ocr_json(payload)
    assert result.frame_hash == "fh" and result.backend == "vision"
    assert len(result.boxes) == 2
    assert result.boxes[1].confidence == pytest.approx(1.0)
    assert classify_side(result.boxes[0]) == "left"
    assert classify_side(result.boxes[1]) == "right"
    assert len(aggregate_bubbles(result.boxes)) == 2

    missing = tmp_path / "missing-helper"
    adapter = SubprocessCaptureAdapter(missing, window_id=1, timeout=2.0)
    capture_result = adapter.capture()
    assert capture_result.status in {"unavailable", "helper_failed"} and capture_result.frame is None

    no_selector = SubprocessCaptureAdapter(missing, timeout=2.0)
    with pytest.raises(ValueError):
        no_selector.capture()

    engine = SubprocessOCREngine(missing, window_id=1, timeout=2.0)
    with pytest.raises(VisionBackendError):
        engine.recognize(make_frame(pixel_hash="frame-A"))

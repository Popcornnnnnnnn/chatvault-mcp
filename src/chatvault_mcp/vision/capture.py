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

"""Screen-capture frame model, usability gate, viewport crop, and single-instance lock.

Frames stay in memory only. Adapters exchange metadata (sizes, hashes, ratios) with
the Swift helper; raw pixel buffers are never written to disk or logs.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Protocol

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]

DEFAULT_SCALE = 2.0
MIN_WINDOW_WIDTH_PT = 200.0
MIN_WINDOW_HEIGHT_PT = 240.0
BLACK_RATIO_LIMIT = 0.98
BLACK_LUMA_LIMIT = 24
_MAX_BLACK_SAMPLES = 65_536


@dataclass(frozen=True)
class Viewport:
    """Normalized crop rectangle inside the window frame, origin top-left."""

    left: float
    right: float
    top: float
    bottom: float

    def __post_init__(self) -> None:
        if not (0.0 <= self.left < self.right <= 1.0):
            raise ValueError("viewport left/right must satisfy 0 <= left < right <= 1")
        if not (0.0 <= self.top < self.bottom <= 1.0):
            raise ValueError("viewport top/bottom must satisfy 0 <= top < bottom <= 1")


# Experiment-derived message-pane crop. Excludes title bar, session list, avatars
# and the composer. Coordinates are fractions of the window frame, origin top-left.
CHAT_VIEWPORT = Viewport(left=0.34, right=0.932, top=0.08, bottom=0.77)


@dataclass(frozen=True)
class PixelRect:
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class Frame:
    """One in-memory capture frame. Raw pixels are optional and never persisted."""

    width_px: int
    height_px: int
    scale: float = DEFAULT_SCALE
    pixel_hash: str = ""
    black_ratio: float = 0.0
    pixels: bytes | None = None

    @property
    def width_pt(self) -> float:
        return self.width_px / self.scale if self.scale > 0 else 0.0

    @property
    def height_pt(self) -> float:
        return self.height_px / self.scale if self.scale > 0 else 0.0


@dataclass(frozen=True)
class FrameDecision:
    usable: bool
    reason: str | None = None


@dataclass(frozen=True)
class FrameGate:
    """Rejects minimized thumbnails, tiny windows, empty frames, and black screens."""

    min_width_pt: float = MIN_WINDOW_WIDTH_PT
    min_height_pt: float = MIN_WINDOW_HEIGHT_PT
    black_ratio_limit: float = BLACK_RATIO_LIMIT

    def evaluate(self, frame: Frame) -> FrameDecision:
        if frame.width_px <= 0 or frame.height_px <= 0 or frame.scale <= 0:
            return FrameDecision(False, "empty_frame")
        if frame.width_pt < self.min_width_pt or frame.height_pt < self.min_height_pt:
            return FrameDecision(False, "minimized_or_too_small")
        if frame.black_ratio >= self.black_ratio_limit:
            return FrameDecision(False, "black_screen")
        return FrameDecision(True)


def viewport_rect(frame: Frame, viewport: Viewport = CHAT_VIEWPORT) -> PixelRect:
    if frame.width_px <= 0 or frame.height_px <= 0:
        raise ValueError("frame has no pixels")
    x0 = int(round(viewport.left * frame.width_px))
    x1 = int(round(viewport.right * frame.width_px))
    y0 = int(round(viewport.top * frame.height_px))
    y1 = int(round(viewport.bottom * frame.height_px))
    x0 = max(0, min(frame.width_px - 1, x0))
    y0 = max(0, min(frame.height_px - 1, y0))
    x1 = max(x0 + 1, min(frame.width_px, x1))
    y1 = max(y0 + 1, min(frame.height_px, y1))
    return PixelRect(x0, y0, x1 - x0, y1 - y0)


def _sample_black_ratio(pixels: bytes) -> float:
    """Fraction of sampled RGBA pixels whose luma is below BLACK_LUMA_LIMIT."""
    total = len(pixels) // 4
    if total <= 0:
        return 0.0
    step = max(1, total // _MAX_BLACK_SAMPLES)
    dark = 0
    sampled = 0
    for idx in range(0, total, step):
        base = idx * 4
        r, g, b = pixels[base], pixels[base + 1], pixels[base + 2]
        luma = (299 * r + 587 * g + 114 * b) // 1000
        if luma < BLACK_LUMA_LIMIT:
            dark += 1
        sampled += 1
    return dark / sampled if sampled else 0.0


def crop_viewport(frame: Frame, viewport: Viewport = CHAT_VIEWPORT) -> Frame:
    """Crop a frame to the message-pane viewport, keeping pixel data in memory only."""
    rect = viewport_rect(frame, viewport)
    pixels = None
    black_ratio = frame.black_ratio
    pixel_hash = ""
    if frame.pixels is not None:
        expected = frame.width_px * frame.height_px * 4
        if len(frame.pixels) != expected:
            raise ValueError("pixel buffer does not match frame dimensions")
        stride = frame.width_px * 4
        chunks = []
        for row in range(rect.y, rect.y + rect.height):
            start = row * stride + rect.x * 4
            chunks.append(frame.pixels[start : start + rect.width * 4])
        pixels = b"".join(chunks)
        black_ratio = _sample_black_ratio(pixels)
        pixel_hash = hashlib.sha256(pixels).hexdigest()
    return Frame(
        width_px=rect.width,
        height_px=rect.height,
        scale=frame.scale,
        pixel_hash=pixel_hash,
        black_ratio=black_ratio,
        pixels=pixels,
    )


class FrameChangeDetector:
    """Skips OCR for consecutive frames whose content fingerprint did not change."""

    def __init__(self) -> None:
        self._last: str | None = None

    @staticmethod
    def fingerprint(frame: Frame) -> str:
        if frame.pixel_hash:
            return frame.pixel_hash
        if frame.pixels is not None:
            return hashlib.sha256(frame.pixels).hexdigest()
        return f"{frame.width_px}x{frame.height_px}:{frame.black_ratio:.4f}"

    @property
    def last_fingerprint(self) -> str | None:
        return self._last

    def restore(self, fingerprint: str | None) -> None:
        self._last = fingerprint

    def is_changed(self, frame: Frame) -> bool:
        return self.fingerprint(frame) != self._last

    def changed(self, frame: Frame) -> bool:
        fingerprint = self.fingerprint(frame)
        if fingerprint == self._last:
            return False
        self._last = fingerprint
        return True


class CaptureBusyError(RuntimeError):
    pass


_THREAD_GUARD = threading.Lock()
_HELD_LOCKS: set[Path] = set()


class CaptureLock:
    """Single-instance, non-blocking guard around ScreenCaptureKit capture."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._fd: int | None = None
        self._key: Path | None = None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = self.path.resolve()
        with _THREAD_GUARD:
            if key in _HELD_LOCKS:
                return False
            _HELD_LOCKS.add(key)
        fd: int | None = None
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt is not None:  # pragma: no cover
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError:
            if fd is not None:
                os.close(fd)
            with _THREAD_GUARD:
                _HELD_LOCKS.discard(key)
            return False
        self._fd = fd
        self._key = key
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd, key = self._fd, self._key
        self._fd = None
        self._key = None
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:  # pragma: no cover
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            os.close(fd)
            if key is not None:
                with _THREAD_GUARD:
                    _HELD_LOCKS.discard(key)

    def __enter__(self) -> "CaptureLock":
        if not self.acquire():
            raise CaptureBusyError(f"capture lock busy: {self.path.name}")
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


@dataclass(frozen=True)
class CaptureResult:
    frame: Frame | None
    status: str = "ok"
    detail: str | None = None


class CaptureAdapter(Protocol):
    def capture(self) -> CaptureResult: ...


_ALLOWED_CAPTURE_STATUS = {
    "ok",
    "permission_denied",
    "window_not_found",
    "unavailable",
    "empty_frame",
    "helper_failed",
}


def parse_capture_json(payload: dict) -> CaptureResult:
    """Parse metadata-only JSON emitted by the Swift helper's `--capture-frame` mode."""
    status = str(payload.get("status", "ok"))
    if status != "ok":
        normalized = status if status in _ALLOWED_CAPTURE_STATUS else "unavailable"
        return CaptureResult(frame=None, status=normalized, detail=None)
    raw = payload.get("frame")
    if not isinstance(raw, dict):
        return CaptureResult(frame=None, status="unavailable", detail="invalid_payload")
    try:
        width_px = int(raw["width_px"])
        height_px = int(raw["height_px"])
        scale = float(raw.get("scale", DEFAULT_SCALE))
        black_ratio = float(raw.get("black_ratio", 0.0))
        pixel_hash = str(raw.get("pixel_hash", ""))
    except (KeyError, TypeError, ValueError):
        return CaptureResult(frame=None, status="unavailable", detail="invalid_payload")
    if width_px <= 0 or height_px <= 0:
        return CaptureResult(frame=None, status="empty_frame", detail=None)
    frame = Frame(
        width_px=width_px,
        height_px=height_px,
        scale=scale if scale > 0 else DEFAULT_SCALE,
        pixel_hash=pixel_hash,
        black_ratio=max(0.0, min(1.0, black_ratio)),
    )
    return CaptureResult(frame=frame, status="ok")


def run_helper(command: list[str], timeout: float) -> dict:
    """Run the Swift helper and parse a JSON object; never forwards stdout/stderr."""
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "unavailable", "error": type(exc).__name__}
    if proc.returncode != 0:
        return {"status": "unavailable", "error": f"exit_{proc.returncode}"}
    try:
        payload = json.loads(proc.stdout)
    except (TypeError, ValueError):
        return {"status": "unavailable", "error": "invalid_json"}
    return payload if isinstance(payload, dict) else {"status": "unavailable", "error": "invalid_payload"}


class SubprocessCaptureAdapter:
    """Metadata-only capture through the Swift helper. No image bytes cross the pipe."""

    def __init__(
        self,
        binary: Path | str,
        *,
        window_id: int | None = None,
        bundle_id: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.binary = str(binary)
        self.window_id = window_id
        self.bundle_id = bundle_id
        self.timeout = timeout

    def _selector(self) -> list[str]:
        if self.window_id is not None:
            return ["--window-id", str(self.window_id)]
        if self.bundle_id:
            return ["--bundle-id", self.bundle_id]
        raise ValueError("window_id or bundle_id is required")

    def capture(self) -> CaptureResult:
        command = [self.binary, "--capture-frame", "--json", *self._selector()]
        return parse_capture_json(run_helper(command, self.timeout))

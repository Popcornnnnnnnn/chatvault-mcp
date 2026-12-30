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

"""Local-only bridge to the single-frame ScreenCaptureKit + Vision helper."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import platform
import select
import subprocess
import sys
import tempfile
import time
from typing import Iterator

import click

from .capture import CaptureBusyError, CaptureLock, run_helper
from .ocr import VisionBackendError, parse_ocr_json
from .pipeline import reconcile_frame
from .reconcile import ReconcileState


_HINTS = {
    "invalid_perceived": "Check the perceived JSONL file (or saved poll JSONL with --poll-session), including session, sender, text, observed_at and confidence.",
    "invalid_existing": "Check the existing JSONL file, including session, sender, text, timestamp and message_id.",
    "unsupported_platform": "Use macOS 14 or newer.",
    "compiler_unavailable": "Install Xcode Command Line Tools with xcode-select --install.",
    "build_failed": "Check the selected Xcode toolchain and macOS 14+ SDK.",
    "helper_missing": "Reinstall ChatVault with the bundled Swift source.",
    "helper_failed": "The local capture helper failed. Run vision --check.",
    "timeout": "The capture helper timed out. Check WeChat and retry.",
    "permission_denied": "Allow the launching app under System Settings > Privacy & Security > "
    "Screen & System Audio Recording, then restart it and retry.",
    "window_not_found": "Open a visible WeChat chat window and run vision --list-windows.",
    "minimized_or_too_small": "Restore or enlarge the selected window.",
    "black_screen": "Check that the selected chat pane is visible and capturable.",
    "capture_busy": "Stop the other vision command first.",
    "cache_unavailable": "Check write access to the local ChatVault cache.",
}


def _emit(status: str, **fields: object) -> None:
    click.echo(json.dumps({"schema_version": 1, "status": status, **fields}, ensure_ascii=False, allow_nan=False))


def _error(reason: str) -> int:
    if reason not in _HINTS:
        reason = "helper_failed"
    _emit("error", reason=reason, hint=_HINTS[reason])
    return 1


def _helper(cache: Path) -> Path:
    source = Path(__file__).with_name("sck_ocr_probe.swift")
    if not source.is_file():
        # Editable source checkout. Wheels ship the probe beside this module.
        root = Path(__file__).resolve().parents[3]
        source = root / "tools" / source.name
        if Path(__file__).resolve().parents[2] != root / "src" or not source.is_file():
            raise VisionBackendError("helper_missing")
    version = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
    binary = cache / f"sck-ocr-{platform.machine()}-{version}"
    if (
        binary.is_file()
        and not binary.is_symlink()
        and binary.stat().st_uid == os.getuid()
        and os.access(binary, os.X_OK)
    ):
        return binary
    try:
        if subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=5).returncode:
            raise VisionBackendError("compiler_unavailable")
        with tempfile.TemporaryDirectory(dir=cache) as work:
            built = Path(work) / "probe"
            proc = subprocess.run(
                ["/usr/bin/swiftc", "-parse-as-library", "-O", str(source), "-o", str(built)],
                env={**os.environ, "MACOSX_DEPLOYMENT_TARGET": "14.0"},
                capture_output=True,
                timeout=120,
            )
            if proc.returncode:
                raise VisionBackendError("build_failed")
            built.chmod(0o700)
            built.replace(binary)
    except FileNotFoundError as exc:
        raise VisionBackendError("compiler_unavailable") from exc
    except subprocess.TimeoutExpired as exc:
        raise VisionBackendError("build_failed") from exc
    return binary


def _stream(command: list[str], timeout: int) -> Iterator[dict]:
    """Read bounded NDJSON. Never relay diagnostics, raw helper payloads or frame hashes."""
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout is not None
        pending = bytearray()
        try:
            while True:
                if not select.select([proc.stdout], [], [], timeout)[0]:
                    raise VisionBackendError("timeout")
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    if pending or proc.wait(timeout=5):
                        raise VisionBackendError("helper_failed")
                    return
                pending.extend(chunk)
                if len(pending) > 4 * 1024 * 1024:
                    raise VisionBackendError("helper_failed")
                while b"\n" in pending:
                    line, _, pending = pending.partition(b"\n")
                    payload = json.loads(line)
                    if not isinstance(payload, dict):
                        raise VisionBackendError("helper_failed")
                    yield payload
        finally:
            if proc.poll() is None:
                proc.kill()


def _diagnose(helper: Path, mode: str) -> int:
    flag = "--check-permission" if mode == "check" else "--list-windows"
    payload = run_helper([str(helper), flag], timeout=15)
    if mode == "check":
        if payload.get("screen_recording") is True:
            _emit("ready", screen_recording=True)
            return 0
        if payload.get("screen_recording") is False:
            _emit("error", screen_recording=False, reason="permission_denied", hint=_HINTS["permission_denied"])
            return 1
        return _error("helper_failed")
    if payload.get("status") != "ok":
        return _error(str(payload.get("status")))
    windows = [
        {
            "window_id": int(item["window_id"]),
            "width_pt": float(item["width_pt"]),
            "height_pt": float(item["height_pt"]),
        }
        for item in payload["windows"]
    ]
    _emit("ok", windows=windows)
    return 0


def _consume(command: list[str], interval: int, polls: int, show_text: bool) -> int:
    state = ReconcileState()
    count = 0
    with closing(_stream(command, interval + 30)) as stream:
        for count, payload in enumerate(stream, start=1):
            status = payload.get("status")
            now = time.time()
            if status == "unchanged":
                _emit(status, poll=count, observed_at=now, resynced=False, messages=[])
                continue
            if status != "ok":
                return _error(str(status))
            if not isinstance(payload.get("boxes"), list):
                return _error("helper_failed")
            ocr = parse_ocr_json(payload)
            if len(ocr.boxes) != len(payload["boxes"]):
                return _error("helper_failed")
            result = reconcile_frame(ocr, state, now)
            messages = []
            if result.reconcile is not None:
                state = result.reconcile.state
                for message in result.reconcile.new_fallback:
                    entry = {
                        "sender": message.sender,
                        "confidence": message.confidence,
                        "low_confidence": message.low_confidence,
                    }
                    if show_text:
                        entry["text"] = message.text
                    messages.append(entry)
            _emit(result.status, poll=count, observed_at=now, resynced=result.resynced, messages=messages)
    return 0 if count == polls and polls > 0 else _error("helper_failed")


def run_preview(perceived: Path, existing: Path, poll_session: str | None = None) -> int:
    from .preview import preview

    result = preview(perceived, existing, poll_session=poll_session)
    if result["status"] == "error":
        return _error(result["reason"])
    _emit(**result)
    return 0


def run_vision(
    mode: str,
    interval: int,
    max_polls: int | None,
    window_id: int | None,
    viewport: tuple[float, ...] | None,
    show_text: bool,
) -> int:
    if sys.platform != "darwin" or int(platform.mac_ver()[0].split(".")[0] or 0) < 14:
        return _error("unsupported_platform")
    cache = Path.home() / "Library" / "Caches" / "chatvault-mcp" / "vision"
    polls = (max_polls or 0) if mode == "watch" else 1
    try:
        with CaptureLock(cache / "capture"):
            helper = _helper(cache)
            if mode in ("check", "list"):
                return _diagnose(helper, mode)
            command = [str(helper), "--ocr"]
            if mode == "watch":
                command.extend(["--watch", "--interval-ms", str(interval * 1000), "--max-polls", str(polls)])
            if window_id:
                command.extend(["--window-id", str(window_id)])
            if viewport:
                command.extend(["--viewport", ",".join(map(str, viewport))])
            if show_text:
                command.append("--show-text")
            return _consume(command, interval, polls, show_text)
    except CaptureBusyError:
        return _error("capture_busy")
    except VisionBackendError as exc:
        return _error(str(exc))
    except (KeyError, ValueError, TypeError, OverflowError, subprocess.SubprocessError):
        return _error("helper_failed")
    except OSError:
        return _error("cache_unavailable")
    except KeyboardInterrupt:
        return 130

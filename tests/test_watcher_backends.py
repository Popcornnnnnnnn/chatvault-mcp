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

"""Platform backend selection and native Windows change notifications."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
import sys
import threading
import time

import pytest

import chatvault_mcp.watcher.factory as factory
from chatvault_mcp.watcher.base import PollingWatcher
from chatvault_mcp.watcher.factory import backend_name_for_platform, create_watcher
from chatvault_mcp.watcher.inotify_backend import HAS_INOTIFY, InotifyWatcher
from chatvault_mcp.watcher.kqueue_backend import HAS_KQUEUE, KqueueWatcher
from tests.conftest import assert_windows_watcher_idle


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("darwin", "kqueue"),
        ("freebsd14", "kqueue"),
        ("openbsd7", "kqueue"),
        ("netbsd9", "kqueue"),
        ("dragonfly6", "kqueue"),
        ("linux", "inotify"),
        ("linux2", "inotify"),
        ("win32", "windows"),
        ("cygwin", "polling"),
        ("sunos5", "polling"),
    ],
)
def test_backend_name_for_platform(platform: str, expected: str) -> None:
    assert backend_name_for_platform(platform) == expected


def test_create_watcher_selects_native_backend_for_this_platform(tmp_path: Path) -> None:
    watcher = create_watcher(tmp_path, auto_rescan=True)
    try:
        if sys.platform.startswith("linux") and HAS_INOTIFY:
            assert isinstance(watcher, InotifyWatcher)
            assert watcher.is_event_driven is True
        elif sys.platform.startswith(("darwin", "freebsd", "openbsd", "netbsd", "dragonfly")) and HAS_KQUEUE:
            assert isinstance(watcher, KqueueWatcher)
            assert watcher.is_event_driven is True
        elif sys.platform == "win32":
            from chatvault_mcp.watcher.windows_backend import WindowsWatcher

            assert isinstance(watcher, WindowsWatcher)
            assert watcher.is_event_driven is True
        else:
            assert isinstance(watcher, PollingWatcher)
            assert watcher.is_event_driven is False
    finally:
        watcher.close()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows change notifications")
def test_windows_watcher_rearms_after_nested_wal_write(tmp_path: Path) -> None:
    wal = tmp_path / "message" / "message_0.db-wal"
    wal.parent.mkdir()
    wal.write_bytes(b"initial")
    with create_watcher(tmp_path, auto_rescan=True) as watcher:
        assert_windows_watcher_idle(watcher)
        for chunk in (b"first", b"second"):
            with wal.open("ab") as stream:
                stream.write(chunk)
            assert watcher.wait(timeout=2) is True
            assert_windows_watcher_idle(watcher)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows change notifications")
def test_windows_close_interrupts_pending_wait(tmp_path: Path) -> None:
    started = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool, create_watcher(tmp_path, auto_rescan=True) as watcher:
        assert_windows_watcher_idle(watcher)

        def wait():
            started.set()
            return watcher.wait(timeout=10)

        result = pool.submit(wait)
        assert started.wait(timeout=2)
        with pytest.raises(FutureTimeout):
            result.result(timeout=0.05)
        start = time.monotonic()
        watcher.close()
        assert result.result(timeout=2) is False
        assert time.monotonic() - start < 2
        assert not watcher.is_event_driven


def test_create_watcher_falls_back_to_polling_for_unknown_platform(tmp_path: Path) -> None:
    watcher = create_watcher(tmp_path, auto_rescan=True, platform="sunos5")
    try:
        assert isinstance(watcher, PollingWatcher)
        assert watcher.is_event_driven is False
        # Polling still tracks the registry so rescan-based sync works.
        assert tmp_path.resolve() in watcher.watches
        assert watcher.wait(timeout=0.01) is False
    finally:
        watcher.close()


def test_create_watcher_falls_back_when_native_backend_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(factory, "_backend_class", lambda _name: None)
    watcher = create_watcher(tmp_path, platform="linux")
    try:
        assert isinstance(watcher, PollingWatcher)
    finally:
        watcher.close()


def test_create_watcher_falls_back_when_native_backend_init_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _BrokenWatcher(PollingWatcher):
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise OSError("native backend exploded")

    monkeypatch.setattr(factory, "_backend_class", lambda _name: _BrokenWatcher)
    watcher = create_watcher(tmp_path, platform="darwin")
    try:
        assert isinstance(watcher, PollingWatcher)
        assert not isinstance(watcher, _BrokenWatcher)
    finally:
        watcher.close()


def test_create_watcher_falls_back_when_native_backend_not_event_driven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A backend that opens but reports no live descriptor (e.g. kqueue()
    # failed) must degrade to polling, not silently sleep in wait().
    monkeypatch.setattr(factory, "_backend_class", lambda _name: PollingWatcher)
    watcher = create_watcher(tmp_path, platform="linux")
    try:
        assert isinstance(watcher, PollingWatcher)
        assert watcher.is_event_driven is False
    finally:
        watcher.close()


@pytest.mark.parametrize(("wait_result", "changed"), [(0xFFFFFFFF, False), (1, True)])
def test_windows_notification_failure_falls_back_without_losing_wakeup(
    tmp_path, monkeypatch, wait_result, changed
):
    from unittest.mock import Mock

    from chatvault_mcp.watcher import windows_backend

    api = Mock()
    api.FindFirstChangeNotificationW.return_value = 11
    api.CreateEventW.return_value = 12
    api.WaitForMultipleObjects.return_value = wait_result
    api.FindNextChangeNotification.return_value = False
    monkeypatch.setattr(windows_backend, "HAS_WINDOWS", True)
    monkeypatch.setattr(windows_backend, "_kernel32", lambda: api)
    with create_watcher(tmp_path, platform="win32", auto_rescan=True) as watcher:
        assert watcher.is_event_driven
        assert watcher.wait(timeout=0) is changed
        assert not watcher.is_event_driven
        assert not watcher.handles
        assert watcher.wait(timeout=0) is False
    api.FindCloseChangeNotification.assert_called_once_with(11)
    api.CloseHandle.assert_called_once_with(12)

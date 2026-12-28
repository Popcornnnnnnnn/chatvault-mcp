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

"""Platform backend selection: kqueue on macOS/BSD, inotify on Linux."""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

import chatvault_mcp.watcher.factory as factory
from chatvault_mcp.watcher.base import PollingWatcher
from chatvault_mcp.watcher.factory import backend_name_for_platform, create_watcher
from chatvault_mcp.watcher.inotify_backend import HAS_INOTIFY, InotifyWatcher
from chatvault_mcp.watcher.kqueue_backend import HAS_KQUEUE, KqueueWatcher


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
        ("win32", "polling"),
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
        else:
            assert isinstance(watcher, PollingWatcher)
            assert watcher.is_event_driven is False
    finally:
        watcher.close()


def test_create_watcher_falls_back_to_polling_for_unknown_platform(tmp_path: Path) -> None:
    watcher = create_watcher(tmp_path, auto_rescan=True, platform="win32")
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

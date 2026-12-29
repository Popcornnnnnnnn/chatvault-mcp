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

"""Compatibility shim: the watcher now lives behind a platform factory.

Historically this module held the macOS kqueue monitor. The shared logic
moved to :mod:`chatvault_mcp.watcher.base`, the native backends to
``kqueue_backend`` (macOS/BSD), ``inotify_backend`` (Linux) and
``windows_backend`` (Windows), and
selection to :mod:`chatvault_mcp.watcher.factory`. ``VnodeWatch`` remains
importable here and now returns the right backend for the platform;
new code should call ``create_watcher`` directly.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional, Union

from chatvault_mcp.watcher.base import BaseWatcher, PollingWatcher, VnodeFlags, WatcherEvent
from chatvault_mcp.watcher.factory import backend_name_for_platform, create_watcher
from chatvault_mcp.watcher.inotify_backend import HAS_INOTIFY, InotifyWatcher
from chatvault_mcp.watcher.kqueue_backend import HAS_KQUEUE, KqueueWatcher


def VnodeWatch(
    base_dir: Optional[Union[str, Path]] = None,
    debounce_interval_ms: float = 50.0,
    max_watches: int = 1024,
    auto_rescan: bool = False,
) -> BaseWatcher:
    """Legacy entry point: create the platform watcher (see factory)."""
    return create_watcher(
        base_dir,
        debounce_interval_ms=debounce_interval_ms,
        max_watches=max_watches,
        auto_rescan=auto_rescan,
    )


ReferenceKqueueWatcher = KqueueWatcher

__all__ = [
    "HAS_INOTIFY",
    "HAS_KQUEUE",
    "BaseWatcher",
    "InotifyWatcher",
    "KqueueWatcher",
    "PollingWatcher",
    "ReferenceKqueueWatcher",
    "VnodeFlags",
    "VnodeWatch",
    "WatcherEvent",
    "backend_name_for_platform",
    "create_watcher",
]

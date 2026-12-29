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

"""Platform selection for watcher backends.

    macOS / BSD  -> kqueue   (EVFILT_VNODE)
    Linux        -> inotify
    Windows      -> recursive directory change notifications
    anything else, or native backend unavailable -> polling

Each backend guards its platform bindings at import, so unsupported
platform symbols are not opened; selection and fallback live in
:func:`create_watcher`.
"""
from __future__ import annotations

import logging
from pathlib import Path
import sys
from typing import Optional, Type, Union

from chatvault_mcp.watcher.base import BaseWatcher, PollingWatcher

logger = logging.getLogger("chatvault_mcp.watcher.factory")

_BSD_PLATFORMS = ("darwin", "freebsd", "openbsd", "netbsd", "dragonfly")


def backend_name_for_platform(platform: Optional[str] = None) -> str:
    """Return the preferred native backend name for *platform*."""
    plat = sys.platform if platform is None else platform
    if plat == "win32":
        return "windows"
    if plat.startswith("linux"):
        return "inotify"
    if plat.startswith(_BSD_PLATFORMS):
        return "kqueue"
    return "polling"


def _backend_class(name: str) -> Optional[Type[BaseWatcher]]:
    """Import and return the backend class for *name*, if usable here."""
    if name == "windows":
        from chatvault_mcp.watcher.windows_backend import HAS_WINDOWS, WindowsWatcher

        return WindowsWatcher if HAS_WINDOWS else None
    if name == "inotify":
        from chatvault_mcp.watcher.inotify_backend import HAS_INOTIFY, InotifyWatcher

        return InotifyWatcher if HAS_INOTIFY else None
    if name == "kqueue":
        from chatvault_mcp.watcher.kqueue_backend import HAS_KQUEUE, KqueueWatcher

        return KqueueWatcher if HAS_KQUEUE else None
    return PollingWatcher


def create_watcher(
    base_dir: Optional[Union[str, Path]] = None,
    debounce_interval_ms: float = 50.0,
    max_watches: int = 1024,
    auto_rescan: bool = False,
    *,
    platform: Optional[str] = None,
) -> BaseWatcher:
    """
    Create the watcher for this platform.

    Falls back to :class:`PollingWatcher` when the native backend is
    unavailable or fails to initialize, so callers always get a working
    watcher and periodic polling sweeps remain the safety net.
    """
    name = backend_name_for_platform(platform)
    cls = _backend_class(name) if name != "polling" else None
    if cls is not None:
        try:
            watcher = cls(
                base_dir,
                debounce_interval_ms=debounce_interval_ms,
                max_watches=max_watches,
                auto_rescan=auto_rescan,
            )
        except Exception as exc:
            logger.warning(
                "Native %s watcher unavailable (%s); falling back to polling",
                name,
                type(exc).__name__,
            )
        else:
            if watcher.is_event_driven:
                return watcher
            watcher.close()
            logger.warning("Native %s watcher unavailable; falling back to polling", name)
    return PollingWatcher(
        base_dir,
        debounce_interval_ms=debounce_interval_ms,
        max_watches=max_watches,
        auto_rescan=auto_rescan,
    )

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

"""Windows directory notifications for the sync loop, without a worker thread."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import math
from pathlib import Path
import sys
import threading

from chatvault_mcp.watcher.base import BaseWatcher, CollectResult, VnodeFlags

logger = logging.getLogger(__name__)
HAS_WINDOWS = sys.platform == "win32"

# FILE_NOTIFY_CHANGE_FILE_NAME | DIR_NAME | SIZE | LAST_WRITE
_CHANGE_FILTER = 0x01 | 0x02 | 0x08 | 0x10
_WAIT_TIMEOUT = 258


def _kernel32():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    api.FindFirstChangeNotificationW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
    api.FindFirstChangeNotificationW.restype = handle
    api.FindNextChangeNotification.argtypes = [handle]
    api.FindCloseChangeNotification.argtypes = [handle]
    api.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    api.CreateEventW.restype = handle
    api.SetEvent.argtypes = [handle]
    api.CloseHandle.argtypes = [handle]
    api.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD, ctypes.POINTER(handle), wintypes.BOOL, wintypes.DWORD,
    ]
    api.WaitForMultipleObjects.restype = wintypes.DWORD
    return api


class WindowsWatcher(BaseWatcher):
    """One recursive notification handle covers existing and newly created shards."""

    backend_name = "windows"

    def _open_backend(self) -> None:
        self._wait_lock = threading.Lock()
        self._stop = None
        if not HAS_WINDOWS or self.base_dir is None:
            return
        self._api = _kernel32()
        change = self._api.FindFirstChangeNotificationW(str(self.base_dir), True, _CHANGE_FILTER)
        if change == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self._queue = change
        self._stop = self._api.CreateEventW(None, True, False, None)
        if not self._stop:
            error = ctypes.get_last_error()
            self._close_backend()
            raise ctypes.WinError(error)
        self._backend = self.backend_name

    def _arm_os_watch(self, p: Path, flags: VnodeFlags) -> None:
        if p == self.base_dir or self.base_dir in p.parents:
            self.handles[p] = self._queue

    def _collect_events(self, timeout: float) -> CollectResult | None:
        # close() signals stop before acquiring this lock. Never close a handle
        # still in WaitForMultipleObjects, or take the registry lock inside it.
        with self._wait_lock:
            if self._closed or self._queue is None:
                return None
            handles = (wintypes.HANDLE * 2)(self._stop, self._queue)
            milliseconds = min(0xFFFFFFFE, math.ceil(max(0.0, timeout) * 1000))
            result = self._api.WaitForMultipleObjects(2, handles, False, milliseconds)
            if result == 0 or self._closed:
                return None
            if result == _WAIT_TIMEOUT:
                return False, False, []
            changed = result == 1
            if changed and self._api.FindNextChangeNotification(self._queue):
                # The API identifies the tree, not a specific file. Sync checks
                # which DBs are stale. Rearm before scanning to catch racing writes.
                return True, True, [(self.base_dir, VnodeFlags.NOTE_WRITE)]

        with self._lock:
            if not self._closed:
                logger.warning("Windows change notification failed, falling back to polling")
                self._wake_backend()
                self._close_backend()
                self.handles.clear()
        return changed, changed, []

    def _wake_backend(self) -> None:
        if self._stop:
            self._api.SetEvent(self._stop)

    def _close_backend(self) -> None:
        with self._wait_lock:
            if self._queue is not None:
                self._api.FindCloseChangeNotification(self._queue)
                self._queue = self.queue = self._backend = None
            if self._stop:
                self._api.CloseHandle(self._stop)
                self._stop = None

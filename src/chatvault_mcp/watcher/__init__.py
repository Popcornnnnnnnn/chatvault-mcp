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

"""Watcher module: native DB monitoring (kqueue/inotify/Windows/polling) and event journaling."""
from chatvault_mcp.watcher.journal import EventJournal, ReferenceEventJournal
from chatvault_mcp.watcher.base import BaseWatcher, PollingWatcher, VnodeFlags, WatcherEvent
from chatvault_mcp.watcher.factory import backend_name_for_platform, create_watcher
from chatvault_mcp.watcher.inotify_backend import InotifyWatcher
from chatvault_mcp.watcher.kqueue import ReferenceKqueueWatcher, VnodeWatch
from chatvault_mcp.watcher.kqueue_backend import KqueueWatcher
from chatvault_mcp.watcher.recall import RecallArchive, ReferenceRecallArchive
from chatvault_mcp.watcher.recall_merge import (
    RecalledRecord,
    WindowBounds,
    compute_page_window_bounds,
    load_recalls_readonly,
    merge_recalls_inline,
)

__all__ = [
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
    "EventJournal",
    "ReferenceEventJournal",
    "RecallArchive",
    "ReferenceRecallArchive",
    "RecalledRecord",
    "WindowBounds",
    "compute_page_window_bounds",
    "load_recalls_readonly",
    "merge_recalls_inline",
]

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

"""kqueue vnode backend for macOS/BSD (EVFILT_VNODE)."""
from __future__ import annotations

import errno
import logging
import os
from pathlib import Path
import stat
from typing import List, Optional, Tuple

from chatvault_mcp.watcher.base import BaseWatcher, CollectResult, VnodeFlags

logger = logging.getLogger("chatvault_mcp.watcher.kqueue")

try:
    import select

    HAS_KQUEUE = hasattr(select, "kqueue")
except ImportError:  # pragma: no cover - select is stdlib
    select = None  # type: ignore[assignment]
    HAS_KQUEUE = False

# NOTE_TRUNCATE has no select.KQ_* constant on every platform.
_NOTE_TRUNCATE = 0x00000080


class KqueueWatcher(BaseWatcher):
    """Native watcher backed by a kqueue descriptor (macOS/BSD)."""

    backend_name = "kqueue"

    def _open_backend(self) -> None:
        if not HAS_KQUEUE:
            return
        try:
            queue = select.kqueue()
        except Exception as exc:
            logger.debug("kqueue initialization skipped: %s", exc)
            return
        try:
            os.set_inheritable(queue.fileno(), False)
        except Exception:
            pass
        self._queue = queue
        self._backend = self.backend_name

    def _handle_is_current(self, p: Path, handle: int) -> bool:
        """Return True when *handle* still refers to the current file at *p*."""
        try:
            path_st = os.lstat(p)
            fd_st = os.fstat(handle)
        except OSError:
            return False
        return (
            stat.S_IFMT(path_st.st_mode) == stat.S_IFMT(fd_st.st_mode)
            and path_st.st_dev == fd_st.st_dev
            and path_st.st_ino == fd_st.st_ino
        )

    def _collect_events(self, timeout: float) -> Optional[CollectResult]:
        with self._lock:
            if self._closed:
                return (False, False, [])
            queue = self._queue
        if queue is None:
            return None

        try:
            events = queue.control(None, 64, timeout)
        except (OSError, ValueError, AttributeError):
            # A broken kqueue must degrade to polling instead of spinning.
            with self._lock:
                if not self._closed and self._queue is queue:
                    try:
                        queue.close()
                    except (OSError, ValueError, AttributeError):
                        pass
                    self._queue = None
                    self.queue = None
                    self._backend = None
            return None

        changed = False
        dir_changed = False
        pending_events: List[Tuple[Path, VnodeFlags]] = []

        with self._lock:
            if self._closed or self._queue is None:
                return (False, False, [])

            for event in events:
                path = next((p for p, fd in self.handles.items() if fd == event.ident), None)
                if path is None:
                    continue

                if path != self.base_dir and path not in self._watched_dirs:
                    changed = True
                else:
                    dir_changed = True

                vflags = VnodeFlags(0)
                if event.fflags & getattr(select, "KQ_NOTE_WRITE", 0):
                    vflags |= VnodeFlags.NOTE_WRITE
                if event.fflags & getattr(select, "KQ_NOTE_EXTEND", 0):
                    vflags |= VnodeFlags.NOTE_EXTEND
                if event.fflags & getattr(select, "KQ_NOTE_DELETE", 0):
                    vflags |= VnodeFlags.NOTE_DELETE
                if event.fflags & getattr(select, "KQ_NOTE_RENAME", 0):
                    vflags |= VnodeFlags.NOTE_RENAME
                if event.fflags & getattr(select, "KQ_NOTE_ATTRIB", 0):
                    vflags |= VnodeFlags.NOTE_ATTRIB
                if event.fflags & _NOTE_TRUNCATE:
                    vflags |= VnodeFlags.NOTE_TRUNCATE

                if event.fflags & (
                    getattr(select, "KQ_NOTE_RENAME", 0) | getattr(select, "KQ_NOTE_DELETE", 0)
                ):
                    self._disarm_os_watch(path)
                    if path != self.base_dir and path not in self._watched_dirs:
                        self.watches.pop(path, None)
                        self._last_event_time.pop(path, None)

                pending_events.append((path, vflags or VnodeFlags.NOTE_WRITE))

        return (changed, dir_changed, pending_events)

    def _arm_os_watch(self, p: Path, flags: VnodeFlags) -> None:
        """Open an O_EVTONLY descriptor and add a vnode kevent."""
        with self._lock:
            if self._closed or not HAS_KQUEUE or self._queue is None:
                return
            if p.is_symlink():
                return
            if len(self.handles) >= self.max_watches:
                raise OSError(errno.EMFILE, "Too many open files")

            open_flags = (
                getattr(os, "O_EVTONLY", os.O_RDONLY)
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                fd = os.open(p, open_flags)
            except OSError as exc:
                if exc.errno in (errno.EMFILE, errno.ENFILE):
                    raise OSError(errno.EMFILE, "Too many open files") from exc
                return

            try:
                st = os.fstat(fd)
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    os.close(fd)
                    return
                if not getattr(os, "O_CLOEXEC", 0):
                    os.set_inheritable(fd, False)
            except OSError:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return

            kq_fflags = 0
            for flag, const in (
                (VnodeFlags.NOTE_DELETE, "KQ_NOTE_DELETE"),
                (VnodeFlags.NOTE_WRITE, "KQ_NOTE_WRITE"),
                (VnodeFlags.NOTE_EXTEND, "KQ_NOTE_EXTEND"),
                (VnodeFlags.NOTE_ATTRIB, "KQ_NOTE_ATTRIB"),
                (VnodeFlags.NOTE_RENAME, "KQ_NOTE_RENAME"),
                (VnodeFlags.NOTE_REVOKE, "KQ_NOTE_REVOKE"),
            ):
                if flags & flag and hasattr(select, const):
                    kq_fflags |= getattr(select, const)
            if flags & VnodeFlags.NOTE_TRUNCATE:
                kq_fflags |= _NOTE_TRUNCATE

            default_fflags = 0
            if hasattr(select, "KQ_NOTE_WRITE"):
                default_fflags |= select.KQ_NOTE_WRITE
            if hasattr(select, "KQ_NOTE_EXTEND"):
                default_fflags |= select.KQ_NOTE_EXTEND

            event = select.kevent(
                fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=kq_fflags or default_fflags,
            )
            try:
                self._queue.control([event], 0, 0)
                self.handles[p] = fd
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _disarm_os_watch(self, p: Path) -> None:
        """Close the OS descriptor and remove it from active handles."""
        with self._lock:
            fd = self.handles.pop(p, None)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _close_backend(self) -> None:
        for fd in list(self.handles.values()):
            try:
                os.close(fd)
            except OSError:
                pass
        if self._queue is not None:
            try:
                self._queue.close()
            except (OSError, ValueError):
                pass

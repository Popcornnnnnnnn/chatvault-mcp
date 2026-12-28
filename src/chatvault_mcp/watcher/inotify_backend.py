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

"""inotify backend for Linux.

One shared inotify descriptor carries every watch. Two kernel facts shape
this backend:

- A watch follows its inode, not its path. When a database is replaced
  while the old inode is still open, the path resolves to a new inode and
  the watch must be re-armed or later writes are missed. We therefore
  record ``(st_dev, st_ino)`` per armed path and check for stale bindings
  before/after each wait.
- When the watched base directory itself is deleted and recreated, its
  own watch dies with it. An extra watch on the parent directory (plus
  the stale-inode check) notices the recreation.
"""
from __future__ import annotations

import ctypes
import errno
import logging
import os
from pathlib import Path
import select
import struct
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from chatvault_mcp.watcher.base import BaseWatcher, CollectResult, VnodeFlags

logger = logging.getLogger("chatvault_mcp.watcher.inotify")

_IN_NONBLOCK = 0x00000800
_IN_CLOEXEC = 0x00080000
_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_Q_OVERFLOW = 0x00004000
_IN_IGNORED = 0x00008000
_IN_ISDIR = 0x40000000
_EVENT_HEADER = struct.Struct("iIII")

_DIR_MASK = (
    _IN_CREATE
    | _IN_DELETE
    | _IN_MOVED_FROM
    | _IN_MOVED_TO
    | _IN_ATTRIB
    | _IN_DELETE_SELF
    | _IN_MOVE_SELF
)
_FILE_MASK = _IN_MODIFY | _IN_CLOSE_WRITE | _IN_ATTRIB | _IN_DELETE_SELF | _IN_MOVE_SELF
_PARENT_MASK = (
    _IN_CREATE | _IN_MOVED_TO | _IN_DELETE | _IN_MOVED_FROM | _IN_DELETE_SELF | _IN_MOVE_SELF
)


def _load_inotify_libc() -> Any:
    """Load Linux inotify symbols from the process C library, if available."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_init1.restype = ctypes.c_int
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_add_watch.restype = ctypes.c_int
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.inotify_rm_watch.restype = ctypes.c_int
        return libc
    except Exception:
        return None


_INOTIFY_LIBC = _load_inotify_libc()
HAS_INOTIFY = _INOTIFY_LIBC is not None and hasattr(select, "poll")


class InotifyWatcher(BaseWatcher):
    """Native watcher backed by one shared inotify descriptor (Linux)."""

    backend_name = "inotify"

    def _open_backend(self) -> None:
        self._inotify_fd = -1
        self._wake_r = -1
        self._wake_w = -1
        self._wd_to_path: Dict[int, Path] = {}
        self._path_to_wd: Dict[Path, int] = {}
        self._watch_inodes: Dict[Path, Tuple[int, int]] = {}
        self._stale_reported: Set[Tuple[Path, Tuple[int, int]]] = set()
        self._parent_wd = -1
        self._parent_path: Optional[Path] = None
        # Legacy attribute names used by tests/diagnostics.
        self._inotify_wd_to_path = self._wd_to_path
        self._inotify_path_to_wd = self._path_to_wd
        self._inotify_parent_wd = -1
        self._inotify_parent_path: Optional[Path] = None
        self._inotify_wake_r = -1
        self._inotify_wake_w = -1

        if not HAS_INOTIFY or _INOTIFY_LIBC is None:
            return
        try:
            inotify_fd = _INOTIFY_LIBC.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
            if inotify_fd < 0:
                return
            wake_r = wake_w = -1
            try:
                wake_r, wake_w = os.pipe()
                for fd in (wake_r, wake_w):
                    os.set_blocking(fd, False)
                    os.set_inheritable(fd, False)
            except Exception:
                for fd in (wake_r, wake_w, inotify_fd):
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                raise
        except Exception as exc:
            logger.debug("inotify initialization skipped: %s", exc)
            return
        self._inotify_fd = inotify_fd
        self._wake_r = self._inotify_wake_r = wake_r
        self._wake_w = self._inotify_wake_w = wake_w
        self._queue = inotify_fd
        self._backend = self.backend_name
        self._arm_parent_watch()

    # -- inode bookkeeping -------------------------------------------------

    @staticmethod
    def _path_inode(p: Path) -> Optional[Tuple[int, int]]:
        try:
            st = os.stat(p)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def _inode_stale(self, p: Path) -> bool:
        """True when p exists but is not the inode its watch is bound to."""
        armed = self._watch_inodes.get(p)
        if armed is None:
            return False
        current = self._path_inode(p)
        return current is not None and current != armed

    def _handle_is_current(self, p: Path, handle: int) -> bool:
        return p in self.handles and not self._inode_stale(p)

    def _forget_path_state(self, p: Path) -> None:
        self._watch_inodes.pop(p, None)

    def _stale_watch_pending(self) -> bool:
        """
        True when a previously armed path exists again as a different inode
        (or lost its kernel watch): a replacement/recreation no live watch
        could report. Each stale inode is reported once so a path that
        cannot be re-armed (watch cap) cannot spin the caller.
        """
        with self._lock:
            if self._closed or self._backend != self.backend_name:
                return False
            for p, armed in list(self._watch_inodes.items()):
                current = self._path_inode(p)
                if current is None or p.is_symlink():
                    continue
                if current == armed and p in self.handles:
                    continue
                key = (p, current)
                if key in self._stale_reported:
                    continue
                self._stale_reported.add(key)
                return True
            return False

    # -- arming --------------------------------------------------------------

    def _before_rescan(self) -> None:
        self._arm_parent_watch()

    def _arm_parent_watch(self) -> None:
        """Watch base_dir's parent so recreation of base_dir itself is seen."""
        with self._lock:
            if (
                self._closed
                or self._backend != self.backend_name
                or self._inotify_fd < 0
                or _INOTIFY_LIBC is None
                or self.base_dir is None
                or self._parent_wd >= 0
            ):
                return
            parent = self.base_dir.parent
            if parent == self.base_dir or parent.is_symlink() or not parent.is_dir():
                return
            wd = _INOTIFY_LIBC.inotify_add_watch(
                self._inotify_fd, os.fsencode(parent), ctypes.c_uint32(_PARENT_MASK)
            )
            if wd >= 0:
                self._parent_wd = self._inotify_parent_wd = wd
                self._parent_path = self._inotify_parent_path = parent

    def _arm_os_watch(self, p: Path, flags: VnodeFlags) -> None:
        with self._lock:
            if self._closed or self._inotify_fd < 0 or _INOTIFY_LIBC is None:
                return
            if p.is_symlink():
                return
            if len(self.handles) >= self.max_watches and p not in self.handles:
                raise OSError(errno.EMFILE, "Too many open files")

            old_wd = self._path_to_wd.get(p)
            if old_wd is not None:
                try:
                    _INOTIFY_LIBC.inotify_rm_watch(self._inotify_fd, old_wd)
                except Exception:
                    pass
                self._wd_to_path.pop(old_wd, None)
                self._path_to_wd.pop(p, None)
                self.handles.pop(p, None)

            try:
                is_dir = p.is_dir()
            except OSError:
                return
            wd = _INOTIFY_LIBC.inotify_add_watch(
                self._inotify_fd,
                os.fsencode(p),
                ctypes.c_uint32(_DIR_MASK if is_dir else _FILE_MASK),
            )
            if wd < 0:
                err = ctypes.get_errno()
                if err in (errno.EMFILE, errno.ENFILE, errno.ENOSPC):
                    raise OSError(errno.EMFILE, "Too many open files")
                return

            self._path_to_wd[p] = wd
            self._wd_to_path[wd] = p
            self.handles[p] = self._inotify_fd
            inode = self._path_inode(p)
            if inode is not None:
                self._watch_inodes[p] = inode
                self._stale_reported.discard((p, inode))

    def _disarm_os_watch(self, p: Path) -> None:
        with self._lock:
            wd = self._path_to_wd.pop(p, None)
            if wd is not None:
                self._wd_to_path.pop(wd, None)
                if self._inotify_fd >= 0 and _INOTIFY_LIBC is not None:
                    try:
                        _INOTIFY_LIBC.inotify_rm_watch(self._inotify_fd, wd)
                    except Exception:
                        pass
            self.handles.pop(p, None)

    def _remove_path(self, path: Path, wd: int, *, remove_kernel_watch: bool) -> None:
        """Drop one path mapping while keeping the shared descriptor alive."""
        with self._lock:
            current_wd = self._path_to_wd.get(path)
            if current_wd == wd:
                self._path_to_wd.pop(path, None)
                self._wd_to_path.pop(wd, None)
                self.handles.pop(path, None)
            if (
                remove_kernel_watch
                and current_wd == wd
                and self._inotify_fd >= 0
                and _INOTIFY_LIBC is not None
            ):
                try:
                    _INOTIFY_LIBC.inotify_rm_watch(self._inotify_fd, wd)
                except Exception:
                    pass

    # -- waiting -------------------------------------------------------------

    def _collect_events(self, timeout: float) -> Optional[CollectResult]:
        with self._lock:
            if self._closed or self._inotify_fd < 0:
                return (False, False, [])
            inotify_fd = self._inotify_fd
            wake_r = self._wake_r

        # A replacement/recreation may have happened while no live watch
        # could report it (old inode still open, base dir recreated).
        if self._stale_watch_pending():
            return (True, True, [])

        deadline = time.monotonic() + max(0.0, float(timeout))
        # poll(), not select(): select() raises ValueError for descriptors
        # at or above FD_SETSIZE, which would make every wait return
        # immediately in a process with many open files.
        poller = select.poll()
        poller.register(inotify_fd, select.POLLIN)
        if wake_r >= 0:
            poller.register(wake_r, select.POLLIN)
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                ready = {fd for fd, _mask in poller.poll(int(remaining * 1000))}
            except (OSError, ValueError):
                return (False, False, [])
            if self._closed or self._backend != self.backend_name:
                return (False, False, [])
            if wake_r in ready:
                try:
                    os.read(wake_r, 1024)
                except OSError:
                    pass
                return (False, False, [])
            if inotify_fd in ready:
                break
            if remaining <= 0.0:
                if self._stale_watch_pending():
                    return (True, True, [])
                return (False, False, [])

        changed = False
        dir_changed = False
        pending_events: List[Tuple[Path, VnodeFlags]] = []

        with self._lock:
            if self._closed or self._inotify_fd < 0:
                return (False, False, [])
            while True:
                try:
                    data = os.read(self._inotify_fd, 65536)
                except BlockingIOError:
                    break
                except OSError:
                    return (changed, dir_changed, pending_events)
                if not data:
                    break

                offset = 0
                while offset + _EVENT_HEADER.size <= len(data):
                    wd, mask, _cookie, name_len = _EVENT_HEADER.unpack_from(data, offset)
                    offset += _EVENT_HEADER.size
                    raw_name = data[offset : offset + name_len]
                    offset += name_len
                    name = raw_name.split(b"\x00", 1)[0].decode(
                        "utf-8", errors="surrogateescape"
                    )

                    if mask & _IN_Q_OVERFLOW:
                        changed = True
                        dir_changed = True
                        continue

                    if wd == self._parent_wd:
                        # base_dir itself was deleted/recreated or moved.
                        if mask & (_IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED):
                            self._parent_wd = self._inotify_parent_wd = -1
                            self._parent_path = self._inotify_parent_path = None
                        elif (
                            self.base_dir is not None
                            and name == self.base_dir.name
                            and mask & (_IN_CREATE | _IN_MOVED_TO | _IN_DELETE | _IN_MOVED_FROM)
                        ):
                            changed = True
                            dir_changed = True
                            if mask & (_IN_CREATE | _IN_MOVED_TO):
                                pending_events.append(
                                    (self.base_dir, VnodeFlags.NOTE_WRITE | VnodeFlags.NOTE_EXTEND)
                                )
                        continue

                    path = self._wd_to_path.get(wd)
                    if path is None:
                        continue

                    is_dir = bool(mask & _IN_ISDIR) or path in self._watched_dirs
                    if name and is_dir:
                        child = path / name
                        # Only database/WAL names and known DB subdirectories
                        # can change sync state; temp files and unrelated
                        # entries must not trigger a rescan/full sync cycle.
                        relevant = (
                            self._is_db_name(name)
                            or name in self.DB_SUBDIRS
                            or child in self.watches
                        )
                        if not relevant:
                            continue
                        dir_changed = True
                        if mask & (_IN_CREATE | _IN_MOVED_TO):
                            changed = True
                            if child.exists() and not child.is_symlink():
                                pending_events.append(
                                    (child, VnodeFlags.NOTE_WRITE | VnodeFlags.NOTE_EXTEND)
                                )
                        elif mask & (_IN_DELETE | _IN_MOVED_FROM):
                            changed = True
                            pending_events.append(
                                (
                                    child,
                                    VnodeFlags.NOTE_DELETE
                                    | (
                                        VnodeFlags.NOTE_RENAME
                                        if mask & _IN_MOVED_FROM
                                        else VnodeFlags(0)
                                    ),
                                )
                            )
                        elif mask & _IN_ATTRIB:
                            pending_events.append((child, VnodeFlags.NOTE_ATTRIB))
                        continue

                    vflags = VnodeFlags(0)
                    if mask & (_IN_MODIFY | _IN_CLOSE_WRITE):
                        vflags |= VnodeFlags.NOTE_WRITE | VnodeFlags.NOTE_EXTEND
                    if mask & _IN_ATTRIB:
                        vflags |= VnodeFlags.NOTE_ATTRIB
                    if mask & _IN_DELETE_SELF:
                        vflags |= VnodeFlags.NOTE_DELETE
                    if mask & (_IN_MOVE_SELF | _IN_IGNORED):
                        vflags |= VnodeFlags.NOTE_RENAME

                    if vflags or (mask & (_IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED)):
                        changed = True
                        if path in self._watched_dirs or path == self.base_dir:
                            dir_changed = True
                        if mask & (_IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED):
                            self._remove_path(
                                path,
                                wd,
                                remove_kernel_watch=bool(mask & _IN_MOVE_SELF),
                            )
                            if not path.exists() and not (vflags & VnodeFlags.NOTE_WRITE):
                                vflags |= VnodeFlags.NOTE_DELETE
                        if vflags:
                            pending_events.append((path, vflags))

        return (changed, dir_changed, pending_events)

    # -- shutdown --------------------------------------------------------------

    def _wake_backend(self) -> None:
        if self._wake_w >= 0:
            try:
                os.write(self._wake_w, b"\x00")
            except OSError:
                pass

    def _close_backend(self) -> None:
        if self._inotify_fd >= 0:
            try:
                os.close(self._inotify_fd)
            except OSError:
                pass
        for fd in (self._wake_r, self._wake_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._inotify_fd = -1
        self._wake_r = self._inotify_wake_r = -1
        self._wake_w = self._inotify_wake_w = -1
        self._wd_to_path.clear()
        self._path_to_wd.clear()
        self._parent_wd = self._inotify_parent_wd = -1
        self._parent_path = self._inotify_parent_path = None
        self._watch_inodes.clear()
        self._stale_reported.clear()

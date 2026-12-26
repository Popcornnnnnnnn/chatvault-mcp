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

"""Native file-system monitor for WeChat databases (kqueue on macOS/BSD, inotify on Linux)."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
from enum import IntFlag
import errno
import logging
import os
from pathlib import Path
import stat
import struct
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

logger = logging.getLogger("chatvault_mcp.watcher.kqueue")

try:
    import select
    HAS_KQUEUE = hasattr(select, "kqueue")
except ImportError:
    select = None  # type: ignore[assignment]
    HAS_KQUEUE = False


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
_INOTIFY_EVENT_HEADER = struct.Struct("iIII")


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
HAS_INOTIFY = _INOTIFY_LIBC is not None


class VnodeFlags(IntFlag):
    """Vnode event flags modeled after BSD / macOS sys/event.h EVFILT_VNODE."""
    NOTE_DELETE = 0x00000001
    NOTE_WRITE = 0x00000002
    NOTE_EXTEND = 0x00000004
    NOTE_ATTRIB = 0x00000008
    NOTE_LINK = 0x00000010
    NOTE_RENAME = 0x00000020
    NOTE_REVOKE = 0x00000040
    NOTE_TRUNCATE = 0x00000080


@dataclass
class WatcherEvent:
    """Represents a monitored file-system change event."""
    path: Path
    flags: VnodeFlags
    timestamp: float
    seq: int = 0


class VnodeWatch:
    """
    kqueue vnode file system monitor implementing PROJECT.md §F6 contract.

    Features:
    - Target registration with descriptor limit enforcement (simulates EMFILE).
    - Event loop subscription mechanism with callback dispatch.
    - Configurable temporal debouncing and coalescing of rapid writes.
    - Automatic reconnection / re-arming after file rotation/truncation.
    - Directory scanning for candidate WeChat DB & WAL files.
    """

    DB_SUBDIRS = (
        "message",
        "session",
        "contact",
        "favorite",
        "sns",
        "general",
    )

    DB_PATTERNS = (
        "message_[0-9]*.db",
        "message_[0-9]*.db-wal",
        "contact.db",
        "contact.db-wal",
        "session.db",
        "session.db-wal",
        "favorite.db",
        "favorite.db-wal",
        "sns.db",
        "sns.db-wal",
        "general.db",
        "general.db-wal",
    )

    def __init__(
        self,
        base_dir: Optional[Union[str, Path]] = None,
        debounce_interval_ms: float = 50.0,
        max_watches: int = 1024,
        auto_rescan: bool = False,
    ):
        self._lock = threading.RLock()
        self._closed = False
        self._close_event = threading.Event()
        if base_dir is not None:
            raw_base = Path(base_dir)
            if raw_base.is_symlink():
                raise OSError(errno.ELOOP, "Symlink base directory is not permitted")
            self.base_dir: Optional[Path] = raw_base.resolve()
        else:
            self.base_dir = None
        self.path = self.base_dir  # Legacy compatibility alias
        self.debounce_interval_ms = float(debounce_interval_ms)
        self.max_watches = max(1, int(max_watches))
        self.watches: Dict[Path, VnodeFlags] = {}
        self.handles: Dict[Path, int] = {}  # Path -> OS file descriptor
        self._watched_dirs: Set[Path] = set()
        self._cap_warned = False
        self.subscribers: List[Callable[[WatcherEvent], None]] = []
        self._last_event_time: Dict[Path, float] = {}
        self._event_seq = 0
        self._queue = None
        self._backend: Optional[str] = None
        self._inotify_fd = -1
        self._inotify_wake_r = -1
        self._inotify_wake_w = -1
        self._inotify_wd_to_path: Dict[int, Path] = {}
        self._inotify_path_to_wd: Dict[Path, int] = {}

        if HAS_KQUEUE:
            try:
                q = select.kqueue()
                try:
                    os.set_inheritable(q.fileno(), False)
                except Exception:
                    pass
                self._queue = q
                self._backend = "kqueue"
            except Exception as e:
                logger.debug("kqueue initialization skipped: %s", e)
                self._queue = None

        if self._backend is None and HAS_INOTIFY and _INOTIFY_LIBC is not None:
            try:
                inotify_fd = _INOTIFY_LIBC.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC)
                if inotify_fd >= 0:
                    wake_r = wake_w = -1
                    try:
                        wake_r, wake_w = os.pipe()
                        os.set_blocking(wake_r, False)
                        os.set_blocking(wake_w, False)
                        os.set_inheritable(wake_r, False)
                        os.set_inheritable(wake_w, False)
                    except Exception:
                        if wake_r >= 0:
                            os.close(wake_r)
                        if wake_w >= 0:
                            os.close(wake_w)
                        os.close(inotify_fd)
                        raise
                    self._inotify_fd = inotify_fd
                    self._inotify_wake_r = wake_r
                    self._inotify_wake_w = wake_w
                    self._queue = inotify_fd
                    self._backend = "inotify"
            except Exception as e:
                logger.debug("inotify initialization skipped: %s", e)
                self._queue = None
                self._backend = None
        self.queue = self._queue  # Legacy attribute access

        if self.base_dir and auto_rescan and self.base_dir.is_dir():
            try:
                self.rescan()
            except BaseException:
                self.close()
                raise

    def watch_file(
        self,
        path: Union[str, Path],
        flags: VnodeFlags = (
            VnodeFlags.NOTE_WRITE
            | VnodeFlags.NOTE_EXTEND
            | VnodeFlags.NOTE_TRUNCATE
            | VnodeFlags.NOTE_ATTRIB
        ),
    ) -> None:
        """Register a file path for vnode monitoring."""
        raw_p = Path(path)
        if raw_p.is_symlink():
            raise OSError(errno.ELOOP, "Symlink paths cannot be watched")
        p = raw_p.resolve()
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise OSError(errno.ELOOP, "Symlink paths cannot be watched")
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise OSError(errno.EINVAL, "Watch target must be a regular file or directory")

        with self._lock:
            if self._closed:
                raise ValueError("VnodeWatch is closed")
            if p not in self.watches and len(self.watches) >= self.max_watches:
                raise OSError(errno.EMFILE, "Too many open files")
            self.watches[p] = flags

            # If real kqueue is available and file exists on disk, arm OS descriptor
            if self._queue is not None and p.exists() and p not in self.handles:
                self._arm_os_watch(p, flags)

    def add_watch(
        self,
        path: Union[str, Path],
        flags: VnodeFlags = (
            VnodeFlags.NOTE_WRITE
            | VnodeFlags.NOTE_EXTEND
            | VnodeFlags.NOTE_TRUNCATE
            | VnodeFlags.NOTE_ATTRIB
        ),
    ) -> None:
        """Alias for watch_file."""
        self.watch_file(path, flags)

    def unwatch_file(self, path: Union[str, Path]) -> None:
        """Deregister a monitored file path."""
        p = Path(path).resolve()
        with self._lock:
            self.watches.pop(p, None)
            self._last_event_time.pop(p, None)
            self._disarm_os_watch(p)

    def subscribe(self, callback: Callable[[WatcherEvent], None]) -> None:
        """Register an event listener callback."""
        with self._lock:
            if self._closed:
                return
            self.subscribers.append(callback)

    def emit_event(
        self,
        path: Union[str, Path],
        flags: VnodeFlags,
    ) -> Optional[WatcherEvent]:
        """
        Process a file event, apply debouncing/coalescing, and dispatch to subscribers.
        Returns the generated WatcherEvent or None if coalesced.
        """
        p = Path(path).resolve()
        with self._lock:
            if self._closed:
                return None
            now = time.time()
            last_t = self._last_event_time.get(p, 0.0)

            # Handle rapid write coalescing within debounce window
            if (
                (now - last_t) * 1000.0 < self.debounce_interval_ms
                and bool(flags & VnodeFlags.NOTE_WRITE)
                and not bool(flags & (VnodeFlags.NOTE_DELETE | VnodeFlags.NOTE_RENAME))
            ):
                return None

            # Check for file deletion
            if not p.exists() and not (flags & VnodeFlags.NOTE_DELETE):
                flags = flags | VnodeFlags.NOTE_DELETE

            if flags & (VnodeFlags.NOTE_DELETE | VnodeFlags.NOTE_RENAME):
                self._disarm_os_watch(p)
                if p != self.base_dir and p not in self._watched_dirs:
                    self.watches.pop(p, None)
                    self._last_event_time.pop(p, None)
                else:
                    self._last_event_time[p] = now
            else:
                self._last_event_time[p] = now

            self._event_seq += 1
            event = WatcherEvent(path=p, flags=flags, timestamp=now, seq=self._event_seq)
            callbacks = list(self.subscribers)

        for callback in callbacks:
            try:
                callback(event)
            except Exception as e:
                logger.warning("Error in watcher callback: %s", type(e).__name__)

        return event

    def rescan(self) -> None:
        """Scan base directory (plus WeChat 4.x DB subdirs) for candidate DB/WAL files and arm watches."""
        with self._lock:
            if self._closed or not self.base_dir or self.base_dir.is_symlink() or not self.base_dir.is_dir():
                return

            # Purge watched paths that vanished or turned into symlinks
            for watched_p in list(self.watches.keys()):
                if watched_p == self.base_dir:
                    continue
                if watched_p.is_symlink() or not watched_p.exists():
                    self._disarm_os_watch(watched_p)
                    self.watches.pop(watched_p, None)
                    self._last_event_time.pop(watched_p, None)
                    self._watched_dirs.discard(watched_p)

            watch_flags = (
                VnodeFlags.NOTE_WRITE
                | VnodeFlags.NOTE_EXTEND
                | VnodeFlags.NOTE_RENAME
                | VnodeFlags.NOTE_DELETE
                | VnodeFlags.NOTE_TRUNCATE
                | VnodeFlags.NOTE_ATTRIB
            )

            dir_candidates: List[Path] = [self.base_dir]
            for sub in self.DB_SUBDIRS:
                sub_dir = self.base_dir / sub
                try:
                    if not sub_dir.is_symlink() and sub_dir.is_dir():
                        dir_candidates.append(sub_dir.resolve())
                except OSError:
                    continue

            ordered_files: List[Path] = []
            seen_files: Set[Path] = set()
            for scan_dir in dir_candidates:
                dir_matches: List[Path] = []
                for pattern in self.DB_PATTERNS:
                    try:
                        for match in scan_dir.glob(pattern):
                            if not match.is_symlink() and match not in seen_files:
                                seen_files.add(match)
                                dir_matches.append(match)
                    except Exception:
                        pass
                ordered_files.extend(sorted(dir_matches))

            # Arm core directories and files first so auxiliary dirs never crowd out message/session WALs
            for p in dir_candidates + ordered_files:
                if p.is_symlink():
                    continue
                resolved = p.resolve()
                if resolved in self.handles:
                    continue
                active_count = max(len(self.watches), len(self.handles))
                if resolved not in self.watches and active_count >= self.max_watches:
                    if not self._cap_warned:
                        logger.warning(
                            "Watch limit reached (%d/%d); additional files will rely on fallback polling",
                            active_count,
                            self.max_watches,
                        )
                        self._cap_warned = True
                    break
                try:
                    self.watch_file(resolved, watch_flags)
                except OSError as exc:
                    if exc.errno in (errno.EMFILE, getattr(errno, "ENFILE", errno.EMFILE)):
                        if not self._cap_warned:
                            logger.warning("OS file-descriptor watch limit reached; relying on fallback polling")
                            self._cap_warned = True
                        break
                    raise
            else:
                self._cap_warned = False

            dir_set = set(dir_candidates)
            self._watched_dirs = {d for d in dir_set if d in self.watches}

    @property
    def is_event_driven(self) -> bool:
        """Return True when backed by an active kqueue or inotify descriptor."""
        with self._lock:
            return not self._closed and self._backend is not None and self._queue is not None

    def wait(self, timeout: float = 30.0) -> bool:
        """
        Wait for file system changes through kqueue or inotify.
        Returns True if monitored database files changed, False on timeout.
        """
        with self._lock:
            if self._closed:
                return False
            backend = self._backend
            queue = self._queue

        if backend == "inotify":
            return self._wait_inotify(timeout)

        if backend != "kqueue" or queue is None:
            sleep_s = max(0.0, float(timeout))
            if sleep_s > 0.0:
                self._close_event.wait(sleep_s)
            return False

        try:
            events = queue.control(None, 64, timeout)
        except (OSError, ValueError, AttributeError):
            return False

        changed = False
        dir_changed = False
        pending_events: List[Tuple[Path, VnodeFlags]] = []

        with self._lock:
            if self._closed or self._queue is None:
                return False

            for e in events:
                path = next((p for p, fd in self.handles.items() if fd == e.ident), None)
                if path is None:
                    continue

                if path != self.base_dir and path not in self._watched_dirs:
                    changed = True
                else:
                    dir_changed = True

                vflags = VnodeFlags(0)
                if e.fflags & getattr(select, "KQ_NOTE_WRITE", 0):
                    vflags |= VnodeFlags.NOTE_WRITE
                if e.fflags & getattr(select, "KQ_NOTE_EXTEND", 0):
                    vflags |= VnodeFlags.NOTE_EXTEND
                if e.fflags & getattr(select, "KQ_NOTE_DELETE", 0):
                    vflags |= VnodeFlags.NOTE_DELETE
                if e.fflags & getattr(select, "KQ_NOTE_RENAME", 0):
                    vflags |= VnodeFlags.NOTE_RENAME
                if e.fflags & getattr(select, "KQ_NOTE_ATTRIB", 0):
                    vflags |= VnodeFlags.NOTE_ATTRIB
                if e.fflags & 0x00000080:  # NOTE_TRUNCATE
                    vflags |= VnodeFlags.NOTE_TRUNCATE

                if e.fflags & (getattr(select, "KQ_NOTE_RENAME", 0) | getattr(select, "KQ_NOTE_DELETE", 0)):
                    self._disarm_os_watch(path)
                    if path != self.base_dir and path not in self._watched_dirs:
                        self.watches.pop(path, None)
                        self._last_event_time.pop(path, None)

                pending_events.append((path, vflags or VnodeFlags.NOTE_WRITE))

        for path, ev_flags in pending_events:
            self.emit_event(path, ev_flags)

        with self._lock:
            if self._closed or self._queue is None:
                return changed
            before = set(self.handles)
            try:
                self.rescan()
            except OSError as exc:
                logger.warning("Watcher rescan error (%s)", type(exc).__name__)
            if dir_changed:
                changed |= bool(set(self.handles) - before)

        return changed

    def _wait_inotify(self, timeout: float) -> bool:
        """Wait on the inotify descriptor and translate kernel events into watcher events."""
        with self._lock:
            if self._closed or self._inotify_fd < 0:
                return False
            inotify_fd = self._inotify_fd
            wake_r = self._inotify_wake_r

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                ready, _, _ = select.select([inotify_fd, wake_r], [], [], remaining)
            except (OSError, ValueError):
                return False
            if self._closed or self._backend != "inotify":
                return False
            if wake_r in ready:
                try:
                    os.read(wake_r, 1024)
                except OSError:
                    pass
                return False
            if inotify_fd in ready:
                break
            if remaining <= 0.0:
                return False

        changed = False
        overflow = False
        pending_events: List[Tuple[Path, VnodeFlags]] = []

        with self._lock:
            if self._closed or self._inotify_fd < 0:
                return False
            while True:
                try:
                    data = os.read(self._inotify_fd, 65536)
                except BlockingIOError:
                    break
                except OSError:
                    return False
                if not data:
                    break

                offset = 0
                data_len = len(data)
                while offset + _INOTIFY_EVENT_HEADER.size <= data_len:
                    wd, mask, _cookie, name_len = _INOTIFY_EVENT_HEADER.unpack_from(data, offset)
                    offset += _INOTIFY_EVENT_HEADER.size
                    raw_name = data[offset : offset + name_len]
                    offset += name_len
                    name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")

                    if mask & _IN_Q_OVERFLOW:
                        overflow = True
                        changed = True
                        continue

                    path = self._inotify_wd_to_path.get(wd)
                    if path is None:
                        continue

                    is_dir = bool(mask & _IN_ISDIR) or path in self._watched_dirs
                    if name and is_dir:
                        child = path / name
                        if mask & (_IN_CREATE | _IN_MOVED_TO):
                            changed = True
                            if child.exists() and not child.is_symlink():
                                pending_events.append((child, VnodeFlags.NOTE_WRITE | VnodeFlags.NOTE_EXTEND))
                        elif mask & (_IN_DELETE | _IN_MOVED_FROM):
                            changed = True
                            pending_events.append(
                                (
                                    child,
                                    VnodeFlags.NOTE_DELETE
                                    | (VnodeFlags.NOTE_RENAME if mask & _IN_MOVED_FROM else VnodeFlags(0)),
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
                        if mask & (_IN_DELETE_SELF | _IN_MOVE_SELF | _IN_IGNORED):
                            self._remove_inotify_path(
                                path,
                                wd,
                                remove_kernel_watch=bool(mask & _IN_MOVE_SELF),
                            )
                            if not path.exists() and not (vflags & VnodeFlags.NOTE_WRITE):
                                vflags |= VnodeFlags.NOTE_DELETE
                        if vflags:
                            pending_events.append((path, vflags or VnodeFlags.NOTE_WRITE))

        for path, event_flags in pending_events:
            self.emit_event(path, event_flags)

        if not changed and not overflow:
            return False

        with self._lock:
            if self._closed or self._backend != "inotify":
                return changed
            before = set(self.handles)
            try:
                self.rescan()
            except OSError as exc:
                logger.warning("Watcher rescan error (%s)", type(exc).__name__)
            changed |= bool(set(self.handles) - before)

        return changed or overflow

    def _remove_inotify_path(self, path: Path, wd: int, *, remove_kernel_watch: bool) -> None:
        """Drop one inotify path mapping while keeping the shared descriptor alive."""
        with self._lock:
            current_wd = self._inotify_path_to_wd.get(path)
            if current_wd == wd:
                self._inotify_path_to_wd.pop(path, None)
                self._inotify_wd_to_path.pop(wd, None)
                self.handles.pop(path, None)
            if remove_kernel_watch and current_wd == wd and self._inotify_fd >= 0 and _INOTIFY_LIBC is not None:
                try:
                    _INOTIFY_LIBC.inotify_rm_watch(self._inotify_fd, wd)
                except Exception:
                    pass

    def _arm_os_watch(self, p: Path, flags: VnodeFlags) -> None:
        """Arm the active native backend for one file or directory."""
        with self._lock:
            if self._closed or self._queue is None:
                return
            if p.is_symlink():
                return
            if len(self.handles) >= self.max_watches:
                raise OSError(errno.EMFILE, "Too many open files")

            if self._backend == "inotify":
                self._arm_inotify_watch(p)
                return
            if self._backend != "kqueue" or not HAS_KQUEUE:
                return

            open_flags = (
                getattr(os, "O_EVTONLY", os.O_RDONLY)
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                fd = os.open(p, open_flags)
            except OSError as e:
                if e.errno in (errno.EMFILE, errno.ENFILE):
                    raise OSError(errno.EMFILE, "Too many open files") from e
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
            if flags & VnodeFlags.NOTE_DELETE and hasattr(select, "KQ_NOTE_DELETE"):
                kq_fflags |= select.KQ_NOTE_DELETE
            if flags & VnodeFlags.NOTE_WRITE and hasattr(select, "KQ_NOTE_WRITE"):
                kq_fflags |= select.KQ_NOTE_WRITE
            if flags & VnodeFlags.NOTE_EXTEND and hasattr(select, "KQ_NOTE_EXTEND"):
                kq_fflags |= select.KQ_NOTE_EXTEND
            if flags & VnodeFlags.NOTE_ATTRIB and hasattr(select, "KQ_NOTE_ATTRIB"):
                kq_fflags |= select.KQ_NOTE_ATTRIB
            if flags & VnodeFlags.NOTE_RENAME and hasattr(select, "KQ_NOTE_RENAME"):
                kq_fflags |= select.KQ_NOTE_RENAME
            if flags & VnodeFlags.NOTE_REVOKE and hasattr(select, "KQ_NOTE_REVOKE"):
                kq_fflags |= select.KQ_NOTE_REVOKE
            if flags & VnodeFlags.NOTE_TRUNCATE:
                kq_fflags |= 0x00000080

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

    def _arm_inotify_watch(self, p: Path) -> None:
        """Register one path with the shared Linux inotify descriptor."""
        if self._inotify_fd < 0 or _INOTIFY_LIBC is None:
            return
        old_wd = self._inotify_path_to_wd.get(p)
        if old_wd is not None:
            try:
                _INOTIFY_LIBC.inotify_rm_watch(self._inotify_fd, old_wd)
            except Exception:
                pass
            self._inotify_wd_to_path.pop(old_wd, None)
            self._inotify_path_to_wd.pop(p, None)
            self.handles.pop(p, None)

        try:
            is_dir = p.is_dir()
        except OSError:
            return
        if is_dir:
            mask = (
                _IN_CREATE
                | _IN_DELETE
                | _IN_MOVED_FROM
                | _IN_MOVED_TO
                | _IN_ATTRIB
                | _IN_DELETE_SELF
                | _IN_MOVE_SELF
            )
        else:
            mask = _IN_MODIFY | _IN_CLOSE_WRITE | _IN_ATTRIB | _IN_DELETE_SELF | _IN_MOVE_SELF

        wd = _INOTIFY_LIBC.inotify_add_watch(
            self._inotify_fd,
            os.fsencode(p),
            ctypes.c_uint32(mask),
        )
        if wd < 0:
            err = ctypes.get_errno()
            if err in (errno.EMFILE, errno.ENFILE, errno.ENOSPC):
                raise OSError(errno.EMFILE, "Too many open files")
            return

        self._inotify_path_to_wd[p] = wd
        self._inotify_wd_to_path[wd] = p
        self.handles[p] = self._inotify_fd

    def _disarm_os_watch(self, p: Path) -> None:
        """Remove one native watch and release its OS handle when applicable."""
        with self._lock:
            if self._backend == "inotify":
                wd = self._inotify_path_to_wd.pop(p, None)
                if wd is not None:
                    self._inotify_wd_to_path.pop(wd, None)
                    if self._inotify_fd >= 0 and _INOTIFY_LIBC is not None:
                        try:
                            _INOTIFY_LIBC.inotify_rm_watch(self._inotify_fd, wd)
                        except Exception:
                            pass
                self.handles.pop(p, None)
                return
            fd = self.handles.pop(p, None)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def close(self) -> None:
        """Shut down the monitor and release all native file descriptors."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._close_event.set()
            backend = self._backend

            if self._inotify_wake_w >= 0:
                try:
                    os.write(self._inotify_wake_w, b"\x00")
                except OSError:
                    pass

            if backend == "kqueue":
                for fd in list(self.handles.values()):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            if backend == "kqueue" and self._queue is not None:
                try:
                    self._queue.close()
                except (OSError, ValueError):
                    pass
            elif backend == "inotify":
                if self._inotify_fd >= 0:
                    try:
                        os.close(self._inotify_fd)
                    except OSError:
                        pass
                for fd in (self._inotify_wake_r, self._inotify_wake_w):
                    if fd >= 0:
                        try:
                            os.close(fd)
                        except OSError:
                            pass

            self._inotify_fd = -1
            self._inotify_wake_r = -1
            self._inotify_wake_w = -1
            self._inotify_wd_to_path.clear()
            self._inotify_path_to_wd.clear()
            self._queue = None
            self._backend = None
            self.queue = None

            self.handles.clear()
            self.watches.clear()
            self._watched_dirs.clear()
            self._last_event_time.clear()
            self.subscribers.clear()

    def __enter__(self) -> VnodeWatch:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


KqueueWatcher = VnodeWatch
ReferenceKqueueWatcher = VnodeWatch

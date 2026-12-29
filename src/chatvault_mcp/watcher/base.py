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

"""Shared watcher contract and logic for every platform backend.

Backends (kqueue on macOS/BSD, inotify on Linux, Windows notifications, polling elsewhere) only
translate native file-system events into ``(path, VnodeFlags)`` pairs.
Everything else -- the watch registry, DB/WAL discovery in :meth:`rescan`,
debouncing, subscriber dispatch and the ``wait()`` template -- lives here
exactly once, so platform behaviour cannot drift apart.
"""
from __future__ import annotations

from abc import ABC
from dataclasses import dataclass
from enum import IntFlag
import errno
from fnmatch import fnmatch
import logging
import os
from pathlib import Path
import stat
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from chatvault_mcp.env import include_biz_messages

logger = logging.getLogger("chatvault_mcp.watcher")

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


DEFAULT_WATCH_FLAGS = (
    VnodeFlags.NOTE_WRITE
    | VnodeFlags.NOTE_EXTEND
    | VnodeFlags.NOTE_TRUNCATE
    | VnodeFlags.NOTE_ATTRIB
)

RESCAN_WATCH_FLAGS = DEFAULT_WATCH_FLAGS | VnodeFlags.NOTE_RENAME | VnodeFlags.NOTE_DELETE


@dataclass
class WatcherEvent:
    """Represents a monitored file-system change event."""

    path: Path
    flags: VnodeFlags
    timestamp: float
    seq: int = 0


# (changed, dir_changed, pending_events) returned by a backend wait.
CollectResult = Tuple[bool, bool, List[Tuple[Path, VnodeFlags]]]


class BaseWatcher(ABC):
    """
    Platform-independent file-system monitor for WeChat databases.

    Features:
    - Target registration with descriptor limit enforcement (simulates EMFILE).
    - Event loop subscription mechanism with callback dispatch.
    - Configurable temporal debouncing and coalescing of rapid writes.
    - Automatic reconnection / re-arming after file rotation/truncation.
    - Directory scanning for candidate WeChat DB & WAL files.

    Subclasses implement the native hooks: ``_open_backend``,
    ``_arm_os_watch``, ``_disarm_os_watch``, ``_collect_events`` and
    ``_close_backend``. Use :func:`chatvault_mcp.watcher.factory.create_watcher`
    to get the right backend for the current platform.
    """

    backend_name = "polling"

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
        # Path -> native handle (kqueue: OS fd; inotify: shared inotify fd).
        self.handles: Dict[Path, int] = {}
        self._watched_dirs: Set[Path] = set()
        self._cap_warned = False
        self.subscribers: List[Callable[[WatcherEvent], None]] = []
        self._last_event_time: Dict[Path, float] = {}
        self._event_seq = 0
        self._queue: Any = None
        self._backend: Optional[str] = None

        self._open_backend()
        self.queue = self._queue  # Legacy attribute access

        if self.base_dir and auto_rescan and self.base_dir.is_dir():
            try:
                self.rescan()
            except BaseException:
                self.close()
                raise

    # -- backend hooks (native backends override) -------------------------

    def _open_backend(self) -> None:
        """Open the native descriptor; leave ``_backend`` None if unavailable."""

    @property
    def _backend_available(self) -> bool:
        # A live native descriptor is the source of truth; backends clear
        # _queue when they degrade to polling.
        return self._queue is not None

    def _arm_os_watch(self, p: Path, flags: VnodeFlags) -> None:
        """Arm the native watch for one existing file or directory."""

    def _disarm_os_watch(self, p: Path) -> None:
        """Remove the native watch for *p*, if any."""
        with self._lock:
            self.handles.pop(p, None)

    def _handle_is_current(self, p: Path, handle: int) -> bool:
        """True when the armed watch still follows the file now at *p*."""
        return p in self.handles

    def _before_rescan(self) -> None:
        """Hook run at the start of rescan (e.g. arm a parent-dir watch)."""

    def _forget_path_state(self, p: Path) -> None:
        """Drop backend bookkeeping for a path leaving the registry."""

    def _collect_events(self, timeout: float) -> Optional[CollectResult]:
        """
        Wait up to *timeout* for native events.

        Returns ``(changed, dir_changed, pending_events)``, or ``None``
        when the backend is broken/unavailable and the caller should
        degrade to polling instead of spinning.
        """
        return None

    def _wake_backend(self) -> None:
        """Interrupt a blocked ``_collect_events`` during close()."""

    def _close_backend(self) -> None:
        """Release native descriptors. Called with the lock held."""

    # -- shared registry ---------------------------------------------------

    def watch_file(
        self,
        path: Union[str, Path],
        flags: VnodeFlags = DEFAULT_WATCH_FLAGS,
    ) -> None:
        """Register a file path for monitoring."""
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
            existing = p in self.watches
            old_flags = self.watches.get(p)
            if not existing and len(self.watches) >= self.max_watches:
                raise OSError(errno.EMFILE, "Too many open files")
            self.watches[p] = flags

            # Arm or re-arm the native watch when the target was replaced
            # (new inode at the same path) or the flags changed.
            if self._backend_available and p.exists():
                handle = self.handles.get(p)
                needs_arm = (
                    handle is None
                    or old_flags != flags
                    or not self._handle_is_current(p, handle)
                )
                if needs_arm:
                    if handle is not None:
                        self._disarm_os_watch(p)
                    try:
                        self._arm_os_watch(p, flags)
                    except BaseException:
                        if not existing:
                            self.watches.pop(p, None)
                            self._last_event_time.pop(p, None)
                        elif old_flags is not None:
                            self.watches[p] = old_flags
                        raise

    def add_watch(
        self,
        path: Union[str, Path],
        flags: VnodeFlags = DEFAULT_WATCH_FLAGS,
    ) -> None:
        """Alias for watch_file."""
        self.watch_file(path, flags)

    def unwatch_file(self, path: Union[str, Path]) -> None:
        """Deregister a monitored file path."""
        p = Path(path).resolve()
        with self._lock:
            self.watches.pop(p, None)
            self._last_event_time.pop(p, None)
            self._forget_path_state(p)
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
                    self._forget_path_state(p)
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

    def _db_patterns(self) -> Tuple[str, ...]:
        patterns = self.DB_PATTERNS
        if include_biz_messages():
            patterns += ("biz_message_[0-9]*.db", "biz_message_[0-9]*.db-wal")
        return patterns

    def _is_db_name(self, name: str) -> bool:
        return any(fnmatch(name, pattern) for pattern in self._db_patterns())

    def rescan(self) -> None:
        """Scan base directory (plus WeChat 4.x DB subdirs) for candidate DB/WAL files and arm watches."""
        with self._lock:
            if self._closed or not self.base_dir or self.base_dir.is_symlink() or not self.base_dir.is_dir():
                return

            self._before_rescan()

            # Purge watched paths that vanished or turned into symlinks
            for watched_p in list(self.watches.keys()):
                if watched_p == self.base_dir:
                    continue
                if watched_p.is_symlink() or not watched_p.exists():
                    self._disarm_os_watch(watched_p)
                    self._forget_path_state(watched_p)
                    self.watches.pop(watched_p, None)
                    self._last_event_time.pop(watched_p, None)
                    self._watched_dirs.discard(watched_p)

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
                for pattern in self._db_patterns():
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
                handle = self.handles.get(resolved)
                if handle is not None:
                    if self._handle_is_current(resolved, handle):
                        continue
                    # A same-name replacement has a new inode; the old watch
                    # would otherwise follow an unlinked file forever.
                    self._disarm_os_watch(resolved)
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
                    self.watch_file(resolved, RESCAN_WATCH_FLAGS)
                except OSError as exc:
                    if exc.errno in (errno.EMFILE, getattr(errno, "ENFILE", errno.EMFILE)):
                        if not self._cap_warned:
                            logger.warning("OS watch limit reached; relying on fallback polling")
                            self._cap_warned = True
                        break
                    raise
            else:
                self._cap_warned = False

            dir_set = set(dir_candidates)
            self._watched_dirs = {d for d in dir_set if d in self.watches}

    @property
    def is_event_driven(self) -> bool:
        """Return True when backed by an active native descriptor."""
        with self._lock:
            return not self._closed and self._backend_available

    def wait(self, timeout: float = 30.0) -> bool:
        """
        Wait for file-system changes through the native backend.
        Returns True if monitored database files changed, False on timeout.
        Without a native backend this sleeps (polling fallback) and
        returns False; close() interrupts the sleep promptly.
        """
        with self._lock:
            if self._closed:
                return False
            available = self._backend_available

        if not available:
            sleep_s = max(0.0, float(timeout))
            if sleep_s > 0.0:
                self._close_event.wait(sleep_s)
            return False

        result = self._collect_events(timeout)
        if result is None:
            return False
        changed, dir_changed, pending_events = result

        for path, ev_flags in pending_events:
            self.emit_event(path, ev_flags)

        with self._lock:
            if self._closed:
                return changed
            try:
                self.rescan()
            except OSError as exc:
                logger.warning("Watcher rescan error (%s)", type(exc).__name__)
            if dir_changed:
                # Directory events cover same-name replacement and deletion,
                # where the handle set may be unchanged.
                changed = True

        return changed

    def close(self) -> None:
        """Shut down the monitor and release all native descriptors."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._close_event.set()
            self._wake_backend()
            self._close_backend()
            self._queue = None
            self._backend = None
            self.queue = None
            self.handles.clear()
            self.watches.clear()
            self._watched_dirs.clear()
            self._last_event_time.clear()
            self.subscribers.clear()

    def __enter__(self) -> "BaseWatcher":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class PollingWatcher(BaseWatcher):
    """Fallback backend: no native descriptor; wait() sleeps, rescan() polls."""

    backend_name = "polling"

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

"""Linux inotify backend tests (via the platform factory)."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import chatvault_mcp.watcher.inotify_backend as watcher_module
from chatvault_mcp.watcher.base import PollingWatcher, VnodeFlags, WatcherEvent
from chatvault_mcp.watcher.factory import create_watcher
from chatvault_mcp.watcher.inotify_backend import HAS_INOTIFY, InotifyWatcher

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not HAS_INOTIFY,
    reason="Linux inotify backend is unavailable",
)


def _inotify_watch_ids(fd: int) -> set[int]:
    text = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="utf-8")
    return {
        int(line.split()[1].split(":", 1)[1])
        for line in text.splitlines()
        if line.startswith("inotify wd:")
    }


def test_inotify_watches_nested_wal_and_detects_atomic_replace(tmp_path: Path) -> None:
    db_storage = tmp_path / "db_storage"
    message_dir = db_storage / "message"
    message_dir.mkdir(parents=True)
    wal = message_dir / "message_0.db-wal"
    wal.write_bytes(b"initial")

    watcher = create_watcher(db_storage, debounce_interval_ms=0.0, auto_rescan=True)
    events: list[WatcherEvent] = []
    watcher.subscribe(lambda event: events.append(event))
    try:
        assert isinstance(watcher, InotifyWatcher)
        assert watcher._backend == "inotify"
        assert watcher.is_event_driven is True
        assert wal.resolve() in watcher.handles
        assert message_dir.resolve() in watcher._watched_dirs

        with wal.open("ab") as handle:
            handle.write(b"-frame")
        assert watcher.wait(timeout=2.0) is True
        assert any(event.path == wal.resolve() for event in events)

        db_file = message_dir / "message_0.db"
        db_file.write_bytes(b"v1")
        replacement = message_dir / "message_0.db.tmp"
        replacement.write_bytes(b"v2")
        os.replace(replacement, db_file)
        assert watcher.wait(timeout=2.0) is True
        assert db_file.resolve() in watcher.handles

        with db_file.open("ab") as handle:
            handle.write(b"-after-replace")
        assert watcher.wait(timeout=2.0) is True

        close_done = threading.Event()

        def _closer() -> None:
            time.sleep(0.05)
            watcher.close()
            close_done.set()

        thread = threading.Thread(target=_closer, daemon=True)
        thread.start()
        started = time.monotonic()
        assert watcher.wait(timeout=5.0) is False
        assert close_done.wait(timeout=1.0)
        assert time.monotonic() - started < 1.0
    finally:
        watcher.close()


def test_inotify_enforces_watch_cap_and_survives_delete(tmp_path: Path) -> None:
    files = [tmp_path / f"message_{i}.db" for i in range(4)]
    for path in files:
        path.write_bytes(b"db")

    watcher = create_watcher(tmp_path, max_watches=2, auto_rescan=True)
    try:
        assert len(watcher.watches) <= 2
        assert watcher._watched_dirs.issubset(watcher.watches.keys())
        watched = files[0].resolve()
        assert watched in watcher.handles
        watched.unlink()
        assert watcher.wait(timeout=2.0) is True
        assert watched not in watcher.watches
        assert watched not in watcher.handles
        assert files[1].resolve() in watcher.handles
        event = watcher.emit_event(files[2], VnodeFlags.NOTE_DELETE)
        assert event is not None
    finally:
        watcher.close()
    assert watcher.handles == {}
    assert watcher.is_event_driven is False


def test_inotify_move_self_removes_kernel_watch(tmp_path: Path) -> None:
    watched = tmp_path / "message_0.db"
    watched.write_bytes(b"db")
    watcher = create_watcher(tmp_path, debounce_interval_ms=0, auto_rescan=True)
    try:
        resolved = watched.resolve()
        wd = watcher._inotify_path_to_wd[resolved]
        assert wd in _inotify_watch_ids(watcher._inotify_fd)

        moved = tmp_path / "moved.db"
        watched.rename(moved)
        assert watcher.wait(timeout=2.0) is True
        assert wd not in _inotify_watch_ids(watcher._inotify_fd)
    finally:
        watcher.close()


def test_inotify_pipe_failure_closes_descriptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fd, write_fd = os.pipe()
    fake_lib = SimpleNamespace(inotify_init1=lambda _flags: read_fd)
    monkeypatch.setattr(watcher_module, "_INOTIFY_LIBC", fake_lib)

    def _fail_pipe() -> tuple[int, int]:
        raise OSError("pipe failed")

    monkeypatch.setattr(watcher_module.os, "pipe", _fail_pipe)
    try:
        watcher = create_watcher()
        assert isinstance(watcher, PollingWatcher)
        assert watcher._backend is None
        with pytest.raises(OSError):
            os.fstat(read_fd)
    finally:
        for fd in (read_fd, write_fd):
            try:
                os.close(fd)
            except OSError:
                pass


def test_inotify_replaced_open_database_keeps_watching_new_inode(tmp_path: Path) -> None:
    """Replacing a DB that is still open must re-arm the watch on the new inode."""
    message_dir = tmp_path / "message"
    message_dir.mkdir()
    db_file = message_dir / "message_0.db"
    db_file.write_bytes(b"v1")

    watcher = create_watcher(tmp_path, debounce_interval_ms=0, auto_rescan=True)
    held = db_file.open("rb")  # the client keeps the old inode open
    try:
        assert db_file.resolve() in watcher.handles
        replacement = message_dir / "message_0.db.tmp"
        replacement.write_bytes(b"v2-longer")
        os.replace(replacement, db_file)
        assert watcher.wait(timeout=2.0) is True

        with db_file.open("ab") as handle:
            handle.write(b"-after-replace")
        assert watcher.wait(timeout=2.0) is True
    finally:
        held.close()
        watcher.close()


def test_inotify_recreated_base_directory_is_watched_again(tmp_path: Path) -> None:
    """Deleting and recreating the watched base directory must not go silent."""
    import shutil

    base = tmp_path / "db_storage"
    message_dir = base / "message"
    message_dir.mkdir(parents=True)
    db_file = message_dir / "message_0.db"
    db_file.write_bytes(b"v1")

    watcher = create_watcher(base, debounce_interval_ms=0, auto_rescan=True)
    try:
        shutil.rmtree(base)
        assert watcher.wait(timeout=2.0) is True

        message_dir.mkdir(parents=True)
        db_file.write_bytes(b"v2")
        assert watcher.wait(timeout=2.0) is True
        assert db_file.resolve() in watcher.handles

        with db_file.open("ab") as handle:
            handle.write(b"-after-recreate")
        assert watcher.wait(timeout=2.0) is True
    finally:
        watcher.close()


def test_inotify_recreated_subdirectory_is_watched_again(tmp_path: Path) -> None:
    import shutil

    message_dir = tmp_path / "message"
    message_dir.mkdir()
    db_file = message_dir / "message_0.db"
    db_file.write_bytes(b"v1")

    watcher = create_watcher(tmp_path, debounce_interval_ms=0, auto_rescan=True)
    try:
        shutil.rmtree(message_dir)
        assert watcher.wait(timeout=2.0) is True

        message_dir.mkdir()
        db_file.write_bytes(b"v2")
        assert watcher.wait(timeout=2.0) is True

        with db_file.open("ab") as handle:
            handle.write(b"-after-recreate")
        assert watcher.wait(timeout=2.0) is True
    finally:
        watcher.close()


def test_inotify_wait_works_with_descriptor_above_fd_setsize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wait() must not use select(), which fails for fds >= FD_SETSIZE."""
    import select as select_module

    message_dir = tmp_path / "message"
    message_dir.mkdir()
    wal = message_dir / "message_0.db-wal"
    wal.write_bytes(b"initial")

    watcher = create_watcher(tmp_path, debounce_interval_ms=0, auto_rescan=True)
    try:
        # Move the inotify descriptor above FD_SETSIZE (1024).
        high_fd = 1500
        try:
            os.dup2(watcher._inotify_fd, high_fd)
        except OSError:
            pytest.skip("cannot allocate a descriptor above FD_SETSIZE")
        os.close(watcher._inotify_fd)
        watcher._inotify_fd = high_fd
        watcher._queue = high_fd
        watcher.queue = high_fd
        watcher.handles = {path: high_fd for path in watcher.handles}

        def _no_select(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("select() must not be used for inotify waits")

        monkeypatch.setattr(select_module, "select", _no_select)
        with wal.open("ab") as handle:
            handle.write(b"-frame")
        assert watcher.wait(timeout=2.0) is True
    finally:
        watcher.close()


def test_inotify_ignores_unrelated_files_and_sees_long_lived_writer(tmp_path: Path) -> None:
    message_dir = tmp_path / "message"
    message_dir.mkdir()
    wal = message_dir / "message_0.db-wal"
    wal.write_bytes(b"initial")

    watcher = create_watcher(tmp_path, debounce_interval_ms=0, auto_rescan=True)
    try:
        (message_dir / "unrelated.tmp").write_bytes(b"noise")
        assert watcher.wait(timeout=0.5) is False

        # A long-lived writer that never closes still produces IN_MODIFY.
        handle = wal.open("ab")
        try:
            handle.write(b"-frame")
            handle.flush()
            os.fsync(handle.fileno())
            assert watcher.wait(timeout=2.0) is True
        finally:
            handle.close()
    finally:
        watcher.close()

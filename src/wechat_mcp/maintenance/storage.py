# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Small regular cache files. Hold the directory while checking or publishing an entry."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from wechat_mcp.maintenance.common import MaintenanceError, require
from wechat_mcp.private_files import reject_path_symlinks

MAX_DATA = 65536


@dataclass(frozen=True)
class Entry:
    name: str
    device: int
    inode: int
    mode: int
    size: int
    modified: int
    changed: int
    sha256: str

    def content_identity(self) -> tuple:
        # Moving an inode within a directory changes ctime.
        return self.name, self.device, self.inode, self.mode, self.size, self.modified, self.sha256


def _owner(info: os.stat_result) -> bool:
    return (not hasattr(os, "geteuid") or info.st_uid == os.geteuid()) and not info.st_mode & 0o6022


@contextmanager
def directory(path: Path, *, exclusive: bool = False) -> Iterator[int]:
    """Never create a directory or a lock file while inspecting caches."""
    if os.name != "posix":
        raise MaintenanceError("unsupported")
    import fcntl

    checked = reject_path_symlinks(path)
    before = checked.lstat()
    require(stat.S_ISDIR(before.st_mode) and _owner(before), "protected")
    fd = os.open(checked, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        require(_owner(opened) and os.path.samestat(before, opened), "protected")
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MaintenanceError("busy") from None
        require(os.path.samestat(opened, reject_path_symlinks(path).lstat()), "cache_changed")
        yield fd
    finally:
        os.close(fd)


def read(fd: int, name: str, limit: int = MAX_DATA) -> tuple[Entry, bytes]:
    require(Path(name).name == name and name not in ("", ".", ".."), "protected")
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    require(
        stat.S_ISREG(info.st_mode) and _owner(info) and info.st_nlink == 1 and 0 < info.st_size <= limit, "protected"
    )
    file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(file, "rb") as stream:
        before = os.fstat(file)
        require(os.path.samestat(before, info) and before.st_ctime_ns == info.st_ctime_ns, "cache_changed")
        raw = stream.read(limit + 1)
        after = os.fstat(file)
        require(
            before.st_ctime_ns == after.st_ctime_ns and before.st_size == len(raw) and after.st_nlink == 1,
            "cache_changed",
        )
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        require(os.path.samestat(after, current) and after.st_ctime_ns == current.st_ctime_ns, "cache_changed")
    return Entry(
        name,
        info.st_dev,
        info.st_ino,
        info.st_mode,
        len(raw),
        info.st_mtime_ns,
        info.st_ctime_ns,
        hashlib.sha256(raw).hexdigest(),
    ), raw


def retire(fd: int, items: tuple[Entry, ...], *, replacement: str | None = None) -> None:
    """Claim names into an empty private subdirectory and check the moved inodes before unlink."""
    temp = ".cache-review-" + secrets.token_hex(16)
    os.mkdir(temp, 0o700, dir_fd=fd)
    staging = os.open(temp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    claimed = []
    try:
        try:
            for item in items:
                os.rename(item.name, item.name, src_dir_fd=fd, dst_dir_fd=staging)
                claimed.append(item)
            for item in items:
                moved = read(staging, item.name, item.size)[0]
                require(item.content_identity() == moved.content_identity(), "cache_changed")
            if replacement is not None:
                os.link(replacement, items[0].name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except (OSError, MaintenanceError) as exc:
            # Never overwrite a newer file if a concurrent writer recreated the name.
            for item in claimed:
                try:
                    os.link(item.name, item.name, src_dir_fd=staging, dst_dir_fd=fd, follow_symlinks=False)
                    os.unlink(item.name, dir_fd=staging)
                except OSError:
                    # Leave a conflict in the private staging directory. Continue restoring
                    # the other entries. The final rmdir reports any incomplete cleanup.
                    continue
            raise MaintenanceError("cache_changed") from exc
        for item in items:
            os.unlink(item.name, dir_fd=staging)
    except OSError:
        raise MaintenanceError("cleanup_incomplete") from None
    finally:
        os.close(staging)
        try:
            os.rmdir(temp, dir_fd=fd)
        except OSError:
            raise MaintenanceError("cleanup_incomplete") from None


def publish(fd: int, name: str, data: bytes, prior: Entry | None) -> None:
    """Replace only a previously checked cache value. Use a no-clobber link on first write."""
    require(0 < len(data) <= MAX_DATA and Path(name).name == name, "protected")
    tmp = ".wechat-cache-" + secrets.token_hex(16)
    handle = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if prior is not None:
            require(read(fd, name)[0] == prior, "cache_changed")
            retire(fd, (prior,), replacement=tmp)
        else:
            os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(tmp, dir_fd=fd)

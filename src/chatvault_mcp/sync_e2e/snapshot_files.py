# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Bounded, portable file trees for authenticated snapshots."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import unicodedata

from chatvault_mcp.private_files import reject_path_symlinks, windows_reserved_name
from chatvault_mcp.sync_e2e.crypto import SyncError

MAX_DATA = 128 * 1024 * 1024
MAX_ENTRIES = 20_000


def checked_path(path: Path) -> Path:
    return reject_path_symlinks(path.expanduser()).resolve()


def disjoint(left: Path, right: Path) -> None:
    # Treat case and Unicode aliases as overlapping even before mkdir on APFS.
    a, b = (_portable(str(path)) for path in (left, right))
    if Path(a).is_relative_to(b) or Path(b).is_relative_to(a):
        raise SyncError("Keep client state, relay, source and output directories separate.")


def _portable(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


def read_regular(path: Path, limit: int) -> bytes:
    """Do not chmod sources, follow links, or block on special files."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SyncError("Expected a regular file without links.")
    if info.st_size > limit:
        raise SyncError("Snapshot size limit exceeded.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise SyncError("File changed during read. Retry on a static copy.")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size or os.fstat(stream.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise SyncError("File changed during read. Retry on a static copy.")
    return data


@dataclass(frozen=True, repr=False)
class FileTree:
    # Directories have null size. All parents precede children in the manifest.
    entries: list[list]
    data: bytes

    def validate(self) -> None:
        if not isinstance(self.entries, list) or len(self.entries) > MAX_ENTRIES or len(self.data) > MAX_DATA:
            raise SyncError("Invalid snapshot or size limit exceeded.")
        names = set()
        directories = {""}
        total = 0
        for entry in self.entries:
            if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str):
                raise SyncError("Invalid snapshot entry.")
            name, size = entry
            parent, _, leaf = name.rpartition("/")
            if (
                name.startswith("/")
                or parent not in directories
                or _portable(name) in names
                or not leaf
                or leaf.endswith((" ", "."))
                or windows_reserved_name(leaf)
                or any(c in '<>:"\\|?*' or ord(c) < 32 for c in leaf)
                or name.count("/") >= 64
                or len(name.encode("utf-8")) > 4096
            ):
                raise SyncError("Unsafe, non-portable or duplicate snapshot path.")
            names.add(_portable(name))
            if size is None:
                directories.add(name)
            elif type(size) is int and size >= 0:
                total += size
            else:
                raise SyncError("Invalid snapshot file length.")
        if total != len(self.data):
            raise SyncError("Snapshot length mismatch.")

    @classmethod
    def capture(cls, root: Path) -> FileTree:
        root = checked_path(root)
        entries = []
        data = bytearray()

        def visit(directory: Path, depth: int) -> None:
            if depth >= 64:
                raise SyncError("Source directory nesting limit exceeded.")
            for path in sorted(directory.iterdir(), key=lambda item: item.name):
                if len(entries) >= MAX_ENTRIES:
                    raise SyncError("Too many snapshot entries.")
                name = path.relative_to(root).as_posix()
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode) or (os.name == "nt" and checked_path(path) != path):
                    raise SyncError("Source links are not supported.")
                if stat.S_ISDIR(mode):
                    entries.append([name, None])
                    visit(path, depth + 1)
                else:
                    raw = read_regular(path, MAX_DATA - len(data))
                    entries.append([name, len(raw)])
                    data.extend(raw)

        visit(root, 0)
        tree = cls(entries, bytes(data))
        tree.validate()
        return tree

    def restore(self, output: Path) -> None:
        with self.restoring(output):
            pass

    @contextmanager
    def restoring(self, output: Path) -> Iterator[None]:
        """Keep rollback active through the caller's checkpoint write."""
        self.validate()
        output = checked_path(output)
        try:
            output.mkdir(mode=0o700)
        except FileExistsError:
            raise SyncError("Output already exists. Choose a new directory.") from None
        created = [(output, output.lstat())]
        try:
            offset = 0
            for name, size in self.entries:
                target = reject_path_symlinks(output / name, check_leaf=False)
                if size is None:
                    target.mkdir(mode=0o700)
                    created.append((target, target.lstat()))
                    continue
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(target, flags, 0o600), "wb") as stream:
                    created.append((target, os.fstat(stream.fileno())))
                    stream.write(memoryview(self.data)[offset : offset + size])
                    stream.flush()
                    os.fsync(stream.fileno())
                offset += size
            yield
        except BaseException:
            # Never recursively delete items another writer added during a failed pull.
            incomplete = False
            for path, original in reversed(created):
                try:
                    reject_path_symlinks(path)
                    if not os.path.samestat(original, path.lstat()):
                        incomplete = True
                    elif stat.S_ISDIR(original.st_mode):
                        path.rmdir()
                    else:
                        path.unlink()
                except FileNotFoundError:
                    continue
                except OSError:
                    incomplete = True
            if incomplete:
                raise SyncError("Restore failed. Inspect remaining plaintext before retrying to a new directory.") from None
            raise

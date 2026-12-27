# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Bounded, portable file trees for authenticated snapshots."""

from __future__ import annotations

from dataclasses import dataclass
import ntpath
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import unicodedata

from chatvault_mcp.private_files import reject_path_symlinks
from chatvault_mcp.sync_e2e.crypto import SyncError

MAX_DATA = 128 * 1024 * 1024
MAX_ENTRIES = 20_000


def checked_path(path: Path) -> Path:
    path = reject_path_symlinks(path.expanduser())
    if os.name == "nt":
        for part in (*path.parents, path):
            if part.exists() and part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise SyncError("Reparse points are not supported.")
    return path.resolve()


def disjoint(left: Path, right: Path) -> None:
    # Treat case and Unicode aliases as overlapping even before mkdir on APFS.
    a, b = (_portable(str(path)) for path in (left, right))
    if Path(a).is_relative_to(b) or Path(b).is_relative_to(a):
        raise SyncError("Keep client state, relay, source and output directories separate.")


def _reserved(leaf: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(leaf)
    return PureWindowsPath(leaf).is_reserved()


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
                or _reserved(leaf)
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
        # Validate the entire authenticated input before claiming a fresh directory.
        self.validate()
        try:
            output.mkdir(mode=0o700)
        except FileExistsError:
            raise SyncError("Output already exists. Choose a new directory.") from None
        try:
            offset = 0
            for name, size in self.entries:
                target = output / name
                if size is None:
                    target.mkdir(mode=0o700)
                    continue
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(target, flags, 0o600), "wb") as stream:
                    stream.write(memoryview(self.data)[offset : offset + size])
                    stream.flush()
                    os.fsync(stream.fileno())
                offset += size
        except BaseException:
            shutil.rmtree(output)
            raise

# Copyright (C) 2026 wechat-mcp contributors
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

"""Publish local media without aliasing another source or an older version."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import shutil
import stat
from typing import BinaryIO

from wechat_mcp.private_files import cross_process_file_lock, private_output, reject_path_symlinks


class MediaScope:
    """Separate configured sources even when filenames, contents and output roots coincide."""

    def __init__(self, container: Path | None, snapshot: Path | None, account: str | None):
        paths = (os.fsencode(p.resolve()) if p is not None else b"" for p in (container, snapshot))
        self._source = hashlib.sha256(b"\x00".join((*paths, (account or "").encode()))).digest()

    def destination(self, directory: Path, name: str, *, version: str) -> Path:
        if not name or name in {".", ".."} or Path(name).name != name:
            raise ValueError("Invalid media filename")
        tag = hashlib.sha256(self._source + version.encode("ascii")).hexdigest()[:32]
        return reject_path_symlinks(directory / tag / name)


class ExportConflict(ValueError):
    """A published file does not match the requested private output."""


def publish_media(path: Path, payload: bytes | BinaryIO) -> None:
    """Reuse only a verified private file. Never overwrite an unrelated export."""
    source = io.BytesIO(payload) if isinstance(payload, bytes) else payload
    with cross_process_file_lock(path.parent / "publication"):
        reject_path_symlinks(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            try:
                with private_output(path, "wb", replace=False) as out:
                    shutil.copyfileobj(source, out)
                return
            except FileExistsError:
                # A publisher that does not share the lock won the race.
                source.seek(0)
                info = reject_path_symlinks(path).lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))
        ):
            raise ExportConflict("Conflicting media export")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as existing:
            if not os.path.samestat(info, os.fstat(existing.fileno())):
                raise ExportConflict("Media export changed")
            while chunk := source.read(65536):
                if existing.read(len(chunk)) != chunk:
                    raise ExportConflict("Conflicting media export")
            current = path.lstat()
            if (
                existing.read(1)
                or not os.path.samestat(info, current)
                or current.st_mtime_ns != info.st_mtime_ns
                or current.st_ctime_ns != info.st_ctime_ns
            ):
                raise ExportConflict("Media export changed")

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Transactions in an explicitly initialized private store, shared by profile tools."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from wechat_mcp.companion.profile import ConnectionProblem, checked_directory
from wechat_mcp.private_files import cross_process_file_lock, reject_path_symlinks


def file_id(path: Path) -> tuple[int, int]:
    reject_path_symlinks(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise ConnectionProblem("unsafe_sandbox_store")
    return info.st_dev, info.st_ino


@contextmanager
def transaction(path: Path, identity: tuple[int, int], *, write: bool = False) -> Iterator[sqlite3.Connection]:
    """Check the database and sidecars under an owner lock. Never create a missing database."""
    checked_directory(path.parent)
    with cross_process_file_lock(path):
        if file_id(path) != identity:
            raise ConnectionProblem("sandbox_changed")
        journal_present = False
        for ending in ("-wal", "-shm", "-journal"):
            try:
                file_id(path.with_name(path.name + ending))
                if ending == "-journal":
                    journal_present = True
            except FileNotFoundError:
                pass
        # A killed writer may leave a hot rollback journal. SQLite must recover it
        # before the first SELECT, even when that caller only wants to inspect progress.
        mode = "rw" if write or journal_present else "ro"
        with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA secure_delete=ON")
            else:
                db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            if file_id(path) != identity:
                raise ConnectionProblem("sandbox_changed")

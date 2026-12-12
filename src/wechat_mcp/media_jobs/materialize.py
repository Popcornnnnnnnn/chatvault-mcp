# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Owner-only, atomic directory publication with recovery of an interrupted private copy."""

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from wechat_mcp.companion.database import file_id
from wechat_mcp.companion.profile import ConnectionProblem, checked_directory
from wechat_mcp.media_jobs import artifacts
from wechat_mcp.media_jobs.store import Job, Store
from wechat_mcp.private_files import cross_process_file_lock


def _identity(path: Path) -> str:
    info = checked_directory(path).stat()
    return f"{info.st_dev}.{info.st_ino}"


def _recover(store: Store, job: Job, stage: Path) -> None:
    """Caller holds the destination lock. Never recursively remove a directory or follow a link."""
    with store.open(write=True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS saving(job TEXT PRIMARY KEY, identity TEXT NOT NULL)")
        row = db.execute("SELECT identity FROM saving WHERE job=?", (job.id,)).fetchone()
        if stage.is_symlink():
            raise ConnectionProblem("unrecognized_stage")
        if stage.exists():
            if not row or _identity(stage) != row["identity"]:
                raise ConnectionProblem("unrecognized_stage")
            allowed = {r[0] for r in db.execute("SELECT name FROM files WHERE job=? AND sha256 IS NOT NULL", (job.id,))}
            entries = list(stage.iterdir())
            for path in entries:
                if path.name not in allowed:
                    raise ConnectionProblem("unrecognized_stage")
                file_id(path)
            for path in entries:
                path.unlink()
            stage.rmdir()
        db.execute("DELETE FROM saving WHERE job=?", (job.id,))


@contextmanager
def destination(store: Store, job: Job) -> Iterator[tuple[Path, Path]]:
    if not re.fullmatch("media-[0-9a-f]{32}", job.id):
        raise ConnectionProblem("invalid_job")
    root = checked_directory(store.root)
    dest = root / job.id
    stage = root / (".export-" + job.id)
    with cross_process_file_lock(dest):
        _recover(store, job, stage)
        if dest.exists() or dest.is_symlink():
            raise ConnectionProblem("destination_exists")
        stage.mkdir(mode=0o700)
        identity = _identity(stage)
        try:
            with store.open(write=True) as db:
                db.execute("INSERT INTO saving VALUES(?,?)", (job.id, identity))
        except BaseException:
            stage.rmdir()
            raise
        try:
            yield stage, dest
            if _identity(stage) != identity or dest.exists() or dest.is_symlink():
                raise ConnectionProblem("destination_changed")
            os.rename(stage, dest)
        finally:
            _recover(store, job, stage)


def copy(store: Store, job: Job, stage: Path) -> int:
    count = offset = 0
    while True:
        page = store.describe(job.id, offset, 100)
        for row in page["items"]:
            if not row["available"]:
                continue
            name = row["name"]
            if not re.fullmatch("[a-z0-9-]+[.][a-z0-9]+", name):
                raise ConnectionProblem("invalid_artifact")
            with store.open() as db:
                source = artifacts.published(db, job.id, name)
                fd = os.open(stage / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as sink:
                    for block in artifacts.stream(db, source):
                        sink.write(block)
                    sink.flush()
                    os.fsync(sink.fileno())
            count += 1
        if not page["has_more"]:
            return count
        offset += len(page["items"])

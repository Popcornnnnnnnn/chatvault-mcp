# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Count rows in one explicitly selected sync output without opening WeChat's own database."""

from __future__ import annotations

from contextlib import closing, suppress
import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import time

from wechat_mcp.companion.database import file_id
from wechat_mcp.companion.profile import ConnectionProblem, checked_directory, private_bytes, write_json
from wechat_mcp.maintenance.common import MaintenanceError, document, require
from wechat_mcp.private_files import reject_path_symlinks

TOOL = "wechat_session_counts"
_SCHEMA = "wechat.session-counts.v1"
_LIMIT = 256 * 1024


def _source(path: Path) -> os.stat_result:
    # Only stat the source. Its file mode is controlled by the native client.
    info = reject_path_symlinks(path).lstat()
    require(
        stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1,
        "source_unavailable",
    )
    return info


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _check_environment() -> None:
    require(not any(k.startswith("WECHAT_EXCLUDED_") and v for k, v in os.environ.items()), "privacy_filter_required")
    require(
        not any(os.getenv(k) for k in ("WECHAT_CONFIG_FILE", "WECHAT_WXID", "WECHAT_DB_DIR", "WECHAT_DECRYPTED_DIR")),
        "ambiguous_source",
    )


def _wal(source: Path) -> os.stat_result | None:
    try:
        return _source(source.with_name("session.db-wal"))
    except FileNotFoundError:
        return None


def _latest(source: os.stat_result, wal: os.stat_result | None) -> int:
    return max(source.st_mtime_ns, wal.st_mtime_ns if wal and wal.st_size else 0)


def init_source(directory: Path, db_dir: Path) -> Path:
    """Prepare an empty private destination. Never discover an account or run a sync."""
    require(os.name == "posix", "unsupported_platform")
    _check_environment()
    require(db_dir.is_absolute() and db_dir.name == "db_storage", "invalid_source")
    root = checked_directory(db_dir)
    source = _source(checked_directory(root / "session") / "session.db")
    require(directory.is_absolute() and directory.name not in ("", ".."), "invalid_destination")
    target = checked_directory(directory.parent) / directory.name
    require(not target.is_relative_to(root.parent), "overlapping_paths")
    output = target / "decrypted" / "session"
    created = []
    try:
        for folder in (target, output.parent, output):
            folder.mkdir(mode=0o700)
            created.append(folder)
        dest = output.stat()
        # Even an explicit later use of this file by the legacy config resolver
        # must not select daily credentials, caches, archives or the send ledger.
        config = {
            "db_dir": str(root),
            "decrypted_dir": str(output.parent),
            "session_binding": [source.st_dev, source.st_ino, dest.st_dev, dest.st_ino],
            "keys_file": str(target / "keys.json"),
            "runtime_dir": str(target / "runtime"),
            "decoded_image_dir": str(target / "decoded_images"),
            "media_export_dir": str(target / "media_export"),
            "audio_export_dir": str(target / "decoded_audio"),
            "recall_archive_path": str(target / "recall-archive.sqlite"),
            "imported_archive_path": str(target / "imported-archive.sqlite"),
        }
        path = target / "source.json"
        write_json(path, config)
        return path
    except BaseException:
        for folder in reversed(created):
            with suppress(OSError):
                folder.rmdir()
        raise


def _authorize(action, table, column, database, origin):
    if origin is None:
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and column in {"count", "sum", "coalesce", "typeof"}:
            return sqlite3.SQLITE_OK
        if (
            action == sqlite3.SQLITE_READ
            and database == "main"
            and table == "SessionTable"
            and column in {"", "unread_count"}
        ):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _totals(snapshot: Path) -> dict:
    # Sync publishes a closed database by replacement. Immutable mode avoids
    # creating SQLite sidecars. A nonempty journal is rejected before opening.
    with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 2000)
        table = db.execute("PRAGMA main.table_list('SessionTable')").fetchone()
        require(table and table[:3] == ("main", "SessionTable", "table"), "unsupported_snapshot")
        fields = db.execute("PRAGMA main.table_xinfo('SessionTable')")
        require(any(row[1] == "unread_count" and row[6] == 0 for row in fields), "unsupported_snapshot")
        db.set_authorizer(_authorize)
        total, unread, messages, valid = db.execute(
            """SELECT COUNT(*), COUNT(CASE WHEN unread_count > 0 THEN 1 END),
                      COALESCE(SUM(unread_count), 0),
                      COUNT(CASE WHEN typeof(unread_count) = 'integer' AND unread_count >= 0 THEN 1 END)
               FROM SessionTable"""
        ).fetchone()
    require(valid == total and 0 <= unread <= messages < 2**53, "invalid_counts")
    return {"sessions": total, "unread_sessions": unread, "unread_messages": messages}


class SessionCounts:
    """Pin one config, source file and output folder for the lifetime of an owner process."""

    def __init__(self, config: Path):
        require(os.name == "posix", "unsupported_platform")
        self.config = config.absolute()
        raw = private_bytes(config, _LIMIT)
        self._digest = hashlib.sha256(raw).digest()
        data = document(raw, _LIMIT)
        for key in ("db_dir", "decrypted_dir"):
            require(isinstance(data.get(key), str) and Path(data[key]).is_absolute(), "explicit_paths_required")
        require(
            not data.get("privacy") and not any(k.startswith("excluded_") and v for k, v in data.items()),
            "privacy_filter_required",
        )
        root = checked_directory(Path(data["db_dir"]))
        require(root.name == "db_storage", "invalid_source")
        require(not data.get("wxid") or data["wxid"] == root.parent.name, "account_mismatch")
        self.source = checked_directory(root / "session") / "session.db"
        self.output = checked_directory(Path(data["decrypted_dir"]) / "session")
        self.snapshot = self.output / "session.db"
        require(not self.output.is_relative_to(root) and not root.is_relative_to(self.output), "overlapping_paths")
        self.lock = self.output / ".session.db.lock"
        self._identity = self._binding()
        self.pinned = "session_binding" in data
        if self.pinned:
            binding = data["session_binding"]
            require(
                isinstance(binding, list) and all(type(v) is int for v in binding) and tuple(binding) == self._identity,
                "binding_changed",
            )

    def _binding(self) -> tuple[int, ...]:
        require(hashlib.sha256(private_bytes(self.config, _LIMIT)).digest() == self._digest, "config_changed")
        _check_environment()
        folder = checked_directory(self.output).stat()
        source = _source(self.source)
        return source.st_dev, source.st_ino, folder.st_dev, folder.st_ino

    def check_observation_binding(self, binding: tuple[int, ...]) -> None:
        """Validate a separately supplied observation without opening snapshot contents."""
        require(self.pinned and binding == self._identity == self._binding(), "binding_changed")

    def _check(self) -> tuple:
        require(self._binding() == self._identity, "binding_changed")
        db = self.snapshot
        require(file_id(db) != self._identity[:2], "overlapping_paths")
        dest = db.lstat()
        state_path = self.output / "session.db.syncstate.json"
        state = document(private_bytes(state_path, 4096))
        receipt = state_path.lstat()
        names = ("src_dev", "src_ino", "src_size", "src_mtime_ns")
        require(all(type(state.get(k)) is int for k in names), "invalid_receipt")
        src = _source(self.source)
        require((state["src_dev"], state["src_ino"]) == (src.st_dev, src.st_ino), "snapshot_mismatch")
        require((state["src_size"], state["src_mtime_ns"]) == (src.st_size, src.st_mtime_ns), "snapshot_stale")
        require(dest.st_ctime_ns <= receipt.st_ctime_ns, "unpaired_snapshot")
        for suffix in ("-wal", "-journal"):
            try:
                sidecar = self.output / ("session.db" + suffix)
                file_id(sidecar)
                require(sidecar.lstat().st_size == 0, "snapshot_busy")
            except FileNotFoundError:
                pass
        wal = _wal(self.source)
        latest = _latest(src, wal)
        require(latest <= dest.st_mtime_ns <= time.time_ns(), "snapshot_stale")
        return _stamp(dest), _stamp(receipt), _stamp(src), _stamp(wal) if wal else None

    def _read(self) -> dict:
        import fcntl

        if self.pinned:
            require(self._binding() == self._identity, "binding_changed")
            if not any(self.output.iterdir()):
                updated = _latest(_source(self.source), _wal(self.source))
                require(0 < updated <= time.time_ns(), "source_unavailable")
                require(self._binding() == self._identity, "binding_changed")
                require(not any(self.output.iterdir()), "snapshot_changed")
                return {"state": "unavailable", "code": "awaiting_snapshot", "source_updated_at": updated // 10**9}

        # Use the sync writer's existing lock without creating or chmod'ing it.
        identity = file_id(self.lock)
        with os.fdopen(os.open(self.lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            require(os.path.samestat(os.fstat(lock.fileno()), self.lock.lstat()), "snapshot_changed")
            before = self._check()
            totals = _totals(self.snapshot)
            require(before == self._check() and file_id(self.lock) == identity, "snapshot_changed")
        return {"state": "observed", "snapshot_at": before[0][3] // 10**9, **totals}

    def read(self) -> dict:
        result = {"schema": _SCHEMA, "external_dispatch": False, "native_verified": False}
        try:
            return {**result, **self._read()}
        except MaintenanceError as error:
            code = error.code
        except BlockingIOError:
            code = "snapshot_busy"
        except (ConnectionProblem, OSError, ValueError, RuntimeError, sqlite3.Error):
            code = "snapshot_unavailable"
        return {**result, "state": "unavailable", "code": code}

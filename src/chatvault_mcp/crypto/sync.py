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

"""Database cataloging, snapshot isolation, 3-tier WAL checkpointing, and atomic sync."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import ctypes
import errno
import json
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
import time
import weakref
import zlib
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from chatvault_mcp.config import WeChatConfig, load_config
from chatvault_mcp.crypto.decrypt import (
    KEY_SZ,
    PAGE_SZ,
    RESERVE_SZ,
    SALT_SZ,
    SQLITE_HDR,
    _decrypt_page_raw,
    _verify_page_hmac_raw,
    decrypt_database,
    derive_mac_key,
    verify_page1_hmac,
)
from chatvault_mcp.crypto.kdf import derive_db_key_from_passphrase
from chatvault_mcp.env import include_biz_messages
from chatvault_mcp.platform.fs import (
    _clonefile_apfs as _clonefile_apfs,
    clone_or_copy,
    clone_snapshot_fd,
    safe_replace,
    suspend_replace_readers,
)
from chatvault_mcp.platform.secrets import load_saved_passphrase
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.private_files import (
    cross_process_file_lock,
    fsync_dir_best_effort,
    invoking_user_owner,
    open_private_input,
    private_output,
    restrict_existing_database,
)

logger = logging.getLogger("chatvault_mcp.crypto.sync")

_HEX_KEY_RE = re.compile(r"[0-9a-fA-F]{64}")
_CORE_MESSAGE_DB_RE = re.compile(r"^(?:message|biz_message)_[0-9]+\.db$")
_WAL_MAGIC_LE = 0x377F0682
_WAL_MAGIC_BE = 0x377F0683
_WAL_VERSION = 3007000
_WAL_HDR_STRUCT = struct.Struct(">IIIIIIII")
_WAL_FRAME_HDR_STRUCT = struct.Struct(">IIIIII")
_WAL_WORDS_LE = struct.Struct("<II")
_WAL_WORDS_BE = struct.Struct(">II")
_WAL_WORDS_LE_64 = struct.Struct("<" + "II" * 8)
_WAL_WORDS_BE_64 = struct.Struct(">" + "II" * 8)
_NOFOLLOW_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)
_SQLCIPHER_LIB_PATHS = (
    "/opt/homebrew/lib/libsqlcipher.dylib",
    "/usr/local/lib/libsqlcipher.dylib",
    "/opt/homebrew/opt/sqlcipher/lib/libsqlcipher.dylib",
    "/usr/local/opt/sqlcipher/lib/libsqlcipher.dylib",
    "/usr/lib/libsqlcipher.so",
    "/usr/lib/libsqlcipher.so.0",
    "/usr/lib/x86_64-linux-gnu/libsqlcipher.so.0",
    "/usr/lib/aarch64-linux-gnu/libsqlcipher.so.0",
)

_TARGET_LOCKS_GUARD = threading.Lock()
_TARGET_LOCKS: "weakref.WeakValueDictionary[Path, threading.Lock]" = weakref.WeakValueDictionary()
_KEY_MISMATCH_CALLBACK = threading.local()


def _get_target_lock(dst_path: Path) -> threading.Lock:
    resolved = dst_path.resolve()
    with _TARGET_LOCKS_GUARD:
        lock = _TARGET_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _TARGET_LOCKS[resolved] = lock
        return lock


def _stat_regular_nofollow(path: Path) -> Optional[os.stat_result]:
    """Lstat path and return stat_result only if it is a regular file (no symlink follow)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _stat_fingerprint(st: Optional[os.stat_result]) -> Optional[List[int]]:
    """Return a JSON-compatible [dev, ino, size, mtime_ns] fingerprint, or None if absent."""
    if st is None:
        return None
    return [int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns)]


def _read_regular_prefix(path: Path, nbytes: int) -> Optional[bytes]:
    """Safely open a regular file with O_NOFOLLOW | O_NONBLOCK and read up to nbytes."""
    try:
        fd = os.open(path, _NOFOLLOW_FLAGS)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            return f.read(nbytes)
    except OSError:
        return None


def _copy_regular_snapshot(src: Path, dst: Path) -> bool:
    """Safely copy regular file using O_NOFOLLOW | O_NONBLOCK + fstat(S_ISREG)."""
    try:
        fd = os.open(src, _NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as fin:
        st = os.fstat(fin.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing non-regular file: {src.name}")
        if clone_snapshot_fd(fin.fileno(), dst):
            return True
        out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(out_fd, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
    return True


def _redact_sync_error(exc: Exception, rel_path: str, src_path: Path, dst_path: Path) -> str:
    msg = str(exc) or type(exc).__name__
    for raw, repl in (
        (str(src_path), rel_path),
        (str(dst_path), f"decrypted/{rel_path}"),
        (str(src_path.parent), "<src>"),
        (str(dst_path.parent), "<dst>"),
    ):
        if raw:
            msg = msg.replace(raw, repl)
    return redact_sensitive(msg)


def _coerce_sync_key(key: Union[str, bytes]) -> Optional[Tuple[bytes, str]]:
    if isinstance(key, str):
        if not _HEX_KEY_RE.fullmatch(key):
            return None
        return bytes.fromhex(key), key
    if isinstance(key, (bytes, bytearray)):
        key_bytes = bytes(key)
        if len(key_bytes) != KEY_SZ:
            return None
        return key_bytes, key_bytes.hex()
    return None


class DatabaseCategory(str, Enum):
    CORE_SESSION = "session"
    CORE_CONTACT = "contact"
    CORE_MESSAGE = "message"
    MEDIA = "media"
    AUXILIARY = "auxiliary"


CORE_QUERY_CATEGORIES: Tuple[DatabaseCategory, ...] = (
    DatabaseCategory.CORE_SESSION,
    DatabaseCategory.CORE_CONTACT,
    DatabaseCategory.CORE_MESSAGE,
)


class SyncStatus(str, Enum):
    SYNCED = "synced"
    UP_TO_DATE = "up-to-date"
    SKIPPED_NO_SRC = "skip(no src)"
    SKIPPED_NO_KEY = "skip(no key)"
    FAILED = "failed"


@dataclass
class DatabaseEntry:
    rel_path: str                 # e.g. "message/message_0.db"
    abs_path: Path
    category: DatabaseCategory
    is_encrypted: bool
    has_wal: bool
    wal_size: int
    mtime: float
    wal_mtime: float
    mtime_ns: int = 0
    wal_mtime_ns: int = 0


_BUSY_DELAYS = (3.0, 6.0, 12.0, 30.0)
DEFAULT_WATCH_INTERVAL = 5.0 if os.name == "nt" else 15.0


@dataclass
class SyncResult:
    rel_path: str
    status: SyncStatus
    duration_ms: float = 0.0
    error: Optional[str] = None
    source_busy: bool = False


@dataclass
class SyncSummary:
    total: int = 0
    synced: int = 0
    up_to_date: int = 0
    skipped: int = 0
    failed: int = 0
    results: List[SyncResult] = field(default_factory=list)
    source_busy: int = 0
    using_previous_snapshot: int = 0


def is_sqlite_plaintext(path: Path) -> bool:
    """Check if file starts with standard SQLite format header without following symlinks."""
    try:
        fd = os.open(path, _NOFOLLOW_FLAGS)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size < 16:
                return False
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _is_core_message(filename: str) -> bool:
    return bool(_CORE_MESSAGE_DB_RE.fullmatch(filename)) and (
        not filename.startswith("biz_") or include_biz_messages()
    )


def _classify_database(rel_path: str, filename: str) -> DatabaseCategory:
    if rel_path == "session/session.db":
        return DatabaseCategory.CORE_SESSION
    if rel_path == "contact/contact.db":
        return DatabaseCategory.CORE_CONTACT
    if rel_path.startswith("message/"):
        if _is_core_message(filename):
            return DatabaseCategory.CORE_MESSAGE
        if "media_" in filename or "biz_message_" in filename:
            return DatabaseCategory.MEDIA
    return DatabaseCategory.AUXILIARY


def _build_database_entry(
    rel_path: str,
    abs_path: Path,
    category: DatabaseCategory,
    src_stat: os.stat_result,
) -> DatabaseEntry:
    wal_p = Path(str(abs_path) + "-wal")
    wal_st = _stat_regular_nofollow(wal_p)
    return DatabaseEntry(
        rel_path=rel_path,
        abs_path=abs_path,
        category=category,
        is_encrypted=not is_sqlite_plaintext(abs_path),
        has_wal=wal_st is not None,
        wal_size=wal_st.st_size if wal_st is not None else 0,
        mtime=src_stat.st_mtime,
        wal_mtime=wal_st.st_mtime if wal_st is not None else 0.0,
        mtime_ns=int(src_stat.st_mtime_ns),
        wal_mtime_ns=int(wal_st.st_mtime_ns) if wal_st is not None else 0,
    )


class DatabaseCatalog:
    """Catalogs all databases in WeChat db_storage."""

    def __init__(self, db_dir: Path):
        self.db_dir = Path(db_dir).resolve()

    def scan(self) -> Dict[str, DatabaseEntry]:
        """Scan db_dir and return map of rel_path -> DatabaseEntry."""
        entries: Dict[str, DatabaseEntry] = {}
        if not self.db_dir.is_dir():
            return entries

        for root, _, files in os.walk(self.db_dir):
            for f in sorted(files):
                if not f.endswith(".db"):
                    continue

                abs_p = Path(root) / f
                try:
                    rel_p = abs_p.relative_to(self.db_dir).as_posix()
                except ValueError:
                    continue

                st = _stat_regular_nofollow(abs_p)
                if st is None:
                    continue

                cat = _classify_database(rel_p, f)
                entries[rel_p] = _build_database_entry(rel_p, abs_p, cat, st)
        return entries


def _wal_checksum_bytes(
    data: Union[bytes, memoryview],
    little_endian_words: bool,
    s0: int = 0,
    s1: int = 0,
) -> Tuple[int, int]:
    """Compute SQLite walChecksumBytes over an 8-byte-aligned buffer."""
    if len(data) >= 64 and len(data) % 64 == 0:
        unpack64 = _WAL_WORDS_LE_64 if little_endian_words else _WAL_WORDS_BE_64
        for (
            w0, w1, w2, w3, w4, w5, w6, w7,
            w8, w9, w10, w11, w12, w13, w14, w15,
        ) in unpack64.iter_unpack(data):
            s0 = (s0 + w0 + s1) & 0xFFFFFFFF
            s1 = (s1 + w1 + s0) & 0xFFFFFFFF
            s0 = (s0 + w2 + s1) & 0xFFFFFFFF
            s1 = (s1 + w3 + s0) & 0xFFFFFFFF
            s0 = (s0 + w4 + s1) & 0xFFFFFFFF
            s1 = (s1 + w5 + s0) & 0xFFFFFFFF
            s0 = (s0 + w6 + s1) & 0xFFFFFFFF
            s1 = (s1 + w7 + s0) & 0xFFFFFFFF
            s0 = (s0 + w8 + s1) & 0xFFFFFFFF
            s1 = (s1 + w9 + s0) & 0xFFFFFFFF
            s0 = (s0 + w10 + s1) & 0xFFFFFFFF
            s1 = (s1 + w11 + s0) & 0xFFFFFFFF
            s0 = (s0 + w12 + s1) & 0xFFFFFFFF
            s1 = (s1 + w13 + s0) & 0xFFFFFFFF
            s0 = (s0 + w14 + s1) & 0xFFFFFFFF
            s1 = (s1 + w15 + s0) & 0xFFFFFFFF
        return s0, s1
    unpacker = _WAL_WORDS_LE if little_endian_words else _WAL_WORDS_BE
    for w0, w1 in unpacker.iter_unpack(data):
        s0 = (s0 + w0 + s1) & 0xFFFFFFFF
        s1 = (s1 + w1 + s0) & 0xFFFFFFFF
    return s0, s1


def parse_committed_wal_frames(
    wal_path: Path,
    page_size: Optional[int] = None,
    *,
    previous_commit: Optional[dict] = None,
) -> Tuple[Dict[int, bytes], int]:
    """Validate SQLite WAL header & frames and return (committed_pages, committed_db_size)."""
    if wal_path.is_symlink():
        raise ValueError(f"Refusing symlink WAL file: {wal_path.name}")
    try:
        fd = os.open(wal_path, _NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return {}, 0
    except OSError as exc:
        raise ValueError(f"Cannot safely open WAL file {wal_path.name}: {exc}") from exc

    with os.fdopen(fd, "rb", buffering=1024 * 1024) as f_wal:
        st = os.fstat(f_wal.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing non-regular WAL file: {wal_path.name}")
        if st.st_size < 32:
            return {}, 0
        hdr = f_wal.read(32)
        if len(hdr) < 32:
            return {}, 0

        magic, version, hdr_page_size, _seq, hdr_salt1, hdr_salt2, hdr_cksum1, hdr_cksum2 = (
            _WAL_HDR_STRUCT.unpack(hdr)
        )
        if magic == _WAL_MAGIC_LE:
            le_words = True
        elif magic == _WAL_MAGIC_BE:
            le_words = False
        else:
            raise ValueError(f"Invalid WAL magic: {hex(magic)}")

        if version != _WAL_VERSION:
            raise ValueError(f"Unsupported WAL version: {version}")

        if not (512 <= hdr_page_size <= 65536 and (hdr_page_size & (hdr_page_size - 1)) == 0):
            raise ValueError(f"Invalid WAL page_size: {hdr_page_size}")

        if page_size is not None and hdr_page_size != page_size:
            raise ValueError(f"WAL page_size {hdr_page_size} != expected {page_size}")

        calc_hdr_cksum = _wal_checksum_bytes(hdr[:24], le_words)
        if calc_hdr_cksum != (hdr_cksum1, hdr_cksum2):
            raise ValueError("Invalid WAL header checksum")

        s0, s1 = hdr_cksum1, hdr_cksum2
        hdr_salt = (hdr_salt1, hdr_salt2)
        frame_len = 24 + hdr_page_size
        pending: Dict[int, bytes] = {}
        committed_pages: Dict[int, bytes] = {}
        committed_db_size = 0

        frame_number = 0
        while True:
            frame = f_wal.read(frame_len)
            if len(frame) < frame_len:
                break

            pgno, db_size, f_salt1, f_salt2, f_cksum1, f_cksum2 = _WAL_FRAME_HDR_STRUCT.unpack(
                frame[:24]
            )
            if pgno == 0:
                break
            if (f_salt1, f_salt2) != hdr_salt:
                break

            s0, s1 = _wal_checksum_bytes(frame[:8], le_words, s0, s1)
            s0, s1 = _wal_checksum_bytes(memoryview(frame)[24:frame_len], le_words, s0, s1)
            if (s0, s1) != (f_cksum1, f_cksum2):
                break

            # A reused WAL can have the same salts and length but different
            # history. Require the published commit in the validated prefix.
            frame_number += 1
            if previous_commit is not None and frame_number == previous_commit["frames"]:
                if not db_size or previous_commit != _wal_tip(frame_number, frame[:24], memoryview(frame)[24:]):
                    raise ValueError("Previous WAL commit was replaced")
                previous_commit = None

            pending[pgno] = frame[24:frame_len]
            if db_size > 0:
                committed_pages.update(pending)
                pending.clear()
                committed_db_size = db_size

    if previous_commit is not None:
        raise ValueError("Previous WAL commit was not reached")
    if committed_db_size <= 0:
        return {}, 0

    filtered = {p: d for p, d in committed_pages.items() if 1 <= p <= committed_db_size}
    return filtered, committed_db_size


def checkpoint_wal_cli(sqlcipher_bin: Path, snap_db: Path, key_hex: str, timeout: int = 60) -> bool:
    """Tier 1: Checkpoint WAL using sqlcipher CLI executable."""
    if not isinstance(key_hex, str) or not _HEX_KEY_RE.fullmatch(key_hex):
        logger.warning("Refusing sqlcipher CLI checkpoint with non-hex key")
        return False
    commands = f"""PRAGMA key = "x'{key_hex}'";
PRAGMA wal_checkpoint(TRUNCATE);
"""
    res = subprocess.run(
        [str(sqlcipher_bin), "-batch", "-bail", str(snap_db)],
        input=commands,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        if isinstance(res.stderr, str) and "database or disk is full" in res.stderr.lower():
            raise OSError(errno.ENOSPC, "Disk full during WAL checkpoint")
        return False
    stdout = res.stdout if isinstance(res.stdout, str) else ""
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line.lower() == "ok":
            continue
        if line.lower().startswith("error"):
            return False
        parts = [p.strip() for p in re.split(r"[|,]", line)]
        if parts and parts[0].lstrip("-").isdigit() and int(parts[0]) != 0:
            return False
    return True


def checkpoint_wal_ctypes(snap_db: Path, key_bytes: bytes) -> bool:
    """Tier 2: Checkpoint WAL by dynamically loading libsqlcipher from trusted absolute paths."""
    if not isinstance(key_bytes, (bytes, bytearray)) or len(key_bytes) != KEY_SZ:
        return False
    lib = None
    for lib_path in _SQLCIPHER_LIB_PATHS:
        candidate = Path(lib_path)
        if not candidate.is_absolute() or not candidate.is_file():
            continue
        try:
            lib = ctypes.CDLL(str(candidate))
            break
        except OSError:
            continue
    if not lib:
        return False

    lib.sqlite3_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.sqlite3_open.restype = ctypes.c_int
    lib.sqlite3_key.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.sqlite3_key.restype = ctypes.c_int
    lib.sqlite3_exec.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    lib.sqlite3_exec.restype = ctypes.c_int
    lib.sqlite3_close.argtypes = [ctypes.c_void_p]
    lib.sqlite3_close.restype = ctypes.c_int
    lib.sqlite3_free.argtypes = [ctypes.c_void_p]
    lib.sqlite3_free.restype = None

    db_ptr = ctypes.c_void_p()
    errmsg = ctypes.c_void_p()
    try:
        if lib.sqlite3_open(str(snap_db).encode("utf-8"), ctypes.byref(db_ptr)) != 0:
            return False
        raw_key_spec = f"x'{bytes(key_bytes).hex()}'".encode("ascii")
        if lib.sqlite3_key(db_ptr, raw_key_spec, len(raw_key_spec)) != 0:
            return False
        rc = lib.sqlite3_exec(
            db_ptr,
            b"PRAGMA wal_checkpoint(TRUNCATE);",
            None,
            None,
            ctypes.byref(errmsg),
        )
        if rc == 13:  # SQLITE_FULL
            raise OSError(errno.ENOSPC, "Disk full during WAL checkpoint")
        return rc == 0
    finally:
        if errmsg.value:
            lib.sqlite3_free(errmsg)
        if db_ptr.value:
            lib.sqlite3_close(db_ptr)


def _wal_empty(path: Path) -> bool:
    """TRUNCATE must actually drain the WAL, even when sqlite3_exec returned SQLITE_OK."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == 0


def checkpoint_wal_pure_python(snap_db: Path, snap_wal: Path, page_size: int = 4096) -> bool:
    """Tier 3: Pure-Python SQLite WAL frame replayer (zero external binary dependencies)."""
    if _wal_empty(snap_wal):
        return True
    try:
        committed_pages, committed_db_size = parse_committed_wal_frames(snap_wal, page_size=page_size)
        if committed_db_size > 0:
            with open(snap_db, "r+b") as f_db:
                for pgno, page_data in sorted(committed_pages.items()):
                    f_db.seek((pgno - 1) * page_size)
                    f_db.write(page_data)
                f_db.truncate(committed_db_size * page_size)
                f_db.flush()
                os.fsync(f_db.fileno())

        # Truncate WAL file to 0 bytes
        with open(snap_wal, "wb") as f_wal:
            f_wal.truncate(0)
        return True
    except Exception as e:
        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
            raise
        logger.warning("Pure-Python WAL replay failed: %s", e)
        return False


def checkpoint_wal(
    snap_db: Path,
    snap_wal: Path,
    key: Union[str, bytes],
    sqlcipher_bin: Optional[Path] = None,
) -> bool:
    """Execute WAL checkpoint using the highest available tier."""
    if _wal_empty(snap_wal):
        return True

    coerced = _coerce_sync_key(key)
    if coerced is None:
        logger.warning("Invalid key passed to checkpoint_wal")
        return False
    key_bytes, key_hex = coerced

    # Tier 1: CLI
    if sqlcipher_bin and sqlcipher_bin.is_file():
        try:
            if checkpoint_wal_cli(sqlcipher_bin, snap_db, key_hex):
                return _wal_empty(snap_wal)
        except Exception as e:
            if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                raise
            logger.debug("CLI checkpoint failed, falling back: %s", e)

    # Tier 2: ctypes
    try:
        if checkpoint_wal_ctypes(snap_db, key_bytes):
            return _wal_empty(snap_wal)
    except Exception as e:
        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
            raise
        logger.debug("ctypes checkpoint failed, falling back: %s", e)

    # Tier 3: Pure-Python
    return checkpoint_wal_pure_python(snap_db, snap_wal)


class _SnapshotChanged(RuntimeError):
    """The source changed while copying the database and WAL."""


@dataclass(frozen=True)
class _WalState:
    stat: Optional[os.stat_result]
    salt: bytes = b""
    occupied: int = 0
    tip: Optional[dict] = None

    def extends(self, prior: "_WalState") -> bool:
        """Only an unchanged generation or append can cover a pre-copy base."""
        if self.stat is None or prior.stat is None:
            return self.stat is prior.stat
        return (
            self.stat.st_dev == prior.stat.st_dev
            and self.stat.st_ino == prior.stat.st_ino
            and self.salt == prior.salt
            and self.stat.st_size >= prior.stat.st_size
            and bool(self.stat.st_size) == bool(prior.stat.st_size)
            and self.occupied >= prior.occupied
            and bool(self.occupied) == bool(prior.occupied)
            and (prior.tip is None or self.tip == prior.tip or (
                self.tip is not None and self.tip["frames"] > prior.tip["frames"]
            ))
        )


def _wal_tip(
    frames: int, header: bytes, body: bytes | memoryview, first_header: bytes = b""
) -> dict:
    return {
        "salt": header[8:16].hex(),
        "frames": frames,
        "first_checksum": first_header[16:].hex() if first_header else "",
        "checksum": header[16:].hex(),
        "crc": zlib.crc32(body),
    }


def _inspect_wal(path: Path) -> _WalState:
    """Probe generation and commit boundary, leaving checksum validation to replay."""
    stride = PAGE_SZ + 24
    if path.is_symlink():
        raise OSError("Refusing symlink WAL")
    try:
        fd = os.open(path, _NOFOLLOW_FLAGS)
    except FileNotFoundError:
        return _WalState(None)
    with os.fdopen(fd, "rb", buffering=0) as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Refusing non-regular WAL")
        if st.st_size < 32:
            return _WalState(st)
        header = f.read(32)
        if len(header) != 32:
            raise _SnapshotChanged("WAL header changed")
        salt = header[16:24]

        def frame_header(index: int) -> bytes:
            f.seek(32 + index * stride)
            frame = f.read(24)
            if len(frame) != 24:
                raise _SnapshotChanged("WAL truncated during probe")
            return frame

        # Find the occupied prefix without scanning a preallocated file.
        lo, hi = 0, (st.st_size - 32) // stride
        last = b""
        while lo < hi:
            mid = (lo + hi) // 2
            frame = frame_header(mid)
            if frame[:4] != bytes(4) and frame[8:16] == salt:
                last = frame
                lo = mid + 1
            else:
                hi = mid
        # After a rollback, a short commit can overwrite the start of the
        # spill while leaving its physical end and timestamp unchanged.
        occupied = lo
        while lo and last[4:8] == bytes(4):
            lo -= 1
            if lo:
                last = frame_header(lo - 1)
        if not lo:
            return _WalState(st, salt, occupied)
        first_header = frame_header(0)
        f.seek(32 + (lo - 1) * stride + 24)
        body = f.read(PAGE_SZ)
        if len(body) != PAGE_SZ:
            raise _SnapshotChanged("WAL truncated during probe")
        return _WalState(st, salt, occupied, _wal_tip(lo, last, body, first_header))


def _base_changed(path: Path, before: os.stat_result) -> bool:
    after = _stat_regular_nofollow(path)
    return (
        after is None
        or _stat_fingerprint(after) != _stat_fingerprint(before)
        or after.st_ctime_ns != before.st_ctime_ns
    )


def _capture_wal(src: Path, snap: Path, before: _WalState) -> None:
    copied = _copy_regular_snapshot(src, snap)
    after = _inspect_wal(src)
    clone = _inspect_wal(snap)
    if (
        copied != (before.stat is not None)
        or _stat_fingerprint(before.stat) != _stat_fingerprint(after.stat)
        or not (before.salt == after.salt == clone.salt)
        or not (before.occupied == after.occupied == clone.occupied)
        or not (before.tip == after.tip == clone.tip)
    ):
        raise _SnapshotChanged("WAL changed during copy")


def _sidecars(dst: Path) -> List[Path]:
    return [Path(str(dst) + suffix) for suffix in ("-wal", "-shm", "-journal")]


def _publish(staged: Path, dst: Path) -> None:
    # The cache is read-only to consumers. Its main file is independently
    # complete, so detach obsolete journals BEFORE the atomic replacement.
    # A sharing violation leaves the old main file in place.
    if dst.is_symlink() or _syncstate_path(dst).is_symlink():
        raise OSError("Refusing symlink destination")
    with suspend_replace_readers(dst):
        for side in _sidecars(dst):
            if side.is_symlink():
                raise OSError("Refusing symlink sidecar")
            side.unlink(missing_ok=True)
        safe_replace(staged, dst)
    fsync_dir_best_effort(dst.parent)
    # A crash between renames is detected by dst_fp.
    safe_replace(_syncstate_path(staged), _syncstate_path(dst))
    fsync_dir_best_effort(dst.parent)


def _matching_syncstate(
    dst_path: Path, dst_st: os.stat_result, src_path: Path, src_st: Optional[os.stat_result],
) -> Optional[Dict[str, Any]]:
    """Only reuse the exact publication paired with this base, even after an interrupted replace."""
    if src_st is None:
        return None
    try:
        with open_private_input(_syncstate_path(dst_path), require_owner=True) as f:
            state = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    if (
        not isinstance(state, dict)
        or state.get("dst_fp") != _stat_fingerprint(dst_st)
        or state.get("src_dev") != src_st.st_dev
        or state.get("src_ino") != src_st.st_ino
        or state.get("src_size") != src_st.st_size
        or state.get("src_mtime_ns") != src_st.st_mtime_ns
        or "wal_fp" not in state
        or "wal_tip" not in state
        or any(os.path.lexists(side) for side in _sidecars(dst_path))
    ):
        return None
    salt = _read_regular_prefix(src_path, SALT_SZ)
    if not salt or len(salt) != SALT_SZ or state.get("page1_salt_hex") != salt.hex():
        return None
    return state


def is_stale(src: Union[DatabaseEntry, Path], dst_path: Path) -> bool:
    """Check if source database or its WAL has newer writes than the decrypted file."""
    try:
        dst_st = os.lstat(dst_path)
    except OSError:
        return True

    if os.path.lexists(_stage_path(dst_path)):
        return True
    if not stat.S_ISREG(dst_st.st_mode) or dst_st.st_size < PAGE_SZ or dst_st.st_size % PAGE_SZ != 0:
        return True

    try:
        # A commit after snapshot capture can predate publication. Compare what
        # was copied, not the time at which decryption happened to finish.
        state_path = _syncstate_path(dst_path)
        if (isinstance(src, DatabaseEntry) and src.is_encrypted) or os.path.lexists(state_path):
            path = src.abs_path if isinstance(src, DatabaseEntry) else src
            state = _matching_syncstate(dst_path, dst_st, path, _stat_regular_nofollow(path))
            if state is None:
                return True
            wal_path = Path(str(path) + "-wal")
            wal = _inspect_wal(wal_path)
            if state["wal_tip"] != wal.tip:
                return True
            if wal.tip is not None and wal.stat is not None:
                if state["wal_fp"] != _stat_fingerprint(wal.stat):
                    return True
                if state.get("wal_ctime_ns") != int(wal.stat.st_ctime_ns):
                    return True
            return False

        dst_mtime = dst_st.st_mtime
        dst_mtime_ns = dst_st.st_mtime_ns
        if isinstance(src, DatabaseEntry):
            if src.mtime_ns > 0:
                if src.mtime_ns > dst_mtime_ns:
                    return True
                if src.has_wal and src.wal_size > 0 and src.wal_mtime_ns > dst_mtime_ns:
                    return True
            else:
                if src.mtime > dst_mtime:
                    return True
                if src.has_wal and src.wal_size > 0 and src.wal_mtime > dst_mtime:
                    return True
        else:
            src_st = os.lstat(src)
            if not stat.S_ISREG(src_st.st_mode):
                return True
            if src_st.st_mtime_ns > dst_mtime_ns:
                return True
            wal_p = Path(str(src) + "-wal")
            try:
                wal_st = os.lstat(wal_p)
                if not stat.S_ISREG(wal_st.st_mode):
                    return True
                if wal_st.st_size > 0 and wal_st.st_mtime_ns > dst_mtime_ns:
                    return True
            except FileNotFoundError:
                pass
            except OSError:
                return True
    except (OSError, _SnapshotChanged):
        return True
    return False


_cross_process_lock = cross_process_file_lock


def _syncstate_path(dst_path: Path) -> Path:
    return Path(str(dst_path) + ".syncstate.json")


def _write_syncstate(
    dst_path: Path,
    src_stat: os.stat_result,
    page1_salt: bytes,
    page_size: int = PAGE_SZ,
    reserve: int = RESERVE_SZ,
    *,
    wal_stat: Optional[os.stat_result] = None,
    wal_tip: Optional[dict] = None,
) -> None:
    payload = {
        "dst_fp": _stat_fingerprint(dst_path.lstat()),
        "wal_fp": _stat_fingerprint(wal_stat) if wal_tip else None,
        "wal_ctime_ns": int(wal_stat.st_ctime_ns) if wal_tip and wal_stat is not None else None,
        "wal_tip": wal_tip,
        "src_dev": int(src_stat.st_dev),
        "src_ino": int(src_stat.st_ino),
        "src_size": int(src_stat.st_size),
        "src_mtime_ns": int(src_stat.st_mtime_ns),
        "page1_salt_hex": page1_salt.hex(),
        "page_size": int(page_size),
        "reserve": int(reserve),
    }
    with private_output(_syncstate_path(dst_path), "w") as out:
        json.dump(payload, out)


def _stage_path(dst: Path) -> Path:
    return dst.parent / f".wxmcp_sync_{dst.name}.stage"


def _make_private_staging_dir(dst_path: Path) -> Path:
    # Install ownership proof before creating any snapshot or plaintext.
    stage = _stage_path(dst_path)
    if os.path.lexists(stage):
        raise OSError("Unexpected staging path")
    fresh = Path(tempfile.mkdtemp(prefix=f".wxmcp_sync_{dst_path.name}.", dir=dst_path.parent))
    try:
        (fresh / ".owner").write_bytes(os.fsencode(dst_path.name))
        fresh.rename(stage)
    except BaseException:
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    return stage


def _reap_retired_staging(dst: Path) -> None:
    """Best-effort cleanup of marked staging dirs left by a crash mid-publish/discard."""
    stage = _stage_path(dst)
    parent = stage.parent
    prefix = f".wxmcp_sync_{dst.name}."
    expected = os.fsencode(dst.name)
    try:
        entries = list(parent.iterdir())
    except OSError:
        return
    for candidate in entries:
        if candidate.name == stage.name or not candidate.name.startswith(prefix):
            continue
        suffix = candidate.name[len(prefix):]
        try:
            st = candidate.lstat()
            if (
                not stat.S_ISDIR(st.st_mode)
                or candidate.is_symlink()
                or getattr(st, "st_reparse_tag", 0)
                or (
                    os.name == "posix"
                    and (st.st_uid != os.geteuid() or st.st_mode & 0o077)
                )
            ):
                continue
            children = list(candidate.iterdir())
            owner = candidate / ".owner"
            if children:
                if len(children) != 1 or children[0].name != ".owner":
                    continue
                if owner.is_symlink():
                    continue
                if _read_regular_prefix(owner, len(expected) + 1) != expected:
                    continue
                owner.unlink()
            elif len(suffix) != 16 or any(ch not in "0123456789abcdef" for ch in suffix):
                # Empty dirs are only recognizable as retired staging by our hex suffix.
                continue
            candidate.rmdir()
        except OSError:
            continue


def _reap_staging(dst: Path) -> None:
    """Called only under this destination's cross-process lock."""
    stage = _stage_path(dst)
    expected = os.fsencode(dst.name)
    try:
        st = stage.lstat()
    except FileNotFoundError:
        _reap_retired_staging(dst)
        return
    if (
        not stat.S_ISDIR(st.st_mode)
        or getattr(st, "st_reparse_tag", 0)
        or (os.name == "posix" and (st.st_uid != os.geteuid() or st.st_mode & 0o077))
        or (stage / ".owner").is_symlink()
        or _read_regular_prefix(stage / ".owner", len(expected) + 1) != expected
    ):
        raise OSError("Refusing unrecognized staging path")
    _discard_stage(stage)
    _reap_retired_staging(dst)


def _discard_stage(stage: Path) -> None:
    # Keep the marker through every potentially large unlink. No nested
    # directories are created here and links must never be traversed.
    for child in stage.iterdir():
        if child.name != ".owner":
            child.unlink()
    # Retire the now empty staging area before removing its proof of ownership.
    retired = stage.with_name(stage.name + "." + os.urandom(8).hex())
    stage.rename(retired)
    (retired / ".owner").unlink()
    retired.rmdir()


def _wal_prefix_matches(
    wal_path: Path,
    tip: Dict[str, Any],
    page_size: int = PAGE_SZ,
) -> bool:
    """Verify *wal_path* still begins with the exact committed prefix recorded in *tip*."""
    try:
        frames = int(tip["frames"])
        expected_salt = bytes.fromhex(str(tip["salt"]))
        expected_checksum = str(tip["checksum"])
        expected_crc = tip.get("crc")
    except (KeyError, TypeError, ValueError):
        return False
    if frames <= 0 or len(expected_salt) != 8:
        return False
    try:
        if wal_path.is_symlink():
            return False
        fd = os.open(wal_path, _NOFOLLOW_FLAGS)
    except OSError:
        return False
    frame_len = 24 + page_size
    last_frame: Optional[bytes] = None
    try:
        with os.fdopen(fd, "rb", buffering=page_size) as handle:
            header = handle.read(32)
            if len(header) != 32 or header[16:24] != expected_salt:
                return False
            magic, version, hdr_page_size, _seq, hdr_salt1, hdr_salt2, cksum1, cksum2 = (
                _WAL_HDR_STRUCT.unpack(header)
            )
            if magic == _WAL_MAGIC_LE:
                le_words = True
            elif magic == _WAL_MAGIC_BE:
                le_words = False
            else:
                return False
            if version != _WAL_VERSION or hdr_page_size != page_size:
                return False
            if _wal_checksum_bytes(header[:24], le_words) != (cksum1, cksum2):
                return False
            s0, s1 = cksum1, cksum2
            for _ in range(frames):
                frame = handle.read(frame_len)
                if len(frame) != frame_len:
                    return False
                pgno, _db_size, fs1, fs2, fc1, fc2 = _WAL_FRAME_HDR_STRUCT.unpack(frame[:24])
                if pgno == 0 or (fs1, fs2) != (hdr_salt1, hdr_salt2):
                    return False
                s0, s1 = _wal_checksum_bytes(frame[:8], le_words, s0, s1)
                s0, s1 = _wal_checksum_bytes(memoryview(frame)[24:], le_words, s0, s1)
                if (s0, s1) != (fc1, fc2):
                    return False
                last_frame = frame
    except OSError:
        return False
    if last_frame is None or last_frame[16:24].hex() != expected_checksum:
        return False
    if expected_crc is not None and zlib.crc32(last_frame[24:]) != expected_crc:
        return False
    return True


def _try_incremental_wal_sync(
    entry: DatabaseEntry,
    dst_path: Path,
    key_bytes: bytes,
    tmp_dir: Path,
) -> bool:
    """Attempt safe incremental WAL page-level decryption. Returns False to fall back."""
    if not entry.is_encrypted:
        return False
    dst_st = _stat_regular_nofollow(dst_path)
    if dst_st is None or dst_st.st_size < PAGE_SZ or dst_st.st_size % PAGE_SZ != 0:
        return False

    st_before = _stat_regular_nofollow(entry.abs_path)
    state = _matching_syncstate(dst_path, dst_st, entry.abs_path, st_before)
    if state is None or st_before is None:
        return False

    page_size = state.get("page_size")
    reserve = state.get("reserve")
    if page_size != PAGE_SZ or reserve != RESERVE_SZ:
        return False
    salt = bytes.fromhex(state["page1_salt_hex"])

    src_wal = Path(str(entry.abs_path) + "-wal")
    wal = _inspect_wal(src_wal)
    wal_st, tip = wal.stat, wal.tip
    if wal_st is None or not tip:
        return False
    # Reject a reset before making a redundant incremental snapshot.
    previous, prior_tip = state["wal_fp"], state["wal_tip"]
    if previous is not None or prior_tip is not None:
        if (
            not isinstance(previous, list) or len(previous) != 4 or not isinstance(previous[2], int)
            or previous[:2] != [wal_st.st_dev, wal_st.st_ino]
            or previous[2] > wal_st.st_size
            or not isinstance(prior_tip, dict)
            or prior_tip.get("salt") != tip["salt"]
            or not isinstance(prior_tip.get("frames"), int)
            or prior_tip["frames"] > tip["frames"]
            or (prior_tip["frames"] == tip["frames"] and prior_tip != tip)
        ):
            return False

    snap_wal = tmp_dir / "inc.db-wal"
    _capture_wal(src_wal, snap_wal, wal)
    if _base_changed(entry.abs_path, st_before):
        return False

    if previous is not None and not _wal_prefix_matches(
        snap_wal, state["wal_tip"], page_size=page_size
    ):
        return False

    try:
        committed_pages, committed_db_size = parse_committed_wal_frames(
            snap_wal, page_size=page_size, previous_commit=prior_tip
        )
    except Exception:
        return False

    if not committed_pages or committed_db_size <= 0:
        return False

    if 1 in committed_pages and committed_pages[1][:SALT_SZ] != salt:
        return False

    mac_key = derive_mac_key(key_bytes, salt)
    for pgno, enc_page in committed_pages.items():
        if not _verify_page_hmac_raw(enc_page, pgno, mac_key, page_size, reserve):
            return False

    staged_dst = tmp_dir / "staged.db"
    clone_or_copy(dst_path, staged_dst)
    copied_st = _stat_regular_nofollow(staged_dst)
    if copied_st is None or copied_st.st_size != dst_st.st_size:
        return False

    pad_zeros = b"\x00" * reserve
    with open(staged_dst, "r+b") as f_out:
        run_start_pgno: Optional[int] = None
        run_expected_next: int = 0
        run_chunks: List[bytes] = []

        for pgno in sorted(committed_pages):
            dec_page = _decrypt_page_raw(
                key_bytes,
                committed_pages[pgno],
                pgno,
                page_size,
                reserve,
                pad_zeros,
            )
            if pgno == 1 and len(dec_page) >= 20 and dec_page[18:20] == b"\x02\x02":
                dec_page = dec_page[:18] + b"\x01\x01" + dec_page[20:]
            if run_start_pgno is None:
                run_start_pgno = pgno
                run_expected_next = pgno + 1
                run_chunks = [dec_page]
            elif pgno == run_expected_next:
                run_chunks.append(dec_page)
                run_expected_next += 1
            else:
                f_out.seek((run_start_pgno - 1) * page_size)
                f_out.write(b"".join(run_chunks))
                run_start_pgno = pgno
                run_expected_next = pgno + 1
                run_chunks = [dec_page]

        if run_start_pgno is not None and run_chunks:
            f_out.seek((run_start_pgno - 1) * page_size)
            f_out.write(b"".join(run_chunks))

        f_out.truncate(committed_db_size * page_size)
        f_out.flush()
        os.fsync(f_out.fileno())

    os.chmod(staged_dst, 0o600)
    _write_syncstate(staged_dst, st_before, salt, wal_stat=wal_st, wal_tip=tip)
    _publish(staged_dst, dst_path)
    return True


def sync_database_file(
    entry: DatabaseEntry,
    dst_path: Path,
    key: Union[str, bytes],
    sqlcipher_bin: Optional[Path] = None,
    force: bool = False,
    max_retries: int = 3,
    on_key_mismatch: Optional[Callable[[str, bytes], Optional[bytes]]] = None,
) -> SyncResult:
    """Perform snapshot copy, WAL checkpoint, and atomic decryption with retry."""
    t0 = time.monotonic()
    src_st = _stat_regular_nofollow(entry.abs_path)
    if src_st is None:
        if not entry.abs_path.exists():
            return SyncResult(entry.rel_path, SyncStatus.SKIPPED_NO_SRC)
        return SyncResult(
            entry.rel_path,
            SyncStatus.FAILED,
            error="Refusing non-regular source database",
        )

    coerced = _coerce_sync_key(key)
    if coerced is None:
        return SyncResult(
            entry.rel_path,
            SyncStatus.FAILED,
            error="Invalid encryption key format or length",
        )
    key_bytes, _ = coerced

    target_lock = _get_target_lock(dst_path)
    with target_lock:
        if not force and not is_stale(entry, dst_path):
            try:
                restrict_existing_database(dst_path)
            except FileNotFoundError:
                pass  # A concurrent removal means there is nothing to reuse.
            except OSError as error:
                return SyncResult(
                    entry.rel_path,
                    SyncStatus.FAILED,
                    error=_redact_sync_error(error, entry.rel_path, entry.abs_path, dst_path),
                )
            else:
                return SyncResult(entry.rel_path, SyncStatus.UP_TO_DATE)

        try:
            lock_ctx = _cross_process_lock(dst_path)
            with lock_ctx:
                _reap_staging(dst_path)
                if not force and not is_stale(entry, dst_path):
                    try:
                        restrict_existing_database(dst_path)
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        return SyncResult(
                            entry.rel_path,
                            SyncStatus.FAILED,
                            error=_redact_sync_error(error, entry.rel_path, entry.abs_path, dst_path),
                        )
                    else:
                        return SyncResult(entry.rel_path, SyncStatus.UP_TO_DATE)

                last_error: Optional[Exception] = None
                attempts = max(1, max_retries)
                healed_once = False

                attempt = 0
                while attempt < attempts:
                    attempt += 1
                    tmp_dir = _make_private_staging_dir(dst_path)
                    try:
                        if not force and _try_incremental_wal_sync(entry, dst_path, key_bytes, tmp_dir):
                            return SyncResult(
                                entry.rel_path,
                                SyncStatus.SYNCED,
                                (time.monotonic() - t0) * 1000,
                            )

                        snap_db = tmp_dir / "data.db"
                        snap_wal = tmp_dir / "data.db-wal"

                        st_before = _stat_regular_nofollow(entry.abs_path)
                        if st_before is None:
                            raise FileNotFoundError(f"Source database missing: {entry.rel_path}")
                        src_wal = Path(str(entry.abs_path) + "-wal")
                        # A checkpoint can rewrite the base without a visible stat
                        # change. Keep the pre-copy generation as a lower bound.
                        anchor = _inspect_wal(src_wal)
                        if not _copy_regular_snapshot(entry.abs_path, snap_db):
                            raise FileNotFoundError("Source database missing")
                        while True:
                            current = _inspect_wal(src_wal)
                            if not current.extends(anchor):
                                raise _SnapshotChanged("WAL generation changed during base copy")
                            try:
                                _capture_wal(src_wal, snap_wal, current)
                                break
                            except _SnapshotChanged:
                                if attempt >= attempts or _base_changed(entry.abs_path, st_before):
                                    raise
                                snap_wal.unlink(missing_ok=True)
                                time.sleep(0.05 * attempt)
                                # Detect reset now so the next attempt can recopy
                                # the base within the same bounded retry budget.
                                anchor = _inspect_wal(src_wal)
                                if not anchor.extends(current):
                                    raise
                                attempt += 1
                        if _base_changed(entry.abs_path, st_before):
                            raise _SnapshotChanged("Source database changed during copy")
                        wal_before, tip = current.stat, current.tip

                        # 2. Checkpoint WAL into snap_db
                        if not checkpoint_wal(snap_db, snap_wal, key_bytes, sqlcipher_bin):
                            raise RuntimeError("WAL checkpoint failed")

                        snap_salt = _read_regular_prefix(snap_db, SALT_SZ)

                        staged = tmp_dir / "staged.db"
                        snapshot_is_plaintext = is_sqlite_plaintext(snap_db)
                        if snapshot_is_plaintext:
                            clone_or_copy(snap_db, staged)
                            os.chmod(staged, 0o600)
                            decrypted_ok = True
                        else:
                            decrypted_ok = decrypt_database(snap_db, staged, key_bytes)
                        snap_page1: Optional[bytes] = None
                        mismatch_cb = (
                            on_key_mismatch
                            if on_key_mismatch is not None
                            else getattr(_KEY_MISMATCH_CALLBACK, "fn", None)
                        )
                        if not decrypted_ok and not snapshot_is_plaintext:
                            snap_page1 = _read_regular_prefix(snap_db, PAGE_SZ)
                            if (
                                not healed_once
                                and mismatch_cb is not None
                                and snap_page1 is not None
                                and len(snap_page1) == PAGE_SZ
                                and not snap_page1.startswith(SQLITE_HDR)
                                and not verify_page1_hmac(snap_page1, key_bytes)
                            ):
                                healed_once = True
                                healed_key = mismatch_cb(entry.rel_path, snap_page1)
                                if (
                                    isinstance(healed_key, bytes)
                                    and len(healed_key) == KEY_SZ
                                    and verify_page1_hmac(snap_page1, healed_key)
                                ):
                                    key_bytes = healed_key
                                    decrypted_ok = decrypt_database(snap_db, staged, key_bytes)

                        if decrypted_ok:
                            with staged.open("r+b") as output:
                                output.seek(18)
                                if output.read(2) != b"\x01\x01":
                                    output.seek(18)
                                    output.write(b"\x01\x01")
                                    output.flush()
                                    os.fsync(output.fileno())
                            if snap_salt is None or len(snap_salt) != SALT_SZ:
                                raise OSError("Cannot read snapshot salt")
                            _write_syncstate(staged, st_before, snap_salt, wal_stat=wal_before, wal_tip=tip)
                            _publish(staged, dst_path)
                            return SyncResult(
                                entry.rel_path,
                                SyncStatus.SYNCED,
                                (time.monotonic() - t0) * 1000,
                            )
                        if (
                            snap_page1 is not None
                            and len(snap_page1) == PAGE_SZ
                            and not verify_page1_hmac(snap_page1, key_bytes)
                        ):
                            raise RuntimeError(
                                "HMAC verification failed (key mismatch or inconsistent snapshot; re-run 'chatvault-mcp keys' if persistent)"
                            )
                        raise RuntimeError("HMAC verification failed (inconsistent snapshot or key mismatch)")

                    except Exception as e:
                        last_error = e
                        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                            break
                        if attempt < attempts:
                            time.sleep(0.2 * attempt)
                    finally:
                        with contextlib.suppress(OSError):
                            _reap_staging(dst_path)

                err_msg = (
                    _redact_sync_error(last_error, entry.rel_path, entry.abs_path, dst_path)
                    if last_error
                    else "Unknown sync error"
                )
                return SyncResult(
                    entry.rel_path,
                    SyncStatus.FAILED,
                    (time.monotonic() - t0) * 1000,
                    err_msg,
                    source_busy=isinstance(last_error, _SnapshotChanged) or (
                        os.name == "nt"
                        and isinstance(last_error, PermissionError)
                        and last_error.filename in (str(entry.abs_path), str(entry.abs_path) + "-wal")
                    ),
                )
        except Exception as lock_exc:
            return SyncResult(
                entry.rel_path,
                SyncStatus.FAILED,
                (time.monotonic() - t0) * 1000,
                _redact_sync_error(lock_exc, entry.rel_path, entry.abs_path, dst_path),
            )


def sync_one_database(
    rel_path: str,
    src_root: Path,
    dst_root: Path,
    enc_key_hex: str,
    force: bool = False,
    max_retries: int = 3,
) -> str:
    """Sync single database with atomic snapshot, WAL checkpoint, and decrypt."""
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Unsafe relative database path: {rel_path}")

    src_root_resolved = Path(src_root).resolve()
    dst_root_resolved = Path(dst_root).resolve()
    src_raw = src_root_resolved / rel
    if src_raw.is_symlink():
        raise ValueError(f"Symlink source database rejected: {rel_path}")
    src_db = src_raw.resolve()
    dst_db = (dst_root_resolved / rel).resolve()
    if not src_db.is_relative_to(src_root_resolved) or not dst_db.is_relative_to(dst_root_resolved):
        raise ValueError(f"Database path escapes root: {rel_path}")

    src_st = _stat_regular_nofollow(src_db)
    if src_st is None:
        return "skip(no src)"

    entry = _build_database_entry(
        rel.as_posix(),
        src_db,
        _classify_database(rel.as_posix(), src_db.name),
        src_st,
    )
    result = sync_database_file(
        entry=entry,
        dst_path=dst_db,
        key=enc_key_hex,
        force=force,
        max_retries=max_retries,
    )
    return result.status.value


def sync_all_databases(
    db_dir: Path,
    decrypted_dir: Path,
    keys: Dict[str, Union[str, Dict[str, Any]]],
    force: bool = False,
) -> Dict[str, int]:
    """Sync all databases mapped in keys dict. Returns summary statistics."""
    summary = {"synced": 0, "up-to-date": 0, "skipped": 0, "failed": 0}
    catalog = DatabaseCatalog(db_dir)
    entries = catalog.scan()

    tasks: List[Tuple[DatabaseEntry, Path, Any]] = []
    for rel_path in sorted(entries):
        entry = entries[rel_path]
        if rel_path not in keys:
            summary["skipped"] += 1
            continue
        raw_val = keys[rel_path]
        key_hex = raw_val.get("enc_key") if isinstance(raw_val, dict) else raw_val
        dst_path = decrypted_dir / rel_path
        tasks.append((entry, dst_path, key_hex))

    if tasks:
        max_workers = min(4, os.cpu_count() or 2)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(sync_database_file, entry, dst_path, key_hex, force=force)
                for entry, dst_path, key_hex in tasks
            ]
            for fut in futures:
                res = fut.result()
                if res.status == SyncStatus.SYNCED:
                    summary["synced"] += 1
                elif res.status == SyncStatus.UP_TO_DATE:
                    summary["up-to-date"] += 1
                elif res.status == SyncStatus.FAILED:
                    summary["failed"] += 1
                else:
                    summary["skipped"] += 1

    return summary


class SyncManager:
    """Orchestrates database cataloging, key loading, and incremental synchronization."""

    def __init__(self, config: Optional[WeChatConfig] = None):
        self.config = config or load_config()
        self.catalog = DatabaseCatalog(self.config.db_dir)
        self._last_sync_time: Optional[float] = None
        self._last_core_check_time: Optional[float] = None
        self._cached_keys: Optional[Dict[str, str]] = None
        self._cached_keys_fp: Optional[Tuple[int, int, int, int]] = None
        self._failed_backoff: Dict[str, Tuple[Optional[Tuple[int, int, int, int]], float, int]] = {}
        self._lock = threading.RLock()
        self._heal_lock = threading.Lock()

    def _try_heal_mismatched_key(self, rel_path: str, page1: bytes) -> Optional[bytes]:
        """Derive and persist a rotated per-DB key from the saved passphrase on HMAC mismatch."""
        if len(page1) < PAGE_SZ or page1.startswith(SQLITE_HDR):
            return None
        with self._heal_lock:
            keys_file = self.config.keys_file
            if keys_file.is_symlink():
                return None

            try:
                with _cross_process_lock(keys_file):
                    existing: Dict[str, Any] = {}
                    if keys_file.is_symlink():
                        return None
                    if keys_file.exists():
                        with open_private_input(keys_file, require_owner=True) as fh:
                            loaded = json.load(fh)
                        if not isinstance(loaded, dict):
                            return None
                        existing = loaded

                    # Check whether a sibling worker/process already refreshed this key.
                    cur_entry = existing.get(rel_path)
                    cur_val = cur_entry.get("enc_key") if isinstance(cur_entry, dict) else cur_entry
                    if isinstance(cur_val, str) and _HEX_KEY_RE.fullmatch(cur_val):
                        cur_bytes = bytes.fromhex(cur_val)
                        if verify_page1_hmac(page1, cur_bytes):
                            self._cached_keys = None
                            self._cached_keys_fp = None
                            self._failed_backoff.pop(rel_path, None)
                            return cur_bytes

                    pp_bytes = load_saved_passphrase(
                        wxid=getattr(self.config, "wxid", None),
                        keys_file=keys_file,
                    )
                    if pp_bytes is None:
                        return None

                    new_key = derive_db_key_from_passphrase(pp_bytes, page1[:SALT_SZ])
                    if not verify_page1_hmac(page1, new_key):
                        return None

                    if isinstance(cur_entry, dict):
                        updated_entry = dict(cur_entry)
                        updated_entry["enc_key"] = new_key.hex()
                        existing[rel_path] = updated_entry
                    else:
                        existing[rel_path] = {"enc_key": new_key.hex()}
                    with private_output(keys_file, "w", owner=invoking_user_owner()) as out_f:
                        json.dump(existing, out_f, indent=2)
                    self._cached_keys = None
                    self._cached_keys_fp = None
                    self._failed_backoff.pop(rel_path, None)
                    logger.info("Auto-healed rotated database key for %s using saved passphrase", rel_path)
                    return new_key
            except (OSError, ValueError) as exc:
                logger.warning("Failed to auto-heal rotated key for %s (%s)", rel_path, type(exc).__name__)
                return None

    def _keys_file_fp(self) -> Optional[Tuple[int, int, int, int]]:
        st = _stat_regular_nofollow(self.config.keys_file)
        if st is None:
            return None
        return (int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))

    def _read_keys_cached(self) -> Tuple[Dict[str, str], Optional[Tuple[int, int, int, int]]]:
        """Load database keys with stat-fingerprint caching."""
        fp = self._keys_file_fp()
        if fp is None:
            self._cached_keys = None
            self._cached_keys_fp = None
            return {}, None
        if self._cached_keys is not None and self._cached_keys_fp == fp:
            return dict(self._cached_keys), fp
        try:
            with open_private_input(self.config.keys_file, require_owner=True) as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                logger.warning("Keys file %s does not contain a JSON object", self.config.keys_file)
                self._cached_keys = {}
                self._cached_keys_fp = fp
                return {}, fp
            loaded: Dict[str, str] = {}
            for rel, info in raw.items():
                if not isinstance(rel, str) or rel.startswith("_"):
                    continue
                key_val = info.get("enc_key") if isinstance(info, dict) else info
                if isinstance(key_val, str) and _HEX_KEY_RE.fullmatch(key_val):
                    loaded[rel] = key_val
                else:
                    logger.warning("Skipping invalid key entry for %s", rel)
            self._cached_keys = loaded
            self._cached_keys_fp = fp
            return dict(loaded), fp
        except Exception as e:
            logger.warning("Failed to load keys file %s: %s", self.config.keys_file, e)
            self._cached_keys = {}
            self._cached_keys_fp = fp
            return {}, fp

    def _load_keys_with_fp(self) -> Tuple[Dict[str, str], Optional[Tuple[int, int, int, int]]]:
        if type(self).load_keys is not SyncManager.load_keys or "load_keys" in self.__dict__:
            return self.load_keys(), self._keys_file_fp()
        return self._read_keys_cached()

    def load_keys(self) -> Dict[str, str]:
        """Load database keys mapping rel_path -> enc_key_hex."""
        keys, _ = self._read_keys_cached()
        return keys

    def _scan_core_entries(self) -> Dict[str, DatabaseEntry]:
        """Fast stat-only discovery for core session, contact, and message_N shards."""
        entries: Dict[str, DatabaseEntry] = {}
        db_dir = self.catalog.db_dir
        if not db_dir.is_dir():
            return entries

        for rel_p, category in (
            ("session/session.db", DatabaseCategory.CORE_SESSION),
            ("contact/contact.db", DatabaseCategory.CORE_CONTACT),
        ):
            abs_p = db_dir / rel_p
            st = _stat_regular_nofollow(abs_p)
            if st is not None:
                entries[rel_p] = _build_database_entry(rel_p, abs_p, category, st)

        msg_dir = db_dir / "message"
        if msg_dir.is_dir() and not msg_dir.is_symlink():
            try:
                with os.scandir(msg_dir) as it:
                    for dirent in sorted(it, key=lambda d: d.name):
                        if not _is_core_message(dirent.name):
                            continue
                        abs_p = Path(dirent.path)
                        st = _stat_regular_nofollow(abs_p)
                        if st is not None:
                            rel_p = f"message/{dirent.name}"
                            entries[rel_p] = _build_database_entry(
                                rel_p, abs_p, DatabaseCategory.CORE_MESSAGE, st
                            )
            except OSError:
                pass
        return entries

    @staticmethod
    def _sort_entries(entries: Dict[str, DatabaseEntry]) -> List[DatabaseEntry]:
        priority_order = [
            DatabaseCategory.CORE_SESSION,
            DatabaseCategory.CORE_CONTACT,
            DatabaseCategory.CORE_MESSAGE,
            DatabaseCategory.MEDIA,
            DatabaseCategory.AUXILIARY,
        ]
        return sorted(
            entries.values(),
            key=lambda e: (
                priority_order.index(e.category) if e.category in priority_order else 99,
                e.rel_path,
            ),
        )

    def _sync_entry_with_heal(
        self,
        entry: DatabaseEntry,
        dst_path: Path,
        key: Union[str, bytes],
        *,
        force: bool,
    ) -> SyncResult:
        prev_cb = getattr(_KEY_MISMATCH_CALLBACK, "fn", None)
        # A wizard grant covers only the selected file. Never consult another
        # credential store or rewrite that file on a later mismatch.
        _KEY_MISMATCH_CALLBACK.fn = None if getattr(self.config, "source_grant_id", None) else self._try_heal_mismatched_key
        try:
            return sync_database_file(
                entry,
                dst_path,
                key,
                self.config.sqlcipher_bin,
                force=force,
            )
        finally:
            _KEY_MISMATCH_CALLBACK.fn = prev_cb

    def _run_entry_tasks(
        self,
        filtered_entries: List[DatabaseEntry],
        keys: Dict[str, str],
        *,
        force: bool,
        keys_fp: Optional[Tuple[int, int, int, int]],
        use_stale_fast_path: bool,
        failure_cooldown_seconds: float,
    ) -> SyncSummary:
        summary = SyncSummary(total=len(filtered_entries))
        ordered_results: List[Optional[SyncResult]] = [None] * len(filtered_entries)
        to_sync: List[Tuple[int, DatabaseEntry, Path, str]] = []
        now = time.monotonic()

        for idx, entry in enumerate(filtered_entries):
            if entry.rel_path not in keys:
                ordered_results[idx] = SyncResult(entry.rel_path, SyncStatus.SKIPPED_NO_KEY)
                continue
            dst_path = self.config.decrypted_dir / entry.rel_path
            if use_stale_fast_path and not force and not is_stale(entry, dst_path):
                dst_st = _stat_regular_nofollow(dst_path)
                if dst_st is None or (dst_st.st_mode & 0o777) != 0o600:
                    try:
                        restrict_existing_database(dst_path)
                    except OSError as error:
                        ordered_results[idx] = SyncResult(
                            entry.rel_path,
                            SyncStatus.FAILED,
                            error=_redact_sync_error(error, entry.rel_path, entry.abs_path, dst_path),
                        )
                        continue
                ordered_results[idx] = SyncResult(entry.rel_path, SyncStatus.UP_TO_DATE)
                continue
            backoff = self._failed_backoff.get(entry.rel_path)
            if backoff and backoff[0] != keys_fp:
                self._failed_backoff.pop(entry.rel_path)
                backoff = None
            if not force and backoff and now < backoff[1] and (backoff[2] or failure_cooldown_seconds > 0):
                ordered_results[idx] = SyncResult(
                    entry.rel_path,
                    SyncStatus.FAILED,
                    error="Skipped during sync failure cooldown",
                    source_busy=backoff[2] > 0,
                )
                continue
            to_sync.append((idx, entry, dst_path, keys[entry.rel_path]))

        if len(to_sync) == 1:
            idx, entry, dst_path, key = to_sync[0]
            ordered_results[idx] = self._sync_entry_with_heal(
                entry,
                dst_path,
                key,
                force=force,
            )
        elif len(to_sync) > 1:
            max_workers = min(4, len(to_sync), os.cpu_count() or 2)
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                future_map = {
                    pool.submit(
                        self._sync_entry_with_heal,
                        entry,
                        dst_path,
                        key,
                        force=force,
                    ): idx
                    for idx, entry, dst_path, key in to_sync
                }
                for fut, idx in future_map.items():
                    ordered_results[idx] = fut.result()

        synced_at = time.monotonic()
        for res in ordered_results:
            assert res is not None
            summary.results.append(res)
            if res.status == SyncStatus.SYNCED:
                summary.synced += 1
                self._failed_backoff.pop(res.rel_path, None)
            elif res.status == SyncStatus.UP_TO_DATE:
                summary.up_to_date += 1
                self._failed_backoff.pop(res.rel_path, None)
            elif res.status == SyncStatus.FAILED:
                summary.failed += 1
                if res.source_busy:
                    summary.source_busy += 1
                    dst = self.config.decrypted_dir / res.rel_path
                    if is_sqlite_plaintext(dst):
                        summary.using_previous_snapshot += 1
                if res.error == "Skipped during sync failure cooldown":
                    continue
                if res.source_busy:
                    prior = self._failed_backoff.get(res.rel_path)
                    count = min(len(_BUSY_DELAYS), (prior[2] if prior else 0) + 1)
                    self._failed_backoff[res.rel_path] = (keys_fp, synced_at + _BUSY_DELAYS[count - 1], count)
                elif failure_cooldown_seconds > 0:
                    self._failed_backoff[res.rel_path] = (keys_fp, synced_at + failure_cooldown_seconds, 0)
                else:
                    self._failed_backoff.pop(res.rel_path, None)
            else:
                summary.skipped += 1

        return summary

    def sync_all(
        self,
        force: bool = False,
        categories: Optional[List[DatabaseCategory]] = None,
        failure_cooldown_seconds: float = 0.0,
    ) -> SyncSummary:
        """Synchronize cataloged databases matching the specified categories."""
        with self._lock:
            keys, keys_fp = self._load_keys_with_fp()
            entries = self.catalog.scan()
            sorted_entries = self._sort_entries(entries)
            filtered_entries = [
                e for e in sorted_entries if not categories or e.category in categories
            ]
            summary = self._run_entry_tasks(
                filtered_entries,
                keys,
                force=force,
                keys_fp=keys_fp,
                use_stale_fast_path=False,
                failure_cooldown_seconds=failure_cooldown_seconds,
            )
            self._last_sync_time = time.monotonic()
            return summary

    def sync_core_if_stale(
        self,
        min_interval_seconds: float = 1.0,
        force: bool = False,
        failure_cooldown_seconds: float = 30.0,
    ) -> Optional[SyncSummary]:
        """Fast stat-first incremental sync for core session, contact, and message shards."""
        with self._lock:
            now = time.monotonic()
            if (
                not force
                and min_interval_seconds > 0
                and self._last_core_check_time is not None
                and (now - self._last_core_check_time) < min_interval_seconds
            ):
                return None
            keys, keys_fp = self._load_keys_with_fp()
            entries = self._scan_core_entries()
            sorted_entries = self._sort_entries(entries)
            summary = self._run_entry_tasks(
                sorted_entries,
                keys,
                force=force,
                keys_fp=keys_fp,
                use_stale_fast_path=True,
                failure_cooldown_seconds=failure_cooldown_seconds,
            )
            self._last_core_check_time = time.monotonic()
            return summary

    def fresh_sync(self, max_age_seconds: float = 30.0) -> bool:
        """Throttled sync called prior to queries in FastMCP and FastAPI."""
        with self._lock:
            now = time.monotonic()
            if self._last_sync_time is not None and (now - self._last_sync_time) < max_age_seconds:
                return False
            summary = self.sync_all(force=False)
            return summary.synced > 0


def write_sync_status_file(status_file: Path, summary: SyncSummary, cli_exit: int = 0) -> None:
    """Atomically persist aggregate-only sync counts (never logging paths, wxids, or secrets)."""
    is_ok = (
        cli_exit == 0
        and summary.total > 0
        and (summary.synced + summary.up_to_date) > 0
        and summary.failed == 0
    )
    state_word = "ok" if is_ok else "failed"
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload = "\n".join(
        [
            f"{ts} {state_word} (CLI exit {cli_exit})",
            f"  Total:      {summary.total}",
            f"  Synced:     {summary.synced}",
            f"  Up-to-date: {summary.up_to_date}",
            f"  Skipped:    {summary.skipped}",
            f"  Failed:     {summary.failed}",
            f"  Source-busy: {summary.source_busy}",
            f"  Using-previous-snapshot: {summary.using_previous_snapshot}",
            "",
        ]
    )
    with private_output(status_file, "w") as out:
        out.write(payload)


def _interruptible_sleep(seconds: float, stop_event: Optional[threading.Event]) -> bool:
    if seconds <= 0:
        return stop_event.is_set() if stop_event is not None else False
    if stop_event is not None:
        return stop_event.wait(seconds)
    time.sleep(seconds)
    return False


def run_sync_watch(
    manager: SyncManager,
    *,
    core_only: bool = False,
    initial_force: bool = False,
    debounce_ms: int = 300,
    fallback_interval: float = DEFAULT_WATCH_INTERVAL,
    full_sync_interval: float = 300.0,
    status_file: Optional[Path] = None,
    stop_event: Optional[threading.Event] = None,
    on_cycle: Optional[Callable[[SyncSummary, str], None]] = None,
    on_idle: Optional[Callable[[], None]] = None,
    on_tick: Optional[Callable[[], None]] = None,
) -> SyncSummary:
    """Run continuous native-watch incremental sync with fallback sweeps."""
    from chatvault_mcp.watcher.factory import create_watcher

    def _safe_write_status(summary: SyncSummary, cli_exit: Optional[int] = None) -> None:
        if status_file is None:
            return
        code = (1 if summary.failed > 0 else 0) if cli_exit is None else cli_exit
        try:
            write_sync_status_file(status_file, summary, cli_exit=code)
        except Exception as exc:
            logger.warning("Failed to write sync status file (%s)", type(exc).__name__)

    categories = list(CORE_QUERY_CATEGORIES) if core_only else None
    debounce_s = max(0.0, float(debounce_ms) / 1000.0)
    fallback_s = max(0.2, float(fallback_interval))
    full_s = max(5.0, float(full_sync_interval))

    watcher = None
    try:
        watcher = create_watcher(
            manager.config.db_dir,
            debounce_interval_ms=max(50.0, float(debounce_ms)),
            auto_rescan=True,
        )
    except Exception as exc:
        logger.warning("Falling back to polling sync watcher (%s)", type(exc).__name__)

    last_summary = SyncSummary()
    try:
        last_summary = manager.sync_all(
            force=initial_force,
            categories=categories,
            failure_cooldown_seconds=30.0,
        )
        _safe_write_status(last_summary)
        if on_cycle is not None:
            on_cycle(last_summary, "initial")
    except Exception as exc:
        logger.warning("Initial watch sync cycle failed (%s); continuing watch loop", type(exc).__name__)
        _safe_write_status(last_summary, cli_exit=1)

    last_full_ts = time.monotonic()
    last_fallback_ts = last_full_ts

    try:
        while not (stop_event is not None and stop_event.is_set()):
            try:
                changed = False
                has_native_watch = watcher is not None and watcher.is_event_driven
                if has_native_watch:
                    wait_s = min(fallback_s, 1.0) if (stop_event is not None or on_tick is not None) else fallback_s
                    changed = watcher.wait(timeout=wait_s)
                else:
                    sleep_s = min(fallback_s, 1.0) if (stop_event is not None or on_tick is not None) else fallback_s
                    if _interruptible_sleep(sleep_s, stop_event):
                        break

                if stop_event is not None and stop_event.is_set():
                    break
                if on_tick is not None:
                    on_tick()

                now = time.monotonic()
                if not core_only and (now - last_full_ts) >= full_s:
                    last_summary = manager.sync_all(force=False, failure_cooldown_seconds=30.0)
                    last_full_ts = time.monotonic()
                    last_fallback_ts = last_full_ts
                    _safe_write_status(last_summary)
                    if on_cycle is not None:
                        on_cycle(last_summary, "periodic_full")
                    continue

                due_fallback = (now - last_fallback_ts) >= fallback_s
                if not changed and not due_fallback:
                    continue

                if changed and debounce_s > 0:
                    if _interruptible_sleep(debounce_s, stop_event):
                        break

                # watcher.wait() already rescans internally; only rescan when polling.
                if watcher is not None and not has_native_watch:
                    watcher.rescan()

                if core_only:
                    cycle_summary = manager.sync_core_if_stale(min_interval_seconds=0.0)
                else:
                    # Watcher events cover non-core databases too; falling back to
                    # core-only sync here would leave them stale until the full sweep.
                    cycle_summary = manager.sync_all(force=False, failure_cooldown_seconds=30.0)
                last_fallback_ts = time.monotonic()
                if cycle_summary is not None and (cycle_summary.synced or cycle_summary.failed):
                    last_summary = cycle_summary
                    _safe_write_status(cycle_summary)
                if on_cycle is not None and cycle_summary is not None and (
                    cycle_summary.synced or changed or (cycle_summary.failed and cycle_summary.source_busy)
                ):
                    on_cycle(cycle_summary, "incremental" if changed else "fallback_core")
                elif due_fallback and on_idle is not None:
                    # Attachment bytes may arrive without another database write.
                    on_idle()
            except Exception as exc:
                logger.warning("Sync watcher cycle error (%s); retrying", type(exc).__name__)
                _safe_write_status(last_summary, cli_exit=1)
                if _interruptible_sleep(min(fallback_s, 2.0), stop_event):
                    break
    finally:
        if watcher is not None:
            watcher.close()

    return last_summary

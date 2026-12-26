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

"""Multi-shard connection pool and SQLite ATTACH / TEMP VIEW union engine."""
from __future__ import annotations

import contextlib
from contextlib import contextmanager
import functools
import hashlib
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import types
from typing import Any, Dict, Iterator, List, Mapping, Optional, Set, Tuple

from chatvault_mcp.platform.fs import register_replace_suspender
from chatvault_mcp.privacy import redact_sensitive

logger = logging.getLogger("chatvault_mcp.db.shards")

_EAGER_VIEW_THRESHOLD = 32
_SHARD_NUM_RE = re.compile(r"message_([0-9]+)\.db")
_SORT_SEQ_INDEX_RE = re.compile(r"\(\s*\"?sort_seq\"?\s*(?:ASC|DESC)?\s*(?:,|\))", re.IGNORECASE)
SORT_SEQ_MIN_EPOCH = 1_000_000_000
SORT_SEQ_MAX_DRIFT_MS = 3_600_000
SORT_SEQ_MAX_DRIFT_SEC = SORT_SEQ_MAX_DRIFT_MS // 1000
_SQLITE_MAX_INT = (1 << 63) - 1


def sort_seq_bound_ms(ts: int, *, upper: bool = False) -> Optional[int]:
    """Convert epoch seconds to SQLite-safe ms sort_seq bound, or None on 64-bit overflow."""
    ms = (int(ts) + (SORT_SEQ_MAX_DRIFT_SEC if upper else 0)) * 1000
    return ms if 0 <= ms <= _SQLITE_MAX_INT else None


def sqlite_file_fingerprint(path: Path) -> Tuple[Any, ...]:
    """Stat-only fingerprint for DB and WAL/SHM/journal sidecars (never opens files)."""
    parts: List[Any] = []
    for cand, is_shm in ((path, False), (Path(f"{path}-wal"), False), (Path(f"{path}-shm"), True), (Path(f"{path}-journal"), False)):
        try:
            st = os.stat(cand)
            parts.append((cand, int(st.st_dev), int(st.st_ino), int(st.st_size)) if is_shm else (cand, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size)))
        except OSError:
            parts.append((cand, 0, 0, -1) if is_shm else (cand, 0, 0, -1, -1, -1))
    return tuple(parts)


def is_sort_seq_ms_aligned(create_time: object, sort_seq: object) -> bool:
    return type(create_time) is int and type(sort_seq) is int and create_time >= SORT_SEQ_MIN_EPOCH and 0 <= sort_seq - create_time * 1000 <= SORT_SEQ_MAX_DRIFT_MS


def md5_table(username: str) -> str:
    """Generate Msg_<hash> table name from talker username."""
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def consistent_read(method):
    """Run a multi-step read through its reader's ``read_consistently``."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        reader = getattr(self, "reader", self)
        if not hasattr(type(reader), "read_consistently"):
            return method(self, *args, **kwargs)
        # A rerun must see the same arguments, so one-shot iterators are stored first.
        args = tuple(tuple(a) if isinstance(a, Iterator) else a for a in args)
        kwargs = {k: tuple(v) if isinstance(v, Iterator) else v for k, v in kwargs.items()}
        return reader.read_consistently(lambda: method(self, *args, **kwargs))

    return wrapper


def _shard_label(shard_path: Path, fallback_idx: int) -> str:
    m = _SHARD_NUM_RE.fullmatch(shard_path.name)
    if m:
        num = int(m.group(1))
        return "main" if num == 0 else f"shard_{num}"
    return f"shard_{fallback_idx}"


class ShardManager:
    """Manages SQLite connections attached to all message_*.db shards.

    Constructs TEMP VIEW unions with '_shard' column tag to enable
    seamless querying across annual shards while eliminating connection leaks.
    """

    def __init__(self, message_dir: Path | str, *, on_snapshot: Optional[Any] = None):
        self.message_dir = Path(message_dir)
        self._on_snapshot = on_snapshot
        self._lock = threading.RLock()
        self._pins = 0
        self._pin_fresh = False
        self._connection: Optional[sqlite3.Connection] = None
        self._shards: List[Path] = []
        self._shard_state: Tuple[Tuple[Path, int, int, int, int], ...] = ()
        self._attached_schemas: List[str] = []
        self._shard_labels: Dict[str, str] = {}
        self._table_shards: Dict[str, List[str]] = {}
        self._inventory_incomplete = False
        self._created_views: Set[str] = set()
        self._overflow_shards: List[Path] = []
        self._overflow_conns: Dict[Path, Tuple[str, sqlite3.Connection]] = {}
        self._overflow_tables: Optional[Dict[str, List[Tuple[str, sqlite3.Connection]]]] = None
        self._shard_conns: Dict[Path, Tuple[str, sqlite3.Connection]] = {}
        self._query_only_enabled: bool = False
        self._source_paths: Dict[str, Path] = {}
        self._opened_file_ids: Dict[str, Optional[Tuple[int, int]]] = {}
        self._schema_versions: Dict[str, int] = {}
        self._pin_tx_conns: List[sqlite3.Connection] = []
        self._pin_created_views: Set[str] = set()
        self._pin_shard_fps: Dict[str, Tuple[Any, ...]] = {}
        self._sort_seq_indexed: Set[Tuple[str, str]] = set()
        self._tables_missing_wcdb_ct: Set[str] = set()
        self._sort_seq_meta_loaded = False
        self._shard_sort_seq_version: Dict[str, Any] = {}
        self._shard_sort_seq_bounds: Dict[str, Dict[str, Optional[Tuple[int, int]]]] = {}
        self._table_time_bounds_version: Tuple[Any, ...] = ()
        self._table_time_bounds: Optional[Mapping[str, Tuple[Optional[int], Optional[int]]]] = None
        register_replace_suspender(self, ShardManager.suspend_for_replace)

    @property
    def lock(self) -> threading.RLock:
        """Thread synchronization lock for shared connection operations."""
        return self._lock

    def _start_ro_tx(self, conn: sqlite3.Connection, schemas: List[str], keys: List[str]) -> None:
        if conn in self._pin_tx_conns or conn.in_transaction:
            return
        for k in keys:
            if (p := self._source_paths.get(k)) is not None:
                self._pin_shard_fps[k] = sqlite_file_fingerprint(p)
        try:
            conn.execute("BEGIN;")
            for sc in schemas:
                conn.execute(f"SELECT 1 FROM {sc}.sqlite_master LIMIT 1;").fetchone()
            self._pin_tx_conns.append(conn)
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")

    def _end_pin_snapshot(self, *, rollback: bool) -> None:
        cmd = "ROLLBACK;" if rollback else "COMMIT;"
        for conn in self._pin_tx_conns:
            with contextlib.suppress(sqlite3.Error):
                if conn.in_transaction:
                    conn.execute(cmd)
        if rollback and self._pin_created_views:
            self._created_views.difference_update(self._pin_created_views)
        self._pin_tx_conns.clear()
        self._pin_created_views.clear()
        self._pin_shard_fps.clear()

    def _check_overflow_schema_versions(self) -> None:
        if self._overflow_tables is not None and any(
            (sv := self._read_schema_version(oc, None)) is not None and sv != self._schema_versions.get(lbl)
            for lbl, oc in self._overflow_conns.values()
        ):
            self._overflow_tables, self._table_time_bounds, self._table_time_bounds_version = None, None, ()

    @contextmanager
    def pinned(self) -> Iterator[None]:
        """Hold the lock, one connection set, and a consistent read-only snapshot."""
        with self._lock:
            self._pins += 1
            outer = self._pins == 1
            if outer and (shards := self.discover_shards()):
                if self._connection is not None and (shards != self._shards or self._shard_fingerprints(shards) != self._shard_state or self._attached_schema_changed(self._connection)):
                    self._close_internal()
                elif self._connection is not None:
                    self._check_overflow_schema_versions()
                if self._connection is None:
                    with contextlib.suppress(Exception):
                        self._connection = self._init_connection()
                if self._connection is not None:
                    self._start_ro_tx(self._connection, self._attached_schemas, self._attached_schemas)
                    for label, oconn in self._overflow_conns.values():
                        self._start_ro_tx(oconn, ["main"], [label])
                    self._pin_fresh = True
                    if self._on_snapshot is not None and self.connection_is_current():
                        self._on_snapshot()
            try:
                yield
            except BaseException:
                if outer:
                    self._end_pin_snapshot(rollback=True)
                raise
            else:
                if outer:
                    self._end_pin_snapshot(rollback=False)
            finally:
                self._pins -= 1
                if not self._pins:
                    self._pin_fresh = False

    def discover_shards(self) -> List[Path]:
        """Discover sorted message_0.db ... message_N.db files."""
        if not self.message_dir.exists():
            return []

        candidates = []
        for p in self.message_dir.glob("message_*.db"):
            m = re.fullmatch(r"message_([0-9]+)\.db", p.name)
            if m and not p.is_symlink():
                candidates.append((int(m.group(1)), p))

        candidates.sort(key=lambda x: x[0])
        return [p for _, p in candidates]

    def _open_ro_shard(self, shard_path: Path) -> Optional[sqlite3.Connection]:
        """Open a standalone read-only connection to a single shard, skipping corrupted DBs."""
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(
                f"{shard_path.resolve().as_uri()}?mode=ro",
                uri=True,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;").fetchone()
            return conn
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
            logger.warning("Skipping unreadable shard %s: %s", shard_path.name, redact_sensitive(str(e)))
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            return None

    def _create_table_view(
        self,
        conn: sqlite3.Connection,
        tname: str,
        owner_schemas: List[str],
    ) -> None:
        safe_tname = tname.replace('"', '""')
        # Align by name. SELECT * would either shift fields silently or fail the
        # whole view when a shard adds an optional column.
        layouts = [
            [row[1] for row in conn.execute(f'PRAGMA {schema}.table_info("{safe_tname}")')] for schema in owner_schemas
        ]
        common = set.intersection(*({name.lower() for name in layout} for layout in layouts))
        columns = [name for name in layouts[0] if name.lower() in common and name.lower() != "_shard"]
        if not columns:
            raise sqlite3.DatabaseError("Incompatible message shard columns")
        projection = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
        selects = [
            f"""SELECT {projection}, '{self._shard_labels[s]}' AS _shard FROM {s}."{safe_tname}" """
            for s in owner_schemas
        ]
        union_sql = " UNION ALL ".join(selects)
        if self._query_only_enabled:
            conn.execute("PRAGMA query_only = OFF;")
        try:
            conn.execute(f'CREATE TEMP VIEW IF NOT EXISTS "v_{safe_tname}" AS {union_sql};')
            conn.execute(f'CREATE TEMP VIEW IF NOT EXISTS "{safe_tname}" AS {union_sql};')
        finally:
            if self._query_only_enabled:
                conn.execute("PRAGMA query_only = ON;")
        self._created_views.add(tname)
        if self._pins > 0:
            self._pin_created_views.add(tname)

    def _read_schema_version(self, db_conn: sqlite3.Connection, schema: Optional[str]) -> Optional[int]:
        try:
            row = db_conn.execute(f"PRAGMA {f'{schema}.' if schema else ''}schema_version;").fetchone()
            return int(row[0]) if row and row[0] is not None else None
        except sqlite3.Error:
            return None

    def _attached_schema_changed(self, conn: sqlite3.Connection) -> bool:
        return any(
            (sv := self._read_schema_version(conn, sc)) is not None and sv != self._schema_versions.get(sc)
            for sc in self._attached_schemas
        )

    def _init_connection(self) -> sqlite3.Connection:
        """Create and configure pooled SQLite connection with attached shards."""
        shards = self.discover_shards()
        if not shards:
            raise FileNotFoundError(f"No message shards found in {self.message_dir}")

        self._shards = shards
        self._shard_state = self._shard_fingerprints(shards)
        self._overflow_shards = []
        self._created_views = set()
        self._overflow_tables = None
        self._opened_file_ids = {}
        self._schema_versions = {}
        main_shard = shards[0]
        pre_st = os.stat(main_shard)
        # Open in read-only URI mode to prevent journal/wal creation on main shard
        conn = sqlite3.connect(
            f"{main_shard.resolve().as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        post_st = os.stat(main_shard)

        schemas = ["main"]
        # SQLite schema aliases follow attachment order. Sender dictionaries
        # follow file numbers, which need not be contiguous or start at zero.
        self._shard_labels = {"main": _shard_label(main_shard, 0)}
        self._source_paths = {"main": main_shard}
        self._opened_file_ids["main"] = (int(pre_st.st_dev), int(pre_st.st_ino)) if (pre_st.st_dev, pre_st.st_ino) == (post_st.st_dev, post_st.st_ino) else None
        for idx, shard_path in enumerate(shards[1:], start=1):
            schema_name = f"shard_{idx}"
            try:
                p_st = os.stat(shard_path)
                conn.execute(
                    f"ATTACH DATABASE ? AS {schema_name};",
                    (f"{shard_path.resolve().as_uri()}?mode=ro",),
                )
                q_st = os.stat(shard_path)
                schemas.append(schema_name)
                self._shard_labels[schema_name] = _shard_label(shard_path, idx)
                self._source_paths[schema_name] = shard_path
                self._opened_file_ids[schema_name] = (int(p_st.st_dev), int(p_st.st_ino)) if (p_st.st_dev, p_st.st_ino) == (q_st.st_dev, q_st.st_ino) else None
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
                err_msg = str(e).lower()
                if "too many attached databases" in err_msg:
                    logger.debug("Using overflow readers from shard_%d", idx)
                    self._overflow_shards = list(shards[idx:])
                    break
                if "file is not a database" in err_msg or "malformed" in err_msg or "corrupt" in err_msg:
                    logger.warning("Skipping corrupted non-SQLite shard %s: %s", shard_path.name, redact_sensitive(str(e)))
                    continue
                raise

        self._attached_schemas = schemas

        # Discover all Msg_% tables and schema_version across attached schemas
        table_owners: Dict[str, List[str]] = {}
        for schema in schemas:
            try:
                if (sv := self._read_schema_version(conn, schema)) is not None:
                    self._schema_versions[schema] = sv
                for row in conn.execute(
                    f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name LIKE 'Msg_%';"
                ).fetchall():
                    table_owners.setdefault(row[0], []).append(schema)
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
                self._inventory_incomplete = True
                logger.warning("Error discovering tables in schema %s: %s", schema, e)

        self._table_shards = table_owners
        self._sort_seq_meta_loaded = False
        if len(table_owners) <= _EAGER_VIEW_THRESHOLD:
            for tname, owner_schemas in table_owners.items():
                self._create_table_view(conn, tname, owner_schemas)

        try:
            conn.execute("PRAGMA query_only = ON;")
            self._query_only_enabled = True
        except Exception:
            self._query_only_enabled = False

        return conn

    @staticmethod
    def _shard_fingerprints(shards: List[Path]) -> Tuple[Tuple[Path, int, int, int, int, int], ...]:
        fps: List[Tuple[Path, int, int, int, int, int]] = []
        for p in shards:
            try:
                st = os.stat(p)
                fps.append(
                    (p, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size))
                )
            except OSError:
                fps.append((p, 0, 0, -1, -1, -1))
        return tuple(fps)

    def get_connection(self) -> sqlite3.Connection:
        """Get or initialize thread-safe pooled connection."""
        with self._lock:
            if self._pin_fresh and self._connection is not None:
                return self._connection
            current_shards = self.discover_shards()
            current_state = self._shard_fingerprints(current_shards)
            if (
                self._connection is None
                or current_shards != self._shards
                or current_state != self._shard_state
                or self._attached_schema_changed(self._connection)
            ):
                self._close_internal()
                self._connection = self._init_connection()
            if self._pins > 0:
                self._start_ro_tx(self._connection, self._attached_schemas, self._attached_schemas)
                self._pin_fresh = True
            return self._connection

    def connection_is_current(self) -> bool:
        """Whether the open connection still reads the shard files now on disk."""
        with self._lock:
            return self._connection is not None and self._shard_state == self._shard_fingerprints(
                self.discover_shards()
            )

    def pin_is_stale(self) -> bool:
        """Whether this thread's own outer pin holds a connection to files since replaced."""
        with self._lock:
            return self._pins > 0 and self._connection is not None and not self.connection_is_current()

    def attached_schemas(self) -> List[str]:
        """Return schemas successfully attached to the primary pooled connection."""
        with self._lock:
            if not self.discover_shards():
                return []
            self.get_connection()
            return list(self._attached_schemas)

    def attached_labels(self) -> List[str]:
        """Return the file-based labels projected by the attached message views."""
        with self._lock:
            return [self._shard_labels[name] for name in self.attached_schemas()]

    def ensure_table_view(self, table_name: str) -> bool:
        """Lazily materialize TEMP VIEWs for a conversation table in attached shards."""
        with self._lock:
            if not self.discover_shards():
                return False
            conn = self.get_connection()
            raw_name = table_name[2:] if table_name.startswith("v_") else table_name
            owner_schemas = self._table_shards.get(raw_name)
            if not owner_schemas:
                return False
            if raw_name not in self._created_views:
                self._create_table_view(conn, raw_name, owner_schemas)
            return True

    def list_chat_tables(self) -> List[str]:
        """Return distinct Msg_<hash> table names across attached shards."""
        with self._lock:
            if not self.discover_shards():
                return []
            self.get_connection()
            return sorted(self._table_shards.keys())

    def iter_overflow_connections(self) -> Iterator[Tuple[str, sqlite3.Connection]]:
        """Yield (shard_label, connection) for each valid shard beyond SQLite ATTACH limit."""
        with self._lock:
            if not self.discover_shards():
                return iter(())
            self.get_connection()
            if not self._overflow_shards:
                return iter(())
            items: List[Tuple[str, sqlite3.Connection]] = []
            base_idx = len(self._shards) - len(self._overflow_shards)
            for offset, shard_path in enumerate(self._overflow_shards):
                cached = self._overflow_conns.get(shard_path)
                if cached is None:
                    pre_id = sqlite_file_fingerprint(shard_path)[0][1:3]
                    oconn = self._open_ro_shard(shard_path)
                    if oconn is None:
                        continue
                    post_id = sqlite_file_fingerprint(shard_path)[0][1:3]
                    label = _shard_label(shard_path, base_idx + offset)
                    cached = (label, oconn)
                    self._overflow_conns[shard_path] = cached
                    self._source_paths[label] = shard_path
                    self._opened_file_ids[label] = pre_id if pre_id[1] and pre_id == post_id else None
                    if self._pins > 0:
                        self._start_ro_tx(oconn, ["main"], [label])
                items.append(cached)
            return iter(items)

    def iter_shard_connections(self) -> Iterator[Tuple[str, sqlite3.Connection]]:
        """Yield (shard_label, connection) across ALL valid shards (attached + overflow)."""
        with self._lock:
            shards = self.discover_shards()
            if not shards:
                return iter(())
            main_conn = self.get_connection()
            items: List[Tuple[str, sqlite3.Connection]] = [(_shard_label(shards[0], 0), main_conn)]
            overflow_set = set(self._overflow_shards)
            for idx, shard_path in enumerate(shards[1:], start=1):
                if shard_path in overflow_set:
                    cached = self._overflow_conns.get(shard_path)
                    if cached is None:
                        sconn = self._open_ro_shard(shard_path)
                        if sconn is None:
                            continue
                        cached = (_shard_label(shard_path, idx), sconn)
                        self._overflow_conns[shard_path] = cached
                    items.append(cached)
                else:
                    cached = self._shard_conns.get(shard_path)
                    if cached is None:
                        sconn = self._open_ro_shard(shard_path)
                        if sconn is None:
                            continue
                        cached = (_shard_label(shard_path, idx), sconn)
                        self._shard_conns[shard_path] = cached
                    items.append(cached)
            return iter(items)

    def get_overflow_tables(self) -> Dict[str, List[Tuple[str, sqlite3.Connection]]]:
        """Discover Msg_% tables stored in overflow shards beyond SQLite ATTACH limit."""
        with self._lock:
            if not self.discover_shards():
                return {}
            self.get_connection()
            if not self._overflow_shards:
                return {}
            if self._overflow_tables is not None:
                if not self._pins:
                    self._check_overflow_schema_versions()
                if self._overflow_tables is not None:
                    return self._overflow_tables

            attached_set = set(self._attached_schemas)
            self._sort_seq_indexed = {
                item for item in self._sort_seq_indexed if item[0] in attached_set
            }
            table_map: Dict[str, List[Tuple[str, sqlite3.Connection]]] = {}
            for label, oconn in self.iter_overflow_connections():
                try:
                    sv = self._read_schema_version(oconn, None)
                    if sv is not None:
                        self._schema_versions[label] = sv
                    self._shard_sort_seq_version.pop(label, None)
                    self._shard_sort_seq_bounds.pop(label, None)
                    rows = oconn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%';"
                    ).fetchall()
                    for row in rows:
                        table_map.setdefault(row[0], []).append((label, oconn))
                    idx_rows = oconn.execute(
                        "SELECT tbl_name, sql FROM sqlite_master "
                        "WHERE type='index' AND tbl_name LIKE 'Msg_%' AND sql IS NOT NULL;"
                    ).fetchall()
                    for tbl_name, idx_sql in idx_rows:
                        if idx_sql and _SORT_SEQ_INDEX_RE.search(idx_sql):
                            self._sort_seq_indexed.add((label, tbl_name))
                except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
                    self._inventory_incomplete = True
                    logger.warning("Error discovering tables in overflow shard %s: %s", label, e)
            self._overflow_tables = table_map
            return table_map

    def inventory_complete(self) -> bool:
        """A partial scan can display history but cannot establish a unique reference."""
        with self._lock:
            if not self.discover_shards():
                return False
            self.get_overflow_tables()
            return (
                not self._inventory_incomplete
                and len(self._attached_schemas) + len(self._overflow_conns) == len(self._shards)
                and self._shard_state == self._shard_fingerprints(self.discover_shards())
            )

    def list_all_chat_tables(self) -> List[str]:
        """Return all distinct Msg_<hash> table names across attached and overflow shards."""
        with self._lock:
            if not self.discover_shards():
                return []
            self.get_connection()
            names = set(self._table_shards.keys())
            if self._overflow_shards:
                names.update(self.get_overflow_tables().keys())
            return sorted(names)

    def table_exists(self, table_name: str) -> bool:
        """Check if conversation table exists in any attached shard and ensure its view."""
        with self._lock:
            if not self.discover_shards():
                return False
            self.get_connection()
            raw_name = table_name[2:] if table_name.startswith("v_") else table_name
            if raw_name not in self._table_shards:
                return False
            self.ensure_table_view(raw_name)
            return True

    def table_exists_anywhere(self, table_name: str) -> bool:
        """Check if conversation table exists in attached or overflow shards."""
        with self._lock:
            raw_name = table_name[2:] if table_name.startswith("v_") else table_name
            if self.table_exists(raw_name):
                return True
            return raw_name in self.get_overflow_tables()

    def _shard_version_key(self, source_key: str, db_conn: sqlite3.Connection, schema: Optional[str]) -> Optional[Tuple[Any, ...]]:
        opened_id, p = self._opened_file_ids.get(source_key), self._source_paths.get(source_key)
        if opened_id is None or p is None:
            return None
        file_fp = sqlite_file_fingerprint(p)
        if file_fp[0][1:3] != opened_id or (self._pins > 0 and source_key in self._pin_shard_fps and self._pin_shard_fps[source_key] != file_fp):
            return None
        try:
            pre = f"{schema}." if schema else ""
            dv, sv = db_conn.execute(f"PRAGMA {pre}data_version;").fetchone(), db_conn.execute(f"PRAGMA {pre}schema_version;").fetchone()
            return (opened_id, file_fp, int(dv[0]), int(sv[0])) if dv and dv[0] is not None and sv and sv[0] is not None else None
        except sqlite3.Error:
            return None

    def all_shards_version_key(self) -> Optional[Tuple[Any, ...]]:
        with self._lock:
            if not self.discover_shards():
                return ()
            conn = self.get_connection()
            items: List[Tuple[str, Tuple[Any, ...]]] = []
            for key, sconn, sc in [(sc, conn, sc) for sc in self._attached_schemas] + ([(lbl, oc, None) for lbl, oc in self.iter_overflow_connections()] if self._overflow_shards else []):
                if (ver := self._shard_version_key(key, sconn, sc)) is None:
                    return None
                items.append((key, ver))
            return tuple(items)

    def has_cached_table_time_bounds(self) -> bool:
        with self._lock:
            return self._table_time_bounds is not None and bool(self.discover_shards()) and self._table_time_bounds_version == self.all_shards_version_key()

    def _refresh_shard_bounds_cache(self, source_key: str, db_conn: sqlite3.Connection, schema: Optional[str]) -> Tuple[Optional[Tuple[Any, ...]], Optional[Dict[str, Optional[Tuple[int, int]]]]]:
        if (ver := self._shard_version_key(source_key, db_conn, schema)) is None:
            self._shard_sort_seq_version.pop(source_key, None)
            self._shard_sort_seq_bounds.pop(source_key, None)
            self._table_time_bounds, self._table_time_bounds_version = None, ()
            return None, None
        if self._shard_sort_seq_version.get(source_key) != ver:
            self._shard_sort_seq_version[source_key], self._shard_sort_seq_bounds[source_key] = ver, {}
            self._table_time_bounds, self._table_time_bounds_version = None, ()
        return ver, self._shard_sort_seq_bounds[source_key]

    def _ensure_sort_seq_meta(self) -> None:
        if self._sort_seq_meta_loaded or self._connection is None:
            return
        self._sort_seq_meta_loaded = True
        for schema in self._attached_schemas:
            with contextlib.suppress(sqlite3.OperationalError, sqlite3.DatabaseError):
                for obj_type, obj_name, tbl_name, obj_sql in self._connection.execute(
                    f"SELECT type, name, tbl_name, sql FROM {schema}.sqlite_master WHERE tbl_name LIKE 'Msg_%' AND type IN ('table','index');"
                ).fetchall():
                    if obj_type == "table" and "wcdb_ct_message_content" not in (obj_sql or "").lower():
                        self._tables_missing_wcdb_ct.add(obj_name)
                    elif obj_type == "index" and obj_sql and _SORT_SEQ_INDEX_RE.search(obj_sql):
                        self._sort_seq_indexed.add((schema, tbl_name))

    def table_missing_wcdb_ct(self, table_name: str) -> bool:
        self._ensure_sort_seq_meta()
        return table_name in self._tables_missing_wcdb_ct

    def get_shard_sort_seq_bounds(self, db_conn: sqlite3.Connection, source_key: str, schema: Optional[str], table_name: str, *, assume_fresh: bool = False) -> Optional[Tuple[int, int]]:
        self._ensure_sort_seq_meta()
        ver_before, shard_cache = ((self._shard_sort_seq_version.get(source_key), self._shard_sort_seq_bounds[source_key]) if assume_fresh and source_key in self._shard_sort_seq_bounds else self._refresh_shard_bounds_cache(source_key, db_conn, schema))
        if ver_before is None or shard_cache is None:
            return None
        if table_name in shard_cache:
            return shard_cache[table_name]
        if (source_key, table_name) not in self._sort_seq_indexed:
            if self._shard_version_key(source_key, db_conn, schema) == ver_before:
                shard_cache[table_name] = None
            return None

        ref = f'{schema}."{table_name.replace(chr(34), chr(34) * 2)}"' if schema else f'"{table_name.replace(chr(34), chr(34) * 2)}"'
        computed: Optional[Tuple[int, int]] = None
        try:
            first = db_conn.execute(f"SELECT create_time, sort_seq FROM {ref} ORDER BY sort_seq ASC LIMIT 1;").fetchone()
            if first is None:
                computed = (0, 0)
            elif (last := db_conn.execute(f"SELECT create_time, sort_seq FROM {ref} ORDER BY sort_seq DESC LIMIT 1;").fetchone()) is not None and is_sort_seq_ms_aligned(first[0], first[1]) and is_sort_seq_ms_aligned(last[0], last[1]) and db_conn.execute(
                f"SELECT 1 FROM {ref} WHERE typeof(create_time)!='integer' OR typeof(sort_seq)!='integer' OR create_time<{SORT_SEQ_MIN_EPOCH} OR sort_seq<create_time*1000 OR sort_seq>(create_time+{SORT_SEQ_MAX_DRIFT_SEC})*1000 LIMIT 1;"
            ).fetchone() is None:
                computed = (max(0, (first[1] - SORT_SEQ_MAX_DRIFT_MS) // 1000), last[1] // 1000)
        except sqlite3.Error:
            computed = None

        if self._shard_version_key(source_key, db_conn, schema) != ver_before:
            self._shard_sort_seq_version.pop(source_key, None)
            self._shard_sort_seq_bounds.pop(source_key, None)
            self._table_time_bounds, self._table_time_bounds_version = None, ()
            return None
        shard_cache[table_name] = computed
        return computed

    def get_table_time_bounds(self) -> Mapping[str, Tuple[Optional[int], Optional[int]]]:
        """Return read-only {table_name: (min_lower_ts, max_upper_ts)} across all shards."""
        with self._lock:
            if not self.discover_shards():
                return types.MappingProxyType({})
            conn, overflow = self.get_connection(), (self.get_overflow_tables() if self._overflow_shards else {})
            if (ver_before := self.all_shards_version_key()) is None:
                self._table_time_bounds, self._table_time_bounds_version = None, ()
                return types.MappingProxyType({})
            if self._table_time_bounds is not None and self._table_time_bounds_version == ver_before:
                return self._table_time_bounds
            for key, sconn, sc in [(sc, conn, sc) for sc in self._attached_schemas] + ([(lbl, oc, None) for lbl, oc in self.iter_overflow_connections()] if self._overflow_shards else []):
                if self._refresh_shard_bounds_cache(key, sconn, sc)[0] is None:
                    return types.MappingProxyType({})

            bounds_map: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
            for tname in set(self._table_shards) | set(overflow):
                sbs = [self.get_shard_sort_seq_bounds(sconn, skey, sc, tname, assume_fresh=True) for sconn, skey, sc in [(conn, sc, sc) for sc in self._table_shards.get(tname, ())] + [(oc, lbl, None) for lbl, oc in overflow.get(tname, ())]]
                if any(sb is None for sb in sbs):
                    bounds_map[tname] = (None, None)
                else:
                    nz = [sb for sb in sbs if sb is not None and sb != (0, 0)]
                    bounds_map[tname] = (min(sb[0] for sb in nz), max(sb[1] for sb in nz)) if nz else (0, 0)

            if self.all_shards_version_key() != ver_before:
                self._table_time_bounds, self._table_time_bounds_version = None, ()
                return types.MappingProxyType({})
            self._table_time_bounds, self._table_time_bounds_version = types.MappingProxyType(bounds_map), ver_before
            return self._table_time_bounds

    def fetch_shard_top_k_by_sort_seq(
        self, db_conn: sqlite3.Connection, source_key: str, schema: Optional[str], table_name: str, *,
        cols_sql: str, create_time_idx: int, sort_seq_idx: int, where_clauses: List[str], params: List[Any], limit: int,
        since_time: Optional[int] = None, until_time: Optional[int] = None, assume_fresh: bool = False,
    ) -> Optional[List[Any]]:
        """Fetch an exact DESC superset of top-K rows by create_time using a proven sort_seq index."""
        if limit <= 0:
            return []
        if (bounds := self.get_shard_sort_seq_bounds(db_conn, source_key, schema, table_name, assume_fresh=assume_fresh)) is None:
            return None
        if bounds == (0, 0) or (since_time is not None and since_time > bounds[1]) or (until_time is not None and until_time < bounds[0]):
            return []

        tbl_ref = f'{schema}."{table_name.replace(chr(34), chr(34) * 2)}"' if schema else f'"{table_name.replace(chr(34), chr(34) * 2)}"'
        sql_clauses, sql_params = list(where_clauses), list(params)
        if since_time is not None and since_time > 0 and (lo_ms := sort_seq_bound_ms(since_time)) is not None:
            sql_clauses.append("sort_seq >= ?")
            sql_params.append(lo_ms)
        if until_time is not None and (hi_ms := sort_seq_bound_ms(until_time, upper=True)) is not None:
            sql_clauses.append("sort_seq <= ?")
            sql_params.append(hi_ms)

        def _exec(clauses: List[str], qparams: List[Any], lim: Optional[int]) -> List[Any]:
            w_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            return db_conn.execute(f"SELECT {cols_sql} FROM {tbl_ref} {w_sql} ORDER BY sort_seq DESC{' LIMIT ?' if lim is not None else ''};", (*qparams, lim) if lim is not None else tuple(qparams)).fetchall()

        rows = _exec(sql_clauses, sql_params, limit + 1)
        if not rows or len(rows) <= limit:
            return rows
        min_ct = min(r[create_time_idx] for r in rows[:limit])
        if rows[limit][sort_seq_idx] < min_ct * 1000:
            return rows[:limit]
        return None if (cut_ms := sort_seq_bound_ms(min_ct)) is None else _exec([*sql_clauses, "sort_seq >= ?"], [*sql_params, cut_ms], None)

    def _close_internal(self) -> None:
        """Internal close without acquiring lock (caller must hold lock)."""
        for _, oconn in self._overflow_conns.values():
            try:
                oconn.close()
            except Exception:
                pass
        self._overflow_conns.clear()

        for _, sconn in self._shard_conns.values():
            try:
                sconn.close()
            except Exception:
                pass
        self._shard_conns.clear()

        if self._connection is not None:
            try:
                self._connection.close()
            except Exception:
                pass
            self._connection = None

        self._shards = []
        self._shard_state = ()
        self._attached_schemas = []
        self._shard_labels = {}
        self._table_shards = {}
        self._inventory_incomplete = False
        self._created_views = set()
        self._overflow_shards = []
        self._overflow_tables = None
        self._query_only_enabled = False
        self._pin_fresh = False
        self._pin_tx_conns.clear()
        self._pin_created_views.clear()
        self._pin_shard_fps.clear()
        self._source_paths = {}
        self._opened_file_ids = {}
        self._schema_versions = {}
        self._sort_seq_indexed = set()
        self._tables_missing_wcdb_ct = set()
        self._sort_seq_meta_loaded = False
        self._shard_sort_seq_version.clear()
        self._shard_sort_seq_bounds.clear()
        self._table_time_bounds = None
        self._table_time_bounds_version = ()

    def _covers_path(self, target_path: Path | str) -> bool:
        """Return True if *target_path* lies within this manager's message shard directory."""
        try:
            resolved_target = Path(target_path).resolve()
            resolved_dir = self.message_dir.resolve()
        except OSError:
            return False
        if resolved_target == resolved_dir or resolved_target.is_relative_to(resolved_dir):
            return True
        return any(shard.resolve() == resolved_target for shard in self._shards)

    def release_for_replace(self, target_path: Path | str) -> bool:
        """Close open SQLite shard handles if *target_path* targets a managed shard."""
        if not self._covers_path(target_path):
            return False
        with self._lock:
            has_open = (
                self._connection is not None
                or bool(self._overflow_conns)
                or bool(self._shard_conns)
            )
            if not has_open:
                return False
            self._close_internal()
            return True

    @contextmanager
    def suspend_for_replace(self, target_path: Path | str) -> Iterator[bool]:
        """Hold shard lock and close open handles while an in-process replace swaps *target_path*."""
        if not self._covers_path(target_path):
            yield False
            return
        with self._lock:
            has_open = (
                self._connection is not None
                or bool(self._overflow_conns)
                or bool(self._shard_conns)
            )
            if has_open:
                self._close_internal()
            yield has_open

    def close(self) -> None:
        """Close connection and release file descriptors."""
        with self._lock:
            self._close_internal()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

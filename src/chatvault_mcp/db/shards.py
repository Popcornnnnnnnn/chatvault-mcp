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

from contextlib import contextmanager
import hashlib
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from chatvault_mcp.platform.fs import register_replace_suspender
from chatvault_mcp.privacy import redact_sensitive

logger = logging.getLogger("chatvault_mcp.db.shards")

_EAGER_VIEW_THRESHOLD = 32
_SHARD_NUM_RE = re.compile(r"message_([0-9]+)\.db")
_SORT_SEQ_INDEX_RE = re.compile(
    r"\(\s*\"?sort_seq\"?\s*(?:ASC|DESC)?\s*(?:,|\))",
    re.IGNORECASE,
)
SORT_SEQ_MIN_EPOCH = 1_000_000_000
SORT_SEQ_MAX_DRIFT_MS = 3_600_000
SORT_SEQ_MAX_DRIFT_SEC = SORT_SEQ_MAX_DRIFT_MS // 1000


def sqlite_file_fingerprint(path: Path) -> Tuple[Any, ...]:
    """Read-only change fingerprint for a SQLite DB and its WAL/SHM/journal sidecars.

    Detects whole-DB replacement (dev/ino), same-second same-size writes (ctime_ns +
    SQLite header change counter bytes 24..28 & 92..96), and WAL/cross-process commits
    (-wal header/tail and -shm 96-byte WAL-index header).
    """
    parts: List[Any] = []
    try:
        st = os.stat(path)
        hdr_sig = b""
        if st.st_size >= 100:
            with open(path, "rb") as fh:
                hdr = fh.read(100)
            hdr_sig = hdr[24:28] + hdr[92:96]
        elif st.st_size > 0:
            with open(path, "rb") as fh:
                hdr_sig = fh.read(st.st_size)
        parts.append(
            (path, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size), hdr_sig)
        )
    except OSError:
        parts.append((path, 0, 0, -1, -1, -1, b""))

    wal_path = Path(f"{path}-wal")
    try:
        wst = os.stat(wal_path)
        wal_sig = b""
        if wst.st_size > 0:
            with open(wal_path, "rb") as wfh:
                wal_hdr = wfh.read(32)
                if wst.st_size > 32:
                    tail_sz = min(64, wst.st_size - 32)
                    wfh.seek(wst.st_size - tail_sz)
                    wal_sig = wal_hdr + wfh.read(tail_sz)
                else:
                    wal_sig = wal_hdr
        parts.append(
            (wal_path, int(wst.st_dev), int(wst.st_ino), int(wst.st_mtime_ns), int(wst.st_ctime_ns), int(wst.st_size), wal_sig)
        )
    except OSError:
        parts.append((wal_path, 0, 0, -1, -1, -1, b""))

    shm_path = Path(f"{path}-shm")
    try:
        sst = os.stat(shm_path)
        shm_sig = b""
        if sst.st_size > 0:
            with open(shm_path, "rb") as sfh:
                shm_sig = sfh.read(96)
        parts.append((shm_path, int(sst.st_dev), int(sst.st_ino), int(sst.st_size), shm_sig))
    except OSError:
        parts.append((shm_path, 0, 0, -1, b""))

    jrn_path = Path(f"{path}-journal")
    try:
        jst = os.stat(jrn_path)
        parts.append((jrn_path, int(jst.st_dev), int(jst.st_ino), int(jst.st_mtime_ns), int(jst.st_ctime_ns), int(jst.st_size)))
    except OSError:
        parts.append((jrn_path, 0, 0, -1, -1, -1))

    return tuple(parts)


def is_sort_seq_ms_aligned(create_time: object, sort_seq: object) -> bool:
    """Return True if (create_time, sort_seq) follows WeChat 4.x ms-epoch ordering."""
    if type(create_time) is not int or type(sort_seq) is not int:
        return False
    if create_time < SORT_SEQ_MIN_EPOCH:
        return False
    diff = sort_seq - create_time * 1000
    return 0 <= diff <= SORT_SEQ_MAX_DRIFT_MS


def md5_table(username: str) -> str:
    """Generate Msg_<hash> table name from talker username."""
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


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

    def __init__(self, message_dir: Path | str):
        self.message_dir = Path(message_dir)
        self._lock = threading.RLock()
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
        self._sort_seq_indexed: Set[Tuple[str, str]] = set()
        self._tables_missing_wcdb_ct: Set[str] = set()
        self._shard_sort_seq_version: Dict[str, Any] = {}
        self._shard_sort_seq_bounds: Dict[str, Dict[str, Optional[Tuple[int, int]]]] = {}
        # Persists verified per-shard bounds across connection reopens keyed by (path, file_fp)
        # so updating one active shard never forces re-verifying unchanged historical shards.
        self._persisted_shard_bounds: Dict[Path, Tuple[Tuple[Any, ...], Dict[str, Optional[Tuple[int, int]]]]] = {}
        self._table_time_bounds_version: Tuple[Any, ...] = ()
        self._table_time_bounds: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]] = None
        register_replace_suspender(self, ShardManager.suspend_for_replace)

    @property
    def lock(self) -> threading.RLock:
        """Thread synchronization lock for shared connection operations."""
        return self._lock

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
        main_shard = shards[0]
        # Open in read-only URI mode to prevent journal/wal creation on main shard
        conn = sqlite3.connect(
            f"{main_shard.resolve().as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row

        schemas = ["main"]
        # SQLite schema aliases follow attachment order. Sender dictionaries
        # follow file numbers, which need not be contiguous or start at zero.
        self._shard_labels = {"main": _shard_label(main_shard, 0)}
        self._source_paths = {"main": main_shard}
        for idx, shard_path in enumerate(shards[1:], start=1):
            schema_name = f"shard_{idx}"
            try:
                conn.execute(
                    f"ATTACH DATABASE ? AS {schema_name};",
                    (f"{shard_path.resolve().as_uri()}?mode=ro",),
                )
                schemas.append(schema_name)
                self._shard_labels[schema_name] = _shard_label(shard_path, idx)
                self._source_paths[schema_name] = shard_path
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

        # Discover all Msg_% tables and existing sort_seq indexes across attached schemas
        table_owners: Dict[str, List[str]] = {}
        sort_seq_indexed: Set[Tuple[str, str]] = set()
        missing_wcdb_ct: Set[str] = set()
        for schema in schemas:
            try:
                cur = conn.execute(
                    f"SELECT name, sql FROM {schema}.sqlite_master WHERE type='table' AND name LIKE 'Msg_%';"
                )
                for row in cur.fetchall():
                    tname = row[0]
                    tbl_sql = row[1] or ""
                    table_owners.setdefault(tname, []).append(schema)
                    if "wcdb_ct_message_content" not in tbl_sql.lower():
                        missing_wcdb_ct.add(tname)
                idx_cur = conn.execute(
                    f"SELECT tbl_name, sql FROM {schema}.sqlite_master "
                    "WHERE type='index' AND tbl_name LIKE 'Msg_%' AND sql IS NOT NULL;"
                )
                for tbl_name, idx_sql in idx_cur.fetchall():
                    if idx_sql and _SORT_SEQ_INDEX_RE.search(idx_sql):
                        sort_seq_indexed.add((schema, tbl_name))
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
                self._inventory_incomplete = True
                logger.warning("Error discovering tables in schema %s: %s", schema, e)

        self._table_shards = table_owners
        self._sort_seq_indexed = sort_seq_indexed
        self._tables_missing_wcdb_ct = missing_wcdb_ct
        self._shard_sort_seq_version.clear()
        self._shard_sort_seq_bounds.clear()
        self._table_time_bounds = None
        self._table_time_bounds_version = ()

        # Eagerly create TEMP VIEWs only for small DBs; lazy-create on demand for >32 tables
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
            current_shards = self.discover_shards()
            current_state = self._shard_fingerprints(current_shards)
            if (
                self._connection is None
                or current_shards != self._shards
                or current_state != self._shard_state
            ):
                self._close_internal()
                self._connection = self._init_connection()
            return self._connection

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
                    oconn = self._open_ro_shard(shard_path)
                    if oconn is None:
                        continue
                    label = _shard_label(shard_path, base_idx + offset)
                    cached = (label, oconn)
                    self._overflow_conns[shard_path] = cached
                    self._source_paths[label] = shard_path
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
                return self._overflow_tables

            table_map: Dict[str, List[Tuple[str, sqlite3.Connection]]] = {}
            for label, oconn in self.iter_overflow_connections():
                try:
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

    def _shard_version_key(
        self, source_key: str, db_conn: sqlite3.Connection, schema: Optional[str]
    ) -> Tuple[Any, ...]:
        """Combine file/WAL/SHM fingerprint with SQLite PRAGMA data_version for one shard."""
        p = self._source_paths.get(source_key)
        file_fp = sqlite_file_fingerprint(p) if p is not None else ()
        try:
            pragma = f"PRAGMA {schema}.data_version;" if schema else "PRAGMA data_version;"
            dv_row = db_conn.execute(pragma).fetchone()
            dv = int(dv_row[0]) if dv_row and dv_row[0] is not None else -1
        except sqlite3.Error:
            dv = -1
        return (file_fp, dv)

    def all_shards_version_key(self) -> Tuple[Any, ...]:
        """Snapshot version across all attached and overflow shards (file + data_version)."""
        with self._lock:
            if not self.discover_shards():
                return ()
            conn = self.get_connection()
            items: List[Tuple[str, Tuple[Any, ...]]] = [
                (sc, self._shard_version_key(sc, conn, sc)) for sc in self._attached_schemas
            ]
            if self._overflow_shards:
                for label, oconn in self.iter_overflow_connections():
                    items.append((label, self._shard_version_key(label, oconn, None)))
            return tuple(items)

    def _ensure_shard_cache_fresh(
        self, source_key: str, db_conn: sqlite3.Connection, schema: Optional[str]
    ) -> Dict[str, Optional[Tuple[int, int]]]:
        ver = self._shard_version_key(source_key, db_conn, schema)
        prev_ver = self._shard_sort_seq_version.get(source_key)
        if prev_ver != ver:
            self._shard_sort_seq_version[source_key] = ver
            self._table_time_bounds = None
            p = self._source_paths.get(source_key)
            file_fp = ver[0]
            restored: Dict[str, Optional[Tuple[int, int]]] = {}
            # Only restore persisted bounds on fresh connection open (prev_ver is None);
            # if data_version changed on a live connection, always re-verify.
            if prev_ver is None and p is not None and file_fp:
                prev = self._persisted_shard_bounds.get(p)
                if prev is not None and prev[0] == file_fp:
                    restored = dict(prev[1])
                else:
                    self._persisted_shard_bounds[p] = (file_fp, restored)
            elif p is not None and file_fp:
                self._persisted_shard_bounds[p] = (file_fp, restored)
            self._shard_sort_seq_bounds[source_key] = restored
        return self._shard_sort_seq_bounds[source_key]

    def get_shard_sort_seq_bounds(
        self,
        db_conn: sqlite3.Connection,
        source_key: str,
        schema: Optional[str],
        table_name: str,
        *,
        assume_fresh: bool = False,
    ) -> Optional[Tuple[int, int]]:
        """Return (min_lower_ts, max_upper_ts) ONLY after proving EVERY row is ms-aligned.

        Returns (0, 0) for an empty indexed table, or None if unindexed or if ANY row
        violates `create_time >= 1e9` and `0 <= sort_seq - create_time * 1000 <= 3_600_000`.
        Result is cached per shard keyed by (file/WAL/SHM fingerprint, PRAGMA data_version).
        Caller must hold ``self._lock``.
        """
        if assume_fresh and source_key in self._shard_sort_seq_bounds:
            shard_cache = self._shard_sort_seq_bounds[source_key]
        else:
            shard_cache = self._ensure_shard_cache_fresh(source_key, db_conn, schema)
        if table_name in shard_cache:
            return shard_cache[table_name]
        if (source_key, table_name) not in self._sort_seq_indexed:
            shard_cache[table_name] = None
            return None

        safe_tname = table_name.replace('"', '""')
        tbl_ref = f'{schema}."{safe_tname}"' if schema else f'"{safe_tname}"'
        try:
            first_row = db_conn.execute(
                f"SELECT create_time, sort_seq FROM {tbl_ref} ORDER BY sort_seq ASC LIMIT 1;"
            ).fetchone()
            if first_row is None:
                shard_cache[table_name] = (0, 0)
                return (0, 0)
            last_row = db_conn.execute(
                f"SELECT create_time, sort_seq FROM {tbl_ref} ORDER BY sort_seq DESC LIMIT 1;"
            ).fetchone()
            if last_row is None or not (
                is_sort_seq_ms_aligned(first_row[0], first_row[1])
                and is_sort_seq_ms_aligned(last_row[0], last_row[1])
            ):
                shard_cache[table_name] = None
                return None

            # Full-table proof: reject if ANY row anywhere violates ms-epoch alignment
            violation = db_conn.execute(
                f"SELECT 1 FROM {tbl_ref} "
                "WHERE typeof(create_time) != 'integer' "
                "OR typeof(sort_seq) != 'integer' "
                f"OR create_time < {SORT_SEQ_MIN_EPOCH} "
                "OR sort_seq < create_time * 1000 "
                f"OR sort_seq > (create_time + {SORT_SEQ_MAX_DRIFT_SEC}) * 1000 "
                "LIMIT 1;"
            ).fetchone()
            if violation is not None:
                shard_cache[table_name] = None
                return None
        except sqlite3.Error:
            shard_cache[table_name] = None
            return None

        bounds = (max(0, (first_row[1] - SORT_SEQ_MAX_DRIFT_MS) // 1000), last_row[1] // 1000)
        shard_cache[table_name] = bounds
        p = self._source_paths.get(source_key)
        ver = self._shard_sort_seq_version.get(source_key)
        if p is not None and ver is not None and ver[0]:
            self._persisted_shard_bounds[p] = (ver[0], shard_cache)
        return bounds

    def get_table_time_bounds(self) -> Dict[str, Tuple[Optional[int], Optional[int]]]:
        """Return cached {table_name: (min_lower_ts, max_upper_ts)} across all shards.

        Tables with any unverified/unaligned shard map to (None, None) and are never pruned.
        """
        with self._lock:
            if not self.discover_shards():
                return {}
            conn = self.get_connection()
            overflow = self.get_overflow_tables() if self._overflow_shards else {}
            ver = self.all_shards_version_key()
            if self._table_time_bounds is not None and self._table_time_bounds_version == ver:
                return self._table_time_bounds

            # Refresh each shard's cache ONCE up front so per-table lookups skip redundant PRAGMAs
            for sc in self._attached_schemas:
                self._ensure_shard_cache_fresh(sc, conn, sc)
            if self._overflow_shards:
                for label, oconn in self.iter_overflow_connections():
                    self._ensure_shard_cache_fresh(label, oconn, None)

            bounds_map: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
            all_tables = set(self._table_shards.keys()) | set(overflow.keys())
            for tname in all_tables:
                min_lo: Optional[int] = None
                max_hi: Optional[int] = None
                unbounded = False
                for schema in self._table_shards.get(tname, ()):
                    sb = self.get_shard_sort_seq_bounds(
                        conn, schema, schema, tname, assume_fresh=True
                    )
                    if sb is None:
                        unbounded = True
                        break
                    if sb != (0, 0):
                        min_lo = sb[0] if min_lo is None else min(min_lo, sb[0])
                        max_hi = sb[1] if max_hi is None else max(max_hi, sb[1])
                if not unbounded:
                    for label, oconn in overflow.get(tname, ()):
                        sb = self.get_shard_sort_seq_bounds(
                            oconn, label, None, tname, assume_fresh=True
                        )
                        if sb is None:
                            unbounded = True
                            break
                        if sb != (0, 0):
                            min_lo = sb[0] if min_lo is None else min(min_lo, sb[0])
                            max_hi = sb[1] if max_hi is None else max(max_hi, sb[1])
                if unbounded:
                    bounds_map[tname] = (None, None)
                elif min_lo is None or max_hi is None:
                    bounds_map[tname] = (0, 0)
                else:
                    bounds_map[tname] = (min_lo, max_hi)

            self._table_time_bounds = bounds_map
            self._table_time_bounds_version = ver
            return bounds_map

    def fetch_shard_top_k_by_sort_seq(
        self,
        db_conn: sqlite3.Connection,
        source_key: str,
        schema: Optional[str],
        table_name: str,
        *,
        cols_sql: str,
        local_id_idx: int,
        create_time_idx: int,
        sort_seq_idx: int,
        where_clauses: List[str],
        params: List[Any],
        limit: int,
        descending: bool,
        since_time: Optional[int] = None,
        until_time: Optional[int] = None,
        fallback_cols_sql: Optional[str] = None,
        assume_fresh: bool = False,
    ) -> Optional[List[Any]]:
        """Fetch an exact superset of top-K rows by create_time using a proven sort_seq index."""
        if limit <= 0:
            return []
        bounds = self.get_shard_sort_seq_bounds(
            db_conn, source_key, schema, table_name, assume_fresh=assume_fresh
        )
        if bounds is None:
            return None
        if bounds == (0, 0):
            return []
        min_lo, max_hi = bounds
        if since_time is not None and since_time > max_hi:
            return []
        if until_time is not None and until_time < min_lo:
            return []

        safe_tname = table_name.replace('"', '""')
        tbl_ref = f'{schema}."{safe_tname}"' if schema else f'"{safe_tname}"'
        dir_sql = "DESC" if descending else "ASC"

        def _exec(clauses: List[str], qparams: List[Any], lim: Optional[int]) -> List[Any]:
            w_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            lim_sql = " LIMIT ?" if lim is not None else ""
            exec_params = (*qparams, lim) if lim is not None else tuple(qparams)
            sql = f"SELECT {cols_sql} FROM {tbl_ref} {w_sql} ORDER BY sort_seq {dir_sql}{lim_sql};"
            try:
                return db_conn.execute(sql, exec_params).fetchall()
            except sqlite3.OperationalError as exc:
                if fallback_cols_sql is None or "WCDB_CT_message_content" not in str(exc):
                    raise
                fb_sql = (
                    f"SELECT {fallback_cols_sql} FROM {tbl_ref} {w_sql} "
                    f"ORDER BY sort_seq {dir_sql}{lim_sql};"
                )
                return db_conn.execute(fb_sql, exec_params).fetchall()

        sql_clauses = list(where_clauses)
        sql_params = list(params)
        if since_time is not None and since_time > 0:
            sql_clauses.append("sort_seq >= ?")
            sql_params.append(int(since_time) * 1000)
        if until_time is not None:
            sql_clauses.append("sort_seq <= ?")
            sql_params.append((int(until_time) + SORT_SEQ_MAX_DRIFT_SEC) * 1000)

        rows = _exec(sql_clauses, sql_params, limit + 1)
        if not rows or len(rows) <= limit:
            return rows

        kept = rows[:limit]
        nxt_seq = rows[limit][sort_seq_idx]
        if descending:
            min_ct = min(r[create_time_idx] for r in kept)
            if nxt_seq < min_ct * 1000:
                return kept
            min_seq = min(r[sort_seq_idx] for r in kept)
            sweep_clauses = [*sql_clauses, "sort_seq >= ? AND sort_seq <= ?"]
            sweep_params = [*sql_params, min_ct * 1000, min_seq]
        else:
            max_ct = max(r[create_time_idx] for r in kept)
            if nxt_seq > (max_ct + SORT_SEQ_MAX_DRIFT_SEC) * 1000:
                return kept
            max_seq = max(r[sort_seq_idx] for r in kept)
            sweep_clauses = [*sql_clauses, "sort_seq >= ? AND sort_seq <= ?"]
            sweep_params = [*sql_params, max_seq, (max_ct + SORT_SEQ_MAX_DRIFT_SEC) * 1000]

        extra_rows = _exec(sweep_clauses, sweep_params, None)
        if extra_rows:
            seen_lids = {r[local_id_idx] for r in rows}
            for r in extra_rows:
                if r[local_id_idx] not in seen_lids:
                    seen_lids.add(r[local_id_idx])
                    rows.append(r)
        return rows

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
        self._source_paths = {}
        self._sort_seq_indexed = set()
        self._tables_missing_wcdb_ct = set()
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

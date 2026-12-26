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
SORT_SEQ_MIN_EPOCH, SORT_SEQ_MAX_DRIFT_MS, _SQLITE_MAX_INT = 1_000_000_000, 3_600_000, (1 << 63) - 1
SORT_SEQ_MAX_DRIFT_SEC = SORT_SEQ_MAX_DRIFT_MS // 1000


def sort_seq_bound_ms(ts: int, *, upper: bool = False) -> Optional[int]:
    """Convert epoch seconds to SQLite-safe ms sort_seq bound, or None on 64-bit overflow."""
    ms = (int(ts) + (SORT_SEQ_MAX_DRIFT_SEC if upper else 0)) * 1000
    return ms if 0 <= ms <= _SQLITE_MAX_INT else None


def md5_table(username: str) -> str:
    """Generate Msg_<hash> table name from talker username."""
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


class SnapshotUnstable(sqlite3.OperationalError):
    """The databases were replaced during every attempt to read them."""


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

    def __init__(self, message_dir: Path | str):
        self.message_dir = Path(message_dir)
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
        self._opened_ok: bool = False
        self._sort_seq_indexed: Set[Tuple[str, str]] = set()
        self._tables_missing_wcdb_ct: Set[str] = set()
        self._sort_seq_meta_loaded = False
        self._shard_sort_seq_bounds: Dict[str, Dict[str, Optional[Tuple[int, int]]]] = {}
        self._table_time_bounds: Optional[Mapping[str, Tuple[Optional[int], Optional[int]]]] = None
        register_replace_suspender(self, ShardManager.suspend_for_replace)

    @property
    def lock(self) -> threading.RLock:
        """Thread synchronization lock for shared connection operations."""
        return self._lock

    @contextmanager
    def pinned(self) -> Iterator[None]:
        """Hold the lock and keep one connection for a whole read.

        A sync in another process can republish shards mid-scan. Without the pin, the next
        lookup would close the connection that the running cursors still use.
        """
        with self._lock:
            self._pins += 1
            try:
                yield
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

    def _verify_opened(self, shard_path: Path, pre_id: Tuple[int, int, int, int]) -> None:
        expected = next((fp[1:] for fp in self._shard_state if fp[0] == shard_path), None)
        if pre_id[2] < 0 or pre_id != expected or pre_id != self._shard_fingerprints([shard_path])[0][1:]:
            self._opened_ok = False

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
        self._opened_ok = True
        main_shard = shards[0]
        pre_id = self._shard_fingerprints([main_shard])[0][1:]
        # Open in read-only URI mode to prevent journal/wal creation on main shard
        conn = sqlite3.connect(
            f"{main_shard.resolve().as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        self._verify_opened(main_shard, pre_id)

        schemas = ["main"]
        # SQLite schema aliases follow attachment order. Sender dictionaries
        # follow file numbers, which need not be contiguous or start at zero.
        self._shard_labels = {"main": _shard_label(main_shard, 0)}
        for idx, shard_path in enumerate(shards[1:], start=1):
            schema_name = f"shard_{idx}"
            try:
                p_id = self._shard_fingerprints([shard_path])[0][1:]
                conn.execute(
                    f"ATTACH DATABASE ? AS {schema_name};",
                    (f"{shard_path.resolve().as_uri()}?mode=ro",),
                )
                self._verify_opened(shard_path, p_id)
                schemas.append(schema_name)
                self._shard_labels[schema_name] = _shard_label(shard_path, idx)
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

        # Discover all Msg_% tables across attached schemas
        table_owners: Dict[str, List[str]] = {}
        for schema in schemas:
            try:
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
    def _shard_fingerprints(shards: List[Path]) -> Tuple[Tuple[Path, int, int, int, int], ...]:
        fps: List[Tuple[Path, int, int, int, int]] = []
        for p in shards:
            try:
                st = os.stat(p)
                fps.append((p, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                fps.append((p, 0, 0, -1, -1))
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
            ):
                self._close_internal()
                self._connection = self._init_connection()
            self._pin_fresh = self._pins > 0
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

    def _open_cached_overflow(self, shard_path: Path, idx: int) -> Optional[Tuple[str, sqlite3.Connection]]:
        cached = self._overflow_conns.get(shard_path)
        if cached is None:
            pre_id = self._shard_fingerprints([shard_path])[0][1:]
            if (oconn := self._open_ro_shard(shard_path)) is None:
                return None
            self._verify_opened(shard_path, pre_id)
            cached = self._overflow_conns[shard_path] = (_shard_label(shard_path, idx), oconn)
        return cached

    def iter_overflow_connections(self) -> Iterator[Tuple[str, sqlite3.Connection]]:
        """Yield (shard_label, connection) for each valid shard beyond SQLite ATTACH limit."""
        with self._lock:
            if not self.discover_shards():
                return iter(())
            self.get_connection()
            if not self._overflow_shards:
                return iter(())
            base_idx = len(self._shards) - len(self._overflow_shards)
            items = [
                cached
                for offset, shard_path in enumerate(self._overflow_shards)
                if (cached := self._open_cached_overflow(shard_path, base_idx + offset)) is not None
            ]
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
                    if (cached := self._open_cached_overflow(shard_path, idx)) is not None:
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
                    for obj_type, obj_name, tbl_name, obj_sql in oconn.execute(
                        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE tbl_name LIKE 'Msg_%' AND type IN ('table','index');"
                    ).fetchall():
                        if obj_type == "table":
                            table_map.setdefault(obj_name, []).append((label, oconn))
                        elif obj_type == "index" and obj_sql and _SORT_SEQ_INDEX_RE.search(obj_sql):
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

    def all_shards_current(self) -> bool:
        with self._lock:
            return self._opened_ok and self.connection_is_current()

    def has_cached_table_time_bounds(self) -> bool:
        with self._lock:
            return self._table_time_bounds is not None and self.all_shards_current()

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

    def _clear_bounds(self) -> None:
        self._shard_sort_seq_bounds.clear()
        self._table_time_bounds = None

    def get_shard_sort_seq_bounds(self, db_conn: sqlite3.Connection, source_key: str, schema: Optional[str], table_name: str, *, assume_fresh: bool = False) -> Optional[Tuple[int, int]]:
        self._ensure_sort_seq_meta()
        if not assume_fresh and not self.all_shards_current():
            self._clear_bounds()
            return None
        shard_cache = self._shard_sort_seq_bounds.setdefault(source_key, {})
        if table_name in shard_cache:
            return shard_cache[table_name]
        if (source_key, table_name) not in self._sort_seq_indexed:
            if assume_fresh or self.all_shards_current():
                shard_cache[table_name] = None
            return None
        ref = f'{schema}."{table_name.replace(chr(34), chr(34) * 2)}"' if schema else f'"{table_name.replace(chr(34), chr(34) * 2)}"'
        aligned = lambda r: type(r[0]) is int and type(r[1]) is int and r[0] >= SORT_SEQ_MIN_EPOCH and 0 <= r[1] - r[0] * 1000 <= SORT_SEQ_MAX_DRIFT_MS  # noqa: E731
        computed: Optional[Tuple[int, int]] = None
        try:
            first = db_conn.execute(f"SELECT create_time, sort_seq FROM {ref} ORDER BY sort_seq ASC LIMIT 1;").fetchone()
            if first is None:
                computed = (0, 0)
            elif (last := db_conn.execute(f"SELECT create_time, sort_seq FROM {ref} ORDER BY sort_seq DESC LIMIT 1;").fetchone()) is not None and aligned(first) and aligned(last) and db_conn.execute(
                f"SELECT 1 FROM {ref} WHERE typeof(create_time)!='integer' OR typeof(sort_seq)!='integer' OR create_time<{SORT_SEQ_MIN_EPOCH} OR sort_seq<create_time*1000 OR sort_seq>(create_time+{SORT_SEQ_MAX_DRIFT_SEC})*1000 LIMIT 1;"
            ).fetchone() is None:
                computed = (max(0, (first[1] - SORT_SEQ_MAX_DRIFT_MS) // 1000), last[1] // 1000)
        except sqlite3.Error:
            return None
        if not assume_fresh and not self.all_shards_current():
            self._clear_bounds()
            return None
        shard_cache[table_name] = computed
        return computed

    def get_table_time_bounds(self) -> Mapping[str, Tuple[Optional[int], Optional[int]]]:
        """Return read-only {table_name: (min_lower_ts, max_upper_ts)} across all shards."""
        with self._lock:
            if not self.discover_shards():
                return types.MappingProxyType({})
            conn, overflow = self.get_connection(), (self.get_overflow_tables() if self._overflow_shards else {})
            if not self.all_shards_current():
                self._clear_bounds()
                return types.MappingProxyType({})
            if self._table_time_bounds is not None:
                return self._table_time_bounds
            bounds_map: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
            for tname in set(self._table_shards) | set(overflow):
                sbs = [self.get_shard_sort_seq_bounds(sconn, skey, sc, tname, assume_fresh=True) for sconn, skey, sc in [(conn, sc, sc) for sc in self._table_shards.get(tname, ())] + [(oc, lbl, None) for lbl, oc in overflow.get(tname, ())]]
                nz = [sb for sb in sbs if sb is not None and sb != (0, 0)]
                bounds_map[tname] = (None, None) if any(sb is None for sb in sbs) else ((min(sb[0] for sb in nz), max(sb[1] for sb in nz)) if nz else (0, 0))
            if not self.all_shards_current():
                self._clear_bounds()
                return types.MappingProxyType({})
            self._table_time_bounds = types.MappingProxyType(bounds_map)
            return self._table_time_bounds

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
        self._opened_ok = False
        self._sort_seq_indexed = set()
        self._tables_missing_wcdb_ct = set()
        self._sort_seq_meta_loaded = False
        self._shard_sort_seq_bounds.clear()
        self._table_time_bounds = None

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

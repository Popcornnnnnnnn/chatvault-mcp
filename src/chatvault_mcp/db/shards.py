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
import functools
import hashlib
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from chatvault_mcp.env import include_biz_messages
from chatvault_mcp.platform.fs import register_replace_suspender
from chatvault_mcp.privacy import redact_sensitive

logger = logging.getLogger("chatvault_mcp.db.shards")

_EAGER_VIEW_THRESHOLD = 32
_BIZ_OPTIONAL_COLUMNS = ("source", "compress_content", "WCDB_CT_message_content", "status", "sort_seq")
_SHARD_NUM_RE = re.compile(r"message_([0-9]+)\.db")
_BIZ_SHARD_NUM_RE = re.compile(r"biz_message_([0-9]+)\.db")


def md5_table(username: str) -> str:
    """Generate Msg_<hash> table name from talker username."""
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def discover_message_shards(directory: Path) -> List[Path]:
    """Share file order and labels between SQLite views and sender resolution."""
    include_biz = include_biz_messages()
    candidates = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                biz = entry.name.startswith("biz_")
                if biz and not include_biz:
                    continue
                match = (_BIZ_SHARD_NUM_RE if biz else _SHARD_NUM_RE).fullmatch(entry.name)
                if match and entry.is_file(follow_symlinks=False):
                    digits = match.group(1)
                    candidates.append((biz, int(digits), len(digits), Path(entry.path)))
    except FileNotFoundError:
        return []
    return [p for _, _, _, p in sorted(candidates)]


class SnapshotUnstable(sqlite3.OperationalError):
    """The databases were replaced during every attempt to read them."""


def read_uri(path: Path, *, standalone: bool = False) -> str:
    """Avoid SQLite creating sidecars when reading a closed, atomically published snapshot."""
    path = path.resolve()
    uri = path.as_uri() + "?mode=ro"
    if not standalone:
        return uri
    # immutable=1 ignores journals, so never use it on an uncheckpointed database.
    for suffix in ("-wal", "-journal"):
        try:
            if Path(str(path) + suffix).stat().st_size:
                raise SnapshotUnstable("Snapshot has a pending SQLite journal. Retry after sync completes.")
        except FileNotFoundError:
            pass
    return uri + "&immutable=1"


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
    bm = _BIZ_SHARD_NUM_RE.fullmatch(shard_path.name)
    if bm:
        return f"biz_{bm.group(1)}"
    return f"shard_{fallback_idx}"


class TableStats(NamedTuple):
    count: int
    first: Optional[int]
    last: Optional[int]
    bounded: bool


class ShardManager:
    """Manages SQLite connections attached to all message_*.db shards.

    Constructs TEMP VIEW unions with '_shard' column tag to enable
    seamless querying across annual shards while eliminating connection leaks.
    """

    def __init__(self, message_dir: Path | str, *, standalone: bool = False):
        self.standalone = standalone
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
        self._stats_cache: Dict[str, TableStats] = {}
        self._stats_version: tuple = ()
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
        """Discover sorted message_0..N.db and biz_message_0..N.db files."""
        return discover_message_shards(self.message_dir)

    def _open_ro_shard(self, shard_path: Path) -> Optional[sqlite3.Connection]:
        """Open a standalone read-only connection to a single shard, skipping corrupted DBs."""
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(
                read_uri(shard_path, standalone=self.standalone),
                uri=True,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            if shard_path.name.startswith("biz_message_"):
                # Standalone overflow readers do not use the attached union views.
                for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'Msg_*'"):
                    table = '"' + name.replace('"', '""') + '"'
                    present = {row[1].lower() for row in conn.execute(f"PRAGMA main.table_info({table})")}
                    missing = [f"NULL AS {col}" for col in _BIZ_OPTIONAL_COLUMNS if col.lower() not in present]
                    if missing:
                        conn.execute(f'CREATE TEMP VIEW {table} AS SELECT *, {", ".join(missing)} FROM main.{table}')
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
        # A legacy shard must not remove an optional column from every other source.
        optional = ["packed_info_data"]
        if any(self._shard_labels[s].startswith("biz_") for s in owner_schemas):
            optional += _BIZ_OPTIONAL_COLUMNS
        optional = [col for col in dict.fromkeys(optional) if col.lower() not in common]
        selects = []
        for schema, layout in zip(owner_schemas, layouts):
            fields = projection
            present = {name.lower() for name in layout}
            for col in optional:
                fields += f", {col}" if col.lower() in present else f", NULL AS {col}"
            selects.append(f"""SELECT {fields}, '{self._shard_labels[schema]}' AS _shard FROM {schema}."{safe_tname}" """)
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
        conn = sqlite3.connect(
            read_uri(main_shard, standalone=self.standalone),
            uri=True,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row

        schemas = ["main"]
        # SQLite schema aliases follow attachment order. Sender dictionaries
        # follow file numbers, which need not be contiguous or start at zero.
        self._shard_labels = {"main": _shard_label(main_shard, 0)}
        for idx, shard_path in enumerate(shards[1:], start=1):
            schema_name = f"shard_{idx}"
            try:
                conn.execute(
                    f"ATTACH DATABASE ? AS {schema_name};",
                    (read_uri(shard_path, standalone=self.standalone),),
                )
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
                cur = conn.execute(
                    f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name LIKE 'Msg_%';"
                )
                for row in cur.fetchall():
                    tname = row[0]
                    table_owners.setdefault(tname, []).append(schema)
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
                self._inventory_incomplete = True
                logger.warning("Error discovering tables in schema %s: %s", schema, e)

        self._table_shards = table_owners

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
            if not self._pin_fresh and not self.discover_shards():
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
        return self.ensure_table_view(table_name)

    def table_exists_anywhere(self, table_name: str) -> bool:
        """Check if conversation table exists in attached or overflow shards."""
        with self._lock:
            raw_name = table_name[2:] if table_name.startswith("v_") else table_name
            if self.table_exists(raw_name):
                return True
            return raw_name in self.get_overflow_tables()

    def table_stats(self, *, cached_only: bool = False) -> Dict[str, TableStats]:
        """Measure actual message times, independent of session metadata or sort_seq."""
        with self._lock:
            conn = self.get_connection()
            overflow = self.get_overflow_tables()

            def version() -> tuple:
                # Connection-local counters also notice commits to WAL files.
                try:
                    return tuple(
                        conn.execute(f"PRAGMA {schema}.data_version").fetchone()[0]
                        for schema in self._attached_schemas
                    ) + tuple(
                        db.execute("PRAGMA data_version").fetchone()[0]
                        for _, db in self._overflow_conns.values()
                    )
                except sqlite3.Error:
                    return ()  # Unavailable version information disables reuse.

            before = version()
            if before and self._stats_version == before:
                return self._stats_cache.copy()
            if cached_only:
                return {}

            stats = {}
            complete = not self._inventory_incomplete
            for name in self._table_shards.keys() | overflow.keys():
                quoted = '"' + name.replace('"', '""') + '"'
                sources = [(conn, f"{schema}.{quoted}") for schema in self._table_shards.get(name, ())]
                sources.extend((db, quoted) for _, db in overflow.get(name, ()))
                count, first, last, bounded = 0, None, None, True
                for db, table in sources:
                    try:
                        size, lo, hi, valid = db.execute(
                            "SELECT COUNT(*), MIN(CASE WHEN create_time > 0 THEN create_time END), "
                            "MAX(CASE WHEN create_time > 0 THEN create_time END), "
                            "COUNT(CASE WHEN typeof(create_time)='integer' AND create_time > 0 THEN 1 END) "
                            f"FROM {table}"
                        ).fetchone()
                    except sqlite3.Error:
                        complete = bounded = False
                        continue
                    count += size
                    bounded = bounded and size == valid
                    if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
                        first = lo if first is None else min(first, lo)
                        last = hi if last is None else max(last, hi)
                stats[name] = TableStats(count, first, last, bounded)

            if complete and before and before == version():
                self._stats_version, self._stats_cache = before, stats.copy()
            return stats

    def _close_internal(self) -> None:
        """Internal close without acquiring lock (caller must hold lock)."""
        for _, oconn in self._overflow_conns.values():
            try:
                oconn.close()
            except Exception:
                pass
        self._overflow_conns.clear()
        self._stats_version = ()
        self._stats_cache.clear()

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

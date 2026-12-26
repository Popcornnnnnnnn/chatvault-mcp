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


"""Use shadow content as a candidate filter only for verified snapshot tables."""
from __future__ import annotations

import contextlib
import hashlib
import heapq
from pathlib import Path
import re
import sqlite3

from chatvault_mcp.db.shards import md5_table

# These bounds limit prefilter memory and SQL variables, never the returned page.
_MAX_IDS_PER_CHAT = 500
_MAX_IDS = 50_000


class Coverage:
    """Compare ordered (local ID, normalized text) sequences without storing bodies."""

    def __init__(self) -> None:
        self._hash = hashlib.sha256()

    def add(self, local_id: int, text: str) -> None:
        data = text.encode("utf-8")
        self._hash.update(local_id.to_bytes(8, "little", signed=True))
        self._hash.update(len(data).to_bytes(8, "little"))
        self._hash.update(data)

    def digest(self) -> bytes:
        return self._hash.digest()


class ShadowSearch:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._state: tuple = ()
        self.shards: dict[str, bytes] = {}
        self._verified: dict[int, str] | None = None
        self._tables: list[str] = []
        self._viable: bool | None = None

    def _snapshot(self, paths: list[Path], shard_state: tuple = ()) -> tuple:
        state = []
        for path in [self.path, *paths]:
            wal = Path(f"{path}-wal")
            if path.is_symlink() or wal.is_symlink() or Path(f"{path}-journal").exists():
                return ()
            for source in (path, wal):
                try:
                    st = source.stat()
                except FileNotFoundError:
                    if source == path:
                        return ()
                    continue
                state.append((source, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size))
        return (*state, shard_state) if shard_state else tuple(state)

    def _reset(self) -> None:
        self._state, self._verified, self._viable = (), None, None
        self.shards.clear()

    def _sync_state(self, paths: list[Path], shard_state: tuple) -> tuple:
        state = self._snapshot(paths, shard_state) if self.path.is_file() else ()
        if not state or state != self._state:
            self._reset()
            self._state = state
        return state

    def check_viable(self, paths: list[Path], sample_counts_fn, shard_state: tuple = ()) -> bool:
        """Check whether FTS shadow tables can plausibly mirror Msg_* 1:1."""
        try:
            state = self._sync_state(paths, shard_state)
            if not state or self._viable is not None:
                return bool(state and self._viable)
            sample_counts = [(t, c) for t, c in (sample_counts_fn() if callable(sample_counts_fn) else sample_counts_fn).items() if c > 0]
            with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                tables = [n for (n,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'") if re.fullmatch(r"message_fts_v4_[0-9]+_content", n)]
                sids = {md5_table(n): i for i, n in db.execute("SELECT rowid, username FROM name2id") if isinstance(n, str) and n} if tables and len(tables) <= 64 else {}
                viable = bool(tables) and len(tables) <= 64 and (
                    not sample_counts or any((sid := sids.get(t)) is not None and sum(int((db.execute(f'SELECT COUNT(*) FROM "{tbl}" WHERE c4 = ?', (sid,)).fetchone() or (0,))[0] or 0) for tbl in tables) == c for t, c in sample_counts)
                )
            if state != self._snapshot(paths, shard_state):
                self._reset()
                return False
            self._viable, self._tables, self._verified = viable, (tables if viable else []), (self._verified if viable else {})
            return viable
        except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
            self._viable, self._verified = False, {}
            return False

    def _verify(self, db: sqlite3.Connection) -> dict[int, str]:
        names = {
            i: md5_table(name) for i, name in db.execute("SELECT rowid, username FROM name2id")
            if isinstance(name, str) and name
        }
        self._tables = [
            name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if re.fullmatch(r"message_fts_v4_[0-9]+_content", name)
        ]
        if not self._tables or len(self._tables) > 64:
            return {}
        # Sort only IDs and timestamps. Keep message bodies out of SQLite's sorter.
        streams = [
            db.execute(
                f'SELECT k.c6, k.c2, k.c1, k.c4, normalized(t.c0) FROM '
                f'(SELECT c6, c2, c1, c4, rowid AS rid FROM "{table}" '
                f'ORDER BY c6 DESC, c2 DESC, c1 DESC LIMIT -1) k '
                f'CROSS JOIN "{table}" t ON t.rowid=k.rid'
            )
            for table in self._tables
        ]
        checks: dict[int, Coverage] = {}
        for _, _, lid, sid, text in heapq.merge(*streams, key=lambda r: r[:3], reverse=True):
            if type(sid) is not int or names.get(sid) not in self.shards:
                continue
            if not isinstance(text, str) or type(lid) is not int:
                return {}
            if sid not in checks:
                checks[sid] = Coverage()
            checks[sid].add(lid, text)
        verified = {sid: names[sid] for sid, check in checks.items() if self.shards[names[sid]] == check.digest()}
        if self.shards and len(verified) * 2 < len(self.shards):
            return {}
        return verified

    def candidates(self, paths: list[Path], query: str, shard_state: tuple = ()) -> dict[str, set[int]]:
        """A missing table always means full scan, including on overflow or invalidation."""
        try:
            state = self._sync_state(paths, shard_state)
            if not state or not self.shards or self._viable is False or (self._verified is not None and not self._verified):
                return {}
            with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                # Match Python's Unicode case conversion for validation and lookups.
                db.create_function("normalized", 1, str.lower, deterministic=True)
                db.execute("BEGIN")
                verified = self._verify(db) if self._verified is None else self._verified
                if state != self._snapshot(paths, shard_state):
                    self._state, self._verified, self._viable = (), None, None
                    return {}
                self._verified = verified
                if not verified:
                    return {}
                hits: dict[str, set[int]] = {name: set() for name in verified.values()}
                count = 0
                for table in self._tables:
                    for sid, lid in db.execute(
                        f'SELECT c4, c1 FROM "{table}" WHERE instr(normalized(c0), ?)>0', (query,)
                    ):
                        name = verified.get(sid)
                        if name not in hits:
                            continue
                        hits[name].add(lid)
                        count += 1
                        if len(hits[name]) > _MAX_IDS_PER_CHAT:
                            del hits[name]
                        if count > _MAX_IDS:
                            return {}
                return hits if state == self._snapshot(paths, shard_state) else {}
        except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
            self._reset()
            return {}

    def needs_coverage(self) -> bool:
        return bool(self._state and self._verified is None and self._viable is not False)

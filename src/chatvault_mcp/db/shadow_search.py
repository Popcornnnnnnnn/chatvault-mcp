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

    def _snapshot(self, paths: list[Path]) -> tuple:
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
        return tuple(state)

    def needs_viability_check(self, paths: list[Path]) -> bool:
        """Return True if FTS viability has not yet been evaluated for the current snapshot."""
        if not self.path.is_file():
            return False
        state = self._snapshot(paths)
        if not state:
            return False
        return self._viable is None or state != self._state

    def check_viable(self, paths: list[Path], sample_table_counts: dict[str, int]) -> bool:
        """Cheap O(1) check whether FTS shadow tables can plausibly mirror Msg_* 1:1.

        Returning False only skips shadow prefiltering and falls back to authoritative shards.
        """
        try:
            state = self._snapshot(paths) if self.path.is_file() else ()
            if not state:
                self._state = ()
                self.shards.clear()
                self._verified = None
                self._viable = False
                return False
            if state != self._state:
                self._state = state
                self.shards.clear()
                self._verified = None
                self._viable = None
            if self._viable is not None:
                return self._viable
            with contextlib.closing(
                sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
            ) as db:
                tables = [
                    name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    if re.fullmatch(r"message_fts_v4_[0-9]+_content", name)
                ]
                if not tables or len(tables) > 64:
                    self._viable = False
                elif not sample_table_counts:
                    self._viable = True
                else:
                    name_to_sid = {
                        md5_table(name): i
                        for i, name in db.execute("SELECT rowid, username FROM name2id")
                        if isinstance(name, str) and name
                    }
                    checked = matched = 0
                    for tname, expected_cnt in sample_table_counts.items():
                        if expected_cnt <= 0:
                            continue
                        checked += 1
                        sid = name_to_sid.get(tname)
                        if sid is None:
                            continue
                        fts_cnt = sum(
                            int((db.execute(f'SELECT COUNT(*) FROM "{tbl}" WHERE c4 = ?', (sid,)).fetchone() or (0,))[0] or 0)
                            for tbl in tables
                        )
                        if fts_cnt == expected_cnt:
                            matched += 1
                    self._viable = checked == 0 or matched > 0
                if self._viable:
                    self._tables = tables
                else:
                    self._verified = {}
            return bool(self._viable)
        except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
            self._viable = False
            self._verified = {}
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

    def candidates(self, paths: list[Path], query: str) -> dict[str, set[int]]:
        """A missing table always means full scan, including on overflow or invalidation."""
        try:
            state = self._snapshot(paths) if self.path.is_file() else ()
            if not state or state != self._state:
                self._state = state
                self.shards.clear()
                self._verified = None
                self._viable = None
            if not state or not self.shards or self._viable is False:
                return {}
            if self._verified is not None and not self._verified:
                return {}
            with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                # Match Python's Unicode case conversion for validation and lookups.
                db.create_function("normalized", 1, str.lower, deterministic=True)
                db.execute("BEGIN")
                if self._verified is None:
                    self._verified = self._verify(db)
                if not self._verified:
                    return {}
                hits: dict[str, set[int]] = {name: set() for name in self._verified.values()}
                count = 0
                for table in self._tables:
                    for sid, lid in db.execute(
                        f'SELECT c4, c1 FROM "{table}" WHERE instr(normalized(c0), ?)>0', (query,)
                    ):
                        name = self._verified.get(sid)
                        if name not in hits:
                            continue
                        hits[name].add(lid)
                        count += 1
                        if len(hits[name]) > _MAX_IDS_PER_CHAT:
                            del hits[name]
                        if count > _MAX_IDS:
                            return {}
                return hits if state == self._snapshot(paths) else {}
        except (OSError, sqlite3.Error, TypeError, ValueError, OverflowError):
            self._state = ()
            self._verified = None
            self._viable = None
            return {}

    def needs_coverage(self) -> bool:
        return bool(self._state and self._verified is None and self._viable is not False)

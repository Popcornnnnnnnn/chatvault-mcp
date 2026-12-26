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
        self.voice_ids: set[int] = set()

    def add(self, local_id: int, text: str) -> None:
        data = text.encode("utf-8")
        self._hash.update(local_id.to_bytes(8, "little", signed=True))
        self._hash.update(len(data).to_bytes(8, "little"))
        self._hash.update(data)

    def include_voice(self, local_id: int) -> bool:
        # The shadow only covers the body. Recheck cached voices against their actual rows.
        self.voice_ids.add(local_id)
        return len(self.voice_ids) <= _MAX_IDS_PER_CHAT

    def digest(self) -> bytes:
        return self._hash.digest()


class ShadowSearch:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._state: tuple = ()
        self.shards: dict[str, Coverage] = {}
        self._verified: dict[int, str] | None = None
        self._tables: list[str] = []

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
        return {sid: names[sid] for sid, check in checks.items() if self.shards[names[sid]].digest() == check.digest()}

    def candidates(self, paths: list[Path], query: str) -> dict[str, set[int]]:
        """A missing table always means full scan, including on overflow or invalidation."""
        try:
            state = self._snapshot(paths) if self.path.is_file() else ()
            if not state or state != self._state:
                self._state = state
                self.shards.clear()
                self._verified = None
            if not state or not self.shards:
                return {}
            with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                # Match Python's Unicode case conversion for validation and lookups.
                db.create_function("normalized", 1, str.lower, deterministic=True)
                db.execute("BEGIN")
                if self._verified is None:
                    self._verified = self._verify(db)
                if not self._verified:
                    return {}
                hits = {name: self.shards[name].voice_ids.copy() for name in self._verified.values()}
                count = sum(map(len, hits.values()))
                if count > _MAX_IDS:
                    return {}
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
            return {}

    def needs_coverage(self) -> bool:
        return bool(self._state and self._verified is None)

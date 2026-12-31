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

"""Multi-shard sender resolution mapping (shard, real_sender_id) -> username -> contact directory."""
from __future__ import annotations

import contextlib
import logging
import os
from pathlib import Path
import sqlite3
import threading
from typing import Dict, List, Optional, Tuple

from chatvault_mcp.db.shards import SnapshotUnstable, _shard_label, discover_message_shards, md5_table, read_uri

logger = logging.getLogger("chatvault_mcp.db.sender")


class VerifiedSenderId(str):
    """str subclass carrying Name2Id/contact provenance without altering JSON/SQLite serialization."""

    verified: bool

    def __new__(cls, value: str, verified: bool = False) -> "VerifiedSenderId":
        obj = super().__new__(cls, value)
        obj.verified = bool(verified)
        return obj


class SenderResolver:
    """Caches per-shard Name2Id mappings and contact.db directory.

    Resolves sender username and friendly display names cleanly without cross-shard collisions.
    """

    def __init__(self, db_root: Path | str, *, standalone: bool = False):
        self.standalone = standalone
        self.db_root = Path(db_root)
        self.contact_db = self.db_root / "contact" / "contact.db"
        self.msg_dir = self.db_root / "message"
        self._lock = threading.RLock()
        self._name2id_cache: Dict[str, Dict[int, str]] = {}
        self._contact_cache: Dict[str, Dict[str, str]] = {}
        self._biz_sessions: Dict[str, str] = {}
        self._loaded = False
        self._source_state: Tuple[Tuple[Path, int, int, int, int], ...] = ()

    def _compute_source_state(self) -> Tuple[Tuple[Path, int, int, int, int], ...]:
        targets: List[Path] = [self.contact_db]
        targets.extend(discover_message_shards(self.msg_dir))
        fps: List[Tuple[Path, int, int, int, int]] = []
        for p in targets:
            try:
                st = os.stat(p)
                fps.append((p, int(st.st_dev), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                fps.append((p, 0, 0, -1, -1))
        return tuple(fps)

    def reload(self) -> None:
        """Reload contact and Name2Id caches via atomic dict swap under lock."""
        with self._lock:
            state = self._compute_source_state()
            for _ in range(3):
                new_contacts = self._read_contacts()
                new_name2id = self._read_all_name2id()
                # A sync can replace files mid-load. Never cache old rows under a new fingerprint.
                new_state, state = state, self._compute_source_state()
                if new_state == state:
                    break
            self._contact_cache = new_contacts
            self._name2id_cache = new_name2id
            self._source_state = new_state
            self._loaded = new_state == state

    def reload_if_changed(self) -> bool:
        """Reload contact/Name2Id caches only when disk files changed."""
        with self._lock:
            if not self._loaded or self._compute_source_state() != self._source_state:
                self.reload()
                return True
            return False

    def _ensure_loaded(self) -> None:
        with self._lock:
            if not self._loaded:
                self.reload()

    def snapshot_contacts(self) -> Dict[str, Dict[str, str]]:
        """Return a thread-safe shallow snapshot of the contact directory."""
        with self._lock:
            self.reload_if_changed()
            return {uname: dict(info) for uname, info in self._contact_cache.items()}

    def snapshot_name2id(self) -> Dict[str, Dict[int, str]]:
        """Return a thread-safe shallow snapshot of per-shard Name2Id mappings."""
        with self._lock:
            self.reload_if_changed()
            return {k: dict(v) for k, v in self._name2id_cache.items()}

    def _read_contacts(self) -> Dict[str, Dict[str, str]]:
        contacts: Dict[str, Dict[str, str]] = {}
        if not self.contact_db.exists():
            return contacts

        try:
            with contextlib.closing(
                sqlite3.connect(
                    read_uri(self.contact_db, standalone=self.standalone),
                    uri=True,
                    timeout=15.0,
                )
            ) as db:
                db.execute("PRAGMA busy_timeout = 15000;")
                db.row_factory = sqlite3.Row
                cur = db.execute("SELECT username, nick_name, remark, alias FROM contact;")
                for r in cur.fetchall():
                    uname = r["username"]
                    if uname:
                        contacts[uname] = {
                            "nick_name": r["nick_name"] or "",
                            "remark": r["remark"] or "",
                            "alias": r["alias"] or "",
                        }
        except SnapshotUnstable:
            raise
        except Exception as e:
            logger.debug("Failed to load contact.db: %s", e)
        return contacts

    def _read_all_name2id(self) -> Dict[str, Dict[int, str]]:
        name2id: Dict[str, Dict[int, str]] = {}
        biz_sessions = {}
        for idx, shard_file in enumerate(discover_message_shards(self.msg_dir)):
            schema_key = _shard_label(shard_file, idx)
            shard_mapping: Dict[int, str] = {}
            try:
                with contextlib.closing(
                    sqlite3.connect(
                        read_uri(shard_file, standalone=self.standalone),
                        uri=True,
                        timeout=15.0,
                    )
                ) as db:
                    db.execute("PRAGMA busy_timeout = 15000;")
                    cur = db.execute("SELECT rowid, user_name FROM Name2Id;")
                    for r in cur.fetchall():
                        shard_mapping[r[0]] = r[1] if isinstance(r[1], str) else ""
                    if schema_key.startswith("biz_"):
                        tables = {row[0] for row in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'Msg_*'"
                        )}
                        for uname in shard_mapping.values():
                            if not uname.strip():
                                continue
                            table = md5_table(uname)
                            if table in tables:
                                biz_sessions[table] = uname
            except SnapshotUnstable:
                raise
            except sqlite3.OperationalError:
                pass  # Shard might not have Name2Id table
            except Exception as e:
                logger.debug("Error reading Name2Id from %s: %s", shard_file, e)

            # Map under both schema label ('main', 'shard_1', 'biz_0') and filename
            name2id[schema_key] = shard_mapping
            name2id[shard_file.name] = shard_mapping
        self._biz_sessions = biz_sessions
        return name2id

    def snapshot_biz_sessions(self) -> Dict[str, str]:
        """Return only tables owned by the shard providing the ID."""
        with self._lock:
            self.reload_if_changed()
            return self._biz_sessions.copy()

    def resolve_sender_wxid(self, shard_tag: Optional[str], real_sender_id: int) -> VerifiedSenderId:
        """Map (shard, real_sender_id) to VerifiedSenderId. Fallback to unverified str(real_sender_id)."""
        with self._lock:
            self._ensure_loaded()
            if not shard_tag or not isinstance(shard_tag, str):
                shard_tag = "main"
            candidates = [shard_tag]
            if shard_tag.startswith("shard_"):
                candidates.append(shard_tag.replace("shard_", "message_", 1) + ".db")
            elif shard_tag.startswith("biz_"):
                candidates.append(shard_tag.replace("biz_", "biz_message_", 1) + ".db")
            for key in candidates:
                mapping = self._name2id_cache.get(key)
                if mapping is not None and real_sender_id in mapping:
                    raw = mapping[real_sender_id]
                    val = "" if raw is None else str(raw)
                    return VerifiedSenderId(val, bool(val.strip()))
            return VerifiedSenderId(str(real_sender_id), False)

    def resolve_display_name(self, username: str) -> str:
        """Resolve wxid to remark > nick_name > alias > username."""
        with self._lock:
            self._ensure_loaded()
            info = self._contact_cache.get(username)
            if not info:
                return username
            return info["remark"] or info["nick_name"] or info["alias"] or username

    def resolve_message(self, shard_tag: str, real_sender_id: int, raw_type: int, content: str) -> Tuple[str, str]:
        """Resolve before filtering. Missing Name2Id entries can also return a numeric fallback."""
        return self.recover_message_sender(self.resolve(shard_tag, real_sender_id), real_sender_id, raw_type, content)

    def recover_message_sender(
        self, original: Tuple[str, str], real_sender_id: int, raw_type: int, content: str
    ) -> Tuple[str, str]:
        actor, display = original
        if (raw_type & 0xFFFFFFFF) == 43 and (not actor or actor == str(real_sender_id)):
            from chatvault_mcp.db.message_format import extract_video_sender

            recovered = extract_video_sender(content)
            if recovered:
                with self._lock:
                    self._ensure_loaded()
                    known = recovered in self._contact_cache or any(
                        recovered in m.values() for m in self._name2id_cache.values()
                    )
                return VerifiedSenderId(recovered, known), self.resolve_display_name(recovered)
        return actor, display

    def resolve(self, shard_tag: Optional[str], real_sender_id: int) -> Tuple[str, str]:
        """Return tuple of (sender_wxid, display_name) from a consistent cache generation."""
        with self._lock:
            if not shard_tag or not isinstance(shard_tag, str):
                shard_tag = "main"
            wxid = self.resolve_sender_wxid(shard_tag, real_sender_id)
            display = self.resolve_display_name(wxid)
            return wxid, display

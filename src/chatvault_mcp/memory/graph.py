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

"""Private, disposable projection of a decrypted HistoryReader snapshot."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Generator

from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.memory.extract import DeterministicExtractor, extract_topics
from chatvault_mcp.memory.store import MemoryGraphError, MemoryGraphStore, _parse_message, _VALID_AT_SQL
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import PolicyProvider, SessionMetaIndex, is_session_excluded
from chatvault_mcp.private_files import reject_path_symlinks, restrict_existing_database

_VERSION = 1
_MAX_TEXT = 2048  # Bound regex work on pasted logs, long URLs and other large payloads.
_EXTRACTOR = f"{DeterministicExtractor.name}@{DeterministicExtractor.version}"
_STALE = "Graph missing or out of date. Run 'graph update' on this snapshot."
_SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_state(scope TEXT, revision TEXT);
CREATE TABLE IF NOT EXISTS entities(id TEXT PRIMARY KEY, name TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS members(room TEXT, person TEXT, PRIMARY KEY(room, person));
CREATE INDEX IF NOT EXISTS by_person ON members(person);
CREATE TABLE IF NOT EXISTS transcripts(session TEXT PRIMARY KEY, size INTEGER, digest TEXT);
CREATE TABLE IF NOT EXISTS interactions(
    session TEXT, actor TEXT, messages INTEGER, first_ts INTEGER, last_ts INTEGER,
    PRIMARY KEY(session, actor)
);
CREATE INDEX IF NOT EXISTS by_actor ON interactions(actor);
CREATE TABLE IF NOT EXISTS mentions(
    session TEXT, actor TEXT, kind TEXT, topic TEXT COLLATE NOCASE, messages INTEGER,
    PRIMARY KEY(session, actor, kind, topic)
);
CREATE INDEX IF NOT EXISTS by_session ON graph_evidence(session_id);
"""


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def _stamp(reader: HistoryReader, policy: PrivacyPolicy) -> tuple[str, str]:
    """Bind even aggregate reads to the exact source files, account directory and policy."""
    scope = _digest(
        [
            str(reader.db_dir.resolve()),
            policy.excluded_contacts,
            policy.excluded_groups,
            policy.excluded_tags,
            _EXTRACTOR,
        ]
    )
    files = [reader.contact_db, reader.session_db, *reader.shards.discover_shards()]
    revision = []
    for path in files:
        for file in (path, Path(str(path) + "-wal")):
            reject_path_symlinks(file)
            try:
                st = file.stat()
            except FileNotFoundError:
                continue
            if file != path and not st.st_size:
                continue  # A read-only SQLite connection can create an empty WAL.
            revision.append((str(file), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return scope, _digest(revision)


def _excluded(policy: PrivacyPolicy, uid: str, meta: SessionMetaIndex) -> bool:
    return not policy.is_empty and (is_session_excluded(policy, uid, meta) or policy.is_excluded(md5_table(uid)))


def _directory(reader: HistoryReader, policy: PrivacyPolicy, meta: SessionMetaIndex, db: sqlite3.Connection) -> None:
    """Use the room's ID namespace, never coalesce an unknown member to an unrelated contact."""
    db.execute("DELETE FROM members")
    db.execute("DELETE FROM entities")
    with closing(sqlite3.connect(reader.contact_db.resolve().as_uri() + "?mode=ro", uri=True)) as contacts:
        names = {row[0] for row in contacts.execute("SELECT username FROM contact WHERE username != ''")}
        if names != set(reader.sender.snapshot_contacts()):
            raise MemoryGraphError("Incomplete contact metadata. Check the decrypted snapshot.")
        tables = {r[0].lower() for r in contacts.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"chat_room", "chatroom_member"} <= tables:
            columns = {row[1].lower() for row in contacts.execute("PRAGMA table_info(name2id)")}
            join = "name2id c ON c.rowid=m.member_id" if "username" in columns else "contact c ON c.id=m.member_id"
            for room, person in contacts.execute(
                f"SELECT r.username, c.username FROM chatroom_member m JOIN chat_room r ON r.id=m.room_id JOIN {join}"
            ):
                if not room or not person or _excluded(policy, room, meta):
                    continue
                if _excluded(policy, person, meta):
                    continue
                names.update((person, room))
                db.execute("INSERT OR IGNORE INTO members VALUES(?,?)", (room, person))
    names.update(r[0] for r in db.execute("SELECT session FROM interactions UNION SELECT actor FROM interactions"))
    for uid in sorted(names):
        if _excluded(policy, uid, meta):
            continue
        entry = meta.meta_map.get(uid, {})
        group = entry.get("is_group") or uid.endswith(("@chatroom", "@im.chatroom"))
        db.execute(
            "INSERT INTO entities VALUES(?,?,?)",
            (uid, entry.get("display_name") or uid, "group" if group else "person"),
        )


def _messages(
    reader: HistoryReader, session: str, policy: PrivacyPolicy, meta: SessionMetaIndex
) -> Generator[dict, None, None]:
    seen = set()
    excluded = {}
    for row in reader.iter_transcript(session):
        actor = row["sender_wxid"]
        sid = row["server_id"]
        if not getattr(actor, "verified", False) or sid <= 0 or sid in seen or (row["create_time"] or 0) <= 0:
            continue
        if actor not in excluded:
            excluded[actor] = _excluded(policy, actor, meta)
        if excluded[actor]:
            continue
        msg = policy.filter_message(row, meta.meta_map, _name_index=meta.name_index, session=session)
        if msg is None:
            continue
        seen.add(sid)
        msg["session"] = session
        yield msg


def _remove(db: sqlite3.Connection, session: str) -> None:
    db.execute(
        "DELETE FROM graph_edges WHERE id IN (SELECT edge_id FROM graph_evidence WHERE session_id=?)", (session,)
    )
    for table in ("transcripts", "interactions", "mentions"):
        db.execute(f"DELETE FROM {table} WHERE session=?", (session,))


def _project(db: sqlite3.Connection, store: MemoryGraphStore, row: dict, now: int) -> None:
    session, actor, ts = row["session"], row["sender_wxid"], row["create_time"]
    db.execute(
        "INSERT INTO interactions VALUES(?,?,1,?,?) ON CONFLICT(session,actor) DO UPDATE SET "
        "messages=messages+1, last_ts=excluded.last_ts",
        (session, actor, ts, ts),
    )
    if row["type"] != 1 or len(row["content"] or "") > _MAX_TEXT:
        return
    msg = _parse_message(row)
    if msg is None:
        return
    for kind, topic in extract_topics(msg["content"]):
        db.execute(
            "INSERT INTO mentions VALUES(?,?,?,?,1) ON CONFLICT(session,actor,kind,topic) "
            "DO UPDATE SET messages=messages+1",
            (session, actor, kind, topic),
        )
    for index, fact in enumerate(store.extractor.extract(msg)):
        store._apply_fact(db, msg, fact, index, "", _EXTRACTOR, now)


def _sync_session(
    reader: HistoryReader,
    session: str,
    policy: PrivacyPolicy,
    meta: SessionMetaIndex,
    db: sqlite3.Connection,
    store: MemoryGraphStore,
    now: int,
) -> int:
    """Verify the old prefix before appending. Replay only this conversation on edits/backfills."""
    old = db.execute("SELECT size,digest FROM transcripts WHERE session=?", (session,)).fetchone()
    prefix = old["size"] if old else 0
    digest = hashlib.sha256()
    fields = ("server_id", "local_id", "create_time", "sender_wxid", "sender", "type", "content")
    rows = _messages(reader, session, policy, meta)
    for _ in range(prefix):
        row = next(rows, None)
        if row is None:
            break
        digest.update(_digest([row[k] for k in fields]).encode())
    if old and digest.hexdigest() != old["digest"]:
        rows.close()
        _remove(db, session)
        rows = _messages(reader, session, policy, meta)
        prefix = 0
        digest = hashlib.sha256()
    processed = 0
    for row in rows:
        digest.update(_digest([row[k] for k in fields]).encode())
        _project(db, store, row, now)
        processed += 1
    if processed:
        db.execute(
            "INSERT OR REPLACE INTO transcripts VALUES(?,?,?)", (session, prefix + processed, digest.hexdigest())
        )
    return processed


def _stats(db: sqlite3.Connection) -> dict:
    return dict(
        db.execute("""
        SELECT (SELECT count(*) FROM entities WHERE kind='person') AS people,
               (SELECT count(*) FROM entities WHERE kind='group') AS groups,
               (SELECT count(*) FROM members) AS memberships,
               (SELECT count(*) FROM transcripts) AS sessions,
               (SELECT coalesce(sum(messages),0) FROM interactions) AS messages,
               (SELECT count(DISTINCT topic) FROM mentions) AS topics,
               (SELECT count(*) FROM graph_edges WHERE relation!='about' AND valid_to IS NULL) AS facts
    """).fetchone()
    )


class LocalGraph:
    """One local graph per decrypted directory. Only update() may create or write it."""

    def __init__(self, reader: HistoryReader, provider: PolicyProvider):
        self.reader = reader
        self.provider = provider
        self.path = reader.db_dir / ".memory" / "graph.sqlite"

    def _validate(self, stamp: tuple[str, str]) -> None:
        if _stamp(self.reader, self.provider.get()) != stamp:
            raise MemoryGraphError("History or privacy settings changed during the operation. Retry 'graph update'.")

    def update(self, *, rebuild: bool = False) -> dict:
        reader = self.reader
        policy = self.provider.get()
        stamp = _stamp(reader, policy)
        if not reader.contact_db.is_file() or not reader.shards.discover_shards():
            raise MemoryGraphError("Sync the contact and message databases before building the graph.")
        reject_path_symlinks(self.path)
        if self.path.exists():
            restrict_existing_database(self.path)
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as probe:
                _check_version(probe)
        store = MemoryGraphStore(self.path)
        with closing(store._connect()) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            version = _check_version(db)
            state = db.execute("SELECT scope,revision FROM graph_state").fetchone()
            rebuild = rebuild or version == 0 or not state or state["scope"] != stamp[0]
            if not rebuild and tuple(state) == stamp:
                self._validate(stamp)
                return {**_stats(db), "processed": 0, "rebuilt": False}
            if rebuild:
                for table in (
                    "graph_edges",
                    "graph_nodes",
                    "memory_processed_messages",
                    "memory_watermarks",
                    "memory_batches",
                    "transcripts",
                    "interactions",
                    "mentions",
                ):
                    db.execute(f"DELETE FROM {table}")
            processed = 0
            now = int(time.time())
            reader.invalidate_caches()
            with reader.shards.pinned():
                if not reader.shards.inventory_complete():
                    raise MemoryGraphError("Incomplete message shards. Sync and retry.")
                meta = SessionMetaIndex.build(reader)
                known = {
                    md5_table(uid): uid
                    for shard in reader.sender.snapshot_name2id().values()
                    for uid in shard.values()
                    if uid
                }
                previous = {r[0] for r in db.execute("SELECT session FROM transcripts")}
                for table in reader.shards.list_all_chat_tables():
                    session = meta.meta_map.get(table, {}).get("username") or known.get(table)
                    if not session or session.startswith("Msg_") or _excluded(policy, session, meta):
                        continue
                    previous.discard(session)
                    processed += _sync_session(reader, session, policy, meta, db, store, now)
                for session in previous:
                    _remove(db, session)
                _directory(reader, policy, meta, db)
            db.execute(
                "DELETE FROM graph_nodes WHERE id NOT IN (SELECT src_id FROM graph_edges "
                "UNION SELECT dst_id FROM graph_edges)"
            )
            db.execute("DELETE FROM graph_state")
            db.execute("INSERT INTO graph_state VALUES(?,?)", stamp)
            db.execute(f"PRAGMA user_version={_VERSION}")
            self._validate(stamp)
            return {**_stats(db), "processed": processed, "rebuilt": rebuild}

    def query(
        self, view: str, target: str = "", *, limit: int = 50, offset: int = 0,
        history: bool = False, at: int | None = None,
    ) -> dict:
        if offset < 0:
            raise MemoryGraphError("Offset cannot be negative.")
        if not 1 <= limit <= 500:
            raise MemoryGraphError("Limit must be between 1 and 500.")
        reject_path_symlinks(self.path)
        if not self.path.is_file():
            raise MemoryGraphError(_STALE)
        restrict_existing_database(self.path)
        stamp = _stamp(self.reader, self.provider.get())
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            if (
                not _check_version(db)
                or not db.execute("SELECT 1 FROM graph_state WHERE scope=? AND revision=?", stamp).fetchone()
            ):
                raise MemoryGraphError(_STALE)
            result = _stats(db) if view == "stats" else _lookup(db, view, target, limit, offset, history, at)
            self._validate(stamp)
            return result


def _check_version(db: sqlite3.Connection) -> int:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, _VERSION):
        raise MemoryGraphError("Unsupported graph version. Use a compatible ChatVault release.")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"graph_edges", "graph_nodes", "graph_evidence"}
    if version:
        required.add("graph_state")
    if (tables or version) and not required <= tables:
        raise MemoryGraphError("Unrecognized graph file. Check the graph directory before updating.")
    return version


_CONTEXT_GROUPS = (("commitments", "commitment"), ("decisions", "decision"), ("preferences", "preference"))


def _resolve_target(db: sqlite3.Connection, target: str) -> sqlite3.Row | None:
    matches = db.execute(
        "SELECT id,name,kind FROM entities WHERE id=? OR name=? COLLATE NOCASE ORDER BY id=? DESC LIMIT 2",
        (target, target, target),
    ).fetchall()
    if not matches:
        return None
    row = matches[0]
    if len(matches) > 1 and row["id"] != target:
        raise MemoryGraphError("Ambiguous display name. Use an exact ID from 'graph people' or 'graph groups'.")
    return row


def _context_card(
    db: sqlite3.Connection, target: sqlite3.Row, limit: int, offset: int, at: int | None,
) -> dict:
    """Group a contact's visible facts. Only their own posts or direct-chat facts qualify."""
    validity = _VALID_AT_SQL.format(at=":at") if at is not None else "e.valid_to IS NULL"
    groups = {}
    for name, kind in _CONTEXT_GROUPS:
        sql = f"""
            SELECT e.id,n.kind,e.summary,e.attributes_json,e.valid_from,e.valid_to,e.superseded_by,
                   v.session_id AS session,v.sender_wxid AS actor,v.server_id,v.local_id
            FROM graph_edges e JOIN graph_nodes n ON n.id=e.dst_id JOIN graph_evidence v ON e.id=v.edge_id
            WHERE e.relation!='about' AND n.kind=:kind AND {validity}
              AND (v.sender_wxid=:uid OR v.session_id=:uid)
            ORDER BY e.valid_from DESC,e.id,v.session_id,v.sender_wxid,v.server_id,v.local_id
            LIMIT :limit OFFSET :offset
        """
        params = {"kind": kind, "uid": target["id"], "at": at, "limit": limit, "offset": offset}
        items = [dict(row) for row in db.execute(sql, params)]
        for item in items:
            item["attributes"] = json.loads(item.pop("attributes_json"))
        groups[name] = items
    return {
        "target": {"id": str(target["id"]), "name": str(target["name"]), "kind": str(target["kind"])},
        "groups": groups,
    }


def _lookup(
    db: sqlite3.Connection, view: str, target: str, limit: int, offset: int, history: bool, at: int | None,
) -> dict:
    """Resolve exact IDs or unique names. An unresolved filter must never broaden a query."""
    if view == "context":
        if not target:
            raise MemoryGraphError("Specify a contact ID or display name.")
        resolved = _resolve_target(db, target)
        if resolved is None:
            return {"target": None, "groups": {name: [] for name, _ in _CONTEXT_GROUPS}}
        if resolved["kind"] != "person":
            raise MemoryGraphError("Context requires a contact, not a group. Use a person ID or display name.")
        return _context_card(db, resolved, limit, offset, at)
    uid = None
    if target:
        resolved = _resolve_target(db, target)
        if resolved is None:
            return {"items": []}
        uid = resolved["id"]
    if view in ("people", "groups"):
        sql = """
            SELECT e.id,e.name,
                (SELECT count(*) FROM members WHERE room=e.id OR person=e.id) AS memberships,
                coalesce(sum(i.messages),0) AS messages, max(i.last_ts) AS last_ts
            FROM entities e LEFT JOIN interactions i ON i.session=e.id OR i.actor=e.id
            WHERE e.kind=:kind AND (:uid IS NULL OR e.id=:uid)
            GROUP BY e.id ORDER BY messages DESC,e.id
        """
    elif view in ("neighbors", "members"):
        if not uid:
            raise MemoryGraphError("Specify a person or group.")
        sql = """
            WITH links AS (
                SELECT person AS id,1 AS member,0 AS messages,NULL AS last_ts FROM members WHERE room=:uid
                UNION ALL SELECT room,1,0,NULL FROM members WHERE person=:uid
                UNION ALL SELECT actor,0,messages,last_ts FROM interactions WHERE session=:uid AND actor!=:uid
                UNION ALL SELECT session,0,messages,last_ts FROM interactions WHERE actor=:uid AND session!=:uid
            )
            SELECT e.id,e.name,e.kind,max(l.member) AS member,sum(l.messages) AS messages,max(l.last_ts) AS last_ts
            FROM links l JOIN entities e ON l.id=e.id GROUP BY e.id
            HAVING :members=0 OR max(l.member)=1 ORDER BY messages DESC,e.id
        """
    elif view == "interactions":
        sql = """
            SELECT session,actor,messages,first_ts,last_ts FROM interactions
            WHERE :uid IS NULL OR session=:uid OR actor=:uid ORDER BY messages DESC,session,actor
        """
    elif view == "topics":
        sql = """
            SELECT kind,min(topic COLLATE BINARY) AS name,sum(messages) AS messages,count(DISTINCT session) AS sessions
            FROM mentions WHERE :uid IS NULL OR session=:uid OR actor=:uid
            GROUP BY kind,topic ORDER BY messages DESC,kind,name
        """
    elif view == "facts":
        validity = _VALID_AT_SQL.format(at=":at") if at is not None else "(:history OR e.valid_to IS NULL)"
        sql = f"""
            SELECT e.id,n.kind,e.summary,e.attributes_json,e.valid_from,e.valid_to,e.superseded_by,
                   v.session_id AS session,v.sender_wxid AS actor,v.server_id,v.local_id
            FROM graph_edges e JOIN graph_nodes n ON n.id=e.dst_id JOIN graph_evidence v ON e.id=v.edge_id
            WHERE e.relation!='about' AND {validity}
              AND (:uid IS NULL OR v.session_id=:uid OR v.sender_wxid=:uid)
            ORDER BY e.valid_from DESC,e.id
        """
    else:
        raise MemoryGraphError("Unknown graph view.")
    params = {
        "uid": uid,
        "kind": "group" if view == "groups" else "person",
        "history": history,
        "at": at,
        "members": view == "members",
        "limit": limit,
        "offset": offset,
    }
    items = [dict(row) for row in db.execute(sql + " LIMIT :limit OFFSET :offset", params)]
    if view == "facts":
        for item in items:
            item["attributes"] = json.loads(item.pop("attributes_json"))
    return {"items": items}

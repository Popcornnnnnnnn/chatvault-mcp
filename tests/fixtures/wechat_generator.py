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

"""
Synthetic Multi-Shard WeChat SQLite Database Generator.

Generates realistic WeChat 4.x directory structures with:
- Temporal multi-shards: message_0.db through message_4.db (1-year epoch separation).
- Per-shard Name2Id table with independent (and optionally permuted) rowids.
- Msg_<md5(username)> conversation tables with optional per-shard schema drift,
  packed_info_data BLOBs, upload/download/server_seq/origin_source columns,
  duplicate local_id across shards, NULL/zero timestamps and server_ids.
- Multiple message types: Text (Type 1), Image (Type 3), Voice (Type 34),
  Video (Type 43), AppMsg links/files/quotes (Type 49), SysMsg / Revoke (10000/10002).
- Compression variants: WCDB zstd (WCDB_CT_message_content=4), raw zstd magic
  with WCDB_CT=0/NULL, legacy zlib in compress_content, zstd-compressed source,
  and uncompressed plain text.
- contact.db (contact with optional tags/delete_flag/verify_flag/extra_buffer,
  contact_label, chat_room, chatroom_member, name2id).
- session.db (SessionTable, Name2Id).
- Optional hardlink/hardlink.db and message/media_0.db helpers.
"""
from __future__ import annotations

import contextlib
import hashlib
from pathlib import Path
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union
import zlib

try:
    import zstandard
except ImportError:
    zstandard = None

from tests.fixtures.crypto_generator import (
    create_sqlite_db_with_reserve,
    encrypt_sqlite_db,
)

# Core message types
TYPE_TEXT: int = 1
TYPE_IMAGE: int = 3
TYPE_VOICE: int = 34
TYPE_VIDEO: int = 43
TYPE_EMOTICON: int = 47
TYPE_LOCATION: int = 48
TYPE_APPMSG: int = 49
TYPE_SYSMSG: int = 10000
TYPE_REVOKE: int = 10002

# Sub-types
SUBTYPE_LINK: int = 5
SUBTYPE_FILE: int = 6
SUBTYPE_QUOTE: int = 57

# WCDB column compression flags
WCDB_CT_PLAIN: int = 0
WCDB_CT_ZSTD: int = 4

# Shard time interval: 1 year (365 days = 31,536,000 s)
YEAR_SECONDS: int = 31536000

_DEFAULT_MSG_COLUMNS: List[tuple[str, str]] = [
    ("local_id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    ("server_id", "INTEGER"),
    ("local_type", "INTEGER"),
    ("sort_seq", "INTEGER"),
    ("real_sender_id", "INTEGER"),
    ("create_time", "INTEGER"),
    ("status", "INTEGER"),
    ("upload_status", "INTEGER"),
    ("download_status", "INTEGER"),
    ("server_seq", "INTEGER"),
    ("origin_source", "INTEGER"),
    ("source", "TEXT"),
    ("message_content", "TEXT"),
    ("compress_content", "TEXT"),
    ("packed_info_data", "BLOB"),
    ("WCDB_CT_message_content", "INTEGER DEFAULT NULL"),
    ("WCDB_CT_source", "INTEGER DEFAULT NULL"),
]


def md5_table(username: str) -> str:
    """Derive Msg_<hex> table name from talker username."""
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def _encode_pb_varint(value: int) -> bytes:
    out = bytearray()
    n = int(value)
    while True:
        chunk = n & 0x7F
        n >>= 7
        if n:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            break
    return bytes(out)


def _encode_pb_bytes(field_number: int, payload: bytes) -> bytes:
    tag = (field_number << 3) | 2
    return _encode_pb_varint(tag) + _encode_pb_varint(len(payload)) + payload


def encode_packed_image_info(
    *,
    md5: str,
    file_name: str = "",
    thumb_md5: str = "",
) -> bytes:
    """Encode a synthetic protobuf BLOB mimicking WeChat 4.x Msg.packed_info_data.

    Real WeChat 4.x image rows often carry a non-empty packed_info_data BLOB whose
    embedded MD5/file key differs from the XML ``<img md5="...">`` attribute.
    """
    parts = bytearray()
    if md5:
        parts.extend(_encode_pb_bytes(1, md5.encode("utf-8")))
    if file_name:
        parts.extend(_encode_pb_bytes(2, file_name.encode("utf-8")))
    if thumb_md5:
        parts.extend(_encode_pb_bytes(3, thumb_md5.encode("utf-8")))
    return bytes(parts)


class SyntheticWeChatFixture:
    """
    Synthetic WeChat environment generator creating isolated mock database hierarchies.
    """

    def __init__(self, root_dir: Union[str, Path], base_time: Optional[int] = None):
        self.root = Path(root_dir)
        self.msg_dir = self.root / "message"
        self.contact_dir = self.root / "contact"
        self.session_dir = self.root / "session"
        for d in (self.msg_dir, self.contact_dir, self.session_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Default base time: 2026 epoch ~ 1787449317
        self.base_time = base_time or 1787449317

    def _compress_zstd(self, data: bytes) -> bytes:
        if zstandard:
            return zstandard.ZstdCompressor(level=3).compress(data)
        # Fallback if zstandard is somehow missing
        return b"\x28\xb5\x2f\xfd" + data

    def build_contact_db(
        self,
        contacts: List[Dict[str, Any]],
        chatrooms: Optional[List[Dict[str, Any]]] = None,
        with_reserve: bool = False,
        *,
        labels: Optional[List[Dict[str, Any]]] = None,
        include_tags: bool = False,
        include_extended_columns: bool = False,
    ) -> Path:
        """Create and populate contact.db with optional tags, labels, and extended columns."""
        chatrooms = chatrooms or []
        labels = labels or []
        db_path = self.contact_dir / "contact.db"
        has_tags = include_tags or any("tags" in c for c in contacts)
        has_ext = include_extended_columns or any(
            k in c
            for c in contacts
            for k in ("delete_flag", "verify_flag", "flag", "description", "extra_buffer", "chat_room_type")
        )

        contact_cols = [
            "id INTEGER PRIMARY KEY",
            "username TEXT",
            "local_type INTEGER",
            "alias TEXT",
            "remark TEXT",
            "nick_name TEXT",
            "big_head_url TEXT",
            "small_head_url TEXT",
        ]
        if has_tags:
            contact_cols.append("tags TEXT")
        if has_ext:
            contact_cols.extend(
                [
                    "flag INTEGER",
                    "delete_flag INTEGER",
                    "verify_flag INTEGER",
                    "description TEXT",
                    "extra_buffer BLOB",
                    "chat_room_type INTEGER",
                ]
            )

        extra_tables = ""
        if labels:
            extra_tables = """
            CREATE TABLE contact_label(
                label_id INTEGER PRIMARY KEY,
                label_name TEXT
            );
            """

        sql_schema = f"""
            CREATE TABLE contact(
                {", ".join(contact_cols)}
            );
            CREATE INDEX contact_localType ON contact(local_type);
            CREATE TABLE chat_room(
                id INTEGER PRIMARY KEY,
                username TEXT,
                owner TEXT,
                ext_buffer BLOB
            );
            CREATE TABLE chatroom_member(
                room_id INTEGER,
                member_id INTEGER,
                CONSTRAINT room_member UNIQUE(room_id, member_id)
            );
            CREATE TABLE name2id(username TEXT PRIMARY KEY);
            {extra_tables}
        """

        if with_reserve:
            create_sqlite_db_with_reserve(db_path, sql_schema)
        else:
            with contextlib.closing(sqlite3.connect(db_path)) as db:
                db.executescript(sql_schema)

        with contextlib.closing(sqlite3.connect(db_path)) as db:
            all_users = set(c["username"] for c in contacts if c.get("username"))
            for cr in chatrooms:
                all_users.add(cr["username"])
                all_users.update(m for m in cr.get("members", []) if isinstance(m, str))

            user_id_map: Dict[str, int] = {}
            for uid, uname in enumerate(sorted(all_users), start=1):
                db.execute("INSERT INTO name2id(rowid, username) VALUES(?, ?)", (uid, uname))
                user_id_map[uname] = uid

            insert_cols = [
                "id",
                "username",
                "local_type",
                "alias",
                "remark",
                "nick_name",
                "big_head_url",
                "small_head_url",
            ]
            if has_tags:
                insert_cols.append("tags")
            if has_ext:
                insert_cols.extend(
                    ["flag", "delete_flag", "verify_flag", "description", "extra_buffer", "chat_room_type"]
                )
            placeholders = ", ".join("?" for _ in insert_cols)

            for c in contacts:
                cid = c.get("id", user_id_map[c["username"]])
                nick_val = c["nick_name"] if "nick_name" in c else c["username"]
                alias_val = c["alias"] if "alias" in c else ""
                remark_val = c["remark"] if "remark" in c else ""
                vals: List[Any] = [
                    cid,
                    c["username"],
                    c.get("local_type", 1),
                    alias_val,
                    remark_val,
                    nick_val,
                    c.get("big_head_url"),
                    c.get("small_head_url"),
                ]
                if has_tags:
                    vals.append(c.get("tags"))
                if has_ext:
                    vals.extend(
                        [
                            c.get("flag", 0),
                            c.get("delete_flag", 0),
                            c.get("verify_flag", 0),
                            c.get("description", ""),
                            c.get("extra_buffer"),
                            c.get("chat_room_type", 0),
                        ]
                    )
                db.execute(
                    f"INSERT INTO contact({', '.join(insert_cols)}) VALUES({placeholders})",
                    vals,
                )

            for lbl in labels:
                db.execute(
                    "INSERT INTO contact_label(label_id, label_name) VALUES(?, ?)",
                    (lbl["label_id"], lbl["label_name"]),
                )

            for cr in chatrooms:
                room_id = cr.get("id", user_id_map[cr["username"]])
                db.execute(
                    "INSERT INTO chat_room(id, username, owner, ext_buffer) VALUES(?, ?, ?, ?)",
                    (room_id, cr["username"], cr.get("owner", ""), cr.get("ext_buffer")),
                )
                for m in cr.get("members", []):
                    mem_id = m if isinstance(m, int) else user_id_map[m]
                    db.execute(
                        "INSERT INTO chatroom_member(room_id, member_id) VALUES(?, ?)",
                        (room_id, mem_id),
                    )
                for raw_mem_id in cr.get("unresolved_member_ids", ()):
                    db.execute(
                        "INSERT INTO chatroom_member(room_id, member_id) VALUES(?, ?)",
                        (room_id, int(raw_mem_id)),
                    )
            db.commit()

        return db_path

    def build_session_db(
        self,
        sessions: List[Dict[str, Any]],
        with_reserve: bool = False,
        *,
        include_extended_columns: bool = False,
    ) -> Path:
        """Create and populate session.db."""
        db_path = self.session_dir / "session.db"
        has_ext = include_extended_columns or any(
            k in s
            for s in sessions
            for k in ("is_hidden", "draft", "status", "sort_timestamp", "last_sender_display_name")
        )

        cols = [
            "username TEXT PRIMARY KEY",
            "type INTEGER",
            "unread_count INTEGER",
            "summary TEXT",
            "last_timestamp INTEGER",
            "last_msg_locald_id INTEGER",
            "last_msg_type INTEGER",
            "last_msg_sub_type INTEGER",
            "last_msg_sender TEXT",
        ]
        if has_ext:
            cols.extend(
                [
                    "is_hidden INTEGER",
                    "draft TEXT",
                    "status INTEGER",
                    "sort_timestamp INTEGER",
                    "last_sender_display_name TEXT",
                ]
            )

        sql_schema = f"""
            CREATE TABLE SessionTable(
                {", ".join(cols)}
            );
            CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY);
        """

        if with_reserve:
            create_sqlite_db_with_reserve(db_path, sql_schema)
        else:
            with contextlib.closing(sqlite3.connect(db_path)) as db:
                db.executescript(sql_schema)

        insert_cols = [
            "username",
            "type",
            "unread_count",
            "summary",
            "last_timestamp",
            "last_msg_locald_id",
            "last_msg_type",
            "last_msg_sub_type",
            "last_msg_sender",
        ]
        if has_ext:
            insert_cols.extend(
                ["is_hidden", "draft", "status", "sort_timestamp", "last_sender_display_name"]
            )
        placeholders = ", ".join("?" for _ in insert_cols)

        with contextlib.closing(sqlite3.connect(db_path)) as db:
            for s in sessions:
                summary_val = s["summary"] if "summary" in s else ""
                ts_val = s["last_timestamp"] if "last_timestamp" in s else self.base_time
                last_sender_val = s["last_sender"] if "last_sender" in s else s["username"]
                vals: List[Any] = [
                    s["username"],
                    s.get("type", 1),
                    s.get("unread_count", 0),
                    summary_val,
                    ts_val,
                    s.get("last_msg_id", 1),
                    s.get("last_type", 1),
                    s.get("last_subtype", 0),
                    last_sender_val,
                ]
                if has_ext:
                    vals.extend(
                        [
                            s.get("is_hidden", 0),
                            s.get("draft", ""),
                            s.get("status", 0),
                            s.get("sort_timestamp", ts_val),
                            s.get("last_sender_display_name", ""),
                        ]
                    )
                db.execute(
                    f"INSERT INTO SessionTable({', '.join(insert_cols)}) VALUES({placeholders})",
                    vals,
                )
                db.execute("INSERT OR IGNORE INTO Name2Id(user_name) VALUES(?)", (s["username"],))
            db.commit()

        return db_path

    def build_hardlink_db(
        self,
        *,
        dir2id: Optional[Dict[int, str]] = None,
        images: Optional[Sequence[Dict[str, Any]]] = None,
        files: Optional[Sequence[Dict[str, Any]]] = None,
        videos: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Path:
        """Create and populate hardlink/hardlink.db for media resolution tests."""
        hl_dir = self.root / "hardlink"
        hl_dir.mkdir(parents=True, exist_ok=True)
        db_path = hl_dir / "hardlink.db"
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            db.executescript(
                """
                CREATE TABLE dir2id(username TEXT PRIMARY KEY);
                CREATE TABLE image_hardlink_info_v4(
                    md5 TEXT, file_name TEXT, file_size INTEGER,
                    dir1 INTEGER, dir2 INTEGER, type INTEGER
                );
                CREATE TABLE file_hardlink_info_v4(
                    md5 TEXT, file_name TEXT, file_size INTEGER,
                    dir1 INTEGER, dir2 INTEGER, type INTEGER
                );
                CREATE TABLE video_hardlink_info_v4(
                    md5 TEXT, file_name TEXT, file_size INTEGER,
                    dir1 INTEGER, dir2 INTEGER, type INTEGER
                );
                """
            )
            for rid, uname in (dir2id or {}).items():
                db.execute("INSERT INTO dir2id(rowid, username) VALUES(?, ?)", (int(rid), uname))
            for table, rows in (
                ("image_hardlink_info_v4", images or ()),
                ("file_hardlink_info_v4", files or ()),
                ("video_hardlink_info_v4", videos or ()),
            ):
                for row in rows:
                    db.execute(
                        f"INSERT INTO {table}(md5, file_name, file_size, dir1, dir2, type) "
                        "VALUES(?, ?, ?, ?, ?, ?)",
                        (
                            row["md5"],
                            row["file_name"],
                            row.get("file_size", 0),
                            row.get("dir1", 1),
                            row.get("dir2", 2),
                            row.get("type", 2),
                        ),
                    )
            db.commit()
        return db_path

    def build_media_voice_db(
        self,
        voices: Sequence[Dict[str, Any]],
        *,
        shard_idx: int = 0,
    ) -> Path:
        """Create message/media_{shard_idx}.db with Name2Id and VoiceInfo."""
        db_path = self.msg_dir / f"media_{shard_idx}.db"
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            db.executescript(
                """
                CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY);
                CREATE TABLE VoiceInfo(
                    chat_name_id INTEGER,
                    create_time INTEGER,
                    local_id INTEGER,
                    svr_id INTEGER,
                    voice_data BLOB,
                    data_index TEXT DEFAULT '0'
                );
                """
            )
            sessions = sorted({v["session"] for v in voices})
            sid_map: Dict[str, int] = {}
            for idx, sess in enumerate(sessions, start=1):
                db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES(?, ?)", (idx, sess))
                sid_map[sess] = idx
            for v in voices:
                db.execute(
                    "INSERT INTO VoiceInfo(chat_name_id, create_time, local_id, svr_id, voice_data, data_index) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (
                        sid_map[v["session"]],
                        v.get("create_time", self.base_time),
                        v.get("local_id", 1),
                        v.get("svr_id", 0),
                        v.get("voice_data", b""),
                        v.get("data_index", "0"),
                    ),
                )
            db.commit()
        return db_path

    def build_shards(
        self,
        shard_data: Dict[int, List[Dict[str, Any]]],
        num_shards: int = 5,
        with_reserve: bool = False,
        *,
        shard_options: Optional[Dict[int, Dict[str, Any]]] = None,
    ) -> List[Path]:
        """
        Create and populate message_0.db through message_{num_shards-1}.db.
        shard_data keys are shard indices (0=current year, 1=last year, etc.).

        Optional ``shard_options[shard_idx]`` supports simulating real-world DB quirks:
        - ``omit_columns``: iterable of optional column names omitted from this shard's Msg_* schema.
        - ``extra_columns``: list of ``(col_name, col_type)`` added to this shard's Msg_* schema.
        - ``reverse_column_order``: reverse non-PK columns to test name-based view alignment.
        - ``name2id_order``: explicit ordered list of usernames for Name2Id rowid assignment.
        - ``omit_name2id``: omit Name2Id table in this shard.
        """
        shard_paths: List[Path] = []
        opts_by_shard = shard_options or {}

        for shard_idx in range(num_shards):
            db_path = self.msg_dir / f"message_{shard_idx}.db"
            shard_paths.append(db_path)
            shard_time = self.base_time - (shard_idx * YEAR_SECONDS)
            msgs = shard_data.get(shard_idx, [])
            sopts = opts_by_shard.get(shard_idx, {})
            omit_cols = {c.lower() for c in sopts.get("omit_columns", ())}
            extra_cols: List[tuple[str, str]] = list(sopts.get("extra_columns", ()))
            omit_name2id = bool(sopts.get("omit_name2id", False))

            name2id_ddl = (
                ""
                if omit_name2id
                else "CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);"
            )
            sql_schema = f"""
                CREATE TABLE TimeStamp(timestamp INTEGER);
                CREATE TABLE wcdb_builtin_compression_record(
                    tableName TEXT PRIMARY KEY,
                    columns TEXT,
                    rowid INTEGER
                ) WITHOUT ROWID;
                {name2id_ddl}
            """

            if with_reserve:
                create_sqlite_db_with_reserve(db_path, sql_schema)
            else:
                with contextlib.closing(sqlite3.connect(db_path)) as db:
                    db.executescript(sql_schema)

            with contextlib.closing(sqlite3.connect(db_path)) as db:
                db.execute("INSERT INTO TimeStamp VALUES(?)", (shard_time,))

                # Register users and senders in Name2Id
                chat_tables = set(m["chat"] for m in msgs)
                all_senders = set(m["sender"] for m in msgs if m.get("sender")).union(chat_tables)
                custom_order: Optional[Iterable[str]] = sopts.get("name2id_order")
                if custom_order is not None:
                    ordered_senders: List[str] = list(custom_order)
                    for s in sorted(all_senders):
                        if s not in ordered_senders:
                            ordered_senders.append(s)
                else:
                    ordered_senders = sorted(all_senders)

                sender_map: Dict[str, int] = {}
                if not omit_name2id:
                    for rowid, sender in enumerate(ordered_senders, start=1):
                        db.execute(
                            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 1)",
                            (rowid, sender),
                        )
                        sender_map[sender] = rowid

                # Determine shard-specific Msg_<hash> column definitions
                msg_cols = [
                    (name, col_type)
                    for name, col_type in _DEFAULT_MSG_COLUMNS
                    if name.lower() not in omit_cols
                ]
                if sopts.get("reverse_column_order") and len(msg_cols) > 1:
                    msg_cols = [msg_cols[0], *reversed(msg_cols[1:])]
                msg_cols.extend(extra_cols)
                active_col_names = [name for name, _ in msg_cols]

                # Create Msg_<hash> tables
                for chat in chat_tables:
                    tname = md5_table(chat)
                    col_ddl = ",\n                            ".join(
                        f'"{name}" {col_type}' for name, col_type in msg_cols
                    )
                    db.execute(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{tname}"(
                            {col_ddl}
                        );
                        """
                    )
                    if "server_id" in active_col_names:
                        db.execute(
                            f'CREATE INDEX IF NOT EXISTS "{tname}_SERVERID" ON "{tname}"(server_id);'
                        )
                    if "sort_seq" in active_col_names:
                        db.execute(
                            f'CREATE INDEX IF NOT EXISTS "{tname}_SORTSEQ" ON "{tname}"(sort_seq);'
                        )

                # Insert messages
                for m in msgs:
                    tname = md5_table(m["chat"])
                    if "real_sender_id" in m:
                        sender_rowid = m["real_sender_id"]
                    else:
                        sender_rowid = sender_map.get(m.get("sender", ""), 1)
                    kind = m.get("type", TYPE_TEXT)
                    subtype = m.get("subtype", 0)
                    local_type = m["local_type"] if "local_type" in m else ((subtype << 32) | kind)
                    ts = m["create_time"] if "create_time" in m else shard_time

                    content: Any = m["content"] if "content" in m else ""
                    compress_col: Any = m.get("compress_content")
                    wc_ct: Any = WCDB_CT_PLAIN

                    compression = m.get("compression")
                    if compression == "zstd":
                        if isinstance(content, str):
                            content = content.encode("utf-8")
                        content = self._compress_zstd(content)
                        wc_ct = WCDB_CT_ZSTD
                    elif compression == "zstd_magic_only":
                        if isinstance(content, str):
                            content = content.encode("utf-8")
                        content = self._compress_zstd(content)
                        wc_ct = WCDB_CT_PLAIN
                    elif compression == "zlib":
                        if isinstance(content, str):
                            content = content.encode("utf-8")
                        compress_col = zlib.compress(content)
                        content = None
                        wc_ct = WCDB_CT_PLAIN
                    elif compression == "zstd_compress_col":
                        if isinstance(content, str):
                            content = content.encode("utf-8")
                        compress_col = self._compress_zstd(content)
                        content = None
                        wc_ct = WCDB_CT_PLAIN

                    if "wcdb_ct_message_content" in m:
                        wc_ct = m["wcdb_ct_message_content"]

                    source_val: Any = m["source"] if "source" in m else ""
                    wc_ct_src: Any = WCDB_CT_PLAIN
                    if source_val and m.get("source_compression") == "zstd":
                        if isinstance(source_val, str):
                            source_val = source_val.encode("utf-8")
                        source_val = self._compress_zstd(source_val)
                        wc_ct_src = WCDB_CT_ZSTD
                    if "wcdb_ct_source" in m:
                        wc_ct_src = m["wcdb_ct_source"]

                    row_map: Dict[str, Any] = {
                        "local_id": m.get("local_id"),
                        "server_id": m.get("server_id"),
                        "local_type": local_type,
                        "sort_seq": m["sort_seq"] if "sort_seq" in m else ts,
                        "real_sender_id": sender_rowid,
                        "create_time": ts,
                        "status": m["status"] if "status" in m else 2,
                        "upload_status": m.get("upload_status"),
                        "download_status": m.get("download_status"),
                        "server_seq": m.get("server_seq"),
                        "origin_source": m.get("origin_source"),
                        "source": source_val,
                        "message_content": content,
                        "compress_content": compress_col,
                        "packed_info_data": m.get("packed_info_data"),
                        "WCDB_CT_message_content": wc_ct,
                        "WCDB_CT_source": wc_ct_src,
                    }
                    for extra_name, _ in extra_cols:
                        row_map[extra_name] = m.get(extra_name)

                    quoted_cols = ", ".join(f'"{c}"' for c in active_col_names)
                    placeholders = ", ".join("?" for _ in active_col_names)
                    db.execute(
                        f'INSERT INTO "{tname}"({quoted_cols}) VALUES({placeholders})',
                        [row_map[c] for c in active_col_names],
                    )

                db.commit()

        return shard_paths

    def build_default_dataset(self, with_reserve: bool = False) -> None:
        """
        Build a comprehensive, realistic multi-shard WeChat dataset covering all test cases:
        - Contacts: Alice, Bob, Charlie, Myself, and group chat robot_test@chatroom.
        - Sessions: Alice, Bob, robot_test@chatroom.
        - 5 Shards: message_0.db (2026) to message_4.db (2022).
        - Message kinds: Text, zstd compressed text, legacy zlib text, Image XML,
          AppMsg link (Type 49, subtype 5), Anti-recall notice (Type 10000).
        """
        contacts = [
            {
                "username": "wxid_alice111111",
                "alias": "alice_alias",
                "remark": "Alice Remark",
                "nick_name": "Alice Wonder",
            },
            {
                "username": "wxid_bob2222222",
                "alias": "bob_alias",
                "remark": "Bob Colleague",
                "nick_name": "Bob Builder",
            },
            {
                "username": "wxid_charlie3333",
                "alias": "charlie_c",
                "remark": "Charlie Team",
                "nick_name": "Charlie Chaplin",
            },
            {
                "username": "wxid_me123456789",
                "alias": "my_alias",
                "remark": "Self",
                "nick_name": "Me",
            },
        ]

        chatrooms = [
            {
                "username": "robot_test@chatroom",
                "owner": "wxid_alice111111",
                "members": [
                    "wxid_alice111111",
                    "wxid_bob2222222",
                    "wxid_charlie3333",
                    "wxid_me123456789",
                ],
            }
        ]

        sessions = [
            {
                "username": "wxid_alice111111",
                "summary": "See you tomorrow!",
                "unread_count": 0,
                "last_timestamp": self.base_time,
                "last_sender": "wxid_alice111111",
            },
            {
                "username": "robot_test@chatroom",
                "summary": "Alice: Please check the report",
                "unread_count": 2,
                "last_timestamp": self.base_time - 120,
                "last_sender": "wxid_alice111111",
            },
            {
                "username": "wxid_bob2222222",
                "summary": "Lunch at 12?",
                "unread_count": 0,
                "last_timestamp": self.base_time - 3600,
                "last_sender": "wxid_bob2222222",
            },
        ]

        # Multi-shard messages
        shard_data: Dict[int, List[Dict[str, Any]]] = {
            0: [
                # Shard 0: Current year (2026)
                {
                    "local_id": 1,
                    "server_id": 10001,
                    "chat": "wxid_alice111111",
                    "sender": "wxid_alice111111",
                    "type": TYPE_TEXT,
                    "content": "Hello! How are you doing today?",
                    "create_time": self.base_time - 300,
                },
                {
                    "local_id": 2,
                    "server_id": 10002,
                    "chat": "wxid_alice111111",
                    "sender": "wxid_me123456789",
                    "type": TYPE_TEXT,
                    "compression": "zstd",
                    "content": "I am doing great! Here is a long zstd-compressed reply for testing.",
                    "create_time": self.base_time - 240,
                },
                {
                    "local_id": 3,
                    "server_id": 10003,
                    "chat": "robot_test@chatroom",
                    "sender": "wxid_alice111111",
                    "type": TYPE_APPMSG,
                    "subtype": SUBTYPE_LINK,
                    "content": '<msg><appmsg appid="" mediatype="0"><title>Multi-Shard Database Guide</title><url>https://example.com/guide</url><des>In-depth architectural analysis</des><type>5</type></appmsg></msg>',
                    "create_time": self.base_time - 180,
                },
                {
                    "local_id": 4,
                    "server_id": 10004,
                    "chat": "robot_test@chatroom",
                    "sender": "wxid_bob2222222",
                    "type": TYPE_IMAGE,
                    "content": '<msg><img hdlength="102400" length="51200" md5="e10adc3949ba59abbe56e057f20f883e" cdnthumburl="https://example.com/thumb.jpg" /></msg>',
                    "create_time": self.base_time - 120,
                },
                {
                    "local_id": 5,
                    "server_id": 10005,
                    "chat": "robot_test@chatroom",
                    "sender": "wxid_alice111111",
                    "type": TYPE_TEXT,
                    "content": "Secret message to be recalled shortly",
                    "create_time": self.base_time - 60,
                },
                {
                    "local_id": 6,
                    "server_id": 10006,
                    "chat": "robot_test@chatroom",
                    "sender": "wxid_alice111111",
                    "type": TYPE_SYSMSG,
                    "content": "Alice 撤回了一条消息",
                    "create_time": self.base_time - 30,
                },
            ],
            1: [
                # Shard 1: Previous year (2025)
                {
                    "local_id": 101,
                    "server_id": 20001,
                    "chat": "wxid_alice111111",
                    "sender": "wxid_alice111111",
                    "type": TYPE_TEXT,
                    "content": "Annual review message from 2025",
                    "create_time": self.base_time - YEAR_SECONDS - 500,
                },
                {
                    "local_id": 102,
                    "server_id": 20002,
                    "chat": "robot_test@chatroom",
                    "sender": "wxid_charlie3333",
                    "type": TYPE_TEXT,
                    "compression": "zlib",
                    "content": "Legacy zlib compressed payload from 2025 project kickoff",
                    "create_time": self.base_time - YEAR_SECONDS - 400,
                },
            ],
            2: [
                # Shard 2: 2024
                {
                    "local_id": 201,
                    "server_id": 30001,
                    "chat": "robot_test@chatroom",
                    "sender": "wxid_bob2222222",
                    "type": TYPE_TEXT,
                    "content": "Historical message from 2024 database shard",
                    "create_time": self.base_time - 2 * YEAR_SECONDS,
                }
            ],
            3: [
                # Shard 3: 2023
                {
                    "local_id": 301,
                    "server_id": 40001,
                    "chat": "wxid_alice111111",
                    "sender": "wxid_alice111111",
                    "type": TYPE_TEXT,
                    "content": "Ancient archive text from 2023",
                    "create_time": self.base_time - 3 * YEAR_SECONDS,
                }
            ],
            4: [
                # Shard 4: 2022
                {
                    "local_id": 401,
                    "server_id": 50001,
                    "chat": "wxid_bob2222222",
                    "sender": "wxid_bob2222222",
                    "type": TYPE_TEXT,
                    "content": "Initial onboarding message in 2022",
                    "create_time": self.base_time - 4 * YEAR_SECONDS,
                }
            ],
        }

        self.build_contact_db(contacts, chatrooms, with_reserve=with_reserve)
        self.build_session_db(sessions, with_reserve=with_reserve)
        self.build_shards(shard_data, num_shards=5, with_reserve=with_reserve)

    def build_realistic_dataset(self, with_reserve: bool = False) -> Dict[str, Any]:
        """Build a realistic WeChat 4.x synthetic dataset exposing real-world schema quirks.

        Includes:
        - Duplicate local_id values across shards (independent AUTOINCREMENT per shard)
        - Permuted Name2Id rowids across shards (rowid 1 refers to different users per shard)
        - Per-shard schema drift (missing optional columns and reversed column order)
        - Non-empty packed_info_data BLOB whose MD5 differs from XML <img md5="...">
        - Compression variants: zstd with WCDB_CT=4, raw zstd magic with WCDB_CT=0,
          legacy zlib in compress_content, zstd-compressed source XML, and NULL content
        - Time ties (identical create_time within & across shards), NULL/zero create_time & server_id,
          and 64-bit server_id > 2^53
        - Group chat wxid prefix ("wxid:...\\n"), @im.chatroom group, quoted <refermsg> reply,
          XML revoke (10002), and unresolved chatroom_member ID
        - Mixed-case/Unicode NFKC names, SQL LIKE wildcard chars (%_\\), NULL contact fields,
          tags column, and contact_label table
        """
        xml_img_md5 = "11111111111111111111111111111111"
        packed_img_md5 = "22222222222222222222222222222222"
        packed_blob = encode_packed_image_info(
            md5=packed_img_md5,
            file_name=f"{packed_img_md5}.dat",
            thumb_md5="33333333333333333333333333333333",
        )

        contacts = [
            {
                "username": "wxid_real_alice",
                "alias": "Alice_100%_Alias",
                "remark": "Ａｌｉｃｅ Team",
                "nick_name": "Alice Real",
                "tags": "vip,work",
                "delete_flag": 0,
                "verify_flag": 0,
            },
            {
                "username": "wxid_real_bob",
                "alias": "bob\\slash_alias",
                "remark": None,
                "nick_name": "Bob MixedCase",
                "tags": "private_tag",
                "delete_flag": 0,
                "verify_flag": 0,
            },
            {
                "username": "wxid_real_nulls",
                "alias": None,
                "remark": None,
                "nick_name": None,
                "tags": None,
                "delete_flag": 1,
                "verify_flag": 0,
            },
            {
                "username": "wxid_real_me",
                "alias": "me_real",
                "remark": "Self",
                "nick_name": "Me",
                "tags": "",
                "delete_flag": 0,
                "verify_flag": 0,
            },
        ]
        labels = [
            {"label_id": 1, "label_name": "vip"},
            {"label_id": 2, "label_name": "private_tag"},
        ]
        chatrooms = [
            {
                "username": "real_group@chatroom",
                "owner": "wxid_real_alice",
                "members": ["wxid_real_alice", "wxid_real_bob", "wxid_real_me"],
                "unresolved_member_ids": [9999],
                "ext_buffer": b"\x08\x01\x12\x04meta",
            },
            {
                "username": "wecom_room@im.chatroom",
                "owner": "wxid_real_alice",
                "members": ["wxid_real_alice", "wxid_real_me"],
            },
        ]
        sessions = [
            {
                "username": "wxid_real_alice",
                "summary": "Latest direct msg",
                "unread_count": 3,
                "last_timestamp": self.base_time,
                "last_sender": "wxid_real_alice",
                "is_hidden": 0,
            },
            {
                "username": "real_group@chatroom",
                "summary": "Bob MixedCase: Check packed image",
                "unread_count": 1,
                "last_timestamp": self.base_time - 10,
                "last_sender": "wxid_real_bob",
                "is_hidden": 0,
            },
            {
                "username": "wecom_room@im.chatroom",
                "summary": None,
                "unread_count": 0,
                "last_timestamp": None,
                "last_sender": None,
                "is_hidden": 1,
            },
        ]

        tie_ts = self.base_time - 500
        shard_data: Dict[int, List[Dict[str, Any]]] = {
            0: [
                # Duplicate local_id=1 across shards, same tie_ts as shard 1
                {
                    "local_id": 1,
                    "server_id": 9007199254740995,  # > 2^53 64-bit server_id
                    "chat": "wxid_real_alice",
                    "sender": "wxid_real_alice",
                    "type": TYPE_TEXT,
                    "content": "Tie timestamp message in shard 0",
                    "create_time": tie_ts,
                    "sort_seq": tie_ts * 1000 + 2,
                    "upload_status": 0,
                    "download_status": 0,
                    "server_seq": 501,
                    "origin_source": 2,
                    "source": "<msgsource><silence>0</silence></msgsource>",
                    "source_compression": "zstd",
                },
                {
                    "local_id": 2,
                    "server_id": 100202,
                    "chat": "wxid_real_alice",
                    "sender": "wxid_real_me",
                    "type": TYPE_TEXT,
                    "compression": "zstd_magic_only",
                    "content": "Zstd payload without WCDB_CT flag set",
                    "create_time": self.base_time - 200,
                    "sort_seq": (self.base_time - 200) * 1000,
                },
                {
                    "local_id": 3,
                    "server_id": 0,  # Local/unsent message with server_id=0
                    "chat": "wxid_real_alice",
                    "sender": "wxid_real_me",
                    "type": TYPE_TEXT,
                    "content": None,  # NULL content
                    "create_time": 0,  # Zero timestamp boundary
                    "sort_seq": 0,
                },
                {
                    "local_id": 4,
                    "server_id": 100204,
                    "chat": "real_group@chatroom",
                    "sender": "wxid_real_bob",
                    "type": TYPE_IMAGE,
                    "content": (
                        f'wxid_real_bob:\n<msg><img hdlength="204800" length="65536" '
                        f'md5="{xml_img_md5}" /></msg>'
                    ),
                    "packed_info_data": packed_blob,
                    "create_time": self.base_time - 100,
                    "sort_seq": (self.base_time - 100) * 1000,
                },
                {
                    "local_id": 5,
                    "server_id": 100205,
                    "chat": "real_group@chatroom",
                    "sender": "wxid_real_alice",
                    "type": TYPE_APPMSG,
                    "subtype": SUBTYPE_QUOTE,
                    "content": (
                        "wxid_real_alice:\n<msg><appmsg><title>Replying to Bob</title><type>57</type>"
                        "<refermsg><type>1</type><svrid>100204</svrid>"
                        "<fromusr>wxid_real_bob</fromusr><chatusr>wxid_real_bob</chatusr>"
                        "<displayname>Bob MixedCase</displayname>"
                        "<content>secret bob quote payload</content></refermsg></appmsg></msg>"
                    ),
                    "create_time": self.base_time - 50,
                    "sort_seq": (self.base_time - 50) * 1000,
                },
                {
                    "local_id": 6,
                    "server_id": 100206,
                    "chat": "real_group@chatroom",
                    "sender": "wxid_real_alice",
                    "real_sender_id": 88888,  # Unmapped real_sender_id
                    "type": TYPE_REVOKE,
                    "content": '<sysmsg type="revokemsg"><revokemsg><newmsgid>100205</newmsgid></revokemsg></sysmsg>',
                    "create_time": self.base_time - 20,
                    "sort_seq": (self.base_time - 20) * 1000,
                },
            ],
            1: [
                # Duplicate local_id=1 and identical tie_ts as shard 0, with swapped Name2Id rowids!
                {
                    "local_id": 1,
                    "server_id": 200101,
                    "chat": "wxid_real_alice",
                    "sender": "wxid_real_bob",
                    "type": TYPE_TEXT,
                    "content": "Tie timestamp message in shard 1",
                    "create_time": tie_ts,
                    "sort_seq": tie_ts * 1000 + 2,
                },
                {
                    "local_id": 2,
                    "server_id": 200102,
                    "chat": "wxid_real_alice",
                    "sender": "wxid_real_alice",
                    "type": TYPE_TEXT,
                    "compression": "zlib",
                    "content": "Shard 1 legacy zlib message with CaseSensitiveToken",
                    "create_time": self.base_time - YEAR_SECONDS,
                    "sort_seq": (self.base_time - YEAR_SECONDS) * 1000,
                },
            ],
            2: [
                # Shard 2 has reversed column order and duplicate local_id=1
                {
                    "local_id": 1,
                    "server_id": None,  # NULL server_id
                    "chat": "wxid_real_alice",
                    "sender": "wxid_real_me",
                    "type": TYPE_TEXT,
                    "content": "Shard 2 message with reversed column layout",
                    "create_time": self.base_time - 2 * YEAR_SECONDS,
                    "sort_seq": (self.base_time - 2 * YEAR_SECONDS) * 1000,
                },
            ],
        }

        shard_options = {
            0: {
                "name2id_order": ["wxid_real_alice", "wxid_real_bob", "wxid_real_me", "real_group@chatroom"],
                "extra_columns": [("extra_v42_col", "TEXT DEFAULT NULL")],
            },
            1: {
                # Swapped rowid 1 -> bob, rowid 2 -> alice; omits optional columns
                "name2id_order": ["wxid_real_bob", "wxid_real_alice", "wxid_real_me"],
                "omit_columns": ["packed_info_data", "origin_source", "server_seq"],
            },
            2: {
                "name2id_order": ["wxid_real_me", "wxid_real_alice"],
                "reverse_column_order": True,
            },
        }

        self.build_contact_db(
            contacts,
            chatrooms,
            with_reserve=with_reserve,
            labels=labels,
            include_tags=True,
            include_extended_columns=True,
        )
        self.build_session_db(sessions, with_reserve=with_reserve, include_extended_columns=True)
        self.build_shards(shard_data, num_shards=3, with_reserve=with_reserve, shard_options=shard_options)
        self.build_hardlink_db(
            dir2id={1: "real_group@chatroom", 2: "2026-12"},
            images=[
                {
                    "md5": packed_img_md5,
                    "file_name": f"{packed_img_md5}.dat",
                    "file_size": 65536,
                    "dir1": 1,
                    "dir2": 2,
                    "type": 2,
                }
            ],
        )

        return {
            "xml_img_md5": xml_img_md5,
            "packed_img_md5": packed_img_md5,
            "tie_ts": tie_ts,
        }

    def encrypt_all(self, enc_key: Union[bytes, str], target_dir: Union[str, Path]) -> Path:
        """
        Encrypt all SQLite databases in this fixture into a target directory
        using the SQLCipher 4 generator.
        """
        target_dir = Path(target_dir)
        for sub in ("message", "contact", "session"):
            src_sub = self.root / sub
            dst_sub = target_dir / sub
            dst_sub.mkdir(parents=True, exist_ok=True)
            for db_file in src_sub.glob("*.db"):
                dst_file = dst_sub / db_file.name
                encrypt_sqlite_db(db_file, dst_file, enc_key)

        return target_dir

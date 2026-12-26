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
Synthetic coverage for the message_fts.db shadow-table fast path in HistoryReader.search_messages.

Every identifier, message body and database file in this module is generated from
scratch inside pytest tmp_path. No live WeChat database, chat name or message
content is referenced.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pytest

from tests.fixtures.wechat_generator import TYPE_TEXT, SyntheticWeChatFixture
from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy_scope import SessionMetaIndex

ALICE = "wxid_alice111111"
BOB = "wxid_bob2222222"
SELF = "wxid_me123456789"
GROUP = "robot_test@chatroom"

KEYWORD = "needle"
ALICE_MARK = "alphanote"
GROUP_MARK = "groupnote"
TAIL_MARK = "tailnote"

ALICE_COUNT = 5
GROUP_COUNT = 5
TAIL_LOCAL_ID = 99
TOTAL_MESSAGES = ALICE_COUNT + GROUP_COUNT + 1


def _build_messages(base_time: int) -> List[Dict[str, Any]]:
    """Return a deterministic message list: direct chat, group chat and one newest tail row."""
    messages: List[Dict[str, Any]] = []
    for i in range(1, ALICE_COUNT + 1):
        messages.append(
            {
                "local_id": i,
                "server_id": 1000 + i,
                "chat": ALICE,
                "sender": ALICE,
                "type": TYPE_TEXT,
                "content": f"{KEYWORD} {ALICE_MARK} {i}",
                "create_time": base_time - 1000 + i * 10,
                "sort_seq": base_time - 1000 + i * 10,
            }
        )
    for i in range(1, GROUP_COUNT + 1):
        messages.append(
            {
                "local_id": 10 + i,
                "server_id": 2000 + i,
                "chat": GROUP,
                "sender": BOB,
                "type": TYPE_TEXT,
                "content": f"{KEYWORD} {GROUP_MARK} {i}",
                "create_time": base_time - 900 + i * 10,
                "sort_seq": base_time - 900 + i * 10,
            }
        )
    messages.append(
        {
            "local_id": TAIL_LOCAL_ID,
            "server_id": 3001,
            "chat": BOB,
            "sender": BOB,
            "type": TYPE_TEXT,
            "content": f"{KEYWORD} {TAIL_MARK}",
            "create_time": base_time,
            "sort_seq": base_time,
        }
    )
    return messages


def _write_fts_shadow_db(
    root: Path,
    messages: Sequence[Dict[str, Any]],
    *,
    unindexed_local_ids: Iterable[int] = (),
    sort_seq_overrides: Optional[Dict[int, int]] = None,
) -> Path:
    """Create a synthetic message_fts.db with name2id and two plain shadow content tables."""
    skipped = set(int(x) for x in unindexed_local_ids)
    overrides = {int(k): int(v) for k, v in (sort_seq_overrides or {}).items()}
    fts_path = root / "message" / "message_fts.db"
    with contextlib.closing(sqlite3.connect(fts_path)) as con:
        con.executescript(
            """
            CREATE TABLE name2id(username TEXT);
            CREATE TABLE message_fts_v4_0_content(
                id INTEGER PRIMARY KEY, c0 TEXT, c1 INTEGER, c2 INTEGER,
                c3 INTEGER, c4 INTEGER, c5 TEXT, c6 INTEGER
            );
            CREATE TABLE message_fts_v4_1_content(
                id INTEGER PRIMARY KEY, c0 TEXT, c1 INTEGER, c2 INTEGER,
                c3 INTEGER, c4 INTEGER, c5 TEXT, c6 INTEGER
            );
            """
        )
        name_ids: Dict[str, int] = {}
        for idx, uname in enumerate((ALICE, BOB, GROUP), start=1):
            con.execute("INSERT INTO name2id(rowid, username) VALUES (?, ?)", (idx, uname))
            name_ids[uname] = idx

        shadow_rowid = 1
        for msg in messages:
            local_id = int(msg["local_id"])
            if local_id in skipped:
                continue
            table = "message_fts_v4_0_content" if local_id % 2 else "message_fts_v4_1_content"
            con.execute(
                f"INSERT INTO {table}(id, c0, c1, c2, c3, c4, c5, c6) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    shadow_rowid,
                    msg["content"],
                    local_id,
                    overrides.get(local_id, int(msg["sort_seq"])),
                    int(msg["type"]),
                    name_ids[msg["chat"]],
                    "",
                    int(msg["create_time"]),
                ),
            )
            shadow_rowid += 1
        con.commit()
    return fts_path


def _build_environment(
    root: Path,
    *,
    with_fts: bool = True,
    unindexed_local_ids: Iterable[int] = (),
    sort_seq_overrides: Optional[Dict[int, int]] = None,
) -> List[Dict[str, Any]]:
    """Materialize a synthetic decrypted WeChat tree plus an optional shadow FTS database."""
    fixture = SyntheticWeChatFixture(root)
    base_time = fixture.base_time
    messages = _build_messages(base_time)

    contacts = [
        {"username": ALICE, "remark": "Alice Remark", "nick_name": "Alice Wonder"},
        {"username": BOB, "remark": "Bob Colleague", "nick_name": "Bob Builder"},
        {"username": SELF, "remark": "Self", "nick_name": "Me"},
    ]
    chatrooms = [
        {
            "username": GROUP,
            "owner": ALICE,
            "members": [ALICE, BOB, SELF],
        }
    ]
    sessions = [
        {"username": ALICE, "last_timestamp": base_time - 100},
        {"username": BOB, "last_timestamp": base_time - 200},
        {"username": GROUP, "last_timestamp": base_time - 50},
    ]

    fixture.build_contact_db(contacts, chatrooms)
    fixture.build_session_db(sessions)
    fixture.build_shards({0: messages}, num_shards=1)
    if with_fts:
        _write_fts_shadow_db(
            root,
            messages,
            unindexed_local_ids=unindexed_local_ids,
            sort_seq_overrides=sort_seq_overrides,
        )
    return messages


def _search(root: Path, **kwargs: Any) -> List[Dict[str, Any]]:
    reader = HistoryReader(root)
    try:
        return list(reader.search_messages(KEYWORD, **kwargs))
    finally:
        reader.close()


def _keys(hits: Sequence[Dict[str, Any]]) -> List[Tuple[str, int]]:
    return [(str(h["session"]), int(h["local_id"])) for h in hits]


def _privacy_config(root: Path, **overrides: Any) -> Config:
    params: Dict[str, Any] = {
        "db_dir": root,
        "wechat_base_dir": root,
        "keys_file": root / "keys.json",
        "decrypted_dir": root,
        "decoded_image_dir": root / "decoded_images",
        "runtime_dir": root / "runtime",
        "wxid": SELF,
    }
    params.update(overrides)
    return Config(**params)


def test_shadow_tables_return_hits_newest_first(tmp_path: Path) -> None:
    _build_environment(tmp_path)
    hits = _search(tmp_path, limit=50)

    assert len(hits) == TOTAL_MESSAGES
    assert {str(h["session"]) for h in hits} == {ALICE, BOB, GROUP}
    times = [int(h["create_time"]) for h in hits]
    assert times == sorted(times, reverse=True)
    assert all(KEYWORD in str(h["content"]) for h in hits)


def test_shadow_path_honours_limit_and_offset(tmp_path: Path) -> None:
    _build_environment(tmp_path)
    first_page = _search(tmp_path, limit=2)
    second_page = _search(tmp_path, limit=2, offset=2)

    assert len(first_page) == 2
    assert len(second_page) == 2
    assert not set(_keys(first_page)) & set(_keys(second_page))
    assert int(first_page[0]["create_time"]) >= int(second_page[0]["create_time"])


def test_excluded_sessions_never_leak_and_page_is_not_shrunk(tmp_path: Path) -> None:
    _build_environment(tmp_path)
    hits = _search(tmp_path, limit=50, excluded_sessions=[GROUP])

    assert len(hits) == ALICE_COUNT + 1
    assert all(str(h["session"]) != GROUP for h in hits)
    assert all(GROUP_MARK not in str(h["content"]) for h in hits)

    # Skip excluded conversations before pagination.
    page = _search(tmp_path, limit=3, excluded_sessions=[GROUP])
    assert len(page) == 3
    assert all(str(h["session"]) != GROUP for h in page)


def test_excluded_sessions_filter_on_fallback_path(tmp_path: Path) -> None:
    _build_environment(tmp_path, with_fts=False)
    hits = _search(tmp_path, limit=50, excluded_sessions=[GROUP])

    assert len(hits) == ALICE_COUNT + 1
    assert all(str(h["session"]) != GROUP for h in hits)


def test_missing_newest_message_is_found_in_shards(tmp_path: Path) -> None:
    _build_environment(tmp_path, unindexed_local_ids=[TAIL_LOCAL_ID])
    hits = _search(tmp_path, limit=50)

    assert (BOB, TAIL_LOCAL_ID) in _keys(hits)
    assert len(hits) == TOTAL_MESSAGES
    assert int(hits[0]["local_id"]) == TAIL_LOCAL_ID


def test_stale_shadow_sequence_does_not_duplicate_messages(tmp_path: Path) -> None:
    _build_environment(tmp_path, sort_seq_overrides={TAIL_LOCAL_ID: 1})
    hits = _search(tmp_path, limit=50)

    assert len(hits) == TOTAL_MESSAGES
    assert _keys(hits).count((BOB, TAIL_LOCAL_ID)) == 1


def test_missing_fts_database_falls_back_to_shard_scan(tmp_path: Path) -> None:
    _build_environment(tmp_path, with_fts=False)
    hits = _search(tmp_path, limit=50)

    assert len(hits) == TOTAL_MESSAGES
    assert {str(h["session"]) for h in hits} == {ALICE, BOB, GROUP}


def test_markup_query_falls_back_to_shard_scan(tmp_path: Path) -> None:
    _build_environment(tmp_path)
    reader = HistoryReader(tmp_path)
    try:
        # '<' is never indexed verbatim in the shadow content column.
        assert reader.search_messages("<msg>", limit=10) == []
        assert len(reader.search_messages(KEYWORD, limit=50)) == TOTAL_MESSAGES
    finally:
        reader.close()


def test_sender_and_time_filters_apply_on_shadow_path(tmp_path: Path) -> None:
    messages = _build_environment(tmp_path)
    base_time = int(messages[0]["create_time"]) + 1000

    sender_hits = _search(tmp_path, limit=50, sender=ALICE)
    assert len(sender_hits) == ALICE_COUNT
    assert {str(h["session"]) for h in sender_hits} == {ALICE}

    window_hits = _search(tmp_path, limit=50, since_time=base_time - 950, until_time=base_time - 850)
    assert window_hits
    assert all(base_time - 950 <= int(h["create_time"]) <= base_time - 850 for h in window_hits)


def test_verified_search_skips_unrelated_shards_and_invalidates_both_sources(tmp_path: Path) -> None:
    from chatvault_mcp.db.shards import md5_table

    _build_environment(tmp_path)
    with HistoryReader(tmp_path) as reader:
        reader.search_messages(KEYWORD)
        assert len(reader.search_messages(ALICE_MARK)) == ALICE_COUNT
        # Count candidate tables via the actual query plan, including uncompressed text.
        statements = []
        reader.shards.get_connection().set_trace_callback(statements.append)
        assert len(reader.search_messages(TAIL_MARK)) == 1
        assert any("local_id IN (" in sql for sql in statements)
        assert not any(f'FROM "v_{md5_table(ALICE)}"' in sql for sql in statements)
        with contextlib.closing(sqlite3.connect(reader.fts_db)) as db, db:
            db.execute("DELETE FROM message_fts_v4_0_content WHERE c1=99")
        assert len(reader.search_messages(TAIL_MARK)) == 1
        assert len(reader.search_messages(TAIL_MARK)) == 1
        with contextlib.closing(sqlite3.connect(tmp_path / "message/message_0.db")) as db, db:
            db.execute(f'UPDATE "{md5_table(ALICE)}" SET message_content=? WHERE local_id=1', ("changed",))
        assert len(reader.search_messages("changed")) == 1


def test_mcp_search_all_hides_excluded_group(tmp_path: Path) -> None:
    _build_environment(tmp_path)
    reader = HistoryReader(tmp_path)
    try:
        server = create_mcp_server(
            config=_privacy_config(tmp_path, excluded_groups=[GROUP]),
            reader=reader,
            core_only=True,
        )
        payload = server.call_tool_sync(
            "wechat_core_search_all", {"query": KEYWORD, "limit": 50}
        )
        results = payload["results"]
        assert results
        assert all(GROUP_MARK not in str(item.get("content", "")) for item in results)
        assert len(results) == ALICE_COUNT + 1
    finally:
        reader.close()


def test_session_meta_index_is_reused_until_sources_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build_environment(tmp_path)
    reader = HistoryReader(tmp_path)
    try:
        server = create_mcp_server(
            config=_privacy_config(tmp_path, excluded_groups=[GROUP]),
            reader=reader,
            core_only=True,
        )
        counter = {"builds": 0}
        original_build = SessionMetaIndex.build

        def counting_build(cls, reader_arg, *, include_chats=True, policy=None):
            counter["builds"] += 1
            return original_build(reader_arg, include_chats=include_chats, policy=policy)

        monkeypatch.setattr(SessionMetaIndex, "build", classmethod(counting_build))

        server.call_tool_sync("wechat_core_search_all", {"query": KEYWORD, "limit": 20})
        server.call_tool_sync("wechat_core_search_all", {"query": KEYWORD, "limit": 20})
        assert counter["builds"] == 1

        contact_db = reader.contact_db
        stat = os.stat(contact_db)
        os.utime(contact_db, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

        server.call_tool_sync("wechat_core_search_all", {"query": KEYWORD, "limit": 20})
        assert counter["builds"] == 2
    finally:
        reader.close()


@pytest.mark.parametrize("case", ["gap", "stale", "session_missing", "bad_column", "unicode"])
def test_shadow_never_overrides_authoritative_content(tmp_path: Path, case: str) -> None:
    missing = {"gap": [1], "session_missing": [TAIL_LOCAL_ID]}.get(case, [])
    _build_environment(tmp_path, unindexed_local_ids=missing)
    query = KEYWORD
    if case == "session_missing":
        (tmp_path / "session/session.db").unlink()
    with contextlib.closing(sqlite3.connect(tmp_path / "message/message_fts.db")) as conn, conn:
        if case == "stale":
            conn.execute("UPDATE message_fts_v4_0_content SET c0='staleonly' WHERE c1=1")
            query = "staleonly"
        if case == "bad_column":
            conn.execute("UPDATE message_fts_v4_0_content SET c6='unknown'")
        if case == "unicode":
            from chatvault_mcp.db.shards import md5_table

            query = "école_%"
            with contextlib.closing(sqlite3.connect(tmp_path / "message/message_0.db")) as shard, shard:
                shard.execute(f'UPDATE "{md5_table(ALICE)}" SET message_content=? WHERE local_id=1', ("ÉCOLE_%",))
            conn.execute("UPDATE message_fts_v4_0_content SET c0='ÉCOLE_%' WHERE c1=1")
    with HistoryReader(tmp_path) as reader:
        for _ in range(2):
            hits = reader.search_messages(query, limit=50)
            assert len(hits) == {"stale": 0, "unicode": 1}.get(case, TOTAL_MESSAGES)
            assert all(query in h["content"].lower() for h in hits)


def test_deep_page_with_all_matches_in_one_shadow_table(tmp_path: Path) -> None:
    fixture = SyntheticWeChatFixture(tmp_path)
    messages = [
        dict(_build_messages(fixture.base_time)[0], local_id=i*2, server_id=i,
             create_time=fixture.base_time+i, sort_seq=fixture.base_time+i)
        for i in range(1, 1011)
    ]
    fixture.build_shards({0: messages}, num_shards=1)
    _write_fts_shadow_db(tmp_path, messages)
    with HistoryReader(tmp_path) as reader:
        for _ in range(2):
            page = reader.search_messages(KEYWORD, offset=1000, limit=10)
            assert [h["local_id"] for h in page] == list(range(20, 0, -2))


def test_warm_unicode_paging_and_wal_updates(tmp_path: Path) -> None:
    from chatvault_mcp.db.shards import md5_table

    _build_environment(tmp_path)
    shard_path = tmp_path / "message/message_0.db"
    table = md5_table(ALICE)
    with contextlib.closing(sqlite3.connect(shard_path)) as writer, HistoryReader(tmp_path) as reader:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(f'UPDATE "{table}" SET message_content=?', ("ÉCOLE_%",))
        writer.commit()
        with contextlib.closing(sqlite3.connect(reader.fts_db)) as shadow, shadow:
            for i in (0, 1):
                shadow.execute(f"UPDATE message_fts_v4_{i}_content SET c0='ÉCOLE_%' WHERE c4=1")

        assert len(reader.search_messages("école_%")) == ALICE_COUNT
        sql = []
        reader.shards.get_connection().set_trace_callback(sql.append)
        page = reader.search_messages("école_%", offset=2, limit=2)
        assert [h["local_id"] for h in page] == [3, 2]
        assert any(f'FROM "v_{table}"' in stmt and "local_id IN (" in stmt for stmt in sql)
        writer.execute(f'UPDATE "{table}" SET message_content=? WHERE local_id=1', ("corrected",))
        writer.commit()
        assert [h["local_id"] for h in reader.search_messages("corrected")] == [1]
        assert reader.search_messages(KEYWORD, offset=2**63-1) == []


def _republish_with(path: Path, sql: str) -> None:
    """Atomically replace a database with an edited copy of the same size and mtime."""
    staged = path.with_suffix(".staged")
    shutil.copyfile(path, staged)
    with contextlib.closing(sqlite3.connect(staged)) as db, db:
        db.execute(sql)
    st = path.stat()
    os.utime(staged, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(staged, path)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot replace a shard that is open")
def test_index_is_not_verified_against_a_replaced_shard(tmp_path: Path) -> None:
    _build_environment(tmp_path)
    shard = tmp_path / "message" / "message_0.db"
    with HistoryReader(tmp_path) as reader:
        with reader.shards.pinned():
            reader.shards.get_connection()
            _republish_with(
                shard,
                f"UPDATE {md5_table(ALICE)} SET message_content = replace(message_content, '{ALICE_MARK}', 'freshnote')",
            )
            assert HistoryReader.search_messages.__wrapped__(reader, ALICE_MARK, limit=50)
        for _ in range(2):
            assert len(reader.search_messages("freshnote", limit=50)) == ALICE_COUNT


def test_contacts_replaced_during_load_are_not_cached_as_current(tmp_path: Path, monkeypatch) -> None:
    _build_environment(tmp_path)
    with HistoryReader(tmp_path) as reader:
        read = reader.sender._read_contacts

        def replace_after_read():
            monkeypatch.setattr(reader.sender, "_read_contacts", read)
            contacts = read()
            _republish_with(reader.contact_db, f"UPDATE contact SET alias = 'fresh_alias' WHERE username = '{ALICE}'")
            return contacts

        monkeypatch.setattr(reader.sender, "_read_contacts", replace_after_read)
        reader.sender.reload()
        assert reader.sender.snapshot_contacts()[ALICE]["alias"] == "fresh_alias"

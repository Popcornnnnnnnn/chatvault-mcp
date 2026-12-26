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

"""Regression tests for read-path performance optimizations using synthetic fixtures."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Dict, List

import pytest
from mcp.types import TextContent

from chatvault_mcp.config import Config
from chatvault_mcp.db.decompress import WCDB_CT_ZSTD, zstandard
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.reader import HistoryReader, _fast_decompress
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.mcp.server import create_mcp_server


def _create_indexed_msg_table(
    db: sqlite3.Connection, tname: str, *, with_index: bool = True
) -> None:
    db.execute(
        f"""
        CREATE TABLE IF NOT EXISTS "{tname}"(
            local_id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id INTEGER,
            local_type INTEGER,
            sort_seq INTEGER,
            real_sender_id INTEGER,
            create_time INTEGER,
            status INTEGER,
            source TEXT,
            message_content BLOB,
            compress_content TEXT,
            WCDB_CT_message_content INTEGER,
            WCDB_CT_source INTEGER
        );
        """
    )
    if with_index:
        db.execute(f'CREATE INDEX IF NOT EXISTS "{tname}_SORTSEQ" ON "{tname}"(sort_seq);')


def _make_config(root: Path) -> Config:
    return Config(
        db_dir=root,
        wechat_base_dir=root,
        keys_file=root / "keys.json",
        decrypted_dir=root,
        decoded_image_dir=root / "decoded",
        runtime_dir=root / "runtime",
        wxid="wxid_perf_self",
    )


def test_sort_seq_indexed_get_messages_and_timeline_match_unindexed_with_jitter(
    tmp_path: Path,
) -> None:
    """sort_seq-indexed fast path must match full-scan results identically across drift/ties."""
    indexed_root = tmp_path / "indexed"
    plain_root = tmp_path / "plain"
    base_ts = 1_750_000_000

    for root, with_index in ((indexed_root, True), (plain_root, False)):
        msg_dir = root / "message"
        sess_dir = root / "session"
        msg_dir.mkdir(parents=True)
        sess_dir.mkdir(parents=True)

        with contextlib.closing(sqlite3.connect(sess_dir / "session.db")) as sdb, sdb:
            sdb.execute(
                "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
                "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
            )
            for idx in range(40):
                uname = f"wxid_chat_{idx:02d}"
                sdb.execute(
                    "INSERT INTO SessionTable VALUES(?, 1, 0, 'hi', ?, ?);",
                    (uname, base_ts + idx * 1000, uname),
                )
            sdb.commit()

        with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
            db.execute("CREATE TABLE TimeStamp(timestamp INT);")
            db.execute("INSERT INTO TimeStamp VALUES(?);", (base_ts + 50_000,))
            db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
            for idx in range(40):
                uname = f"wxid_chat_{idx:02d}"
                db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 1);", (idx + 1, uname))
                tname = md5_table(uname)
                _create_indexed_msg_table(db, tname, with_index=with_index)
                for m in range(10):
                    ct = base_ts + idx * 1000 + m * 10
                    # Inject +24s positive sort_seq jitter on one row right near the top-5 boundary
                    drift_ms = 24_000 if (idx == 39 and m == 4) else (m % 3)
                    seq = ct * 1000 + drift_ms
                    db.execute(
                        f'INSERT INTO "{tname}" VALUES(NULL, ?, 1, ?, ?, ?, 2, "", ?, "", 0, 0);',
                        (idx * 100 + m + 1, seq, idx + 1, ct, f"chat-{idx}-msg-{m}"),
                    )
            db.commit()

    with HistoryReader(indexed_root) as fast_r, HistoryReader(plain_root) as ref_r:
        # 1. get_messages exact equivalence (latest, desc, asc) with zero TEMP VIEW creation
        for kwargs in (
            {"limit": 5, "latest": True},
            {"limit": 5, "order": "desc"},
            {"limit": 5, "order": "asc"},
            {"limit": 5, "offset": 2, "order": "desc"},
        ):
            got = fast_r.get_messages("wxid_chat_39", **kwargs)
            exp = ref_r.get_messages("wxid_chat_39", **kwargs)
            assert [m["server_id"] for m in got["messages"]] == [m["server_id"] for m in exp["messages"]]
            assert got["total"] == exp["total"]

        # Verify no TEMP VIEWs were materialized by the indexed fast path
        conn = fast_r.shards.get_connection()
        views = conn.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE type='view';"
        ).fetchone()[0]
        assert views == 0

        # 2. Timeline desc & asc exact equivalence + session pruning (far fewer SQL than 25 tables)
        fast_tl = TimelineReader(fast_r)
        ref_tl = TimelineReader(ref_r)
        # Warm bounds once
        fast_r.shards.get_table_time_bounds()

        for order in ("desc", "asc"):
            sql_log: List[str] = []
            conn.set_trace_callback(sql_log.append)
            got_tl = fast_tl.query_timeline(limit=12, order=order)
            conn.set_trace_callback(None)
            exp_tl = ref_tl.query_timeline(limit=12, order=order)

            assert [
                (m["session"], m["local_id"], m["create_time"])
                for m in got_tl["messages"]
            ] == [
                (m["session"], m["local_id"], m["create_time"])
                for m in exp_tl["messages"]
            ]
            assert got_tl["has_more"] == exp_tl["has_more"]
            assert got_tl["next_cursor"] == exp_tl["next_cursor"]
            assert got_tl["total_sessions_scanned"] == exp_tl["total_sessions_scanned"]
            # With 25 distinct-time sessions and limit=12 (10 msgs/session), only ~2-3 sessions
            # need querying instead of all 25!
            assert len(sql_log) <= 8


def test_search_messages_pruning_empty_compress_col_zstd_and_unicode(tmp_path: Path) -> None:
    """search_messages prunes older tables, handles compress_content='' ZSTD blobs, and stays Unicode-exact."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    base_ts = 1_760_000_000
    cctx = zstandard.ZstdCompressor() if zstandard is not None else None

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(?);", (base_ts + 100_000,))
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        for idx in range(20):
            uname = f"wxid_search_{idx:02d}"
            db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 1);", (idx + 1, uname))
            tname = md5_table(uname)
            _create_indexed_msg_table(db, tname, with_index=True)
            for m in range(5):
                ct = base_ts + idx * 1000 + m * 10
                seq = ct * 1000
                text = f"共同词 chat {idx} msg {m}"
                if idx == 19 and m == 4 and cctx is not None:
                    # ZSTD blob with TEXT empty string compress_content="" (WeChat 4.x schema)
                    payload: Any = cctx.compress("ZSTD_ONLY_TOKEN 共同词 İSTANBUL KELVIN".encode("utf-8"))
                    wc_ct = WCDB_CT_ZSTD
                elif idx == 18 and m == 3:
                    payload = "ÉCOLE_ACCENT_TOKEN"
                    wc_ct = 0
                else:
                    payload = text
                    wc_ct = 0
                db.execute(
                    f'INSERT INTO "{tname}" VALUES(NULL, ?, 1, ?, ?, ?, 2, "", ?, "", ?, 0);',
                    (idx * 100 + m + 1, seq, idx + 1, ct, payload, wc_ct),
                )
        db.commit()

    # Create a partial FTS DB missing some rows to verify ShadowSearch viability short-circuit
    fts_path = msg_dir / "message_fts.db"
    with contextlib.closing(sqlite3.connect(fts_path)) as fdb, fdb:
        fdb.executescript(
            """
            CREATE TABLE name2id(username TEXT);
            CREATE TABLE message_fts_v4_0_content(
                id INTEGER PRIMARY KEY, c0 TEXT, c1 INTEGER, c2 INTEGER,
                c3 INTEGER, c4 INTEGER, c5 TEXT, c6 INTEGER
            );
            """
        )
        fdb.execute("INSERT INTO name2id(rowid, username) VALUES (1, 'wxid_search_19');")
        # Only 1 of 5 rows present in FTS -> non-viable mirror
        fdb.execute(
            "INSERT INTO message_fts_v4_0_content VALUES(1, 'partial', 1, 1, 1, 1, '', ?);",
            (base_ts,),
        )
        fdb.commit()

    with HistoryReader(tmp_path) as reader:
        # Warm bounds
        reader.shards.get_table_time_bounds()
        conn = reader.shards.get_connection()

        # 1. Common CJK query with limit=5 must prune older tables (only newest 1-2 tables scanned)
        reader.search_messages("共同词", limit=5)  # triggers O(1) FTS viability check once
        assert reader._shadow._viable is False

        sql_log: List[str] = []
        conn.set_trace_callback(sql_log.append)
        hits = reader.search_messages("共同词", limit=5)
        conn.set_trace_callback(None)
        assert len(hits) == 5
        assert [h["create_time"] for h in hits] == sorted(
            [h["create_time"] for h in hits], reverse=True
        )
        assert len(sql_log) <= 4

        # 2. ZSTD blob with compress_content="" matches ASCII, CJK, and Turkish İ / Kelvin K
        if cctx is not None:
            raw_zstd = cctx.compress("hello-empty-compress-col".encode("utf-8"))
            assert _fast_decompress(raw_zstd, WCDB_CT_ZSTD, "") == "hello-empty-compress-col"
            assert len(reader.search_messages("zstd_only_token", limit=5)) == 1
            assert len(reader.search_messages("i\u0307stanbul", limit=5)) == 1
            assert len(reader.search_messages("kelvin", limit=5)) == 1

        # 3. Non-ASCII cased Unicode query still matches accurately
        assert len(reader.search_messages("école_accent_token", limit=5)) == 1


def test_get_stats_batched_no_temp_views_and_wal_invalidation(tmp_path: Path) -> None:
    """get_stats avoids TEMP VIEWs, caches warm calls (0 SQL), and invalidates on WAL writes."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    shard_path = msg_dir / "message_0.db"

    with contextlib.closing(sqlite3.connect(shard_path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL;")
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1750000000);")
        for i in range(60):
            tname = md5_table(f"wxid_stat_{i:03d}")
            _create_indexed_msg_table(db, tname, with_index=True)
            db.execute(
                f'INSERT INTO "{tname}" VALUES(1, ?, 1, ?, 1, 1750000000, 2, "", "ok", "", 0, 0);',
                (i + 1, 1750000000000 + i),
            )
        db.commit()

    with HistoryReader(tmp_path) as reader:
        conn = reader.shards.get_connection()
        cold_sql: List[str] = []
        conn.set_trace_callback(cold_sql.append)
        stats1 = reader.get_stats()
        conn.set_trace_callback(None)

        assert stats1["messages"] == 60
        assert stats1["chats"] == 60
        # 60 tables batched by 50 -> 2 batched COUNT queries + 1 TimeStamp query = 3 SQL total!
        assert len(cold_sql) <= 5
        views = conn.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE type='view';"
        ).fetchone()[0]
        assert views == 0

        # Warm call hits fingerprint cache with 0 SQL
        warm_sql: List[str] = []
        conn.set_trace_callback(warm_sql.append)
        stats2 = reader.get_stats()
        conn.set_trace_callback(None)
        assert stats2 == stats1
        assert len(warm_sql) == 0

        # WAL write invalidates stats cache immediately
        with contextlib.closing(sqlite3.connect(shard_path)) as writer, writer:
            t0 = md5_table("wxid_stat_000")
            writer.execute(
                f'INSERT INTO "{t0}" VALUES(2, 999, 1, 1750000001000, 1, 1750000001, 2, "", "new", "", 0, 0);'
            )
            writer.commit()

        stats3 = reader.get_stats()
        assert stats3["messages"] == 61


def test_moments_reader_cache_and_cold_user_prefilter(tmp_path: Path) -> None:
    """MomentsReader caches parsed posts by DB fingerprint and prefilters cold user queries."""
    sns_dir = tmp_path / "sns"
    sns_dir.mkdir(parents=True)
    sns_db = sns_dir / "sns.db"

    def _xml(tid: int, user: str, nick: str, desc: str, ct: int) -> str:
        return (
            f"<root><TimelineObject><id>{tid}</id><username>{user}</username>"
            f"<createTime>{ct}</createTime><contentDesc>{desc}</contentDesc>"
            f"</TimelineObject><LocalExtraInfo><nickname>{nick}</nickname></LocalExtraInfo></root>"
        )

    with contextlib.closing(sqlite3.connect(sns_db)) as db, db:
        db.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT);")
        for i in range(1, 21):
            user = f"wxid_mom_{i:02d}"
            db.execute(
                "INSERT INTO SnsTimeLine VALUES(?, ?, ?);",
                (i, user, _xml(i, user, f"Nick{i}", f"Moment post {i}", 1750000000 + i)),
            )
        db.commit()

    mr = MomentsReader(tmp_path)
    # Cold user-filtered query returns exact post without populating full cache
    u_res = mr.posts(limit=10, user="wxid_mom_05")
    assert u_res["total"] == 1
    assert u_res["posts"][0]["user_name"] == "wxid_mom_05"
    assert mr._cached_posts is None

    # Full posts populates cache; second call & search reuse cache (no re-read)
    p1 = mr.posts(limit=5)
    assert p1["total"] == 20
    assert mr._cached_posts is not None

    # Mutate sns.db mtime + add row -> cache invalidates automatically
    with contextlib.closing(sqlite3.connect(sns_db)) as db, db:
        db.execute(
            "INSERT INTO SnsTimeLine VALUES(21, 'wxid_mom_21', ?);",
            (_xml(21, "wxid_mom_21", "Nick21", "Fresh post 21", 1750000021),),
        )
        db.commit()
    st = os.stat(sns_db)
    os.utime(sns_db, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    p2 = mr.posts(limit=5)
    assert p2["total"] == 21
    assert p2["posts"][0]["tid"] == 21


@pytest.mark.asyncio
async def test_mcp_server_emits_compact_json_with_identical_payload(tmp_path: Path) -> None:
    """FastMCP wire TextContent uses compact JSON with zero schema or content drift."""
    sess_dir = tmp_path / "session"
    sess_dir.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(sess_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        for i in range(15):
            sdb.execute(
                "INSERT INTO SessionTable VALUES(?, 1, ?, ?, ?, ?);",
                (f"wxid_compact_{i:02d}", i, f"summary-{i}", 1750000000 + i, f"wxid_compact_{i:02d}"),
            )
        sdb.commit()

    reader = HistoryReader(tmp_path)
    try:
        server = create_mcp_server(config=_make_config(tmp_path), reader=reader, read_only=True)
        res = await server.call_tool("wechat_core_sessions", {"limit": 15})
        blocks = res[0] if isinstance(res, tuple) else res
        assert len(blocks) == 1
        assert isinstance(blocks[0], TextContent)
        raw_text = blocks[0].text
        assert "\n" not in raw_text

        parsed = json.loads(raw_text)
        pretty_bytes = len(json.dumps(parsed, ensure_ascii=False, indent=2).encode("utf-8"))
        compact_bytes = len(raw_text.encode("utf-8"))
        assert compact_bytes < pretty_bytes * 0.85

        sync_res = server.call_tool_sync("wechat_core_sessions", {"limit": 15})
        assert parsed["sessions"] == sync_res["sessions"]
        assert parsed["total"] == sync_res["total"]
        assert parsed["has_more"] == sync_res["has_more"]
    finally:
        reader.close()

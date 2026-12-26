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

"""Regression tests for read-path performance optimizations and cache freshness invariants."""
from __future__ import annotations

import contextlib
import multiprocessing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any, List

import pytest

from chatvault_mcp.config import Config
from chatvault_mcp.db.decompress import WCDB_CT_ZSTD, zstandard
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.reader import HistoryReader, _fast_decompress
from chatvault_mcp.db.shards import ShardManager, SnapshotUnstable, md5_table
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import scoped_history_stats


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


def _make_config(root: Path, **overrides: Any) -> Config:
    params: dict[str, Any] = {
        "db_dir": root,
        "wechat_base_dir": root,
        "keys_file": root / "keys.json",
        "decrypted_dir": root,
        "decoded_image_dir": root / "decoded",
        "runtime_dir": root / "runtime",
        "wxid": "wxid_perf_self",
    }
    params.update(overrides)
    return Config(**params)


def _concurrent_reader_worker(db_root_str: str, ready_q: Any, go_ev: Any, out_q: Any) -> None:
    """Child process verifying cross-process cache invalidation on live DB updates."""
    db_root = Path(db_root_str)
    with HistoryReader(db_root) as reader:
        mr = MomentsReader(db_root)
        st1 = reader.get_stats()
        m1 = mr.posts(limit=10)
        ready_q.put((st1["messages"], m1["total"]))
        go_ev.wait(timeout=15.0)
        st2 = reader.get_stats()
        m2 = mr.posts(limit=10)
        out_q.put((st2["messages"], m2["total"], m2["posts"][0]["text"] if m2["posts"] else ""))


def test_sort_seq_full_table_proof_rejects_mid_table_misalignment(tmp_path: Path) -> None:
    """R1: mid-table misaligned row must fail full-table proof and fall back without losing messages."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    base_ts = 1_750_000_000
    uname = "wxid_mid_anomaly"
    tname = md5_table(uname)

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(?);", (base_ts + 50_000,))
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, ?, 1);", (uname,))
        _create_indexed_msg_table(db, tname, with_index=True)
        for i in range(20):
            ct = base_ts + i * 100
            seq = ct * 1000
            # Middle row (i=10) has future create_time with an older sort_seq while first/last look aligned!
            if i == 10:
                ct = base_ts + 999_999
                seq = (base_ts + 1000) * 1000
            db.execute(
                f'INSERT INTO "{tname}" VALUES(NULL, ?, 1, ?, 1, ?, 2, "", ?, "", 0, 0);',
                (i + 1, seq, ct, f"msg-{i}-needle"),
            )
        db.commit()

    with HistoryReader(tmp_path) as reader:
        conn = reader.shards.get_connection()
        bounds = reader.shards.get_shard_sort_seq_bounds(conn, "main", "main", tname)
        assert bounds is None  # Full-table proof rejected the mid-table anomaly

        latest = reader.get_messages(uname, limit=3, latest=True)
        assert latest["messages"][-1]["server_id"] == 11
        assert latest["messages"][-1]["create_time"] == base_ts + 999_999

        hits = reader.search_messages("needle", limit=3)
        assert hits[0]["server_id"] == 11

        tl = TimelineReader(reader).query_timeline(limit=3, order="desc")
        assert tl["messages"][0]["server_id"] == 11


def test_sort_seq_indexed_get_messages_and_timeline_match_unindexed_with_jitter(
    tmp_path: Path,
) -> None:
    """Verified ms-aligned sort_seq tables match full-scan results identically and prune older sessions."""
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
                    drift_ms = 24_000 if (idx == 39 and m == 4) else (m % 3)
                    seq = ct * 1000 + drift_ms
                    db.execute(
                        f'INSERT INTO "{tname}" VALUES(NULL, ?, 1, ?, ?, ?, 2, "", ?, "", 0, 0);',
                        (idx * 100 + m + 1, seq, idx + 1, ct, f"chat-{idx}-msg-{m}"),
                    )
            db.commit()

    with HistoryReader(indexed_root) as fast_r, HistoryReader(plain_root) as ref_r:
        for kwargs in (
            {"limit": 5, "latest": True},
            {"limit": 5, "order": "desc"},
            {"limit": 5, "offset": 2, "order": "desc"},
        ):
            got = fast_r.get_messages("wxid_chat_39", **kwargs)
            exp = ref_r.get_messages("wxid_chat_39", **kwargs)
            assert [m["server_id"] for m in got["messages"]] == [m["server_id"] for m in exp["messages"]]
            assert got["total"] == exp["total"]

        # DESC fast path must not materialize TEMP VIEWs
        conn = fast_r.shards.get_connection()
        views = conn.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE type='view';"
        ).fetchone()[0]
        assert views == 0

        # ASC uses the standard path and must match reference identically
        got_asc = fast_r.get_messages("wxid_chat_39", limit=5, order="asc")
        exp_asc = ref_r.get_messages("wxid_chat_39", limit=5, order="asc")
        assert [m["server_id"] for m in got_asc["messages"]] == [m["server_id"] for m in exp_asc["messages"]]
        assert got_asc["total"] == exp_asc["total"]

        fast_tl = TimelineReader(fast_r)
        ref_tl = TimelineReader(ref_r)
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
            select_sql = [q for q in sql_log if q.lstrip().upper().startswith("SELECT") and "sqlite_master" not in q]
            assert len(select_sql) <= 5


def test_search_cross_session_identical_keys_multiframe_zstd_and_unicode(tmp_path: Path) -> None:
    """R2/R3/R4: preserve cross-session ties, multi-frame ZSTD with compress_content='', and Unicode."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    base_ts = 1_760_000_000
    cctx = zstandard.ZstdCompressor() if zstandard is not None else None

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(?);", (base_ts + 100_000,))
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);")
        for idx in range(2):
            uname = f"wxid_tie_{idx}"
            db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, 1);", (idx + 1, uname))
            tname = md5_table(uname)
            _create_indexed_msg_table(db, tname, with_index=True)
            # Identical (local_id=1, server_id=777, create_time=base_ts, sort_seq=base_ts*1000) in BOTH sessions!
            if idx == 0 and cctx is not None:
                # 3-frame ZSTD payload with compress_content="" and keyword only in frame 2 + invalid UTF-8
                payload: Any = (
                    cctx.compress(b"frame1-head ")
                    + cctx.compress(b"frame2-shared-key " + "İSTANBUL ".encode("utf-8") + b"\xff")
                    + cctx.compress(b" frame3-tail")
                )
                wc_ct = WCDB_CT_ZSTD
            else:
                payload = "frame2-shared-key KELVIN ß ＡＢＣ 100%_ok back\\slash 🔥"
                wc_ct = 0
            db.execute(
                f'INSERT INTO "{tname}" VALUES(1, 777, 1, ?, ?, ?, 2, "", ?, "", ?, 0);',
                (base_ts * 1000, idx + 1, base_ts, payload, wc_ct),
            )
        db.commit()

    with HistoryReader(tmp_path) as reader:
        hits = reader.search_messages("frame2-shared-key", limit=10)
        assert len(hits) == 2
        assert {h["table"] for h in hits} == {md5_table("wxid_tie_0"), md5_table("wxid_tie_1")}

        if cctx is not None:
            multi = cctx.compress(b"partA-") + cctx.compress(b"partB-") + cctx.compress(b"partC")
            assert _fast_decompress(multi, WCDB_CT_ZSTD, "") == "partA-partB-partC"
            # R4: combining dot U+0307 from İ.lower(), invalid UTF-8 U+FFFD, frame3 keyword
            assert len(reader.search_messages("frame3-tail", limit=5)) == 1
            assert len(reader.search_messages("\u0307", limit=5)) == 1
            assert len(reader.search_messages("\ufffd", limit=5)) == 1
            assert len(reader.search_messages("kelvin", limit=5)) == 1
            assert len(reader.search_messages("ａｂｃ", limit=5)) == 1
            assert len(reader.search_messages("100%_ok", limit=5)) == 1
            assert len(reader.search_messages("back\\slash", limit=5)) == 1
            assert len(reader.search_messages("🔥", limit=5)) == 1


def test_stats_error_not_cached_and_replace_invalidation_modes(tmp_path: Path) -> None:
    """R5/R7: never cache errored stats; invalidate on same-mtime/same-size os.replace and across 2 processes."""
    msg_dir = tmp_path / "message"
    sns_dir = tmp_path / "sns"
    msg_dir.mkdir(parents=True)
    sns_dir.mkdir(parents=True)
    shard_path = msg_dir / "message_0.db"
    sns_db = sns_dir / "sns.db"

    def _sns_xml(tid: int, text: str) -> str:
        return (
            f"<root><TimelineObject><id>{tid}</id><username>wxid_m1</username>"
            f"<createTime>{1750000000 + tid}</createTime><contentDesc>{text}</contentDesc>"
            f"</TimelineObject><LocalExtraInfo><nickname>Alice &amp; Bob</nickname>"
            f"</LocalExtraInfo></root>"
        )

    t0 = md5_table("wxid_stat_000")
    with contextlib.closing(sqlite3.connect(shard_path)) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1750000000);")
        for i in range(60):
            tn = md5_table(f"wxid_stat_{i:03d}")
            _create_indexed_msg_table(db, tn, with_index=True)
            db.execute(
                f'INSERT INTO "{tn}" VALUES(1, ?, 1, ?, 1, 1750000000, 2, "", "aaaa", "", 0, 0);',
                (i + 1, 1750000000000 + i),
            )
        db.commit()

    with contextlib.closing(sqlite3.connect(sns_db)) as ndb, ndb:
        ndb.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT);")
        ndb.execute("INSERT INTO SnsTimeLine VALUES(1, 'wxid_m1', ?);", (_sns_xml(1, "v1_text"),))
        ndb.commit()

    with HistoryReader(tmp_path) as reader:
        mr = MomentsReader(tmp_path)

        # 1. Batched stats creates 0 TEMP VIEWs and warms cache
        conn = reader.shards.get_connection()
        cold_sql: List[str] = []
        conn.set_trace_callback(cold_sql.append)
        st1 = reader.get_stats()
        conn.set_trace_callback(None)
        assert st1["messages"] == 60
        assert len(cold_sql) <= 15
        assert conn.execute("SELECT COUNT(*) FROM sqlite_temp_master WHERE type='view';").fetchone()[0] == 0

        # 2. Same-second, same-size atomic os.replace with forced identical mtime -> MUST invalidate via inode!
        orig_st = os.stat(shard_path)
        staged = msg_dir / "message_0.db.staged"
        staged.write_bytes(shard_path.read_bytes())
        with contextlib.closing(sqlite3.connect(staged)) as wdb, wdb:
            wdb.execute(f'UPDATE "{t0}" SET create_time=1750000099, sort_seq=1750000099000 WHERE local_id=1;')
            wdb.commit()
        os.utime(staged, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        os.replace(staged, shard_path)
        assert reader.get_stats()["to"] == 1750000099

        orig_sns_st = os.stat(sns_db)
        assert mr.posts(limit=5)["posts"][0]["text"] == "v1_text"
        staged_sns = sns_dir / "sns.db.staged"
        staged_sns.write_bytes(sns_db.read_bytes())
        with contextlib.closing(sqlite3.connect(staged_sns)) as wndb, wndb:
            wndb.execute("UPDATE SnsTimeLine SET content=? WHERE tid=1;", (_sns_xml(1, "v2_text"),))
            wndb.commit()
        os.utime(staged_sns, ns=(orig_sns_st.st_atime_ns, orig_sns_st.st_mtime_ns))
        os.replace(staged_sns, sns_db)
        assert mr.posts(limit=5)["posts"][0]["text"] == "v2_text"

        # 3. Whole-DB replacement (os.replace) with different table count invalidates cleanly
        replacement = msg_dir / "message_0.db.new"
        with contextlib.closing(sqlite3.connect(replacement)) as rdb, rdb:
            rdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
            rdb.execute("INSERT INTO TimeStamp VALUES(1750000200);")
            _create_indexed_msg_table(rdb, t0, with_index=True)
            rdb.execute(f'INSERT INTO "{t0}" VALUES(1, 1, 1, 1750000200000, 1, 1750000200, 2, "", "rep", "", 0, 0);')
            rdb.commit()
        os.replace(replacement, shard_path)
        st_rep = reader.get_stats()
        assert st_rep["messages"] == 1
        assert st_rep["to"] == 1750000200

        # 4. R7: errored stats query must NOT poison cache
        bad_dir = tmp_path / "bad_stats"
        (bad_dir / "message").mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(bad_dir / "message" / "message_0.db")) as bdb, bdb:
            bdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
            bdb.execute("INSERT INTO TimeStamp VALUES(1750000000);")
            bdb.execute(f'CREATE TABLE "{t0}"(local_id INTEGER PRIMARY KEY);')
            bdb.commit()
        with HistoryReader(bad_dir) as bad_reader:
            bad_reader.get_stats()
            assert bad_reader._stats_cache is None

    # 5. Two concurrent processes reading while a writer atomically replaces both message shard and sns.db
    ctx = multiprocessing.get_context("spawn")
    ready_q = ctx.Queue()
    out_q = ctx.Queue()
    go_ev = ctx.Event()
    proc = ctx.Process(
        target=_concurrent_reader_worker,
        args=(str(tmp_path), ready_q, go_ev, out_q),
    )
    proc.start()
    try:
        before_msgs, before_posts = ready_q.get(timeout=15.0)
        assert before_msgs == 1
        assert before_posts == 1
        staged_p2 = msg_dir / "message_0.db.p2"
        staged_p2.write_bytes(shard_path.read_bytes())
        with contextlib.closing(sqlite3.connect(staged_p2)) as wdb, wdb:
            wdb.execute(f'INSERT INTO "{t0}" VALUES(2, 2, 1, 1750000300000, 1, 1750000300, 2, "", "p2", "", 0, 0);')
            wdb.commit()
        os.replace(staged_p2, shard_path)

        staged_s2 = sns_dir / "sns.db.p2"
        staged_s2.write_bytes(sns_db.read_bytes())
        with contextlib.closing(sqlite3.connect(staged_s2)) as wndb, wndb:
            wndb.execute("INSERT INTO SnsTimeLine VALUES(2, 'wxid_m1', ?);", (_sns_xml(2, "p2_post"),))
            wndb.commit()
        os.replace(staged_s2, sns_db)

        go_ev.set()
        after_msgs, after_posts, latest_text = out_q.get(timeout=15.0)
        assert after_msgs == 2
        assert after_posts == 2
        assert latest_text == "p2_post"
    finally:
        proc.join(timeout=10.0)
        if proc.is_alive():
            proc.terminate()


def test_moments_cache_deepcopy_xml_entities_and_privacy_toggle(tmp_path: Path) -> None:
    """R6: Moments cache covers comments/likes/share, isolates mutations, honors XML entities & privacy."""
    sns_dir = tmp_path / "sns"
    sns_dir.mkdir(parents=True)
    sns_db = sns_dir / "sns.db"

    xml = (
        "<root><TimelineObject><id>1</id><username>wxid_alice</username>"
        "<createTime>1750000100</createTime><contentDesc>Hello</contentDesc>"
        "<ContentObject><type>3</type><title>LinkTitle</title><description>LinkDesc</description>"
        "<contentUrl>https://example.com/a</contentUrl></ContentObject></TimelineObject>"
        "<LocalExtraInfo><nickname>Alice &amp; Bob</nickname>"
        "<comment_user_list><user_comment><comment_id>10</comment_id>"
        "<username>wxid_bob</username><nickname>Bob</nickname><content>Nice</content>"
        "<create_time>1750000105</create_time><b_deleted>0</b_deleted></user_comment></comment_user_list>"
        "<like_user_list><user_comment><username>wxid_carol</username><nickname>Carol</nickname>"
        "<create_time>1750000106</create_time><b_deleted>0</b_deleted></user_comment></like_user_list>"
        "</LocalExtraInfo></root>"
    )
    with contextlib.closing(sqlite3.connect(sns_db)) as db, db:
        db.execute("CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT);")
        db.execute("INSERT INTO SnsTimeLine VALUES(1, 'wxid_alice', ?);", (xml,))
        db.commit()

    mr = MomentsReader(tmp_path)
    # Cold query with XML-entity-decoded nickname must match (no broken raw XML prefilter)
    res1 = mr.posts(limit=10, user="Alice & Bob")
    assert res1["total"] == 1
    post = res1["posts"][0]
    assert post["comment_count"] == 1
    assert post["like_count"] == 1
    assert post["title"] == "LinkTitle"

    # Mutating returned nested structures MUST NOT corrupt cache!
    post["comments"].append({"text": "CORRUPTED"})
    post["likes"][0]["nickname"] = "CORRUPTED"
    post["comments"][0]["text"] = "CORRUPTED"

    res2 = mr.posts(limit=10, user="Alice & Bob")
    assert len(res2["posts"][0]["comments"]) == 1
    assert res2["posts"][0]["comments"][0]["text"] == "Nice"
    assert res2["posts"][0]["likes"][0]["nickname"] == "Carol"

    # Privacy list change on the SAME MCP server must immediately hide newly excluded author/comments
    cfg = _make_config(tmp_path, excluded_contacts=[])
    with HistoryReader(tmp_path) as reader:
        srv = create_mcp_server(config=cfg, reader=reader, read_only=True)
        visible_before = srv.call_tool_sync("wechat_core_moments", {"limit": 10})
        assert len(visible_before["posts"]) == 1
        assert len(visible_before["posts"][0]["comments"]) == 1

        cfg.excluded_contacts = ["wxid_bob"]
        after_hide_commenter = srv.call_tool_sync("wechat_core_moments", {"limit": 10})
        assert len(after_hide_commenter["posts"]) == 1
        assert len(after_hide_commenter["posts"][0]["comments"]) == 0

        cfg.excluded_contacts = ["wxid_alice"]
        after_hide_author = srv.call_tool_sync("wechat_core_moments", {"limit": 10})
        assert len(after_hide_author["posts"]) == 0


def test_replace_nested_pin_fts_and_early_close(tmp_path: Path) -> None:
    """Nested pinned() under os.replace raises SnapshotUnstable, never mixes versions or leaks hidden rows."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    p0 = msg_dir / "message_0.db"
    t = md5_table("a@chatroom")

    def _build_shard(path: Path, *, post: bool) -> None:
        if path.exists():
            path.unlink()
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            db.executescript(
                "CREATE TABLE TimeStamp(timestamp INT); INSERT INTO TimeStamp VALUES(1750000100);"
                "CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);"
                "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'a@chatroom', 1);"
            )
            _create_indexed_msg_table(db, t)
            if not post:
                db.execute(f'INSERT INTO "{t}" VALUES(1,1,1,1750000000000,1,1750000000,2,"","X","",0,0);')
            else:
                db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(2, 'b', 1);")
                db.execute(f'INSERT INTO "{t}" VALUES(1,1,1,1750000000000,2,1750000000,2,"","Y","",0,0);')
            db.commit()

    _build_shard(p0, post=False)
    staged = msg_dir / "message_0.db.v2"
    _build_shard(staged, post=True)

    with HistoryReader(tmp_path) as r:
        srv = create_mcp_server(config=_make_config(tmp_path, excluded_contacts=["b"]), reader=r, read_only=True)
        assert len(srv.call_tool_sync("wechat_core_search_all", {"query": "X"})["results"]) == 1

        # Nested pinned() detects os.replace via pin_is_stale() -> SnapshotUnstable, no cache poisoning
        with r.shards.pinned():
            r.shards.get_connection()
            os.replace(staged, p0)
            with pytest.raises(SnapshotUnstable):
                r.search_messages("X")
            with pytest.raises(SnapshotUnstable):
                r.get_stats()

        # After unpin, reader reopens V2 cleanly with 0 leaks and 0 stale results
        assert srv.call_tool_sync("wechat_core_search_all", {"query": "X"})["results"] == []
        assert srv.call_tool_sync("wechat_core_search_all", {"query": "Y"})["results"] == []
        assert not r.shards.get_connection().in_transaction

        # Early close() inside pinned() must not raise on exit
        with r.shards.pinned():
            r.shards.get_connection()
            r.shards.close()


def test_exhaustive_sql_boundary_replace_linearizability(tmp_path: Path) -> None:
    """Inject os.replace before every traced SQL statement; results must be PRE or POST with 0 leaks & 0 stale reads."""
    import json as _json

    grp, hidden = "grp_lin@chatroom", "wxid_hid_lin"
    t_grp = md5_table(grp)

    def _norm(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: _norm(v) for k, v in obj.items() if k not in ("freshness", "snapshot_at", "nonce")}
        if isinstance(obj, list):
            return [_norm(v) for v in obj]
        return obj

    def _mk(root: Path, *, post: bool) -> None:
        (root / "message").mkdir(parents=True, exist_ok=True)
        (root / "contact").mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as cdb, cdb:
            cdb.execute("CREATE TABLE IF NOT EXISTS contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT, tags TEXT);")
            cdb.execute("DELETE FROM contact;")
            cdb.execute("INSERT INTO contact VALUES(1,'wxid_v','v','V','V','');")
            cdb.execute("INSERT INTO contact VALUES(2,?,'h','H','H','');", (hidden,))
            cdb.commit()
        p0 = root / "message/message_0.db"
        if p0.exists():
            p0.unlink()
        with contextlib.closing(sqlite3.connect(p0)) as db, db:
            db.executescript(
                "CREATE TABLE TimeStamp(timestamp INT); INSERT INTO TimeStamp VALUES(1750000200);"
                "CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT);"
                "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_v', 0);"
            )
            if post:
                db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(2, ?, 0);", (hidden,))
            _create_indexed_msg_table(db, t_grp)
            if not post:
                db.execute(f'INSERT INTO "{t_grp}" VALUES(1,101,1,1750000010000,1,1750000010,2,"","needle old1","",0,0);')
                db.execute(f'INSERT INTO "{t_grp}" VALUES(2,102,1,1750000020000,1,1750000020,2,"","needle old2","",0,0);')
            else:
                db.execute(f'INSERT INTO "{t_grp}" VALUES(1,101,1,1750000010000,2,1750000010,2,"","needle SECRET_LIN","",0,0);')
                db.execute(f'INSERT INTO "{t_grp}" VALUES(3,103,1,1750000030000,1,1750000030,2,"","needle new3","",0,0);')
            db.commit()

    def _run(op: str, r: HistoryReader, root: Path) -> Any:
        cfg = _make_config(root, excluded_contacts=[hidden])
        if op == "scoped_stats":
            pol = PrivacyPolicy(excluded_contacts=[hidden])
            return _norm(scoped_history_stats(pol, r))
        if op == "timeline":
            return _norm(TimelineReader(r, PrivacyPolicy(excluded_contacts=[hidden])).query_timeline(limit=5))
        srv = create_mcp_server(config=cfg, reader=r, read_only=True)
        if op == "mcp_search":
            return _norm(srv.call_tool_sync("wechat_core_search_all", {"query": "needle"}))
        return _norm(srv.call_tool_sync("wechat_core_messages", {"session": grp, "limit": 5, "latest": True}))

    for op in ("mcp_search", "mcp_messages", "timeline", "scoped_stats"):
        pre_dir, post_dir = tmp_path / f"pre_{op}", tmp_path / f"post_{op}"
        _mk(pre_dir, post=False)
        _mk(post_dir, post=True)
        with HistoryReader(pre_dir) as r_pre:
            _run(op, r_pre, pre_dir)
            traced: List[str] = []
            r_pre.shards.get_connection().set_trace_callback(traced.append)
            pre_val = _run(op, r_pre, pre_dir)
            r_pre.shards.get_connection().set_trace_callback(None)
        with HistoryReader(post_dir) as r_post:
            post_val = _run(op, r_post, post_dir)
        assert pre_val != post_val

        for k in range(len(traced)):
            case_dir, staged_dir = tmp_path / f"c_{op}_{k}", tmp_path / f"s_{op}_{k}"
            _mk(case_dir, post=False)
            _mk(staged_dir, post=True)
            with HistoryReader(case_dir) as r:
                _run(op, r, case_dir)
                conn = r.shards.get_connection()
                seen, fired = [0], [False]

                def _cb(_sql: str, _k: int = k, _c: sqlite3.Connection = conn, _cd: Path = case_dir, _sd: Path = staged_dir) -> None:
                    if not fired[0] and seen[0] == _k:
                        fired[0] = True
                        with contextlib.suppress(sqlite3.ProgrammingError):
                            _c.set_trace_callback(None)
                        os.replace(_sd / "message/message_0.db", _cd / "message/message_0.db")
                    seen[0] += 1

                conn.set_trace_callback(_cb)
                got = _run(op, r, case_dir)
                with contextlib.suppress(sqlite3.ProgrammingError):
                    conn.set_trace_callback(None)
                assert "SECRET_LIN" not in _json.dumps(got, ensure_ascii=False)
                assert got in (pre_val, post_val)
                if fired[0]:
                    assert _run(op, r, case_dir) == post_val


def test_replace_overflow_shard_new_table_and_contact_privacy(tmp_path: Path) -> None:
    """Replacing overflow shard via os.replace discovers new tables; replacing contact.db refreshes privacy."""
    msg_dir = tmp_path / "message"
    contact_dir = tmp_path / "contact"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    t_a, t_b = md5_table("ovf_a"), md5_table("ovf_b")
    for idx in range(11):
        with contextlib.closing(sqlite3.connect(msg_dir / f"message_{idx}.db")) as db, db:
            db.execute("CREATE TABLE TimeStamp(timestamp INT);")
            db.execute("INSERT INTO TimeStamp VALUES(1750000000);")
            db.commit()

    p11 = msg_dir / "message_11.db"
    with contextlib.closing(sqlite3.connect(p11)) as db, db:
        _create_indexed_msg_table(db, t_a)
        db.execute(f'INSERT INTO "{t_a}" VALUES(1,1,1,1750000001000,1,1750000001,2,"","hello","",0,0);')
        db.commit()

    contact_p = contact_dir / "contact.db"
    with contextlib.closing(sqlite3.connect(contact_p)) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(username,nick_name,remark,alias,tags);")
        cdb.execute("INSERT INTO contact VALUES('ovf_a','','','ok','');")
        cdb.commit()

    with HistoryReader(tmp_path) as r:
        assert r.get_stats()["messages"] == 1
        assert len(r.search_messages("hello")) == 1

        staged11 = msg_dir / "message_11.db.v2"
        staged11.write_bytes(p11.read_bytes())
        with contextlib.closing(sqlite3.connect(staged11)) as db, db:
            db.execute(f'CREATE TABLE "{t_b}" AS SELECT * FROM "{t_a}";')
            db.execute(f'CREATE INDEX "{t_b}_SORTSEQ" ON "{t_b}"(sort_seq);')
            db.commit()
        os.replace(staged11, p11)

        assert r.get_stats()["messages"] == 2
        assert len(r.search_messages("hello")) == 2
        assert r.get_messages("ovf_b")["count"] == 1

        cfg = _make_config(tmp_path, excluded_contacts=["bb"])
        server = create_mcp_server(config=cfg, reader=r, read_only=True)
        assert server.call_tool_sync("wechat_core_search_all", {"query": "hello"})["matches"] == 2

        staged_c = contact_dir / "contact.db.v2"
        staged_c.write_bytes(contact_p.read_bytes())
        with contextlib.closing(sqlite3.connect(staged_c)) as cdb, cdb:
            cdb.execute("UPDATE contact SET alias='bb';")
            cdb.commit()
        os.replace(staged_c, contact_p)

        assert server.call_tool_sync("wechat_core_search_all", {"query": "hello"})["matches"] == 1


def test_overflow_fast_path_errors_fall_back_instead_of_zero(tmp_path: Path) -> None:
    """Fast-path SQL error on ANY shard (including overflow) must fall back to standard path, never return 0."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    uname = "ovf_err_chat"
    tname = md5_table(uname)
    base_ts = 1_750_000_000

    # 12 shards (10 attached + 2 overflow), 1 message each
    for idx in range(12):
        with contextlib.closing(sqlite3.connect(msg_dir / f"message_{idx}.db")) as db, db:
            db.execute("CREATE TABLE TimeStamp(timestamp INT);")
            db.execute("INSERT INTO TimeStamp VALUES(?);", (base_ts + idx,))
            _create_indexed_msg_table(db, tname, with_index=True)
            ts = base_ts + idx * 10
            db.execute(
                f'INSERT INTO "{tname}" VALUES(?, ?, 1, ?, 1, ?, 2, "", ?, "", 0, 0);',
                (idx + 1, 100 + idx, ts * 1000, ts, f"ovf_needle_{idx}"),
            )
            db.commit()

    with HistoryReader(tmp_path) as r:
        # Warm bounds so fast paths engage on all 12 shards
        r.shards.get_table_time_bounds()
        p11 = msg_dir / "message_11.db"
        _, oconn11 = r.shards._overflow_conns[p11]

        # 1. Overflow shard COUNT(*) fails in get_messages fast path -> must fall back and return 11, NOT 0!
        def _deny_count(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
            if action == sqlite3.SQLITE_FUNCTION and str(arg2).upper() == "COUNT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        oconn11.set_authorizer(_deny_count)
        try:
            res = r.get_messages(uname, limit=20, latest=True)
            assert res["count"] == 11
            assert res["total"] == 11
        finally:
            oconn11.set_authorizer(None)

        # 2. Overflow shard interrupted once during search_messages fast path -> must fall back and return all 12 hits!
        tripped = [False]

        def _interrupt_once() -> int:
            if not tripped[0]:
                tripped[0] = True
                return 1
            return 0

        oconn11.set_progress_handler(_interrupt_once, 1)
        try:
            hits = r.search_messages("ovf_needle_", limit=20)
            assert len(hits) == 12
        finally:
            oconn11.set_progress_handler(None, 0)

        # 3. Overflow shard permanently raises OperationalError on search -> falls back and keeps the other 11 hits!
        oconn11.set_progress_handler(lambda: 1, 1)
        try:
            hits_partial = r.search_messages("ovf_needle_", limit=20)
            assert len(hits_partial) == 11
        finally:
            oconn11.set_progress_handler(None, 0)

        # 4. Overflow shard raises DatabaseError -> falls back and propagates identically to baseline!
        def _deny_table(action: int, arg1: Any, arg2: Any, db_name: Any, trigger: Any) -> int:
            if action == sqlite3.SQLITE_READ and arg1 == tname:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        oconn11.set_authorizer(_deny_table)
        try:
            with pytest.raises(sqlite3.DatabaseError):
                r.search_messages("ovf_needle_", limit=20)
        finally:
            oconn11.set_authorizer(None)


def test_r17_without_rowid_and_custom_rowid_column(tmp_path: Path) -> None:
    """R17: WITHOUT ROWID and custom _rowid_ column tables match standard search results."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    t1, t2 = md5_table("wo_rowid"), md5_table("custom_rowid")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute(
            f'CREATE TABLE "{t1}"(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, '
            'real_sender_id INT, create_time INT, status INT, source TEXT, message_content BLOB, '
            'compress_content TEXT, WCDB_CT_message_content INT, WCDB_CT_source INT) WITHOUT ROWID;'
        )
        db.execute(f'CREATE INDEX "{t1}_SORTSEQ" ON "{t1}"(sort_seq);')
        db.execute(f'INSERT INTO "{t1}" VALUES(1,10,1,1750000001000,1,1750000001,2,"","match_wo","",0,0);')
        db.execute(f'INSERT INTO "{t1}" VALUES(2,11,1,1750000002000,1,1750000002,2,"","match_wo","",0,0);')

        db.execute(
            f'CREATE TABLE "{t2}"(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, '
            'real_sender_id INT, create_time INT, status INT, source TEXT, message_content BLOB, '
            'compress_content TEXT, WCDB_CT_message_content INT, WCDB_CT_source INT, _rowid_ INTEGER DEFAULT 1);'
        )
        db.execute(f'CREATE INDEX "{t2}_SORTSEQ" ON "{t2}"(sort_seq);')
        db.execute(f'INSERT INTO "{t2}" VALUES(10,100,1,1750000001000,1,1750000001,2,"","match_cr","",0,0,1);')
        db.execute(f'INSERT INTO "{t2}" VALUES(20,200,1,1750000002000,1,1750000002,2,"","match_cr","",0,0,1);')
        db.commit()
    with HistoryReader(tmp_path) as r:
        assert len(r.search_messages("match_wo")) == 2
        assert [h["local_id"] for h in r.search_messages("match_cr")] == [20, 10]


def test_r18_large_until_and_since_time_no_overflow(tmp_path: Path) -> None:
    """R18: 64-bit max timestamps omit overflowing sort_seq ms bounds instead of raising OverflowError."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    t = md5_table("big_ts")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        _create_indexed_msg_table(db, t)
        for i in range(5):
            ts = 1750000000 + i
            db.execute(f'INSERT INTO "{t}" VALUES(?,?,1,?,1,?,2,"","X","",0,0);', (i + 1, i + 1, ts * 1000, ts))
        db.commit()
    upper = (1 << 63) - 1
    with HistoryReader(tmp_path) as r:
        assert r.get_messages("big_ts", order="desc", until_time=upper)["count"] == 5
        assert len(r.search_messages("X", until_time=upper)) == 5
        assert TimelineReader(r).query_timeline(until=upper)["count"] == 5
        assert r.get_messages("big_ts", order="desc", since_time=upper)["count"] == 0


def test_r8_mid_query_atomic_replace_never_poisons_bounds_or_stats(tmp_path: Path) -> None:
    """R8: replacing a shard mid-query or inside pinned() must never bind old data to new file."""
    msg_dir = tmp_path / "message"
    msg_dir.mkdir(parents=True)
    p = msg_dir / "message_0.db"
    q = tmp_path / "next.db"
    t = md5_table("a")

    def _build(path: Path, ts: int) -> None:
        if path.exists():
            path.unlink()
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            _create_indexed_msg_table(db, t)
            db.execute(
                f'INSERT INTO "{t}"(local_id,create_time,sort_seq,message_content,local_type) '
                "VALUES(1,?,?,'x',1);",
                (ts, ts * 1000),
            )
            db.commit()

    # 1. Mid-query replace during DESC get_messages + invalidate_caches
    _build(p, 1750000001)
    _build(q, 1750000007)
    with HistoryReader(tmp_path) as r:
        orig = r.shards.all_shards_current

        def _swap() -> bool:
            r.shards.all_shards_current = orig
            os.replace(q, p)
            return orig()

        r.shards.all_shards_current = _swap  # type: ignore[method-assign]
        r.get_messages("a", latest=True)
        r.invalidate_caches()
        res = r.get_messages("a", since_time=1750000005, latest=True)
        assert (res["count"], res["total"]) == (1, 1)

    # 2. Mid-query replace inside pinned() fails closed and never poisons stats cache
    _build(p, 1750000001)
    _build(q, 1750000007)
    with HistoryReader(tmp_path) as r:
        with r.shards.pinned():
            r.shards.get_connection()
            os.replace(q, p)
            with pytest.raises(sqlite3.OperationalError):
                r.get_stats()
        st_after = r.get_stats()
        assert st_after["to"] == 1750000007

        # Bounds mapping exposed by get_table_time_bounds() must be read-only
        bounds = r.shards.get_table_time_bounds()
        with pytest.raises(TypeError):
            bounds[t] = (0, 0)  # type: ignore[index]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fcntl lock behavior")
def test_r9_fingerprint_preserves_same_process_sqlite_locks(tmp_path: Path) -> None:
    """R9: ShardManager._shard_fingerprints must not open/close SQLite files or drop POSIX locks."""
    p = tmp_path / "lock_test.db"
    t = md5_table("a")
    with contextlib.closing(sqlite3.connect(p)) as db, db:
        _create_indexed_msg_table(db, t)
        db.execute(
            f'INSERT INTO "{t}"(local_id,create_time,sort_seq,message_content,local_type) '
            "VALUES(1,1750000001,1750000001000,'x',1);"
        )
        db.commit()

    def _probe_exclusive() -> int:
        return subprocess.run(
            [
                sys.executable,
                "-c",
                'import sqlite3,sys;sqlite3.connect(sys.argv[1],timeout=0).execute("BEGIN EXCLUSIVE")',
                str(p),
            ],
            stderr=subprocess.DEVNULL,
        ).returncode

    with contextlib.closing(sqlite3.connect(p)) as db:
        db.execute("BEGIN")
        db.execute(f'SELECT * FROM "{t}"').fetchall()
        assert _probe_exclusive() != 0
        ShardManager._shard_fingerprints([p])
        assert _probe_exclusive() != 0


def test_r10_search_fast_path_recovers_video_sender(tmp_path: Path) -> None:
    """R10: search_messages fast path uses 4-arg resolve_message and recovers video senders."""
    msg_dir = tmp_path / "message"
    contact_dir = tmp_path / "contact"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    t = md5_table("grp@chatroom")
    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(username,nick_name,remark,alias);")
        cdb.execute("INSERT INTO contact VALUES('wxid_vid','VidNick','','');")
        cdb.commit()
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        _create_indexed_msg_table(db, t)
        xml = '<msg><videomsg fromusername="wxid_vid" /></msg>'
        db.execute(
            f'INSERT INTO "{t}"(local_id,server_id,local_type,sort_seq,real_sender_id,'
            'create_time,status,source,message_content,compress_content,WCDB_CT_message_content,WCDB_CT_source) '
            "VALUES(1,10,43,1750000001000,999,1750000001,2,'',?,'',0,0);",
            (xml,),
        )
        db.commit()

    with HistoryReader(tmp_path) as r:
        hits = r.search_messages("videomsg", sender="VidNick")
        assert len(hits) == 1
        assert hits[0]["sender_wxid"] == "wxid_vid"
        assert hits[0]["sender"] == "VidNick"


def test_empty_session_search_pages_like_a_global_search(tmp_path: Path) -> None:
    """The fast path stops at 500 rows; pages across that limit must keep one order."""
    from chatvault_mcp.api.server import create_api_app
    from tests.conftest import TEST_API_TOKEN, authenticated_api_client

    (tmp_path / "message").mkdir()
    with contextlib.closing(sqlite3.connect(tmp_path / "message" / "message_0.db")) as db, db:
        for chat, name in enumerate(("wxid_a", "wxid_b")):
            table = md5_table(name)
            _create_indexed_msg_table(db, table)
            db.executemany(
                f'INSERT INTO "{table}"(server_id, local_type, sort_seq, real_sender_id, create_time, message_content)'
                " VALUES(?, 1, ?, 1, ?, 'match')",
                [(n, (1750000000 + n) * 1000, 1750000000 + n) for n in range(chat + 1, 601, 2)],
            )
    with HistoryReader(tmp_path) as reader, authenticated_api_client(
        create_api_app(reader=reader, api_token=TEST_API_TOKEN)
    ) as client:
        pages = [
            client.get("/api/search", params={"q": "match", "session": "", "limit": 100, "offset": offset}).json()
            for offset in range(0, 600, 100)
        ]
    hits = [hit["server_id"] for page in pages for hit in (page["results"] if isinstance(page, dict) else page)]
    assert len(hits) == len(set(hits)) == 600

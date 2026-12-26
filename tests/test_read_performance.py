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

"""Ordering, bounded page reads and cache invalidation for archive queries."""
from contextlib import closing
import sqlite3

import pytest

from chatvault_mcp.db.decompress import decompress_content, zstandard
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.privacy import PrivacyPolicy
from tests.test_query_truth_regressions import _init_contact_db, _init_msg_shard, _init_session_db


@pytest.mark.parametrize("order", ["asc", "desc"])
@pytest.mark.parametrize("hide", [False, True])
def test_timeline_crosses_long_nonmatching_run_before_advancing_cursor(tmp_path, order, hide):
    """One busy chat has a match beyond the former cap, ahead of the other chat's page tail."""
    busy, quiet = "busy@chatroom", "quiet@chatroom"
    people = [(1, "visible"), (2, "hidden"), (3, busy), (4, quiet)]
    _init_contact_db(tmp_path, [(i, name, name, "", "") for i, name in people])
    _init_session_db(tmp_path, [(s, 1, 0, "", 1, "") for s in (busy, quiet)])
    sign = 1 if order == "asc" else -1

    def row(i, sender=1, content="needle"):
        return i, i, 1, i, sender, 20000 + sign * i, content

    gap = [row(i, 2, "needle" if hide else "other") for i in range(2, 5004)]
    _init_msg_shard(
        tmp_path / "message/message_0.db", timestamp_row=1, name2id=people,
        tables={busy: [row(1), *gap, row(5004)], quiet: [row(5005), row(5006), row(5007), row(5008)]},
    )
    policy = PrivacyPolicy(excluded_contacts=("hidden",)) if hide else PrivacyPolicy()
    with HistoryReader(tmp_path) as reader:
        timeline = TimelineReader(reader, privacy_policy=policy)
        cursor = None
        for expected in ([1, 5004], [5005, 5006], [5007, 5008]):
            page = timeline.query_timeline(order=order, query="NEEDLE", limit=2, cursor=cursor)
            assert [m["server_id"] for m in page["messages"]] == expected
            assert page["count"] == 2
            cursor = page["next_cursor"]
            assert page["has_more"] == page["meta"]["truncated"] == (expected[-1] != 5008)
            assert len(cursor) < 256 if page["has_more"] else cursor is None
        miss = timeline.query_timeline(query="absent", order=order)
        assert not miss["messages"] and not miss["meta"]["truncated"]


def test_wal_commits_refresh_cached_counts_and_search_bounds(tmp_path):
    path = tmp_path / "message/message_0.db"
    _init_msg_shard(
        path, timestamp_row=1, name2id=[(1, "alpha"), (2, "beta")],
        tables={"alpha": [(1, 1, 1, 1, 1, 7, "match")], "beta": [(1, 2, 1, 2, 2, 6, "match")]},
    )
    with closing(sqlite3.connect(path)) as writer, HistoryReader(tmp_path) as reader:
        writer.execute("PRAGMA journal_mode=WAL")
        assert reader.get_stats()["messages"] == 2
        queries = []
        reader.shards.get_connection().set_trace_callback(queries.append)
        assert reader.get_stats()["messages"] == 2
        assert not any("COUNT(" in sql.upper() for sql in queries)
        assert reader.search_messages("match", limit=1)[0]["server_id"] == 1
        writer.execute(f"""INSERT INTO "{md5_table('beta')}" VALUES(2, 3, 1, 0, 2, 8, 2, '', 'match', NULL, 0)""")
        writer.commit()
        assert reader.get_stats()["messages"] == 3
        assert reader.search_messages("match", limit=1)[0]["server_id"] == 3
        assert TimelineReader(reader).query_timeline(limit=1)["messages"][0]["server_id"] == 3


def test_search_cutoff_keeps_ties_and_matches_deep_page_order(tmp_path):
    rows = [(i, i, 1, i, 1, 7, "match") for i in range(1, 302)]
    _init_msg_shard(
        tmp_path / "message/message_0.db", timestamp_row=1, name2id=[(1, "alpha"), (2, "beta")],
        tables={"alpha": rows, "beta": rows},
    )
    with HistoryReader(tmp_path) as reader:
        all_hits = reader.search_messages("match", limit=1000)
        assert len(all_hits) == 602
        assert reader.search_messages("match", limit=500) + reader.search_messages("match", offset=500, limit=102) == all_hits


def test_bounded_decoder_reads_all_frames_and_rejects_trailing_garbage():
    compressor = zstandard.ZstdCompressor()
    frames = compressor.compress(b"start") + compressor.compress(b"end")
    assert decompress_content(frames, 4) == "startend"
    assert decompress_content(frames, 4, max_bytes=6) == "starte... [TRUNCATED]"
    assert decompress_content(frames + b"?", 4) == "[Decompression Failed]"


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_long_session_cursor_preserves_same_second_order(tmp_path, order):
    names = ["alpha", "beta" * 1000, "gamma"]
    _init_msg_shard(
        tmp_path / "message/message_0.db", timestamp_row=1, name2id=list(enumerate(names, 1)),
        tables={name: [(1, i, 1, 1, i, 7, "match")] for i, name in enumerate(names, 1)},
    )
    with HistoryReader(tmp_path) as reader:
        timeline = TimelineReader(reader)
        page = timeline.query_timeline(query="match", limit=2, order=order)
        cursor = page["next_cursor"]
        assert 0 < len(cursor) <= 1024
        tail = timeline.query_timeline(query="match", limit=2, order=order, cursor=cursor)
        assert not tail["has_more"]
        assert [m["session"] for m in page["messages"] + tail["messages"]] == sorted(names, reverse=order == "desc")


def test_failed_aggregate_never_hides_matches_or_poisons_cache(tmp_path):
    _init_msg_shard(
        tmp_path / "message/message_0.db", timestamp_row=1, name2id=[(1, "alpha"), (2, "beta")],
        tables={"alpha": [(1, 1, 1, 1, 1, 7, "match")], "beta": [(1, 2, 1, 2, 2, 6, "match")]},
    )

    def deny_count(action, arg1, arg2, database, trigger):
        if action == sqlite3.SQLITE_FUNCTION and arg2 == "count":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with HistoryReader(tmp_path) as reader:
        db = reader.shards.get_connection()
        db.set_authorizer(deny_count)
        assert len(reader.search_messages("match")) == 2
        assert TimelineReader(reader).query_timeline(query="match")["count"] == 2
        db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)  # Python 3.10 cannot unset it
        assert reader.get_stats()["messages"] == 2

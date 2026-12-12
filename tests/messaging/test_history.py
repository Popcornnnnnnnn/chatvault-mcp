# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Read acceptance on tied timestamps, overflow shards and mixed content."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from wechat_mcp.db.reader import HistoryReader
from wechat_mcp.db.shards import md5_table

CHAT = "fixture-peer"
TABLE = md5_table(CHAT)
STAMP = 1700000000


def shard(root, index, rows):
    folder = root / "message"
    folder.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder / f"message_{index}.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name TEXT, is_session INT)")
        db.executemany("INSERT INTO Name2Id VALUES(?,0)", [(CHAT,), ("fixture-second",)])
        db.execute(f'''CREATE TABLE "{TABLE}"(
            local_id INTEGER,server_id INTEGER,local_type INTEGER,sort_seq INTEGER,real_sender_id INTEGER,
            create_time INTEGER,status INTEGER,source TEXT,message_content TEXT,compress_content BLOB,
            WCDB_CT_message_content INTEGER)''')
        db.executemany(f'INSERT INTO "{TABLE}" VALUES(?,?,?,?,?,?,2,"",?,NULL,0)', rows)


def ids(messages):
    return [m["server_id"] for m in messages]


def test_tied_pages_context_and_search_have_one_order(tmp_path):
    # The physical order is deliberately unrelated to the server IDs.
    for n in range(12):
        shard(tmp_path, n, [(1, 1011 - n, 1, 1, 1, STAMP, "same body")])
    with HistoryReader(tmp_path) as reader:
        assert reader.shards.get_overflow_tables()[TABLE]
        expected = list(range(1000, 1012))
        for order, ordered in (("asc", expected), ("desc", expected[::-1])):
            actual = []
            for offset in range(0, 12, 2):
                page = reader.get_messages(CHAT, order=order, limit=2, offset=offset)
                assert page["total"] == 12
                actual.extend(ids(page["messages"]))
            assert actual == ordered
        assert ids(reader.get_messages(CHAT, latest=True, limit=3)["messages"]) == expected[-3:]
        context = reader.get_context(CHAT, server_id=1007, before=2, after=2)
        assert ids(context["messages"]) == [1005, 1006, 1007, 1008, 1009]
        assert context["messages"][2]["is_anchor"]
        assert ids(reader.search_messages("same", session=CHAT, limit=4)) == expected[::-1][:4]
        assert ids(reader.search_messages("same", session=CHAT, limit=3, offset=5)) == expected[::-1][5:8]
        assert ids(reader.search_messages("same", session=CHAT, max_scan_per_chat=2)) == expected[::-1][:2]
        assert reader.get_messages(CHAT, since_time=STAMP + 1)["total"] == 0
        assert reader.get_messages(CHAT, since_time=STAMP, until_time=STAMP)["total"] == 12
        assert reader.get_messages(CHAT, until_time=STAMP - 1)["count"] == 0


@pytest.mark.parametrize("last", [1, 11])
def test_duplicate_server_id_is_not_an_exact_anchor(tmp_path, last):
    for n in range(last + 1):
        shard(tmp_path, n, [(n + 1, 2000 if n in (0, last) else 2000 + n, 1, 0, 1, STAMP, "equal")])
    with HistoryReader(tmp_path) as reader:
        assert reader.get_message_by_server_id(CHAT, 2000) is None
        result = reader.get_context(CHAT, server_id=2000)
        assert result.get("ambiguous") and not result["found"] and not result["messages"]


def test_sender_time_conversation_and_type_apply_together(tmp_path):
    shard(
        tmp_path,
        0,
        [
            (1, 1, 1, 1, 1, STAMP, "alpha"),
            (2, 2, 1, 2, 2, STAMP, "alpha"),
            (3, 3, 1, 3, 1, STAMP + 1, "alpha"),
            (4, 4, 49, 4, 1, STAMP, "alpha"),
            (5, 5, 1, 5, 1, STAMP, "other"),
        ],
    )
    with HistoryReader(tmp_path) as reader:
        criteria = dict(sender=CHAT, type_=1, since_time=STAMP, until_time=STAMP)
        assert ids(reader.search_messages("alpha", session=CHAT, **criteria)) == [1]
        assert reader.search_messages("alpha", session="unknown", **criteria) == []
        assert reader.get_messages(CHAT, **criteria)["total"] == 2


def test_structured_messages_preserve_identity_and_compact_fallback(tmp_path):
    kinds = [
        ("contact_card", 42, '<msg nickname="A"/>'),
        ("location", 48, '<msg><location label="park"/></msg>'),
        ("link", 49, "<type>5</type>"),
        ("mini_program", 49, "<type>33</type>"),
        ("music", 49, "<type>3</type>"),
        ("channels_video", 49, "<type>51</type><finderFeed><desc>film</desc></finderFeed>"),
        ("channels_live", 49, "<type>63</type><finderLive><desc>live</desc></finderLive>"),
        ("merged_forward", 49, "<type>19</type>"),
        ("quote_reply", 49, "<type>57</type><refermsg><svrid>1234567890123456789</svrid></refermsg>"),
        ("appmsg", 49, "<msg><appmsg><title>aeskey=hidden"),
    ]
    rows = []
    for i, (_, kind, content) in enumerate(kinds, 1):
        if kind == 49 and not content.startswith("<msg>"):
            content = f"<msg><appmsg><title>item {i}</title>{content}</appmsg></msg>"
        rows.append((i, 700 + i, kind, i, 1, STAMP, content))
    shard(tmp_path, 0, rows)
    with HistoryReader(tmp_path) as reader:
        messages = reader.get_messages(CHAT, compact=True)["messages"]
        assert ids(messages) == list(range(701, 701 + len(kinds)))
        assert [m["content_kind"] for m in messages] == [k[0] for k in kinds]
        assert messages[-2]["quoted"]["server_id"] == 1234567890123456789
        assert "hidden" not in json.dumps(messages) and "<msg>" not in json.dumps(messages)


@pytest.mark.parametrize("corrupted_index", [1, 11])
def test_unreadable_shard_cannot_make_a_source_look_unique(tmp_path, corrupted_index):
    for n in range(corrupted_index):
        shard(tmp_path, n, [(1, 5000 + n, 1, 1, 1, STAMP, "text")])
    (tmp_path / "message" / f"message_{corrupted_index}.db").write_bytes(b"invalid snapshot")
    with HistoryReader(tmp_path) as reader:
        assert reader.get_message_by_server_id(CHAT, 5000) is None
        result = reader.get_context(CHAT, server_id=5000)
        assert not result["found"] and result["incomplete"]


@pytest.mark.parametrize("indices", [(0, 11), (4, 7, 21), (0, 2, 3, 8, 10, 12, 14, 16, 17, 18, 21, 25)])
def test_sparse_shard_numbers_preserve_sender_identity_and_exact_filter(tmp_path, indices):
    for i in indices:
        shard(tmp_path, i, [(1, 1000 + i, 1, 1, 1, STAMP, "same text")])
        with closing(sqlite3.connect(tmp_path / f"message/message_{i}.db")) as db, db:
            db.execute("UPDATE Name2Id SET user_name=? WHERE rowid=1", (f"actor-{i:03}",))
    with HistoryReader(tmp_path) as reader:
        messages = reader.get_messages(CHAT)["messages"]
        assert [m["sender_wxid"] for m in messages] == [f"actor-{i:03}" for i in indices]
        assert [m["shard"] for m in messages] == ["main" if i == 0 else f"shard_{i}" for i in indices]
        for i in indices:
            actor = f"actor-{i:03}"
            assert ids(reader.get_messages(CHAT, sender=actor)["messages"]) == [1000 + i]
            assert reader.count_messages(CHAT, sender=actor) == 1
            assert reader.count_messages(CHAT, include_sender=lambda user, display: user == actor) == 1
            assert ids(reader.search_messages("same", session=CHAT, sender=actor)) == [1000 + i]
            assert reader.get_message_by_server_id(CHAT, 1000 + i)["sender_wxid"] == actor


def test_scrambled_sparse_pages_match_a_reference_sort(tmp_path):
    import random

    rng = random.Random(314159)
    expected = []
    for index in range(2, 29, 2):
        rows = []
        for i in range(17):
            local = i + 1
            sid = index * 100 + local
            sort = rng.choice([None, 0, 1, 2])
            timestamp = STAMP + rng.randint(0, 2)
            kind = rng.choice([1, 1, 3])
            sender = rng.choice([1, 2])
            text = rng.choice(["alpha", "other"])
            rows.append((local, sid, kind, sort, sender, timestamp, text))
            expected.append(((timestamp, sort or 0, local, sid), kind, sender, text))
        rng.shuffle(rows)
        shard(tmp_path, index, rows)
    expected.sort()
    ordered = [r[0][-1] for r in expected]
    with HistoryReader(tmp_path) as reader:
        for size in (1, 7, 17, 100):
            pages = [reader.get_messages(CHAT, offset=o, limit=size) for o in range(0, len(ordered), size)]
            assert [i for page in pages for i in ids(page["messages"])] == ordered
        hits = [r[0][-1] for r in expected[::-1] if r[0][0] >= STAMP + 1 and r[1:] == (1, 2, "alpha")]
        assert hits
        result = reader.search_messages("ALPHA", session=CHAT, sender="fixture-second", type_=1, since_time=STAMP + 1)
        assert ids(result) == hits
        for pos in [0, 1, 7, 17, 86, len(ordered) - 1]:
            context = reader.get_context(CHAT, server_id=ordered[pos], before=5, after=4, compact=False)
            assert ids(context["messages"]) == ordered[max(0, pos - 5) : pos + 5]


def test_exact_context_accepts_legacy_decimal_string_and_retains_identity(tmp_path):
    number = 2**63 - 1
    shard(tmp_path, 0, [(1, number, 1, 1, 1, STAMP, "unique")])
    with HistoryReader(tmp_path) as reader:
        assert reader.get_context(CHAT, server_id=str(number))["anchor_server_id"] == number
        for value in ("", "not-an-id", str(2**63), 0, True):
            assert not reader.get_context(CHAT, server_id=value)["found"]


@pytest.mark.parametrize(
    "content",
    [
        "<!DOCTYPE msg><msg><appmsg><title>hidden</title></appmsg></msg>",
        "<msg><appmsg><title><nested>hidden</nested></title>",
        "<msg><appmsg><title>hidden</title>" + "x" * 65537,
    ],
)
def test_unparsed_shared_message_does_not_expose_raw_fields(content):
    from wechat_mcp.db.message_format import format_message_for_agent

    formatted = format_message_for_agent(content, 49)
    assert formatted["kind"] == "appmsg" and formatted["is_compact_summary"]
    assert "hidden" not in json.dumps(formatted)

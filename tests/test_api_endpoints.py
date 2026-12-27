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

"""Unit tests for FastAPI REST query endpoints on port 8300 using TestClient."""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import os
import sys
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from tests.conftest import TEST_API_TOKEN, authenticated_api_client
from chatvault_mcp.api.server import create_api_app, load_api_token
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table


@pytest.fixture
def api_test_client(tmp_path: Path) -> Iterator[TestClient]:
    """Create FastAPI TestClient against synthetic decrypted WeChat storage."""
    db_storage = tmp_path / "decrypted"
    msg_dir = db_storage / "message"
    contact_dir = db_storage / "contact"
    session_dir = db_storage / "session"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
        db.execute("INSERT INTO contact VALUES(1, 'wxid_alice', 'alice_alias', 'Alice Boss', 'Alice');")
        db.execute("INSERT INTO contact VALUES(2, 'wxid_bob', 'bob_alias', '', 'Bob Developer');")
        db.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as db, db:
        db.execute("CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, summary TEXT, last_timestamp INT, last_msg_sender TEXT);")
        db.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1, 0, 'Hi Alice', 1710000000, 'wxid_alice');")
        db.execute("INSERT INTO SessionTable VALUES('wxid_bob', 1, 0, 'Hi Bob', 1709000000, 'wxid_bob');")
        db.commit()

    tname_alice = md5_table("wxid_alice")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1708000000);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")

        db.execute(f"""
            CREATE TABLE "{tname_alice}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
        """)
        db.execute(f'INSERT INTO "{tname_alice}" VALUES(1, 101, 1, 1, 1, 1709999000, 2, "", "Message 1 for Alice", NULL, 0, 0);')
        db.execute(f'INSERT INTO "{tname_alice}" VALUES(2, 102, 1, 2, 1, 1710000000, 2, "", "Message 2 for Alice", NULL, 0, 0);')
        db.commit()

    reader = HistoryReader(db_storage)
    app = create_api_app(reader=reader, api_token=TEST_API_TOKEN)
    with authenticated_api_client(app) as client:
        yield client


def test_get_stats_route(api_test_client: TestClient):
    """Test GET /api/stats endpoint returns aggregate statistics."""
    res = api_test_client.get("/api/stats")
    assert res.status_code == 200
    data = res.json()
    assert data["chats"] >= 2
    assert data["messages"] >= 2
    assert data["contacts"] >= 2
    assert "from" in data
    assert "to" in data


def test_get_chats_route_descending_order(api_test_client: TestClient):
    """Test GET /api/chats returns sessions sorted by last_timestamp descending."""
    res = api_test_client.get("/api/chats")
    assert res.status_code == 200
    chats = res.json()
    assert isinstance(chats, list)
    assert len(chats) >= 2
    timestamps = [c["last_timestamp"] for c in chats]
    assert timestamps == sorted(timestamps, reverse=True)


def test_get_chat_messages_pagination_and_since_id(api_test_client: TestClient):
    """Test GET /api/chats/{username}/messages with limit, offset, and since_id."""
    # 1. Page with limit=1
    res1 = api_test_client.get("/api/chats/wxid_alice/messages?limit=1&offset=0")
    assert res1.status_code == 200
    data1 = res1.json()
    assert data1["count"] == 1
    assert data1["total"] == 2
    assert data1["next_since_id"] == 101

    # 2. Incremental fetch using since_id
    res2 = api_test_client.get("/api/chats/wxid_alice/messages?since_id=101")
    assert res2.status_code == 200
    data2 = res2.json()
    assert data2["count"] == 1
    assert data2["messages"][0]["server_id"] == 102
    assert data2["next_since_id"] == 102

    # 3. Nonexistent chat returns 200 with count=0
    res_none = api_test_client.get("/api/chats/nonexistent_chat/messages")
    assert res_none.status_code == 200
    data_none = res_none.json()
    assert data_none["count"] == 0
    assert data_none["messages"] == []


def test_get_contacts_search_filter(api_test_client: TestClient):
    """Test GET /api/contacts filtering by query substring."""
    res_all = api_test_client.get("/api/contacts")
    assert res_all.status_code == 200
    assert len(res_all.json()) >= 2

    res_alice = api_test_client.get("/api/contacts?q=Alice")
    assert res_alice.status_code == 200
    contacts = res_alice.json()
    assert len(contacts) == 1
    assert contacts[0]["username"] == "wxid_alice"


def test_rest_validation_reports_fields_without_echoing_values(api_test_client: TestClient):
    response = api_test_client.get("/api/chats", params={"limit": "synthetic-private-input"})
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    error, = response.json()["detail"]
    assert error["loc"] == ["query", "limit"]
    assert error["type"] and error["msg"]
    assert "synthetic-private-input" not in response.text


def test_get_search_query_and_sql_injection_defense(api_test_client: TestClient):
    """Test GET /api/search finds content and safely neutralizes SQL injection attempts."""
    # Valid match
    res_match = api_test_client.get("/api/search?q=Alice")
    assert res_match.status_code == 200
    results = res_match.json()
    assert len(results) >= 1
    assert any("Alice" in r["content"] for r in results)

    # Missing mandatory query 'q' returns 422
    res_missing = api_test_client.get("/api/search")
    assert res_missing.status_code == 422

    # SQL injection attempt returns 200 with empty array (not crashed or leaking)
    res_inject = api_test_client.get("/api/search?q=' OR 1=1 --")
    assert res_inject.status_code == 200
    assert res_inject.json() == []


def test_post_sync_trigger(api_test_client: TestClient):
    """Test POST /api/sync endpoint triggers sync and returns status."""
    res = api_test_client.post("/api/sync")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "sync_completed"
    assert "timestamp" in data


def test_cold_start_api_stats_on_empty_storage(tmp_path: Path):
    """Test GET /api/stats returns 200 with zeroes when initialized on empty storage directory."""
    empty_dir = tmp_path / "empty_api_dir"
    empty_dir.mkdir(parents=True)

    reader = HistoryReader(empty_dir)
    app = create_api_app(reader=reader, api_token=TEST_API_TOKEN)
    client = authenticated_api_client(app)

    res = client.get("/api/stats")
    assert res.status_code == 200
    data = res.json()
    assert data["chats"] == 0
    assert data["messages"] == 0
    assert data["contacts"] == 0
    assert data["shard_count"] == 0
    assert data["from"] == 0
    assert data["to"] > 0

    reader.shards.close()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/stats"),
        ("GET", "/api/chats"),
        ("GET", "/api/sessions/resolve?q=Alice"),
        ("GET", "/api/chats/wxid_alice/messages"),
        ("GET", "/api/chats/wxid_alice/context?server_id=101"),
        ("GET", "/api/chats/wxid_alice/threads"),
        ("GET", "/api/unread"),
        ("GET", "/api/recalls"),
        ("GET", "/api/open-loops"),
        ("GET", "/api/contacts"),
        ("GET", "/api/search?q=hello"),
        ("GET", "/api/dossier/wxid_alice"),
        ("GET", "/api/relationships"),
        ("GET", "/api/favorites"),
        ("GET", "/api/index/stats"),
        ("GET", "/api/index/search?q=hello"),
        ("POST", "/api/sync"),
    ],
)
def test_rest_requires_token(api_test_client: TestClient, method: str, path: str) -> None:
    client = TestClient(api_test_client.app)
    assert client.request(method, path).status_code == 401
    result = client.request(method, path, headers={"Authorization": "Bearer wrong"})
    assert result.status_code == 401
    assert result.headers["www-authenticate"] == "Bearer"


def test_generated_token_is_private_and_shared_by_concurrent_starts(tmp_path: Path) -> None:
    path = tmp_path / "runtime" / "api-token"
    previous_mask = os.umask(0)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            tokens = list(pool.map(load_api_token, [path] * 4))
    finally:
        os.umask(previous_mask)

    assert len(set(tokens)) == 1
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600
    assert load_api_token(path) == tokens[0]


def test_rest_app_loads_generated_token_from_runtime(tmp_path: Path, monkeypatch) -> None:
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("WECHAT_RUNTIME_DIR", str(runtime))
    client = TestClient(create_api_app(reader=HistoryReader(tmp_path)))
    assert client.get("/api/stats").status_code == 401
    token = (runtime / "api-token").read_text().strip()
    assert client.get("/api/stats", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_new_dossier_favorites_and_index_endpoints(tmp_path: Path) -> None:
    db_dir = tmp_path / "decrypted"
    fav_dir = db_dir / "favorite"
    contact_dir = db_dir / "contact"
    fav_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute("CREATE TABLE contact(id INT PRIMARY KEY, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);")
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice Boss', 'Alice');")
        cdb.commit()

    with contextlib.closing(sqlite3.connect(fav_dir / "favorite.db")) as fdb, fdb:
        fdb.execute(
            "CREATE TABLE fav_db_item(local_id INT PRIMARY KEY, server_id INT, type INT, update_time INT, content TEXT, source_id TEXT, fromusr TEXT, realchatname TEXT, star INT);"
        )
        fdb.execute(
            "INSERT INTO fav_db_item VALUES(1, 300, 5, 1710000000, '<favitem><title>Quarter Plan</title><link>https://example.com/plan</link><fromusr>wxid_alice</fromusr></favitem>', 's1', 'wxid_alice', '', 0);"
        )
        fdb.commit()

    from chatvault_mcp.db.favorites import FavoritesReader
    from chatvault_mcp.db.multimodal_index import MultimodalIndex

    reader = HistoryReader(db_dir)
    app = create_api_app(reader=reader, api_token=TEST_API_TOKEN)
    client = authenticated_api_client(app)

    r_dos = client.get("/api/dossier/wxid_alice?days=0")
    assert r_dos.status_code == 200
    assert r_dos.json()["found"] is True
    assert r_dos.json()["contact"]["display_name"] == "Alice Boss"

    r_fav = client.get("/api/favorites?q=Quarter")
    assert r_fav.status_code == 200
    assert r_fav.json()["total"] == 1

    r_st = client.get("/api/index/stats")
    assert r_st.status_code == 200
    assert r_st.json()["exists"] is False

    MultimodalIndex(db_dir).index_favorites(FavoritesReader(db_dir))
    r_idx = client.get("/api/index/search?q=Quarter")
    assert r_idx.status_code == 200
    assert r_idx.json()["total"] == 1
    reader.shards.close()


@pytest.mark.parametrize("filter_mode", ["noise", "privacy"])
def test_latest_pages_respect_visible_offset(api_test_client, tmp_path, monkeypatch, filter_mode):
    params = {"latest": True, "limit": 1}
    if filter_mode == "noise":
        params["exclude_noise"] = True
        table = md5_table("wxid_alice")
        with contextlib.closing(sqlite3.connect(tmp_path / "decrypted/message/message_0.db")) as db, db:
            db.execute(
                f'INSERT INTO "{table}" VALUES(3, 999, 47, 3, 1, 1709999500, 2, "", "Sticker", NULL, 0, 0)'
            )
    else:
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_bob")
    path = "/api/chats/wxid_alice/messages"
    first, last, beyond = [
        api_test_client.get(path, params={**params, "offset": off}).json()
        for off in (0, 1, 7)
    ]
    assert [first["next_since_id"], last["next_since_id"]] == [102, 101]
    assert first["has_more"] and first["total_is_exact"] is False
    assert not last["has_more"] and last["total"] == 2
    assert beyond["messages"] == [] and beyond["total"] == 2
    if filter_mode == "noise":
        assert [first["filtered_noise_count"], last["filtered_noise_count"]] == [0, 1]


@pytest.fixture
def archived_client(api_test_client, tmp_path):
    from chatvault_mcp.watcher.recall import RecallArchive

    archive = RecallArchive(tmp_path / "decrypted")
    for sid, session, ts in [
        (201, "wxid_alice", 1709998900),
        (202, "wxid_alice", 1709999500),
        (203, "wxid_alice", 1710000100),
        (204, "wxid_bob", 1710000200),
    ]:
        archive._persist_recall({
            "server_id": sid, "session": session, "sender": session, "sender_wxid": session,
            "content": "Archived text", "recalled_at": ts, "created_at": ts, "source": "diff",
        })
    return api_test_client


@pytest.mark.parametrize("filtered", [False, True])
def test_latest_recall_windows_do_not_overlap(archived_client, filtered):
    path = "/api/chats/wxid_alice/messages"
    pages = [
        archived_client.get(path, params={
            "latest": True, "limit": 1, "offset": off, "exclude_noise": filtered,
        }).json()
        for off in (0, 1, 2, 10)
    ]
    assert [[m["server_id"] for m in page["messages"]] for page in pages] == [
        [102, 203], [201, 101, 202], [], [],
    ]
    assert [p["has_more"] for p in pages] == [True, False, False, False]
    assert [p["next_offset"] for p in pages] == [1, None, None, None]


def test_recalls_filtered_total_independent_of_page(archived_client):
    for offset, ids, more in [(0, [203], True), (1, [202], False), (8, [], False)]:
        page = archived_client.get("/api/recalls", params={
            "session": "wxid_alice", "since": 1709999500, "offset": offset, "limit": 1,
        }).json()
        assert [row["server_id"] for row in page["recalls"]] == ids
        assert page["total"] == 2 and page["has_more"] is more


def test_unread_counts_beyond_preview_limit(api_test_client, tmp_path, monkeypatch):
    with contextlib.closing(sqlite3.connect(tmp_path / "decrypted/session/session.db")) as db, db:
        db.executemany("INSERT INTO SessionTable VALUES(?, 1, 2, 'Hi', ?, ?)",
                       [(f"user_{i}", i, f"user_{i}") for i in range(505)])

    def check_counts(expected):
        result = api_test_client.get("/api/unread?limit=1&preview_messages=0").json()
        assert result["unread_session_count"] == expected
        assert result["total_unread_messages"] == expected * 2
        assert [s["username"] for s in result["sessions"]] == [f"user_{expected - 1}"]

    check_counts(505)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "user_504")
    check_counts(504)


def test_unread_retries_when_snapshot_changes_between_list_and_preview(api_test_client, tmp_path, monkeypatch):
    session_db = tmp_path / "decrypted/session/session.db"
    with contextlib.closing(sqlite3.connect(session_db)) as db, db:
        db.execute("UPDATE SessionTable SET unread_count = 1 WHERE username = 'wxid_alice'")
    get_messages = HistoryReader.get_messages
    changed = False

    def publish_before_preview(self, *args, **kwargs):
        nonlocal changed
        if not changed:
            with contextlib.closing(sqlite3.connect(session_db)) as db, db:
                db.execute("UPDATE SessionTable SET unread_count = 0")
            # Make the snapshot change deterministic even on coarse timestamp filesystems.
            timestamp = session_db.stat().st_mtime + 2
            os.utime(session_db, (timestamp, timestamp))
            changed = True
        return get_messages(self, *args, **kwargs)

    monkeypatch.setattr(HistoryReader, "get_messages", publish_before_preview)
    result = api_test_client.get("/api/unread").json()
    assert changed and result["sessions"] == [] and result["total_unread_messages"] == 0


def test_unread_preview_preserves_metadata_failure(api_test_client, tmp_path, monkeypatch):
    from chatvault_mcp.privacy_scope import PrivacyMetadataError

    def unavailable(*args, **kwargs):
        raise PrivacyMetadataError("synthetic diagnostic")

    with contextlib.closing(sqlite3.connect(tmp_path / "decrypted/session/session.db")) as db, db:
        db.execute("UPDATE SessionTable SET unread_count = 1")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_bob")
    monkeypatch.setattr("chatvault_mcp.api.server.recent_visible_messages", unavailable)
    response = api_test_client.get("/api/unread")
    assert response.status_code == 503
    assert "synthetic diagnostic" not in response.text
    assert response.headers["cache-control"] == "no-store"

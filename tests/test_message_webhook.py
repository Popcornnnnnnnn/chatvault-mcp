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

"""Tests for durable JSON message webhooks, including mini-program messages."""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import stat
from typing import Any, Dict, List, Mapping, Optional
import urllib.request
from unittest.mock import patch

import pytest

from chatvault_mcp.config import load_config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import PrivacyMetadataError
from chatvault_mcp.watcher.message_webhook import MessageWebhookDispatcher


class _Clock:
    def __init__(self, value: float):
        self.value = value

    def __call__(self) -> float:
        return self.value


class _FakeReader:
    def __init__(self, chats: List[Dict[str, Any]], messages: Dict[str, List[Dict[str, Any]]]):
        self.chats = chats
        self.messages = messages

    def list_chats(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        return [dict(c) for c in self.chats[offset : offset + limit]]

    def get_messages(
        self,
        username: str,
        *,
        limit: int = 100,
        offset: int = 0,
        since_time: Optional[int] = None,
        latest: bool = False,
        order: str = "asc",
        compact: bool = False,
    ) -> Dict[str, Any]:
        del compact
        rows = [
            dict(m)
            for m in self.messages.get(username, [])
            if since_time is None or int(m.get("create_time") or 0) >= int(since_time)
        ]
        rows.sort(
            key=lambda m: (
                int(m.get("create_time") or 0),
                int(m.get("sort_seq") or 0),
                int(m.get("local_id") or 0),
                int(m.get("server_id") or 0),
                str(m.get("shard") or "main"),
            ),
            reverse=(order == "desc"),
        )
        if latest:
            rows = rows[-limit:]
        else:
            rows = rows[offset : offset + limit]
        if latest and order == "asc":
            rows.reverse()
        return {"messages": rows, "count": len(rows), "total": len(rows), "username": username}

    def add_message(self, username: str, message: Dict[str, Any], *, last_timestamp: int) -> None:
        self.messages.setdefault(username, []).append(dict(message))
        for chat in self.chats:
            if chat["username"] == username:
                chat["last_timestamp"] = last_timestamp


def _message(
    local_id: int,
    server_id: int,
    create_time: int,
    content: str,
    *,
    sender_wxid: str = "wxid_alice",
    sender: str = "Alice",
    msg_type: int = 1,
) -> Dict[str, Any]:
    return {
        "local_id": local_id,
        "server_id": server_id,
        "sort_seq": create_time,
        "type": msg_type,
        "sub_type": 0,
        "type_name": "文本" if msg_type == 1 else "链接/文件",
        "create_time": create_time,
        "time": "2026-01-01 00:00:00",
        "sender": sender,
        "sender_wxid": sender_wxid,
        "content": content,
        "status": 2,
        "shard": "main",
    }


def _create_message_table(db: sqlite3.Connection, table_name: str) -> None:
    db.execute(
        f"""
        CREATE TABLE IF NOT EXISTS "{table_name}"(
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            sort_seq INTEGER,
            real_sender_id INTEGER,
            create_time INTEGER,
            status INTEGER,
            source TEXT,
            message_content TEXT,
            compress_content BLOB,
            WCDB_CT_message_content INTEGER DEFAULT 0,
            WCDB_CT_source INTEGER DEFAULT 0
        );
        """
    )


def _make_real_reader(tmp_path: Path) -> HistoryReader:
    db_dir = tmp_path / "decrypted"
    for subdir in ("contact", "session", "message"):
        (db_dir / subdir).mkdir(parents=True, exist_ok=True)

    with contextlib.closing(sqlite3.connect(db_dir / "contact" / "contact.db")) as db:
        db.execute(
            """
            CREATE TABLE contact(
                id INTEGER PRIMARY KEY,
                username TEXT UNIQUE,
                alias TEXT,
                remark TEXT,
                nick_name TEXT,
                tags TEXT
            );
            """
        )
        db.executemany(
            "INSERT INTO contact VALUES(?, ?, ?, ?, ?, ?);",
            [
                (1, "wxid_visible", "", "Visible", "Visible", "normal"),
                (2, "wxid_remark_hidden", "", "Secret Remark", "Nickname", "normal"),
                (3, "wxid_tag_hidden", "", "tagged-contact-label", "tagged-contact-label", "private"),
                (4, "wxid_test_group_member_tag", "", "group-member-label", "group-member-label", "private"),
                (5, "team_work@chatroom", "", "", "Team Room", ""),
            ],
        )
        db.commit()

    with contextlib.closing(sqlite3.connect(db_dir / "session" / "session.db")) as db:
        db.execute(
            """
            CREATE TABLE SessionTable(
                username TEXT PRIMARY KEY,
                type INTEGER,
                unread_count INTEGER,
                summary TEXT,
                last_timestamp INTEGER,
                last_msg_sender TEXT
            );
            """
        )
        db.executemany(
            "INSERT INTO SessionTable VALUES(?, ?, ?, ?, ?, ?);",
            [
                ("wxid_visible", 1, 0, "visible", 100, "wxid_visible"),
                ("wxid_remark_hidden", 1, 0, "remark", 100, "wxid_remark_hidden"),
                ("wxid_tag_hidden", 1, 0, "tag", 100, "wxid_tag_hidden"),
                ("team_work@chatroom", 2, 0, "group", 100, "wxid_test_group_member_tag"),
            ],
        )
        db.commit()

    with contextlib.closing(sqlite3.connect(db_dir / "message" / "message_0.db")) as db:
        db.execute(
            "CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);"
        )
        db.executemany(
            "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(?, ?, ?);",
            [
                (1, "wxid_visible", 0),
                (2, "wxid_remark_hidden", 0),
                (3, "wxid_tag_hidden", 0),
                (4, "wxid_test_group_member_tag", 0),
                (5, "team_work@chatroom", 1),
            ],
        )
        for username, sender_id in (
            ("wxid_visible", 1),
            ("wxid_remark_hidden", 2),
            ("wxid_tag_hidden", 3),
            ("team_work@chatroom", 4),
        ):
            table_name = md5_table(username)
            _create_message_table(db, table_name)
            db.execute(
                f"""
                INSERT INTO "{table_name}"(
                    local_id, server_id, local_type, sort_seq, real_sender_id,
                    create_time, status, source, message_content
                ) VALUES(1, 100, 1, 100, ?, 100, 2, '', 'seed');
                """,
                (sender_id,),
            )
        db.commit()

    return HistoryReader(db_dir)


def _insert_real_message(
    reader: HistoryReader,
    username: str,
    *,
    sender_id: int,
    local_id: int,
    server_id: int,
    create_time: int,
    content: str,
    last_timestamp: Optional[int] = None,
) -> None:
    table_name = md5_table(username)
    with contextlib.closing(sqlite3.connect(reader.msg_dir / "message_0.db")) as db:
        db.execute(
            f"""
            INSERT INTO "{table_name}"(
                local_id, server_id, local_type, sort_seq, real_sender_id,
                create_time, status, source, message_content
            ) VALUES(?, ?, 1, ?, ?, ?, 2, '', ?);
            """,
            (local_id, server_id, create_time, sender_id, create_time, content),
        )
        db.commit()
    if last_timestamp is not None:
        with contextlib.closing(sqlite3.connect(reader.session_db)) as db:
            db.execute(
                "UPDATE SessionTable SET last_timestamp = ? WHERE username = ?;",
                (last_timestamp, username),
            )
            db.commit()
    reader.refresh()


def _dispatcher(
    tmp_path: Path,
    reader: _FakeReader,
    requests: List[urllib.request.Request],
    *,
    statuses: Optional[List[int]] = None,
    **kwargs: Any,
) -> MessageWebhookDispatcher:
    responses = list(statuses or [204])

    def transport(request: urllib.request.Request, _timeout: float) -> int:
        requests.append(request)
        return responses.pop(0) if len(responses) > 1 else responses[0]

    return MessageWebhookDispatcher(
        reader,
        "https://hooks.example.test/wechat",
        wxid="wxid_self",
        state_path=tmp_path / "webhook-state.json",
        transport=transport,
        **kwargs,
    )


def _payload(request: urllib.request.Request) -> Dict[str, Any]:
    assert request.data is not None
    return json.loads(request.data.decode("utf-8"))


def test_message_webhook_seeds_then_delivers_json_and_signature(tmp_path: Path) -> None:
    reader = _FakeReader(
        [{"username": "wxid_alice", "display_name": "Alice", "is_group": False, "last_timestamp": 100}],
        {"wxid_alice": [_message(1, 1001, 100, "old message")]},
    )
    requests: List[urllib.request.Request] = []
    dispatcher = _dispatcher(
        tmp_path,
        reader,
        requests,
        token="hook-token",
        secret="hook-secret",
    )

    seeded = dispatcher.poll_once()
    assert seeded["seeded"] is True
    assert requests == []

    reader.add_message(
        "wxid_alice",
        _message(2, 1002, 200, "hello webhook"),
        last_timestamp=200,
    )
    result = dispatcher.poll_once()
    assert result["delivered"] == 1
    assert len(requests) == 1

    request = requests[0]
    payload = _payload(request)
    assert payload["schema"] == "wechat.core.message-webhook.v1"
    assert payload["event"] == "message.created"
    assert payload["account"]["wxid"] == "wxid_self"
    assert payload["message"]["session"] == "wxid_alice"
    assert payload["message"]["sender"] == "Alice"
    assert payload["message"]["content"] == "hello webhook"
    assert payload["message"]["content_kind"] == "text"
    assert "raw_content" not in payload["message"]

    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["authorization"] == "Bearer hook-token"
    assert headers["x-wechat-webhook-event"] == "message.created"
    assert headers["x-wechat-webhook-delivery"] == payload["event_id"]
    timestamp = headers["x-wechat-webhook-timestamp"]
    expected = hmac.new(
        b"hook-secret",
        timestamp.encode("utf-8") + b"." + request.data,
        hashlib.sha256,
    ).hexdigest()
    assert headers["x-wechat-webhook-signature"] == f"sha256={expected}"

    # A durable cursor means a second poll does not replay the already delivered message.
    again = dispatcher.poll_once()
    assert again["delivered"] == 0
    assert len(requests) == 1


def test_message_webhook_includes_structured_mini_program(tmp_path: Path) -> None:
    reader = _FakeReader(
        [{"username": "wxid_alice", "display_name": "Alice", "is_group": False, "last_timestamp": 100}],
        {"wxid_alice": []},
    )
    requests: List[urllib.request.Request] = []
    dispatcher = _dispatcher(tmp_path, reader, requests, include_raw_content=True)
    dispatcher.poll_once()

    mini_xml = (
        "<msg><appmsg><title>Order Status</title><des>Track delivery</des><type>33</type>"
        "<weappinfo><sourcedisplayname>ShopApp</sourcedisplayname><appid>wx123456</appid>"
        "<username>gh_shop</username><pagepath>pages/order?id=42&amp;token=SECRET</pagepath>"
        "</weappinfo></appmsg></msg>"
    )
    reader.add_message(
        "wxid_alice",
        _message(3, 1003, 300, mini_xml, msg_type=49),
        last_timestamp=300,
    )

    result = dispatcher.poll_once()
    assert result["delivered"] == 1
    payload = _payload(requests[0])
    message = payload["message"]
    assert message["content_kind"] == "mini_program"
    assert message["is_mini_program"] is True
    assert message["mini_program"] == {
        "title": "Order Status",
        "description": "Track delivery",
        "app_name": "ShopApp",
        "appid": "wx123456",
        "username": "gh_shop",
        "page_path": "pages/order?id=42",
    }
    assert message["content"] == "[小程序:ShopApp] Order Status"
    assert "Order Status" in message["raw_content"]
    assert "SECRET" not in json.dumps(message["mini_program"])


def test_message_webhook_respects_privacy_self_filter_and_failure_retry(tmp_path: Path) -> None:
    reader = _FakeReader(
        [
            {"username": "wxid_alice", "display_name": "Alice", "is_group": False, "last_timestamp": 100},
            {"username": "wxid_hidden", "display_name": "Hidden", "is_group": False, "last_timestamp": 100},
        ],
        {
            "wxid_alice": [_message(1, 1001, 100, "seed alice")],
            "wxid_hidden": [_message(1, 2001, 100, "seed hidden")],
        },
    )
    requests: List[urllib.request.Request] = []
    dispatcher = _dispatcher(
        tmp_path,
        reader,
        requests,
        statuses=[500, 204],
        include_self=False,
        retry_backoff_seconds=0.0,
        privacy_policy=PrivacyPolicy(excluded_contacts=("wxid_hidden",)),
    )
    dispatcher.poll_once()

    reader.add_message(
        "wxid_self",
        _message(1, 3001, 200, "outgoing"),
        last_timestamp=100,
    )
    reader.chats.append(
        {"username": "wxid_self", "display_name": "Me", "is_group": False, "last_timestamp": 300}
    )
    reader.add_message(
        "wxid_hidden",
        _message(2, 2002, 250, "must stay private"),
        last_timestamp=250,
    )
    reader.add_message(
        "wxid_alice",
        _message(2, 1002, 300, "incoming retry"),
        last_timestamp=300,
    )

    first = dispatcher.poll_once()
    assert first["failed"] == 1
    assert first["delivered"] == 0
    assert first["skipped"] >= 1

    second = dispatcher.poll_once()
    assert second["failed"] == 0
    assert second["delivered"] == 1
    assert len(requests) == 2
    first_payload = _payload(requests[0])
    retry_payload = _payload(requests[1])
    assert first_payload["event_id"] == retry_payload["event_id"]
    assert retry_payload["message"]["content"] == "incoming retry"
    assert all("must stay private" not in json.dumps(_payload(r)) for r in requests)
    assert all(_payload(r)["message"]["content"] != "outgoing" for r in requests)


def test_message_webhook_retries_with_exponential_backoff_then_dead_letters(
    tmp_path: Path,
) -> None:
    reader = _FakeReader(
        [{"username": "wxid_alice", "display_name": "Alice", "is_group": False, "last_timestamp": 100}],
        {"wxid_alice": []},
    )
    requests: List[urllib.request.Request] = []
    clock = _Clock(1000.0)
    dead_letter_path = tmp_path / "dead-letter.jsonl"
    dispatcher = _dispatcher(
        tmp_path,
        reader,
        requests,
        statuses=[500, 500, 500, 204],
        max_attempts=3,
        retry_backoff_seconds=10.0,
        retry_backoff_max_seconds=25.0,
        dead_letter_path=dead_letter_path,
        clock=clock,
    )
    dispatcher.poll_once()

    reader.add_message(
        "wxid_alice",
        _message(1, 5001, 200, "eventually dead"),
        last_timestamp=200,
    )

    first = dispatcher.poll_once()
    assert first["failed"] == 1
    assert first["dead_lettered"] == 0
    assert len(requests) == 1
    state_path = tmp_path / "webhook-state.json"
    state_after_first = json.loads(state_path.read_text(encoding="utf-8"))
    assert len(state_after_first["retries"]) == 1
    event_id = next(iter(state_after_first["retries"]))
    assert json.loads(state_path.read_text(encoding="utf-8"))["retries"][event_id][
        "next_attempt_at"
    ] == 1010.0

    clock.value = 1009.9
    waiting = dispatcher.poll_once()
    assert waiting["retry_waiting"] == 1
    assert waiting["failed"] == 0
    assert len(requests) == 1

    clock.value = 1010.0
    second = dispatcher.poll_once()
    assert second["failed"] == 1
    assert len(requests) == 2
    retry_state = json.loads(state_path.read_text(encoding="utf-8"))["retries"][event_id]
    assert retry_state["attempts"] == 2
    assert retry_state["next_attempt_at"] == 1030.0

    clock.value = 1029.9
    assert dispatcher.poll_once()["retry_waiting"] == 1
    assert len(requests) == 2

    clock.value = 1030.0
    third = dispatcher.poll_once()
    assert third["failed"] == 1
    assert third["dead_lettered"] == 1
    assert len(requests) == 3
    assert dead_letter_path.is_file()
    assert stat.S_IMODE(dead_letter_path.stat().st_mode) == 0o600
    records = [
        json.loads(line)
        for line in dead_letter_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(records) == 1
    record = records[0]
    assert record["schema"] == "wechat.core.message-webhook-dead-letter.v1"
    assert record["event_id"] == event_id
    assert record["attempts"] == 3
    assert record["last_error"] == "http_500"
    assert record["payload"]["message"]["content"] == "eventually dead"

    state_after_dlq = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_after_dlq["retries"] == {}
    assert state_after_dlq["cursors"]["wxid_alice"]["create_time"] == 200

    reader.add_message(
        "wxid_alice",
        _message(2, 5002, 300, "next message is not blocked"),
        last_timestamp=300,
    )
    delivered = dispatcher.poll_once()
    assert delivered["delivered"] == 1
    assert len(requests) == 4
    assert _payload(requests[-1])["message"]["content"] == "next message is not blocked"


def test_message_webhook_real_reader_filters_hidden_nickname_and_tag(
    tmp_path: Path,
) -> None:
    reader = _make_real_reader(tmp_path)
    requests: List[urllib.request.Request] = []
    dispatcher = _dispatcher(
        tmp_path,
        reader,
        requests,
        privacy_policy=PrivacyPolicy(
            excluded_contacts=("Nickname",),
            excluded_tags=("private",),
        ),
    )
    try:
        dispatcher.poll_once()
        _insert_real_message(
            reader,
            "wxid_visible",
            sender_id=1,
            local_id=2,
            server_id=200,
            create_time=200,
            content="visible contact",
            last_timestamp=200,
        )
        _insert_real_message(
            reader,
            "wxid_remark_hidden",
            sender_id=2,
            local_id=2,
            server_id=201,
            create_time=201,
            content="hidden nickname",
            last_timestamp=201,
        )
        _insert_real_message(
            reader,
            "wxid_tag_hidden",
            sender_id=3,
            local_id=2,
            server_id=202,
            create_time=202,
            content="hidden tag",
            last_timestamp=202,
        )

        result = dispatcher.poll_once()

        assert result["delivered"] == 1
        assert result["skipped"] == 2
        assert len(requests) == 1
        assert _payload(requests[0])["message"]["content"] == "visible contact"
    finally:
        reader.close()


def test_message_webhook_real_reader_filters_group_sender_by_tag(
    tmp_path: Path,
) -> None:
    reader = _make_real_reader(tmp_path)
    requests: List[urllib.request.Request] = []
    dispatcher = _dispatcher(
        tmp_path,
        reader,
        requests,
        privacy_policy=PrivacyPolicy(excluded_tags=("private",)),
    )
    try:
        dispatcher.poll_once()
        _insert_real_message(
            reader,
            "team_work@chatroom",
            sender_id=1,
            local_id=2,
            server_id=300,
            create_time=300,
            content="visible group sender",
            last_timestamp=300,
        )
        _insert_real_message(
            reader,
            "team_work@chatroom",
            sender_id=4,
            local_id=3,
            server_id=301,
            create_time=301,
            content="hidden group sender",
            last_timestamp=301,
        )

        result = dispatcher.poll_once()

        assert result["delivered"] == 1
        assert result["skipped"] == 1
        assert len(requests) == 1
        assert _payload(requests[0])["message"]["content"] == "visible group sender"
    finally:
        reader.close()


def test_message_webhook_fails_closed_when_privacy_metadata_is_unavailable(
    tmp_path: Path,
) -> None:
    reader = _make_real_reader(tmp_path)
    requests: List[urllib.request.Request] = []
    dispatcher = _dispatcher(
        tmp_path,
        reader,
        requests,
        privacy_policy=PrivacyPolicy(excluded_tags=("private",)),
    )
    try:
        dispatcher.poll_once()
        _insert_real_message(
            reader,
            "wxid_visible",
            sender_id=1,
            local_id=2,
            server_id=400,
            create_time=400,
            content="must not leak",
            last_timestamp=400,
        )
        state_path = tmp_path / "webhook-state.json"
        state_before = state_path.read_text(encoding="utf-8")

        with patch.object(
            reader.sender, "snapshot_contacts", side_effect=RuntimeError("boom")
        ):
            with pytest.raises(PrivacyMetadataError):
                dispatcher.poll_once()

        assert requests == []
        assert state_path.read_text(encoding="utf-8") == state_before
    finally:
        reader.close()


def test_message_webhook_compares_full_cursor_for_same_timestamp(
    tmp_path: Path,
) -> None:
    reader = _make_real_reader(tmp_path)
    requests: List[urllib.request.Request] = []
    clock = _Clock(1000.0)
    dispatcher = _dispatcher(tmp_path, reader, requests, clock=clock)
    try:
        dispatcher.poll_once()
        _insert_real_message(
            reader,
            "wxid_visible",
            sender_id=1,
            local_id=2,
            server_id=501,
            create_time=100,
            content="same timestamp newer local id",
            last_timestamp=100,
        )
        clock.value = 1010.0

        result = dispatcher.poll_once()

        assert result["delivered"] == 1
        assert len(requests) == 1
        assert _payload(requests[0])["message"]["local_id"] == 2
    finally:
        reader.close()


def test_webhook_configuration_nested_and_redacted(tmp_path: Path) -> None:
    db_dir = tmp_path / "wxid_test" / "db_storage"
    db_dir.mkdir(parents=True)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "wxid": "wxid_test",
                "db_dir": str(db_dir),
                "keys_file": str(tmp_path / "keys.json"),
                "decrypted_dir": str(tmp_path / "decrypted"),
                "webhook": {
                    "url": "https://hooks.example.test/messages?channel=ops",
                    "token": "secret-token",
                    "secret": "signing-secret",
                    "timeout_seconds": 7.5,
                    "include_self": False,
                    "include_raw_content": True,
                    "max_attempts": 7,
                    "retry_backoff_seconds": 1.5,
                    "retry_backoff_max_seconds": 30.0,
                    "dead_letter_path": str(tmp_path / "dead-letter.jsonl"),
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(config_file=cfg_path)
    assert cfg.webhook_url == "https://hooks.example.test/messages?channel=ops"
    assert cfg.webhook_token == "secret-token"
    assert cfg.webhook_secret == "signing-secret"
    assert cfg.webhook_timeout_seconds == 7.5
    assert cfg.webhook_include_self is False
    assert cfg.webhook_include_raw_content is True
    assert cfg.webhook_max_attempts == 7
    assert cfg.webhook_retry_backoff_seconds == 1.5
    assert cfg.webhook_retry_backoff_max_seconds == 30.0
    assert cfg.webhook_dead_letter_path == tmp_path / "dead-letter.jsonl"

    serialized = json.dumps(cfg.to_dict())
    assert "secret-token" not in serialized
    assert "signing-secret" not in serialized
    assert cfg.to_dict()["webhook_configured"] is True
    assert cfg.to_dict()["webhook_token_configured"] is True
    assert cfg.to_dict()["webhook_secret_configured"] is True
    assert cfg.to_dict()["webhook_max_attempts"] == 7
    assert cfg.to_dict()["webhook_retry_backoff_seconds"] == 1.5
    assert cfg.to_dict()["webhook_dead_letter_path"] == str(tmp_path / "dead-letter.jsonl")

    defaults_path = tmp_path / "defaults.json"
    defaults_path.write_text(
        json.dumps(
            {
                "wxid": "wxid_test",
                "db_dir": str(db_dir),
                "keys_file": str(tmp_path / "keys.json"),
                "decrypted_dir": str(tmp_path / "default-decrypted"),
            }
        ),
        encoding="utf-8",
    )
    defaults = load_config(config_file=defaults_path)
    assert defaults.webhook_max_attempts == 5
    assert defaults.webhook_retry_backoff_seconds == 2.0
    assert defaults.webhook_retry_backoff_max_seconds == 60.0
    assert defaults.webhook_dead_letter_path is None


def test_webhook_configuration_ignores_unrelated_root_keys(tmp_path: Path) -> None:
    db_dir = tmp_path / "wxid_test" / "db_storage"
    db_dir.mkdir(parents=True)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "wxid": "wxid_test",
                "db_dir": str(db_dir),
                "keys_file": str(tmp_path / "keys.json"),
                "decrypted_dir": str(tmp_path / "decrypted"),
                "url": "https://hooks.example.test/unrelated",
                "token": "unrelated-token",
                "secret": "unrelated-secret",
                "timeout_seconds": 1.0,
                "max_attempts": 1,
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(config_file=cfg_path)

    assert cfg.webhook_url is None
    assert cfg.webhook_token is None
    assert cfg.webhook_secret is None
    assert cfg.webhook_timeout_seconds == 10.0
    assert cfg.webhook_max_attempts == 5
    assert MessageWebhookDispatcher.from_config(object(), cfg) is None

    prefixed_path = tmp_path / "prefixed.json"
    prefixed_path.write_text(
        json.dumps(
            {
                "wxid": "wxid_test",
                "db_dir": str(db_dir),
                "keys_file": str(tmp_path / "keys.json"),
                "decrypted_dir": str(tmp_path / "decrypted"),
                "webhook_url": "https://hooks.example.test/root",
                "webhook_token": "root-token",
                "webhook_secret": "root-secret",
            }
        ),
        encoding="utf-8",
    )
    prefixed = load_config(config_file=prefixed_path)
    assert prefixed.webhook_url == "https://hooks.example.test/root"
    assert prefixed.webhook_token == "root-token"
    assert prefixed.webhook_secret == "root-secret"


def test_mini_program_formatter_supports_type_44_and_weappinfo() -> None:
    formatted = format_message_for_agent(
        "<msg><appmsg><title>Coupon</title><type>44</type>"
        "<weappinfo><sourcedisplayname>Coupon App</sourcedisplayname>"
        "<appid>wx-app</appid><pagepath>pages/coupon?token=x</pagepath>"
        "</weappinfo></appmsg></msg>",
        49,
    )
    assert formatted["kind"] == "mini_program"
    assert formatted["text"] == "[小程序:Coupon App] Coupon"
    assert formatted["mini_program"]["appid"] == "wx-app"
    assert formatted["mini_program"]["page_path"] == "pages/coupon"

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

"""Group notices have no sender, so the hide list must read their participants."""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.config import load_config
from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy import PrivacyPolicy

ROOM = "synthetic_room@chatroom"
META = {
    ROOM: {"username": ROOM, "display_name": "Room", "is_group": True},
    "wxid_hidden": {"username": "wxid_hidden", "nick_name": "Same Name", "group_aliases": [(ROOM, "Card Name")]},
    "wxid_twin": {"username": "wxid_twin", "nick_name": "Same Name", "remark": "Twin"},
    "wxid_alice": {"username": "wxid_alice", "nick_name": "Alice"},
    "wxid_short": {"username": "wxid_short", "nick_name": "Name"},
}


def _pat(actor: str, target: str, title: str) -> tuple[int, int, str]:
    return 49, 62, (
        f"<msg><appmsg><title>{title}</title><type>62</type><patinfo><fromusername>{actor}</fromusername>"
        f"<chatusername>{ROOM}</chatusername><pattedusername>{target}</pattedusername>"
        f"<template>${{{actor}}} 拍了拍 ${{{target}}}</template></patinfo></appmsg></msg>"
    )


def _joined(uid: str, name: str) -> tuple[int, int, str]:
    return 10000, 0, (
        '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template><template>"$names$"加入了群聊</template>'
        f"<link_list><link><memberlist><member><username>{uid}</username><nickname>{name}</nickname></member>"
        "</memberlist></link></link_list></content_template></sysmsgtemplate></sysmsg>"
    )


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize(
    ("notice", "visible"),
    [
        (_pat("wxid_hidden", "wxid_alice", '"Same Name" 拍了拍 "Alice"'), False),
        (_pat("wxid_alice", "wxid_hidden", '"Alice" 拍了拍 "Same Name"'), False),
        (_pat("wxid_twin", "wxid_alice", '"Same Name" 拍了拍 "Alice"'), True),
        (_joined("wxid_hidden", "Same Name"), False),
        (_joined("wxid_twin", "Same Name"), True),
        ((10000, 0, '"Card Name" 拍了拍 "Alice"'), False),
        ((10000, 0, '"Alice"邀请"Same Name"加入了群聊'), False),
        ((10000, 0, "你通过扫描二维码加入群聊，群聊参与人还有：Alice、Same Name、Bob"), False),
        ((10000, 0, "You joined a group chat with members: Alice, Same Name"), False),
        ((10000, 0, "你加入了群聊，群聊参与人还有：Alice、Bob"), True),
        ((10000, 0, '"Alice"修改群名为“Same Name”'), True),
        ((10000, 0, '"Alice"邀请"<_wc_custom_link_ href="x">Same Name</_wc_custom_link_>"加入了群聊'), False),
        ((10000, 0, 'Same Name支付了Alice发起的<_wc_custom_link_ href="x">群收款</_wc_custom_link_>'), False),
        ((10000, 0, 'Bob参与了Same Name发起的<_wc_custom_link_ href="x">礼物抽奖</_wc_custom_link_>'), False),
        (_joined("", "Same Name"), False),
        (_joined("wxid_unknown", "Same Name"), False),
        (_pat("wxid_unknown", "wxid_alice", "Same Name 拍了拍 Alice"), False),
        (_pat("wxid_twin", "wxid_unknown", '"Same Name" 拍了拍 "Bob"'), True),
        ((49, 0, _pat("wxid_hidden", "wxid_alice", "")[2]), False),
        ((10000, 0, "收到红包，请在手机上查看"), True),
        (_pat("wxid_twin", "wxid_unknown", '"Same Name" 拍了拍 "Same Name"'), False),
        (_pat("wxid_alice", "wxid_unknown", "Alice 拍了拍 Same Name"), False),
        ((10000, 0, "Alice tickled Same Name"), False),
        ((10000, 0, 'Alice invited <_wc_custom_link_ href="x">Same Name</_wc_custom_link_> to join'), False),
        ((10000, 0, '"Alice"邀请"Bob、Same Name"加入了群聊'), False),
        ((10000, 0, "Alice tickled Same Namesake"), True),
        ((49, 0, '<msg><appmsg><type>62</type><des>"Same Name" 拍了拍 "Alice"</des></appmsg></msg>'), False),
        ((10000, 0, '"Alice"修改了群名为“Same Name”'), True),
        ((10000, 0, 'Alice changed group name to "Same Name"'), True),
        (_pat("wxid_unknown", "wxid_twin", '"Same Name" 拍了拍 "Twin"'), False),
        (_pat("wxid_unknown", "wxid_short", "Same Name 拍了拍 Name"), False),
        (_pat("wxid_short", "wxid_unknown", "Name 拍了拍 Same Name"), False),
        (_pat("wxid_unknown", "wxid_twin", '"Same Name" 拍了拍你'), False),
        (_pat("wxid_twin", "wxid_unknown", '你拍了拍"Same Name"'), False),
        (_pat("wxid_unknown", "wxid_twin", '"Same Name" tickled you'), False),
        (_pat("wxid_alice", "wxid_twin", '"Alice" 拍了拍你'), True),
        ((1, 0, 'The log has <patinfo> and "Same Name"'), True),
    ],
)
def test_group_notice_follows_its_participants(notice, visible: bool, compact: bool):
    base_type, sub_type, content = notice
    if compact:
        content = format_message_for_agent(content, base_type, sub_type)["text"]
    row = {"session": ROOM, "type": base_type, "sub_type": sub_type, "sender_wxid": "", "content": content}

    assert (PrivacyPolicy(excluded_contacts=("wxid_hidden",)).filter_message(row, META) is not None) is visible
    assert PrivacyPolicy().filter_message(row, META) == row


@pytest.mark.parametrize(
    ("hidden", "text", "visible"),
    [
        ("云", "云支付了Alice发起的群收款", False),
        ("云", "Alice 拍了拍 云", False),
        ("云", "你邀请云加入了群聊", False),
        ("云", '"Alice"邀请"Bob、云"加入了群聊', False),
        ("云", "你邀请白云加入了群聊", True),
        ("A", "A tickled Bob", False),
        ("A", "Bob invited A to join", False),
        ("A", "You joined a group chat with members: Bob, Carol", True),
        ("A", "You joined a group chat with members: Bob, A", False),
        ("A", "Bob pinned a message", True),
        ("群聊", '"Alice"邀请"Bob"加入了群聊', True),
        ("群聊", '"Alice"邀请"群聊"加入了群聊', False),
        ("、", "群聊参与人还有:Alice、Bob", True),
        ("大Alice", "大Alice 拍了拍 Alice", False),
        ("Alice", "Alice 拍了拍 大Alice", False),
    ],
)
def test_short_or_common_name_is_not_found_in_fixed_text(hidden: str, text: str, visible: bool):
    row = {"session": ROOM, "type": 10000, "sender_wxid": "", "content": text}
    assert (PrivacyPolicy(excluded_contacts=(hidden,)).filter_message(row, META) is not None) is visible


HIDDEN_NOTICE = (10000, '"Hidden Person" joined')


def _store(tmp_path, monkeypatch, rows):
    """Write one group chat and return a config that hides a member."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHATVAULT_MCP_AUTO_SYNC", "0")
    for name in ("contact", "session", "message"):
        (tmp_path / name).mkdir()
    with closing(sqlite3.connect(tmp_path / "contact/contact.db")) as db, db:
        db.execute("CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT)")
        db.executemany("INSERT INTO contact VALUES(?, ?, '', '', ?)", [
            (1, ROOM, "Room"), (2, "wxid_hidden", "Hidden Person"), (3, "wxid_alice", "Alice")])
    with closing(sqlite3.connect(tmp_path / "session/session.db")) as db, db:
        db.execute("CREATE TABLE SessionTable(username TEXT, summary TEXT, last_timestamp INT, unread_count INT)")
        db.execute("INSERT INTO SessionTable VALUES(?, '', 9, 0)", (ROOM,))
    with closing(sqlite3.connect(tmp_path / "message/message_0.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INT)")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0)")
        table = md5_table(ROOM)
        db.execute(
            f"CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT,"
            " real_sender_id INT, create_time INT, status INT, source TEXT, message_content TEXT, compress_content TEXT, WCDB_CT_message_content INT)"
        )
        db.executemany(f"INSERT INTO {table} VALUES(?, ?, ?, ?, ?, ?, 0, NULL, ?, NULL, 0)", [
            (i, 10 + i, base_type, i, int(base_type == 1), i, text) for i, (base_type, text) in enumerate(rows, 1)])

    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "db_dir": str(tmp_path / "raw"), "decrypted_dir": str(tmp_path), "keys_file": str(tmp_path / "keys.json"),
        "wxid": "wxid_self", "excluded_contacts": ["wxid_hidden"],
    }), encoding="utf-8")
    return config


def test_notice_stays_hidden_in_index_search_context_and_cli_find(tmp_path, monkeypatch):
    config = _store(tmp_path, monkeypatch, [(1, "joined the club"), *[HIDDEN_NOTICE] * 7])
    with HistoryReader(tmp_path) as reader:
        MultimodalIndex(tmp_path).index_chats(reader)
        server = create_mcp_server(config=load_config(config), reader=reader, core_only=True)
        found = server.call_tool_sync("wechat_core_search_all", {"query": "joined", "include_index": True})
        near = server.call_tool_sync(
            "wechat_core_context", {"session": ROOM, "around_time": 8, "before": 0, "after": 0})
    assert [hit["text"] for hit in found["index_results"]] == ["joined the club"]
    assert (near["found"], near["count"], near["anchor_server_id"]) == (False, 0, None)
    result = CliRunner().invoke(main, ["find", "joined", "--limit", "1", "--json", "-c", str(config)])
    assert [hit["content"] for hit in json.loads(result.output)["chats"]] == ["joined the club"]
    result = CliRunner().invoke(main, ["find", "joined", "--limit", "0", "--json", "-c", str(config)])
    assert json.loads(result.output)["chats"] == []


def test_timeline_query_reaches_matches_beyond_one_scan(tmp_path, monkeypatch):
    rows = [(1, "joined first"), *[(1, "other")] * 4998, (1, "joined later"), HIDDEN_NOTICE]
    config = _store(tmp_path, monkeypatch, rows)
    found, cursor = [], None
    with HistoryReader(tmp_path) as reader:
        server = create_mcp_server(config=load_config(config), reader=reader, core_only=True)
        while True:
            page = server.call_tool_sync("wechat_core_timeline", {"query": "joined", "limit": 1, "cursor": cursor})
            found += [message["content"] for message in page["messages"]]
            cursor = page["next_cursor"]
            if not page["has_more"]:
                break
    assert found == ["joined later", "joined first"]

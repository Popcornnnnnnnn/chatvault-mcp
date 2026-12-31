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

"""Tests for biz_message_*.db mounting, sync classification, search, and mmreader formatting."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import shutil
import sqlite3

from click.testing import CliRunner
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main
from chatvault_mcp.config import Config
from chatvault_mcp.crypto.sync import DatabaseCatalog, DatabaseCategory, SyncManager
from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.relationships import RelationshipAnalyzer
from chatvault_mcp.db.shards import ShardManager, md5_table
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.env import include_biz_messages
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.mcp.spotlighting import apply_spotlighting
from chatvault_mcp.privacy import PrivacyPolicy, redact_message
from chatvault_mcp.privacy_scope import SessionMetaIndex, scoped_history_stats
from chatvault_mcp.reports.exporters import export_obsidian_markdown
from tests.conftest import TEST_API_TOKEN, authenticated_api_client


_PAY_TEMPLATE_XML = """<msg>
<appmsg appid="" sdkver="0">
  <title>Payment Receipt</title>
  <des>Amount ¥18.50</des>
  <type>5</type>
  <url>https://payapp.weixin.qq.com/receipt?token=SECRET_TOK</url>
  <mmreader>
    <template_header>
      <title>Payment Receipt</title>
      <display_name>Pay Service</display_name>
      <first_data>Payment completed</first_data>
      <pub_time>1733300000</pub_time>
    </template_header>
    <template_detail>
      <line_content>
        <topline>
          <key><word>Amount</word></key>
          <value><word>¥18.50</word></value>
        </topline>
        <lines>
          <line>
            <key><word>Method</word></key>
            <value><word>Wallet</word></value>
          </line>
          <line>
            <key><word>Merchant</word></key>
            <value><word>Demo Print Shop</word></value>
          </line>
          <line>
            <key><word>Status</word></key>
            <value><word>Paid</word></value>
          </line>
        </lines>
      </line_content>
      <opitems>
        <opitem>
          <word>View Receipt</word>
          <hint_word>Digital slip</hint_word>
          <url>https://pay.weixin.qq.com/bill?id=123&amp;authkey=HIDE_ME</url>
          <weapp_username>gh_demo_mini@app</weapp_username>
          <weapp_path>pages/bill/detail?secret=drop_me</weapp_path>
        </opitem>
      </opitems>
    </template_detail>
  </mmreader>
</appmsg>
</msg>"""


_MULTI_ARTICLE_XML = """<msg>
<appmsg appid="" sdkver="0">
  <title>Weekly Digest #1</title>
  <type>5</type>
  <mmreader>
    <category type="20" count="3">
      <item>
        <title>Weekly Digest #1</title>
        <url>https://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=100&amp;idx=1&amp;sn=abc&amp;chksm=DROP&amp;pass_ticket=SECRET</url>
        <digest>First summary</digest>
        <author>Editor A</author>
        <pub_time>1733300100</pub_time>
      </item>
      <item>
        <title>Deep Dive Article #2</title>
        <url>https://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=100&amp;idx=2&amp;sn=def&amp;chksm=DROP2</url>
        <digest>Second summary</digest>
      </item>
      <item>
        <title>Event Preview #3</title>
        <url>https://example.org/events?id=7&amp;token=LEAK</url>
      </item>
    </category>
  </mmreader>
</appmsg>
</msg>"""


_COMBINED_TEMPLATE_ARTICLE_XML = """<msg>
<appmsg appid="" sdkver="0">
  <title>Weekly Digest #1</title>
  <des>Top stories</des>
  <type>5</type>
  <mmreader>
    <template_header>
      <title>Weekly Digest #1</title>
      <display_name>Tech Weekly</display_name>
      <first_data>Top stories</first_data>
      <pub_time>1733300100</pub_time>
    </template_header>
    <template_detail>
      <line_content>
        <topline>
          <key><word>Issue</word></key>
          <value><word>#1</word></value>
        </topline>
        <lines>
          <line>
            <key><word>Merchant</word></key>
            <value><word>Demo Print Shop</word></value>
          </line>
        </lines>
      </line_content>
    </template_detail>
    <category type="20" count="2">
      <item>
        <title>Combined Story Alpha</title>
        <url>https://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=200&amp;idx=1&amp;sn=abc&amp;chksm=DROP&amp;pass_ticket=SECRET</url>
        <digest>Alpha summary</digest>
        <author>Editor A</author>
        <pub_time>1733300100</pub_time>
      </item>
      <item>
        <title>Combined Story Beta</title>
        <url>https://example.org/beta?token=LEAK</url>
        <digest>Beta summary</digest>
      </item>
    </category>
  </mmreader>
</appmsg>
</msg>"""


_COMBINED_SINGLE_ARTICLE_XML = """<msg>
<appmsg appid="" sdkver="0">
  <title>Single Story</title>
  <des>Single summary</des>
  <type>5</type>
  <mmreader>
    <template_header>
      <title>Single Story</title>
      <display_name>Tech Weekly</display_name>
      <first_data>One story</first_data>
    </template_header>
    <template_detail>
      <text_content>Read the single story</text_content>
    </template_detail>
    <category type="20" count="1">
      <item>
        <title>Single Combined Story</title>
        <url>https://mp.weixin.qq.com/s?__biz=MzA1&amp;mid=201&amp;idx=1&amp;sn=single&amp;chksm=DROP2&amp;pass_ticket=SECRET</url>
        <digest>Single digest</digest>
        <author>Editor B</author>
      </item>
    </category>
  </mmreader>
</appmsg>
</msg>"""


_COMBINED_MINI_PROGRAM_XML = """<msg>
<appmsg appid="" sdkver="0">
  <title>Card Title</title>
  <des>Mini program notice</des>
  <type>33</type>
  <weappinfo>
    <appid>wx_demo_appid</appid>
    <username>gh_demo_app@app</username>
    <sourcedisplayname>Demo Mini</sourcedisplayname>
    <pagepath>pages/mini/detail?token=LEAK</pagepath>
  </weappinfo>
  <mmreader>
    <template_header>
      <title>Card Title</title>
      <display_name>Pay Service</display_name>
      <first_data>Open mini program</first_data>
    </template_header>
    <template_detail>
      <text_content>Open Demo Mini</text_content>
    </template_detail>
  </mmreader>
</appmsg>
</msg>"""


@pytest.fixture(autouse=True)
def isolate_biz_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", raising=False)
    monkeypatch.delenv("WECHAT_INCLUDE_BIZ_MESSAGES", raising=False)
    monkeypatch.setenv("CHATVAULT_MCP_AUTO_SYNC", "0")


@pytest.mark.parametrize("value", [None, "", "1", "true", "TRUE", "on", "yes", "unexpected"])
def test_include_biz_messages_defaults_enabled(value):
    env = {} if value is None else {"CHATVAULT_INCLUDE_BIZ_MESSAGES": value}
    assert include_biz_messages(env=env) is True


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "off", " no "])
def test_include_biz_messages_explicit_off(value):
    assert include_biz_messages(env={"CHATVAULT_INCLUDE_BIZ_MESSAGES": value}) is False


def test_include_biz_messages_legacy_alias_and_primary_override():
    assert include_biz_messages(env={"WECHAT_INCLUDE_BIZ_MESSAGES": "0"}) is False
    assert include_biz_messages(env={"WECHAT_INCLUDE_BIZ_MESSAGES": "1"}) is True
    assert include_biz_messages(
        env={"CHATVAULT_INCLUDE_BIZ_MESSAGES": "on", "WECHAT_INCLUDE_BIZ_MESSAGES": "0"}
    ) is True
    assert include_biz_messages(
        env={"CHATVAULT_INCLUDE_BIZ_MESSAGES": "off", "WECHAT_INCLUDE_BIZ_MESSAGES": "1"}
    ) is False


def _build_biz_env(tmp_path: Path) -> Path:
    db_root = tmp_path / "decrypted"
    msg_dir = db_root / "message"
    contact_dir = db_root / "contact"
    session_dir = db_root / "session"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    session_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute(
            "CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT UNIQUE, alias TEXT, remark TEXT, nick_name TEXT);"
        )
        db.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', '', 'Alice');")
        db.execute("INSERT INTO contact VALUES(2, 'gh_pay_demo', 'paydemo', '', 'Pay Service');")
        db.execute("INSERT INTO contact VALUES(3, 'gh_news_demo', '', '', 'Tech Weekly');")
        db.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as db, db:
        db.execute(
            "CREATE TABLE SessionTable(username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER, summary TEXT, last_timestamp INTEGER, last_msg_sender TEXT);"
        )
        db.execute("INSERT INTO SessionTable VALUES('wxid_alice', 1, 0, 'hi', 1733300200, 'wxid_alice');")
        db.execute("INSERT INTO SessionTable VALUES('gh_pay_demo', 0, 1, 'Payment Receipt', 1733300000, 'gh_pay_demo');")
        db.commit()

    t_alice = md5_table("wxid_alice")
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INTEGER);")
        db.execute("INSERT INTO TimeStamp VALUES(1733300200);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
        db.execute(
            f"""
            CREATE TABLE "{t_alice}"(
                local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, local_type INTEGER,
                sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, status INTEGER,
                source TEXT, message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INTEGER, WCDB_CT_source INTEGER
            );
            """
        )
        db.execute(
            f'INSERT INTO "{t_alice}" VALUES(1, 1001, 1, 1, 1, 1733300200, 2, "", "ordinary chat message", NULL, 0, 0);'
        )
        db.commit()

    t_pay = md5_table("gh_pay_demo")
    t_news = md5_table("gh_news_demo")
    with contextlib.closing(sqlite3.connect(msg_dir / "biz_message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INTEGER);")
        db.execute("INSERT INTO TimeStamp VALUES(1733300100);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'gh_pay_demo', 0);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(2, 'gh_news_demo', 0);")
        for tbl in (t_pay, t_news):
            db.execute(
                f"""
                CREATE TABLE "{tbl}"(
                    local_id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER, local_type INTEGER,
                    sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, status INTEGER,
                    source TEXT, message_content TEXT, compress_content TEXT,
                    WCDB_CT_message_content INTEGER, WCDB_CT_source INTEGER
                );
                """
            )
        lt_link = (5 << 32) | 49
        db.execute(
            f'INSERT INTO "{t_pay}" VALUES(1, 2001, ?, 1, 1, 1733300000, 2, "", ?, NULL, 0, 0);',
            (lt_link, _PAY_TEMPLATE_XML),
        )
        db.execute(
            f'INSERT INTO "{t_news}" VALUES(1, 3001, ?, 1, 2, 1733300100, 2, "", ?, NULL, 0, 0);',
            (lt_link, _MULTI_ARTICLE_XML),
        )
        db.commit()

    return db_root


def test_biz_shard_discovery_labels_and_sender_resolution(tmp_path: Path):
    db_root = _build_biz_env(tmp_path)
    sm = ShardManager(db_root / "message")
    try:
        discovered = [p.name for p in sm.discover_shards()]
        assert discovered == ["message_0.db", "biz_message_0.db"]
        assert sm.attached_labels() == ["main", "biz_0"]
    finally:
        sm.close()

    with HistoryReader(db_root) as reader:
        pay_msgs = reader.get_messages("gh_pay_demo", compact=True)
        assert pay_msgs["count"] == 1
        m = pay_msgs["messages"][0]
        assert m["shard"] == "biz_0"
        assert m["sender_wxid"] == "gh_pay_demo"
        assert m["sender"] == "Pay Service"
        assert m["content_kind"] == "template_card"
        assert "Demo Print Shop" in m["content"]
        assert "¥18.50" in m["content"]
        tf = m["template_fields"]
        assert tf["fields"]["Amount"] == "¥18.50"
        assert tf["fields"]["Merchant"] == "Demo Print Shop"
        assert tf["fields"]["Method"] == "Wallet"
        assert tf["actions"][0]["word"] == "View Receipt"
        assert "HIDE_ME" not in tf["actions"][0]["url"]
        assert "drop_me" not in tf["actions"][0]["weapp_path"]

        # Global search scans biz_message_0.db even for service accounts not in SessionTable
        hits_pay = reader.search_messages("Demo Print Shop", compact=True)
        assert len(hits_pay) == 1
        assert hits_pay[0]["session"] == "gh_pay_demo"
        assert hits_pay[0]["chat_name"] == "Pay Service"
        assert hits_pay[0]["shard"] == "biz_0"

        hits_news = reader.search_messages("Deep Dive Article", compact=True)
        assert len(hits_news) == 1
        assert hits_news[0]["session"] == "gh_news_demo"
        assert hits_news[0]["chat_name"] == "Tech Weekly"
        assert hits_news[0]["content_kind"] == "article_list"
        assert len(hits_news[0]["articles"]) == 3


def test_format_mmreader_template_and_multi_article():
    tpl = format_message_for_agent(_PAY_TEMPLATE_XML, 49, 5)
    assert tpl["kind"] == "template_card"
    assert tpl["title"] == "Payment Receipt"
    assert tpl["template_fields"]["header"]["display_name"] == "Pay Service"
    assert tpl["template_fields"]["topline"] == {"key": "Amount", "value": "¥18.50"}
    assert len(tpl["template_fields"]["lines"]) == 3
    assert "SECRET_TOK" not in tpl.get("url", "")
    assert "HIDE_ME" not in str(tpl)

    arts = format_message_for_agent(_MULTI_ARTICLE_XML, 49, 5)
    assert arts["kind"] == "article_list"
    assert len(arts["articles"]) == 3
    assert arts["articles"][0]["title"] == "Weekly Digest #1"
    assert "pass_ticket" not in arts["articles"][0]["url"]
    assert "chksm" not in arts["articles"][0]["url"]
    assert "__biz=MzA1" in arts["articles"][0]["url"]
    assert arts["articles"][1]["title"] == "Deep Dive Article #2"
    assert "token=LEAK" not in arts["articles"][2]["url"]
    assert "Deep Dive Article #2" in arts["text"]
    assert "Event Preview #3" in arts["text"]


@pytest.mark.parametrize("inner", [
    "",
    "<template_header/><template_detail/>",
    "<template_header><title> </title></template_header><template_detail><text_content/></template_detail>"
    "<category><item><title/></item></category>",
])
def test_empty_service_card_falls_back_to_sanitized_link(inner):
    xml = (
        "<msg><appmsg><type>5</type><title>Read more</title>"
        "<url>https://example.org/read?id=7&amp;pass_ticket=SECRET#fragment</url>"
        f"<mmreader>{inner}</mmreader></appmsg></msg>"
    )
    fmt = format_message_for_agent(xml, 49, 5, shard="biz_0")
    assert fmt["kind"] == "link"
    assert fmt["url"] == "https://example.org/read?id=7"
    assert "template_fields" not in fmt and "articles" not in fmt
    assert "SECRET" not in str(fmt)


def test_mmreader_article_entries_precede_template_nodes():
    multi = format_message_for_agent(_COMBINED_TEMPLATE_ARTICLE_XML, 49, 5, shard="biz_0")
    assert multi["kind"] == "article_list"
    assert "template_fields" not in multi
    assert [a["title"] for a in multi["articles"]] == [
        "Combined Story Alpha",
        "Combined Story Beta",
    ]
    assert multi["title"] == "Combined Story Alpha"
    assert multi["url"] == multi["articles"][0]["url"]
    assert "__biz=MzA1" in multi["articles"][0]["url"]
    assert "chksm" not in multi["articles"][0]["url"]
    assert "pass_ticket" not in multi["articles"][0]["url"]
    assert "token=LEAK" not in multi["articles"][1]["url"]
    assert "[图文 x2]" in multi["text"]
    assert "Combined Story Alpha" in multi["text"]
    assert "Combined Story Beta" in multi["text"]

    single = format_message_for_agent(_COMBINED_SINGLE_ARTICLE_XML, 49, 5, shard="biz_0")
    assert single["kind"] == "article_list"
    assert "template_fields" not in single
    assert len(single["articles"]) == 1
    assert single["articles"][0]["title"] == "Single Combined Story"
    assert single["articles"][0]["digest"] == "Single digest"
    assert single["title"] == "Single Combined Story"
    assert single["url"] == single["articles"][0]["url"]
    assert "pass_ticket" not in single["url"]
    assert "chksm" not in single["url"]
    assert "[图文] Single Combined Story" in single["text"]
    assert "Single digest" in single["text"]

    empty_category = _PAY_TEMPLATE_XML.replace(
        "<mmreader>", '<mmreader><category type="20" count="0" />', 1
    )
    tpl = format_message_for_agent(empty_category, 49, 5, shard="biz_0")
    assert tpl["kind"] == "template_card"
    assert tpl["template_fields"]["fields"]["Amount"] == "¥18.50"


def test_mmreader_mini_program_precedes_template_nodes():
    fmt = format_message_for_agent(_COMBINED_MINI_PROGRAM_XML, 49, 33, shard="biz_0")
    assert fmt["kind"] == "mini_program"
    assert "template_fields" not in fmt
    assert fmt["title"] == "Card Title"
    assert fmt["app_name"] == "Demo Mini"
    assert fmt["mini_program"] == {
        "app_name": "Demo Mini",
        "appid": "wx_demo_appid",
        "description": "Mini program notice",
        "pagepath": "pages/mini/detail",
        "title": "Card Title",
        "username": "gh_demo_app@app",
    }
    assert fmt["text"] == "[小程序:Demo Mini] Card Title"
    assert "LEAK" not in str(fmt)


def test_combined_article_card_reader_and_hide_list(tmp_path, monkeypatch):
    root = _build_biz_env(tmp_path)
    with contextlib.closing(sqlite3.connect(root / "message/biz_message_0.db")) as db, db:
        db.execute(
            f'INSERT INTO "{md5_table("gh_news_demo")}" VALUES(?, ?, ?, ?, 2, ?, 2, "", ?, NULL, 0, 0);',
            (2, 3002, (5 << 32) | 49, 2, 1733300200, _COMBINED_TEMPLATE_ARTICLE_XML),
        )
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "unrelated")
    with HistoryReader(root) as reader:
        msg = next(
            m
            for m in reader.get_messages("gh_news_demo", compact=True)["messages"]
            if m["server_id"] == 3002
        )
        assert msg["content_kind"] == "article_list"
        assert "template_fields" not in msg
        assert [a["title"] for a in msg["articles"]] == [
            "Combined Story Alpha",
            "Combined Story Beta",
        ]
        hit = reader.search_messages("Combined Story Alpha", compact=True)[0]
        assert hit["content_kind"] == "article_list"
        assert len(hit["articles"]) == 2
        timeline = TimelineReader(reader, PrivacyPolicy.from_env_and_config()).query_timeline(
            query="Combined Story Alpha"
        )
        assert timeline["count"] == 1
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        visible = mcp.call_tool_sync(
            "wechat_core_search_all", {"query": "Combined Story Alpha", "compact": True}
        )
        assert visible["matches"] == 1

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Demo Print Shop")
    with HistoryReader(root) as reader:
        policy = PrivacyPolicy.from_env_and_config()
        assert TimelineReader(reader, policy).query_timeline(query="Combined Story Alpha")["count"] == 0
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        hidden = mcp.call_tool_sync(
            "wechat_core_search_all", {"query": "Combined Story Alpha", "compact": True}
        )
        assert hidden["matches"] == 0


def test_biz_missing_session_row_and_contact_display_fallback(tmp_path):
    root = _build_biz_env(tmp_path)
    # gh_news_demo has a biz message table but no SessionTable row.
    with HistoryReader(root) as reader:
        info = reader.resolve_table_info(md5_table("gh_news_demo"))
        assert (info["session"], info["chat_name"]) == ("gh_news_demo", "Tech Weekly")
        hit = reader.search_messages("Deep Dive", compact=True)[0]
        assert (hit["session"], hit["chat_name"]) == ("gh_news_demo", "Tech Weekly")

    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("UPDATE contact SET remark='', nick_name='', alias='' WHERE username='gh_news_demo'")
    with HistoryReader(root) as reader:
        info = reader.resolve_table_info(md5_table("gh_news_demo"))
        assert (info["session"], info["chat_name"]) == ("gh_news_demo", "gh_news_demo")
        hit = reader.search_messages("Deep Dive", compact=True)[0]
        assert (hit["session"], hit["chat_name"]) == ("gh_news_demo", "gh_news_demo")
        assert (hit["sender_wxid"], hit["sender"]) == ("gh_news_demo", "gh_news_demo")

    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("DELETE FROM contact WHERE username='gh_news_demo'")
    with HistoryReader(root) as reader:
        info = reader.resolve_table_info(md5_table("gh_news_demo"))
        assert (info["session"], info["chat_name"]) == ("gh_news_demo", "gh_news_demo")
        hit = reader.search_messages("Deep Dive", compact=True)[0]
        assert (hit["session"], hit["chat_name"]) == ("gh_news_demo", "gh_news_demo")
        assert (hit["sender_wxid"], hit["sender"]) == ("gh_news_demo", "gh_news_demo")
        msg = reader.get_messages("gh_news_demo")["messages"][0]
        assert (msg["sender_wxid"], msg["sender"]) == ("gh_news_demo", "gh_news_demo")


def test_multi_article_push_without_session_or_display_name(tmp_path):
    root = _build_biz_env(tmp_path)
    account = "gh_news_demo"  # Only contact and Name2Id rows, no SessionTable entry.
    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("UPDATE contact SET remark=NULL, nick_name=NULL, alias=NULL WHERE username=?", (account,))
    with HistoryReader(root) as reader:
        (hit,) = reader.search_messages("Event Preview #3", compact=True)
        assert (hit["session"], hit["chat_name"], hit["sender_wxid"], hit["sender"]) == (account,) * 4
        assert hit["content_kind"] == "article_list"
        assert [a["title"] for a in hit["articles"]] == [
            "Weekly Digest #1", "Deep Dive Article #2", "Event Preview #3",
        ]
        assert hit["articles"][2]["url"] == "https://example.org/events?id=7"
        assert "Event Preview #3" in hit["snippet"]
        for key in ("pass_ticket", "chksm", "token=", "SECRET", "DROP", "LEAK"):
            assert key not in json.dumps(hit)

        meta = SessionMetaIndex.build(reader).meta_map
        for excluded, visible in (("unrelated", True), ("Editor A", False)):
            policy = PrivacyPolicy(excluded_contacts=(excluded,))
            assert (policy.filter_message(hit, meta) is not None) == visible
            result = export_obsidian_markdown(
                account, [hit], tmp_path / "vault", privacy_policy=policy, session_meta_map=meta,
            )
            text = Path(result["path"]).read_text(encoding="utf-8")
            assert ("Event Preview #3" in text) == visible
            assert "LEAK" not in text


def test_sync_classifies_biz_message_as_core_message(tmp_path: Path, monkeypatch):
    db_dir = tmp_path / "db_storage"
    msg_dir = db_dir / "message"
    msg_dir.mkdir(parents=True)
    for name in ("message_0.db", "biz_message_0.db", "media_0.db", "message_fts.db"):
        with contextlib.closing(sqlite3.connect(msg_dir / name)) as c:
            c.execute("CREATE TABLE t(x INT);")
            c.commit()

    entries = DatabaseCatalog(db_dir).scan()
    assert entries["message/message_0.db"].category == DatabaseCategory.CORE_MESSAGE
    assert entries["message/biz_message_0.db"].category == DatabaseCategory.CORE_MESSAGE
    assert entries["message/media_0.db"].category == DatabaseCategory.MEDIA
    assert entries["message/message_fts.db"].category == DatabaseCategory.AUXILIARY

    cfg = Config(
        wechat_base_dir=tmp_path,
        db_dir=db_dir,
        decrypted_dir=tmp_path / "out",
        decoded_image_dir=tmp_path / "decoded",
        runtime_dir=tmp_path / "runtime",
        keys_file=tmp_path / "keys.json",
        wxid="wxid_test_biz",
    )
    mgr = SyncManager(cfg)
    core_entries = mgr._scan_core_entries()
    assert "message/message_0.db" in core_entries
    assert "message/biz_message_0.db" in core_entries
    assert "message/media_0.db" not in core_entries

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "0")
    off_entries = DatabaseCatalog(db_dir).scan()
    assert off_entries["message/biz_message_0.db"].category == DatabaseCategory.MEDIA
    assert "message/biz_message_0.db" not in mgr._scan_core_entries()

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "on")
    on_entries = DatabaseCatalog(db_dir).scan()
    assert on_entries["message/biz_message_0.db"].category == DatabaseCategory.CORE_MESSAGE
    assert "message/biz_message_0.db" in mgr._scan_core_entries()


def test_biz_default_enabled_for_reader_and_watcher(tmp_path, monkeypatch):
    from chatvault_mcp.watcher.base import PollingWatcher

    root = _build_biz_env(tmp_path)
    with HistoryReader(root) as reader:
        assert [p.name for p in reader.shards.discover_shards()] == [
            "message_0.db",
            "biz_message_0.db",
        ]
        assert "biz_0" in reader.shards.attached_labels()
    with PollingWatcher(root, auto_rescan=True) as watch:
        assert (root / "message/biz_message_0.db").resolve() in watch.watches
        assert watch._is_db_name("biz_message_0.db-wal")

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "false")
    with HistoryReader(root) as reader:
        assert [p.name for p in reader.shards.discover_shards()] == ["message_0.db"]
        assert "biz_0" not in reader.shards.attached_labels()
    with PollingWatcher(root, auto_rescan=True) as watch:
        assert (root / "message/biz_message_0.db").resolve() not in watch.watches
        assert not watch._is_db_name("biz_message_0.db-wal")

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "true")
    with HistoryReader(root) as reader:
        assert [p.name for p in reader.shards.discover_shards()] == [
            "message_0.db",
            "biz_message_0.db",
        ]
    with PollingWatcher(root, auto_rescan=True) as watch:
        assert watch._is_db_name("biz_message_0.db")


def test_biz_default_on_explicit_off_and_on_override(tmp_path, monkeypatch):
    root = _build_biz_env(tmp_path)
    with HistoryReader(root) as reader:
        assert reader.get_stats()["messages"] == 3
        assert reader.search_messages("Demo Print Shop")[0]["session"] == "gh_pay_demo"
        assert "biz_0" in reader.sender.snapshot_name2id()
        assert DatabaseCatalog(root).scan()["message/biz_message_0.db"].category == DatabaseCategory.CORE_MESSAGE
        assert RelationshipAnalyzer(reader)._snapshot_shard_inventory()[1] == {md5_table("wxid_alice")}

    for value in ("0", "false", "off"):
        monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", value)
        with HistoryReader(root) as reader:
            assert reader.get_stats()["messages"] == 1
            assert reader.search_messages("Demo Print Shop") == []
            assert "biz_0" not in reader.sender.snapshot_name2id()
            assert DatabaseCatalog(root).scan()["message/biz_message_0.db"].category == DatabaseCategory.MEDIA
            assert RelationshipAnalyzer(reader)._snapshot_shard_inventory()[1] == {md5_table("wxid_alice")}

    for value in ("1", "true", "on"):
        monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", value)
        with HistoryReader(root) as reader:
            assert reader.get_stats()["messages"] == 3
            assert reader.search_messages("Demo Print Shop")[0]["session"] == "gh_pay_demo"
            assert "biz_0" in reader.sender.snapshot_name2id()


def test_biz_default_paths_unread_preview_stats_timeline_and_interfaces(tmp_path, monkeypatch):
    root = _build_biz_env(tmp_path)
    with HistoryReader(root) as reader, authenticated_api_client(
        create_api_app(reader=reader, api_token=TEST_API_TOKEN)
    ) as client:
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        assert mcp.call_tool_sync("wechat_core_stats", {})["messages"] == 3
        assert client.get("/api/stats").json()["messages"] == 3

        unread = mcp.call_tool_sync("wechat_core_unread", {"preview_messages": 1, "compact": True})
        pay_session = next(s for s in unread["unread_sessions"] if s["username"] == "gh_pay_demo")
        assert pay_session["recent_messages"][0]["shard"] == "biz_0"
        assert pay_session["recent_messages"][0]["content_kind"] == "template_card"
        api_unread = client.get("/api/unread", params={"preview_messages": 1}).json()
        api_session = next(s for s in api_unread["sessions"] if s["username"] == "gh_pay_demo")
        assert api_session["recent_messages"][0]["shard"] == "biz_0"

        timeline = TimelineReader(reader).query_timeline(session="gh_pay_demo")
        assert [m["shard"] for m in timeline["messages"]] == ["biz_0"]

    cli = CliRunner().invoke(
        main, ["timeline", "--db-dir", str(root), "--query", "Demo Print Shop", "--json"]
    )
    assert cli.exit_code == 0, cli.output
    payload = json.loads(cli.output)
    assert [m["shard"] for m in payload["messages"]] == ["biz_0"]

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "off")
    with HistoryReader(root) as reader, authenticated_api_client(
        create_api_app(reader=reader, api_token=TEST_API_TOKEN)
    ) as client:
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        assert mcp.call_tool_sync("wechat_core_stats", {})["messages"] == 1
        assert client.get("/api/stats").json()["messages"] == 1
        unread = mcp.call_tool_sync("wechat_core_unread", {"preview_messages": 1, "compact": True})
        assert all(
            m.get("shard") != "biz_0"
            for session in unread["unread_sessions"]
            for m in session.get("recent_messages", [])
        )
        api_unread = client.get("/api/unread", params={"preview_messages": 1}).json()
        assert all(
            m.get("shard") != "biz_0"
            for session in api_unread["sessions"]
            for m in session.get("recent_messages", [])
        )
        assert TimelineReader(reader).query_timeline(session="gh_pay_demo")["count"] == 0

    cli = CliRunner().invoke(
        main, ["timeline", "--db-dir", str(root), "--query", "Demo Print Shop", "--json"]
    )
    assert cli.exit_code == 0, cli.output
    assert json.loads(cli.output)["count"] == 0


def test_biz_backfill_and_cache(tmp_path):
    root = _build_biz_env(tmp_path)
    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("DELETE FROM contact WHERE username='gh_news_demo'")
    with HistoryReader(root) as reader:
        assert reader.search_messages("Deep Dive")[0]["session"] == "gh_news_demo"
        table_map = reader._table_to_session
        with contextlib.closing(sqlite3.connect(root / "message/message_0.db")) as db, db:
            db.execute("INSERT INTO Name2Id VALUES('not_a_session',0)")
        assert reader.resolve_table_info(md5_table("not_a_session"))["session"] is None
        assert reader._table_to_session is table_map
        with contextlib.closing(sqlite3.connect(root / "message/biz_message_0.db")) as db, db:
            db.execute("DELETE FROM Name2Id WHERE user_name='gh_news_demo'")
        assert reader.resolve_table_info(md5_table("gh_news_demo"))["session"] is None


@pytest.mark.parametrize("desc", [False, True])
def test_biz_overflow_cursor_and_stats(tmp_path, desc):
    root = _build_biz_env(tmp_path)
    directory = root / "message"
    for i in range(1, 13):
        shutil.copyfile(directory / "biz_message_0.db", directory / f"biz_message_{i}.db")
    with HistoryReader(root) as reader:
        assert reader.shards.discover_shards()[-1].name == "biz_message_12.db"
        assert reader.get_stats()["messages"] == 27
        assert list(reader.shards.iter_overflow_connections())
        expected = sorted((f"biz_{i}" for i in range(13)), reverse=desc)
        assert [m["shard"] for m in reader.search_messages("Demo Print Shop", sender="Pay Service")] == sorted(expected, reverse=True)
        timeline = TimelineReader(reader)
        cursor = after = None
        for label in expected:
            page = timeline.query_timeline(session="gh_pay_demo", limit=1, order="desc" if desc else "asc", cursor=cursor)
            assert [m["shard"] for m in page["messages"]] == [label]
            cursor = page["next_cursor"]
            batch, more = reader.fetch_message_keyset_batch("gh_pay_demo", limit=1, after_key=after, desc=desc)
            assert batch[0][1]["shard"] == label
            after = batch[0][0]
        assert not cursor and not more
        with contextlib.closing(sqlite3.connect(directory / "biz_message_12.db")) as db, db:
            db.execute(f'DELETE FROM "{md5_table("gh_pay_demo")}"')
        assert reader.get_stats()["messages"] == 26


def test_card_limits_and_untrusted_fields():
    long = _PAY_TEMPLATE_XML.replace("Demo Print Shop", "x" * 4000)
    fmt = format_message_for_agent(long, 49, 5, max_chars=80)
    assert len(fmt["text"]) <= 80 and "x" * 100 not in str(fmt)
    assert "template_fields" not in format_message_for_agent(long[:-20], 49, 5)
    template = format_message_for_agent(_PAY_TEMPLATE_XML.replace("Method", "test@example.org"), 49, 5)
    article = format_message_for_agent(_MULTI_ARTICLE_XML.replace("Editor A", "test@example.org"), 49, 5)
    for msg in (template, article):
        clean, counts = redact_message(msg, redact_urls=True)
        assert "test@example.org" not in str(clean) and counts["email"] >= 1
        assert "https://" not in str(clean)
        safe = apply_spotlighting(msg, mode="delimited")
        assert "test@example.org" not in safe.get("template_fields", {}).get("fields", {})
        assert "<<<UNTRUSTED_" in str(safe.get("articles") or safe["template_fields"]["lines"])


@pytest.mark.parametrize("compact", [False, True])
def test_card_privacy_all_exits(tmp_path, monkeypatch, compact):
    root = _build_biz_env(tmp_path)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Demo Print Shop,Editor A")
    with HistoryReader(root) as reader, authenticated_api_client(
        create_api_app(reader=reader, api_token=TEST_API_TOKEN)
    ) as client:
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        for session, token in (("gh_pay_demo", "Wallet"), ("gh_news_demo", "Deep Dive")):
            assert reader.search_messages(token, compact=compact)
            for query in (token, "nonexistent"):
                resp = client.get("/api/search", params={"q": query, "compact": compact})
                assert resp.status_code == 200 and resp.json() == []
                result = mcp.call_tool_sync("wechat_core_search", {"query": query, "session": session, "compact": compact})
                assert result["matches"] == 0 and not result["has_more"] and not result["results"]
                global_result = mcp.call_tool_sync("wechat_core_search_all", {"query": query, "compact": compact})
                assert global_result["matches"] == global_result["scanned"] == 0
                assert not global_result["has_more"] and not global_result["results"]
                args = ["find", query, "--db-dir", str(root), "--json"]
                cli = CliRunner().invoke(main, args + (["--compact"] if compact else []))
                assert cli.exit_code == 0 and json.loads(cli.output)["chats"] == []
        policy = PrivacyPolicy.from_env_and_config()
        assert scoped_history_stats(policy, reader)["messages"] == 1
        assert TimelineReader(reader, policy).query_timeline()["count"] == 1
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "unrelated")
        assert len(client.get("/api/search", params={"q": "Wallet", "compact": compact}).json()) == 1
        assert mcp.call_tool_sync("wechat_core_search_all", {"query": "Wallet", "compact": compact})["matches"] == 1
        cli = CliRunner().invoke(main, ["find", "Wallet", "--db-dir", str(root), "--json"] + (["--compact"] if compact else []))
        assert len(json.loads(cli.output)["chats"]) == 1


def test_unknown_biz_session_is_hidden(tmp_path, monkeypatch):
    root = _build_biz_env(tmp_path)
    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("DELETE FROM contact WHERE username='gh_news_demo'")
    with HistoryReader(root) as reader:
        policy = PrivacyPolicy(excluded_contacts=("unrelated",))
        assert reader.search_messages("Deep Dive")[0]["session"] == "gh_news_demo"
        assert TimelineReader(reader, policy).query_timeline(query="Deep Dive")["count"] == 0
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "unrelated")
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        result = mcp.call_tool_sync("wechat_core_messages", {"session": "gh_news_demo"})
        assert not result["session_found"] and not result["messages"]


def test_service_pushes_do_not_persist_in_personal_index(tmp_path):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex

    root = _build_biz_env(tmp_path)
    index = MultimodalIndex(root)
    with HistoryReader(root) as reader:
        assert index.index_chats(reader)["indexed"] == 1
        assert index.search("ordinary")["results"]
        assert not index.search("Merchant")["results"]


def test_card_visibility_and_identity(tmp_path, monkeypatch):
    root = _build_biz_env(tmp_path)
    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("UPDATE contact SET nick_name='Pay Service' WHERE username='wxid_alice'")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "wxid_alice")
    with HistoryReader(root) as reader:
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        args = {"session": "gh_pay_demo", "compact": True}
        result = mcp.call_tool_sync("wechat_core_messages", args)
        assert result["messages"][0]["template_fields"]["fields"]["Status"] == "Paid"
        assert "template_fields" in result["spotlighting"]["untrusted_fields"]
        small = mcp.call_tool_sync("wechat_core_messages", dict(args, max_chars=250))
        assert "template_fields" not in small["messages"][0]
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Pay Service")
        assert not mcp.call_tool_sync("wechat_core_messages", args)["messages"]
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "gh_demo_mini@app")
        assert not mcp.call_tool_sync("wechat_core_messages", args)["messages"]


def test_biz_only_and_watch(tmp_path):
    from chatvault_mcp.watcher.kqueue import VnodeWatch

    root = _build_biz_env(tmp_path)
    (root / "message/message_0.db").unlink()
    path = root / "message/biz_message_0.db"
    with HistoryReader(root) as reader:
        assert reader.shards.attached_labels() == ["biz_0"]
        assert reader.get_messages("gh_pay_demo")["messages"][0]["sender"] == "Pay Service"
    with VnodeWatch(root, auto_rescan=True) as watch:
        assert path.resolve() in watch.watches


def test_legacy_biz_layout_does_not_break_other_shards(tmp_path):
    root = _build_biz_env(tmp_path)
    folder = root / "message"
    table = md5_table("gh_pay_demo")
    for i in range(1, 13):
        shutil.copyfile(folder / "biz_message_0.db", folder / f"biz_message_{i}.db")
    for i in (1, 12):
        with contextlib.closing(sqlite3.connect(folder / f"biz_message_{i}.db")) as db, db:
            db.execute(f'ALTER TABLE "{table}" RENAME TO old')
            db.execute(f'CREATE TABLE "{table}" AS SELECT local_id, server_id, local_type, sort_seq, '
                       'real_sender_id, create_time, status, message_content FROM old')
    with HistoryReader(root) as reader:
        assert len(reader.get_messages("gh_pay_demo", compact=True)["messages"]) == 13
        assert len(reader.search_messages("Demo Print Shop", compact=True)) == 13
        assert scoped_history_stats(PrivacyPolicy(excluded_contacts=("unrelated",)), reader)["messages"] == 27


@pytest.mark.parametrize("number", [0, 7])
def test_regular_shares_keep_legacy_visibility_and_compact_fields(tmp_path, monkeypatch, number):
    from chatvault_mcp.privacy_scope import filter_index_hit

    monkeypatch.setenv("CHATVAULT_INCLUDE_BIZ_MESSAGES", "0")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Weekly,Merchant")
    root = _build_biz_env(tmp_path)
    path = root / "message/message_0.db"
    if number:
        path = path.rename(root / f"message/message_{number}.db")
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        for i, xml in enumerate((_MULTI_ARTICLE_XML, _PAY_TEMPLATE_XML, _MULTI_ARTICLE_XML[:-12]), 2):
            db.execute(
                f'INSERT INTO "{md5_table("wxid_alice")}" VALUES(?, ?, ?, ?, 1, ?, 2, "", ?, NULL, 0, 0)',
                (i, 1000 + i, (5 << 32) | 49, i, 1733300200 + i, xml),
            )
    with HistoryReader(root) as reader:
        policy = PrivacyPolicy.from_env_and_config()
        timeline = TimelineReader(reader, policy).query_timeline()
        assert timeline["count"] == 4
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        request = {"session": "wxid_alice", "compact": True}
        page = mcp.call_tool_sync("wechat_core_messages", request)
        assert page["count"] == 4
        assert page["messages"][1]["content"] == "[链接] Weekly Digest #1"
        assert page["messages"][2]["content"].startswith("[链接] Payment Receipt")
        for extra in ("articles", "template_fields", "Deep Dive", "Editor A", "Demo Print Shop"):
            assert extra not in str(page["messages"])

        def search(q):
            return mcp.call_tool_sync("wechat_core_search", dict(request, query=q))

        assert search("Weekly")["matches"] == 2
        assert search("Deep Dive")["matches"] == search("Merchant")["matches"] == 0
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Alice")
        assert not mcp.call_tool_sync("wechat_core_messages", request)["messages"]

    label = f"shard_{number}" if number else "main"
    hit = {"source_kind": "chat", "text": _MULTI_ARTICLE_XML, "metadata": {"shard": label, "type": 49}}
    assert filter_index_hit(policy, hit, {}) is not None
    assert filter_index_hit(policy, dict(hit, metadata={}), {}) is None


@pytest.mark.parametrize("shard", [None, "", "recall_archive", "shard_bad", "biz_0"])
def test_unverified_origin_still_checks_whole_card(shard):
    policy = PrivacyPolicy(excluded_contacts=("Editor A",))
    msg = {"shard": shard, "session": "visible", "sender_wxid": "visible", "type": 49}
    meta = {"visible": {"username": "visible"}}
    for raw in (_MULTI_ARTICLE_XML, _MULTI_ARTICLE_XML[:-12]):
        assert policy.filter_message(dict(msg, content=raw), meta) is None
        preview = format_message_for_agent(raw, 49, 5)
        assert policy.filter_message(dict(msg, content=preview["text"]), meta) is None


def test_regular_quote_uses_legacy_link_preview():
    from html import escape

    xml = (
        "<msg><appmsg><type>57</type><title>Reply</title><refermsg><type>49</type>"
        f"<displayname>Editor</displayname><content>{escape(_MULTI_ARTICLE_XML)}</content>"
        "</refermsg></appmsg></msg>"
    )
    preview = format_message_for_agent(xml, 49, 57, shard="main")
    assert preview["quoted"]["content"] == "[链接] Weekly Digest #1"
    assert "Deep Dive" not in preview["text"]


def _app(subtype: int, inner: str) -> str:
    return f"<msg><appmsg><title>card title</title><type>{subtype}</type>{inner}<mmreader/></appmsg></msg>"


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("subtype,inner,query,excluded,visible", [
    (87, "<textannouncement>noticebody</textannouncement><announcement><![CDATA[<group_notice_item><dataitem datatype=\"1\">"
         "<datadesc>noticebody</datadesc><sourcename>林</sourcename></dataitem></group_notice_item>]]></announcement>",
     "noticebody", "wxid_lin", False),
    (62, "<patinfo><fromusername>wxid_lin</fromusername><chatusername>gh_pay_demo</chatusername></patinfo>",
     "card title", "wxid_lin", False),
    (33, "<weappinfo><username>gh_app@app</username><pagepath>p?n=x</pagepath></weappinfo>", "card title", "wxid_lin", True),
    (36, "<weappinfo><username>gh_app@app</username></weappinfo>", "card title", "gh_app@app", False),
])
def test_service_card_kinds_filter_the_same_raw_and_compact(
    tmp_path, monkeypatch, compact, subtype, inner, query, excluded, visible,
):
    root = _build_biz_env(tmp_path)
    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("INSERT INTO contact VALUES(4, 'wxid_lin', '', '', '林')")
    with contextlib.closing(sqlite3.connect(root / "message/biz_message_0.db")) as db, db:
        db.execute(f'UPDATE "{md5_table("gh_pay_demo")}" SET local_type=?, message_content=?',
                   ((subtype << 32) | 49, _app(subtype, inner)))
    with HistoryReader(root) as reader:
        mcp = create_mcp_server(reader=reader, read_only=True, core_only=True)
        for hidden, expected in (("nobody", 1), (excluded, int(visible))):
            monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", hidden)
            result = mcp.call_tool_sync("wechat_core_messages", {"session": "gh_pay_demo", "compact": compact})
            assert len(result["messages"]) == expected
            if subtype != 62:
                found = mcp.call_tool_sync("wechat_core_search_all", {"query": query, "compact": compact})
                assert found["matches"] == expected


def test_service_statistics_omit_hidden_payment_parties(tmp_path):
    root = _build_biz_env(tmp_path)
    with contextlib.closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.execute("INSERT INTO contact VALUES(4, 'wxid_lin', '', '', '林')")
    with contextlib.closing(sqlite3.connect(root / "message/biz_message_0.db")) as db, db:
        db.execute(f'UPDATE "{md5_table("gh_pay_demo")}" SET local_type=?, message_content=?, create_time=1733300001',
                   ((2000 << 32) | 49, "<msg><appmsg><type>2000</type><wcpayinfo><feedesc>1</feedesc></wcpayinfo></appmsg></msg>"))
    (root / "general").mkdir()
    with contextlib.closing(sqlite3.connect(root / "general/general.db")) as db, db:
        db.execute("CREATE TABLE transferTable(message_server_id INT, session_name TEXT, pay_receiver TEXT)")
        db.execute("INSERT INTO transferTable VALUES(2001, 'gh_pay_demo', 'wxid_lin')")
    with HistoryReader(root) as reader:
        shown = scoped_history_stats(PrivacyPolicy(excluded_contacts=("nobody",)), reader)
        hidden = scoped_history_stats(PrivacyPolicy(excluded_contacts=("wxid_lin",)), reader)
        assert (shown["messages"], shown["from"]) == (3, 1733300001)
        assert (hidden["messages"], hidden["from"]) == (2, 1733300100)

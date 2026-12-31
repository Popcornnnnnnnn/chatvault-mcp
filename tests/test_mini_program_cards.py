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

"""Tests for type=49 mini-program card parsing, search, privacy, and export."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3
from xml.sax.saxutils import escape

from click.testing import CliRunner
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main as cli_main
from chatvault_mcp.config import load_config
from chatvault_mcp.db.emoticons import parse_rich_message
from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.reader import HistoryReader, _apply_compact_formatting
from chatvault_mcp.db.relationships import _classify_appmsg_artifact
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.reports.exporters import (
    _parse_rich_content,
    export_obsidian_markdown,
    export_offline_html_transcript,
)
from chatvault_mcp.reports.obsidian_sync import sync_obsidian_vault
from chatvault_mcp.watcher.recall import RecallArchive
from chatvault_mcp.watcher.recall_merge import _format_recalled_content
from tests.conftest import TEST_API_TOKEN, authenticated_api_client


def _mini_xml(
    subtype: int,
    *,
    title: str = "Order Status",
    des: str = "Track your order",
    app_name: str = "ShopApp",
    appid: str = "wx_test_app",
    username: str = "gh_shop@app",
    pagepath: str = "pages/order/index?id=42&token=SECRET_PAGE",
    source_username: str = "",
    url: str = "",
    sourcetype: str = "",
    mmreader: str = "",
    weappiconurl: str = "",
    include_type: bool = True,
) -> str:
    parts: list[str] = []
    if include_type:
        parts.append(f"<type>{subtype}</type>")
    if title:
        parts.append(f"<title>{escape(title)}</title>")
    if des:
        parts.append(f"<des>{escape(des)}</des>")
    if app_name:
        parts.append(f"<sourcedisplayname>{escape(app_name)}</sourcedisplayname>")
    if sourcetype:
        parts.append(f"<sourcetype>{escape(sourcetype)}</sourcetype>")
    if source_username:
        parts.append(f"<sourceusername>{escape(source_username)}</sourceusername>")
    if url:
        parts.append(f"<url>{escape(url)}</url>")
    weapp: list[str] = []
    if appid:
        weapp.append(f"<appid>{escape(appid)}</appid>")
    if username:
        weapp.append(f"<username>{escape(username)}</username>")
    if weappiconurl:
        weapp.append("<type>1</type>")
        weapp.append(f"<weappiconurl>{escape(weappiconurl)}</weappiconurl>")
    if pagepath:
        weapp.append(f"<pagepath>{escape(pagepath)}</pagepath>")
    if app_name:
        weapp.append(f"<sourcedisplayname>{escape(app_name)}</sourcedisplayname>")
    if weapp:
        parts.append("<weappinfo>" + "".join(weapp) + "</weappinfo>")
    if mmreader:
        parts.append(mmreader)
    return f"<msg><appmsg>{''.join(parts)}</appmsg></msg>"


def _card(
    subtype: int,
    server_id: int,
    *,
    title: str,
    des: str,
    appid: str,
    username: str,
    pagepath: str,
    source_username: str = "",
    url: str = "",
    mmreader: str = "",
    app_name: str = "ShopApp",
) -> tuple[int, int, int, int, int, int, int, str, str, int]:
    xml = _mini_xml(
        subtype,
        title=title,
        des=des,
        app_name=app_name,
        appid=appid,
        username=username,
        pagepath=pagepath,
        source_username=source_username,
        url=url,
        mmreader=mmreader,
    )
    return (server_id - 100, server_id, (subtype << 32) | 49, server_id - 100, 1, 1733300000 + server_id,
            2, "", xml, 0)


def _build_db(tmp_path: Path) -> Path:
    db_root = tmp_path / "decrypted"
    msg_dir = db_root / "message"
    contact_dir = db_root / "contact"
    general_dir = db_root / "general"
    msg_dir.mkdir(parents=True)
    contact_dir.mkdir(parents=True)
    general_dir.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as db, db:
        db.execute(
            "CREATE TABLE contact(id INTEGER PRIMARY KEY, username TEXT UNIQUE, alias TEXT, remark TEXT, nick_name TEXT);"
        )
        db.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', '', 'Alice');")
        db.execute("INSERT INTO contact VALUES(2, 'wxid_bob', '', '', 'Bob');")
        db.commit()

    with contextlib.closing(sqlite3.connect(general_dir / "general.db")) as gdb, gdb:
        gdb.execute(
            "CREATE TABLE transferTable(transfer_id TEXT, transcation_id TEXT, message_server_id INT, "
            "second_message_server_id INT, session_name TEXT, pay_sub_type INT, pay_receiver TEXT, "
            "pay_payer TEXT, begin_transfer_time INT, last_modified_time INT);"
        )
        gdb.commit()

    tname = md5_table("wxid_alice")
    rows = [
        _card(
            33, 101, title="Order Status 33", des="Description 33", appid="wx_app_33",
            username="gh_shop_33@app", pagepath="pages/order33?token=secret33&id=33",
            url="https://mp.weixin.qq.com/s?__biz=MzA=&mid=10&idx=1&sn=abc&chksm=DROPME",
        ),
        _card(
            36, 102, title="Share Card 36", des="Description 36", appid="wx_app_36",
            username="gh_shop_36@app", pagepath="pages/share36?token=secret36",
        ),
        _card(
            40, 103, title="Card 40", des="Description 40", appid="wx_app_40",
            username="gh_shop_40@app", pagepath="pages/card40?token=secret40",
            url="https://example.com/mini?token=SECRET_URL&keep=1",
        ),
        _card(
            44, 104, title="Card 44", des="Description 44", appid="wx_app_44",
            username="gh_shop_44@app", pagepath="pages/other44?token=secret44",
        ),
        _card(
            40, 105, title="Hidden Mini", des="Hidden Description", appid="wx_hidden",
            username="hidden_source@app", pagepath="pages/hidden?token=hidequery",
        ),
        _card(
            40, 106, title="Hidden Tag Card", des="Hidden Tag Description", appid="wx_tag",
            username="gh_visible@app", pagepath="pages/tag?token=tagquery",
            source_username="hidden_tag@app",
        ),
        _card(
            33, 107, title="Flight Status Real", des="Real shape description", appid="wx_real",
            username="gh_real@app", pagepath="pages/real?token=SECRET_REAL",
            mmreader="<mmreader><template_header></template_header><template_detail></template_detail></mmreader>",
            app_name="RealApp",
        ),
    ]
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1733300200);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
        db.execute(
            f"""
            CREATE TABLE "{tname}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT, WCDB_CT_message_content INT,
                WCDB_CT_source INT
            );
            """
        )
        db.executemany(
            f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 0);',
            rows,
        )
        db.commit()
    return db_root


@pytest.mark.parametrize("subtype", [33, 36, 40, 44])
def test_format_and_classify_mini_program_subtypes(subtype):
    xml = _mini_xml(subtype, url="https://mp.weixin.qq.com/s?__biz=MzA=&mid=7&idx=1&sn=abc&chksm=SECRETURL")
    fmt = format_message_for_agent(xml, 49, subtype)
    assert fmt["kind"] == "mini_program"
    assert fmt["text"] == "[小程序:ShopApp] Order Status"
    assert fmt["mini_program"] == {
        "app_name": "ShopApp",
        "title": "Order Status",
        "description": "Track your order",
        "appid": "wx_test_app",
        "username": "gh_shop@app",
        "pagepath": "pages/order/index",
    }
    assert "SECRET_PAGE" not in str(fmt) and "SECRETURL" not in str(fmt)

    fmt_zero = format_message_for_agent(xml, 49, 0)
    assert fmt_zero["kind"] == "mini_program"
    assert fmt_zero["mini_program"]["appid"] == "wx_test_app"

    no_type = _mini_xml(40, include_type=False)
    assert format_message_for_agent(no_type, 49, 40)["kind"] == "mini_program"
    assert format_message_for_agent(no_type, 49, 0)["mini_program"]["pagepath"] == "pages/order/index"

    rich = parse_rich_message(49, xml)
    assert rich["kind"] == "mini_program"
    assert rich["metadata"]["app_name"] == "ShopApp"
    assert rich["metadata"]["appid"] == "wx_test_app"
    assert rich["metadata"]["username"] == "gh_shop@app"
    assert rich["metadata"]["page_path"] == "pages/order/index"
    assert "SECRET_PAGE" not in str(rich)


@pytest.mark.parametrize("subtype", [33, 36, 40, 44])
def test_mmreader_template_does_not_override_mini_program(subtype):
    empty_template = "<mmreader><template_header></template_header><template_detail></template_detail></mmreader>"
    populated_template = (
        "<mmreader><template_header><title>Receipt</title><display_name>Service</display_name>"
        "</template_header><template_detail><text_content>Template body</text_content>"
        "</template_detail></mmreader>"
    )
    for template in (empty_template, populated_template):
        xml = _mini_xml(
            subtype,
            title="Flight Status Real",
            des="Real shape description",
            app_name="RealApp",
            appid="wx_real",
            username="gh_real@app",
            pagepath="pages/flight?token=SECRET_PAGE",
            sourcetype="1",
            weappiconurl="https://mmbiz.qpic.cn/mmbiz_png/icon.png?wx_fmt=png&token=ICON_SECRET",
            mmreader=template,
        )
        fmt = format_message_for_agent(xml, 49, subtype)
        assert fmt["kind"] == "mini_program"
        assert fmt["title"] == "Flight Status Real"
        assert fmt["app_name"] == "RealApp"
        assert fmt["text"] == "[小程序:RealApp] Flight Status Real"
        assert fmt["mini_program"] == {
            "app_name": "RealApp",
            "title": "Flight Status Real",
            "description": "Real shape description",
            "appid": "wx_real",
            "username": "gh_real@app",
            "pagepath": "pages/flight",
        }
        assert "template_fields" not in fmt and "Template body" not in str(fmt)
        assert "SECRET_PAGE" not in str(fmt) and "ICON_SECRET" not in str(fmt)

        rich = parse_rich_message(49, xml)
        assert rich["kind"] == "mini_program"
        assert rich["metadata"]["appid"] == "wx_real"
        assert "SECRET_PAGE" not in str(rich)

    parsed = _parse_rich_content({"type": 49, "sub_type": subtype, "content": xml})
    assert parsed["text"] == "[小程序:RealApp] Flight Status Real — Real shape description"
    assert parsed["mini_program"]["username"] == "gh_real@app"
    assert "template_fields" not in parsed
    assert "ICON_SECRET" not in json.dumps(parsed, ensure_ascii=False)


_ARTICLE_READER = (
    "<mmreader><category>"
    "<item><title>Fallback story</title><url>https://example.org/a?token=SECRET_ARTICLE</url></item>"
    "<item><title>Another story</title></item>"
    "</category></mmreader>"
)


@pytest.mark.parametrize("subtype,include_type", [(33, True), (5, True), (5, False)])
def test_weappinfo_precedes_article_list_in_service_cards(subtype, include_type):
    xml = _mini_xml(
        subtype, include_type=include_type, mmreader=_ARTICLE_READER,
        pagepath="pages/order?token=SECRET_PAGE#fragment",
        url="https://example.org/open?keep=1&authkey=SECRET_URL",
    )
    fmt = format_message_for_agent(xml, 49, subtype, shard="biz_0")
    assert fmt["kind"] == "mini_program"
    assert "articles" not in fmt and "template_fields" not in fmt
    assert fmt["mini_program"]["pagepath"] == "pages/order"
    rich = parse_rich_message(49, xml)
    assert rich["kind"] == "mini_program"
    assert rich["metadata"]["page_path"] == "pages/order"
    parsed = _parse_rich_content({"type": 49, "sub_type": subtype, "content": xml})
    assert parsed["mini_program"] == fmt["mini_program"]
    assert parsed["url"] == "https://example.org/open?keep=1"
    serialized = json.dumps([fmt, rich, parsed])
    assert "Fallback story" not in serialized and "SECRET" not in serialized


@pytest.mark.parametrize("type_node", ["<type>5</type>", ""])
def test_empty_weappinfo_preserves_article_list_and_hide_list(type_node):
    xml = f"<msg><appmsg>{type_node}<weappinfo/>{_ARTICLE_READER}</appmsg></msg>"
    fmt = format_message_for_agent(xml, 49, 0, shard="biz_0")
    assert fmt["kind"] == "article_list"
    assert len(fmt["articles"]) == 2
    for content in (xml, fmt["text"]):
        msg = {"type": 49, "content": content, "sub_type": 0}
        assert PrivacyPolicy(excluded_contacts=("unrelated",)).filter_message(msg) is not None
        assert PrivacyPolicy(excluded_contacts=("Another story",)).filter_message(msg) is None


def test_mixed_link_card_compact_search_and_hidden_source(tmp_path):
    root = _build_db(tmp_path)
    xml = _mini_xml(
        5, title="Pickup notice", app_name="ParcelApp", appid="wx_parcel",
        username="gh_parcel@app", pagepath="pages/pickup?token=SECRET_PICKUP", mmreader=_ARTICLE_READER,
    )
    with contextlib.closing(sqlite3.connect(root / "message/message_0.db")) as db, db:
        db.execute(
            f'UPDATE "{md5_table("wxid_alice")}" SET local_type=?, message_content=? WHERE server_id=107',
            ((5 << 32) | 49, xml),
        )
    hidden = PrivacyPolicy(excluded_contacts=("gh_parcel@app",))
    with HistoryReader(root) as reader:
        for query in ("Pickup notice", "ParcelApp", "wx_parcel", "gh_parcel@app", "pages/pickup"):
            (hit,) = reader.search_messages(query, compact=True)
            assert hit["server_id"] == 107 and hit["content_kind"] == "mini_program"
            assert query in hit["snippet"]
            assert hit["mini_program"]["pagepath"] == "pages/pickup"
            assert "SECRET" not in json.dumps(hit)
            assert hidden.filter_message(hit) is None
        assert not reader.search_messages("Fallback story", compact=True)
        assert not reader.search_messages("SECRET_PICKUP", compact=True)
        (raw,) = reader.search_messages("Pickup notice", compact=False)
        assert hidden.filter_message(raw) is None


def test_empty_mmreader_template_without_mini_program_falls_through():
    xml = (
        "<msg><appmsg><title>Plain Link</title><des>Description</des><type>5</type>"
        "<url>https://example.com/x</url><mmreader><template_header/><template_detail/>"
        "</mmreader></appmsg></msg>"
    )
    fmt = format_message_for_agent(xml, 49, 5)
    assert fmt["kind"] == "link"
    assert "template_fields" not in fmt
    assert fmt["text"].startswith("[链接] Plain Link")


@pytest.mark.parametrize(
    "query",
    ["Flight Status Real", "RealApp", "gh_real@app", "wx_real", "pages/real"],
)
def test_real_shape_mini_program_is_searchable_in_compact_mode(tmp_path, query):
    db_root = _build_db(tmp_path)
    with HistoryReader(db_root) as reader:
        hits = reader.search_messages(query, compact=True)
        hit = next(h for h in hits if h.get("server_id") == 107)
        assert hit["content_kind"] == "mini_program"
        assert hit["content"] == "[小程序:RealApp] Flight Status Real"
        assert hit["mini_program"] == {
            "app_name": "RealApp",
            "title": "Flight Status Real",
            "description": "Real shape description",
            "appid": "wx_real",
            "username": "gh_real@app",
            "pagepath": "pages/real",
        }
        assert "template_fields" not in hit
        assert query.lower() in (hit.get("snippet") or "").lower()
        serialized = json.dumps(hit, ensure_ascii=False, default=str)
        assert "SECRET_REAL" not in serialized and "token=" not in serialized


def test_real_shape_mini_program_privacy_handles_mmreader_and_hidden_sources(tmp_path):
    db_root = _build_db(tmp_path)
    xml = _mini_xml(
        33,
        title="Flight Status Real",
        des="Real shape description",
        app_name="RealApp",
        appid="wx_real",
        username="gh_real@app",
        pagepath="pages/flight?token=SECRET_PAGE",
        sourcetype="1",
        mmreader="<mmreader><template_header></template_header><template_detail></template_detail></mmreader>",
    )
    meta = {
        "wxid_alice": {"username": "wxid_alice", "nick_name": "Alice", "is_contact": True},
        "hidden_id": {"username": "hidden_id", "nick_name": "Flight", "is_contact": True},
    }
    raw = {
        "type": 49,
        "sub_type": 33,
        "content": xml,
        "session": "wxid_alice",
        "sender_wxid": "wxid_alice",
        "shard": "biz_0",
    }
    compact = dict(raw)
    _apply_compact_formatting(compact, xml, 49, 33, "wxid_alice")

    share_name_only = PrivacyPolicy(excluded_contacts=("hidden_id",))
    kept_raw = share_name_only.filter_message(raw, meta)
    assert kept_raw is not None and kept_raw["content"] == xml
    kept_compact = share_name_only.filter_message(compact, meta)
    assert kept_compact is not None
    assert kept_compact["mini_program"]["appid"] == "wx_real"

    hidden_source = PrivacyPolicy(excluded_contacts=("gh_real@app",))
    assert hidden_source.filter_message(raw, meta) is None
    assert hidden_source.filter_message(compact, meta) is None

    timeline = TimelineReader(HistoryReader(db_root))
    assert [m["server_id"] for m in timeline.query_timeline(
        session="wxid_alice", query="gh_real@app"
    )["messages"]] == [107]


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize(
    ("query", "server_id"),
    [
        ("Description 40", 103),
        ("wx_app_40", 103),
        ("gh_shop_40@app", 103),
        ("pages/card40", 103),
        ("Order Status 33", 101),
    ],
)
def test_search_matches_mini_program_fields_raw_and_compact(tmp_path, compact, query, server_id):
    db_root = _build_db(tmp_path)
    with HistoryReader(db_root) as reader:
        hits = reader.search_messages(query, compact=compact)
        hit = next((h for h in hits if h.get("server_id") == server_id), None)
        assert hit is not None, hits
        if compact:
            expected_appid = "wx_app_33" if server_id == 101 else "wx_app_40"
            assert hit["content_kind"] == "mini_program"
            assert hit["mini_program"]["appid"] == expected_appid
            assert query.lower() in (hit.get("snippet") or "").lower()
            serialized = json.dumps(hit, ensure_ascii=False, default=str)
            assert "token=" not in serialized
            assert ("secret33" if server_id == 101 else "secret40") not in serialized
        else:
            assert query.lower() in str(hit["content"]).lower()


def test_history_reads_expose_safe_mini_program_metadata(tmp_path):
    db_root = _build_db(tmp_path)
    with HistoryReader(db_root) as reader:
        messages = reader.get_messages("wxid_alice", compact=True)["messages"]
        card40 = next(m for m in messages if m["server_id"] == 103)
        assert card40["content"] == "[小程序:ShopApp] Card 40"
        assert card40["mini_program"] == {
            "app_name": "ShopApp",
            "title": "Card 40",
            "description": "Description 40",
            "appid": "wx_app_40",
            "username": "gh_shop_40@app",
            "pagepath": "pages/card40",
        }
        serialized = json.dumps(messages, ensure_ascii=False, default=str)
        assert "secret40" not in serialized and "token=" not in serialized

        context = reader.get_context("wxid_alice", server_id=103, compact=True)
        anchor = next(m for m in context["messages"] if m["server_id"] == 103)
        assert anchor["mini_program"]["username"] == "gh_shop_40@app"


def test_common_subtypes_compact_search_visibility(tmp_path):
    db_root = _build_db(tmp_path)
    cards = {
        101: {
            "subtype": 33, "title": "Order Status 33", "app_name": "ShopApp",
            "appid": "wx_app_33", "username": "gh_shop_33@app", "pagepath": "pages/order33",
            "secret": "secret33",
        },
        102: {
            "subtype": 36, "title": "Share Card 36", "app_name": "ShopApp",
            "appid": "wx_app_36", "username": "gh_shop_36@app", "pagepath": "pages/share36",
            "secret": "secret36",
        },
        103: {
            "subtype": 40, "title": "Card 40", "app_name": "ShopApp",
            "appid": "wx_app_40", "username": "gh_shop_40@app", "pagepath": "pages/card40",
            "secret": "secret40",
        },
        104: {
            "subtype": 44, "title": "Card 44", "app_name": "ShopApp",
            "appid": "wx_app_44", "username": "gh_shop_44@app", "pagepath": "pages/other44",
            "secret": "secret44",
        },
        107: {
            "subtype": 33, "title": "Flight Status Real", "app_name": "RealApp",
            "appid": "wx_real", "username": "gh_real@app", "pagepath": "pages/real",
            "secret": "SECRET_REAL",
        },
    }
    with HistoryReader(db_root) as reader:
        for server_id, card in cards.items():
            for field in ("title", "app_name", "appid", "username", "pagepath"):
                query = card[field]
                hits = reader.search_messages(query, compact=True)
                hit = next((h for h in hits if h.get("server_id") == server_id), None)
                assert hit is not None, (server_id, field, query)
                assert hit["sub_type"] == card["subtype"]
                assert hit["content_kind"] == "mini_program"
                assert hit["mini_program"]["title"] == card["title"]
                assert hit["mini_program"]["app_name"] == card["app_name"]
                assert hit["mini_program"]["appid"] == card["appid"]
                assert hit["mini_program"]["username"] == card["username"]
                assert hit["mini_program"]["pagepath"] == card["pagepath"]
                assert query.lower() in (hit.get("snippet") or "").lower()
                serialized = json.dumps(hit, ensure_ascii=False, default=str)
                assert card["secret"] not in serialized and "token=" not in serialized


@pytest.mark.parametrize("subtype", [33, 5])
def test_combined_mmreader_mini_program_exports_cleanly(tmp_path, subtype):
    xml = _mini_xml(
        subtype,
        title="Flight Status Real",
        des="Real shape description",
        app_name="RealApp",
        appid="wx_real",
        username="gh_real@app",
        pagepath="pages/flight?token=SECRET_PAGE",
        url="https://example.com/mini?token=SECRET_URL&keep=1",
        sourcetype="1",
        weappiconurl="https://mmbiz.qpic.cn/mmbiz_png/icon.png?token=ICON_SECRET",
        mmreader=_ARTICLE_READER if subtype == 5 else (
            "<mmreader><template_header><title>Template Only</title>"
            "<display_name>Service</display_name></template_header>"
            "<template_detail><text_content>Template body</text_content></template_detail></mmreader>"
        ),
    )
    msg = {
        "session": "wxid_alice",
        "local_id": 1,
        "server_id": 301,
        "create_time": 1710000100,
        "sender": "Alice",
        "sender_wxid": "wxid_alice",
        "type": 49,
        "sub_type": subtype,
        "content": xml,
    }
    expected_text = "[小程序:RealApp] Flight Status Real — Real shape description"
    expected_details = "Mini program: appid: wx_real · username: gh_real@app · page: pages/flight"

    md_result = export_obsidian_markdown("Alice", [msg], tmp_path / "vault")
    md_text = Path(md_result["path"]).read_text(encoding="utf-8")
    assert expected_text in md_text and expected_details in md_text
    assert "Template Only" not in md_text and "Template body" not in md_text
    for secret in ("SECRET_PAGE", "SECRET_URL", "ICON_SECRET", "token=", "Fallback story"):
        assert secret not in md_text

    html_path = export_offline_html_transcript("Alice", [msg], tmp_path / "chat.html")
    html_text = html_path.read_text(encoding="utf-8")
    assert expected_text in html_text and expected_details in html_text
    assert "Template Only" not in html_text and "Template body" not in html_text
    for secret in ("SECRET_PAGE", "SECRET_URL", "ICON_SECRET", "SECRET_ARTICLE", "Fallback story"):
        assert secret not in html_text

    hidden = export_obsidian_markdown(
        "Alice", [msg], tmp_path / "vault_hidden",
        privacy_policy=PrivacyPolicy(excluded_contacts=("gh_real@app",)),
    )
    hidden_text = Path(hidden["path"]).read_text(encoding="utf-8")
    assert "Flight Status Real" not in hidden_text and "RealApp" not in hidden_text


def test_compact_privacy_keeps_visible_mini_program_fields():
    xml = _mini_xml(40, title="Card 40", des="Description 40", appid="wx_app_40",
                    username="gh_shop_40@app", pagepath="pages/card40?token=secret40")
    msg = {"type": 49, "sub_type": 40, "content": xml, "session": "wxid_alice", "sender_wxid": "wxid_alice"}
    _apply_compact_formatting(msg, xml, 49, 40, "wxid_alice")
    meta = {
        "wxid_alice": {"username": "wxid_alice", "nick_name": "Alice"},
        "hidden_source@app": {"username": "hidden_source@app", "nick_name": "Hidden"},
    }
    clean = PrivacyPolicy(excluded_contacts=("hidden_source@app",)).filter_message(
        msg, meta, query="pages/card40"
    )
    assert clean is not None
    assert clean["mini_program"]["appid"] == "wx_app_40"
    assert clean["mini_program"]["username"] == "gh_shop_40@app"
    assert clean["mini_program"]["pagepath"] == "pages/card40"
    assert "secret40" not in json.dumps(clean, ensure_ascii=False, default=str)


def test_timeline_search_and_privacy_for_mini_programs(tmp_path):
    db_root = _build_db(tmp_path)
    with HistoryReader(db_root) as reader:
        timeline = TimelineReader(reader)
        for query, server_id in (
            ("Description 40", 103),
            ("wx_app_40", 103),
            ("gh_shop_40@app", 103),
            ("pages/card40", 103),
            ("Flight Status Real", 107),
            ("RealApp", 107),
            ("gh_real@app", 107),
            ("wx_real", 107),
            ("pages/real", 107),
        ):
            hits = timeline.query_timeline(session="wxid_alice", query=query)["messages"]
            assert server_id in [m.get("server_id") for m in hits]
        assert [m["server_id"] for m in timeline.query_timeline(
            session="wxid_alice", query="Hidden Description"
        )["messages"]] == [105]
        assert [m["server_id"] for m in timeline.query_timeline(
            session="wxid_alice", query="Hidden Tag Description"
        )["messages"]] == [106]

        private = TimelineReader(
            reader, privacy_policy=PrivacyPolicy(excluded_contacts=("hidden_source@app", "hidden_tag@app"))
        )
        assert private.query_timeline(session="wxid_alice", query="Hidden Description")["messages"] == []
        assert private.query_timeline(session="wxid_alice", query="Hidden Tag Description")["messages"] == []
        assert [m["server_id"] for m in private.query_timeline(
            session="wxid_alice", query="wx_app_40"
        )["messages"]] == [103]


def test_mini_program_search_and_read_across_mcp_cli_rest(tmp_path):
    db_root = _build_db(tmp_path)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "decrypted_dir": str(db_root),
        "db_dir": str(tmp_path / "raw"),
        "wxid": "wxid_self",
        "keys_file": str(tmp_path / "keys.json"),
        "excluded_contacts": ["hidden_source@app", "hidden_tag@app"],
    }))
    cfg = load_config(config)
    with HistoryReader(db_root) as reader, authenticated_api_client(
        create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
    ) as client:
        server = create_mcp_server(config=cfg, reader=reader, core_only=True, read_only=True)
        for query, server_id in (
            ("Description 40", 103),
            ("wx_app_40", 103),
            ("gh_shop_40@app", 103),
            ("pages/card40", 103),
            ("Flight Status Real", 107),
            ("RealApp", 107),
            ("gh_real@app", 107),
            ("wx_real", 107),
            ("pages/real", 107),
        ):
            expected_page = "pages/real" if server_id == 107 else "pages/card40"
            resp = client.get("/api/search", params={"q": query, "compact": "true"})
            assert resp.status_code == 200
            body = resp.json()
            assert [m["server_id"] for m in body] == [server_id]
            assert body[0]["mini_program"]["pagepath"] == expected_page
            assert query.lower() in (body[0].get("snippet") or "").lower()
            assert "secret40" not in resp.text and "SECRET_REAL" not in resp.text

            mcp_res = server.call_tool_sync("wechat_core_search_all", {"query": query, "compact": True})
            mcp_match = next(m for m in mcp_res["results"] if m.get("server_id") == server_id)
            assert [m["server_id"] for m in mcp_res["results"] if m.get("server_id")] == [server_id]
            assert mcp_match["mini_program"]["pagepath"] == expected_page
            assert query.lower() in (mcp_match.get("snippet") or "").lower()
            serialized_mcp = json.dumps(mcp_res, ensure_ascii=False, default=str)
            assert "secret40" not in serialized_mcp and "SECRET_REAL" not in serialized_mcp

            cli_res = CliRunner().invoke(
                cli_main, ["find", query, "--json", "--compact", "-c", str(config)]
            )
            assert cli_res.exit_code == 0, cli_res.output
            payload = json.loads(cli_res.output)
            assert [m["server_id"] for m in payload["chats"]] == [server_id]
            assert payload["chats"][0]["mini_program"]["pagepath"] == expected_page
            assert query.lower() in (payload["chats"][0].get("snippet") or "").lower()
            assert "secret40" not in cli_res.output and "SECRET_REAL" not in cli_res.output

        assert client.get("/api/search", params={"q": "Hidden Description", "compact": "true"}).json() == []
        hidden_mcp = server.call_tool_sync("wechat_core_search_all", {"query": "Hidden Description", "compact": True})
        assert hidden_mcp["matches"] == 0
        hidden_cli = CliRunner().invoke(
            cli_main, ["find", "Hidden Description", "--json", "--compact", "-c", str(config)]
        )
        assert hidden_cli.exit_code == 0 and json.loads(hidden_cli.output)["chats"] == []

        mcp_messages = server.call_tool_sync("wechat_core_messages", {"session": "wxid_alice", "compact": True})
        mcp_card = next(m for m in mcp_messages["messages"] if m["server_id"] == 103)
        assert mcp_card["mini_program"]["appid"] == "wx_app_40"
        mcp_real = next(m for m in mcp_messages["messages"] if m["server_id"] == 107)
        assert mcp_real["content_kind"] == "mini_program"
        assert mcp_real["mini_program"]["username"] == "gh_real@app"
        assert "template_fields" not in mcp_real
        assert all(m["server_id"] not in (105, 106) for m in mcp_messages["messages"])
        rest_messages = client.get(
            "/api/chats/wxid_alice/messages", params={"compact": "true"}
        ).json()["messages"]
        rest_card = next(m for m in rest_messages if m["server_id"] == 103)
        assert rest_card["mini_program"]["username"] == "gh_shop_40@app"
        rest_real = next(m for m in rest_messages if m["server_id"] == 107)
        assert rest_real["content_kind"] == "mini_program"
        assert rest_real["mini_program"]["appid"] == "wx_real"
        assert "template_fields" not in rest_real
        assert all(m["server_id"] not in (105, 106) for m in rest_messages)


def test_exports_include_safe_mini_program_details_and_omit_query_secrets(tmp_path):
    xml = _mini_xml(
        40,
        title="Flight Status",
        des="Gate changed to B12",
        app_name="TravelApp",
        appid="wx_travel",
        username="gh_travel@app",
        pagepath="pages/flight?token=PAGE_SECRET&id=7",
        url="https://example.com/mini?token=URL_SECRET&keep=1",
    )
    msg = {
        "session": "wxid_alice",
        "local_id": 1,
        "server_id": 201,
        "create_time": 1710000000,
        "sender": "Alice",
        "sender_wxid": "wxid_alice",
        "type": 49,
        "sub_type": 40,
        "content": xml,
    }
    parsed = _parse_rich_content(msg)
    assert parsed["text"] == "[小程序:TravelApp] Flight Status — Gate changed to B12"
    assert parsed["mini_program"] == {
        "title": "Flight Status",
        "description": "Gate changed to B12",
        "app_name": "TravelApp",
        "appid": "wx_travel",
        "username": "gh_travel@app",
        "pagepath": "pages/flight",
    }
    assert parsed["url"] == "https://example.com/mini?keep=1"
    assert "SECRET" not in json.dumps(parsed, ensure_ascii=False)

    parsed_compact = _parse_rich_content({
        "content": "[小程序:TravelApp] Flight Status — Gate changed to B12",
        "content_kind": "mini_program",
        "title": "Flight Status",
        "app_name": "TravelApp",
        "mini_program": parsed["mini_program"],
    })
    assert parsed_compact["mini_program"]["pagepath"] == "pages/flight"
    assert parsed_compact["text"] == parsed["text"]

    md_result = export_obsidian_markdown("Alice", [msg], tmp_path / "vault")
    md_text = Path(md_result["path"]).read_text(encoding="utf-8")
    assert "[小程序:TravelApp] Flight Status — Gate changed to B12" in md_text
    assert "Mini program: appid: wx_travel · username: gh_travel@app · page: pages/flight" in md_text
    assert "PAGE_SECRET" not in md_text and "URL_SECRET" not in md_text and "token=" not in md_text

    html_path = export_offline_html_transcript("Alice", [msg], tmp_path / "chat.html")
    html_text = html_path.read_text(encoding="utf-8")
    assert "[小程序:TravelApp] Flight Status — Gate changed to B12" in html_text
    assert "Mini program: appid: wx_travel · username: gh_travel@app · page: pages/flight" in html_text
    assert "PAGE_SECRET" not in html_text and "URL_SECRET" not in html_text

    redacted = _parse_rich_content({
        "content": _mini_xml(
            40, title="Call 13800138000", des="Email ops@example.com", appid="wx_travel",
            username="gh_travel@app", pagepath="pages/flight?token=PAGE_SECRET",
        ),
        "type": 49,
    }, redact=True)
    serialized_redacted = json.dumps(redacted, ensure_ascii=False)
    assert "13800138000" not in serialized_redacted and "ops@example.com" not in serialized_redacted
    assert "PAGE_SECRET" not in serialized_redacted
    assert "[REDACTED_PHONE]" in redacted["text"] and "[REDACTED_EMAIL]" in redacted["text"]

    hidden_result = export_obsidian_markdown(
        "Alice", [msg], tmp_path / "vault_hidden",
        privacy_policy=PrivacyPolicy(excluded_contacts=("gh_travel@app",)),
    )
    hidden_text = Path(hidden_result["path"]).read_text(encoding="utf-8")
    assert "Flight Status" not in hidden_text and "TravelApp" not in hidden_text

    sync_result = sync_obsidian_vault(
        {"wxid_alice": [msg]}, tmp_path / "vault_sync",
        session_names={"wxid_alice": "Alice"}, clippings=True,
    )
    assert sync_result["clippings"]["created"] == 0
    sync_text = Path(sync_result["files"][0]["path"]).read_text(encoding="utf-8")
    assert "Mini program: appid: wx_travel · username: gh_travel@app · page: pages/flight" in sync_text
    assert "PAGE_SECRET" not in sync_text and "URL_SECRET" not in sync_text


def test_recall_and_relationship_helpers_keep_mini_program_details():
    xml = _mini_xml(
        40, title="Order Status", des="Track your order", appid="wx_test_app",
        username="gh_shop@app", pagepath="pages/order/index?token=SECRET_PAGE",
    )
    rec = RecallArchive._sanitize_recall_record({
        "content": xml, "sender_wxid": "wxid_alice", "media_path": None,
    })
    assert rec["content"] == "[小程序:ShopApp] Order Status"
    assert rec["mini_program"]["appid"] == "wx_test_app"
    assert rec["mini_program"]["pagepath"] == "pages/order/index"
    assert "SECRET_PAGE" not in json.dumps(rec, ensure_ascii=False, default=str)

    text, extras = _format_recalled_content(xml, 49, "wxid_alice", compact=True)
    assert text == rec["content"]
    assert extras["mini_program"]["username"] == "gh_shop@app"

    for subtype in (33, 36, 40, 44):
        assert _classify_appmsg_artifact(subtype, None, None, None) == "links"
    no_type = _mini_xml(40, include_type=False)
    assert _classify_appmsg_artifact(0, no_type, None, None) == "links"

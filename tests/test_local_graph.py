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

"""Synthetic two-shard graph projections and public read paths."""

from contextlib import closing
import json
import os
import sqlite3

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.config import load_send_config_fallback
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.memory import MemoryGraphError, MemoryGraphStore
from chatvault_mcp.memory.graph import LocalGraph
from chatvault_mcp.privacy_scope import PolicyProvider

ROOM = "team@chatroom"
DM = "alice"
GROUP_TABLE = md5_table(ROOM)
DM_TABLE = md5_table(DM)


def _insert(db, table, local, server, actor, text, *, ts=100, kind=1):
    db.execute(
        f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,0,NULL,?,NULL,0)', (local, server, kind, local, actor, ts, text)
    )


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("EXCLUDED_CONTACTS", "EXCLUDED_GROUPS", "EXCLUDED_TAGS", "CONFIG_FILE", "DECRYPTED_DIR"):
        for prefix in ("CHATVAULT_", "WECHAT_"):
            monkeypatch.delenv(prefix + key, raising=False)
    root = tmp_path / "decrypted"
    (root / "contact").mkdir(parents=True)
    (root / "message").mkdir()
    with closing(sqlite3.connect(root / "contact/contact.db")) as db, db:
        db.executescript("""
            CREATE TABLE contact(id INTEGER PRIMARY KEY, username, nick_name, remark, alias, tags);
            INSERT INTO contact VALUES(1,'alice','Alice','Alice A','',''),(2,'bob','Bob','','','internal'),
                                      (3,'team@chatroom','Team','','',''),(4,'self','Me','','','');
            CREATE TABLE chat_room(id INTEGER PRIMARY KEY, username);
            INSERT INTO chat_room VALUES(42,'team@chatroom');
            CREATE TABLE name2id(username);
            INSERT INTO name2id VALUES('bob'),('alice'),('self');
            CREATE TABLE chatroom_member(room_id, member_id);
            INSERT INTO chatroom_member VALUES(42,1),(42,2),(42,3),(42,4);
        """)
    for index in (0, 1):
        with closing(sqlite3.connect(root / f"message/message_{index}.db")) as db, db:
            db.execute("CREATE TABLE Name2Id(user_name TEXT)")
            db.executemany(
                "INSERT INTO Name2Id VALUES(?)",
                [(u,) for u in (["alice", "bob", "self"] if index == 0 else ["self", "alice", "bob"])],
            )
            for table in (DM_TABLE, GROUP_TABLE):
                db.execute(
                    f'CREATE TABLE "{table}"(local_id,server_id,local_type,sort_seq,real_sender_id,'
                    "create_time,status,source,message_content,compress_content,WCDB_CT_message_content)"
                )
            if index == 0:
                _insert(db, DM_TABLE, 1, 11, 1, "I will deliver 500 units of SKU-42 by Friday.")
                _insert(db, DM_TABLE, 2, 12, 3, "ordinary private text")
                _insert(db, GROUP_TABLE, 1, 11, 1, "Project Atlas")
                _insert(db, GROUP_TABLE, 2, 13, 2, "I prefer Project Secret over tea.")
                _insert(db, GROUP_TABLE, 3, 14, 99, "unknown actor")
                _insert(db, GROUP_TABLE, 4, 0, 1, "unconfirmed")
            else:
                _insert(db, GROUP_TABLE, 1, 11, 2, "Project Atlas")
                _insert(db, GROUP_TABLE, 5, 15, 2, "Actually, change qty from 500 to 400.", ts=101)
                _insert(db, GROUP_TABLE, 6, 16, 1, "Project Ignored", ts=102, kind=3)
    with HistoryReader(root) as reader:
        yield LocalGraph(reader, PolicyProvider())


@pytest.fixture
def context_graph(graph):
    for shard in graph.reader.shards.discover_shards():
        with closing(sqlite3.connect(shard)) as db, db:
            for table in (DM_TABLE, GROUP_TABLE):
                db.execute(f'DELETE FROM "{table}"')
    return graph


def _seed_context(graph):
    with closing(sqlite3.connect(graph.reader.msg_dir / "message_0.db")) as db, db:
        _insert(db, DM_TABLE, 10, 1101, 1, "I will deliver 500 units of SKU-42 by Friday.", ts=1000)
        _insert(db, DM_TABLE, 11, 1102, 1, "We decided to launch Project Atlas on June 1.", ts=1100)
        _insert(db, DM_TABLE, 12, 1103, 1, "I prefer email over Slack.", ts=1200)
        _insert(db, DM_TABLE, 13, 1104, 3, "I will deliver 20 units of SKU-7 by Friday.", ts=1300)
        _insert(db, DM_TABLE, 14, 1105, 1, "Actually, change qty from 500 to 300.", ts=2000)
        _insert(db, DM_TABLE, 15, 1106, 1, "Update: launch date changed from June 1 to June 15.", ts=2100)
        _insert(db, GROUP_TABLE, 20, 1201, 2, "I prefer tea over coffee.", ts=1150)
        _insert(db, GROUP_TABLE, 21, 1202, 1, "We decided to adopt 方案 B.", ts=1250)
        _insert(db, GROUP_TABLE, 22, 1203, 2, "I will ship 10 units of SKU-9 by Friday.", ts=1260)


def test_snapshot_queries_incremental_and_rebuild(graph):
    with pytest.raises(MemoryGraphError, match="update"):
        graph.query("stats")
    assert not graph.path.exists()
    result = graph.update()
    assert result == dict(
        people=3, groups=1, memberships=3, sessions=2, messages=6, topics=3, facts=3, processed=6, rebuilt=True
    )
    if os.name != "nt":
        assert graph.path.stat().st_mode & 0o777 == 0o600
    assert graph.update()["processed"] == 0
    assert [m["id"] for m in graph.query("members", "Team")["items"]] == ["alice", "bob", "self"]
    assert graph.query("members", "Team", offset=1, limit=1)["items"][0]["id"] == "bob"
    assert graph.query("groups")["items"][0]["messages"] == 4
    assert graph.query("people", "Alice A")["items"][0]["messages"] == 4
    assert [(m["id"], m["messages"]) for m in graph.query("neighbors", DM)["items"]] == [(ROOM, 2), ("self", 1)]
    assert len(graph.query("interactions", ROOM, limit=2)["items"]) == 2
    assert graph.query("topics", "Bob")["items"][0]["name"] == "Project Secret"
    assert graph.query("topics", "missing") == {"items": []}
    # A group correction cannot supersede the same actor's private commitment.
    assert [f["attributes"]["quantity"] for f in graph.query("facts", DM)["items"]] == [400, 500]
    with closing(sqlite3.connect(graph.reader.msg_dir / "message_1.db")) as db, db:
        _insert(db, DM_TABLE, 3, 17, 2, "Actually, change qty from 500 to 300.")
    with pytest.raises(MemoryGraphError, match="update"):
        graph.query("stats")
    assert graph.update()["processed"] == 1
    facts = graph.query("facts", DM, history=True)["items"]
    assert len(facts) == 3
    old = next(f for f in facts if f["session"] == DM and f["server_id"] == "11")
    assert old["superseded_by"] == next(f["id"] for f in facts if f["server_id"] == "17")
    assert graph.update(rebuild=True)["processed"] == 7
    assert graph.query("facts", DM, history=True)["items"] == facts


def test_backfill_edit_delete_and_membership_refresh(graph):
    graph.update()
    with closing(sqlite3.connect(graph.reader.msg_dir / "message_0.db")) as db, db:
        _insert(db, GROUP_TABLE, 7, 21, 1, "I will deliver 500 units of SKU-72.", ts=90)
        db.execute(f'UPDATE "{DM_TABLE}" SET message_content="Project Delta" WHERE local_id=1')
    assert graph.update()["processed"] == 7
    assert len(graph.query("facts", ROOM, history=True)["items"]) == 3
    assert {t["name"] for t in graph.query("topics", DM)["items"]} == {"Project Delta", "Project Atlas", "SKU-72"}
    with closing(sqlite3.connect(graph.reader.contact_db)) as db, db:
        db.execute("DELETE FROM chatroom_member WHERE member_id=1")
    for shard in graph.reader.shards.discover_shards():
        with closing(sqlite3.connect(shard)) as db, db:
            db.execute(f'DROP TABLE "{GROUP_TABLE}"')
    assert graph.update()["messages"] == 2
    assert graph.query("stats")["facts"] == 0
    assert graph.query("members", "Bob") == {"items": []}
    assert graph.query("topics")["items"][0]["name"] == "Project Delta"


def test_privacy_changes_block_stale_counts_and_purge_excluded_data(graph, monkeypatch):
    graph.update()
    monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", "internal")
    for view in ("stats", "facts", "topics", "neighbors"):
        with pytest.raises(MemoryGraphError, match="update"):
            graph.query(view, ROOM)
    assert graph.update()["messages"] == 5
    assert graph.query("stats")["memberships"] == 2
    assert graph.query("members", "bob") == {"items": []}
    with closing(sqlite3.connect(graph.path)) as db:
        dump = "\n".join(db.iterdump()).lower()
        assert all(x not in dump for x in ("project secret", "bob", "ordinary private text", "unknown actor"))
    with closing(sqlite3.connect(graph.reader.contact_db)) as db, db:
        db.execute("UPDATE contact SET tags='internal' WHERE username='alice'")
    with pytest.raises(MemoryGraphError):
        graph.query("people")
    assert graph.update()["messages"] == 1
    monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", "Team")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Me")
    assert graph.update()["groups"] == 0
    assert graph.query("stats")["messages"] == 0


def test_version_and_failure_atomicity(graph, monkeypatch):
    legacy = MemoryGraphStore(graph.path)
    legacy.ingest([dict(session="legacy", server_id=9, create_time=120, content="I prefer tea over coffee.")])
    assert graph.update()["rebuilt"]
    assert graph.query("facts", "legacy") == {"items": []}
    before = graph.query("facts")

    def failed(*args, **kwargs):
        raise sqlite3.DatabaseError("source read error")

    monkeypatch.setattr(graph.reader, "iter_transcript", failed)
    with pytest.raises(sqlite3.DatabaseError):
        graph.update(rebuild=True)
    assert graph.query("facts") == before
    with closing(sqlite3.connect(graph.path)) as db:
        db.execute("PRAGMA user_version=99")
    for rebuild in (True, False):
        with pytest.raises(MemoryGraphError, match="Unsupported"):
            graph.update(rebuild=rebuild)


def test_cli_facts_at_correction(graph):
    with closing(sqlite3.connect(graph.reader.msg_dir / "message_1.db")) as db, db:
        _insert(db, DM_TABLE, 3, 17, 2, "Actually, change qty from 500 to 300.", ts=120)
    graph.update()
    runner = CliRunner()

    def facts(*options):
        args = ["graph", "facts", "Alice A", "--db-dir", str(graph.reader.db_dir), "--json", *options]
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload == {"schema": "wechat.graph.v1", "view": "facts", "items": payload["items"]}
        return payload["items"]

    corrected, group, original = facts("--history")
    assert [f["attributes"]["quantity"] for f in (corrected, group, original)] == [300, 400, 500]
    assert facts("--at", "0") == []
    assert facts("--at", "100") == [original]
    assert facts("--at", "110") == [group, original]
    assert facts("--at", "110", "--limit", "1", "--offset", "1") == [original]
    assert facts("--at", "120") == [corrected, group]
    assert facts("--at", "130") == facts() == [corrected, group]


@pytest.mark.parametrize(("args", "error"), [
    (["facts", "--at", "yesterday"], "Invalid value for '--at'"),
    (["facts", "--at", "1.5"], "Invalid value for '--at'"),
    (["facts", "--at", "-1"], "Invalid value for '--at'"),
    (["facts", "--at", str(2**63)], "Invalid value for '--at'"),
    (["update", "--at", "0"], "--at only applies to facts"),
    (["facts", "--at", "100", "--history"], "--at and --history"),
])
def test_cli_rejects_invalid_graph_at(tmp_path, monkeypatch, args, error):
    monkeypatch.setenv("HOME", str(tmp_path))
    result = CliRunner().invoke(main, ["graph", *args])
    assert result.exit_code == 2
    assert error in result.output


def test_cli_config_and_safe_errors(graph, tmp_path):
    runner = CliRunner()
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"decrypted_dir": str(graph.reader.db_dir), "excluded_contacts": ["Alice A"]}))
    args = ["--config", str(cfg), "graph"]
    update = runner.invoke(main, [*args, "update", "--json"])
    assert update.exit_code == 0, update.output
    assert "Project" not in update.output and json.loads(update.output)["messages"] == 2
    assert json.loads(runner.invoke(main, [*args, "members", "Team"]).output)["items"][0]["id"] == "bob"
    assert runner.invoke(main, [*args, "neighbors"]).exit_code == 2
    assert runner.invoke(main, [*args, "topics", "--limit", "0"]).exit_code == 2
    cfg.write_text("{")
    error = runner.invoke(main, [*args, "stats"])
    assert error.exit_code != 0 and str(tmp_path) not in error.output


async def test_mcp_opt_in_read_only_live_policy(graph, monkeypatch):
    monkeypatch.setenv("CHATVAULT_DECRYPTED_DIR", str(graph.reader.db_dir))
    cfg = load_send_config_fallback()
    monkeypatch.setenv("CHATVAULT_MCP_GRAPH", "1")
    server = create_mcp_server(cfg, reader=graph.reader, read_only=True, spotlighting=False)

    async def read(uri):
        return json.loads((await server.read_resource("wechat-core://graph/" + uri))[0].content)

    assert (await read("stats"))["schema"] == "wechat.core.error.v1"
    assert not graph.path.exists()
    graph.update()
    assert (await read("stats"))["messages"] == 6
    assert (await read("topics/Bob"))["items"][0]["name"] == "Project Secret"
    assert (await read("facts/Bob"))["items"][0]["actor"] == "bob"
    _seed_context(graph)
    graph.update()
    context = await read("context/Bob")
    assert context["schema"] == "wechat.graph.v1" and context["view"] == "context"
    assert context["target"]["id"] == "bob"
    assert [f["attributes"]["quantity"] for f in context["groups"]["commitments"]] == [10]
    assert (await read("context/Team"))["schema"] == "wechat.core.error.v1"
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Bob")
    assert (await read("topics/Bob"))["schema"] == "wechat.core.error.v1"
    graph.update()
    assert (await read("context/Bob"))["target"] is None
    graph.update()
    assert (await read("topics/Bob"))["items"] == []


def test_stream_large_session_wal_and_truncation(graph):
    """A changed WAL with a fixed main database must invalidate old totals."""
    with closing(sqlite3.connect(graph.reader.msg_dir / "message_1.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        with db:
            for i in range(1000):
                _insert(db, DM_TABLE, i + 5, i + 1000, 2, "项目：星河", ts=110)
            _insert(db, DM_TABLE, 1010, 3000, 2, "Project Oversize " + "a" * 5000, ts=111)
        assert graph.update()["messages"] == 1007
        topic = graph.query("topics", limit=1)["items"][0]
        assert topic == {"kind": "project", "name": "星河", "messages": 1000, "sessions": 1}
        with db:
            db.execute(f'DELETE FROM "{DM_TABLE}" WHERE server_id>=1000')
        with pytest.raises(MemoryGraphError, match="update"):
            graph.query("stats")
        assert graph.update()["processed"] == 2
        assert graph.query("stats")["topics"] == 3


def test_update_refuses_changed_scope_or_ambiguous_target(graph, monkeypatch):
    with closing(sqlite3.connect(graph.reader.contact_db)) as db, db:
        db.execute("UPDATE contact SET remark='Bob' WHERE username='self'")
    graph.update()
    with pytest.raises(MemoryGraphError, match="Ambiguous"):
        graph.query("facts", "Bob")
    assert len(graph.query("people", "bob")["items"]) == 1
    original = graph.reader.iter_transcript

    def changing(session):
        yield from original(session)
        monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", DM_TABLE)

    monkeypatch.setattr(graph.reader, "iter_transcript", changing)
    with pytest.raises(MemoryGraphError, match="changed"):
        graph.update(rebuild=True)
    with pytest.raises(MemoryGraphError, match="update"):
        graph.query("facts")
    assert graph.update()["messages"] == 2
    assert graph.query("members", "alice") == {"items": []}


def test_unknown_database_and_symlink_are_never_overwritten(graph):
    graph.path.parent.mkdir()
    with closing(sqlite3.connect(graph.path)) as db:
        db.execute("CREATE TABLE unrelated(data TEXT)")
    for version in (0, 1):
        with closing(sqlite3.connect(graph.path)) as db:
            db.execute(f"PRAGMA user_version={version}")
        before = graph.path.read_bytes()
        with pytest.raises(MemoryGraphError, match="Unrecognized"):
            graph.update(rebuild=True)
        assert graph.path.read_bytes() == before
    graph.path.unlink()
    graph.path.symlink_to(graph.reader.contact_db)
    with pytest.raises(OSError):
        graph.update()
    with pytest.raises(OSError):
        graph.query("stats")


def _context(graph, target, **kwargs):
    return graph.query("context", target, **kwargs)


def test_context_card_groups_facts_and_time_boundaries(context_graph):
    _seed_context(context_graph)
    context_graph.update()
    card = _context(context_graph, "Alice A")
    assert card["target"] == {"id": "alice", "name": "Alice A", "kind": "person"}
    assert set(card["groups"]) == {"commitments", "decisions", "preferences"}
    assert [f["attributes"]["quantity"] for f in card["groups"]["commitments"]] == [300, 20]
    assert "June 15" in card["groups"]["decisions"][0]["summary"]
    assert "方案 B" in card["groups"]["decisions"][1]["summary"]
    assert len(card["groups"]["preferences"]) == 1
    assert card["groups"]["preferences"][0]["attributes"]["preferred"] == "email"
    dumped = json.dumps(card)
    assert "tea over coffee" not in dumped and "SKU-9" not in dumped and "bob" not in dumped.lower()

    commitment = card["groups"]["commitments"][0]
    assert commitment["id"]
    assert commitment["session"] == DM
    assert commitment["actor"] == "alice"
    assert commitment["server_id"] == "1105"
    assert commitment["local_id"] == "14"
    assert commitment["valid_from"] == 2000 and commitment["valid_to"] is None
    group_decision = card["groups"]["decisions"][1]
    assert group_decision["session"] == ROOM
    assert group_decision["actor"] == "alice"
    self_commitment = card["groups"]["commitments"][1]
    assert self_commitment["session"] == DM and self_commitment["actor"] == "self"

    before = _context(context_graph, "Alice A", at=0)
    assert before["target"]["id"] == "alice"
    assert all(items == [] for items in before["groups"].values())
    start = _context(context_graph, "Alice A", at=1000)
    assert [f["attributes"]["quantity"] for f in start["groups"]["commitments"]] == [500]
    assert start["groups"]["decisions"] == [] and start["groups"]["preferences"] == []
    just_before = _context(context_graph, "Alice A", at=1999)
    assert [f["attributes"]["quantity"] for f in just_before["groups"]["commitments"]] == [20, 500]
    assert [f["attributes"]["date"] for f in just_before["groups"]["decisions"] if "date" in f["attributes"]] == ["June 1"]
    assert all("June 15" not in f["summary"] for f in just_before["groups"]["decisions"])
    corrected = _context(context_graph, "Alice A", at=2000)
    assert [f["attributes"]["quantity"] for f in corrected["groups"]["commitments"]] == [300, 20]
    assert [f["attributes"]["date"] for f in corrected["groups"]["decisions"] if "date" in f["attributes"]] == ["June 1"]
    decision_cut = _context(context_graph, "Alice A", at=2100)
    assert decision_cut["groups"]["decisions"][0]["attributes"]["date"] == "June 15"
    assert "方案 B" in decision_cut["groups"]["decisions"][1]["summary"]
    assert _context(context_graph, "Alice A", at=9999) == card


def test_context_limits_and_empty_resolution(context_graph):
    _seed_context(context_graph)
    context_graph.update()
    full = _context(context_graph, "Alice A")
    assert [len(full["groups"][key]) for key in ("commitments", "decisions", "preferences")] == [2, 2, 1]
    limited = _context(context_graph, "Alice A", limit=1)
    assert [len(limited["groups"][key]) for key in ("commitments", "decisions", "preferences")] == [1, 1, 1]
    assert limited["groups"]["commitments"][0]["attributes"]["quantity"] == 300
    assert "June 15" in limited["groups"]["decisions"][0]["summary"]
    assert limited == _context(context_graph, "Alice A", limit=1)
    next_page = _context(context_graph, "Alice A", limit=1, offset=1)
    assert next_page["groups"]["commitments"][0]["attributes"]["quantity"] == 20
    assert next_page["groups"]["decisions"][0]["session"] == ROOM
    assert next_page["groups"]["preferences"] == []

    assert _context(context_graph, "missing") == {
        "target": None,
        "groups": {"commitments": [], "decisions": [], "preferences": []},
    }
    with pytest.raises(MemoryGraphError, match="contact"):
        _context(context_graph, "Team")
    with closing(sqlite3.connect(context_graph.reader.contact_db)) as db, db:
        db.execute("UPDATE contact SET remark='Bob' WHERE username='self'")
    context_graph.update()
    with pytest.raises(MemoryGraphError, match="Ambiguous"):
        _context(context_graph, "Bob")
    assert _context(context_graph, "bob")["target"]["id"] == "bob"
    exact = _context(context_graph, "self")
    assert exact["target"] == {"id": "self", "name": "Bob", "kind": "person"}
    assert [f["attributes"]["quantity"] for f in exact["groups"]["commitments"]] == [20]


def test_context_privacy_exclusions(context_graph, monkeypatch):
    _seed_context(context_graph)
    context_graph.update()
    baseline = _context(context_graph, "Alice A")
    assert "tea over coffee" not in json.dumps(baseline) and "SKU-9" not in json.dumps(baseline)
    assert any("tea over coffee" in f["summary"] for f in _context(context_graph, "Bob")["groups"]["preferences"])
    monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", "internal")
    with pytest.raises(MemoryGraphError, match="update"):
        _context(context_graph, "Alice A")
    context_graph.update()
    without_bob = _context(context_graph, "Alice A")
    dumped = json.dumps(without_bob)
    assert without_bob["target"]["id"] == "alice"
    assert "tea over coffee" not in dumped and "SKU-9" not in dumped and "bob" not in dumped.lower()
    assert any("方案" in f["summary"] for f in without_bob["groups"]["decisions"])
    assert _context(context_graph, "Bob") == {
        "target": None,
        "groups": {"commitments": [], "decisions": [], "preferences": []},
    }

    monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", "Team")
    context_graph.update()
    without_group = _context(context_graph, "Alice A")
    assert "方案" not in json.dumps(without_group, ensure_ascii=False)
    assert all(
        item["session"] != ROOM
        for items in without_group["groups"].values() for item in items
    )

    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", "Alice A")
    context_graph.update()
    empty = _context(context_graph, "Alice A")
    assert empty == {
        "target": None,
        "groups": {"commitments": [], "decisions": [], "preferences": []},
    }
    assert "Alice" not in json.dumps(empty)


def test_cli_context_card_and_errors(context_graph):
    _seed_context(context_graph)
    context_graph.update()
    runner = CliRunner()
    base = ["graph", "context", "Alice A", "--db-dir", str(context_graph.reader.db_dir)]
    result = runner.invoke(main, [*base, "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["schema"] == "wechat.graph.v1" and payload["view"] == "context"
    assert payload["target"]["id"] == "alice"
    assert [f["attributes"]["quantity"] for f in payload["groups"]["commitments"]] == [300, 20]
    at_result = runner.invoke(main, [*base, "--at", "2000", "--json"])
    assert at_result.exit_code == 0, at_result.output
    assert [f["attributes"]["quantity"] for f in json.loads(at_result.output)["groups"]["commitments"]] == [300, 20]
    early = runner.invoke(main, [*base, "--at", "0", "--json"])
    assert early.exit_code == 0, early.output
    assert all(items == [] for items in json.loads(early.output)["groups"].values())
    assert runner.invoke(main, ["graph", "context", "--db-dir", str(context_graph.reader.db_dir)]).exit_code == 2
    assert runner.invoke(main, [*base, "--history"]).exit_code == 2
    missing = runner.invoke(main, ["graph", "context", "missing", "--db-dir", str(context_graph.reader.db_dir), "--json"])
    assert missing.exit_code == 0, missing.output
    assert json.loads(missing.output)["target"] is None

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

"""Synthetic, isolated acceptance tests for the workflow CLI."""

import csv
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from click.testing import CliRunner

from chatvault_mcp.cli import main
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.workflow.runner import Runner

EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "workflow"
EVENTS = [json.loads(line) for line in (EXAMPLE / "events.jsonl").read_text(encoding="utf-8").splitlines()]
APPROVER = ("--approver", "ops_owner")


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rules.json").write_bytes((EXAMPLE / "rules.json").read_bytes())
    (tmp_path / "archive.json").write_text("{}", encoding="utf-8")
    return tmp_path / ".chatvault-workflow"


ARGS = ["--config", "archive.json", "workflow", "--rules", "rules.json"]


def invoke(*args, error=None):
    result = CliRunner().invoke(main, [*ARGS, *args])
    if error is not None:
        assert result.exit_code == 1 and error in result.output, (result.output, result.exception)
        return result.output
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.output)


def evaluate(*events, error=None):
    Path("input.json").write_text(json.dumps(events), encoding="utf-8")
    return invoke("evaluate", "--input", "input.json", error=error)


def test_examples_approval_gate_and_replay(work):
    args = ("evaluate", "--input", str(EXAMPLE / "events.jsonl"))
    preview = invoke(*args, "--dry-run")
    assert not work.exists()
    saved = invoke(*args)
    assert preview["proposals"] == saved["proposals"]
    old, order, packing = saved["proposals"]
    assert old["reason"] == "superseded"
    invoke("approve", old["proposal_id"], *APPROVER, error="Error")
    key = order["proposal_id"]
    ledger = work / "ledger.json"
    original = ledger.read_bytes()
    proposal = invoke("show", key)
    assert proposal["supersedes"] == old["proposal_id"]
    assert len(proposal["evidence"]) == 2
    for private in ("buyer_a", "sample-sales", "还是昨天", "修正"):
        assert private not in original.decode() and private not in str(proposal)
    row = invoke("dry-run", key)["would_write"]
    assert row["quantity"] == 600 and row["color"] == "黑色"
    invoke("execute", key, error="approval required")
    invoke("approve", key, "--approver", "other", error="approver_not_allowed")
    assert original == ledger.read_bytes()
    invoke("approve", key, *APPROVER)
    invoke("approve", key, "--approver", "reviewer_b", error="different approver")
    assert not list(work.glob("*.jsonl"))
    first = invoke("execute", key)
    assert first["state"] == "applied"
    saved_inode = ledger.stat().st_ino
    assert invoke("execute", key) == first
    assert invoke(*args)["duplicates"] == 3
    assert ledger.stat().st_ino == saved_inode
    assert [e["event"] for e in first["audit"]] == ["previewed", "approved", "apply_started", "applied"]
    assert json.loads((work / "orders.jsonl").read_bytes()) == row
    if os.name != "nt":
        assert ledger.stat().st_mode & 0o777 == (work / "orders.jsonl").stat().st_mode & 0o777 == 0o600
    other = packing["proposal_id"]
    invoke("approve", other, *APPROVER)
    assert invoke("reject", other, *APPROVER)["state"] == "rejected"
    invoke("approve", other, *APPROVER, error="rejected")
    invoke("execute", other, error="rejected")
    assert not (work / "packing.csv").exists()


def test_correction_cancellation_and_ambiguity_across_invocations(work):
    original = evaluate(EVENTS[0])["proposals"][0]["proposal_id"]
    invoke("approve", original, *APPROVER)
    changed = evaluate(EVENTS[1])["proposals"][0]["proposal_id"]
    assert invoke("show", changed)["post_state"]["color"] == "黑色"
    assert invoke("show", original)["superseded_by"] == changed
    invoke("execute", original, error="failed")
    invoke("approve", changed, *APPROVER)
    cancelled = dict(EVENTS[1], message_id="cancel", text="取消刚才的修改")
    unclear = dict(EVENTS[1], message_id="unclear", text="数量改成500，改成600")
    results = evaluate(cancelled, unclear)["proposals"]
    assert [p["state"] for p in results] == ["cancelled", "needs_clarification"]
    assert evaluate(cancelled, unclear)["duplicates"] == 2
    invoke("execute", changed, error="failed")
    for p in results:
        invoke("approve", p["proposal_id"], *APPROVER, error="cannot approve")
    assert not (work / "orders.jsonl").exists()


def test_strict_rules_batch_and_approval_binding(work):
    assert evaluate(dict(EVENTS[0], sender="stranger"), dict(EVENTS[2], text="数量改成900"))["proposals"] == []
    evaluate(EVENTS[1], dict(EVENTS[1], text="数量改成800"), error="reused")
    evaluate(EVENTS[1], dict(EVENTS[0], text="数量改成0"), error="below_min")
    assert invoke("list")["proposals"] == []
    key = evaluate(EVENTS[1])["proposals"][0]["proposal_id"]
    invoke("approve", key, *APPROVER)
    rules = json.loads(Path("rules.json").read_bytes())
    for kind, error in (("csv", "Rules changed"), ("webhook", "Invalid Rules")):
        rules["adapters"]["orders"]["type"] = kind
        Path("rules.json").write_text(json.dumps(rules), encoding="utf-8")
        invoke("execute", key, error=error)
    Path("rules.json").write_bytes((EXAMPLE / "rules.json").read_bytes())
    ledger = work / "ledger.json"
    original = json.loads(ledger.read_bytes())
    changed = json.loads(ledger.read_bytes())
    proposal = changed["records"][0]["proposal"]
    proposal["post_state"]["quantity"] = proposal["diff"][0]["after"] = 800
    ledger.write_text(json.dumps(changed), encoding="utf-8")
    invoke("execute", key, error="invalid stored proposal binding")
    original["audit"].pop()
    ledger.write_text(json.dumps(original), encoding="utf-8")
    invoke("execute", key, error="Missing approval")
    assert not (work / "orders.jsonl").exists()


def test_csv_concurrent_execution_and_revision_check(work):
    key = evaluate(EVENTS[2])["proposals"][0]["proposal_id"]
    invoke("approve", key, *APPROVER)
    command = [sys.executable, "-c", "from chatvault_mcp.cli import main; main()", *ARGS, "execute", key]
    processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
    for process in processes:
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr
        assert json.loads(stdout)["attempts"] == 1
    output = work / "packing.csv"
    original = output.read_bytes()
    next_message = dict(EVENTS[2], message_id="next", text="PK-02 数量改成100件")
    second = evaluate(next_message)["proposals"][0]["proposal_id"]
    assert invoke("show", second)["pre_state"]["quantity"] == 80
    invoke("approve", second, *APPROVER)
    output.write_bytes(b"external edit")
    invoke("execute", second, error="differs")
    assert output.read_bytes() == b"external edit"
    output.write_bytes(original)
    invoke("execute", second)
    with output.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [(r["revision"], r["quantity"]) for r in rows] == [("2", "80"), ("3", "100")]


def test_resume_after_export_before_final_ledger_save(work, monkeypatch):
    key = evaluate(EVENTS[0])["proposals"][0]["proposal_id"]
    invoke("approve", key, *APPROVER)
    save = Runner.save

    def interrupt_after_publish(self):
        if self.stored.executing is None:
            raise OSError("simulated lost acknowledgement")
        save(self)

    with monkeypatch.context() as patch:
        patch.setattr(Runner, "save", interrupt_after_publish)
        invoke("execute", key, error="I/O failed")
    output = work / "orders.jsonl"
    inode = output.stat().st_ino
    assert invoke("list")["proposals"][0]["interrupted"]
    invoke("reject", key, *APPROVER, error="Interrupted")
    evaluate(EVENTS[1], error="Interrupted")
    assert invoke("execute", key)["state"] == "applied"
    assert output.stat().st_ino == inode
    assert json.loads(output.read_bytes())["proposal_id"] == key


def test_decrypted_text_and_privacy_scope(work):
    db_dir = Path("archive")
    (db_dir / "message").mkdir(parents=True)
    table = md5_table("sample-sales")
    with closing(sqlite3.connect(db_dir / "message/message_0.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)")
        db.execute("INSERT INTO Name2Id VALUES('buyer_a',0)")
        db.execute(
            f'CREATE TABLE "{table}"(local_id, server_id, local_type, sort_seq, real_sender_id, '
            "create_time, status, source, message_content, compress_content, WCDB_CT_message_content)"
        )
        db.executemany(
            f'INSERT INTO "{table}" VALUES(?,0,?,1,1,?,3,NULL,?,NULL,0)',
            [
                (1, 1, 10, "数量改成800"),
                (2, 1, 20, "数量改成700"),
                (3, 3, 30, "数量改成400"),
            ],
        )
    args = ("evaluate", "--db-dir", str(db_dir), "--since", "20")
    assert invoke(*args)["proposals"][0]["summary"].endswith("300→700")
    assert invoke(*args)["duplicates"] == 1
    with closing(sqlite3.connect(db_dir / "message/message_0.db")) as db, db:
        db.executemany(
            f'INSERT INTO "{table}" VALUES(?,0,1,1,1,40,3,NULL,?,NULL,0)', [(n, "数量改成200") for n in range(4, 1004)]
        )
    invoke(*args, error="Narrow")
    assert len(invoke("list")["proposals"]) == 1
    Path("archive.json").write_text(json.dumps({"excluded_contacts": ["buyer_a"]}), encoding="utf-8")
    assert invoke(*args, "--until", "30")["proposals"] == []

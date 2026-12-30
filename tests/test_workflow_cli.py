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


def test_compensation_requires_new_approval_and_preserves_history(work):
    key = evaluate(*EVENTS[:2])["proposals"][-1]["proposal_id"]
    invoke("approve", key, *APPROVER)
    invoke("compensate", key, error="applied")
    original = invoke("execute", key)
    output = work / "orders.jsonl"
    first = output.read_bytes()
    reverse = invoke("compensate", key)
    undo = reverse["proposal_id"]
    assert undo != key and reverse["state"] == "preview" and reverse["approver"] is None
    assert reverse["evidence"][0]["kind"] == "operation" and reverse["evidence"][0]["ref_id"] == key
    assert reverse["pre_state"] == original["post_state"]
    assert reverse["post_state"] == original["pre_state"]
    assert reverse["preconditions"] == {"expected_revision": 2, "expected_fields": original["post_state"]}
    assert invoke("compensate", key) == reverse
    assert evaluate(*EVENTS[:2])["proposals"][-1]["proposal_id"] == key
    invoke("execute", undo, error="approval required")
    invoke("approve", undo, "--approver", "other", error="approver_not_allowed")
    row = invoke("dry-run", undo)["would_write"]
    assert row == {"proposal_id": undo, "target": original["target"], "revision": 3, **original["pre_state"]}
    invoke("approve", undo, "--approver", "reviewer_b")
    assert output.read_bytes() == first
    applied = invoke("execute", undo)
    assert applied["state"] == "applied" and applied["approver"] == "reviewer_b"
    assert invoke("compensate", key) == invoke("execute", undo) == applied
    assert invoke("show", key) == original
    assert output.read_bytes().startswith(first)
    assert json.loads(output.read_bytes()[len(first) :]) == row
    for private in ("buyer_a", "sample-sales", "还是昨天", "修正"):
        assert private not in str(applied) and private not in (work / "ledger.json").read_text(encoding="utf-8")


def test_compensation_rejection_is_final_and_checks_export(work):
    key = evaluate(EVENTS[2])["proposals"][0]["proposal_id"]
    invoke("approve", key, *APPROVER)
    invoke("execute", key)
    output = work / "packing.csv"
    first = output.read_bytes()
    output.write_bytes(b"external edit")
    invoke("compensate", key, error="differs")
    assert len(invoke("list")["proposals"]) == 1
    output.write_bytes(first)
    undo = invoke("compensate", key)["proposal_id"]
    invoke("approve", undo, *APPROVER)
    rejected = invoke("reject", undo, *APPROVER)
    assert rejected["state"] == "rejected" and invoke("compensate", key) == rejected
    invoke("approve", undo, *APPROVER, error="rejected")
    invoke("execute", undo, error="rejected")
    assert output.read_bytes() == first


@pytest.mark.parametrize("stage", ["before_preview", "before_approval", "before_execute"])
def test_compensation_refuses_stale_revision_even_if_values_match(work, stage):
    key = evaluate(EVENTS[2])["proposals"][0]["proposal_id"]
    invoke("approve", key, *APPROVER)
    invoke("execute", key)
    if stage != "before_preview":
        undo = invoke("compensate", key)["proposal_id"]
        if stage == "before_execute":
            invoke("approve", undo, *APPROVER)
    for quantity in (100, 80):
        event = dict(EVENTS[2], message_id=f"next-{quantity}", text=f"PK-02 数量改成{quantity}件")
        change = evaluate(event)["proposals"][0]["proposal_id"]
        invoke("approve", change, *APPROVER)
        invoke("execute", change)
    files = [work / "ledger.json", work / "packing.csv"]
    before = [path.read_bytes() for path in files]
    invoke("compensate", key, error="stale")
    if stage != "before_preview":
        invoke("approve", undo, *APPROVER, error="stale")
    if stage == "before_execute":
        invoke("dry-run", undo, error="stale")
        invoke("execute", undo, error="stale")
    assert [path.read_bytes() for path in files] == before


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
    before = _files(work)
    interrupted = invoke("review")["proposals"][0]
    assert interrupted["interrupted"] and not interrupted["fresh"]
    assert interrupted["conflicts"] == ["interrupted"]
    assert _files(work) == before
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


def _files(root: Path):
    if not root.exists():
        return {}
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_review_pending_changes_and_compensation_are_bounded_and_read_only(work):
    assert invoke("review") == {
        "limit": 20,
        "total": 0,
        "truncated": False,
        "proposals": [],
        "row_conflicts": [],
    }
    assert not work.exists()
    evaluate(*EVENTS)
    before = _files(work)
    view = invoke("review")
    assert _files(work) == before
    assert view["limit"] == 20 and view["total"] == 2 and view["truncated"] is False
    order, packing = view["proposals"]
    assert order["proposal_id"] == "prop-480c51f79a65fe5e10f8c1a3"
    assert order["state"] == "preview" and order["kind"] == "ordinary"
    assert order["adapter"] == "orders" and order["target"] == "orders/ORD-1001"
    assert order["output"] == "orders.jsonl"
    assert order["revision"] == 2 and order["preconditions"]["expected_revision"] == 1
    assert order["pre_state"]["quantity"] == 300 and order["post_state"]["quantity"] == 600
    assert {change["field"]: (change["before"], change["after"]) for change in order["diff"]} == {
        "color": ("蓝色", "黑色"),
        "quantity": (300, 600),
        "quote_status": ("quoted", "pending_requote"),
        "quote_version": (3, 4),
    }
    assert len(order["evidence"]) == 2 and all(item["sha256"] for item in order["evidence"])
    assert order["fresh"] is True and order["conflicts"] == []
    assert packing["output"] == "packing.csv"
    assert packing["revision"] == 2
    assert packing["diff"] == [{"field": "quantity", "before": 40, "after": 80}]
    assert packing["fresh"] is True and not view["row_conflicts"]
    text = json.dumps(view, ensure_ascii=False)
    for private in ("buyer_a", "sample-sales", "sample-warehouse", "planner_b", "还是昨天", "修正"):
        assert private not in text

    invoke("approve", order["proposal_id"], *APPROVER)
    approved = invoke("review")["proposals"][0]
    assert approved["state"] == "approved" and approved["approver"] == "ops_owner" and approved["fresh"] is True
    invoke("execute", order["proposal_id"])
    undo = invoke("compensate", order["proposal_id"])
    before = _files(work)
    reverse_view = invoke("review")
    assert _files(work) == before
    assert reverse_view["total"] == 2
    undo_item = next(item for item in reverse_view["proposals"] if item["proposal_id"] == undo["proposal_id"])
    assert undo_item["kind"] == "compensation"
    assert all(undo_item[k] == order[k] for k in ("adapter", "target", "output"))
    assert undo_item["revision"] == 3 and undo_item["preconditions"]["expected_revision"] == 2
    assert {change["field"]: (change["before"], change["after"]) for change in undo_item["diff"]} == {
        "color": ("黑色", "蓝色"),
        "quantity": (600, 300),
        "quote_status": ("pending_requote", "quoted"),
        "quote_version": (4, 3),
    }
    assert undo_item["evidence"][0]["kind"] == "operation"
    assert undo_item["evidence"][0]["ref_id"] == order["proposal_id"]
    assert undo_item["fresh"] is True and undo_item["conflicts"] == []


def test_review_flags_same_row_proposals_stale_revisions_and_export_conflicts(work):
    key = evaluate(EVENTS[1])["proposals"][0]["proposal_id"]
    invoke("approve", key, *APPROVER)
    invoke("execute", key)
    undo = invoke("compensate", key)["proposal_id"]
    newer = evaluate(dict(EVENTS[1], message_id="m-next", text="数量改成700"))["proposals"][0]["proposal_id"]
    before = _files(work)
    view = invoke("review")
    assert _files(work) == before
    assert view["total"] == 2 and view["truncated"] is False
    assert len(view["row_conflicts"]) == 1
    conflict = view["row_conflicts"][0]
    assert conflict["adapter"] == "orders" and conflict["target"] == "orders/ORD-1001"
    assert set(conflict["proposal_ids"]) == {undo, newer}
    limited = invoke("review", "--limit", "1")
    assert limited["truncated"] and newer not in json.dumps(limited)
    assert limited["row_conflicts"][0]["total"] == 2
    assert limited["proposals"][0]["conflicts"] == ["same_row"]
    assert _files(work) == before
    for item in view["proposals"]:
        assert item["fresh"] is False
        assert "same_row" in item["conflicts"]
        assert "stale" not in item["conflicts"]

    invoke("approve", newer, *APPROVER)
    invoke("execute", newer)
    stale = invoke("review")
    assert stale["total"] == 1 and not stale["row_conflicts"]
    stale_item = stale["proposals"][0]
    assert stale_item["proposal_id"] == undo
    assert stale_item["fresh"] is False
    assert "stale" in stale_item["conflicts"]

    next_key = evaluate(dict(EVENTS[1], message_id="m-export", text="数量改成800"))["proposals"][0]["proposal_id"]
    output = work / "orders.jsonl"
    output.write_bytes(output.read_bytes() + b"external edit\n")
    before = _files(work)
    conflict_view = invoke("review")
    assert _files(work) == before
    item = next(i for i in conflict_view["proposals"] if i["proposal_id"] == next_key)
    assert item["fresh"] is False
    assert "export_conflict" in item["conflicts"]


def test_review_limits_and_malformed_inputs_do_not_write(work):
    evaluate(*EVENTS)
    before = _files(work)
    one = invoke("review", "--limit", "1")
    assert one["limit"] == 1 and one["total"] == 2 and one["truncated"] is True
    assert [item["target"] for item in one["proposals"]] == ["orders/ORD-1001"]
    full = invoke("review", "--limit", "100")
    assert full["limit"] == 100 and full["total"] == 2 and full["truncated"] is False
    for value in ("0", "-1", "101", "two"):
        result = CliRunner().invoke(main, [*ARGS, "review", "--limit", value])
        assert result.exit_code != 0, (value, result.output)
        assert _files(work) == before

    ledger = work / "ledger.json"
    corrupted = ledger.read_bytes()
    ledger.write_bytes(b"{not json")
    try:
        result = CliRunner().invoke(main, [*ARGS, "review"])
        assert result.exit_code == 1 and "Invalid" in result.output
        assert ledger.read_bytes() == b"{not json"
        data = json.loads(corrupted)
        data["records"][0]["proposal"]["post_state"]["quantity"] = 999
        ledger.write_text(json.dumps(data), encoding="utf-8")
        assert CliRunner().invoke(main, [*ARGS, "review"]).exit_code == 1
    finally:
        ledger.write_bytes(corrupted)

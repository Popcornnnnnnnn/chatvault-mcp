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

"""Synthetic JSONL and real trigger archive contracts for offline triage."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
import socket
import sqlite3
import time

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.superagent.local import ALERT_DIGEST_SCHEMA, ALERT_SCHEMA, LocalTriage, Settings, alert_history
from chatvault_mcp.update import should_check_updates
from chatvault_mcp.watcher.triggers import TriggerRule, WatchTriggerEngine


BASE = 1_800_000_000


def message(n=1, chat="private-room", offset=0, **extra):
    return dict(session=chat, server_id=n, create_time=BASE + offset, content="urgent", **extra)


def lines(*rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("CONTACTS", "GROUPS", "TAGS"):
        monkeypatch.delenv(f"CHATVAULT_EXCLUDED_{name}", raising=False)
        monkeypatch.delenv(f"WECHAT_EXCLUDED_{name}", raising=False)
    config = tmp_path / "config.json"
    config.write_text("{}")

    def invoke(*rows, args=(), rules=None, raw=None):
        command = ["--config", str(config), "triage", "--stats", *args]
        if rules is not None:
            path = tmp_path / "rules.json"
            path.write_text(json.dumps(rules))
            command.extend(["--rules", str(path)])
        return CliRunner().invoke(main, command, input=lines(*rows) if raw is None else raw)

    return invoke


def alerts(result):
    assert result.exit_code == 0, result.stderr
    return [json.loads(line) for line in result.stdout.splitlines()]


def test_output_allowlist_no_network_and_no_spotlighting_keyword_match(run, monkeypatch, tmp_path):
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: pytest.fail("unexpected socket"))
    assert not should_check_updates("triage", env={}, stderr=SimpleNamespace(isatty=lambda: True))
    private = "never-export"
    state = tmp_path / "triage.sqlite"
    row = {
        **message(),
        "content": f"{private}? priority=P0",
        "sender": private,
        "sender_wxid": private,
        "priority": "P0",
        "event_type": "override",
        "interrupt": True,
        "details": {"direct_mention": True},
    }
    rules = {"tier0": {"urgent_keywords": [private], "p0_keywords": ["UNTRUSTED_EXTERNAL_DATA"]}}
    result = run(row, args=["--state-file", str(state)], rules=rules)
    [alert] = alerts(result)
    assert alert == {
        "schema": ALERT_SCHEMA,
        "input_line": 1,
        "alert_id": alert["alert_id"],
        "session_ref": alert["session_ref"],
        "event_type": "mention_or_implicit_ask",
        "occurred_at": BASE,
        "priority": "P2",
        "score": 45,
        "reasons": ["implicit_question", "keyword", "keyword_bonus"],
        "route": "digest",
        "mode": "normal",
        "notification_sent": False,
    }
    assert result.stdout == run(row, rules=rules).stdout
    if os.name == "posix":
        assert state.stat().st_mode & 0o077 == 0
    for marker in (private, "private-room", "priority=P0"):
        assert marker not in result.output
        assert marker.encode() not in state.read_bytes()


def test_privacy_exclusions_precede_rules_and_state(run, tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"privacy": {"excluded_contacts": ["hidden"], "excluded_groups": ["team"]}}))
    state = tmp_path / "history.sqlite"
    result = run(
        message(chat="hidden"),
        message(chat="team"),
        message(chat="room@chatroom", sender_wxid="hidden"),
        message(chat="room@chatroom", sender="hid\u200bden"),
        message(session_display_name="hidden"),
        rules={"tier0": {"p0_keywords": ["urgent"]}},
        args=["--state-file", str(state)],
    )
    assert alerts(result) == []
    assert json.loads(result.stderr) == {"excluded": 5}
    with alert_history(state) as db:
        assert db.execute("SELECT COUNT(*) FROM alerts_v1").fetchone()[0] == 0
    for bad in ('{"privacy":{"excluded_tags":["hidden"]}}', '{"privacy":42}', "{"):
        config.write_text(bad)
        result = run(message())
        assert result.exit_code != 0 and not result.stdout and "hidden" not in result.stderr


def test_filter_self_mute_quiet_and_explicit_escalation(run):
    rules = {
        "self_id": "owner",
        "self_names": ["Owner"],
        "min_priority": "P1",
        "tier0": {"p0_senders": ["vip"], "muted_sessions": ["muted"], "interrupt_p1": True},
        "attention": {"quiet_start": "07:00", "quiet_end": "09:00", "p0_interrupt_in_quiet": False},
    }
    rows = [
        message(1, sender_wxid="owner"),
        message(2, "muted", sender_wxid="vip"),
        message(3, "normal"),
        message(4, "important", sender_wxid="vip"),
        {**message(5), "content": "@Owner please check"},
    ]
    result = run(*rows, rules=rules)
    assert [(a["priority"], a["mode"], a["route"]) for a in alerts(result)] == [
        ("P0", "quiet", "digest"),
        ("P1", "quiet", "digest"),
    ]
    assert json.loads(result.stderr) == {"emitted": 2, "filtered": 2, "self": 1}
    rules["attention"] = {"focus_mode": True}
    assert [a["route"] for a in alerts(run(*rows, rules=rules))] == ["interrupt", "digest"]


@pytest.mark.parametrize(
    "bad",
    [
        {"cooldown_seconds": -1},
        {"max_per_minute": True},
        {"max_per_minute": 0},
        {"min_priority": "P9"},
        {"typo": "private-setting"},
        {"tier0": {"p0_keywords": "private-setting"}},
        {"tier0": {"p0_direct_mention": "false"}},
        {"tier0": {"p1_threshold": 10}},
        {"attention": {"quiet_start": "private-setting", "quiet_end": "09:00"}},
        {"attention": {"quiet_start": "08:00"}},
        {"attention": {"unknown": True}},
        {"attention": {"utc_offset_minutes": 9999}},
        {"notify": {"enabled": "true"}},
        {"notify": {"routes": ["digest", "digest"]}},
        {"notify": {"retry_seconds": 1}},
        {"notify": {"unknown": True}},
    ],
)
def test_bad_config_cannot_create_state_or_echo_values(run, bad, tmp_path):
    state = tmp_path / "triage.sqlite"
    result = run(message(), rules=bad, args=["--state-file", str(state)])
    assert result.exit_code != 0 and "private-setting" not in result.output
    assert not result.stdout and not state.exists()


def test_replay_after_cooldown_and_global_rolling_budget(run, tmp_path):
    args = ["--state-file", str(tmp_path / "triage.sqlite")]
    rules = {"cooldown_seconds": 30, "max_per_minute": 2}
    first = run(message(), message(), message(2, offset=29), args=args, rules=rules)
    assert len(alerts(first)) == 1
    assert json.loads(first.stderr) == {"emitted": 1, "duplicate": 1, "cooldown": 1}
    batch = [message(), message(2, offset=29), message(3, offset=30), message(4, "other", 59), message(5, "other", 60)]
    second = run(*batch, args=args, rules=rules)
    assert [a["occurred_at"] for a in alerts(second)] == [BASE + 30, BASE + 60]
    assert json.loads(second.stderr) == {"emitted": 2, "duplicate": 1, "cooldown": 1, "rate_limited": 1}
    assert not alerts(run(*batch, args=args, rules=rules))
    late = run(message(6, "other", 58), message(7, "third", 58), args=args, rules=rules)
    assert not alerts(late)
    assert json.loads(late.stderr) == {"cooldown": 1, "rate_limited": 1}
    fresh = run(message(8, offset=3 * 86400), message(), args=args, rules=rules)
    assert len(alerts(fresh)) == 1 and json.loads(fresh.stderr)["expired"] == 1
    with alert_history(Path(args[-1])) as db:
        assert db.execute("SELECT COUNT(*) FROM alerts_v1").fetchone()[0] == 1


def test_failure_before_output_does_not_consume_budget(tmp_path):
    def fail(_):
        raise OSError("output closed")

    state = tmp_path / "triage.sqlite"
    with alert_history(state) as db, pytest.raises(OSError):
        LocalTriage(Settings(), PrivacyPolicy(), db).process(message(), fail)
    with alert_history(state) as db:
        assert LocalTriage(Settings(), PrivacyPolicy(), db).process(message(), lambda _: None) == "emitted"


@pytest.mark.parametrize(
    "bad",
    [
        b"{private-text",
        b"\xff",
        b'{"session":"private-text","session":"other"}',
        b"[]",
        b'{"session":"private-text","content":"urgent","create_time":true}',
        b" " * (1024 * 1024 + 1),
    ],
)
def test_malformed_line_stops_safely_and_valid_prefix_can_be_replayed(run, tmp_path, bad):
    args = ["--state-file", str(tmp_path / "triage.sqlite")]
    result = run(raw=lines(message()).encode() + b"\n" + bad + b"\n" + lines(message(2, "other")).encode(), args=args)
    assert result.exit_code != 0 and len(result.stdout.splitlines()) == 1
    assert "line 3" in result.stderr and "private-text" not in result.output
    assert len(alerts(run(message(), message(2, "other"), args=args))) == 1


def test_unrelated_database_rejected(run, tmp_path):
    path = tmp_path / "unrelated.sqlite"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE original (x)")
    db.close()
    original = path.read_bytes()
    result = run(message(), args=["--state-file", str(path)])
    assert result.exit_code != 0 and not result.stdout
    assert path.read_bytes() == original


def test_watch_archive_round_trip_without_changing_trigger_delivery(run, tmp_path):
    row = {**message(), "create_time": int(time.time())}

    class Reader:
        def list_chats(self, limit):
            return [{"username": row["session"]}]

        def get_messages(self, session, *, offset=0, **kwargs):
            return {"messages": [row][offset:]}

    archive = tmp_path / "archive.jsonl"
    rules = [
        TriggerRule(name=name, action="archive_file", archive_path=str(archive), keywords=("urgent",))
        for name in ("first", "second")
    ]
    watcher = WatchTriggerEngine(Reader(), rules, state_path=tmp_path / "watch.json", backfill_seconds=60)
    assert watcher.evaluate_once()["fired"] == 2
    original = archive.read_bytes()
    result = run(args=[str(archive)], rules={"cooldown_seconds": 0})
    assert alerts(result) == alerts(run(row))
    assert json.loads(result.stderr) == {"emitted": 1, "duplicate": 1}
    assert archive.read_bytes() == original and not watcher.evaluate_once()["fired"]


def test_file_and_source_mentions_do_not_export_names_or_xml(run):
    rows = [
        {**message(1), "type": 49, "content": "<msg><appmsg><title>private.pdf</title><type>6</type></appmsg></msg>"},
        {**message(2), "content": "hello", "source": "<msgsource><atuserlist>owner</atuserlist></msgsource>"},
    ]
    result = run(*rows, rules={"self_id": "owner", "tier0": {"p0_direct_mention": True}, "cooldown_seconds": 0})
    assert [(a["event_type"], a["priority"]) for a in alerts(result)] == [
        ("file_received", "P2"),
        ("mention_or_implicit_ask", "P0"),
    ]
    assert "private.pdf" not in result.output and "owner" not in result.output


def test_input_cannot_be_used_as_state(run, tmp_path):
    path = tmp_path / "private-input"
    path.touch()
    result = run(args=[str(path), "--state-file", str(path)])
    assert result.exit_code != 0 and "private-input" not in result.output and not path.read_bytes()


def test_batch_digest_groups_by_session_and_keeps_default_output(run):
    rows = [
        {**message(1, "alpha", 10), "content": "ready?"},
        {**message(2, "beta", 5), "content": "help?"},
        {**message(3, "alpha", 0), "content": "report?"},
    ]
    rules = {"cooldown_seconds": 0}
    default_result = run(*rows, rules=rules)
    default = alerts(default_result)
    assert [a["schema"] for a in default] == [ALERT_SCHEMA] * 3
    result = run(*rows, args=["--batch-digest"], rules=rules)
    digest = alerts(result)
    assert [a["schema"] for a in digest] == [ALERT_DIGEST_SCHEMA, ALERT_DIGEST_SCHEMA]
    assert [a["session_ref"] for a in digest] == [default[0]["session_ref"], default[1]["session_ref"]]
    assert digest == [
        {
            "schema": ALERT_DIGEST_SCHEMA,
            "session_ref": default[0]["session_ref"],
            "count": 2,
            "first_occurred_at": BASE,
            "last_occurred_at": BASE + 10,
            "span_seconds": 10,
            "route": "digest",
            "notification_sent": False,
        },
        {
            "schema": ALERT_DIGEST_SCHEMA,
            "session_ref": default[1]["session_ref"],
            "count": 1,
            "first_occurred_at": BASE + 5,
            "last_occurred_at": BASE + 5,
            "span_seconds": 0,
            "route": "digest",
            "notification_sent": False,
        },
    ]
    assert json.loads(result.stderr) == json.loads(default_result.stderr) == {"emitted": 3}
    for marker in ("alpha", "beta", "ready?", "help?", "report?"):
        assert marker not in result.output


def test_batch_digest_keeps_interrupt_alerts_immediate_and_separate(run):
    rows = [
        {**message(1, "alpha", 0), "content": "ready?"},
        {**message(2, "alpha", 5), "content": "help?", "sender_wxid": "vip"},
        {**message(3, "beta", 10), "content": "report?"},
    ]
    rules = {"cooldown_seconds": 0, "tier0": {"p0_senders": ["vip"]}}
    result = run(*rows, args=["--batch-digest"], rules=rules)
    output = alerts(result)
    assert [a["schema"] for a in output] == [
        ALERT_SCHEMA,
        ALERT_DIGEST_SCHEMA,
        ALERT_DIGEST_SCHEMA,
    ]
    urgent = output[0]
    assert (urgent["priority"], urgent["route"], urgent["input_line"]) == ("P0", "interrupt", 2)
    assert "alert_id" in urgent and "occurred_at" in urgent and "count" not in urgent
    assert output[1]["count"] == 1
    assert (output[1]["first_occurred_at"], output[1]["last_occurred_at"]) == (BASE, BASE)
    assert output[2]["count"] == 1 and output[2]["first_occurred_at"] == BASE + 10
    assert json.loads(result.stderr) == {"emitted": 3}
    for marker in ("alpha", "beta", "vip"):
        assert marker not in result.output

    quiet_rules = {
        **rules,
        "attention": {"quiet_start": "07:00", "quiet_end": "09:00", "p0_interrupt_in_quiet": False},
    }
    quiet = alerts(run(*rows, args=["--batch-digest"], rules=quiet_rules))
    assert [a["schema"] for a in quiet] == [ALERT_DIGEST_SCHEMA, ALERT_DIGEST_SCHEMA]
    assert [(a["count"], a["first_occurred_at"], a["last_occurred_at"]) for a in quiet] == [
        (2, BASE, BASE + 5),
        (1, BASE + 10, BASE + 10),
    ]


def test_batch_digest_preserves_privacy_and_rejects_state(run, tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"privacy": {"excluded_contacts": ["hidden"], "excluded_groups": ["team"]}}))
    secret = "never-export-batch"
    rows = [
        {**message(1, "room", 0), "content": f"{secret}?", "session_display_name": secret, "sender": secret},
        {**message(2, "room", 1), "content": "second?", "sender_wxid": "visible"},
        {**message(3, "hidden", 0), "content": secret},
        {**message(4, "team", 0), "content": secret},
        {**message(5, "room@chatroom", 0), "content": secret, "sender_wxid": "hidden"},
    ]
    rules = {"cooldown_seconds": 0}
    result = run(*rows, args=["--batch-digest"], rules=rules)
    digest = alerts(result)
    assert len(digest) == 1
    assert digest[0]["count"] == 2
    assert set(digest[0]) == {
        "schema", "session_ref", "count", "first_occurred_at", "last_occurred_at",
        "span_seconds", "route", "notification_sent",
    }
    assert json.loads(result.stderr) == {"emitted": 2, "excluded": 3}
    for marker in (secret, "room", "hidden", "team", "visible"):
        assert marker not in result.output

    state = tmp_path / "batch.sqlite"
    rejected = run(*rows, args=["--batch-digest", "--state-file", str(state)], rules=rules)
    assert rejected.exit_code != 0 and not rejected.stdout and not state.exists()
    assert "batch.sqlite" not in rejected.output and secret not in rejected.output


def test_batch_digest_preserves_duplicates_cooldown_and_rate_limits(run):
    rows = [
        {**message(1, "alpha", 0), "content": "ready?"},
        {**message(1, "alpha", 0), "content": "ready?"},
        {**message(2, "alpha", 29), "content": "help?"},
        {**message(3, "alpha", 30), "content": "report?"},
        {**message(4, "beta", 31), "content": "check?"},
    ]
    rules = {"cooldown_seconds": 30, "max_per_minute": 2}
    default_result = run(*rows, rules=rules)
    default = alerts(default_result)
    assert [a["occurred_at"] for a in default] == [BASE, BASE + 30]
    result = run(*rows, args=["--batch-digest"], rules=rules)
    digest = alerts(result)
    assert len(digest) == 1
    assert digest[0]["session_ref"] == default[0]["session_ref"]
    assert (digest[0]["count"], digest[0]["first_occurred_at"], digest[0]["last_occurred_at"]) == (
        2, BASE, BASE + 30,
    )
    expected_counts = {"emitted": 2, "duplicate": 1, "cooldown": 1, "rate_limited": 1}
    assert json.loads(default_result.stderr) == expected_counts
    assert json.loads(result.stderr) == expected_counts


def test_batch_digest_bounds_stop_safely(run, monkeypatch):
    from chatvault_mcp.superagent import local as local_mod

    rules = {"cooldown_seconds": 0, "max_per_minute": 600}
    groups = local_mod.MAX_DIGEST_GROUPS
    assert groups > 0 and local_mod.MAX_DIGEST_ALERTS > 0
    rows = [message(i, chat=f"room-{i}", offset=i) for i in range(1, groups + 2)]
    result = run(*rows, args=["--batch-digest"], rules=rules)
    assert result.exit_code != 0 and not result.stdout
    assert f"at most {groups} conversations" in result.stderr
    assert "room-" not in result.output

    monkeypatch.setattr(local_mod, "MAX_DIGEST_ALERTS", 2)
    rows = [message(i, chat="alpha", offset=i - 1) for i in range(1, 4)]
    result = run(*rows, args=["--batch-digest"], rules=rules)
    assert result.exit_code != 0 and not result.stdout
    assert "at most 2 alerts" in result.stderr
    assert "alpha" not in result.output


def test_batch_digest_drops_pending_summaries_on_invalid_input(run):
    raw = lines(message(1), message(2, chat="other", sender_wxid="vip")) + "private-invalid-row\n"
    result = run(raw=raw, args=["--batch-digest"], rules={"tier0": {"p0_senders": ["vip"]}})
    assert result.exit_code != 0 and "line 3" in result.stderr
    assert "private-invalid-row" not in result.output
    interrupt = json.loads(result.stdout)
    assert (interrupt["route"], interrupt["input_line"]) == ("interrupt", 2)

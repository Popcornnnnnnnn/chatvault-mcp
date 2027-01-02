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

"""Contract for opt-in watch triage, using synthetic decrypted snapshots."""

from contextlib import closing
from dataclasses import replace
import json
import os
import shutil
import sqlite3

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.crypto.sync import SyncSummary
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.privacy_scope import PrivacyMetadataError
from chatvault_mcp.superagent.local import LocalTriage, alert_history
from chatvault_mcp.superagent.watch import WatchTriage
from tests.test_security_wave import _build_synthetic_db


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg, reader = _build_synthetic_db(tmp_path)
    reader.close()
    cfg.excluded_tags = ["secret"]
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"cooldown_seconds": 0, "attention": {"focus_mode": True}}))
    return cfg, rules


def append(cfg, sid, at, *, sender=1, session="room_team@chatroom", shard=0, source=""):
    with closing(sqlite3.connect(cfg.decrypted_dir / f"message/message_{shard}.db")) as db, db:
        db.execute(
            f'INSERT INTO "{md5_table(session)}" VALUES(?, ?, 1, 1, ?, ?, 2, ?, ?, NULL, 0, 0)',
            (sid, sid, sender, at, source, "private-canary?"),
        )


def summaries(path):
    with closing(sqlite3.connect(path)) as db:
        return [json.loads(row[0]) for row in db.execute("SELECT summary FROM alerts_v1 ORDER BY rowid")]


def test_cli_opt_in_and_private_output(workspace, monkeypatch):
    cfg, rules = workspace
    monkeypatch.setattr("chatvault_mcp.cli.load_config", lambda **kwargs: cfg)

    def watch(manager, *, on_cycle, **kwargs):
        on_cycle(SyncSummary(up_to_date=1), "initial")
        append(cfg, 4001, 1800000000)
        append(cfg, 4002, 1800000000, sender=2)
        append(cfg, 4003, 1800000000, sender=3)
        append(cfg, 4004, 1800000000, sender=2, session="wxid_secret_bob")
        append(cfg, 4005, 1800000000, sender=99)
        on_cycle(SyncSummary(synced=1), "incremental")
        on_cycle(SyncSummary(up_to_date=1), "periodic_full")

    monkeypatch.setattr("chatvault_mcp.cli.run_sync_watch", watch)
    runner = CliRunner()
    off = runner.invoke(main, ["sync", "--watch"])
    assert off.exit_code == 0 and "superagent" not in off.output.lower()
    assert not (cfg.runtime_dir / "superagent").exists()
    args = ["sync", "--superagent-rules", str(rules)]
    assert runner.invoke(main, args).exit_code == 2
    result = runner.invoke(main, [*args, "--watch"])
    assert result.exit_code == 0, result.output
    assert result.output.count("superagent: interrupt=0 digest=1") == 1, result.output
    path = WatchTriage(cfg, rules).path
    (alert,) = summaries(path)
    assert alert["mode"] == "focus" and alert["route"] == "digest"
    assert alert["notification_sent"] is False
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    for sensitive in ("private-canary", "wxid_", "room_team", "Alice", "BobSecret"):
        assert sensitive not in result.output and sensitive.encode() not in path.read_bytes()
    listed = runner.invoke(main, ["triage", "--rules", str(rules), "--list-watch"])
    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.output) == alert
    limited = runner.invoke(main, ["triage", "--rules", str(rules), "--list-watch", "--limit", "1"])
    assert limited.exit_code == 0 and json.loads(limited.output) == alert
    assert runner.invoke(main, ["triage", "--list-watch"]).exit_code == 1
    assert runner.invoke(
        main, ["triage", "--rules", str(rules), "--list-watch", "--batch-digest"],
    ).exit_code == 1


def test_list_watch_handles_empty_missing_and_invalid_state(workspace, monkeypatch, tmp_path):
    cfg, rules = workspace
    monkeypatch.setattr("chatvault_mcp.cli.load_config", lambda **kwargs: cfg)
    runner = CliRunner()
    missing = runner.invoke(main, ["triage", "--rules", str(rules), "--list-watch"])
    assert missing.exit_code == 0 and not missing.output
    watcher = WatchTriage(cfg, rules)
    watcher.path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(watcher.path)) as db, db:
        db.execute("CREATE TABLE alerts_v1 (id TEXT, chat TEXT, at INTEGER, summary TEXT)")
        db.execute("INSERT INTO alerts_v1 VALUES ('bad', 'chat', 1, 'not-json')")
    invalid = runner.invoke(main, ["triage", "--rules", str(rules), "--list-watch"])
    assert invalid.exit_code == 1 and "not-json" not in invalid.output
    assert runner.invoke(
        main, ["triage", "--rules", str(rules), "--list-watch", "other.jsonl"],
    ).exit_code == 1


def test_notify_metadata_retry_dedupe_and_readback(workspace):
    cfg, rules = workspace
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "attention": {"focus_mode": True},
        "notify": {"enabled": True, "routes": ["digest"], "retry_seconds": 5, "max_attempts": 2},
    }))
    watcher = WatchTriage(cfg, rules)
    assert not watcher.evaluate_once()
    append(cfg, 4050, 1800000000)
    assert watcher.evaluate_once() == {"digest": 1}
    with closing(sqlite3.connect(watcher.path)) as db:
        assert db.execute("SELECT status, attempts FROM notifications_v1").fetchone() == ("pending", 0)
    calls = []

    def notifier(**kwargs):
        calls.append(kwargs)
        return "notify_error"

    assert watcher.notify_once(now=1000, notifier=notifier) == {"retry": 1}
    assert len(calls) == 1
    assert not watcher.alerts()[0]["notification_sent"]
    assert not watcher.notify_once(now=1004, notifier=lambda **kw: calls.append(kw) or "notified_test")
    assert len(calls) == 1

    def success(**kwargs):
        calls.append(kwargs)
        return "notified_test"

    assert watcher.notify_once(now=1005, notifier=success) == {"sent": 1}
    assert watcher.alerts()[0]["notification_sent"] is True
    assert not watcher.notify_once(now=2000, notifier=success)
    assert len(calls) == 2
    assert calls[0] == {
        "title": "ChatVault · P2", "message": calls[0]["message"], "subtitle": "mention_or_implicit_ask",
        "platform": calls[0]["platform"],
    }
    for sensitive in ("private-canary", "wxid_", "room_team", "Alice", "BobSecret"):
        assert sensitive not in json.dumps(calls, ensure_ascii=False)


def test_notify_abandons_after_attempts_and_respects_routes(workspace):
    cfg, rules = workspace
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "notify": {"enabled": True, "retry_seconds": 5, "max_attempts": 2},
    }))
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once()
    append(cfg, 4060, 1800000000)
    assert watcher.evaluate_once() == {"digest": 1}
    calls = []
    assert not watcher.notify_once(now=0, notifier=lambda **kw: calls.append(kw) or "notify_error")
    with closing(sqlite3.connect(watcher.path)) as db:
        assert db.execute("SELECT status FROM notifications_v1").fetchone() is None
    rules.write_text(json.dumps({
        "cooldown_seconds": 0, "notify": {"enabled": True, "routes": ["digest"], "retry_seconds": 5, "max_attempts": 2},
    }))
    watcher = WatchTriage(cfg, rules)
    append(cfg, 4061, 1800000001)
    assert watcher.evaluate_once() == {"digest": 1}
    assert watcher.notify_once(now=1000, notifier=lambda **kw: calls.append(kw) or "notify_error") == {"retry": 1}
    assert watcher.notify_once(now=1005, notifier=lambda **kw: calls.append(kw) or "notify_error") == {"abandoned": 1}
    assert not watcher.notify_once(now=2000, notifier=lambda **kw: calls.append(kw) or "notified_test")
    assert len(calls) == 2


def test_cli_watch_notification_output_is_metadata_only(workspace, monkeypatch):
    cfg, rules = workspace
    rules.write_text(json.dumps({
        "cooldown_seconds": 0, "attention": {"focus_mode": True},
        "notify": {"enabled": True, "routes": ["digest"]},
    }))
    calls = []

    def notify(**kwargs):
        calls.append(kwargs)
        return "notified_osascript"

    monkeypatch.setattr("chatvault_mcp.superagent.watch.send_notification", notify)
    monkeypatch.setattr("chatvault_mcp.cli.load_config", lambda **kwargs: cfg)

    def watch(manager, *, on_cycle, **kwargs):
        on_cycle(SyncSummary(up_to_date=1), "initial")
        append(cfg, 4070, 1800000000)
        on_cycle(SyncSummary(synced=1), "incremental")

    monkeypatch.setattr("chatvault_mcp.cli.run_sync_watch", watch)
    result = CliRunner().invoke(main, ["sync", "--watch", "--superagent-rules", str(rules)])
    assert result.exit_code == 0, result.output
    assert "superagent notify: sent=1" in result.output
    assert len(calls) == 1
    for sensitive in ("private-canary", "wxid_", "room_team", "Alice", "BobSecret"):
        assert sensitive not in result.output and sensitive not in json.dumps(calls, ensure_ascii=False)


def test_daemon_carries_superagent_rules(workspace, tmp_path):
    from chatvault_mcp import daemon
    rules = tmp_path / "triage rules.json"
    rules.write_text("{}")
    plist = daemon.build_launchagent_plist(
        label="test.superagent", config_file=tmp_path / "config.json", superagent_rules=rules,
    )
    args = plist["ProgramArguments"]
    assert args[args.index("--superagent-rules") + 1] == str(rules.absolute())
    path = tmp_path / "test.superagent.plist"
    path.write_bytes(daemon.render_launchagent_plist(
        label="test.superagent", config_file=tmp_path / "config.json", superagent_rules=rules,
    ))
    status = tmp_path / "status"
    assert daemon._installed_status_path(path, "test.superagent", tmp_path / "config.json") is not None


def test_list_watch_handles_empty_missing_and_invalid_state(workspace, monkeypatch, tmp_path):
    cfg, rules = workspace
    watchers = [WatchTriage(c, rules) for c in (cfg, replace(cfg, wxid="other"), replace(cfg, db_dir=tmp_path))]
    assert len({w.path for w in watchers}) == 3
    for watcher in watchers:
        assert not watcher.evaluate_once()
    append(cfg, 4010, 1800000000)
    assert watchers[0].evaluate_once() == {"digest": 1}
    append(cfg, 4010, 1800000000)  # Same server message delivered again.
    append(cfg, 4011, 1700000000)  # Delayed beyond the offline replay window.
    append(cfg, 4012, 1700000000)  # Same-second sibling.
    restarted = WatchTriage(cfg, rules)
    assert restarted.evaluate_once() == {"digest": 2}
    assert not WatchTriage(cfg, rules).evaluate_once()
    for other in watchers[1:]:
        assert other.evaluate_once() == {"digest": 3}
        assert summaries(other.path) == summaries(restarted.path)
    assert [a["occurred_at"] for a in summaries(restarted.path)] == [1800000000, 1700000000, 1700000000]


def test_failed_cycle_rolls_back_alerts_and_position(workspace, monkeypatch):
    cfg, rules = workspace
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once()
    append(cfg, 4020, 1800000000)
    append(cfg, 4021, 1800000001)

    classify = LocalTriage.classify

    def fail(self, row):
        if row["server_id"] == 4021:
            raise RuntimeError("private-canary")
        return classify(self, row)

    with monkeypatch.context() as patch:
        patch.setattr(LocalTriage, "classify", fail)
        with pytest.raises(RuntimeError, match="private-canary"):
            watcher.evaluate_once()
    assert not summaries(watcher.path)
    assert WatchTriage(cfg, rules).evaluate_once() == {"digest": 2}


def test_invalid_rules_fail_before_watch(workspace, monkeypatch):
    cfg, rules = workspace
    rules.write_text('{"attention":{"focus_mode":"private-value"}}')
    monkeypatch.setattr("chatvault_mcp.cli.load_config", lambda **kwargs: cfg)
    monkeypatch.setattr("chatvault_mcp.cli.run_sync_watch", lambda *a, **kw: pytest.fail("watch started"))
    res = CliRunner().invoke(main, ["sync", "--watch", "--superagent-rules", str(rules)])
    assert res.exit_code == 1 and "SuperAgent rules" in res.output and "private-value" not in res.output
    assert not (cfg.runtime_dir / "superagent").exists()


def test_privacy_metadata_failure_does_not_advance_checkpoint(workspace):
    cfg, rules = workspace
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once()
    append(cfg, 4030, 1800000000)
    append(cfg, 4031, 1800000000, sender=2)
    contact = cfg.decrypted_dir / "contact/contact.db"
    saved = contact.rename(contact.with_suffix(".offline"))
    with pytest.raises(PrivacyMetadataError):
        watcher.evaluate_once()
    assert not summaries(watcher.path)
    saved.rename(contact)
    assert watcher.evaluate_once() == {"digest": 1}


def test_same_chat_across_shards_and_source_mention(workspace):
    cfg, rules = workspace
    rules.write_text(json.dumps({"tier0": {"p0_direct_mention": True}, "cooldown_seconds": 0}))
    directory = cfg.decrypted_dir / "message"
    shutil.copyfile(directory / "message_0.db", directory / "message_3.db")
    watcher = WatchTriage(cfg, rules)
    assert not watcher.evaluate_once()
    append(cfg, 4040, 1800000000)
    append(cfg, 4040, 1800000000, shard=3)
    append(cfg, 4041, 1800000000, shard=3, source="<msgsource><atuserlist>wxid_self</atuserlist></msgsource>")
    assert watcher.evaluate_once() == {"digest": 1, "interrupt": 1}
    assert not WatchTriage(cfg, rules).evaluate_once()
    assert [alert["priority"] for alert in summaries(watcher.path)] == ["P2", "P0"]


def test_scheduled_digest_batches_retries_and_dedupes(workspace):
    cfg, rules = workspace
    base = 1798761600  # 2027-01-01 00:00 UTC
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "max_per_minute": 100,
        "attention": {"focus_mode": True},
        "notify": {
            "enabled": True,
            "routes": ["digest"],
            "retry_seconds": 5,
            "max_attempts": 2,
            "digest_times": ["12:00", "18:00"],
        },
    }))
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once(now=base + 10 * 3600)
    append(cfg, 4101, base + 11 * 3600)
    append(cfg, 4102, base + 11 * 3600 + 60)
    assert watcher.evaluate_once(now=base + 11 * 3600 + 60) == {"digest": 2}
    with closing(sqlite3.connect(watcher.path)) as db:
        assert db.execute(
            "SELECT next_attempt_at FROM notifications_v1 ORDER BY next_attempt_at", (),
        ).fetchall() == [(base + 12 * 3600,), (base + 12 * 3600,)]
    calls = []

    def notifier(**kwargs):
        calls.append(kwargs)
        return "notify_error"

    assert not watcher.notify_once(now=base + 12 * 3600 - 1, notifier=notifier)
    assert watcher.notify_once(now=base + 12 * 3600, notifier=notifier) == {"retry": 2}
    assert len(calls) == 1
    assert calls[0]["title"] == "ChatVault · digest (2)"
    assert "2 alerts" in calls[0]["message"] and "1 conversations" in calls[0]["message"]
    assert not any(alert["notification_sent"] for alert in watcher.alerts())

    def success(**kwargs):
        calls.append(kwargs)
        return "notified_test"

    assert watcher.notify_once(now=base + 12 * 3600 + 5, notifier=success) == {"sent": 2}
    assert all(alert["notification_sent"] for alert in watcher.alerts())
    assert len(calls) == 2
    assert not watcher.notify_once(now=base + 12 * 3600 + 10, notifier=success)
    assert len(calls) == 2

    append(cfg, 4103, base + 13 * 3600)
    assert watcher.evaluate_once(now=base + 13 * 3600) == {"digest": 1}
    assert watcher.notify_once(now=base + 18 * 3600, notifier=success) == {"sent": 1}
    assert calls[-1]["title"] == "ChatVault · digest (1)"
    assert len(calls) == 3


def test_scheduled_digest_utc_offset_and_policy_validation(workspace):
    cfg, rules = workspace
    base = 1798761600  # 2027-01-01 00:00 UTC
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "attention": {"focus_mode": True},
        "notify": {
            "enabled": True,
            "routes": ["digest"],
            "digest_times": ["12:00"],
            "utc_offset_minutes": 480,
        },
    }))
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once(now=base + 2 * 3600)
    append(cfg, 4201, base + 3 * 3600)  # 11:00 local (UTC+8), next slot 12:00
    assert watcher.evaluate_once(now=base + 3 * 3600) == {"digest": 1}
    calls = []
    assert not watcher.notify_once(now=base + 4 * 3600 - 1, notifier=lambda **kw: calls.append(kw) or "notified_test")
    assert watcher.notify_once(now=base + 4 * 3600, notifier=lambda **kw: calls.append(kw) or "notified_test") == {"sent": 1}
    assert calls[0]["title"] == "ChatVault · digest (1)"

    for bad in (
        {"digest_times": ["9:00"]},
        {"digest_times": ["12:00", "12:00"]},
        {"digest_times": ["24:00"]},
        {"digest_times": ["12:60"]},
        {"utc_offset_minutes": 841},
        {"utc_offset_minutes": -841},
    ):
        data = {"notify": {"enabled": False, **bad}}
        rules.write_text(json.dumps(data))
        with pytest.raises(ValueError):
            WatchTriage(cfg, rules)


def test_scheduled_digest_late_alert_uses_sync_time(workspace):
    cfg, rules = workspace
    base = 1798761600  # 2027-01-01 00:00 UTC
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "attention": {"focus_mode": True},
        "notify": {"enabled": True, "routes": ["digest"], "digest_times": ["12:00", "18:00"]},
    }))
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once(now=base + 11 * 3600)
    append(cfg, 4301, base + 11 * 3600 + 59 * 60)  # message at 11:59 UTC
    assert watcher.evaluate_once(now=base + 12 * 3600 + 60) == {"digest": 1}
    calls = []
    assert not watcher.notify_once(now=base + 12 * 3600 + 120, notifier=lambda **kw: calls.append(kw) or "notified_test")
    assert watcher.notify_once(now=base + 18 * 3600, notifier=lambda **kw: calls.append(kw) or "notified_test") == {"sent": 1}
    assert len(calls) == 1


def test_scheduled_digest_keeps_slot_and_all_due_alerts_together(workspace):
    cfg, rules = workspace
    base = 1798761600
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "max_per_minute": 600,
        "attention": {"focus_mode": True},
        "notify": {
            "enabled": True,
            "routes": ["digest"],
            "retry_seconds": 5,
            "max_attempts": 2,
            "digest_times": ["12:00", "18:00"],
        },
    }))
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once(now=base + 10 * 3600)
    for index in range(101):
        append(cfg, 4400 + index, base + 11 * 3600 + index)
    assert watcher.evaluate_once(now=base + 11 * 3600 + 200) == {"digest": 101}
    calls = []
    assert watcher.notify_once(
        now=base + 12 * 3600, notifier=lambda **kw: calls.append(kw) or "notify_error",
    ) == {"retry": 101}
    assert len(calls) == 1 and calls[0]["title"] == "ChatVault · digest (101)"
    assert "101 alerts" in calls[0]["message"]
    assert watcher.notify_once(
        now=base + 12 * 3600 + 5, notifier=lambda **kw: calls.append(kw) or "notified_test",
    ) == {"sent": 101}
    assert len(calls) == 2 and calls[-1]["title"] == "ChatVault · digest (101)"
    assert all(alert["notification_sent"] for alert in watcher.alerts(limit=200))

    # Two different slots failing together must stay separate on retry.
    cfg2 = replace(cfg, wxid="slot-test")
    watcher2 = WatchTriage(cfg2, rules)
    watcher2.evaluate_once(now=base + 10 * 3600)
    append(cfg2, 4501, base + 11 * 3600)
    assert watcher2.evaluate_once(now=base + 11 * 3600) == {"digest": 1}
    append(cfg2, 4502, base + 13 * 3600)
    assert watcher2.evaluate_once(now=base + 13 * 3600) == {"digest": 1}
    calls2 = []
    assert watcher2.notify_once(
        now=base + 19 * 3600, notifier=lambda **kw: calls2.append(kw) or "notify_error",
    ) == {"retry": 2}
    assert [call["title"] for call in calls2] == ["ChatVault · digest (1)", "ChatVault · digest (1)"]
    assert watcher2.notify_once(
        now=base + 19 * 3600 + 5, notifier=lambda **kw: calls2.append(kw) or "notified_test",
    ) == {"sent": 2}
    assert [call["title"] for call in calls2[2:]] == ["ChatVault · digest (1)", "ChatVault · digest (1)"]


def test_watch_notification_history_migrates_old_schema(tmp_path):
    path = tmp_path / "old-state.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE alerts_v1 (id TEXT PRIMARY KEY, chat TEXT, at INTEGER, summary TEXT)")
        db.execute(
            "CREATE TABLE notifications_v1 (alert_id TEXT PRIMARY KEY, route TEXT NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending', "
            "next_attempt_at INTEGER NOT NULL DEFAULT 0, last_outcome TEXT)"
        )
        db.execute("CREATE TABLE watch_offsets (stream TEXT PRIMARY KEY, position INTEGER)")
    with alert_history(path, watch=True) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(notifications_v1)")}
    assert "digest_slot_at" in columns


def test_scheduled_digest_keeps_batch_after_rule_change(workspace):
    cfg, rules = workspace
    base = 1798761600
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "max_per_minute": 100,
        "attention": {"focus_mode": True},
        "notify": {"enabled": True, "routes": ["digest"], "digest_times": ["12:00"], "retry_seconds": 5},
    }))
    watcher = WatchTriage(cfg, rules)
    watcher.evaluate_once(now=base + 11 * 3600)
    append(cfg, 4601, base + 11 * 3600)
    append(cfg, 4602, base + 11 * 3600 + 60)
    assert watcher.evaluate_once(now=base + 11 * 3600 + 60) == {"digest": 2}
    assert watcher.notify_once(now=base + 12 * 3600, notifier=lambda **kw: "notify_error") == {"retry": 2}
    # Removing digest routing/times must not split an already-persisted digest batch.
    rules.write_text(json.dumps({"cooldown_seconds": 0, "notify": {"enabled": True, "routes": ["interrupt"]}}))
    calls = []
    restarted = WatchTriage(cfg, rules)
    assert restarted.notify_once(
        now=base + 12 * 3600 + 5, notifier=lambda **kw: calls.append(kw) or "notified_test",
    ) == {"sent": 2}
    assert len(calls) == 1 and calls[0]["title"] == "ChatVault · digest (2)"


def test_watch_notification_old_rows_stay_individual(workspace):
    cfg, rules = workspace
    base = 1798761600
    rules.write_text(json.dumps({
        "cooldown_seconds": 0,
        "attention": {"focus_mode": True},
        "notify": {"enabled": True, "routes": ["digest"], "digest_times": ["12:00"]},
    }))
    watcher = WatchTriage(cfg, rules)
    watcher.path.parent.mkdir(parents=True, exist_ok=True)
    alert_one = {
        "schema": "chatvault.superagent.alert.v1", "alert_id": "old-1", "session_ref": "a" * 32,
        "occurred_at": base + 3600, "event_type": "message", "priority": "P2", "score": 30,
        "reasons": ["implicit_question"], "mode": "normal", "route": "digest", "notification_sent": False,
    }
    alert_two = {**alert_one, "alert_id": "old-2", "session_ref": "b" * 32}
    with closing(sqlite3.connect(watcher.path)) as db, db:
        db.execute("CREATE TABLE alerts_v1 (id TEXT PRIMARY KEY, chat TEXT, at INTEGER, summary TEXT)")
        db.execute("CREATE TABLE watch_offsets (stream TEXT PRIMARY KEY, position INTEGER)")
        db.execute(
            "CREATE TABLE notifications_v1 (alert_id TEXT PRIMARY KEY, route TEXT NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending', "
            "next_attempt_at INTEGER NOT NULL DEFAULT 0, last_outcome TEXT, digest_slot_at INTEGER NOT NULL DEFAULT 0)"
        )
        for alert in (alert_one, alert_two):
            db.execute("INSERT INTO alerts_v1 VALUES (?,?,?,?)", (alert["alert_id"], alert["session_ref"], alert["occurred_at"], json.dumps(alert)))
            db.execute("INSERT INTO notifications_v1(alert_id, route) VALUES (?,?)", (alert["alert_id"], "digest"))
    calls = []
    assert watcher.notify_once(
        now=base + 12 * 3600, notifier=lambda **kw: calls.append(kw) or "notified_test",
    ) == {"sent": 2}
    assert [call["title"] for call in calls] == ["ChatVault · P2", "ChatVault · P2"]


def test_scheduled_digest_rejects_non_ascii_times(workspace):
    cfg, rules = workspace
    rules.write_text(json.dumps({"notify": {"enabled": False, "digest_times": ["０９:００", "12:00"]}}))
    with pytest.raises(ValueError):
        WatchTriage(cfg, rules)

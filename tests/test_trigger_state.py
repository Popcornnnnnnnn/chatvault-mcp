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

"""Synthetic delivery ledgers for the watch trigger engine."""

from collections import Counter
import json
import multiprocessing
import os
from pathlib import Path
import random
import signal
import time
from types import SimpleNamespace

import pytest

from chatvault_mcp.watcher import triggers
from chatvault_mcp.watcher.triggers import TriggerRule, WatchTriggerEngine


START = 1_800_000_000
RULE = TriggerRule(name="one", keywords=("hit",), cooldown_seconds=0)


class Reader:
    def __init__(self, *sessions):
        self.rows = {session: [] for session in sessions or ("a",)}

    def add(self, sid, ts=START, session="a", match=True):
        self.rows[session].append({"server_id": sid, "create_time": ts, "content": "hit" if match else ""})

    def list_chats(self, limit):
        return [{"username": s} for s in list(self.rows)[:limit]]

    def get_messages(self, session, *, limit, offset=0, since_time=0, latest=False, **kwargs):
        rows = sorted(self.rows[session], key=lambda m: m["create_time"])
        rows = [m for m in rows if m["create_time"] >= (since_time or 0)]
        if latest:
            return {"messages": rows[::-1][offset : offset + limit][::-1]}
        return {"messages": rows[offset : offset + limit]}


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=START, time_ns=time.time_ns)
    clock.time = lambda: clock.now
    monkeypatch.setattr(triggers, "time", clock)
    return clock


def check_delivery(actual, expected, *, replay_budget=0):
    delivered, wanted = Counter(actual), Counter(expected)
    missing = sum((wanted - delivered).values())
    extra = sum((delivered - wanted).values())
    assert not missing and extra <= replay_budget and delivered.keys() == wanted.keys(), (
        f"missing={missing}, excess={extra}"
    )


def ids(result):
    return [e["server_id"] for e in result["events"]]


def test_start_boundary_and_late_arrivals(tmp_path, clock):
    reader = Reader()
    reader.add(1, START - 120)
    reader.add(2, START - 11)
    reader.add(3, START - 10)
    reader.add(4)
    path = tmp_path / "state"
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=10)
    clock.now += 2  # The first sync may finish after the engine started.
    check_delivery(ids(engine.evaluate_once()), [3, 4])
    reader.add(5, START - 20)
    clock.now = START + 500
    reader.add(10, START + 500)
    check_delivery(ids(engine.evaluate_once()), [10])
    reader.add(9, START + 500)
    reader.add(8, START + 201)
    reader.add(7, START + 199)
    check_delivery(ids(engine.evaluate_once()), [8, 9])
    assert not ids(engine.evaluate_once())

    clock.now = START + 2
    reader.add(6, clock.now)
    cold = WatchTriggerEngine(reader, [RULE], state_path=tmp_path / "cold")
    assert cold.evaluate_once()["seeded"]
    check_delivery(ids(cold.evaluate_once()), [6, 10, 9, 8, 7])


@pytest.mark.parametrize("size", [127, 2081])
def test_backlog_drains_once(tmp_path, clock, size):
    reader = Reader()
    path = tmp_path / "state"
    for sid in range(1, size + 1):
        reader.add(sid, START if size == 2081 else START + sid * 400)
    sent = []
    for _ in range((size + 39) // 40 + 2):
        engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=1)
        batch = ids(engine.evaluate_once())
        assert len(batch) <= 40
        sent.extend(batch)
    check_delivery(sent, range(1, size + 1))
    assert sent == sorted(sent)
    assert len(json.loads(path.read_text())["sessions"]["a"].get("done", {})) <= 2000


def test_global_pressure_closes_only_complete_seconds(tmp_path, clock):
    reader = Reader(*"abcde")
    path = tmp_path / "state"
    for session in reader.rows:
        for sid in range(1, 1701):
            reader.add(sid, START, session, match=sid == 1700)
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=1, messages_per_session=200)
    sent = []
    for _ in range(9):
        sent.extend((e["session"], e["server_id"]) for e in engine.evaluate_once()["events"])
    check_delivery(sent, [(session, 1700) for session in reader.rows])
    for rows in reader.rows.values():
        for msg in rows:
            msg["content"] = "hit"
    check_delivery(ids(engine.evaluate_once()), [])
    state = json.loads(path.read_text())
    assert sum(len(s.get("done", {})) for s in state["sessions"].values()) <= 8000
    assert path.stat().st_size <= 8 * 1024 * 1024


def test_partial_failure_retry_survives_restart_and_pressure(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(triggers, "_MAX_TOTAL_PROCESSED_KEYS", 1)
    path = tmp_path / "state"
    reader = Reader("a", "b")
    reader.add(1)
    reader.add(2, START + 600)
    reader.add(3, START, "b")
    rules = [TriggerRule(name="one", keywords=("hit",)), TriggerRule(name="two", keywords=("hit",), cooldown_seconds=0)]
    delivered = []

    def dispatch(self, rule, event):
        if rule == rules[0] and event["server_id"] == 1 and clock.now == START:
            raise OSError
        delivered.append((event["server_id"], rule.name))
        return "ok"

    monkeypatch.setattr(WatchTriggerEngine, "_dispatch_action", dispatch)

    def run():
        return WatchTriggerEngine(
            reader, rules, state_path=path, messages_per_session=1, backfill_seconds=1
        ).evaluate_once()

    failure = run()["events"][0]
    assert failure["outcome"] == "error" and failure["attempts"] == 1
    assert ids(run()) == [2, 2]
    clock.now += 4
    assert not ids(run())
    clock.now += 1
    retry = run()["events"]
    assert len(retry) == 1 and retry[0]["event_id"] == failure["event_id"]
    assert not ids(run())
    check_delivery(delivered, [(i, rule.name) for i in (1, 2, 3) for rule in rules])


def test_cooldown_suppression_is_final(tmp_path, clock):
    reader = Reader()
    reader.add(1)
    reader.add(2)
    rule = TriggerRule(name="one", keywords=("hit",), cooldown_seconds=10)
    engine = WatchTriggerEngine(reader, [rule], state_path=tmp_path / "state", backfill_seconds=1)
    check_delivery(ids(engine.evaluate_once()), [1])
    clock.now += 10
    reader.add(3, clock.now)
    check_delivery(ids(engine.evaluate_once()), [3])


def test_first_dispatch_interrupted_keeps_original_backfill(tmp_path, clock, monkeypatch):
    reader = Reader()
    reader.add(1, START - 10)
    reader.add(2, START - 9)
    path = tmp_path / "state"
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=10)

    def interrupt(rule, event):
        raise SystemExit

    monkeypatch.setattr(engine, "_dispatch_action", interrupt)
    with pytest.raises(SystemExit):
        engine.evaluate_once()
    clock.now += 600
    restarted = WatchTriggerEngine(reader, [RULE], state_path=path)
    check_delivery(ids(restarted.evaluate_once()), [1, 2])


def test_abandon_after_eight_attempts(tmp_path, clock, monkeypatch, caplog):
    reader = Reader()
    reader.add(1)
    reader.add(2)

    def dispatch(self, rule, event):
        if event["server_id"] == 1:
            raise OSError
        return "ok"

    monkeypatch.setattr(WatchTriggerEngine, "_dispatch_action", dispatch)

    def run():
        return WatchTriggerEngine(reader, [RULE], state_path=tmp_path / "state", backfill_seconds=1).evaluate_once()

    result = run()
    assert ids(result) == [1, 2]
    for attempt, delay in enumerate((5, 10, 20, 40, 80, 160, 320), start=1):
        event = result["events"][0]
        assert event["outcome"] == "error" and event["attempts"] == attempt
        assert event["retry_at"] == clock.now + delay
        clock.now += delay - 1
        assert not ids(run())
        clock.now += 1
        result = run()
        assert ids(result) == [1]
    assert clock.now == START + 635
    assert result["events"][0]["attempts"] == 8
    assert result["abandoned"] == 1 and result["events"][0]["outcome"] == "abandoned"
    assert "abandon" in caplog.text.lower()
    clock.now += 300
    assert not ids(run())


def test_outage_respects_byte_limit_and_recovers(tmp_path, clock, monkeypatch):
    path = tmp_path / "state"
    monkeypatch.setattr(triggers, "_MAX_STATE_FILE_BYTES", 1024)
    reader = Reader()
    for sid in range(1, 41):
        reader.add(sid, START + sid)

    def dispatch(self, rule, event):
        if clock.now < START + 635:
            raise OSError
        return "ok"

    monkeypatch.setattr(WatchTriggerEngine, "_dispatch_action", dispatch)

    def run():
        result = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=1).evaluate_once()
        assert path.stat().st_size <= 1024
        return result

    initial = run()
    first = ids(initial)
    assert initial["deferred"] and 0 < len(first) < 40
    reader.add(41, START)  # A deferred earlier row must not starve due retries.
    for delay in (5, 10, 20, 40, 80, 160):
        clock.now += delay
        assert ids(run()) == first
    clock.now += 320
    delivered = ids(run())
    delivered.extend(ids(run()))
    check_delivery(delivered, range(1, 42))


def test_legacy_cursor_and_seen_survive_multiple_pages(tmp_path, clock):
    path = tmp_path / "state"
    path.write_text(
        json.dumps({"cursors": {"a": [START, 1]}, "last_fired": {}, "seen_keys": [f"one|a|93|{START + 93}"]})
    )
    reader = Reader()
    reader.add(1)
    reader.add(2)
    for sid in range(3, 131):
        reader.add(sid, START + sid)
    sent = []
    for _ in range(6):
        sent.extend(ids(WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once()))
    check_delivery(sent, [i for i in range(3, 131) if i != 93])


@pytest.mark.parametrize(
    "bad", [b"{", b'{"version": 99, "cursors": {}}', b'{"version":3,"sessions":[]}', b'{"cursors":{"a":["bad",1]}}']
)
def test_quarantine_corrupt_state(tmp_path, clock, caplog, bad):
    reader = Reader()
    reader.add(1, START - 1)
    path = tmp_path / "state"
    path.write_bytes(bad)
    WatchTriggerEngine(reader, [RULE], state_path=path, dry_run=True).evaluate_once()
    assert list(tmp_path.iterdir()) == [path] and path.read_bytes() == bad
    caplog.clear()
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=600)
    result = engine.evaluate_once()
    assert "corrupt" in result["warning"].lower() and "corrupt" in caplog.text.lower()
    assert [p.read_bytes() for p in tmp_path.glob("state.corrupt-*")] == [bad]
    reader.add(2)
    check_delivery(ids(result) + ids(engine.evaluate_once()), [2])


def _archive_worker(directory: Path, timestamp, kill=False, barrier=None):
    reader = Reader()
    for sid in range(1, 8):
        reader.add(sid, timestamp)
    rule = TriggerRule(
        name="one", keywords=("hit",), action="archive_file", archive_path=str(directory / "out"), cooldown_seconds=0
    )
    engine = WatchTriggerEngine(reader, [rule], state_path=directory / "state", backfill_seconds=60)
    dispatch = engine._dispatch_action

    def send(rule, event):
        outcome = dispatch(rule, event)
        if kill and event["server_id"] == 3:
            os.kill(os.getpid(), signal.SIGKILL)
        return outcome

    engine._dispatch_action = send
    if barrier:
        barrier.wait(timeout=10)
    engine.evaluate_once()


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="requires POSIX SIGKILL")
def test_kill_after_third_send_then_concurrent_restart(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    timestamp = int(time.time())
    victim = ctx.Process(target=_archive_worker, args=(tmp_path, timestamp, True))
    victim.start()
    victim.join(timeout=10)
    assert victim.exitcode == -signal.SIGKILL
    barrier = ctx.Barrier(2)
    workers = [ctx.Process(target=_archive_worker, args=(tmp_path, timestamp, False, barrier)) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)
        assert worker.exitcode == 0
    events = [json.loads(line) for line in (tmp_path / "out").read_text().splitlines()]
    check_delivery([e["server_id"] for e in events], range(1, 8), replay_budget=1)
    assert len({e["event_id"] for e in events}) == 7


def test_future_times_and_invalid_rows_do_not_poison_scans(tmp_path, clock):
    reader = Reader("a", "b")
    path = tmp_path / "state"
    reader.add(1, START + 3600)
    reader.add(2, 2**63 - 1)
    reader.add(3, session="b")
    read = reader.get_messages

    def with_invalid(session, **kwargs):
        page = read(session, **kwargs)
        if session == "a" and not kwargs["offset"]:
            page["messages"].extend([{}, *({"create_time": t} for t in (None, "", "bad", 2**63))])
        return page

    reader.get_messages = with_invalid
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=600)
    result = engine.evaluate_once()
    check_delivery(ids(result), [1, 2, 3])
    assert result["skipped_invalid"] == 5
    assert json.loads(path.read_text())["sessions"]["a"]["floor"] == START - 300
    reader.add(4, START - 299)
    check_delivery(ids(WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once()), [4])
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_rollback_expires_cooldown_and_rebounds_retry(tmp_path, clock, monkeypatch):
    reader = Reader("a", "b")
    reader.add(1)
    reader.add(2, session="b")
    rule = TriggerRule(name="one", keywords=("hit",), cooldown_seconds=60)
    path = tmp_path / "state"
    engine = WatchTriggerEngine(reader, [rule], state_path=path, backfill_seconds=5)

    def dispatch(rule, event):
        if event["server_id"] == 2:
            raise OSError
        return "ok"

    monkeypatch.setattr(engine, "_dispatch_action", dispatch)
    assert engine.evaluate_once()["fired"] == 1
    clock.now -= 200
    reader.add(3, START + 1)
    restarted = WatchTriggerEngine(reader, [rule], state_path=path)
    check_delivery(ids(restarted.evaluate_once()), [3])
    clock.now += 5
    check_delivery(ids(restarted.evaluate_once()), [2])


def test_trim_obsolete_legacy_state_before_compacting(tmp_path, clock):
    path = tmp_path / "state"
    path.write_text(
        json.dumps(
            {
                "cursors": {"a": [START - 10, 1]},
                "seen_keys": [f"one|a|{i}|{START - 1000}" for i in range(25000)],
                "last_fired": {**{f"removed|{i}": START for i in range(25000)}, "one|a": START - 60},
            }
        )
    )
    reader = Reader()
    reader.add(1)
    engine = WatchTriggerEngine(reader, [RULE], state_path=path)
    assert ids(engine.evaluate_once()) == [1]
    state = json.loads(path.read_text())
    assert state["seen_keys"] == [] and state["last_fired"] == {}
    assert state["sessions"]["a"]["floor"] == START - 9
    reader.add(2)
    assert ids(engine.evaluate_once()) == [2]


def test_compaction_preserves_more_recent_sessions(tmp_path, clock, monkeypatch):
    path = tmp_path / "state"
    reader = Reader("a", "b")
    for i in range(1, 31):
        reader.add(i, START - 20)
        reader.add(i + 30, START - 10, "b")
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=60)
    assert engine.evaluate_once()["fired"] == 60
    monkeypatch.setattr(triggers, "_MAX_STATE_FILE_BYTES", path.stat().st_size - 50)
    reader.add(61, START - 10, "b")
    assert ids(engine.evaluate_once()) == [61]
    sessions = json.loads(path.read_text())["sessions"]
    assert sessions["a"]["floor"] == START - 19
    assert sessions["b"]["floor"] == START - 60 and len(sessions["b"]["done"]) == 31


def test_seen_only_state_is_valid(tmp_path, clock):
    path = tmp_path / "state"
    path.write_text(json.dumps({"seen_keys": [f"one|a|10|{START}"]}))
    reader = Reader()
    reader.add(10)
    reader.add(11)
    engine = WatchTriggerEngine(reader, [RULE], state_path=path)
    check_delivery(ids(engine.evaluate_once()) + ids(engine.evaluate_once()), [11])
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_ack_preserves_completed_and_retry_identity(tmp_path, clock, monkeypatch):
    reader = Reader()
    for local in (1, 2):
        reader.add(0)
        reader.rows["a"][-1].update(local_id=local, shard="m0")
    path = tmp_path / "state"
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=1)
    outcomes = iter(("ok", None))

    def dispatch(*args):
        if not next(outcomes):
            raise OSError
        return "ok"

    monkeypatch.setattr(engine, "_dispatch_action", dispatch)
    initial = engine.evaluate_once()
    assert initial["fired"] == 1
    for row in reader.rows["a"]:
        row["server_id"] = 100 + row["local_id"]
    restarted = WatchTriggerEngine(reader, [RULE], state_path=path)
    assert not ids(restarted.evaluate_once())
    for row in reader.rows["a"]:
        row["shard"] = "m1"
    assert not ids(restarted.evaluate_once())
    clock.now += 5
    retried = restarted.evaluate_once()
    assert ids(retried) == [102]
    assert retried["events"][0]["event_id"] == initial["events"][1]["event_id"]
    assert not ids(restarted.evaluate_once())


@pytest.mark.parametrize("reason", ["missing", "hidden", "removed"])
def test_orphan_retry_is_abandoned(tmp_path, clock, monkeypatch, reason):
    reader = Reader()
    reader.add(1)
    path = tmp_path / "state"
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=1)

    def fail(*args, **kwargs):
        raise OSError

    monkeypatch.setattr(engine, "_dispatch_action", fail)
    assert engine.evaluate_once()["events"][0]["outcome"] == "error"
    if reason == "missing":
        with monkeypatch.context() as interrupted:
            interrupted.setattr(reader, "get_messages", fail)
            assert engine.evaluate_once()["abandoned"] == 0
        reader.rows["a"].clear()
    elif reason == "hidden":
        engine.privacy_policy = triggers.PrivacyPolicy(excluded_contacts=("a",))
    else:
        engine.rules = []
    result = engine.evaluate_once()
    assert result["abandoned"] == 1 and not result["events"]
    assert not json.loads(path.read_text())["sessions"]["a"]["pending"]
    reader.rows["a"].clear()
    reader.add(1)
    clock.now += 1000
    reader.add(2, clock.now)
    assert ids(WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once()) == [2]
    assert json.loads(path.read_text())["sessions"]["a"]["floor"] == clock.now - 300


def test_deleted_state_does_not_reuse_startup_backfill(tmp_path, clock):
    reader = Reader()
    path = tmp_path / "state"
    reader.add(1)
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=600)
    assert ids(engine.evaluate_once()) == [1]
    clock.now += 50
    path.unlink()
    result = engine.evaluate_once()
    assert result["warning"] and not ids(result)
    reader.add(2, clock.now)
    assert ids(engine.evaluate_once()) == [2]


def test_quarantine_immediately_checkpoints_current_time(tmp_path, clock):
    path = tmp_path / "state"
    path.write_bytes(b"{")
    engine = WatchTriggerEngine(Reader(), [RULE], state_path=path, backfill_seconds=600)
    engine._load_state(clock.now)
    assert json.loads(path.read_text())["start"] == clock.now


@pytest.mark.parametrize("size", [12_000, 20_000])
def test_large_cursor_migration_keeps_unscanned_backlogs(tmp_path, clock, size):
    path = tmp_path / "state"
    cursors = {f"chat{i:05}": [START - i - 10, 1] for i in range(size)}
    path.write_text(json.dumps({"cursors": cursors}))
    for i in (size - 1, 0, size // 2):
        name = f"chat{i:05}"
        reader = Reader(name)
        ts = cursors[name][0]
        reader.add(1, ts, name)
        reader.add(2, ts + 1, name)
        for expected in ([2], []):
            res = WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once()
            assert not res.get("deferred") and not res.get("warning")
            check_delivery(ids(res), expected)
            assert path.stat().st_size <= 8 * 1024 * 1024
    sessions = json.loads(path.read_text())["sessions"]
    assert len(sessions) == size and sessions["chat00001"] == {"floor": START - 10}


def test_large_timestamped_and_untimed_seen_sets(tmp_path, clock):
    path = tmp_path / "state"
    seen = [f"one|a|s:{i}" if i % 2 else f"one|a|{i}|{START}" for i in range(1, 40_001)]
    path.write_text(json.dumps({"cursors": {"a": [START - 2, 1]}, "seen_keys": seen}))
    reader = Reader()
    for sid in (1, 2, 39999, 40000, 40001):
        reader.add(sid)
    for new in (40001, 40002):
        res = WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once()
        check_delivery(ids(res), [new])
        assert path.stat().st_size <= 8 * 1024 * 1024
        reader.add(new + 1)


def test_unrepresentable_state_defers_before_delivery(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(triggers, "_MAX_STATE_FILE_BYTES", 32)
    reader = Reader()
    reader.add(1)
    result = WatchTriggerEngine(reader, [RULE], state_path=tmp_path / "state", backfill_seconds=1).evaluate_once()
    assert result["deferred"] and result["warning"] and not ids(result)


def test_pending_aliases_keep_only_unfinished_actions(tmp_path, clock, monkeypatch):
    reader = Reader()
    path = tmp_path / "state"
    for sid in (0, 42):
        reader.add(sid)
        reader.rows["a"][-1].update(local_id=sid + 1)
    rules = [RULE, TriggerRule(name="two", keywords=("hit",), cooldown_seconds=0)]
    engine = WatchTriggerEngine(reader, rules, state_path=path, backfill_seconds=5)

    def dispatch(rule, event):
        if rule.name == "two" or not event["server_id"]:
            raise OSError
        return "ok"

    monkeypatch.setattr(engine, "_dispatch_action", dispatch)
    assert engine.evaluate_once()["fired"] == 1
    reader.rows["a"][0]["server_id"] = 42
    clock.now += 5
    result = WatchTriggerEngine(reader, rules, state_path=path).evaluate_once()
    assert [e["rule"] for e in result["events"]] == ["two"]
    assert result["abandoned"] == 0
    assert not json.loads(path.read_text())["sessions"]["a"]["pending"]


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("checkpoint", range(1, 6))
def test_alias_collision_at_every_checkpoint(tmp_path, clock, monkeypatch, checkpoint, after):
    reader = Reader()
    path = tmp_path / "state"
    rules = [RULE, TriggerRule(name="two", keywords=("hit",), cooldown_seconds=0)]
    for sid, shard in ((0, "m0"), (42, "m1")):
        reader.add(sid)
        reader.rows["a"][-1].update(local_id=1, shard=shard)

    deliveries = []

    def send(self, rule, event):
        if event["server_id"] == 42 and rule.name == "two" and clock.now == START:
            raise OSError
        deliveries.append((rule.name, event["server_id"]))
        return "ok"

    def engine():
        return WatchTriggerEngine(reader, rules, state_path=path, backfill_seconds=5)

    monkeypatch.setattr(WatchTriggerEngine, "_dispatch_action", send)
    engine().evaluate_once()
    deliveries.clear()
    reader.rows["a"][0]["server_id"] = 42
    reader.add(99, START + 1)
    interrupted = engine()
    save = interrupted._save_state
    calls = 0

    def crash(state):
        nonlocal calls
        calls += 1
        if after or calls != checkpoint:
            save(state)
        if calls == checkpoint:
            raise SystemExit

    monkeypatch.setattr(interrupted, "_save_state", crash)
    with pytest.raises(SystemExit):
        interrupted.evaluate_once()
        clock.now += 5
        interrupted.evaluate_once()
    clock.now = START + 10
    assert not engine().evaluate_once().get("warning")
    assert not ids(engine().evaluate_once())
    assert not list(tmp_path.glob("*.corrupt-*"))
    check_delivery(deliveries, [("two", 42), ("one", 99), ("two", 99)], replay_budget=0 if after else 1)


def test_randomized_against_unbounded_ledger(tmp_path, clock):
    rng = random.Random(404)
    reader = Reader("a", "b")
    path = tmp_path / "state"
    done = set()
    floors = dict.fromkeys(reader.rows, START - 10)
    WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=10).evaluate_once()
    awaiting_ack = []
    for cycle in range(1001):
        clock.now += rng.choice([-30, 1, 10, 15, 20, 25])
        if awaiting_ack and rng.random() < 0.8:
            ack = awaiting_ack.pop(0)
            ack["server_id"] = ack["local_id"]
        for i in range(rng.randrange(6) if cycle < 1000 else 0):
            session = rng.choice("ab")
            local = 1 + cycle * 6 + i
            reader.add(local, clock.now - rng.choice([-3600, 0, 0, 1, 299, 300, 310]), session, rng.random() < 0.7)
            row = reader.rows[session][-1]
            row.update(local_id=local, sender=str(local))
            if rng.random() < 0.3:
                row["server_id"] = 0
                awaiting_ack.append(row)
        limit = rng.randrange(1, 5) if cycle < 1000 else 200
        expected = []
        for session, rows in reader.rows.items():
            available = sorted((m for m in rows if m["create_time"] >= floors[session]), key=lambda m: m["create_time"])
            fresh = [m for m in available if m["local_id"] not in done]
            for msg in fresh[:limit]:
                done.add(msg["local_id"])
                if msg["content"]:
                    expected.append(msg["local_id"])
            if available:
                last = fresh[limit] if len(fresh) > limit else available[-1]
                floors[session] = max(floors[session], min(clock.now, last["create_time"]) - 300)
        result = WatchTriggerEngine(
            reader, [RULE], state_path=path, messages_per_session=limit, backfill_seconds=10
        ).evaluate_once()
        check_delivery([int(e["sender"]) for e in result["events"]], expected)


def test_invalid_identity_does_not_block_following_messages(tmp_path, clock):
    reader = Reader()
    reader.add("invalid")
    reader.add(2)
    reader.rows["a"][-1]["local_id"] = "invalid"
    reader.add(3)
    path = tmp_path / "state"
    result = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=1).evaluate_once()
    assert ids(result) == [3] and result["skipped_invalid"] == 2
    assert not ids(WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once())


def test_duplicate_rule_names_cannot_silently_share_cooldown_or_retries(tmp_path):
    with pytest.raises(ValueError, match="unique"):
        WatchTriggerEngine(Reader(), [RULE, TriggerRule(name=" one ", sessions=("a",))], state_path=tmp_path / "state")


def test_invalid_unicode_in_state_is_quarantined_before_dispatch(tmp_path, clock):
    reader = Reader()
    reader.add(1, START - 1)
    path = tmp_path / "state"
    path.write_text(json.dumps({"cursors": {"\ud800": [START, 1]}}))
    result = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=5).evaluate_once()
    assert result["seeded"] and not ids(result)
    assert list(tmp_path.glob("state.corrupt-*"))


def test_bad_identity_does_not_abandon_retry_or_advance_floor(tmp_path, clock, monkeypatch):
    reader = Reader()
    reader.add(1)
    path = tmp_path / "state"
    engine = WatchTriggerEngine(reader, [RULE], state_path=path, backfill_seconds=600)

    def fail(*args):
        raise OSError

    monkeypatch.setattr(engine, "_dispatch_action", fail)
    initial = engine.evaluate_once()["events"][0]
    reader.rows["a"][0].update(server_id="invalid", create_time=START + 900)
    clock.now += 900
    result = WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once()
    assert result["skipped_invalid"] == 1 and not result["abandoned"]
    reader.rows["a"][0].update(server_id=1, create_time=START)
    retry, = WatchTriggerEngine(reader, [RULE], state_path=path).evaluate_once()["events"]
    assert retry["event_id"] == initial["event_id"]

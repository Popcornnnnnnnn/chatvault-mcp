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

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import sys
import threading
import time

import pytest

from chatvault_mcp.group_join import (
    _split_command,
    AdapterResult,
    AdapterSpawnError,
    AdapterUncertainError,
    AutoJoinConfig,
    GroupJoinConfigError,
    GroupJoinEngine,
    GroupJoinStateError,
    GroupJoinWatcher,
    QrDecodeError,
    QrDecoderUnavailable,
    decode_qr_image,
    is_group_qr,
    read_group_join_state,
    render_apply_reason,
    resolve_monitor_sessions,
    run_group_join_adapter,
)

QR = "https://weixin.qq.com/g/AbCdEf123456"


def _config(tmp_path: Path, **overrides) -> AutoJoinConfig:
    data = {
        "enabled": True,
        "monitor_groups": ["Demo source group"],
        "apply_reason": "来自 {source_group} 的 {sender}，日期 {date}",
        "adapter_cmd": "adapter-placeholder",
        "auto_submit": True,
        "deduplicate": True,
    }
    data.update(overrides)
    return AutoJoinConfig.from_dict(data, base_dir=tmp_path)


def _engine(tmp_path: Path, runner=None, decoder=None, **overrides) -> GroupJoinEngine:
    cfg = _config(tmp_path, **overrides)
    return GroupJoinEngine(
        cfg,
        state_path=tmp_path / "state.json",
        event_log=tmp_path / "events.jsonl",
        adapter_runner=runner,
        decoder=decoder,
    )


class _FakeRunner:
    def __init__(self, status="pending"):
        self.calls = []
        self.status = status
        self.result = None
        self.exc = None

    def __call__(self, command, request, *, timeout):
        self.calls.append(dict(request))
        if self.exc is not None:
            raise self.exc
        if self.result is not None:
            return self.result
        return AdapterResult(
            status=self.status,
            submitted=True,
            group_name="Demo target group",
            message="request submitted",
        )


def _script_command(script: Path, *args: str) -> str:
    return " ".join(shlex.quote(str(part)) for part in (sys.executable, str(script), *args))


def test_config_is_disabled_by_default_and_validates_enabled(tmp_path):
    disabled = AutoJoinConfig.from_dict({})
    assert disabled.enabled is False
    assert disabled.monitor_groups == ()
    with pytest.raises(GroupJoinConfigError, match="monitor_groups"):
        AutoJoinConfig.from_dict({"enabled": True, "adapter_cmd": "x"})
    with pytest.raises(GroupJoinConfigError, match="adapter_cmd"):
        AutoJoinConfig.from_dict({"enabled": True, "monitor_groups": ["A"]})
    cfg = _config(tmp_path, monitor_groups="A, a, B")
    assert cfg.monitor_groups == ("A", "B")


def test_omitted_auto_submit_requests_preview(tmp_path):
    assert AutoJoinConfig().auto_submit is False
    cfg = AutoJoinConfig.from_dict(
        {"enabled": True, "monitor_groups": ["Demo source group"], "adapter_cmd": "adapter-placeholder"},
        base_dir=tmp_path,
    )
    runner = _FakeRunner()
    engine = GroupJoinEngine(
        cfg,
        state_path=tmp_path / "state.json",
        event_log=tmp_path / "events.jsonl",
        adapter_runner=runner,
    )
    engine.process_qr(QR, source_session="123@chatroom")
    assert runner.calls[0]["auto_submit"] is False


def test_config_rejects_bad_template_webhook_and_regex(tmp_path):
    with pytest.raises(GroupJoinConfigError, match="Unsupported apply_reason"):
        _config(tmp_path, apply_reason="Hello {unknown}")
    with pytest.raises(GroupJoinConfigError, match="Unsupported apply_reason"):
        _config(tmp_path, apply_reason="Hello {source_group.__class__}")
    with pytest.raises(GroupJoinConfigError, match="loopback"):
        _config(tmp_path, webhook_url="https://example.com/hook")
    with pytest.raises(GroupJoinConfigError, match="Invalid group QR regex"):
        _config(tmp_path, group_qr_patterns=["("])


def test_apply_reason_only_exposes_allowlisted_variables():
    import datetime as dt

    rendered = render_apply_reason(
        "{source_group}|{source_session}|{sender}|{date}|{time}|{qr_digest}",
        source_group="Source",
        source_session="123@chatroom",
        sender="Alice",
        when=dt.datetime(2026, 1, 2, 3, 4, 5),
        qr_digest="abcdef0123456789",
    )
    assert rendered == "Source|123@chatroom|Alice|2026-01-02|03:04|abcdef0123456789"


def test_qr_pattern_matching_and_image_decoder_missing(tmp_path, monkeypatch):
    import chatvault_mcp.group_join as gj

    assert is_group_qr(QR)
    assert not is_group_qr("https://example.com/not-wechat")
    image = tmp_path / "image.png"
    image.write_bytes(b"not-a-real-png")

    def unavailable(_path):
        raise QrDecoderUnavailable("no decoder")

    monkeypatch.setattr(gj, "_decode_qr_with_cv2", unavailable)
    with pytest.raises(QrDecoderUnavailable):
        decode_qr_image(image)


def test_external_qr_decoder_and_adapter_protocol(tmp_path):
    decoder = tmp_path / "decoder.py"
    decoder.write_text(
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        "assert req['action'] == 'decode_qr'\n"
        "print(json.dumps({'text': 'https://weixin.qq.com/g/AbCdEf123456'}))\n",
        encoding="utf-8",
    )
    image = tmp_path / "image.png"
    image.write_bytes(b"fake")

    def fake_decoder(path):
        return decode_qr_image(path, decoder_cmd=_script_command(decoder), timeout=5)

    adapter = tmp_path / "adapter.py"
    capture = tmp_path / "capture.json"
    adapter.write_text(
        "import json, sys\n"
        "req = json.load(sys.stdin)\n"
        f"open({str(capture)!r}, 'w', encoding='utf-8').write(json.dumps(req, ensure_ascii=False))\n"
        "print(json.dumps({'status': 'pending', 'submitted': True, 'group_name': 'Target', 'message': 'ok'}))\n",
        encoding="utf-8",
    )
    cfg = _config(
        tmp_path,
        adapter_cmd=_script_command(adapter),
        qr_decoder_cmd=_script_command(decoder),
    )
    engine = GroupJoinEngine(cfg, state_path=tmp_path / "state.json", event_log=tmp_path / "events.jsonl")
    event = engine.process_message(
        "123@chatroom",
        {"server_id": 55, "sender": "Alice"},
        image_path=image,
        source_display_name="Source Group",
    )
    assert event is not None
    assert event["status"] == "pending"
    assert event["group_name"] == "Target"
    request = json.loads(capture.read_text(encoding="utf-8"))
    assert request["qr_content"] == QR
    assert request["auto_submit"] is True
    assert request["source_display_name"] == "Source Group"
    assert request["image_path"] == str(image)
    assert "Source Group" in request["reason"]
    # The raw invite link is only given to the adapter, not written to events/state.
    assert QR not in (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    assert QR not in (tmp_path / "state.json").read_text(encoding="utf-8")


def test_adapter_timeout_and_crash_are_terminal_unclear(tmp_path):
    runner = _FakeRunner()
    runner.exc = AdapterUncertainError("Adapter timed out; outcome unknown")
    engine = _engine(tmp_path, runner=runner)
    event = engine.process_qr(QR, source_session="123@chatroom")
    assert event["status"] == "unclear"
    assert event["outcome_unclear"] is True
    assert engine.process_qr(QR, source_session="123@chatroom")["status"] == "duplicate"
    assert len(runner.calls) == 1


def test_spawn_failure_does_not_claim_submission_and_can_retry(tmp_path):
    runner = _FakeRunner()
    runner.exc = AdapterSpawnError("Adapter executable was not found")
    engine = _engine(tmp_path, runner=runner)
    first = engine.process_qr(QR)
    assert first["status"] == "adapter_unavailable"
    assert first["submitted"] is False
    runner.exc = None
    runner.status = "joined"
    second = engine.process_qr(QR)
    assert second["status"] == "joined"
    assert len(runner.calls) == 2


def test_deduplicate_true_skips_and_false_reinvokes(tmp_path):
    runner = _FakeRunner()
    engine = _engine(tmp_path, runner=runner)
    assert engine.process_qr(QR)["status"] == "pending"
    duplicate = engine.process_qr(QR)
    assert duplicate["status"] == "duplicate"
    assert duplicate["reported_status"] == "pending"
    assert len(runner.calls) == 1

    runner2 = _FakeRunner()
    engine2 = _engine(tmp_path / "no-dedup", runner=runner2, deduplicate=False)
    assert engine2.process_qr(QR)["status"] == "pending"
    assert engine2.process_qr(QR)["status"] == "pending"
    assert len(runner2.calls) == 2


def test_crashed_submitting_state_reports_unclear_without_resubmit(tmp_path):
    runner = _FakeRunner()
    engine = _engine(tmp_path, runner=runner)
    digest = __import__("hashlib").sha256(QR.encode()).hexdigest()
    (tmp_path / "state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "records": {
                    digest: {
                        "status": "submitting",
                        "submitted": True,
                        "created_at": 1,
                        "updated_at": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    event = engine.process_qr(QR)
    assert event["status"] == "unclear"
    assert event["outcome_unclear"] is True
    assert event["deduplicated"] is True
    assert len(runner.calls) == 0


def test_result_statuses_are_reported_and_do_not_resubmit(tmp_path):
    for status in ("joined", "pending", "already_member", "expired", "full", "not_group", "failed"):
        runner = _FakeRunner(status=status)
        engine = _engine(tmp_path / status, runner=runner)
        event = engine.process_qr(QR)
        assert event["status"] == status
        assert engine.process_qr(QR)["status"] == "duplicate"
        assert len(runner.calls) == 1


def test_invalid_adapter_json_and_nonzero_exit_are_unclear(tmp_path):
    adapter = tmp_path / "bad_adapter.py"
    adapter.write_text("print('not-json')\n", encoding="utf-8")
    with pytest.raises(AdapterUncertainError):
        run_group_join_adapter(_script_command(adapter), {"action": "join_group"})
    adapter.write_text("import sys; print('{}'); sys.exit(3)\n", encoding="utf-8")
    with pytest.raises(AdapterUncertainError):
        run_group_join_adapter(_script_command(adapter), {"action": "join_group"})


def test_event_webhook_delivery_and_failure_do_not_change_outcome(tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, fmt, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        runner = _FakeRunner()
        engine = _engine(tmp_path, runner=runner, webhook_url=f"http://127.0.0.1:{port}/hook")
        event = engine.process_qr(QR)
        assert event["status"] == "pending"
        assert event["webhook_delivered"] is True
        assert received and received[0]["schema"] == "wechat.core.group_join.v1"
    finally:
        server.shutdown()
        server.server_close()

    runner2 = _FakeRunner()
    engine2 = _engine(tmp_path / "webhook-fail", runner=runner2, webhook_url="http://127.0.0.1:1/hook")
    event2 = engine2.process_qr(QR)
    assert event2["status"] == "pending"
    assert event2["webhook_delivered"] is False
    assert engine2.process_qr(QR)["status"] == "duplicate"
    assert len(runner2.calls) == 1


def test_state_is_private_readable_and_corrupt_state_fails_closed(tmp_path):
    runner = _FakeRunner()
    engine = _engine(tmp_path, runner=runner)
    engine.process_qr(QR)
    summary = read_group_join_state(tmp_path / "state.json")
    assert summary["count"] == 1
    assert summary["records"][0]["status"] == "pending"
    assert summary["records"][0]["qr_digest"] not in (QR,)
    if os.name != "nt":
        assert (tmp_path / "state.json").stat().st_mode & 0o077 == 0

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "state.json").write_text("not-json", encoding="utf-8")
    bad_engine = _engine(bad_dir, runner=runner)
    with pytest.raises(GroupJoinStateError):
        bad_engine.process_qr(QR)


def test_resolve_monitor_sessions_exact_group_only_and_ambiguous():
    chats = [
        {"username": "123@chatroom", "display_name": "Source Group", "is_group": True},
        {"username": "wxid_a", "display_name": "Source Group", "is_group": False},
        {"username": "456@chatroom", "display_name": "Other", "is_group": True},
    ]
    assert resolve_monitor_sessions(type("R", (), {"list_chats": lambda self, limit=1000: chats})(), ["Source Group"]) == [
        ("123@chatroom", "Source Group")
    ]
    chats.append({"username": "789@chatroom", "display_name": "Source Group", "is_group": True})
    with pytest.raises(Exception, match="ambiguous"):
        resolve_monitor_sessions(type("R", (), {"list_chats": lambda self, limit=1000: chats})(), ["Source Group"])
    with pytest.raises(Exception, match="not found"):
        resolve_monitor_sessions(type("R", (), {"list_chats": lambda self, limit=1000: chats})(), ["Missing"])


class _FakeReader:
    def __init__(self, messages, chats):
        self.messages = messages
        self.chats = chats
        self.calls = []

    def list_chats(self, limit=1000):
        return self.chats

    def get_messages(self, session, **kwargs):
        self.calls.append((session, kwargs))
        return {"messages": list(self.messages)}


class _FakeMedia:
    def __init__(self, image_path):
        self.image_path = image_path
        self.calls = []

    def derive_image(self, resource_id, session, server_id):
        self.calls.append((resource_id, session, server_id))
        return {"image_path": str(self.image_path)}


def test_watcher_scans_allowlisted_images_once_and_marks_done(tmp_path):
    image = tmp_path / "qr.png"
    image.write_bytes(b"fake")
    runner = _FakeRunner()
    cfg = _config(tmp_path, backfill_seconds=600)
    engine = GroupJoinEngine(
        cfg,
        state_path=tmp_path / "state.json",
        event_log=tmp_path / "events.jsonl",
        adapter_runner=runner,
        decoder=lambda _path: QR,
    )
    now = int(time.time())
    msg = {
        "server_id": 101,
        "local_id": 1,
        "create_time": now,
        "type": 3,
        "shard": "main",
        "sender": "Alice",
    }
    chats = [{"username": "123@chatroom", "display_name": "Demo source group", "is_group": True}]
    reader = _FakeReader([msg], chats)
    watcher = GroupJoinWatcher(
        reader,
        cfg,
        media_manager=_FakeMedia(image),
        engine=engine,
        state_path=tmp_path / "state.json",
        scan_state_path=tmp_path / "scan.json",
    )
    first = watcher.evaluate_once()
    assert first["scanned_sessions"] == 1
    assert first["scanned_images"] == 1
    assert len(first["events"]) == 1
    assert first["events"][0]["status"] == "pending"
    second = watcher.evaluate_once()
    assert second["scanned_images"] == 0
    assert second["events"] == []
    assert len(runner.calls) == 1


@pytest.mark.parametrize("delay", [5, 61])
@pytest.mark.parametrize("missing_page", [False, True])
def test_late_image_survives_restart_without_replaying_newer_images(
    tmp_path, monkeypatch, delay, missing_page
):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    chats = [{"username": "123@chatroom", "display_name": "Demo source group", "is_group": True}]
    reader = _FakeReader([{"server_id": i, "create_time": now + i - 3} for i in (1, 2)], chats)
    media = _FakeMedia(tmp_path / "image.png")
    decoded = []
    engine = _engine(tmp_path, decoder=lambda path: decoded.append(path.name))
    cfg = _config(tmp_path, backfill_seconds=10)

    def derive(resource_id, session, server_id):
        path = tmp_path / (server_id + ".png")
        if not path.exists():
            raise FileNotFoundError("media still downloading")
        return {"image_path": str(path)}

    media.derive_image = derive

    def restart():
        return GroupJoinWatcher(reader, cfg, media_manager=media, engine=engine,
                                state_path=tmp_path / "state.json")

    (tmp_path / "2.png").write_bytes(b"ready")
    watcher = restart()
    first = watcher.evaluate_once()
    assert watcher.has_pending_images
    assert decoded == ["2.png"]
    assert first["events"] == []
    assert not (tmp_path / "events.jsonl").exists()
    messages = reader.messages
    start = now
    if missing_page:
        now += 3
        for page in ([], messages[1:]):
            reader.messages = page
            watcher = restart()
            assert watcher.evaluate_once()["events"] == []
            assert watcher.has_pending_images
        if delay == 5:
            reader.messages = messages
    now = start + delay
    (tmp_path / "1.png").write_bytes(b"late")
    watcher = restart()
    second = watcher.evaluate_once()
    assert not watcher.has_pending_images
    assert reader.calls[-1][1]["since_time"] <= reader.messages[0]["create_time"]
    if delay == 5:
        assert decoded == ["2.png", "1.png"]
        assert second["events"] == []
    else:
        assert decoded == ["2.png"]
        assert [ev["status"] for ev in second["events"]] == ["image_unavailable"]
        assert second["events"][0]["source_server_id"] == 1
    reader.messages = messages
    assert restart().evaluate_once()["scanned_images"] == 0


def test_duplicate_shard_rows_share_one_image_deadline(tmp_path, monkeypatch):
    start = int(time.time())
    chats = [{"username": "123@chatroom", "display_name": "Demo source group", "is_group": True}]
    rows = [
        {"shard": shard, "local_id": 1, "server_id": 101, "create_time": start}
        for shard in ("main", "other")
    ]
    reader = _FakeReader(rows, chats)
    media = _FakeMedia(tmp_path / "ready.png")
    calls = []

    def derive(resource_id, session, server_id):
        calls.append(server_id)
        if server_id == "101":
            raise FileNotFoundError("ambiguous image")
        return {"image_path": str(media.image_path)}

    media.derive_image = derive
    watcher = GroupJoinWatcher(
        reader, _config(tmp_path), media_manager=media,
        engine=_engine(tmp_path, decoder=lambda path: None), state_path=tmp_path / "state.json",
    )
    now = start
    monkeypatch.setattr(time, "time", lambda: now)
    for elapsed in (0, 5, 55):
        now = start + elapsed
        assert watcher.evaluate_once()["events"] == []
    now = start + 60
    rows.append({"server_id": 102, "create_time": now})
    result = watcher.evaluate_once()
    assert [(e["status"], e["source_server_id"]) for e in result["events"]] == [("image_unavailable", 101)]
    assert calls == ["101", "101", "101", "102"]
    assert not watcher.has_pending_images
    assert watcher.evaluate_once()["scanned_images"] == 0
    assert reader.calls[-1][1]["since_time"] == start + 60


def test_missing_file_after_image_resolution_is_not_retried(tmp_path):
    chats = [{"username": "123@chatroom", "display_name": "Demo source group", "is_group": True}]
    reader = _FakeReader([{"server_id": 1, "create_time": int(time.time())}], chats)

    def failed_decoder(path):
        raise FileNotFoundError("decoder not installed")

    watcher = GroupJoinWatcher(reader, _config(tmp_path, backfill_seconds=10),
                               media_manager=_FakeMedia(tmp_path / "fake.png"),
                               engine=_engine(tmp_path, decoder=failed_decoder),
                               state_path=tmp_path / "state.json")
    assert watcher.evaluate_once()["events"][0]["status"] == "image_unavailable"
    assert watcher.evaluate_once()["scanned_images"] == 0


def test_watcher_ignores_non_group_images_and_reports_decoder_unavailable(tmp_path):
    image = tmp_path / "plain.png"
    image.write_bytes(b"fake")

    cfg = _config(tmp_path, backfill_seconds=1)
    engine = GroupJoinEngine(
        cfg,
        state_path=tmp_path / "state.json",
        event_log=tmp_path / "events.jsonl",
        adapter_runner=_FakeRunner(),
        decoder=lambda _path: "https://example.com/not-group",
    )
    now = int(time.time())
    msg = {"server_id": 1, "local_id": 1, "create_time": now, "type": 3, "shard": "main"}
    chats = [{"username": "123@chatroom", "display_name": "Demo source group", "is_group": True}]
    watcher = GroupJoinWatcher(
        _FakeReader([msg], chats),
        cfg,
        media_manager=_FakeMedia(image),
        engine=engine,
        state_path=tmp_path / "state.json",
        scan_state_path=tmp_path / "scan.json",
    )
    res = watcher.evaluate_once()
    assert res["ignored"] == 1
    assert res["events"] == []

    def missing_decoder(_path):
        raise QrDecoderUnavailable("no decoder")

    cfg2 = _config(tmp_path / "missing", backfill_seconds=1)
    engine2 = GroupJoinEngine(
        cfg2,
        state_path=tmp_path / "missing" / "state.json",
        event_log=tmp_path / "missing" / "events.jsonl",
        adapter_runner=_FakeRunner(),
        decoder=missing_decoder,
    )
    watcher2 = GroupJoinWatcher(
        _FakeReader([dict(msg, server_id=2)], chats),
        cfg2,
        media_manager=_FakeMedia(image),
        engine=engine2,
        state_path=tmp_path / "missing" / "state.json",
        scan_state_path=tmp_path / "missing" / "scan.json",
    )
    res2 = watcher2.evaluate_once()
    assert res2["events"][0]["status"] == "decoder_unavailable"


def test_qr_decoder_command_errors_are_reported(tmp_path):
    image = tmp_path / "image.png"
    image.write_bytes(b"fake")
    bad = tmp_path / "bad_decoder.py"
    bad.write_text("print('{\"text\": 3}')\n", encoding="utf-8")
    with pytest.raises(QrDecodeError):
        decode_qr_image(image, decoder_cmd=_script_command(bad))
    missing = str(tmp_path / "missing-decoder")
    with pytest.raises(QrDecoderUnavailable):
        decode_qr_image(image, decoder_cmd=missing)


def test_config_file_loading_env_override_and_relative_paths(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "auto_join_group": {
                    "enabled": True,
                    "monitor_groups": "Demo source group",
                    "adapter_cmd": "python adapter.py",
                    "state_path": "state/custom.json",
                    "event_log": "state/events.jsonl",
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = AutoJoinConfig.from_file(cfg_path)
    assert cfg.enabled is True
    assert cfg.monitor_groups == ("Demo source group",)
    assert cfg.adapter_cmd == "python adapter.py"
    assert cfg.state_path == tmp_path / "state" / "custom.json"
    assert cfg.event_log == tmp_path / "state" / "events.jsonl"
    monkeypatch.setenv("CHATVAULT_GROUP_JOIN_ADAPTER_CMD", "python env_adapter.py")
    cfg_env = AutoJoinConfig.from_file(cfg_path)
    assert cfg_env.adapter_cmd == "python env_adapter.py"


def test_rest_group_join_state_endpoint(tmp_path):
    from fastapi.testclient import TestClient

    from chatvault_mcp.api.server import create_api_app
    from chatvault_mcp.config import Config
    from chatvault_mcp.db.reader import HistoryReader

    decrypted = tmp_path / "decrypted"
    decrypted.mkdir()
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "auto_join_group": {
                    "enabled": False,
                    "monitor_groups": ["Demo source group"],
                    "adapter_cmd": "adapter",
                    "deduplicate": True,
                    "auto_submit": True,
                }
            }
        ),
        encoding="utf-8",
    )
    runner = _FakeRunner()
    config = Config(
        db_dir=decrypted,
        wechat_base_dir=decrypted,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=decrypted,
        decoded_image_dir=tmp_path / "images",
        runtime_dir=tmp_path / "runtime",
        wxid="",
        config_file=cfg_path,
    )
    engine = GroupJoinEngine(
        AutoJoinConfig.from_file(cfg_path),
        state_path=decrypted / "group-join-state.json",
        event_log=decrypted / "events.jsonl",
        adapter_runner=runner,
    )
    # disabled config cannot submit, so write a state record directly for the read endpoint
    (decrypted / "group-join-state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "records": {
                    __import__("hashlib").sha256(QR.encode()).hexdigest(): {
                        "status": "pending",
                        "submitted": True,
                        "group_name": "Target",
                        "message": "waiting",
                        "source_session": "123@chatroom",
                        "source_server_id": 1,
                        "updated_at": 10,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    reader = HistoryReader(decrypted)
    app = create_api_app(config=config, reader=reader, api_token="test-rest-credential")
    client = TestClient(app, headers={"Authorization": "Bearer test-rest-credential"})
    res = client.get("/api/group-join/state")
    assert res.status_code == 200
    data = res.json()
    assert data["enabled"] is False
    assert data["count"] == 1
    assert data["records"][0]["status"] == "pending"
    assert data["config"]["monitor_groups"] == ["Demo source group"]
    assert data["config"]["adapter_configured"] is True
    assert QR not in res.text
    reader.close()


def test_cli_group_join_state_json(tmp_path):
    from click.testing import CliRunner

    from chatvault_mcp.cli import main

    decrypted = tmp_path / "decrypted"
    decrypted.mkdir()
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "decrypted_dir": str(decrypted),
                "auto_join_group": {"enabled": False, "monitor_groups": [], "adapter_cmd": ""},
            }
        ),
        encoding="utf-8",
    )
    state_path = decrypted / "group-join-state.json"
    state_path.write_text(json.dumps({"version": 1, "records": {}}), encoding="utf-8")
    result = CliRunner().invoke(
        main,
        ["group-join", "state", "--config", str(cfg_path), "--state-file", str(state_path), "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["enabled"] is False
    assert payload["count"] == 0


def test_split_command_preserves_windows_backslashes(monkeypatch):
    monkeypatch.setattr("chatvault_mcp.group_join.os.name", "nt")
    assert _split_command(r'powershell -NoProfile -File C:\path\to\adapter.ps1') == [
        "powershell",
        "-NoProfile",
        "-File",
        r"C:\path\to\adapter.ps1",
    ]
    assert _split_command(r'python "C:\Program Files\adapter.py" --flag') == [
        "python",
        r"C:\Program Files\adapter.py",
        "--flag",
    ]


def test_windows_reference_adapter_is_bundled_and_ascii_safe():
    script = Path(__file__).resolve().parents[1] / "adapters" / "windows" / "group_join_adapter.ps1"
    text = script.read_text(encoding="ascii")
    assert "wechat.core.group_join.request.v1" in text
    assert "wechat.core.group_join.result.v1" in text
    assert "image_path" in text
    assert "schema = \"wechat.core.group_join.result.v1\"" in text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell preview guards")
def test_windows_preview_guards():
    import subprocess

    tests = Path(__file__).resolve().parent
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
         "-File", str(tests / "group_join_preview.ps1"),
         str(tests.parent / "adapters/windows/group_join_adapter.ps1")],
        check=True, timeout=30,
    )

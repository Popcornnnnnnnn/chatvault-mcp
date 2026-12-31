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


"""Synthetic source selection, authorization and live-service revocation."""
from contextlib import closing
from datetime import timedelta
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from zipfile import ZipFile

from click.testing import CliRunner
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main
from chatvault_mcp.config import WeChatConfigError, load_config, load_service_config
from chatvault_mcp.crypto.sync import SyncSummary
from chatvault_mcp.demo import create_demo_workspace
from chatvault_mcp.doctor import run_doctor
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.setup_wizard import verify_setup_query
from tests.conftest import create_empty_sqlite_db_with_reserve
from tests.fixtures.crypto_generator import encrypt_sqlite_db


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHATVAULT_MCP_DISABLE_KEYCHAIN", "1")
    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [tmp_path / "accounts"])
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: pytest.fail("unexpected host probe"))


def account(root: Path, name="test_alpha", *, empty=False):
    db = root / "accounts" / name / "db_storage"
    source = create_demo_workspace(root / "seed").decrypted_dir
    keys = {}
    for rel in ("session/session.db", "contact/contact.db", "message/message_0.db"):
        plain = root / "scratch.sqlite"
        create_empty_sqlite_db_with_reserve(plain)
        with closing(sqlite3.connect(source / rel)) as old, closing(sqlite3.connect(plain)) as new:
            new.executescript("\n".join(old.iterdump()))
            if empty and rel.startswith("message"):
                for (table,) in new.execute("SELECT name FROM sqlite_master WHERE name LIKE 'Msg_%'").fetchall():
                    new.execute(f'DELETE FROM "{table}"')
                new.commit()
        key = os.urandom(32)
        encrypt_sqlite_db(plain, db / rel, key)
        plain.unlink()
        keys[rel] = {"enc_key": key.hex()}
    path = root / (name + ".json")
    path.write_text(json.dumps(keys))
    path.chmod(0o600)
    return db, path


def invoke(config, answers="", *, flags=("--onboard",), code=0):
    result = CliRunner().invoke(main, ["setup", "--config", str(config), *flags], input=answers)
    assert result.exit_code == code, (result.output, result.exception)
    return result.output


def status(config, code=0):
    report = json.loads(invoke(config, flags=("--onboard", "--json"), code=code))
    assert report["schema"] == "wechat.core.onboarding.v1"
    assert str(config.parent) not in json.dumps(report)
    return report


def test_same_account_name_in_two_roots_requires_explicit_selection(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    first, _ = account(tmp_path)
    second, keys = account(tmp_path / "other")
    roots = [tmp_path / "other/accounts", tmp_path / "accounts"]
    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: roots)
    config.write_text(json.dumps({"wxid": first.parent.name, "keys_file": str(keys)}))
    before = config.read_bytes()
    with pytest.raises(WeChatConfigError, match="Multiple"):
        load_service_config(config)
    overview = json.loads(invoke(config, flags=("--json",)))["onboarding"]
    assert overview["state"] == "selection_required" and overview["selected_account"] is None
    labels = [item["label"] for item in overview["accounts"]]
    assert len(set(labels)) == 2 and first.parent.name not in str(labels) and str(tmp_path) not in str(labels)
    assert "cancelled" in invoke(config, "local\n3\n0\n")
    assert config.read_bytes() == before
    invoke(config, "local\n2\ny\n")
    os.utime(first / "message", (2000000000, 2000000000))
    assert load_service_config(config).db_dir == second.resolve()
    assert status(config)["account_match"] == "matched"


def test_explicit_selection_wrong_account_offline_restart(tmp_path, monkeypatch, caplog):
    config = tmp_path / "config.json"
    a, keys = account(tmp_path)
    b, _ = account(tmp_path, "test_beta")
    config.write_text(json.dumps({"keys_file": str(keys), "api_port": 8301}))
    with pytest.raises(WeChatConfigError, match="Multiple"):
        load_config(config)
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **kw: pytest.fail("network"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("network"))
    output = invoke(config, "local\n2\nlocal\n1\ny\n")
    assert output.index("4.x") < output.index("Select account")
    assert "wrong_account" in output and "No new credential needed" in output
    assert "keys.json path" not in output
    assert "test_alpha" not in output
    assert "test_beta" not in output
    assert "Coffee Lab" not in output
    for item in json.loads(keys.read_text()).values():
        assert item["enc_key"] not in output + caplog.text + config.read_text()
    report = status(config)
    assert report["account_match"] == "matched" and report["text_readable"] == "readable"
    assert report["visible_dates"]["start"] and report["visible_dates"]["end"]
    assert report["media_sample"] == "unavailable" and report["status"] == "partial"
    os.utime(b / "message", (2000000000, 2000000000))
    assert load_service_config(config).db_dir == a.resolve()
    a.rename(a.with_name("gone"))
    assert status(config, 1)["status"] == "offline"
    assert load_service_config(config).db_dir == a.resolve()
    monkeypatch.setenv("CHATVAULT_DB_DIR", str(b))
    with pytest.raises(WeChatConfigError, match="overrides"):
        load_service_config(config)


def test_missing_cancel_authorize_renew_and_preserve(tmp_path):
    config = tmp_path / "config.json"
    _, keys = account(tmp_path)
    assert "cancelled" in invoke(config, "local\n1\ncancel\n")
    assert not config.exists() and not (tmp_path / ".local").exists()
    config.write_text(json.dumps({"api_port": 8311}))
    output = invoke(config, f"local\n1\nauthorize\n{keys}\ny\n")
    assert "missing" in output and "matched" in output and str(keys) not in output
    old = config.read_bytes()
    runtime = load_service_config(config).runtime_dir
    invoke(config, "current\n")
    assert config.read_bytes() == old
    old_keys = keys.read_bytes()
    _, new = account(tmp_path, "test_alpha")
    # Leave the old file in place to exercise a real mismatch on the renewed synthetic source.
    new.rename(tmp_path / "renew.json")
    keys.write_bytes(old_keys)
    keys.chmod(0o600)
    assert status(config, 1)["status"] == "expired"
    assert not verify_setup_query(config_file=str(config))["ok"]
    output = invoke(config, "current\ncancel\n")
    assert "Previously verified" in output and config.read_bytes() == old
    invoke(config, f"current\nauthorize\n{tmp_path / 'renew.json'}\ny\n")
    assert status(config)["account_match"] == "matched"
    assert load_service_config(config).api_port == 8311
    assert load_service_config(config).runtime_dir == runtime


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_permission_unsupported_and_no_records(tmp_path):
    config = tmp_path / "config.json"
    _, keys = account(tmp_path, empty=True)
    config.write_text(json.dumps({"keys_file": str(keys)}))
    keys.chmod(0o644)
    assert "permission_denied" in invoke(config, "local\n1\ncancel\n")
    keys.chmod(0o600)
    invoke(config, "local\n1\ny\n", code=1)
    assert status(config, 1)["status"] == "no_records"
    keys.write_text("invalid-secret-material")
    assert status(config, 1)["status"] == "unsupported"
    assert "invalid-secret-material" not in invoke(config, "current\ncancel\n")


def test_demo_and_export_are_isolated_and_read_errors_are_not_empty(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    monkeypatch.setattr("chatvault_mcp.onboarding.discover_accounts", lambda: pytest.fail("unexpected account access"))
    assert "Local media sample: available" in invoke(config, "demo\n")
    assert not config.exists()
    archive = tmp_path / "export.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("chat.txt", "2026-09-01 12:00:00 Ada: Synthetic text\n"
                                   "2026-10-05 12:00:00 Ada: [Image: image.png]\n")
        bundle.writestr("image.png", b"sample")
    output = invoke(config, f"zip\n{archive}\n")
    assert "Synthetic text" not in output
    report = status(config)
    assert report["visible_dates"] == {"start": "2026-09-01", "end": "2026-10-05"}
    assert report["account_match"] == "not_applicable" and report["media_sample"] == "available"
    cfg = load_service_config(config)
    assert cfg.db_dir == cfg.decrypted_dir
    server = create_mcp_server(cfg, read_only=True)
    assert server.call_tool_sync("wechat_core_imported_search", {"query": "Synthetic"})["count"] == 1
    cfg.imported_archive_path.write_bytes(b"broken")
    assert status(config, 1)["status"] == "read_failed"


async def test_revocation_denies_running_mcp_resources_prompts_rest_and_reopen(tmp_path):
    config = tmp_path / "config.json"
    _, keys = account(tmp_path)
    config.write_text(json.dumps({"keys_file": str(keys)}))
    invoke(config, "local\n1\ny\n")
    cfg = load_service_config(config)
    server = create_mcp_server(cfg, read_only=True)
    headers = {"Authorization": "Bearer synthetic"}
    with TestClient(create_api_app(cfg, api_token="synthetic"), headers=headers) as client:
        assert client.get("/api/stats").json()["chats"] == 3
        assert server.call_tool_sync("wechat_core_sessions")["sessions"]
        assert await server.read_resource("wechat-core://health")
        invoke(config, flags=("--revoke",))
        assert client.get("/api/stats").status_code == 403
        assert "sessions" not in server.call_tool_sync("wechat_core_sessions")
        with pytest.raises(ToolError, match="revoked"):
            await server.call_tool("wechat_core_sessions", {})
        with pytest.raises(ValueError, match="revoked"):
            await server.read_resource("wechat-core://health")
        with pytest.raises(ValueError, match="revoked"):
            await server.get_prompt("group_digest")
        with pytest.raises(WeChatConfigError, match="revoked"):
            load_service_config(config)
        assert status(config, 1)["status"] == "revoked"
        assert run_doctor(str(config))["checks"][0]["id"] == "source_grant"
        invoke(config, "current\ny\n")
        assert status(config)["ok"]
        assert client.get("/api/stats").status_code == 403
        assert "sessions" not in server.call_tool_sync("wechat_core_sessions")


async def test_export_revoke_across_stdio_process(tmp_path):
    config = tmp_path / "config.json"
    archive = tmp_path / "archive.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("chat.txt", "2026-09-01 12:00:00 Ada: unique marker for revocation\n")
    invoke(config, f"zip\n{archive}\n")
    exe = Path(sys.executable).with_name("chatvault-mcp.exe" if os.name == "nt" else "chatvault-mcp")
    params = StdioServerParameters(
        command=str(exe), args=["mcp", "--read-only", "--config", str(config)],
        env={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CHATVAULT_MCP_DISABLE_KEYCHAIN": "1"},
        cwd=tmp_path,
    )
    async with stdio_client(params) as streams, ClientSession(
        *streams, read_timeout_seconds=timedelta(seconds=15)
    ) as client:
        await client.initialize()
        response = await client.call_tool("wechat_core_imported_search", {"query": "unique"})
        assert not response.isError and "unique marker" in response.content[0].text
        invoke(config, flags=("--revoke",))
        denied = await client.call_tool("wechat_core_imported_search", {"query": "unique"})
        assert denied.isError and "revoked" in denied.content[0].text
        assert "unique marker" not in denied.content[0].text


def test_revoked_zip_requires_reimport_and_fresh_service(tmp_path):
    config = tmp_path / "config.json"
    archive = tmp_path / "archive.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("chat.txt", "2026-09-01 12:00:00 Ada: original marker\n")
    invoke(config, f"zip\n{archive}\n")
    old = load_service_config(config)
    running = create_mcp_server(old, read_only=True)
    invoke(config, flags=("--revoke",))
    revoked = config.read_bytes()
    assert "Reimport" in invoke(config, "current\ncancel\n")
    assert config.read_bytes() == revoked and status(config, 1)["status"] == "revoked"
    with pytest.raises(WeChatConfigError, match="revoked"):
        load_service_config(config)
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("chat.txt", "2026-09-02 12:00:00 Ada: replacement marker\n")
    invoke(config, f"current\nzip\n{archive}\n")
    fresh = load_service_config(config)
    assert fresh.source_grant_id != old.source_grant_id
    assert fresh.imported_archive_path != old.imported_archive_path and old.imported_archive_path.is_file()
    tool = "wechat_core_imported_search"
    denied = running.call_tool_sync(tool, {"query": "marker"})
    assert denied["code"] == "PermissionError" and "revoked" in denied["message"] and "count" not in denied
    restarted = create_mcp_server(fresh, read_only=True)
    assert restarted.call_tool_sync(tool, {"query": "replacement"})["count"] == 1
    assert restarted.call_tool_sync(tool, {"query": "original"})["count"] == 0


def test_failed_local_switch_keeps_previous_grant_and_removes_partial_snapshot(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    first, keys = account(tmp_path)
    _, other_keys = account(tmp_path, "test_beta")
    config.write_text(json.dumps({"keys_file": str(keys)}))
    invoke(config, "local\n1\ny\n")
    before = config.read_bytes()
    sources = load_service_config(config).decrypted_dir.parents[1]
    original = set(sources.iterdir())
    monkeypatch.setattr("chatvault_mcp.onboarding.SyncManager.sync_all",
                        lambda *a, **kw: SyncSummary(total=1, failed=1))
    output = invoke(config, f"local\n2\nauthorize\n{other_keys}\ny\n", code=1)
    assert "read_failed" in output and str(other_keys) not in output
    assert config.read_bytes() == before and set(sources.iterdir()) == original
    assert load_service_config(config).db_dir == first.resolve()
    assert status(config)["ok"]


def test_failed_import_and_concurrent_revocation_leave_no_new_source(tmp_path, monkeypatch):
    import chatvault_mcp.onboarding as onboarding

    config = tmp_path / "config.json"
    _, keys = account(tmp_path)
    config.write_text(json.dumps({"keys_file": str(keys)}))
    invoke(config, "local\n1\ny\n")
    original = config.read_bytes()
    roots = tmp_path / ".local/share/chatvault-mcp/sources"
    files = set(roots.iterdir())
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"broken")
    assert "read_failed" in invoke(config, f"zip\n{bad}\n", code=1)
    assert original == config.read_bytes() and files == set(roots.iterdir())
    check = onboarding._snapshot_results

    def revoke(*args, **kwargs):
        result = check(*args, **kwargs)
        current = json.loads(config.read_text())
        current["source_grant"]["active"] = False
        config.write_text(json.dumps(current))
        return result

    monkeypatch.setattr(onboarding, "_snapshot_results", revoke)
    with ZipFile(bad, "w") as bundle:
        bundle.writestr("chat.txt", "2026-09-01 12:00:00 Ada: local testing\n")
    assert "changed during setup" in invoke(config, f"zip\n{bad}\n", code=1)
    assert files == set(roots.iterdir())
    assert status(config, 1)["status"] == "revoked"


def test_existing_setup_surfaces_and_legacy_selection(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    db, keys = account(tmp_path)
    account(tmp_path, "test_beta")
    # Preview before first selection may only inventory, never check the latest account.
    initial = json.loads(invoke(config, flags=("--json",)))["onboarding"]
    assert initial["state"] == "selection_required" and initial["selected_account"] is None
    assert len(initial["accounts"]) == 2
    unselected = json.loads(invoke(config, flags=("--verify", "--json"), code=1))
    assert unselected["verify"]["checks"]["status"] == "selection_required"
    assert all(initial[k] for k in ("source", "supported_versions", "access", "storage", "cancel", "restart", "revoke"))
    assert "test_alpha" not in json.dumps(initial) and str(tmp_path) not in json.dumps(initial)
    output = invoke(config, "local\n0\n", flags=("--interactive",))
    assert "cancelled" in output and not config.exists()
    # A pre-existing db_dir/wxid pair pins the older account without a new grant or a write.
    cfg = {"wxid": db.parent.name, "db_dir": str(db), "keys_file": str(keys),
           "decrypted_dir": str(tmp_path / "seed" / "decrypted")}
    config.write_text(json.dumps(cfg))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: {"checks": [], "overall": "ok"})
    overview = json.loads(invoke(config, flags=("--json",)))["onboarding"]
    assert overview["selected_account"] == initial["accounts"][0]["label"]
    assert [a["selected"] for a in overview["accounts"]] == [True, False]
    payload = json.loads(invoke(config, flags=("--verify", "--json")))
    checks = payload["verify"]["checks"]
    assert checks["account_match"] == "matched" and checks["text_readable"] == "readable"
    assert checks["media_sample"] and checks["visible_dates"]["start"]
    assert json.loads(config.read_text()) == cfg
    output = invoke(config, "current\ny\nskip\nn\n", flags=("--interactive",))
    for label in ("Saved local account", "Account match", "Text:", "Visible dates", "Local media sample", "--revoke"):
        assert label in output
    assert load_config(config).db_dir == db
    invoke(config, flags=("--revoke",))
    after = json.loads(invoke(config, flags=("--verify", "--json"), code=1))
    assert after["onboarding"]["state"] == after["verify"]["checks"]["status"] == "revoked"

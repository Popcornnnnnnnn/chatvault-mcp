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

"""Two local workers must keep their routes, status and lifecycle separate."""

import json
import os
from pathlib import Path
import plistlib
import re
from unittest.mock import patch

from click.testing import CliRunner
import pytest

from chatvault_mcp import daemon
from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main
from chatvault_mcp.config import WeChatConfigError, load_config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.mcp import create_mcp_server


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(("CHATVAULT_", "WECHAT_", "SUDO_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("CHATVAULT_MCP_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)
    paths = []
    for label in ("alpha", "bravo"):
        root = tmp_path / label
        (root / "snapshot").mkdir(parents=True)
        path = root / "config.json"
        path.write_text(json.dumps({
            "db_dir": str(root / "db_storage"),
            "decrypted_dir": str(root / "snapshot"),
            "runtime_dir": str(root / "runtime"),
            "keys_file": str(root / "keys.json"),
        }))
        paths.append(path)
    return paths


@pytest.mark.parametrize("args", [["api"], ["serve", "--mode", "all"], ["mcp"], ["sync"]])
@pytest.mark.parametrize("bad", [None, "{", '{"db_dir":"alpha","db_dir":"bravo"}'])
def test_selected_config_failure_never_starts_default_worker(accounts, args, bad, monkeypatch):
    a, b = accounts
    monkeypatch.setenv("CHATVAULT_CONFIG_FILE", str(a))
    if bad is None:
        b.unlink()
    else:
        b.write_text(bad)
    with (
        patch("chatvault_mcp.config.discover_accounts") as discover,
        patch("chatvault_mcp.cli.SyncManager") as sync,
        patch("chatvault_mcp.api.server.create_api_app") as api,
        patch("chatvault_mcp.mcp.create_mcp_server") as mcp,
        patch("threading.Thread"),
        patch("uvicorn.run"),
    ):
        result = CliRunner().invoke(main, ["-c", str(b), *args])
    assert result.exit_code == 1
    discover.assert_not_called()
    api.assert_not_called()
    mcp.assert_not_called()
    sync.assert_not_called()
    assert not (a.parent / "runtime").exists()


@pytest.mark.parametrize("factory", [create_api_app, create_mcp_server])
def test_factories_refuse_mixed_snapshots_before_creating_runtime(accounts, factory):
    a, b = map(load_config, accounts)
    with pytest.raises(WeChatConfigError, match="snapshot"):
        factory(a, reader=HistoryReader(b.decrypted_dir))
    assert not a.runtime_dir.exists()


@pytest.mark.parametrize("factory", [create_api_app, create_mcp_server])
def test_factories_refuse_broken_env_selection(accounts, monkeypatch, factory):
    a, b = accounts
    monkeypatch.setenv("WECHAT_CONFIG_FILE", str(b))
    monkeypatch.setenv("CHATVAULT_DB_DIR", str(a.parent / "db_storage"))
    b.write_text('{"api_port":"bad"}')
    with pytest.raises(WeChatConfigError):
        factory()


@pytest.mark.parametrize("args", [["api"], ["serve", "--mode", "all"], ["mcp"]])
def test_snapshot_worker_does_not_borrow_active_source(accounts, args, monkeypatch):
    a, b = accounts
    monkeypatch.setenv("CHATVAULT_CONFIG_FILE", str(a))
    doc = json.loads(b.read_text())
    del doc["db_dir"]
    b.write_text(json.dumps(doc))
    with (
        patch("chatvault_mcp.config.discover_accounts") as discover,
        patch("chatvault_mcp.api.server.create_api_app") as api,
        patch("chatvault_mcp.mcp.create_mcp_server") as mcp,
        patch("threading.Thread"),
        patch("uvicorn.run"),
    ):
        result = CliRunner().invoke(main, [*args, "--config", str(b)])
    assert result.exit_code == 0, result.output
    discover.assert_not_called()
    for factory in [f for f in (api, mcp) if f.called]:
        cfg = factory.call_args.args[0]
        assert cfg.decrypted_dir == cfg.db_dir == b.parent / "snapshot"
        assert cfg.runtime_dir == b.parent / "runtime"
    assert api.called == (args[0] != "mcp")
    assert mcp.called == (args[0] != "api")
    assert not (a.parent / "runtime").exists()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_label_status_and_uninstall_are_independent(accounts, platform):
    manager = daemon.get_service_manager(platform=platform)
    status = {}
    with (
        patch("chatvault_mcp.daemon._run_launchctl") as launchctl,
        patch("chatvault_mcp.systemd_user._systemctl", return_value="LoadState=not-found\n"),
    ):
        launchctl.return_value.returncode = 1
        for count, config in enumerate(accounts, 1):
            label = config.parent.name
            result = manager.install(label=label, config_file=Path(label) / "config.json", load=False)
            path = Path(result["status_file"])
            if platform == "darwin":
                args = plistlib.loads(Path(result["plist_path"]).read_bytes())["ProgramArguments"]
            else:
                unit = Path(result["unit_path"]).read_text(encoding="utf-8")
                exec_line = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
                args = [json.loads(token) for token in re.findall(r'"(?:\\.|[^"\\])*"', exec_line)]
            assert args[args.index("--config") + 1] == str(config.resolve())
            assert args[args.index("--status-file") + 1] == str(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"2026-01-01T00:00:00Z ok (CLI exit 0)\nTotal: {count}\n")
            status[label] = path
        assert len(set(status.values())) == 2
        assert manager.status(label="alpha")["last_sync"]["total"] == 1
        assert manager.status(label="bravo")["last_sync"]["total"] == 2
        assert manager.status()["last_sync"] is None
        assert manager.uninstall(label="alpha", unload=False)["removed"]
        assert manager.status(label="bravo")["plist_exists" if platform == "darwin" else "unit_exists"]
        assert all(path.exists() for path in status.values())


def test_explicit_status_and_daemon_rebinding(accounts):
    a, b = accounts
    manager = daemon.get_service_manager(platform="darwin")
    with patch("chatvault_mcp.daemon._run_launchctl") as launchctl:
        launchctl.return_value.returncode = 1
        result = manager.install(label="alpha", config_file=a, status_file=Path("custom.status"), load=False)
        assert manager.status(label="alpha")["status_file"] == str(Path.cwd() / "custom.status")
        plist = Path(result["plist_path"])
        original = plist.read_bytes()
        launchctl.reset_mock()
        with pytest.raises(ValueError):
            manager.install(label="alpha", config_file=b)
        assert plist.read_bytes() == original
        for doc in ({"Label": "alpha", "ProgramArguments": ["/bin/false"]},
                    dict(plistlib.loads(original), Label="Alpha")):
            foreign = plistlib.dumps(doc)
            plist.write_bytes(foreign)
            for operation in (manager.install, manager.uninstall, manager.status):
                with pytest.raises(ValueError):
                    operation(label="alpha")
                assert plist.read_bytes() == foreign
        launchctl.assert_not_called()


def test_daemon_cli_pins_env_and_checks_config_before_launchctl(accounts, monkeypatch):
    a, b = accounts
    monkeypatch.setenv("WECHAT_CONFIG_FILE", str(a))
    runner = CliRunner()
    with patch("chatvault_mcp.daemon._run_launchctl") as launchctl:
        result = runner.invoke(main, ["daemon", "install", "--label", "alpha", "--no-load", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        plist = Path(payload.get("plist_path") or payload["unit_path"])
        if "plist_path" in payload:
            install_args = plistlib.loads(plist.read_bytes())["ProgramArguments"]
        else:
            exec_line = next(
                line for line in plist.read_text(encoding="utf-8").splitlines()
                if line.startswith("ExecStart=")
            )
            install_args = [json.loads(token) for token in re.findall(r'"(?:\\.|[^"\\])*"', exec_line)]
        assert install_args[install_args.index("--config") + 1] == str(a)
        for args in (["-c", str(b), "daemon", "status"], ["daemon", "uninstall", "-c", str(b)]):
            result = runner.invoke(main, [*args, "--label", "alpha"])
            assert result.exit_code == 1 and "configuration differs" in result.output
            assert plist.is_file()
        a.unlink()
        result = runner.invoke(main, ["daemon", "uninstall", "--label", "alpha", "--no-unload", "-c", str(a)])
        assert result.exit_code == 0 and not plist.exists()
        launchctl.assert_not_called()


def test_old_shared_status_is_not_attributed_to_custom_label(accounts):
    default = Path.home() / daemon.DEFAULT_STATUS_REL
    default.parent.mkdir(parents=True, exist_ok=True)
    default.write_text("2026-01-01T00:00:00Z ok (CLI exit 0)\nTotal: 9\n")
    manager = daemon.get_service_manager(platform="linux")
    assert manager.status()["last_sync"]["total"] == 9
    manager.install(label="alpha", status_file=default, load=False)
    assert manager.status(label="alpha")["last_sync"] is None
    with pytest.raises(ValueError):
        manager.uninstall(label=" alpha ")


def test_installed_status_accepts_windows_console_script(tmp_path):
    status = tmp_path / "alpha.status"
    config = tmp_path / "config.json"
    plist = tmp_path / "alpha.plist"
    plist.write_bytes(daemon.render_launchagent_plist(
        label="alpha",
        status_file=status,
        config_file=config,
        command=["/opt/venv/bin/chatvault-mcp.exe"],
    ))
    assert daemon._installed_status_path(plist, "alpha", config) == status


def test_two_rest_apps_keep_same_session_id_and_tokens_separate(accounts, monkeypatch):
    from contextlib import closing
    import sqlite3

    from fastapi.testclient import TestClient

    apps = []
    headers = []
    for count, config in enumerate(accounts, 1):
        root = config.parent
        session = root / "snapshot/session"
        session.mkdir()
        with closing(sqlite3.connect(session / "session.db")) as db, db:
            db.execute("CREATE TABLE SessionTable(username, type, unread_count, summary, last_timestamp, last_msg_sender)")
            db.execute("INSERT INTO SessionTable VALUES ('same', 1, ?, '', 1700000000, '')", (count,))
        monkeypatch.setenv("CHATVAULT_CONFIG_FILE", str(config))
        apps.append(create_api_app())
        token = (root / "runtime/api-token").read_text().strip()
        headers.append({"Authorization": f"Bearer {token}"})

    for index, app in enumerate(apps):
        with TestClient(app) as client:
            assert client.get("/api/chats", headers=headers[1 - index]).status_code == 401
            rows = client.get("/api/chats", headers=headers[index]).json()
            assert [(row["username"], row["unread_count"]) for row in rows] == [("same", index + 1)]

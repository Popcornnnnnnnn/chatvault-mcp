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

"""Offline Linux service lifecycle with a synthetic home and no live systemd session."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from click.testing import CliRunner

from chatvault_mcp.cli import main
from chatvault_mcp.daemon import get_service_manager
from chatvault_mcp.systemd_user import SystemdUserServiceManager


pytestmark = pytest.mark.skipif(os.name != "posix", reason="systemd unit file semantics require POSIX")


@pytest.fixture
def linux(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CHATVAULT_MCP_NO_UPDATE_CHECK", "1")
    for name in ("SUDO_USER", "CHATVAULT_CONFIG_FILE", "WECHAT_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        "chatvault_mcp.daemon.resolve_daemon_command", lambda: ["/opt/Chat Vault/bin/python", "-m", "chatvault_mcp.cli"]
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected systemctl call"))
    assert isinstance(get_service_manager(), SystemdUserServiceManager)
    return tmp_path / "settings/systemd/user/chatvault-mcp-sync.service"


def invoke(*args):
    return CliRunner().invoke(main, ["daemon", *args])


def report(*args):
    result = invoke(*args, "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_preview_and_offline_unit_are_literal_private_and_reversible(linux, tmp_path):
    config = 'notes "中文" ${HOME} %h \\ test.json'
    opts = ["--config", config, "--core-only", "--fallback-interval", "12", "--debounce-ms", "125"]
    preview = invoke("install", "--print-only", *opts)
    assert preview.exit_code == 0
    assert not linux.parent.exists()
    assert 'ExecStart=":/opt/Chat Vault/bin/python" "-m" "chatvault_mcp.cli" "sync" "--watch"' in preview.output
    assert json.dumps(str(tmp_path / config).replace("%", "%%"), ensure_ascii=False) in preview.output
    assert '"--fallback-interval" "12.0"' in preview.output and '"--debounce-ms" "125"' in preview.output
    assert '"--core-only"' in preview.output and '"--scheduled"' in preview.output
    assert "WantedBy=default.target" in preview.output and "UMask=0077" in preview.output
    linux.parent.mkdir(parents=True)
    linux.parent.chmod(0o755)
    installed = report("install", "--no-load", *opts)
    assert installed["written"] and not installed["loaded"]
    assert Path(installed["unit_path"]) == linux
    assert linux.read_text() == preview.output
    assert linux.stat().st_mode & 0o777 == 0o600
    assert linux.parent.stat().st_mode & 0o777 == 0o755
    assert report("install", "--no-load", *opts) == installed
    assert invoke("install", "--no-load").exit_code == 1
    assert linux.read_text() == preview.output
    assert report("uninstall", "--no-unload")["removed"]
    assert not linux.exists()
    assert not report("uninstall")["removed"]


def test_user_session_lifecycle_and_counts(linux, tmp_path, monkeypatch):
    path = linux.with_name("chatvault-mcp-sync-work.service")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({k: str(tmp_path / k) for k in ("db_dir", "keys_file", "decrypted_dir", "runtime_dir")}))
    ops = []

    def run(command, **kwargs):
        assert command[:2] == ["systemctl", "--user"]
        assert kwargs["timeout"] > 0 and kwargs["capture_output"]
        ops.append(command[2:])
        if command[2] == "show":
            assert command[-1] == path.name
            if not path.exists():
                return subprocess.CompletedProcess(command, 4, "LoadState=not-found\n")
            return subprocess.CompletedProcess(command, 0, (
                f"LoadState=loaded\nFragmentPath={path}\nUnitFileState=enabled\n"
                "ActiveState=active\nMainPID=401\nExecMainStatus=0\n"
            ))
        return subprocess.CompletedProcess(command, 0, "")

    monkeypatch.setattr(subprocess, "run", run)
    label = ["--label", "work"]
    installed = report("install", *label, "-c", "config.json")
    assert installed["loaded"] and path.is_file()
    assert [op[0] for op in ops] == ["show", "daemon-reload", "show", "enable"]
    assert ops[-1] == ["enable", "--now", path.name]
    status = Path(installed["status_file"])
    assert status.name == "scheduled-sync.work.status"
    status.parent.mkdir(parents=True)
    status.write_text("2026-01-01T00:00:00Z ok (CLI exit 0)\n Synced: 2\n Other: secret-marker\n")
    state = report("status", *label)
    assert state["loaded"] and state["enabled"] and state["active_state"] == "active"
    assert state["pid"] == 401 and state["last_exit_status"] == 0
    assert state["last_sync"]["synced"] == 2 and "secret-marker" not in str(state)
    assert "active (pid=401" in invoke("status", *label).output
    assert report("uninstall", *label, "--keep-unit")["unloaded"] and path.exists()
    assert ops[-1] == ["disable", "--now", path.name]
    assert report("uninstall", *label)["removed"] and not path.exists()
    assert ops[-2:] == [["disable", "--now", path.name], ["daemon-reload"]]
    assert config.exists() and status.exists()
    missing = report("status", *label)
    assert not missing["unit_exists"] and missing["active_state"] == "not-found"
    assert missing["last_sync"]["synced"] == 2


def test_refuses_unsafe_paths_invalid_configs_and_other_units(linux, tmp_path):
    for options in (["--label", "../bad"], ["--config", "a\nExecStart=bad"], ["--fallback-interval", "nan"]):
        assert invoke("install", "--no-load", *options).exit_code == 1
    config = tmp_path / "incomplete.json"
    config.write_text('{"db_dir": "relative"}')
    assert "absolute" in invoke("install", "-c", str(config)).output
    assert not linux.exists()
    linux.parent.mkdir(parents=True)
    linux.write_text("unrelated")
    for options in (["install", "--no-load"], ["uninstall"], ["status"]):
        assert invoke(*options).exit_code == 1
    assert linux.read_text() == "unrelated"
    linux.unlink()
    linux.symlink_to(config)
    assert invoke("install", "--no-load").exit_code == 1
    assert invoke("uninstall", "--no-unload").exit_code == 1
    assert linux.is_symlink() and config.is_file()


def test_session_failures_are_distinct_from_stopped_and_preserve_unit(linux, monkeypatch):
    report("install", "--no-load")

    def fail(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 30, stderr=b"secret-marker diagnostics")

    monkeypatch.setattr(subprocess, "run", fail)
    state = report("status")
    assert state["loaded"] is None and state["active_state"] == "unknown"
    assert "systemctl --user" in state["manager_error"] and "secret-marker" not in str(state)
    assert invoke("uninstall").exit_code == 1 and linux.exists()

    def show(command, **kwargs):
        assert command[2] == "show"
        return subprocess.CompletedProcess(command, 0, "LoadState=loaded\nFragmentPath=/different.service\n")

    monkeypatch.setattr(subprocess, "run", show)
    assert invoke("uninstall").exit_code == 1 and linux.exists()


def test_unavailable_manager_does_not_partially_install(linux, tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({k: str(tmp_path / k) for k in ("db_dir", "keys_file", "decrypted_dir", "runtime_dir")}))
    monkeypatch.setenv("CHATVAULT_CONFIG_FILE", "config.json")

    def unavailable(command, **kwargs):
        assert command[:3] == ["systemctl", "--user", "show"]
        return subprocess.CompletedProcess(command, 1, "", "sensitive-output")

    monkeypatch.setattr(subprocess, "run", unavailable)
    result = invoke("install")
    assert result.exit_code == 1 and "systemctl --user" in result.output
    assert "sensitive-output" not in result.output and not linux.exists()
    report("install", "--no-load")
    assert str(config) in linux.read_text()

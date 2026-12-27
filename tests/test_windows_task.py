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


import json
import subprocess
import sys

import pytest
from click.testing import CliRunner

from chatvault_mcp.cli import main
from chatvault_mcp.windows_task import manage


def test_scheduled_sync_uses_literal_arguments(monkeypatch, tmp_path):
    config = tmp_path / "中文 & $test.json"
    monkeypatch.setattr("chatvault_mcp.windows_task.task_config", lambda path: None)
    config.write_text("{}", encoding="utf-8")
    program = tmp_path / "pythonw.exe"
    program.touch()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    monkeypatch.setenv("SystemRoot", str(tmp_path))

    def run(command, *, env, **options):
        assert str(config) not in command[-1]
        assert env["CV_PROGRAM"] == str(program)
        assert env["CV_ARGUMENTS"].endswith(f'--config "{config}"')
        assert env["CV_OPERATION"] == "install"
        assert env["CV_LABEL"] == "qa"
        assert options["check"] and options["timeout"] > 0
        return subprocess.CompletedProcess(command, 0, b'{"installed":true}')

    monkeypatch.setattr(subprocess, "run", run)
    result = CliRunner().invoke(main, ["daemon", "task", "install", "--label", "qa",
                                       "--config", str(config), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["installed"]


def test_task_rejects_unsafe_label_and_missing_config(monkeypatch):
    import click

    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(click.ClickException, match="label"):
        manage("uninstall", "../other", None)
    with pytest.raises(click.ClickException, match="--config"):
        manage("install", "default", None)

def test_scheduled_sync_never_discovers_an_account_for_missing_config(tmp_path):
    args = ["sync", "--scheduled", "--watch", "--config", str(tmp_path / "missing.json")]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 1
    assert "Config file not found" in result.output


def test_task_config_pins_account_and_runtime(tmp_path, monkeypatch):
    from chatvault_mcp.windows_task import task_config

    data = {k: str(tmp_path / k) for k in ("db_dir", "keys_file", "decrypted_dir", "runtime_dir")}
    path = tmp_path / "config.json"
    monkeypatch.setenv("CHATVAULT_RUNTIME_DIR", str(tmp_path / "different"))
    monkeypatch.setenv("CHATVAULT_WXID", "wxid_other")
    for account in ("wxid_demo", ""):
        path.write_text(json.dumps(dict(data, wxid=account)), encoding="utf-8")
        cfg = task_config(path)
        assert cfg.runtime_dir == (tmp_path / "runtime_dir").resolve()
        assert cfg.wxid == account

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("CHATVAULT_API_PORT", raising=False)
    path.write_text(json.dumps(dict(data, api_port="oops")), encoding="utf-8")
    result = CliRunner().invoke(main, ["daemon", "task", "install", "--config", str(path)])
    assert result.exit_code == 1
    assert "Invalid scheduled sync configuration" in result.output


@pytest.mark.parametrize("label", [".", "..", "work.", "a..b"])
def test_task_rejects_ambiguous_labels(label):
    result = CliRunner().invoke(main, ["daemon", "task", "stop", "--label", label])
    assert "Invalid task label" in result.output


@pytest.mark.parametrize("code, expected", [(41, "ownership"), (42, "configuration differs")])
def test_task_refusal_does_not_echo_private_output(monkeypatch, code, expected):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", "system")

    def denied(*args, **kwargs):
        raise subprocess.CalledProcessError(code, args, stderr=b"private diagnostic")

    monkeypatch.setattr(subprocess, "run", denied)
    result = CliRunner().invoke(main, ["daemon", "task", "status"])
    assert result.exit_code == 1
    assert expected in result.output
    assert "private diagnostic" not in result.output


@pytest.mark.parametrize("operation", ["status", "stop", "uninstall"])
def test_task_management_checks_config_even_after_file_removal(tmp_path, monkeypatch, operation):
    config = tmp_path / "account bravo.json"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("CV_ARGUMENTS", "inherited")

    def run(command, *, env, **options):
        script = command[-1]
        assert env["CV_LABEL"] == "bravo"
        assert env["CV_ARGUMENTS"] == subprocess.list2cmdline([
            "-m", "chatvault_mcp.cli", "sync", "--watch", "--scheduled", "--config", str(config.resolve()),
        ])
        assert script.index("$job.Name -cne $name") < script.index("$job.Stop(")
        assert script.index("$a.Arguments -cne $env:CV_ARGUMENTS") < script.index('if ($op -eq "install")')
        raise subprocess.CalledProcessError(42, command)

    monkeypatch.setattr(subprocess, "run", run)
    result = CliRunner().invoke(main, ["-c", str(config), "daemon", "task", operation, "--label", "bravo"])
    assert result.exit_code == 1
    assert "configuration differs" in result.output
    assert str(config) not in result.output


def test_windows_launchagent_error_does_not_write_plist(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    directory = tmp_path / "agents"
    result = CliRunner().invoke(main, ["daemon", "install", "--plist-dir", str(directory)])
    assert result.exit_code == 1 and "daemon task install" in result.output
    assert not directory.exists()

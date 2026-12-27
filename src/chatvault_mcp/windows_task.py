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


"""Interactive, least-privilege Task Scheduler jobs for Windows sync."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import click

from chatvault_mcp.private_files import _reject_path_symlinks


# Use COM so lookup, registration and state don't depend on localized schtasks output.
_SCRIPT = r"""
$ErrorActionPreference = "Stop"
$s = New-Object -ComObject Schedule.Service
$s.Connect()
$root = $s.GetFolder("\")
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$name = "ChatVault-Sync-$sid-$env:CV_LABEL"
$owner = "ChatVault sync v1 $sid"
$op = $env:CV_OPERATION
try { $job = $root.GetTask($name) }
catch {
    if ($_.Exception.HResult -ne -2147024894) { throw }
    $job = $null
}
if ($job) {
    $existing = $job.Definition
    $principal = $existing.Principal
    $user = $principal.UserId
    if ($user -ne $sid) {
        $user = ([Security.Principal.NTAccount]::new($user)).Translate([Security.Principal.SecurityIdentifier]).Value
    }
    if ($job.Name -cne $name -or $existing.RegistrationInfo.Description -ne $owner -or $user -ne $sid -or
        $principal.LogonType -ne 3 -or $principal.RunLevel -ne 0 -or
        $existing.Actions.Count -ne 1 -or $existing.Actions.Item(1).Type -ne 0) {
        exit 41
    }
    $a = $existing.Actions.Item(1)
    if ($env:CV_ARGUMENTS -and $a.Arguments -cne $env:CV_ARGUMENTS) { exit 42 }
    if ($op -eq "install" -and $a.Path -ne $env:CV_PROGRAM) { exit 42 }
}
if ($op -eq "install") {
    if (-not $job) {
        $d = $s.NewTask(0)
        $d.RegistrationInfo.Description = $owner
        $d.Principal.UserId = $sid
        $d.Principal.LogonType = 3
        $d.Principal.RunLevel = 0
        $logon = $d.Triggers.Create(9)
        $logon.UserId = $sid
        $logon.Repetition.Interval = "PT1M"
        $d.Settings.StartWhenAvailable = $true
        $d.Settings.DisallowStartIfOnBatteries = $false
        $d.Settings.StopIfGoingOnBatteries = $false
        $d.Settings.ExecutionTimeLimit = "PT0S"
        # A manually launched task may not receive RestartOnFailure retries.
        $tick = $d.Triggers.Create(1)
        $tick.StartBoundary = (Get-Date).AddMinutes(1).ToString("yyyy-MM-ddTHH:mm:ss")
        $tick.Repetition.Interval = "PT1M"
        $d.Settings.MultipleInstances = 2
        $a = $d.Actions.Create(0)
        $a.Path = $env:CV_PROGRAM
        $a.Arguments = $env:CV_ARGUMENTS
        $job = $root.RegisterTaskDefinition($name,$d,2,$sid,$null,3)
    }
    if (-not $job.Enabled) { $job.Enabled = $true }
    if ($job.State -ne 4) { $null = $job.Run($null) }
}
if ($job -and $op -in "stop","uninstall") {
    $job.Enabled = $false
    $job.Stop(0)
    if ($op -eq "uninstall") {
        $root.DeleteTask($name,0)
        $job = $null
    }
}
if ($job) { $job = $root.GetTask($name) }
@{installed=[bool]$job; enabled=[bool]$job.Enabled; running=($job.State -eq 4)} | ConvertTo-Json -Compress
"""


def task_config(path: Path):
    from chatvault_mcp.config import _read_config_file_strict, resolve_config

    target, data = _read_config_file_strict(_reject_path_symlinks(path), require_explicit=True)
    for key in ("db_dir", "keys_file", "decrypted_dir", "runtime_dir"):
        if not isinstance(data.get(key), str) or not Path(data[key]).is_absolute():
            raise click.ClickException(f"Scheduled sync requires an absolute {key} in config.json.")
    return resolve_config(
        target, data, db_dir=data["db_dir"], keys_file=data["keys_file"],
        decrypted_dir=data["decrypted_dir"], runtime_dir=data["runtime_dir"],
        wxid=data.get("wxid") or "",
    )


def manage(operation: str, label: str, config: Path | None) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}", label) or label.endswith(".") or ".." in label:
        raise click.ClickException("Invalid task label. Use 1-64 letters, digits, dots, underscores or hyphens.")
    if sys.platform != "win32":
        raise click.ClickException("Task Scheduler requires Windows.")
    env = dict(os.environ, CV_OPERATION=operation, CV_LABEL=label, CV_ARGUMENTS="")
    if operation == "install":
        if config is None:
            raise click.ClickException("Install requires --config pointing to an existing config.json.")
        from chatvault_mcp.config import WeChatConfigError

        try:
            config = _reject_path_symlinks(config.expanduser()).resolve(strict=True)
            task_config(config)
        except (WeChatConfigError, OSError, TypeError, ValueError, RuntimeError) as exc:
            raise click.ClickException("Invalid scheduled sync configuration.") from exc
        program = Path(sys.executable).with_name("pythonw.exe")
        if "%" in str(config) or "%" in str(program):
            raise click.ClickException("Task Scheduler paths must not contain percent signs.")
        if not program.is_file():
            raise click.ClickException("Install Python with pythonw.exe support.")
        env["CV_PROGRAM"] = str(program)
    if config is not None:
        # Stop and uninstall must still work after the selected file is removed.
        config = config.expanduser().resolve()
        env["CV_ARGUMENTS"] = subprocess.list2cmdline([
            "-m", "chatvault_mcp.cli", "sync", "--watch", "--scheduled", "--config", str(config),
        ])
    if not os.environ.get("SystemRoot"):
        raise click.ClickException("Windows SystemRoot is missing.")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", _SCRIPT],
            env=env, capture_output=True, timeout=30, check=True,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if isinstance(exc, subprocess.CalledProcessError):
            if exc.returncode == 41:
                raise click.ClickException("Task ownership or action mismatch. Choose another label.") from exc
            if exc.returncode == 42:
                raise click.ClickException("Task configuration differs. Choose another label or uninstall first.") from exc
        raise click.ClickException(
            f"Task Scheduler {operation} failed. Check permissions and existing task label before retrying."
        ) from exc

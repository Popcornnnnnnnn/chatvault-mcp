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

"""Linux per-user systemd service for scheduled sync."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile

from chatvault_mcp.config import WeChatConfigError, config_path, get_user_home, load_scheduled_config
from chatvault_mcp.daemon import (
    DEFAULT_DAEMON_LABEL, _read_status_snapshot, _resolve_status_file, _validate_label, _watch_args,
)
from chatvault_mcp.private_files import _reject_path_symlinks

_MARKER = "# Managed by chatvault-mcp daemon v1"
_PROPERTIES = "LoadState,FragmentPath,UnitFileState,ActiveState,MainPID,ExecMainStatus"


def _unit_path(label: str, directory: Path | None) -> Path:
    if os.environ.get("SUDO_USER"):
        raise ValueError("Run daemon as the signed-in user without sudo.")
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    base = xdg if xdg.is_absolute() else get_user_home() / ".config"
    folder = directory.expanduser() if directory else base / "systemd/user"
    suffix = "" if label == DEFAULT_DAEMON_LABEL else f"-{label}"
    return _reject_path_symlinks(folder / f"chatvault-mcp-sync{suffix}.service")


def _status_path(label: str, status_file: Path | None) -> Path:
    return _resolve_status_file(status_file, label).absolute()



def _unit_config_path(path: Path) -> Path | None:
    """Extract the configured --config path from a managed unit file."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if not line.startswith("ExecStart="):
            continue
        tokens = re.findall(r'"(?:\\.|[^"\\])*"', line.split("=", 1)[1])
        try:
            args = [json.loads(token) for token in tokens]
        except ValueError:
            return None
        for index, arg in enumerate(args[:-1]):
            if arg == "--config":
                return Path(args[index + 1].replace("%%", "%")).expanduser().absolute()
        return None
    return None


def _check_unit_config(path: Path, config_file: Path | None) -> None:
    if config_file is None or not path.exists():
        return
    installed = _unit_config_path(path)
    selected = Path(config_file).expanduser().absolute()
    if installed != selected:
        raise ValueError("Service configuration differs. Choose another --label or uninstall first.")

def _managed(path: Path) -> bool:
    if not path.exists():
        return False
    geteuid = getattr(os, "geteuid", None)
    owned = geteuid is None or path.stat().st_uid == geteuid()
    if path.is_file() and owned:
        with path.open("rb") as stream:
            if stream.readline(128) == (_MARKER + "\n").encode():
                return True
    raise ValueError("Refusing an unmanaged systemd unit. Choose another --label.")


def _write_unit(path: Path, text: str) -> None:
    if _managed(path):
        if path.read_bytes() != text.encode():
            raise ValueError("Service configuration differs. Choose another --label or uninstall first.")
        return
    # Publish exclusively without chmod on a shared systemd/user directory.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as stream:
        stream.write(text.encode())
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)


def _render(args: list[str]) -> str:
    if any(any(ord(char) < 32 or ord(char) == 127 for char in arg) for arg in args):
        raise ValueError("Control characters are not allowed in service paths.")
    # systemd's ':' prefix disables environment expansion, but not % specifiers.
    args = [":" + str(Path(args[0]).absolute()), *args[1:]]
    command = " ".join(json.dumps(arg.replace("%", "%%"), ensure_ascii=False) for arg in args)
    return f"""{_MARKER}
[Unit]
Description=ChatVault continuous sync

[Service]
Type=exec
ExecStart={command}
Restart=on-failure
RestartSec=10
UMask=0077
StandardOutput=null
StandardError=null

[Install]
WantedBy=default.target
"""


def _systemctl(*args: str) -> str:
    try:
        result = subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("systemctl --user unavailable or timed out. Check the systemd user session.") from exc
    if result.returncode and not (args[0] == "show" and "LoadState=not-found" in result.stdout.splitlines()):
        raise RuntimeError(f"systemctl --user {args[0]} failed ({result.returncode}). Check the systemd user session.")
    return result.stdout


def _properties(path: Path) -> dict[str, str]:
    output = _systemctl("show", f"--property={_PROPERTIES}", path.name)
    props = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if props.get("LoadState") != "not-found" and props.get("FragmentPath") != str(path):
        raise ValueError("systemd resolved a different unit. Check XDG_CONFIG_HOME and --label.")
    return props


class SystemdUserServiceManager:
    """Manage just ChatVault's unit in the invoking user's systemd session."""

    platform_name = "linux"
    supported = True

    def install(
        self, *, label: str = DEFAULT_DAEMON_LABEL, plist_dir: Path | None = None,
        core_only: bool = False, debounce_ms: int = 300, fallback_interval: float = 15.0,
        full_sync_interval: float = 300.0, status_file: Path | None = None,
        config_file: Path | None = None, superagent_rules: Path | None = None,
        print_only: bool = False, load: bool = True,
    ) -> dict:
        label = _validate_label(label)
        path = _unit_path(label, plist_dir)
        status = _status_path(label, status_file)
        config = config_path(config_file).absolute()
        if not math.isfinite(fallback_interval) or not math.isfinite(full_sync_interval):
            raise ValueError("Sync intervals must be finite.")
        args = _watch_args(
            core_only=core_only, debounce_ms=debounce_ms, fallback_interval=fallback_interval,
            full_sync_interval=full_sync_interval, status_file=status, config_file=config,
            superagent_rules=superagent_rules, label=label,
        )
        text = _render([*args, "--scheduled"])
        report = {
            "schema": "wechat.core.daemon-install.v1", "label": label, "unit_name": path.name,
            "unit_path": str(path), "status_file": str(status), "written": False, "loaded": False,
        }
        if print_only:
            return {**report, "unit_text": text}
        if load:
            if path != _unit_path(label, None):
                raise ValueError("Use --no-load for a custom unit directory.")
            try:
                load_scheduled_config(config)
            except (WeChatConfigError, OSError, TypeError, ValueError, RuntimeError) as exc:
                raise ValueError(
                    "Scheduled sync requires --config with absolute db_dir, keys_file, decrypted_dir and runtime_dir."
                ) from exc
            if not _managed(path) and _properties(path).get("LoadState") != "not-found":
                raise ValueError("A systemd service already uses this name. Choose another --label.")
        _write_unit(path, text)
        if load:
            _systemctl("daemon-reload")
            if _properties(path).get("LoadState") != "loaded":
                raise RuntimeError("systemd did not load the installed unit. Check XDG_CONFIG_HOME.")
            _systemctl("enable", "--now", path.name)
        return {**report, "written": True, "loaded": load}

    def uninstall(
        self, *, label: str = DEFAULT_DAEMON_LABEL, plist_dir: Path | None = None,
        unload: bool = True, keep_plist: bool = False,
        config_file: Path | None = None,
    ) -> dict:
        label = _validate_label(label)
        path = _unit_path(label, plist_dir)
        exists = _managed(path)
        _check_unit_config(path, config_file)
        if exists and unload:
            if path != _unit_path(label, None):
                raise ValueError("Use --no-unload for a custom unit directory.")
            if _properties(path).get("LoadState") == "not-found":
                raise RuntimeError("Unit not loaded. Check the user session or use --no-unload for offline removal.")
            _systemctl("disable", "--now", path.name)
        if exists and not keep_plist:
            path.unlink()
            if unload:
                _systemctl("daemon-reload")
        return {
            "schema": "wechat.core.daemon-uninstall.v1", "label": label, "unit_name": path.name,
            "unit_path": str(path), "unloaded": exists and unload, "removed": exists and not keep_plist,
        }

    def status(
        self, *, label: str = DEFAULT_DAEMON_LABEL, plist_dir: Path | None = None,
        status_file: Path | None = None,
        config_file: Path | None = None,
    ) -> dict:
        label = _validate_label(label)
        path = _unit_path(label, plist_dir)
        _check_unit_config(path, config_file)
        status = _status_path(label, status_file)
        report = {
            "schema": "wechat.core.daemon-status.v1", "label": label, "unit_name": path.name,
            "unit_path": str(path), "unit_exists": _managed(path), "status_file": str(status),
            "last_sync": _read_status_snapshot(status), "loaded": None, "enabled": None,
            "active_state": "unknown", "pid": None, "last_exit_status": None,
        }
        if path != _unit_path(label, None):
            return report
        try:
            props = _properties(path)
        except RuntimeError as exc:
            return {**report, "manager_error": str(exc)}
        if props.get("LoadState") == "not-found":
            return {**report, "loaded": False, "enabled": False, "active_state": "not-found"}
        return {
            **report, "loaded": props.get("LoadState") == "loaded",
            "enabled": props.get("UnitFileState") in ("enabled", "enabled-runtime"),
            "active_state": props.get("ActiveState", "unknown"),
            "pid": int(props.get("MainPID") or 0) or None,
            "last_exit_status": int(props["ExecMainStatus"]) if props.get("ExecMainStatus") else None,
        }

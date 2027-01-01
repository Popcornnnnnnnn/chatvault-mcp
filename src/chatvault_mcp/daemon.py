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

"""Platform service managers for continuous sync (`chatvault-mcp daemon`)."""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from typing import Any, Dict, List, Optional, Protocol
from xml.parsers.expat import ExpatError

from chatvault_mcp.config import get_user_home
from chatvault_mcp.private_files import _reject_path_symlinks, invoking_user_owner, private_output

DEFAULT_DAEMON_LABEL = "io.github.popcornnnnnnnn.chatvault-mcp.sync"
DEFAULT_STATUS_REL = Path(".local") / "share" / "chatvault-mcp" / "scheduled-sync.status"
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_LAUNCHCTL_PID_RE = re.compile(r'"PID"\s*=\s*(\d+)\s*;')
_LAUNCHCTL_EXIT_RE = re.compile(r'"LastExitStatus"\s*=\s*(-?\d+)\s*;')
_STATUS_HEADER_RE = re.compile(r"^(\S+)\s+(ok|failed)\s+\(CLI exit\s+(-?\d+)\)\s*$")


def _validate_label(label: str) -> str:
    cleaned = label or ""
    if not cleaned or cleaned.startswith(".") or ".." in cleaned or not _SAFE_LABEL_RE.fullmatch(cleaned):
        raise ValueError("Invalid daemon label: must match ^[A-Za-z0-9._-]{1,128}$")
    return cleaned


def _resolve_plist_dir(plist_dir: Optional[Path] = None) -> Path:
    base = (
        Path(plist_dir).expanduser()
        if plist_dir is not None
        else (get_user_home() / "Library" / "LaunchAgents")
    )
    return _reject_path_symlinks(base, check_leaf=True)


def _resolve_status_file(status_file: Path | None, label: str, installed: Path | None = None) -> Path:
    if status_file is not None:
        return Path(status_file).expanduser().absolute()
    default = get_user_home() / DEFAULT_STATUS_REL
    if installed is not None:
        # Older custom jobs all wrote the default account's status file.
        if installed.is_absolute() and (label == DEFAULT_DAEMON_LABEL or installed != default):
            return installed
    if label == DEFAULT_DAEMON_LABEL:
        return default
    return default.with_name(f"scheduled-sync.{label}.status")


def _installed_status_path(
    path: Path, label: str, config_file: Path | None, *, installing: bool = False,
) -> Path | None:
    """Only manage an exact-label ChatVault sync job, including on case-folding filesystems."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
        raise ValueError("Expected a regular LaunchAgent plist with a single link")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            job = plistlib.loads(stream.read(65537))
    except (plistlib.InvalidFileException, ExpatError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("Cannot verify existing LaunchAgent plist") from exc
    args = job.get("ProgramArguments") if isinstance(job, dict) else None
    if (
        not isinstance(args, list) or not all(isinstance(a, str) for a in args)
        or job.get("Label") != label or "Program" in job
    ):
        raise ValueError("LaunchAgent label or command mismatch")
    executable = Path(args[0]).name
    if executable.lower().endswith(".exe"):
        executable = executable[:-4]
    if args and executable in {"chatvault-mcp", "popcornnn-chatvault-mcp", "wechat-mcp", "popcornnn-wechat-mcp"}:
        cmd = args[1:]
    elif (
        args[1:3] in (["-m", "chatvault_mcp.cli"], ["-m", "wechat_mcp.cli"])
        and Path(args[0]).name.lower().startswith("python")
    ):
        cmd = args[3:]
    else:
        raise ValueError("Unrecognized LaunchAgent command")
    if cmd[:2] != ["sync", "--watch"]:
        raise ValueError("Unrecognized LaunchAgent sync command")
    options = cmd[2:]
    if "--core-only" in options:
        options.remove("--core-only")
    values = dict(zip(options[::2], options[1::2]))
    required = {"--debounce-ms", "--fallback-interval", "--full-sync-interval", "--status-file"}
    optional = {"--config", "--superagent-rules"}
    if len(options) != 2 * len(values) or required - values.keys() or values.keys() - (required | optional):
        raise ValueError("Unrecognized LaunchAgent sync arguments")
    if installing or config_file is not None:
        previous = Path(values["--config"]) if "--config" in values else None
        selected = Path(config_file).expanduser().absolute() if config_file is not None else None
        if previous != selected:
            raise ValueError("LaunchAgent configuration differs. Choose another label or uninstall first.")
    return Path(values["--status-file"])


def _target_uid() -> int:
    owner = invoking_user_owner()
    if owner is not None:
        return owner[0]
    geteuid = getattr(os, "geteuid", None)
    return geteuid() if geteuid is not None else 0


def resolve_daemon_command() -> List[str]:
    """Resolve the safest CLI invocation for the active Python / Homebrew / venv install."""
    exe = Path(sys.executable)
    for name in ("chatvault-mcp", "popcornnn-chatvault-mcp"):
        sibling = exe.parent / name
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return [str(sibling)]
    which_cli = shutil.which("chatvault-mcp")
    if which_cli:
        cand = Path(which_cli)
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand)]
    return [str(exe), "-m", "chatvault_mcp.cli"]


def _watch_args(
    *, core_only: bool, debounce_ms: int, fallback_interval: float, full_sync_interval: float,
    status_file: Optional[Path], config_file: Optional[Path], superagent_rules: Optional[Path] = None,
    command: Optional[List[str]] = None, label: str = DEFAULT_DAEMON_LABEL,
) -> List[str]:
    if debounce_ms < 50:
        raise ValueError("debounce_ms must be >= 50")
    if fallback_interval < 1.0:
        raise ValueError("fallback_interval must be >= 1.0")
    if full_sync_interval < 10.0:
        raise ValueError("full_sync_interval must be >= 10.0")

    resolved_status = _resolve_status_file(status_file, label)
    base_cmd = list(command) if command else resolve_daemon_command()
    if not base_cmd:
        raise ValueError("Resolved daemon command must not be empty")

    program_args = [
        *base_cmd,
        "sync",
        "--watch",
        "--debounce-ms",
        str(int(debounce_ms)),
        "--fallback-interval",
        f"{float(fallback_interval):.1f}",
        "--full-sync-interval",
        f"{float(full_sync_interval):.1f}",
        "--status-file",
        str(resolved_status),
    ]
    if core_only:
        program_args.append("--core-only")
    if config_file is not None:
        program_args.extend(["--config", str(Path(config_file).expanduser().absolute())])
    if superagent_rules is not None:
        program_args.extend(["--superagent-rules", str(Path(superagent_rules).expanduser().absolute())])
    return program_args


def build_launchagent_plist(
    *,
    label: str = DEFAULT_DAEMON_LABEL,
    core_only: bool = False,
    debounce_ms: int = 300,
    fallback_interval: float = 15.0,
    full_sync_interval: float = 300.0,
    status_file: Optional[Path] = None,
    config_file: Optional[Path] = None,
    superagent_rules: Optional[Path] = None,
    command: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Construct a LaunchAgent property list dictionary for `chatvault-mcp sync --watch`."""
    valid_label = _validate_label(label)
    program_args = _watch_args(
        core_only=core_only, debounce_ms=debounce_ms, fallback_interval=fallback_interval,
        full_sync_interval=full_sync_interval, status_file=status_file, config_file=config_file,
        superagent_rules=superagent_rules, command=command, label=valid_label,
    )
    return {
        "Label": valid_label,
        "ProgramArguments": program_args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
        "EnvironmentVariables": {
            "LANG": os.environ.get("LANG") or "en_US.UTF-8",
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "PYTHONUNBUFFERED": "1",
        },
    }


def render_launchagent_plist(**kwargs: Any) -> bytes:
    """Serialize LaunchAgent dictionary to canonical macOS XML plist bytes."""
    return plistlib.dumps(build_launchagent_plist(**kwargs), fmt=plistlib.FMT_XML, sort_keys=True)


def _run_launchctl(args: List[str]) -> subprocess.CompletedProcess[str]:
    owner = invoking_user_owner()
    if owner is not None and owner[0] != 0:
        uid, gid = owner
        env = {
            "HOME": str(get_user_home()),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        }
        cmd = [
            "/bin/launchctl",
            "asuser",
            str(uid),
            "/usr/bin/sudo",
            "-n",
            "-u",
            f"#{uid}",
            "-g",
            f"#{gid}",
            "-H",
            "/bin/launchctl",
            *args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=env, check=False)
    return subprocess.run(
        ["/bin/launchctl", *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _read_status_snapshot(status_path: Path) -> Optional[Dict[str, Any]]:
    if status_path.is_symlink():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(status_path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            lines = [ln.rstrip() for ln in fh.read(16384).splitlines() if ln.strip()]
    except (OSError, UnicodeDecodeError):
        return None
    if not lines:
        return None

    m = _STATUS_HEADER_RE.match(lines[0].strip())
    if not m:
        return None

    snapshot: Dict[str, Any] = {
        "timestamp": m.group(1),
        "state": m.group(2),
        "cli_exit": int(m.group(3)),
    }
    for ln in lines[1:]:
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        key = k.strip().lower().replace("-", "_")
        val = v.strip()
        if key in ("total", "synced", "up_to_date", "skipped", "failed", "source_busy", "using_previous_snapshot"):
            try:
                snapshot[key] = int(val)
            except ValueError:
                pass
    return snapshot


class ServiceManager(Protocol):
    """Protocol for background sync daemon installation, removal, and status inspection."""

    platform_name: str
    supported: bool

    def install(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        core_only: bool = False,
        debounce_ms: int = 300,
        fallback_interval: float = 15.0,
        full_sync_interval: float = 300.0,
        status_file: Optional[Path] = None,
        config_file: Optional[Path] = None,
        superagent_rules: Optional[Path] = None,
        print_only: bool = False,
        load: bool = True,
    ) -> Dict[str, Any]: ...

    def uninstall(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        unload: bool = True,
        keep_plist: bool = False,
        config_file: Optional[Path] = None,
    ) -> Dict[str, Any]: ...

    def status(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        status_file: Optional[Path] = None,
        config_file: Optional[Path] = None,
    ) -> Dict[str, Any]: ...


class _BaseLaunchAgentManager:
    """Shared plist writing and status file reading logic across ServiceManager implementations."""

    platform_name: str = "unknown"
    supported: bool = False

    def _prepare_install_plist(
        self,
        *,
        label: str,
        plist_dir: Optional[Path],
        core_only: bool,
        debounce_ms: int,
        fallback_interval: float,
        full_sync_interval: float,
        status_file: Optional[Path],
        config_file: Optional[Path],
        superagent_rules: Optional[Path],
        print_only: bool,
    ) -> tuple[str, Path, Optional[Path], Optional[Dict[str, Any]]]:
        valid_label = _validate_label(label)
        resolved_status = _resolve_status_file(status_file, label)
        plist_bytes = render_launchagent_plist(
            label=valid_label,
            core_only=core_only,
            debounce_ms=debounce_ms,
            fallback_interval=fallback_interval,
            full_sync_interval=full_sync_interval,
            status_file=resolved_status,
            config_file=config_file,
            superagent_rules=superagent_rules,
        )
        if print_only:
            return (
                valid_label,
                resolved_status,
                None,
                {
                    "schema": "wechat.core.daemon-install.v1",
                    "label": valid_label,
                    "plist_path": None,
                    "status_file": str(resolved_status),
                    "written": False,
                    "loaded": False,
                    "plist_xml": plist_bytes.decode("utf-8"),
                },
            )
        target_dir = _resolve_plist_dir(plist_dir)
        plist_path = target_dir / f"{valid_label}.plist"
        installed = _installed_status_path(plist_path, valid_label, config_file, installing=True)
        with private_output(plist_path, "wb", owner=invoking_user_owner(), replace=installed is not None) as fh:
            fh.write(plist_bytes)
        return valid_label, resolved_status, plist_path, None


class LaunchdServiceManager(_BaseLaunchAgentManager):
    """macOS launchd LaunchAgent service manager."""

    platform_name = "darwin"
    supported = True

    def install(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        core_only: bool = False,
        debounce_ms: int = 300,
        fallback_interval: float = 15.0,
        full_sync_interval: float = 300.0,
        status_file: Optional[Path] = None,
        config_file: Optional[Path] = None,
        superagent_rules: Optional[Path] = None,
        print_only: bool = False,
        load: bool = True,
    ) -> Dict[str, Any]:
        valid_label, resolved_status, plist_path, print_payload = self._prepare_install_plist(
            label=label,
            plist_dir=plist_dir,
            core_only=core_only,
            debounce_ms=debounce_ms,
            fallback_interval=fallback_interval,
            full_sync_interval=full_sync_interval,
            status_file=status_file,
            config_file=config_file,
            superagent_rules=superagent_rules,
            print_only=print_only,
        )
        if print_payload is not None:
            return print_payload
        assert plist_path is not None

        loaded = False
        if load:
            uid = _target_uid()
            domain = f"gui/{uid}"
            _run_launchctl(["bootout", domain, str(plist_path)])
            _run_launchctl(["enable", f"{domain}/{valid_label}"])
            boot_res = _run_launchctl(["bootstrap", domain, str(plist_path)])
            if boot_res.returncode != 0:
                err_detail = (boot_res.stderr or boot_res.stdout or "").strip()
                raise RuntimeError(f"launchctl bootstrap failed ({boot_res.returncode}): {err_detail}")
            _run_launchctl(["kickstart", "-k", f"{domain}/{valid_label}"])
            loaded = True

        return {
            "schema": "wechat.core.daemon-install.v1",
            "label": valid_label,
            "plist_path": str(plist_path),
            "status_file": str(resolved_status),
            "written": True,
            "loaded": loaded,
        }

    def uninstall(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        unload: bool = True,
        keep_plist: bool = False,
        config_file: Optional[Path] = None,
    ) -> Dict[str, Any]:
        valid_label = _validate_label(label)
        target_dir = _resolve_plist_dir(plist_dir)
        plist_path = target_dir / f"{valid_label}.plist"
        installed = _installed_status_path(plist_path, valid_label, config_file)

        unloaded = False
        if unload and installed is not None:
            domain = f"gui/{_target_uid()}"
            boot_res = _run_launchctl(["bootout", f"{domain}/{valid_label}"])
            if boot_res.returncode != 0 and plist_path.is_file():
                boot_res = _run_launchctl(["bootout", domain, str(plist_path)])
            unloaded = boot_res.returncode == 0

        removed = False
        if not keep_plist and installed is not None:
            plist_path.unlink()
            removed = True

        return {
            "schema": "wechat.core.daemon-uninstall.v1",
            "label": valid_label,
            "plist_path": str(plist_path),
            "unloaded": unloaded,
            "removed": removed,
        }

    def status(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        status_file: Optional[Path] = None,
        config_file: Optional[Path] = None,
    ) -> Dict[str, Any]:
        valid_label = _validate_label(label)
        target_dir = _resolve_plist_dir(plist_dir)
        plist_path = target_dir / f"{valid_label}.plist"
        installed = _installed_status_path(plist_path, valid_label, config_file)
        resolved_status = _resolve_status_file(status_file, valid_label, installed)
        plist_exists = plist_path.is_file()

        loaded = False
        pid: Optional[int] = None
        last_exit_status: Optional[int] = None
        res = _run_launchctl(["list", valid_label])
        if res.returncode == 0:
            loaded = True
            pid_match = _LAUNCHCTL_PID_RE.search(res.stdout or "")
            exit_match = _LAUNCHCTL_EXIT_RE.search(res.stdout or "")
            if pid_match:
                pid = int(pid_match.group(1))
            if exit_match:
                last_exit_status = int(exit_match.group(1))

        return {
            "schema": "wechat.core.daemon-status.v1",
            "label": valid_label,
            "plist_path": str(plist_path),
            "plist_exists": plist_exists,
            "loaded": loaded,
            "pid": pid,
            "last_exit_status": last_exit_status,
            "status_file": str(resolved_status),
            "last_sync": _read_status_snapshot(resolved_status),
        }


class UnsupportedServiceManager(_BaseLaunchAgentManager):
    """Explicit non-darwin ServiceManager preserving schema parity and rejecting launchctl load."""

    supported = False

    def __init__(self, platform_name: str = "") -> None:
        self.platform_name = platform_name or sys.platform

    def install(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        core_only: bool = False,
        debounce_ms: int = 300,
        fallback_interval: float = 15.0,
        full_sync_interval: float = 300.0,
        status_file: Optional[Path] = None,
        config_file: Optional[Path] = None,
        superagent_rules: Optional[Path] = None,
        print_only: bool = False,
        load: bool = True,
    ) -> Dict[str, Any]:
        if load and not print_only:
            raise RuntimeError("LaunchAgents require macOS. On Windows use chatvault-mcp daemon task install --config FILE.")
        valid_label, resolved_status, plist_path, print_payload = self._prepare_install_plist(
            label=label,
            plist_dir=plist_dir,
            core_only=core_only,
            debounce_ms=debounce_ms,
            fallback_interval=fallback_interval,
            full_sync_interval=full_sync_interval,
            status_file=status_file,
            config_file=config_file,
            superagent_rules=superagent_rules,
            print_only=print_only,
        )
        if print_payload is not None:
            return print_payload
        assert plist_path is not None

        return {
            "schema": "wechat.core.daemon-install.v1",
            "label": valid_label,
            "plist_path": str(plist_path),
            "status_file": str(resolved_status),
            "written": True,
            "loaded": False,
        }

    def uninstall(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        unload: bool = True,
        keep_plist: bool = False,
        config_file: Optional[Path] = None,
    ) -> Dict[str, Any]:
        valid_label = _validate_label(label)
        target_dir = _resolve_plist_dir(plist_dir)
        plist_path = target_dir / f"{valid_label}.plist"
        installed = _installed_status_path(plist_path, valid_label, config_file)

        removed = False
        if not keep_plist and installed is not None:
            plist_path.unlink()
            removed = True

        return {
            "schema": "wechat.core.daemon-uninstall.v1",
            "label": valid_label,
            "plist_path": str(plist_path),
            "unloaded": False,
            "removed": removed,
        }

    def status(
        self,
        *,
        label: str = DEFAULT_DAEMON_LABEL,
        plist_dir: Optional[Path] = None,
        status_file: Optional[Path] = None,
        config_file: Optional[Path] = None,
    ) -> Dict[str, Any]:
        valid_label = _validate_label(label)
        target_dir = _resolve_plist_dir(plist_dir)
        plist_path = target_dir / f"{valid_label}.plist"
        installed = _installed_status_path(plist_path, valid_label, config_file)
        resolved_status = _resolve_status_file(status_file, valid_label, installed)
        return {
            "schema": "wechat.core.daemon-status.v1",
            "label": valid_label,
            "plist_path": str(plist_path),
            "plist_exists": plist_path.is_file(),
            "loaded": False,
            "pid": None,
            "last_exit_status": None,
            "status_file": str(resolved_status),
            "last_sync": _read_status_snapshot(resolved_status),
        }


def get_service_manager(*, platform: Optional[str] = None) -> ServiceManager:
    """Return the active platform ``ServiceManager`` implementation."""
    plat = platform or sys.platform
    if plat == "darwin":
        return LaunchdServiceManager()
    if plat.startswith("linux"):
        from chatvault_mcp.systemd_user import SystemdUserServiceManager

        return SystemdUserServiceManager()
    return UnsupportedServiceManager(plat)


def install_launchagent(
    *,
    label: str = DEFAULT_DAEMON_LABEL,
    plist_dir: Optional[Path] = None,
    core_only: bool = False,
    debounce_ms: int = 300,
    fallback_interval: float = 15.0,
    full_sync_interval: float = 300.0,
    status_file: Optional[Path] = None,
    config_file: Optional[Path] = None,
    superagent_rules: Optional[Path] = None,
    print_only: bool = False,
    load: bool = True,
) -> Dict[str, Any]:
    """Generate, atomically write (0600), and optionally load the sync LaunchAgent."""
    return get_service_manager().install(
        label=label,
        plist_dir=plist_dir,
        core_only=core_only,
        debounce_ms=debounce_ms,
        fallback_interval=fallback_interval,
        full_sync_interval=full_sync_interval,
        status_file=status_file,
        config_file=config_file,
        superagent_rules=superagent_rules,
        print_only=print_only,
        load=load,
    )


def uninstall_launchagent(
    *,
    label: str = DEFAULT_DAEMON_LABEL,
    plist_dir: Optional[Path] = None,
    unload: bool = True,
    keep_plist: bool = False,
    config_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Unload and remove the sync LaunchAgent plist without disturbing local databases."""
    return get_service_manager().uninstall(
        label=label,
        plist_dir=plist_dir,
        unload=unload,
        keep_plist=keep_plist,
        config_file=config_file,
    )


def get_launchagent_status(
    *,
    label: str = DEFAULT_DAEMON_LABEL,
    plist_dir: Optional[Path] = None,
    status_file: Optional[Path] = None,
    config_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Inspect LaunchAgent plist presence, live launchd job PID, and last aggregate sync counts."""
    return get_service_manager().status(
        label=label,
        plist_dir=plist_dir,
        status_file=status_file,
        config_file=config_file,
    )

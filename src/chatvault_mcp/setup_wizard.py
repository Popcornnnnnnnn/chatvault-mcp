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

"""Client config snippet generator and safe merger (`chatvault-mcp setup`)."""
from __future__ import annotations

from itertools import count
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import shutil
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from chatvault_mcp.bridge_client import _validate_http_url, validate_outbound_url
from chatvault_mcp.config import (
    WeChatConfigError,
    get_user_home,
    load_config,
    load_send_config_fallback,
    resolve_imported_archive_path,
)
from chatvault_mcp.mcp.metadata import parse_toolsets, resolve_allowed_tools
from chatvault_mcp.private_files import _reject_path_symlinks, cross_process_file_lock, open_private_input, private_output
from chatvault_mcp.privacy import redact_sensitive

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
OUTBOUND_MODES = ("ilink", "stage", "send")
APPROVAL_MODES = ("non_allowlist", "all", "off")

SUPPORTED_CLIENTS = (
    "claude-desktop",
    "cursor",
    "claude-code",
    "codex",
    "antigravity",
    "windsurf",
    "openclaw",
)
_WRITABLE_JSON_CLIENTS = frozenset({"claude-desktop", "cursor", "antigravity", "windsurf", "openclaw"})
SUPPORTED_TRANSPORTS = ("stdio", "streamable-http")
DEFAULT_STREAMABLE_HTTP_URL = "http://127.0.0.1:8302/mcp"


def resolve_cli_command(*, platform: Optional[str] = None) -> str:
    """Resolve the installed `chatvault-mcp` executable for client configs."""
    plat = platform or sys.platform
    if plat == "darwin":
        brew_bin = Path("/opt/homebrew/bin/chatvault-mcp")
        if brew_bin.is_file() and os.access(brew_bin, os.X_OK):
            return str(brew_bin)
    found = shutil.which("chatvault-mcp")
    if found:
        return found
    return "chatvault-mcp"


def default_client_config_path(
    client: str,
    home: Optional[Path] = None,
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Path]:
    """Return the canonical host config file path for *client*, or None for CLI-only clients."""
    if client not in SUPPORTED_CLIENTS:
        raise ValueError(f"Unsupported MCP client: {client}")
    user_home = Path(home) if home is not None else get_user_home()
    plat = platform or sys.platform
    if client == "claude-desktop":
        if plat == "darwin":
            return user_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        if plat == "win32":
            appdata = (
                env.get("APPDATA")
                if env is not None
                else (os.environ.get("APPDATA") if home is None else None)
            )
            if appdata and str(appdata).strip():
                return Path(str(appdata).strip()) / "Claude" / "claude_desktop_config.json"
            return user_home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
        xdg_config = (
            env.get("XDG_CONFIG_HOME")
            if env is not None
            else (os.environ.get("XDG_CONFIG_HOME") if home is None else None)
        )
        if xdg_config and str(xdg_config).strip():
            return Path(str(xdg_config).strip()) / "Claude" / "claude_desktop_config.json"
        return user_home / ".config" / "Claude" / "claude_desktop_config.json"
    if client == "cursor":
        return user_home / ".cursor" / "mcp.json"
    if client == "antigravity":
        return user_home / ".gemini" / "config" / "mcp_config.json"
    if client == "codex":
        return user_home / ".codex" / "config.toml"
    if client == "windsurf":
        return user_home / ".codeium" / "windsurf" / "mcp_config.json"
    if client == "openclaw":
        return user_home / ".openclaw" / "openclaw.json"
    return None


def detect_installed_clients(
    home: Optional[Path] = None,
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Inspect host client locations read-only and report presence."""
    out: List[Dict[str, Any]] = []
    for client in SUPPORTED_CLIENTS:
        cfg_path = default_client_config_path(client, home=home, platform=platform, env=env)
        if client == "claude-code":
            installed = shutil.which("claude") is not None
        else:
            assert cfg_path is not None
            installed = cfg_path.is_file() or cfg_path.parent.is_dir()
        out.append(
            {
                "client": client,
                "installed": installed,
                "config_path": str(cfg_path) if cfg_path is not None else None,
                "writable": client in _WRITABLE_JSON_CLIENTS,
            }
        )
    return out


def _toml_value(value: str | List[str]) -> str:
    # TOML rejects JSON surrogate pairs for non-BMP text and unescaped DEL.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def build_client_snippet(
    client: str,
    *,
    command: Optional[str] = None,
    config_file: Optional[str] = None,
    demo: bool = False,
    core_only: Optional[bool] = None,
    toolsets: Optional[str | Sequence[str]] = None,
    read_only: Optional[bool] = None,
    demo_dir: Optional[str] = None,
    transport: str = "stdio",
    http_url: Optional[str] = None,
    home: Optional[Path] = None,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Generate a ready-to-use MCP configuration snippet for *client*."""
    if client not in SUPPORTED_CLIENTS:
        raise ValueError(f"Unsupported MCP client: {client}")

    norm_transport = str(transport or "stdio").strip().lower()
    if norm_transport not in SUPPORTED_TRANSPORTS:
        raise ValueError(
            f"Unsupported MCP transport: {transport!r} (expected one of {SUPPORTED_TRANSPORTS})"
        )

    server_name = "wechat-demo" if demo else "wechat"
    cfg_path = default_client_config_path(client, home=home, platform=platform, env=env)
    normalized_toolsets = parse_toolsets(toolsets) if toolsets is not None else None

    if norm_transport == "streamable-http":
        if client == "claude-desktop":
            raise ValueError(
                "Claude Desktop `claude_desktop_config.json` only supports `stdio` transport; "
                "use `--transport stdio` or configure remote HTTP servers in Claude Desktop's Connectors UI."
            )
        if core_only is not None or read_only is not None or normalized_toolsets is not None or demo_dir:
            raise ValueError(
                "A streamable-http client connects to an existing server. Configure read-only mode, "
                "toolsets, core-only mode and the demo directory on the server, or use --transport stdio."
            )
        resolved_url = _validate_http_url(
            http_url or DEFAULT_STREAMABLE_HTTP_URL,
            label="http_url",
            loopback_only=True,
        )
        if client in ("windsurf", "antigravity"):
            entry: Dict[str, Any] = {"serverUrl": resolved_url}
            snippet = json.dumps({"mcpServers": {server_name: entry}}, indent=2)
            fmt = "json"
        elif client == "openclaw":
            entry = {"transport": "streamable-http", "url": resolved_url}
            snippet = json.dumps({"mcp": {"servers": {server_name: entry}}}, indent=2)
            fmt = "json"
        elif client == "cursor":
            entry = {"url": resolved_url}
            snippet = json.dumps({"mcpServers": {server_name: entry}}, indent=2)
            fmt = "json"
        elif client == "codex":
            entry = {"url": resolved_url}
            snippet = f"[mcp_servers.{server_name}]\nurl = {_toml_value(resolved_url)}\n"
            fmt = "toml"
        else:
            entry = {"transport": "streamable-http", "url": resolved_url}
            snippet = (
                f"claude mcp add --transport http {shlex.quote(server_name)} "
                f"{shlex.quote(resolved_url)}"
            )
            fmt = "cli"
    else:
        exe = command or resolve_cli_command(platform=platform)
        args: List[str] = ["mcp", "--transport", "stdio"]
        if core_only:
            args.append("--core-only")
        if normalized_toolsets is not None:
            args.extend(["--toolsets", ",".join(normalized_toolsets)])
        if read_only:
            args.append("--read-only")
        if demo:
            args.append("--demo")
            if demo_dir:
                args.extend(["--demo-dir", str(Path(demo_dir).expanduser().absolute())])
        elif config_file:
            # A GUI client usually starts the server from a different working directory.
            args.extend(["--config", str(Path(config_file).expanduser().absolute())])

        entry = {"command": exe, "args": args}

        if client == "openclaw":
            snippet = json.dumps({"mcp": {"servers": {server_name: entry}}}, indent=2)
            fmt = "json"
        elif client in _WRITABLE_JSON_CLIENTS:
            snippet = json.dumps({"mcpServers": {server_name: entry}}, indent=2)
            fmt = "json"
        elif client == "codex":
            snippet = f"[mcp_servers.{server_name}]\ncommand = {_toml_value(exe)}\nargs = {_toml_value(args)}\n"
            fmt = "toml"
        else:
            cmd_parts = [exe, *args]
            joined = " ".join(shlex.quote(part) for part in cmd_parts)
            snippet = f"claude mcp add {shlex.quote(server_name)} -- {joined}"
            fmt = "cli"

    return {
        "client": client,
        "server_name": server_name,
        "transport": norm_transport,
        "format": fmt,
        "config_path": str(cfg_path) if cfg_path is not None else None,
        "writable": client in _WRITABLE_JSON_CLIENTS,
        "entry": entry,
        "snippet": snippet,
    }


_CLI_NAME = re.compile(r"(?:popcornnn-)?(?:chatvault|wechat)-mcp", re.IGNORECASE)
_PACKAGE = re.compile(
    r"popcornnn-(?:chatvault|wechat)-mcp(?:\[[\w,.-]+\])?(?:(?:@|==|~=|>=|<=|>|<)\d[\w.+-]*)?",
    re.IGNORECASE,
)


def _chatvault_args(entry: Dict[str, Any]) -> Optional[List[str]]:
    """Strip only a recognized launcher prefix, never search arbitrary arguments for a basename."""
    command = entry.get("command")
    args = entry.get("args", [])
    if not isinstance(command, str) or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return None
    path = PureWindowsPath(command)
    if "://" in command or (command != path.name and not (path.root or command.startswith(("./", ".\\")))):
        return None
    exe = path.name.lower().removesuffix(".exe")
    if _CLI_NAME.fullmatch(exe):
        return args
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", exe):
        if len(args) >= 2 and args[0] == "-m" and re.fullmatch(r"(?:chatvault|wechat)_mcp(?:\.cli)?", args[1]):
            return args[2:]
        return None

    if exe == "uvx":
        source = "--from"
    elif exe == "uv" and args[:2] == ["tool", "run"]:
        source, args = "--from", args[2:]
    elif exe in ("uv", "pipx") and args[:1] == ["run"]:
        source, args = ("--with" if exe == "uv" else "--spec"), args[1:]
    else:
        return None

    if args and (args[0] == source or args[0].startswith(source + "=")):
        if args[0] == source:
            if len(args) < 2:
                return None
            package, args = args[1], args[2:]
        else:
            package, args = args[0].partition("=")[2], args[1:]
        if not _PACKAGE.fullmatch(package):
            return None
        if source == "--from" and (not args or args[0] == "mcp"):
            return args
    if args and (_CLI_NAME.fullmatch(args[0]) or _PACKAGE.fullmatch(args[0])):
        return args[1:]
    return None


def _is_chatvault_server(entry: Dict[str, Any]) -> bool:
    return _chatvault_args(entry) is not None


def _mcp_options(args: List[str]) -> Dict[str, List[str]]:
    """Keep raw option tokens in order. Don't invoke Click, read env vars or probe user paths."""
    from chatvault_mcp.cli import mcp

    options = {flag: opt for opt in mcp.params for flag in (*opt.opts, *opt.secondary_opts)}
    if args[:1] != ["mcp"]:
        raise ValueError("Expected the mcp subcommand")
    result: Dict[str, List[str]] = {}
    index = 1
    while index < len(args):
        flag, equals, _ = args[index].partition("=")
        opt = options.get(flag)
        if opt is None or opt.opts[0] in result or (opt.is_flag and equals):
            raise ValueError("Unknown or ambiguous MCP option")
        end = index + 1 + (0 if opt.is_flag or equals else opt.nargs)
        if end > len(args):
            raise ValueError("Missing MCP option value")
        result[opt.opts[0]] = args[index:end]
        index = end
    return result


_PROFILE_OPTIONS = (
    "--connection-profile", "--companion", "--message-tools", "--media-tools", "--desktop-tools",
    "--social-tools", "--social-sandbox", "--action-sandbox",
)
# Existing options that `chatvault-mcp mcp` rejects or ignores next to a newly requested one.
_REPLACED_BY = {
    "--toolsets": _PROFILE_OPTIONS,
    "--config": (*_PROFILE_OPTIONS, "--demo", "--demo-dir"),
    "--demo": (*_PROFILE_OPTIONS, "--config", "--db-dir"),
    "--demo-dir": (*_PROFILE_OPTIONS, "--config", "--db-dir"),
    "--transport": ("--http-token-file", "--insecure-no-auth"),  # Only stdio entries carry args.
}


def _merge_mcp_args(
    args: List[str], updates: Optional[Dict[str, List[str]]], entry: Dict[str, Any],
) -> List[str]:
    """Apply only requested changes and identify scope losses requiring approval."""
    if not args:
        return []
    try:
        options = _mcp_options(args)
    except ValueError:
        # No safe way to distinguish unknown flags from their values. Never echo values.
        flags = [a.partition("=")[0] for a in args if re.fullmatch(r"--?[\w-]+(?:=.*)?", a)]
        return ["unrecognized or ambiguous arguments", *flags]
    if updates is None:  # HTTP entries cannot carry stdio options.
        return [flag for flag in options if flag != "--transport"]

    losses = []
    for flag, tokens in updates.items():
        if not tokens:
            if options.pop(flag, None):
                losses.append(flag)
            continue
        losses += [old for old in _REPLACED_BY.get(flag, ()) if options.pop(old, None)]
        if flag == "--toolsets" and flag in options:
            old = options[flag]
            previous = old[-1] if len(old) == 2 else old[0].partition("=")[2]
            try:
                if not resolve_allowed_tools(tokens[-1]) <= resolve_allowed_tools(previous):
                    losses.append(f"--toolsets ({','.join(parse_toolsets(previous))} -> {tokens[-1]})")
            except ValueError:
                losses.append("--toolsets (unknown previous scope)")
        options[flag] = tokens
    entry["args"] = ["mcp", *(token for group in options.values() for token in group)]
    return losses


class ClientConfigConflict(ValueError):
    """Carry the reviewed entry across confirmation without printing env or argument values."""

    def __init__(
        self, target: Path, name: str, previous: Any, entry: Dict[str, Any], fields: List[str], losses: List[str],
    ) -> None:
        self.reviewed = (target, name, previous, entry)
        old = previous.get("command") if isinstance(previous, dict) else None
        old_command = old if isinstance(old, str) and old.isprintable() else "(none)"
        self.losses = losses
        reason = f"would lose restrictions or options: {', '.join(losses)}" if losses else "belongs to another configuration"
        self.diff = (
            f"Server `{name}` in {target} {reason}.\n"
            f"  command: {old_command} -> {entry.get('command') or '(none)'}\n"
            f"  Fields to replace or remove: {', '.join(fields)}"
        )
        super().__init__(f"{self.diff}\nUse `--replace` to overwrite this entry or `--print` to merge manually.")


def write_client_config(
    client: str,
    *,
    config_path: Optional[Path] = None,
    command: Optional[str] = None,
    config_file: Optional[str] = None,
    replace: bool = False,
    approved: Optional[ClientConfigConflict] = None,
    demo: bool = False,
    core_only: Optional[bool] = None,
    toolsets: Optional[str | Sequence[str]] = None,
    read_only: Optional[bool] = None,
    demo_dir: Optional[str] = None,
    transport: Optional[str] = None,
    http_url: Optional[str] = None,
    home: Optional[Path] = None,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Safely merge the `wechat` / `wechat-demo` server entry into a JSON client config."""
    if client not in _WRITABLE_JSON_CLIENTS:
        raise ValueError(
            f"`--write` is only supported for JSON clients ({', '.join(sorted(_WRITABLE_JSON_CLIENTS))}); "
            f"use `--print` for {client}."
        )

    info = build_client_snippet(
        client,
        command=command,
        config_file=config_file,
        demo=demo,
        core_only=core_only,
        toolsets=toolsets,
        read_only=read_only,
        demo_dir=demo_dir,
        transport=transport or "stdio",
        http_url=http_url,
        home=home,
        platform=platform,
        env=env,
    )
    updates = None
    if info["transport"] == "stdio":
        updates = _mcp_options(info["entry"]["args"])
        if transport is None:
            updates.pop("--transport")
        for flag, value in (("--read-only", read_only), ("--core-only", core_only)):
            if value is False:
                updates[flag] = []
    target = (
        Path(config_path).expanduser().absolute()
        if config_path is not None
        else default_client_config_path(client, home=home, platform=platform, env=env)
    )
    assert target is not None
    target = _reject_path_symlinks(target, check_leaf=True)
    with cross_process_file_lock(target):
        return _merge_client_config(target, info, updates, replace=replace, approved=approved)


def _merge_client_config(
    target: Path, info: Dict[str, Any], updates: Optional[Dict[str, List[str]]], *,
    replace: bool, approved: Optional[ClientConfigConflict],
) -> Dict[str, Any]:
    client = info["client"]
    data: Dict[str, Any] = {}
    backup_path: Optional[Path] = None
    original: Optional[bytes] = None
    if target.exists():
        if not target.is_file():
            raise ValueError(f"Refusing to overwrite non-file path: {target}")
        original = target.read_bytes()
        try:
            loaded = json.loads(original.decode("utf-8"))
        except ValueError as exc:
            raise ValueError(
                f"Refusing to overwrite corrupt JSON config: {target}. "
                "JSONC comments are not supported. Use `--print` to merge manually."
            ) from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Refusing to overwrite non-object JSON config: {target}")
        data = loaded

    if client == "openclaw":
        mcp_block = data.get("mcp")
        if mcp_block is None:
            mcp_block = {}
            data["mcp"] = mcp_block
        elif not isinstance(mcp_block, dict):
            raise ValueError(
                f"Refusing to overwrite config where `mcp` is not a JSON object: {target}"
            )
        servers = mcp_block.get("servers")
        if servers is None:
            servers = {}
            mcp_block["servers"] = servers
        elif not isinstance(servers, dict):
            raise ValueError(
                f"Refusing to overwrite config where `mcp.servers` is not a JSON object: {target}"
            )
    else:
        servers = data.get("mcpServers")
        if servers is None:
            servers = {}
            data["mcpServers"] = servers
        elif not isinstance(servers, dict):
            raise ValueError(f"Refusing to overwrite config where `mcpServers` is not a JSON object: {target}")

    name = info["server_name"]
    previous = servers.get(name)
    old = previous if isinstance(previous, dict) else {}
    entry = info["entry"]
    args = _chatvault_args(old)
    losses = []
    if args is not None:
        # Keep client-specific settings, but not obsolete launcher fields on transport changes.
        losses = _merge_mcp_args(args, updates, entry)
        entry = {**old, **entry}
        if info["transport"] != "stdio":
            for key in ("command", "args", "transport"):
                if key not in info["entry"]:
                    entry.pop(key, None)
    changed = sorted(k for k in old.keys() | entry.keys() if k not in old or k not in entry or old[k] != entry[k])
    if changed:
        confirmed = approved is not None and approved.reviewed == (target, name, previous, entry)
        if name in servers and (args is None or losses) and not replace and not confirmed:
            raise ClientConfigConflict(target, name, previous, entry, changed, losses)
        if original is not None:
            # A previous setup (e.g. demo before live) may already own the first backup.
            for index in count():
                suffix = f".bak.{index}" if index else ".bak"
                backup_path = target.with_name(target.name + suffix)
                if os.path.lexists(backup_path):
                    continue
                try:
                    with private_output(backup_path, replace=False) as bak:
                        bak.write(original)
                except FileExistsError:
                    continue
                break

        servers[name] = entry
        with private_output(target, "w", replace=original is not None) as out:
            json.dump(data, out, indent=2, ensure_ascii=False)
            out.write("\n")

    return {
        "client": client,
        "server_name": info["server_name"],
        "transport": info["transport"],
        "config_path": str(target),
        "backup_path": str(backup_path) if backup_path else None,
        "changed_fields": changed,
        "removed_restrictions_or_options": losses,
        "entry": info["entry"],
    }


def parse_wechat_version(raw: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """Parse a CFBundleShortVersionString (e.g. '4.2.1.12') into `(major, minor, patch)`."""
    text = str(raw or "").strip()
    if not text:
        return None
    m = _VERSION_RE.search(text)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def classify_wechat_series(raw: Optional[str]) -> str:
    """Classify installed macOS WeChat version into '4.2+', '4.1', '4.0', or 'unknown'."""
    parsed = parse_wechat_version(raw)
    if parsed is None:
        return "unknown"
    major, minor, _ = parsed
    if major > 4 or (major == 4 and minor >= 2):
        return "4.2+"
    if major == 4 and minor == 1:
        return "4.1"
    if major == 4 and minor == 0:
        return "4.0"
    return "unknown"


def _coerce_non_neg_int(val: Any) -> int:
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _index_doctor_checks(doctor_report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    raw_checks = doctor_report.get("checks") if isinstance(doctor_report, dict) else None
    if not isinstance(raw_checks, list):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for chk in raw_checks:
        if isinstance(chk, dict) and chk.get("id"):
            out[str(chk["id"])] = chk
    return out


def recommend_onboarding_path(doctor_report: Dict[str, Any]) -> Dict[str, Any]:
    """Recommend version- and SIP-aware key extraction and outbound setup paths."""
    by_id = _index_doctor_checks(doctor_report)
    wechat_app = by_id.get("wechat_app", {})
    raw_w_details = wechat_app.get("details")
    wechat_details = raw_w_details if isinstance(raw_w_details, dict) else {}
    wechat_version = wechat_details.get("version")
    wechat_series = classify_wechat_series(wechat_version)

    fda_ok = by_id.get("full_disk_access", {}).get("status") == "ok"
    sip_ok = by_id.get("sip_and_lldb", {}).get("status") == "ok"
    keys_ok = by_id.get("keys_file", {}).get("status") == "ok"
    snaps_ok = by_id.get("decrypted_snapshots", {}).get("status") == "ok"
    archive_ok = by_id.get("imported_archive", {}).get("status") == "ok"
    ext_chk = by_id.get("external_byok_sources", {})
    raw_ext_details = ext_chk.get("details")
    ext_details = raw_ext_details if isinstance(raw_ext_details, dict) else {}
    has_byok = (
        ext_chk.get("status") == "ok"
        or _coerce_non_neg_int(ext_details.get("available_count")) > 0
    )

    ready_for_query = bool(snaps_ok or archive_ok)

    if keys_ok and snaps_ok:
        key_strategy = "already_ready"
        key_reason = "Verified encryption keys and decrypted snapshots are already present."
        key_commands = ["chatvault-mcp setup --verify"]
    elif keys_ok:
        key_strategy = "sync_existing_keys"
        key_reason = "Encryption keys already exist; run sync to create/refresh decrypted snapshots."
        key_commands = ["chatvault-mcp sync", "chatvault-mcp setup --verify"]
    elif archive_ok:
        key_strategy = "forward_zip"
        key_reason = "Your imported conversations are ready for read-only search."
        key_commands = ["chatvault-mcp setup --verify"]
    elif has_byok:
        key_strategy = "byok_import"
        key_reason = "External BYOK key sources were detected on disk; import them without LLDB or disabling SIP."
        key_commands = ["chatvault-mcp keys --discover-external", "chatvault-mcp sync"]
    elif sip_ok:
        key_strategy = "lldb_direct"
        key_reason = "SIP debugging is relaxed and LLDB is available for direct key extraction."
        key_commands = ["chatvault-mcp keys", "chatvault-mcp sync"]
    elif fda_ok:
        key_strategy = "shadow_bootstrap"
        key_reason = (
            "File access does not guarantee debugger access. If shadow bootstrap is blocked, "
            "keep macOS protections enabled and import exported conversations with import-zip."
        )
        key_commands = [
            "chatvault-mcp keys --shadow-bootstrap",
            "chatvault-mcp sync",
            "chatvault-mcp import-zip <export.zip>",
        ]
    else:
        key_strategy = "forward_zip"
        key_reason = "Import a forwarded chat ZIP to search the exported conversations without changing system settings."
        key_commands = ["chatvault-mcp import-zip <export.zip>"]

    if wechat_series in ("4.2+", "unknown"):
        outbound_strategy = "ilink_bot"
        if wechat_series == "4.2+":
            outbound_reason = (
                "macOS WeChat 4.2+ enables NSWindowSharingNone and tightens GUI automation "
                "(risking forced logout); use official iLink Bot (`BRIDGE_TRANSPORT=ilink`) instead of `wxsend`."
            )
        else:
            outbound_reason = (
                "Default to official iLink Bot (`BRIDGE_TRANSPORT=ilink`) for 1:1 outbound delivery; "
                "WeChat 4.2+ sets NSWindowSharingNone and risks forced logout under GUI automation."
            )
        outbound_commands = [
            "ILINK_TOKEN_FILE=~/.config/chatvault-mcp/ilink-token.json python3 src/ilink.py qr-login --open",
            "BRIDGE_TRANSPORT=ilink ILINK_TOKEN_FILE=~/.config/chatvault-mcp/ilink-token.json python3 src/bridge.py",
            "chatvault-mcp setup --outbound --outbound-mode ilink",
        ]
    else:
        outbound_strategy = "ilink_or_wxsend_stage"
        outbound_reason = (
            f"WeChat {wechat_series} supports GUI `wxsend` (recommended with draft `stage` mode) "
            "as well as official 1:1 `iLink` Bot."
        )
        outbound_commands = [
            "BRIDGE_TRANSPORT=ilink python3 src/bridge.py  # or BRIDGE_TRANSPORT=wxsend BRIDGE_SEND_MODE=stage",
            "chatvault-mcp setup --outbound --outbound-mode ilink",
        ]

    return {
        "wechat_version": wechat_version,
        "wechat_series": wechat_series,
        "key_strategy": key_strategy,
        "key_reason": key_reason,
        "key_commands": key_commands,
        "outbound_strategy": outbound_strategy,
        "outbound_reason": outbound_reason,
        "outbound_commands": outbound_commands,
        "ready_for_query": ready_for_query,
    }


def verify_setup_query(
    *,
    db_dir: Optional[str] = None,
    config_file: Optional[str] = None,
    demo: bool = False,
    demo_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Strictly read-only query smoke check across decrypted snapshots, archive, or demo DB."""
    from chatvault_mcp.db.reader import HistoryReader
    from chatvault_mcp.demo import default_demo_dir
    from chatvault_mcp.importers.forward_zip import ImportedArchiveReader

    if demo:
        root = Path(demo_dir).expanduser().resolve() if demo_dir else default_demo_dir()
        dec_dir = root / "decrypted"
        if not (dec_dir / "session" / "session.db").is_file() and not (dec_dir / "message").is_dir():
            return {
                "schema": "wechat.core.verify.v1",
                "ok": False,
                "source": "demo",
                "sessions_found": 0,
                "sample_count": 0,
                "error": "Demo workspace not initialized yet; run `chatvault-mcp demo` or `chatvault-mcp mcp --demo`.",
            }
        reader = HistoryReader(dec_dir)
        try:
            chats = reader.list_chats(limit=100)
            count = len(chats)
            return {
                "schema": "wechat.core.verify.v1",
                "ok": count > 0,
                "source": "demo",
                "sessions_found": count,
                "sample_count": min(count, 5),
                "error": None if count > 0 else "Demo workspace contains no readable sessions.",
            }
        except Exception as exc:
            return {
                "schema": "wechat.core.verify.v1",
                "ok": False,
                "source": "demo",
                "sessions_found": 0,
                "sample_count": 0,
                "error": redact_sensitive(str(exc) or type(exc).__name__),
            }
        finally:
            reader.shards.close()

    try:
        fallback_cfg = load_send_config_fallback(
            config_file=config_file,
            require_explicit=config_file is not None,
        )
    except WeChatConfigError as exc:
        return {
            "schema": "wechat.core.verify.v1",
            "ok": False,
            "source": "none",
            "sessions_found": 0,
            "sample_count": 0,
            "error": redact_sensitive(str(exc)),
        }

    if fallback_cfg.source_grant_id:
        from chatvault_mcp.onboarding import run_onboarding

        check = run_onboarding(config_file, revoke=False, verify=True, as_json=False)
        return {
            "schema": "wechat.core.verify.v1", "source": check["source"], "ok": check["ok"],
            "sessions_found": check["sessions_found"], "sample_count": min(check["sessions_found"], 5),
            "error": None if check["ok"] else check["hint"], "checks": check,
        }

    cfg = None
    load_error: Optional[str] = None
    try:
        cfg = load_config(config_file=config_file, db_dir=db_dir)
    except Exception as exc:
        cfg = fallback_cfg
        err_str = str(exc) or type(exc).__name__
        if "No WeChat accounts found" not in err_str:
            load_error = redact_sensitive(err_str)

    dec_dir = cfg.decrypted_dir
    has_decrypted = (dec_dir / "session" / "session.db").is_file() or (
        (dec_dir / "message").is_dir() and any((dec_dir / "message").glob("*.db"))
    )
    if has_decrypted:
        reader = HistoryReader(dec_dir)
        try:
            chats = reader.list_chats(limit=100)
            count = len(chats)
            if count > 0:
                return {
                    "schema": "wechat.core.verify.v1",
                    "ok": True,
                    "source": "decrypted",
                    "sessions_found": count,
                    "sample_count": min(count, 5),
                    "error": None,
                }
        except Exception as exc:
            return {
                "schema": "wechat.core.verify.v1",
                "ok": False,
                "source": "decrypted",
                "sessions_found": 0,
                "sample_count": 0,
                "error": redact_sensitive(str(exc) or type(exc).__name__),
            }
        finally:
            reader.shards.close()

    try:
        archive_path = resolve_imported_archive_path(cfg)
    except WeChatConfigError as exc:
        return {
            "schema": "wechat.core.verify.v1",
            "ok": False,
            "source": "imported_archive",
            "sessions_found": 0,
            "sample_count": 0,
            "error": redact_sensitive(str(exc)),
        }

    if archive_path is not None:
        arch = ImportedArchiveReader(archive_path)
        if arch.available():
            try:
                sessions = arch.list_sessions()
                count = len(sessions)
                return {
                    "schema": "wechat.core.verify.v1",
                    "ok": count > 0,
                    "source": "imported_archive",
                    "sessions_found": count,
                    "sample_count": min(count, 5),
                    "error": None if count > 0 else "Imported archive contains 0 sessions.",
                }
            except Exception as exc:
                return {
                    "schema": "wechat.core.verify.v1",
                    "ok": False,
                    "source": "imported_archive",
                    "sessions_found": 0,
                    "sample_count": 0,
                    "error": redact_sensitive(str(exc) or type(exc).__name__),
                }

    return {
        "schema": "wechat.core.verify.v1",
        "ok": False,
        "source": "none",
        "sessions_found": 0,
        "sample_count": 0,
        "error": load_error or "No decrypted snapshots or imported archive sessions found yet.",
    }


def write_outbound_config(
    *,
    api_url: str,
    mode: str = "ilink",
    approval_mode: str = "non_allowlist",
    allowed_targets: Optional[Sequence[str]] = None,
    config_path: Optional[Path] = None,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Safely configure outbound bridge settings in `config.json` with 0600 permissions."""
    clean_url = validate_outbound_url(api_url)
    norm_mode = str(mode or "ilink").strip().lower()
    if norm_mode not in OUTBOUND_MODES:
        raise ValueError(
            f"Unsupported outbound mode: {mode!r} (expected one of {OUTBOUND_MODES})"
        )
    norm_approval = str(approval_mode or "non_allowlist").strip().lower()
    if norm_approval not in APPROVAL_MODES:
        raise ValueError(
            f"Unsupported approval mode: {approval_mode!r} (expected one of {APPROVAL_MODES})"
        )

    if config_path is not None:
        raw_target = Path(config_path).expanduser()
    else:
        user_home = Path(home).expanduser() if home is not None else get_user_home()
        raw_target = user_home / ".config/chatvault-mcp/config.json"

    if raw_target.is_symlink():
        raise ValueError(f"Refusing to follow symlink config path: {raw_target}")
    try:
        target = _reject_path_symlinks(raw_target, check_leaf=True)
    except OSError as exc:
        raise ValueError(f"Refusing symlink or unsafe config path: {raw_target}") from exc
    if target.is_symlink():
        raise ValueError(f"Refusing to follow symlink config path: {target}")

    with cross_process_file_lock(target):
        return _merge_outbound_config(target, clean_url, norm_mode, norm_approval, allowed_targets)


def _merge_outbound_config(
    target: Path, clean_url: str, norm_mode: str, norm_approval: str, allowed_targets: Optional[Sequence[str]],
) -> Dict[str, Any]:
    data: Dict[str, Any] = {}
    original: Optional[bytes] = None
    backup_path: Optional[Path] = None
    if os.path.lexists(target):
        if target.is_symlink():
            raise ValueError(f"Refusing to follow symlink config path: {target}")
        if target.is_dir():
            raise ValueError(f"Refusing to overwrite non-file path: {target}")
        try:
            with open_private_input(target, mode="rb") as src:
                original = src.read()
            loaded = json.loads(original.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise ValueError(
                f"Refusing to overwrite unreadable or corrupt JSON config: {target}"
            ) from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Refusing to overwrite non-object JSON config: {target}")
        data = loaded

    if allowed_targets is not None:
        resolved_targets = [str(t).strip() for t in allowed_targets if str(t).strip()]
    else:
        existing_targets = data.get("send_allowed_targets")
        if isinstance(existing_targets, list):
            cleaned_existing = [str(t).strip() for t in existing_targets if str(t).strip()]
            resolved_targets = cleaned_existing or ["filehelper"]
        else:
            resolved_targets = ["filehelper"]

    updated = {
        **data,
        "send_api_url": clean_url,
        "send_outbound_mode": norm_mode,
        "send_require_allowlist": True,
        "send_approval_mode": norm_approval,
        "send_allowed_targets": resolved_targets,
    }
    try:
        if updated != data or data.get("send_require_allowlist") is not True:
            if original is not None:
                backup_path = target.with_name(target.name + ".bak")
                with private_output(backup_path) as bak:
                    bak.write(original)

            with private_output(target, "w", replace=original is not None) as out:
                json.dump(updated, out, indent=2, ensure_ascii=False)
                out.write("\n")
    except OSError as exc:
        raise ValueError(f"Failed writing private outbound config {target}: {exc}") from exc

    return {
        "config_path": str(target),
        "backup_path": str(backup_path) if backup_path else None,
        "mode": norm_mode,
        "send_api_url": clean_url,
        "send_outbound_mode": norm_mode,
        "send_require_allowlist": True,
        "send_approval_mode": norm_approval,
        "send_allowed_targets": resolved_targets,
    }


def storage_hints(doctor_report: Dict[str, Any]) -> List[str]:
    """Keep missing installation, sign-in and denied access distinct in setup."""
    checks = _index_doctor_checks(doctor_report)
    if checks.get("full_disk_access", {}).get("status") == "info":
        return []  # macOS-specific checks are not applicable on other platforms.
    hints = []
    for name in ("wechat_app", "full_disk_access"):
        check = checks.get(name, {})
        if check.get("status") in ("fail", "warn") and check.get("hint"):
            hints.append(f"{check.get('summary', '')} — {check['hint']}")
    return hints


def build_onboarding_steps(doctor_report: Dict[str, Any]) -> List[str]:
    """Build an ordered, plain-English onboarding checklist from a `run_doctor()` report."""
    by_id = _index_doctor_checks(doctor_report)
    rec = recommend_onboarding_path(doctor_report)
    if by_id.get("source_grant", {}).get("status") == "fail":
        return [by_id["source_grant"]["hint"]]
    if rec["key_strategy"] == "forward_zip" and by_id.get("imported_archive", {}).get("status") == "ok":
        return ["Search the imported conversations with wechat_core_imported_search or run chatvault-mcp setup --verify."]
    raw_steps = [] if rec["ready_for_query"] else storage_hints(doctor_report)

    keys = by_id.get("keys_file", {})
    if keys.get("status") in ("fail", "warn"):
        strategy = rec["key_strategy"]
        if strategy == "byok_import":
            raw_steps.append(
                "Import detected external BYOK keys without disabling SIP: `chatvault-mcp keys --discover-external` (or `chatvault-mcp keys --import <keys.json>`)."
            )
        elif strategy == "forward_zip":
            raw_steps.append("Import exported conversations with `chatvault-mcp import-zip <export.zip>` and search with `wechat_core_imported_search`.")
        elif strategy == "lldb_direct":
            raw_steps.append(
                "Extract database & V2 image keys while WeChat is open: `chatvault-mcp keys`."
            )
        else:
            raw_steps.append(
                "If `--shadow-bootstrap` is blocked, keep macOS protections enabled. Use `chatvault-mcp import-zip <export.zip>` and `wechat_core_imported_search` for the exported conversations only."
            )

    snaps = by_id.get("decrypted_snapshots", {})
    if snaps.get("status") in ("fail", "warn") and rec["key_strategy"] != "forward_zip":
        raw_steps.append("For full history only, run `chatvault-mcp sync` after keys have been verified. ZIP imports need no sync.")

    if raw_steps:
        numbered = [f"{idx}. {text}" for idx, text in enumerate(raw_steps, start=1)]
        numbered.append(
            "Shortcut (30s zero-risk trial): run `chatvault-mcp mcp --demo` or `chatvault-mcp setup --client claude-desktop --demo --write` to test every tool on synthetic data first."
        )
        return numbered
    return [
        "All prerequisites look ready. Connect your AI client with `chatvault-mcp setup --client <client> --write` (or `--print`)."
    ]

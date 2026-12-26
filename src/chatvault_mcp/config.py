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

"""Dynamic configuration and path discovery for chatvault-mcp."""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlsplit

from chatvault_mcp.env import get_env, get_env_raw, get_env_with_source, has_env
from chatvault_mcp.platform.paths import (
    AppDirs as AppDirs,
    get_app_dirs,
    get_user_home as get_user_home,
    get_wechat_search_roots,
)
from chatvault_mcp.privacy import _parse_entries
from chatvault_mcp.send_policy import (
    parse_approval_mode,
    parse_bool_flag,
    parse_non_negative_float,
    parse_non_negative_int,
    parse_quiet_hours,
    parse_targets,
)


class WeChatConfigError(Exception):
    """Raised when WeChat data paths or configuration cannot be resolved."""
    pass


ConfigurationError = WeChatConfigError


@dataclass
class AccountInfo:
    """Information about a detected WeChat account directory."""
    wxid: str
    account_dir: Path
    db_storage_dir: Path
    last_active_time: float
    is_active: bool = False


@dataclass
class Config:
    """Consolidated configuration for chatvault-mcp."""
    db_dir: Path
    wechat_base_dir: Path
    keys_file: Path
    decrypted_dir: Path
    decoded_image_dir: Path
    runtime_dir: Path
    wxid: str
    api_host: str = "127.0.0.1"
    api_port: int = 8300
    sync_interval_seconds: int = 20
    log_level: str = "INFO"
    sqlcipher_bin: Optional[Path] = None
    config_file: Optional[Path] = None
    # Watcher debounce settings
    debounce_interval_ms: int = 500
    max_watches: int = 50
    # Anti-recall watcher settings
    recall_interval_seconds: int = 3
    recall_archive_path: Optional[Path] = None
    imported_archive_path: Optional[Path] = None
    # Summary pipeline settings
    summary_base_url: str = "https://api.openai.com/v1"
    summary_api_key: Optional[str] = None
    summary_model: str = "gpt-4o-mini"
    summary_default_tone: str = "analytical"
    summary_default_template: str = "quick_brief"
    summary_timeout_seconds: int = 30
    # Media export & decoding settings (local-first, secrets never serialized)
    media_export_dir: Optional[Path] = None
    audio_export_dir: Optional[Path] = None
    image_aes_key: Optional[str] = None
    image_xor_key: Optional[int] = None
    # Multimodal indexing settings (local-first transcription & OCR)
    whisper_model_path: Optional[Path] = None
    transcribe_cmd: Optional[str] = None
    embed_url: Optional[str] = None
    embed_model: Optional[str] = None
    embed_provider: str = "auto"
    embed_timeout_seconds: float = 15.0
    # Optional external outbound send adapter settings
    send_api_url: Optional[str] = None
    send_api_token: Optional[str] = None
    send_allowed_targets: List[str] = field(default_factory=list)
    send_blocked_targets: List[str] = field(default_factory=list)
    send_timeout_seconds: float = 15.0
    send_require_allowlist: bool = True
    send_allow_groups: bool = False
    send_min_target_interval_seconds: float = 10.0
    send_min_global_interval_seconds: float = 3.0
    send_max_per_minute: int = 3
    send_max_per_hour: int = 25
    send_max_per_day: int = 120
    send_max_body_length: int = 500
    send_block_xml_payloads: bool = True
    send_dedupe_window_seconds: float = 300.0
    send_max_identical_targets_in_window: int = 2
    send_quiet_hours: Optional[str] = None
    send_quiet_hours_exempt_self: bool = True
    send_circuit_breaker_threshold: int = 2
    send_approval_mode: str = "off"
    send_reply_jitter_min_seconds: float = 2.0
    send_reply_jitter_max_seconds: float = 6.0
    send_toxic_flow_guard_enabled: bool = True
    send_toxic_flow_ttl_seconds: float = 900.0
    send_toxic_flow_min_overlap_chars: int = 24
    # Privacy hide-list & optional live SQLCipher settings
    excluded_contacts: List[str] = field(default_factory=list)
    excluded_groups: List[str] = field(default_factory=list)
    excluded_tags: List[str] = field(default_factory=list)
    live_sqlcipher_enabled: bool = False
    webhook_url: Optional[str] = None
    webhook_token: Optional[str] = None
    webhook_secret: Optional[str] = None
    webhook_timeout_seconds: float = 10.0
    webhook_include_self: bool = True
    webhook_include_raw_content: bool = False
    webhook_max_attempts: int = 5
    webhook_retry_backoff_seconds: float = 2.0
    webhook_retry_backoff_max_seconds: float = 60.0
    webhook_dead_letter_path: Optional[Path] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "db_dir": str(self.db_dir),
            "wechat_base_dir": str(self.wechat_base_dir),
            "keys_file": str(self.keys_file),
            "decrypted_dir": str(self.decrypted_dir),
            "decoded_image_dir": str(self.decoded_image_dir),
            "media_export_dir": str(self.media_export_dir) if self.media_export_dir else None,
            "audio_export_dir": str(self.audio_export_dir) if self.audio_export_dir else None,
            "runtime_dir": str(self.runtime_dir),
            "wxid": self.wxid,
            "api_host": self.api_host,
            "api_port": self.api_port,
            "sync_interval_seconds": self.sync_interval_seconds,
            "log_level": self.log_level,
            "sqlcipher_bin": str(self.sqlcipher_bin) if self.sqlcipher_bin else None,
            "config_file": str(self.config_file) if self.config_file else None,
            "debounce_interval_ms": self.debounce_interval_ms,
            "max_watches": self.max_watches,
            "recall_interval_seconds": self.recall_interval_seconds,
            "recall_archive_path": str(self.recall_archive_path) if self.recall_archive_path else None,
            "imported_archive_path": str(self.imported_archive_path) if self.imported_archive_path else None,
            "summary_base_url": self.summary_base_url,
            "summary_api_key_configured": bool(self.summary_api_key),
            "summary_model": self.summary_model,
            "summary_default_tone": self.summary_default_tone,
            "summary_default_template": self.summary_default_template,
            "summary_timeout_seconds": self.summary_timeout_seconds,
            "image_xor_key": self.image_xor_key,
            "image_aes_key_configured": bool(self.image_aes_key),
            "whisper_model_path": str(self.whisper_model_path) if self.whisper_model_path else None,
            "transcribe_cmd": self.transcribe_cmd,
            "embed_url": self.embed_url,
            "embed_model": self.embed_model,
            "embed_provider": self.embed_provider,
            "embed_timeout_seconds": self.embed_timeout_seconds,
            "send_api_url": self.send_api_url,
            "send_api_token_configured": bool(self.send_api_token),
            "send_allowed_targets": list(self.send_allowed_targets),
            "send_blocked_targets": list(self.send_blocked_targets),
            "send_timeout_seconds": self.send_timeout_seconds,
            "send_require_allowlist": self.send_require_allowlist,
            "send_allow_groups": self.send_allow_groups,
            "send_min_target_interval_seconds": self.send_min_target_interval_seconds,
            "send_min_global_interval_seconds": self.send_min_global_interval_seconds,
            "send_max_per_minute": self.send_max_per_minute,
            "send_max_per_hour": self.send_max_per_hour,
            "send_max_per_day": self.send_max_per_day,
            "send_max_body_length": self.send_max_body_length,
            "send_block_xml_payloads": self.send_block_xml_payloads,
            "send_dedupe_window_seconds": self.send_dedupe_window_seconds,
            "send_max_identical_targets_in_window": self.send_max_identical_targets_in_window,
            "send_quiet_hours": self.send_quiet_hours,
            "send_quiet_hours_exempt_self": self.send_quiet_hours_exempt_self,
            "send_circuit_breaker_threshold": self.send_circuit_breaker_threshold,
            "send_approval_mode": self.send_approval_mode,
            "send_reply_jitter_min_seconds": self.send_reply_jitter_min_seconds,
            "send_reply_jitter_max_seconds": self.send_reply_jitter_max_seconds,
            "send_toxic_flow_guard_enabled": self.send_toxic_flow_guard_enabled,
            "send_toxic_flow_ttl_seconds": self.send_toxic_flow_ttl_seconds,
            "send_toxic_flow_min_overlap_chars": self.send_toxic_flow_min_overlap_chars,
            "excluded_contacts": list(self.excluded_contacts),
            "excluded_groups": list(self.excluded_groups),
            "excluded_tags": list(self.excluded_tags),
            "live_sqlcipher_enabled": self.live_sqlcipher_enabled,
            "webhook_configured": bool(self.webhook_url),
            "webhook_token_configured": bool(self.webhook_token),
            "webhook_secret_configured": bool(self.webhook_secret),
            "webhook_timeout_seconds": self.webhook_timeout_seconds,
            "webhook_include_self": self.webhook_include_self,
            "webhook_include_raw_content": self.webhook_include_raw_content,
            "webhook_max_attempts": self.webhook_max_attempts,
            "webhook_retry_backoff_seconds": self.webhook_retry_backoff_seconds,
            "webhook_retry_backoff_max_seconds": self.webhook_retry_backoff_max_seconds,
            "webhook_dead_letter_path": str(self.webhook_dead_letter_path)
            if self.webhook_dead_letter_path
            else None,
        }

    @classmethod
    def load(
        cls,
        config_file: Optional[Union[Path, str]] = None,
        db_dir: Optional[Union[Path, str]] = None,
        wxid: Optional[str] = None,
        keys_file: Optional[Union[Path, str]] = None,
        decrypted_dir: Optional[Union[Path, str]] = None,
    ) -> Config:
        return load_config(
            config_file=config_file,
            db_dir=db_dir,
            wxid=wxid,
            keys_file=keys_file,
            decrypted_dir=decrypted_dir,
        )


WeChatConfig = Config


def find_sqlcipher_binary() -> Optional[Path]:
    """Locate the sqlcipher CLI binary across common macOS and Linux locations."""
    # 1. Environment variable override
    env_bin = os.environ.get("SQLCIPHER_PATH") or get_env("CHATVAULT_SQLCIPHER_PATH")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return Path(env_bin).resolve()

    # 2. PATH resolution
    which_bin = shutil.which("sqlcipher")
    if which_bin:
        return Path(which_bin).resolve()

    # 3. Known platform locations
    candidates = [
        Path("/opt/homebrew/bin/sqlcipher"),       # macOS Apple Silicon
        Path("/usr/local/bin/sqlcipher"),          # macOS Intel / Homebrew
        Path("/usr/bin/sqlcipher"),                # Linux standard
        Path("/usr/local/opt/sqlcipher/bin/sqlcipher"),
        Path("/opt/homebrew/opt/sqlcipher/bin/sqlcipher"),
    ]
    for p in candidates:
        if p.is_file() and os.access(p, os.X_OK):
            return p.resolve()
    return None


def get_search_roots() -> List[Path]:
    """Return platform candidate directories containing WeChat user data."""
    return get_wechat_search_roots(home=get_user_home(), existing_only=True)


def _account_from_entry(entry: Path, *, strict: bool) -> Optional[AccountInfo]:
    db_storage = entry / "db_storage"
    if not entry.is_dir() or not db_storage.is_dir():
        return None
    msg_dir = db_storage / "message"
    target = msg_dir if msg_dir.is_dir() else db_storage
    try:
        mtime = target.stat().st_mtime
    except OSError:
        mtime = 0.0
    return AccountInfo(
        wxid=entry.name,
        account_dir=entry.resolve(strict=strict),
        db_storage_dir=db_storage.resolve(strict=strict),
        last_active_time=mtime,
    )


def discover_accounts() -> List[AccountInfo]:
    """Scan search roots and return all detected WeChat accounts sorted by activity."""
    accounts: List[AccountInfo] = []
    ignored = {"all_users", "Backup", "temp", "crash", ".DS_Store"}
    linux = sys.platform.startswith("linux")
    # Only Linux isolates individual path failures; other platforms retain root-level handling.
    linux_path_errors = (OSError, RuntimeError) if linux else ()
    seen_storage: set[Path] = set()

    for root in get_search_roots():
        try:
            if not root.is_dir():
                continue
        except linux_path_errors:
            continue
        try:
            for entry in root.iterdir():
                if entry.name in ignored:
                    continue
                try:
                    account = _account_from_entry(entry, strict=linux)
                except linux_path_errors:
                    continue
                if account is None:
                    continue
                if linux:
                    if account.db_storage_dir in seen_storage:
                        continue
                    seen_storage.add(account.db_storage_dir)
                accounts.append(account)
        except OSError:
            continue

    # Sort descending by last active time (most recent first)
    accounts.sort(key=lambda a: a.last_active_time, reverse=True)
    if accounts:
        accounts[0].is_active = True
    return accounts


def discover_wechat_accounts() -> List[Path]:
    """Return account directory paths for all discovered WeChat accounts."""
    return [a.account_dir for a in discover_accounts()]


def get_active_db_storage() -> Optional[Path]:
    """Find the most recently active db_storage directory."""
    accounts = discover_accounts()
    if accounts:
        return accounts[0].db_storage_dir
    return None


def discover_wechat_db_dir() -> Optional[Path]:
    """Discover WeChat db_storage path automatically."""
    return get_active_db_storage()


def _normalize_config_file_env(raw: str | None) -> str | None:
    """Treat blank, whitespace-only, or unexpanded MCPB `${user_config.*}` placeholders as unset."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("${user_config.") and cleaned.endswith("}"):
        return None
    return cleaned


def _read_config_file(
    config_file: Path | str | None = None,
) -> tuple[Path, Dict[str, Any]]:
    default = get_app_dirs(home=get_user_home()).config_file
    env_cfg = _normalize_config_file_env(get_env("CHATVAULT_CONFIG_FILE"))
    path = Path(config_file or env_cfg or default).expanduser()
    try:
        with path.open(encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, ValueError):
        return path, {}
    return path, data if isinstance(data, dict) else {}


def _read_config_file_strict(
    config_file: Path | str | None = None,
    *,
    require_explicit: bool = False,
) -> tuple[Path, Dict[str, Any]]:
    """Read and validate config JSON strictly, raising WeChatConfigError on invalid JSON or missing explicit file."""
    default = get_app_dirs(home=get_user_home()).config_file
    explicit: Path | str | None = (
        config_file
        if config_file is not None
        else _normalize_config_file_env(get_env("CHATVAULT_CONFIG_FILE"))
    )
    path = Path(explicit if explicit is not None else default).expanduser()
    if not path.exists():
        if explicit is not None or require_explicit:
            raise WeChatConfigError(f"Config file not found: {path}")
        return path, {}
    if not path.is_file():
        raise WeChatConfigError(f"Config path is not a regular file: {path}")
    try:
        with path.open(encoding="utf-8") as source:
            data = json.load(source)
    except (OSError, ValueError) as exc:
        raise WeChatConfigError(
            f"Config file could not be read or parsed as JSON: {path}"
        ) from exc
    if not isinstance(data, dict):
        raise WeChatConfigError(f"Config file is not a JSON object: {path}")
    bad_fields = [
        k
        for k in (
            "db_dir",
            "keys_file",
            "decrypted_dir",
            "decoded_image_dir",
            "media_export_dir",
            "audio_export_dir",
            "recall_archive_path",
            "imported_archive_path",
            "runtime_dir",
            "wxid",
        )
        if k in data and data[k] is not None and not isinstance(data[k], str)
    ]
    if bad_fields:
        raise WeChatConfigError(
            f"Invalid config field type for {', '.join(bad_fields)} (expected string)"
        )
    return path, data


def _no_symlink_parent(path: Path, *, source: str, allow_leaf_symlink: bool = False) -> Path:
    """Resolve parent safely without dereferencing a symlinked parent dir or leaf."""
    expanded = path.expanduser()
    parent = expanded.parent
    if parent.name and str(parent) not in {"/tmp", "/var", "/etc"} and parent.is_symlink():
        raise WeChatConfigError(f"Invalid {source}: symlink directory is not permitted")
    if not allow_leaf_symlink and expanded.is_symlink():
        raise WeChatConfigError(f"Invalid {source}: symlink path is not permitted")
    parent_resolved = parent.resolve() if str(parent) not in {"", "."} else Path(".").resolve()
    candidate = parent_resolved / expanded.name
    if not allow_leaf_symlink and candidate.is_symlink():
        raise WeChatConfigError(f"Invalid {source}: symlink path is not permitted")
    if not candidate.is_symlink() and candidate.is_dir():
        raise WeChatConfigError(f"Invalid {source}: expected a file path, got directory")
    return candidate


def _validate_imported_archive_path_str(raw_val: str, *, source: str) -> Optional[Path]:
    """Validate an imported forward-ZIP archive path without dereferencing leaf symlinks."""
    if not raw_val:
        return None
    cleaned = raw_val.strip()
    if not cleaned or "\x00" in cleaned:
        raise WeChatConfigError(f"Invalid {source}: expected a non-empty file path")
    return _no_symlink_parent(Path(cleaned), source=source)


def _extract_imported_archive_path(json_cfg: Dict[str, Any]) -> Optional[Path]:
    """Parse imported_archive_path from CHATVAULT_IMPORTED_ARCHIVE_PATH or config JSON."""
    raw_json = json_cfg.get("imported_archive_path")
    if raw_json is not None and not isinstance(raw_json, str):
        raise WeChatConfigError(
            f"Invalid imported_archive_path configuration: expected string or null, got {type(raw_json).__name__}"
        )
    raw_env, env_source = get_env_with_source("CHATVAULT_IMPORTED_ARCHIVE_PATH")
    if raw_env is not None and raw_env != "":
        return _validate_imported_archive_path_str(
            raw_env, source=env_source or "CHATVAULT_IMPORTED_ARCHIVE_PATH"
        )
    return _validate_imported_archive_path_str(raw_json or "", source="imported_archive_path")


def resolve_imported_archive_path(
    config: Optional[Config] = None,
    *,
    ignore_env: bool = False,
) -> Path:
    """Resolve the imported forward-ZIP SQLite path without dereferencing imported/ or leaf."""
    if config is not None and config.imported_archive_path is not None:
        return _no_symlink_parent(
            Path(config.imported_archive_path),
            source="imported_archive_path",
            allow_leaf_symlink=True,
        )
    if not ignore_env:
        raw_env, env_source = get_env_with_source("CHATVAULT_IMPORTED_ARCHIVE_PATH")
        if raw_env is not None and raw_env != "":
            resolved_env = _validate_imported_archive_path_str(
                raw_env, source=env_source or "CHATVAULT_IMPORTED_ARCHIVE_PATH"
            )
            if resolved_env is not None:
                return resolved_env
    if config is not None and config.runtime_dir is not None:
        base_rt = Path(config.runtime_dir)
    else:
        env_rt = get_env("CHATVAULT_RUNTIME_DIR") if not ignore_env else None
        base_rt = (
            Path(env_rt)
            if env_rt
            else get_app_dirs(home=get_user_home()).runtime_dir
        )
    rt_resolved = base_rt.expanduser().resolve()
    imported_dir = rt_resolved / "imported"
    if imported_dir.is_symlink():
        raise WeChatConfigError("Invalid imported archive directory: symlink is not permitted")
    return imported_dir / "imported.sqlite"


def _parse_privacy_list(raw: Any, *, field_name: str) -> List[str]:
    """Parse excluded_contacts/groups/tags from list/tuple or comma-separated string."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            if not isinstance(item, str):
                raise WeChatConfigError(
                    f"Invalid {field_name} entry: expected string, got {type(item).__name__}"
                )
        return list(_parse_entries(raw))
    if not isinstance(raw, str):
        raise WeChatConfigError(
            f"Invalid {field_name} configuration: expected list or comma-separated string"
        )
    return list(_parse_entries(raw))


def _extract_embed_settings(json_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Parse loopback-only local embedding settings from env + config JSON."""
    from chatvault_mcp.db.embeddings import (
        VALID_EMBED_PROVIDERS,
        validate_loopback_embed_url,
    )

    raw_url = get_env_raw("CHATVAULT_EMBED_URL")
    if raw_url is None:
        raw_url = json_cfg.get("embed_url")
    embed_url: Optional[str] = None
    if raw_url is not None and str(raw_url).strip():
        try:
            embed_url = validate_loopback_embed_url(str(raw_url))
        except ValueError as exc:
            raise WeChatConfigError(str(exc)) from exc

    raw_model = get_env_raw("CHATVAULT_EMBED_MODEL")
    if raw_model is None:
        raw_model = json_cfg.get("embed_model")
    embed_model = (
        str(raw_model).strip()
        if raw_model is not None and str(raw_model).strip()
        else None
    )

    raw_provider = (
        get_env("CHATVAULT_EMBED_PROVIDER")
        or json_cfg.get("embed_provider")
        or "auto"
    )
    embed_provider = str(raw_provider).strip().lower() or "auto"
    if embed_provider not in VALID_EMBED_PROVIDERS:
        raise WeChatConfigError(
            f"Invalid embed_provider {embed_provider!r}: expected one of {VALID_EMBED_PROVIDERS}"
        )

    raw_timeout = get_env("CHATVAULT_EMBED_TIMEOUT_SECONDS")
    if raw_timeout is None or raw_timeout == "":
        raw_timeout = json_cfg.get("embed_timeout_seconds", 15.0)
    try:
        embed_timeout = float(raw_timeout)
        if embed_timeout <= 0:
            raise ValueError("must be positive")
    except (TypeError, ValueError) as exc:
        raise WeChatConfigError(
            f"Invalid embed_timeout_seconds configuration: {raw_timeout!r}"
        ) from exc

    return {
        "embed_url": embed_url,
        "embed_model": embed_model,
        "embed_provider": embed_provider,
        "embed_timeout_seconds": embed_timeout,
    }


def _extract_privacy_and_live_settings(json_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Parse privacy hide-lists and live SQLCipher toggle from env + config JSON."""
    nested_privacy = json_cfg.get("privacy")
    if nested_privacy is not None and not isinstance(nested_privacy, dict):
        raise WeChatConfigError(
            "Invalid privacy configuration: expected JSON object"
        )
    privacy_section = nested_privacy if isinstance(nested_privacy, dict) else {}

    def _pick_list(env_name: str, cfg_key: str) -> List[str]:
        raw_env = get_env_raw(env_name)
        if raw_env is not None:
            return _parse_privacy_list(raw_env, field_name=env_name)
        raw_cfg = json_cfg[cfg_key] if cfg_key in json_cfg else privacy_section.get(cfg_key)
        return _parse_privacy_list(raw_cfg, field_name=cfg_key)

    raw_live, live_env_source = get_env_with_source("CHATVAULT_LIVE_SQLCIPHER")
    if raw_live is not None and raw_live != "":
        live_val: Any = raw_live
        live_field = live_env_source or "CHATVAULT_LIVE_SQLCIPHER"
    elif json_cfg.get("live_sqlcipher_enabled") is not None:
        live_val = json_cfg["live_sqlcipher_enabled"]
        live_field = "live_sqlcipher_enabled"
    else:
        live_val = False
        live_field = "live_sqlcipher_enabled"
    try:
        live_sqlcipher_enabled = parse_bool_flag(live_val, name=live_field)
    except ValueError as exc:
        raise WeChatConfigError(str(exc)) from exc

    return {
        "excluded_contacts": _pick_list("CHATVAULT_EXCLUDED_CONTACTS", "excluded_contacts"),
        "excluded_groups": _pick_list("CHATVAULT_EXCLUDED_GROUPS", "excluded_groups"),
        "excluded_tags": _pick_list("CHATVAULT_EXCLUDED_TAGS", "excluded_tags"),
        "live_sqlcipher_enabled": live_sqlcipher_enabled,
    }


def _validate_webhook_url(raw: Any) -> Optional[str]:
    """Validate an outbound webhook URL without forcing loopback-only destinations."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise WeChatConfigError(
            f"Invalid webhook URL configuration: expected string or null, got {type(raw).__name__}"
        )
    value = raw.strip()
    if not value:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value):
        raise WeChatConfigError("webhook_url must not contain whitespace or control characters")
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise WeChatConfigError("webhook_url is not a valid URL") from exc
    if parsed.scheme.lower() not in ("http", "https"):
        raise WeChatConfigError("webhook_url must use http or https")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise WeChatConfigError("webhook_url must not contain userinfo")
    if not (parsed.hostname or "").strip():
        raise WeChatConfigError("webhook_url must include a host")
    if parsed.fragment:
        raise WeChatConfigError("webhook_url must not contain a URL fragment")
    return value


def _extract_webhook_settings(json_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Parse new-message webhook settings from environment and nested or flat config keys."""
    nested = json_cfg.get("webhook")
    if nested is not None and not isinstance(nested, dict):
        raise WeChatConfigError("Invalid webhook configuration: expected a JSON object")
    webhook_cfg = dict(nested) if isinstance(nested, dict) else {}

    def _pick(env_name: str, *json_keys: str, default: Any = None) -> Any:
        raw = os.environ.get(env_name)
        if raw is not None and raw != "":
            return raw
        for key in json_keys:
            if key in webhook_cfg and webhook_cfg[key] is not None:
                return webhook_cfg[key]
        for key in json_keys:
            root_key = key if key.startswith("webhook_") else f"webhook_{key}"
            if root_key in json_cfg and json_cfg[root_key] is not None:
                return json_cfg[root_key]
        return default

    webhook_url = _validate_webhook_url(
        _pick("CHATVAULT_WEBHOOK_URL", "url", "webhook_url", default=None)
    )

    def _optional_string(env_name: str, *json_keys: str) -> Optional[str]:
        raw = _pick(env_name, *json_keys, default=None)
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise WeChatConfigError(
                f"Invalid {json_keys[0]} configuration: expected string or null, got {type(raw).__name__}"
            )
        cleaned = raw.strip()
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
            raise WeChatConfigError(
                f"Invalid {json_keys[0]} configuration: control characters are not permitted"
            )
        return cleaned or None

    webhook_token = _optional_string(
        "CHATVAULT_WEBHOOK_TOKEN", "token", "webhook_token"
    )
    webhook_secret = _optional_string(
        "CHATVAULT_WEBHOOK_SECRET", "secret", "webhook_secret"
    )

    raw_timeout = _pick(
        "CHATVAULT_WEBHOOK_TIMEOUT",
        "timeout_seconds",
        "webhook_timeout_seconds",
        default=10.0,
    )
    try:
        webhook_timeout_seconds = parse_non_negative_float(
            raw_timeout, name="webhook_timeout_seconds"
        )
    except ValueError as exc:
        raise WeChatConfigError(str(exc)) from exc
    if webhook_timeout_seconds <= 0:
        raise WeChatConfigError("webhook_timeout_seconds must be greater than zero")
    webhook_timeout_seconds = min(max(webhook_timeout_seconds, 0.1), 120.0)

    raw_attempts = _pick(
        "CHATVAULT_WEBHOOK_MAX_ATTEMPTS",
        "max_attempts",
        "webhook_max_attempts",
        default=5,
    )
    try:
        webhook_max_attempts = parse_non_negative_int(
            raw_attempts, name="webhook_max_attempts"
        )
    except ValueError as exc:
        raise WeChatConfigError(str(exc)) from exc
    if webhook_max_attempts < 1:
        raise WeChatConfigError("webhook_max_attempts must be at least 1")
    webhook_max_attempts = min(webhook_max_attempts, 100)

    raw_backoff = _pick(
        "CHATVAULT_WEBHOOK_RETRY_BACKOFF",
        "retry_backoff_seconds",
        "webhook_retry_backoff_seconds",
        default=2.0,
    )
    try:
        webhook_retry_backoff_seconds = parse_non_negative_float(
            raw_backoff, name="webhook_retry_backoff_seconds"
        )
    except ValueError as exc:
        raise WeChatConfigError(str(exc)) from exc
    webhook_retry_backoff_seconds = min(webhook_retry_backoff_seconds, 3600.0)

    raw_backoff_max = _pick(
        "CHATVAULT_WEBHOOK_RETRY_BACKOFF_MAX",
        "retry_backoff_max_seconds",
        "webhook_retry_backoff_max_seconds",
        default=60.0,
    )
    try:
        webhook_retry_backoff_max_seconds = parse_non_negative_float(
            raw_backoff_max, name="webhook_retry_backoff_max_seconds"
        )
    except ValueError as exc:
        raise WeChatConfigError(str(exc)) from exc
    webhook_retry_backoff_max_seconds = min(webhook_retry_backoff_max_seconds, 86_400.0)
    if webhook_retry_backoff_max_seconds < webhook_retry_backoff_seconds:
        raise WeChatConfigError(
            "webhook_retry_backoff_max_seconds must be greater than or equal to webhook_retry_backoff_seconds"
        )

    raw_dead_letter = _pick(
        "CHATVAULT_WEBHOOK_DEAD_LETTER_PATH",
        "dead_letter_path",
        "webhook_dead_letter_path",
        default=None,
    )
    webhook_dead_letter_path: Optional[Path] = None
    if raw_dead_letter is not None:
        if not isinstance(raw_dead_letter, str):
            raise WeChatConfigError(
                f"Invalid webhook_dead_letter_path configuration: expected string or null, got {type(raw_dead_letter).__name__}"
            )
        cleaned_dead_letter = raw_dead_letter.strip()
        if cleaned_dead_letter:
            webhook_dead_letter_path = _no_symlink_parent(
                Path(cleaned_dead_letter), source="webhook_dead_letter_path"
            )

    def _bool_value(env_name: str, *json_keys: str, default: bool) -> bool:
        raw = _pick(env_name, *json_keys, default=default)
        try:
            return parse_bool_flag(raw, name=json_keys[0])
        except ValueError as exc:
            raise WeChatConfigError(str(exc)) from exc

    return {
        "webhook_url": webhook_url,
        "webhook_token": webhook_token,
        "webhook_secret": webhook_secret,
        "webhook_timeout_seconds": webhook_timeout_seconds,
        "webhook_include_self": _bool_value(
            "CHATVAULT_WEBHOOK_INCLUDE_SELF",
            "include_self",
            "webhook_include_self",
            default=True,
        ),
        "webhook_include_raw_content": _bool_value(
            "CHATVAULT_WEBHOOK_INCLUDE_RAW",
            "include_raw_content",
            "webhook_include_raw_content",
            default=False,
        ),
        "webhook_max_attempts": webhook_max_attempts,
        "webhook_retry_backoff_seconds": webhook_retry_backoff_seconds,
        "webhook_retry_backoff_max_seconds": webhook_retry_backoff_max_seconds,
        "webhook_dead_letter_path": webhook_dead_letter_path,
    }


def _extract_send_settings(json_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Parse outbound send adapter and safety policy settings from env + config JSON."""
    send_api_url = (
        get_env("CHATVAULT_SEND_API")
        or os.environ.get("ONEBOT_SEND_API")
        or json_cfg.get("send_api_url")
        or None
    )
    send_api_token = (
        get_env("CHATVAULT_SEND_TOKEN")
        or os.environ.get("ONEBOT_TOKEN")
        or json_cfg.get("send_api_token")
        or None
    )

    raw_allowed = get_env_raw("CHATVAULT_SEND_ALLOWED_TARGETS")
    send_allowed_targets = list(
        parse_targets(
            raw_allowed if raw_allowed is not None else json_cfg.get("send_allowed_targets")
        )
    )
    raw_blocked = get_env_raw("CHATVAULT_SEND_BLOCKED_TARGETS")
    send_blocked_targets = list(
        parse_targets(
            raw_blocked if raw_blocked is not None else json_cfg.get("send_blocked_targets")
        )
    )
    env_send_timeout, env_send_timeout_source = get_env_with_source("CHATVAULT_SEND_TIMEOUT")
    env_onebot_timeout = os.environ.get("ONEBOT_SEND_TIMEOUT")
    if env_send_timeout is not None and env_send_timeout != "":
        send_timeout_val: Any = env_send_timeout
        timeout_field = env_send_timeout_source or "CHATVAULT_SEND_TIMEOUT"
    elif env_onebot_timeout is not None and env_onebot_timeout != "":
        send_timeout_val = env_onebot_timeout
        timeout_field = "ONEBOT_SEND_TIMEOUT"
    elif json_cfg.get("send_timeout_seconds") is not None:
        send_timeout_val = json_cfg["send_timeout_seconds"]
        timeout_field = "send_timeout_seconds"
    else:
        send_timeout_val = 15.0
        timeout_field = "send_timeout_seconds"
    try:
        send_timeout_seconds = parse_non_negative_float(
            send_timeout_val, name=timeout_field
        )
    except ValueError as exc:
        raise WeChatConfigError(str(exc)) from exc

    def _cfg_value(*keys: str, default: Any = None) -> Any:
        for k in keys:
            if k in json_cfg and json_cfg[k] is not None:
                return json_cfg[k]
        return default

    def _pick_source(env_name: str, *json_keys: str, default: Any) -> tuple[Any, str]:
        raw, matched_name = get_env_with_source(env_name)
        if raw is not None and raw != "":
            return raw, matched_name or env_name
        return _cfg_value(*json_keys, default=default), json_keys[0]

    def _load_bool(env_name: str, *json_keys: str, default: bool) -> bool:
        val, field_name = _pick_source(env_name, *json_keys, default=default)
        try:
            return parse_bool_flag(val, name=field_name)
        except ValueError as exc:
            raise WeChatConfigError(str(exc)) from exc

    def _load_float(env_name: str, *json_keys: str, default: float) -> float:
        val, field_name = _pick_source(env_name, *json_keys, default=default)
        try:
            return parse_non_negative_float(val, name=field_name)
        except ValueError as exc:
            raise WeChatConfigError(str(exc)) from exc

    def _load_int(env_name: str, *json_keys: str, default: int) -> int:
        val, field_name = _pick_source(env_name, *json_keys, default=default)
        try:
            return parse_non_negative_int(val, name=field_name)
        except ValueError as exc:
            raise WeChatConfigError(str(exc)) from exc

    send_require_allowlist = _load_bool(
        "CHATVAULT_SEND_REQUIRE_ALLOWLIST", "send_require_allowlist", default=True
    )
    send_allow_groups = _load_bool(
        "CHATVAULT_SEND_ALLOW_GROUPS", "send_allow_groups", default=False
    )
    send_min_target_interval_seconds = _load_float(
        "CHATVAULT_SEND_MIN_TARGET_INTERVAL",
        "send_min_target_interval_seconds",
        "send_min_target_interval",
        default=10.0,
    )
    send_min_global_interval_seconds = _load_float(
        "CHATVAULT_SEND_MIN_GLOBAL_INTERVAL",
        "send_min_global_interval_seconds",
        "send_min_global_interval",
        default=3.0,
    )
    send_max_per_minute = _load_int(
        "CHATVAULT_SEND_MAX_PER_MINUTE", "send_max_per_minute", default=3
    )
    send_max_per_hour = _load_int(
        "CHATVAULT_SEND_MAX_PER_HOUR", "send_max_per_hour", default=25
    )
    send_max_per_day = _load_int(
        "CHATVAULT_SEND_MAX_PER_DAY", "send_max_per_day", default=120
    )
    send_max_body_length = _load_int(
        "CHATVAULT_SEND_MAX_BODY_LENGTH", "send_max_body_length", default=500
    )
    send_block_xml_payloads = _load_bool(
        "CHATVAULT_SEND_BLOCK_XML", "send_block_xml_payloads", "send_block_xml", default=True
    )
    send_dedupe_window_seconds = _load_float(
        "CHATVAULT_SEND_DEDUPE_WINDOW_SECONDS",
        "send_dedupe_window_seconds",
        default=300.0,
    )
    send_max_identical_targets_in_window = _load_int(
        "CHATVAULT_SEND_MAX_IDENTICAL_TARGETS",
        "send_max_identical_targets_in_window",
        "send_max_identical_targets",
        default=2,
    )

    if has_env("CHATVAULT_SEND_QUIET_HOURS"):
        raw_qh = (get_env_raw("CHATVAULT_SEND_QUIET_HOURS") or "").strip() or None
        qh_source = (
            "CHATVAULT_SEND_QUIET_HOURS"
            if "CHATVAULT_SEND_QUIET_HOURS" in os.environ
            else "WECHAT_SEND_QUIET_HOURS"
        )
    else:
        cfg_qh = _cfg_value("send_quiet_hours", default=None)
        if cfg_qh is not None and not isinstance(cfg_qh, str):
            raise WeChatConfigError(
                f"Invalid send_quiet_hours configuration: expected string or null, got {type(cfg_qh).__name__}"
            )
        raw_qh = cfg_qh.strip() or None if cfg_qh is not None else None
        qh_source = "send_quiet_hours"
    try:
        parsed_qh = parse_quiet_hours(raw_qh)
    except ValueError as exc:
        raise WeChatConfigError(f"Invalid {qh_source}: {exc}") from exc
    send_quiet_hours = (
        f"{parsed_qh[0] // 60:02d}:{parsed_qh[0] % 60:02d}-"
        f"{parsed_qh[1] // 60:02d}:{parsed_qh[1] % 60:02d}"
        if parsed_qh is not None
        else None
    )

    send_quiet_hours_exempt_self = _load_bool(
        "CHATVAULT_SEND_QUIET_HOURS_EXEMPT_SELF",
        "send_quiet_hours_exempt_self",
        default=True,
    )
    send_circuit_breaker_threshold = _load_int(
        "CHATVAULT_SEND_CIRCUIT_BREAKER_THRESHOLD",
        "send_circuit_breaker_threshold",
        default=2,
    )

    raw_approval, approval_env_source = get_env_with_source("CHATVAULT_SEND_APPROVAL_MODE")
    if raw_approval is not None and raw_approval != "":
        approval_source = approval_env_source or "CHATVAULT_SEND_APPROVAL_MODE"
    else:
        raw_approval = _cfg_value("send_approval_mode", default="off")
        approval_source = "send_approval_mode"
    try:
        send_approval_mode = parse_approval_mode(raw_approval)
    except ValueError as exc:
        raise WeChatConfigError(f"Invalid {approval_source}: {exc}") from exc

    send_reply_jitter_min_seconds = _load_float(
        "CHATVAULT_REPLY_JITTER_MIN_SECONDS",
        "send_reply_jitter_min_seconds",
        "reply_jitter_min_seconds",
        default=2.0,
    )
    send_reply_jitter_max_seconds = max(
        send_reply_jitter_min_seconds,
        _load_float(
            "CHATVAULT_REPLY_JITTER_MAX_SECONDS",
            "send_reply_jitter_max_seconds",
            "reply_jitter_max_seconds",
            default=6.0,
        ),
    )
    send_toxic_flow_guard_enabled = _load_bool(
        "CHATVAULT_SEND_TOXIC_FLOW_GUARD",
        "send_toxic_flow_guard_enabled",
        default=True,
    )
    send_toxic_flow_ttl_seconds = _load_float(
        "CHATVAULT_SEND_TOXIC_FLOW_TTL_SECONDS",
        "send_toxic_flow_ttl_seconds",
        default=900.0,
    )
    send_toxic_flow_min_overlap_chars = max(
        8,
        _load_int(
            "CHATVAULT_SEND_TOXIC_FLOW_MIN_OVERLAP_CHARS",
            "send_toxic_flow_min_overlap_chars",
            default=24,
        ),
    )

    return {
        "send_api_url": send_api_url,
        "send_api_token": send_api_token,
        "send_allowed_targets": send_allowed_targets,
        "send_blocked_targets": send_blocked_targets,
        "send_timeout_seconds": send_timeout_seconds,
        "send_require_allowlist": send_require_allowlist,
        "send_allow_groups": send_allow_groups,
        "send_min_target_interval_seconds": send_min_target_interval_seconds,
        "send_min_global_interval_seconds": send_min_global_interval_seconds,
        "send_max_per_minute": send_max_per_minute,
        "send_max_per_hour": send_max_per_hour,
        "send_max_per_day": send_max_per_day,
        "send_max_body_length": send_max_body_length,
        "send_block_xml_payloads": send_block_xml_payloads,
        "send_dedupe_window_seconds": send_dedupe_window_seconds,
        "send_max_identical_targets_in_window": send_max_identical_targets_in_window,
        "send_quiet_hours": send_quiet_hours,
        "send_quiet_hours_exempt_self": send_quiet_hours_exempt_self,
        "send_circuit_breaker_threshold": send_circuit_breaker_threshold,
        "send_approval_mode": send_approval_mode,
        "send_reply_jitter_min_seconds": send_reply_jitter_min_seconds,
        "send_reply_jitter_max_seconds": send_reply_jitter_max_seconds,
        "send_toxic_flow_guard_enabled": send_toxic_flow_guard_enabled,
        "send_toxic_flow_ttl_seconds": send_toxic_flow_ttl_seconds,
        "send_toxic_flow_min_overlap_chars": send_toxic_flow_min_overlap_chars,
    }


def load_send_config_fallback(
    config_file: Optional[Union[Path, str]] = None,
    *,
    require_explicit: bool = False,
) -> Config:
    """Strictly parse config.json and outbound guardrails without WeChat account discovery."""
    dirs = get_app_dirs(home=get_user_home())
    target_config, json_cfg = _read_config_file_strict(
        config_file=config_file,
        require_explicit=require_explicit,
    )
    send_settings = _extract_send_settings(json_cfg)
    webhook_settings = _extract_webhook_settings(json_cfg)
    privacy_live_settings = _extract_privacy_and_live_settings(json_cfg)
    imported_archive_path = _extract_imported_archive_path(json_cfg)

    env_dec = get_env("CHATVAULT_DECRYPTED_DIR") or json_cfg.get("decrypted_dir")
    resolved_dec = Path(env_dec or dirs.decrypted_dir).expanduser().resolve()

    env_runtime = get_env("CHATVAULT_RUNTIME_DIR") or json_cfg.get("runtime_dir")
    resolved_runtime = Path(env_runtime or dirs.runtime_dir).expanduser().resolve()

    env_keys = get_env("CHATVAULT_KEYS_FILE") or json_cfg.get("keys_file")
    resolved_keys = Path(env_keys or dirs.keys_file).expanduser().resolve()

    env_img = get_env("CHATVAULT_DECODED_IMAGE_DIR") or json_cfg.get("decoded_image_dir")
    resolved_img = Path(env_img or dirs.decoded_image_dir).expanduser().resolve()

    env_media_export = get_env("CHATVAULT_MEDIA_EXPORT_DIR") or json_cfg.get("media_export_dir")
    resolved_media_export = Path(env_media_export or dirs.media_export_dir).expanduser().resolve()

    env_audio_export = get_env("CHATVAULT_AUDIO_EXPORT_DIR") or json_cfg.get("audio_export_dir")
    resolved_audio_export = Path(env_audio_export or dirs.audio_export_dir).expanduser().resolve()

    raw_db = get_env("CHATVAULT_DB_DIR") or json_cfg.get("db_dir")
    resolved_db_dir = Path(raw_db).expanduser().resolve() if raw_db else resolved_dec
    resolved_base_dir = (
        resolved_db_dir.parent if resolved_db_dir.name == "db_storage" else resolved_db_dir
    )
    resolved_wxid = str(get_env("CHATVAULT_WXID") or json_cfg.get("wxid") or "").strip()

    return Config(
        db_dir=resolved_db_dir,
        wechat_base_dir=resolved_base_dir,
        keys_file=resolved_keys,
        decrypted_dir=resolved_dec,
        decoded_image_dir=resolved_img,
        runtime_dir=resolved_runtime,
        wxid=resolved_wxid,
        config_file=target_config if target_config.is_file() else None,
        media_export_dir=resolved_media_export,
        audio_export_dir=resolved_audio_export,
        imported_archive_path=imported_archive_path,
        **send_settings,
        **webhook_settings,
        **privacy_live_settings,
    )


def configured_decrypted_dir(config_file: Path | str | None = None) -> Path | None:
    """Resolve an explicitly configured snapshot without accessing WeChat's live source."""
    _, config = _read_config_file(config_file)
    configured = get_env("CHATVAULT_DECRYPTED_DIR") or config.get("decrypted_dir")
    if not isinstance(configured, str) or not configured:
        return None
    return Path(configured).expanduser().resolve()


def load_config(
    config_file: Optional[Union[Path, str]] = None,
    db_dir: Optional[Union[Path, str]] = None,
    wxid: Optional[str] = None,
    keys_file: Optional[Union[Path, str]] = None,
    decrypted_dir: Optional[Union[Path, str]] = None,
) -> Config:
    """Load configuration with full precedence hierarchy: args > env > file > discovery."""
    return resolve_config(
        *_read_config_file(config_file), db_dir=db_dir, wxid=wxid, keys_file=keys_file, decrypted_dir=decrypted_dir
    )


def resolve_config(
    target_config: Path,
    json_cfg: Dict[str, Any],
    *,
    db_dir: Optional[Union[Path, str]] = None,
    wxid: Optional[str] = None,
    keys_file: Optional[Union[Path, str]] = None,
    decrypted_dir: Optional[Union[Path, str]] = None,
    runtime_dir: Optional[Union[Path, str]] = None,
) -> Config:
    """Resolve an already read document so preflight and startup use the same path rules."""
    dirs = get_app_dirs(home=get_user_home())

    resolved_db_dir: Optional[Path] = None
    resolved_wxid: str = ""

    # 1. Direct param or Env var CHATVAULT_DB_DIR (or legacy WECHAT_DB_DIR) or config file
    # Precedence: explicit db_dir/CHATVAULT_DB_DIR > explicit wxid/CHATVAULT_WXID > file db_dir > file wxid > discovery
    explicit_db = db_dir or get_env("CHATVAULT_DB_DIR")
    explicit_wxid = wxid if wxid is not None else get_env("CHATVAULT_WXID")
    env_db = explicit_db or (None if explicit_wxid else json_cfg.get("db_dir"))
    if env_db:
        p = Path(env_db).expanduser().resolve()
        if p.name == "db_storage":
            resolved_db_dir = p
            resolved_wxid = p.parent.name
        elif (p / "db_storage").is_dir():
            resolved_db_dir = p / "db_storage"
            resolved_wxid = p.name
        else:
            resolved_db_dir = p
            resolved_wxid = str(explicit_wxid or json_cfg.get("wxid") or "").strip()

    # 2. If not directly set, discover accounts
    if not resolved_db_dir:
        target_wxid = wxid or get_env("CHATVAULT_WXID") or json_cfg.get("wxid")
        accounts = discover_accounts()
        if not accounts:
            raise WeChatConfigError(
                "No WeChat accounts found. Ensure WeChat is installed and logged in, "
                "or specify CHATVAULT_DB_DIR manually."
            )
        if target_wxid:
            matched = [a for a in accounts if a.wxid == target_wxid]
            if not matched:
                raise WeChatConfigError(f"Specified WeChat account wxid '{target_wxid}' not found.")
            account = matched[0]
        else:
            account = accounts[0]  # Most active account

        resolved_db_dir = account.db_storage_dir
        resolved_wxid = account.wxid

    resolved_base_dir = resolved_db_dir.parent

    # Resolve keys_file
    default_keys = dirs.keys_file
    env_keys = keys_file or get_env("CHATVAULT_KEYS_FILE") or json_cfg.get("keys_file")
    resolved_keys = Path(env_keys or default_keys).expanduser().resolve()

    # Resolve decrypted_dir
    default_dec = dirs.decrypted_dir
    env_dec = decrypted_dir or get_env("CHATVAULT_DECRYPTED_DIR") or json_cfg.get("decrypted_dir")
    resolved_dec = Path(env_dec or default_dec).expanduser().resolve()

    # Runtime and image dirs
    default_img = dirs.decoded_image_dir
    env_img = get_env("CHATVAULT_DECODED_IMAGE_DIR") or json_cfg.get("decoded_image_dir")
    resolved_img = Path(env_img or default_img).expanduser().resolve()

    default_runtime = dirs.runtime_dir
    env_runtime = runtime_dir or get_env("CHATVAULT_RUNTIME_DIR") or json_cfg.get("runtime_dir")
    resolved_runtime = Path(env_runtime or default_runtime).expanduser().resolve()

    # API options
    api_host = get_env("CHATVAULT_API_HOST") or json_cfg.get("api_host", "127.0.0.1")
    api_port_val = get_env("CHATVAULT_API_PORT") or json_cfg.get("api_port", 8300)
    api_port = int(api_port_val)

    sync_interval = int(
        get_env("CHATVAULT_SYNC_INTERVAL", "CHATVAULT_SYNC_INTERVAL_SECONDS")
        or json_cfg.get("sync_interval_seconds", 20)
    )
    log_level = get_env("CHATVAULT_LOG_LEVEL") or json_cfg.get("log_level", "INFO")

    sqlcipher_bin = find_sqlcipher_binary()

    # Watcher debounce settings
    debounce_val = (
        get_env("CHATVAULT_DEBOUNCE_INTERVAL_MS", "CHATVAULT_WATCHER_DEBOUNCE_MS")
        or json_cfg.get("debounce_interval_ms")
        or json_cfg.get("watcher_debounce_ms", 500)
    )
    debounce_interval_ms = int(debounce_val)

    max_watches_val = (
        get_env("CHATVAULT_MAX_WATCHES", "CHATVAULT_WATCHER_MAX_WATCHES")
        or json_cfg.get("max_watches")
        or json_cfg.get("watcher_max_watches", 50)
    )
    max_watches = int(max_watches_val)

    # Anti-recall watcher settings
    recall_interval_val = (
        get_env("CHATVAULT_RECALL_INTERVAL_SECONDS", "CHATVAULT_RECALL_INTERVAL")
        or json_cfg.get("recall_interval_seconds")
        or json_cfg.get("recall_scan_interval_seconds", 3)
    )
    recall_interval_seconds = int(recall_interval_val)

    env_recall_archive = (
        get_env("CHATVAULT_RECALL_ARCHIVE_PATH")
        or json_cfg.get("recall_archive_path")
    )
    recall_archive_path = Path(env_recall_archive).expanduser().resolve() if env_recall_archive else None

    # Summary pipeline settings
    summary_base_url = (
        get_env("CHATVAULT_SUMMARY_BASE_URL")
        or json_cfg.get("summary_base_url", "https://api.openai.com/v1")
    )

    summary_api_key = (
        get_env("CHATVAULT_SUMMARY_API_KEY")
        or json_cfg.get("summary_api_key")
        or None
    )

    summary_model = (
        get_env("CHATVAULT_SUMMARY_MODEL")
        or json_cfg.get("summary_model", "gpt-4o-mini")
    )

    summary_default_tone = (
        get_env("CHATVAULT_SUMMARY_DEFAULT_TONE")
        or json_cfg.get("summary_default_tone", "analytical")
    )

    summary_default_template = (
        get_env("CHATVAULT_SUMMARY_DEFAULT_TEMPLATE")
        or json_cfg.get("summary_default_template", "quick_brief")
    )

    summary_timeout_val = (
        get_env("CHATVAULT_SUMMARY_TIMEOUT_SECONDS", "CHATVAULT_SUMMARY_TIMEOUT")
        or json_cfg.get("summary_timeout_seconds", 30)
    )
    summary_timeout_seconds = int(summary_timeout_val)

    # Media export & decoding settings
    default_media_export = dirs.media_export_dir
    env_media_export = get_env("CHATVAULT_MEDIA_EXPORT_DIR") or json_cfg.get("media_export_dir")
    resolved_media_export = Path(env_media_export or default_media_export).expanduser().resolve()

    default_audio_export = dirs.audio_export_dir
    env_audio_export = get_env("CHATVAULT_AUDIO_EXPORT_DIR") or json_cfg.get("audio_export_dir")
    resolved_audio_export = Path(env_audio_export or default_audio_export).expanduser().resolve()

    image_aes_key = (
        get_env("CHATVAULT_IMAGE_AES_KEY")
        or json_cfg.get("image_aes_key")
        or None
    )
    raw_xor = get_env("CHATVAULT_IMAGE_XOR_KEY")
    if raw_xor is None or raw_xor == "":
        raw_xor = json_cfg.get("image_xor_key")
    image_xor_key: Optional[int] = None
    if raw_xor is not None and raw_xor != "":
        try:
            image_xor_key = int(str(raw_xor).strip(), 0) & 0xFF
        except ValueError as exc:
            raise WeChatConfigError("Invalid image_xor_key configuration") from exc

    # Optional outbound send adapter settings
    raw_whisper_model = get_env("CHATVAULT_WHISPER_MODEL") or json_cfg.get("whisper_model_path")
    resolved_whisper_model = (
        Path(raw_whisper_model).expanduser().resolve() if raw_whisper_model else None
    )
    raw_transcribe_cmd = get_env("CHATVAULT_TRANSCRIBE_CMD") or json_cfg.get("transcribe_cmd")
    resolved_transcribe_cmd = (
        str(raw_transcribe_cmd).strip() if raw_transcribe_cmd and str(raw_transcribe_cmd).strip() else None
    )

    send_settings = _extract_send_settings(json_cfg)
    webhook_settings = _extract_webhook_settings(json_cfg)
    privacy_live_settings = _extract_privacy_and_live_settings(json_cfg)
    embed_settings = _extract_embed_settings(json_cfg)
    imported_archive_path = _extract_imported_archive_path(json_cfg)

    return Config(
        db_dir=resolved_db_dir,
        wechat_base_dir=resolved_base_dir,
        keys_file=resolved_keys,
        decrypted_dir=resolved_dec,
        decoded_image_dir=resolved_img,
        runtime_dir=resolved_runtime,
        wxid=resolved_wxid,
        api_host=api_host,
        api_port=api_port,
        sync_interval_seconds=sync_interval,
        log_level=log_level,
        sqlcipher_bin=sqlcipher_bin,
        config_file=target_config if target_config.is_file() else None,
        debounce_interval_ms=debounce_interval_ms,
        max_watches=max_watches,
        recall_interval_seconds=recall_interval_seconds,
        recall_archive_path=recall_archive_path,
        imported_archive_path=imported_archive_path,
        summary_base_url=summary_base_url,
        summary_api_key=summary_api_key,
        summary_model=summary_model,
        summary_default_tone=summary_default_tone,
        summary_default_template=summary_default_template,
        summary_timeout_seconds=summary_timeout_seconds,
        media_export_dir=resolved_media_export,
        audio_export_dir=resolved_audio_export,
        image_aes_key=image_aes_key,
        image_xor_key=image_xor_key,
        whisper_model_path=resolved_whisper_model,
        transcribe_cmd=resolved_transcribe_cmd,
        **embed_settings,
        **send_settings,
        **webhook_settings,
        **privacy_live_settings,
    )

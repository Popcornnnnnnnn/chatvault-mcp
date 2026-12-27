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

"""Comprehensive unit tests for configuration discovery, loading, and precedence."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from chatvault_mcp.config import (
    AccountInfo,
    Config,
    WeChatConfig,
    WeChatConfigError,
    discover_accounts,
    discover_wechat_accounts,
    discover_wechat_db_dir,
    find_sqlcipher_binary,
    get_active_db_storage,
    get_user_home,
    load_config,
    load_send_config_fallback,
)


def test_config_dataclass_defaults(tmp_path: Path):
    """Test Config dataclass default values and field types."""
    db_dir = tmp_path / "db_storage"
    base_dir = tmp_path
    keys_file = tmp_path / "keys.json"
    decrypted_dir = tmp_path / "decrypted"
    image_dir = tmp_path / "images"
    runtime_dir = tmp_path / "runtime"

    cfg = Config(
        db_dir=db_dir,
        wechat_base_dir=base_dir,
        keys_file=keys_file,
        decrypted_dir=decrypted_dir,
        decoded_image_dir=image_dir,
        runtime_dir=runtime_dir,
        wxid="wxid_test123",
    )

    assert cfg.api_host == "127.0.0.1"
    assert cfg.api_port == 8300
    assert cfg.sync_interval_seconds == 20
    assert cfg.log_level == "INFO"
    assert cfg.sqlcipher_bin is None
    assert cfg.config_file is None
    assert cfg.debounce_interval_ms == 500
    assert cfg.max_watches == 50
    assert cfg.recall_interval_seconds == 3
    assert cfg.recall_archive_path is None
    assert cfg.summary_base_url == "https://api.openai.com/v1"
    assert cfg.summary_api_key is None
    assert cfg.summary_model == "gpt-4o-mini"
    assert cfg.summary_default_tone == "analytical"
    assert cfg.summary_default_template == "quick_brief"
    assert cfg.summary_timeout_seconds == 30
    assert WeChatConfig is Config


def test_config_to_dict_serialization(tmp_path: Path):
    """Test to_dict produces a complete JSON-serializable dictionary with all fields."""
    db_dir = tmp_path / "db_storage"
    archive_path = tmp_path / "archive.sqlite"
    cfg = Config(
        db_dir=db_dir,
        wechat_base_dir=tmp_path,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=tmp_path / "decrypted",
        decoded_image_dir=tmp_path / "images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_serial",
        recall_archive_path=archive_path,
        summary_api_key="sk-test-key",
    )

    d = cfg.to_dict()
    assert isinstance(d, dict)
    assert d["wxid"] == "wxid_serial"
    assert d["db_dir"] == str(db_dir)
    assert d["recall_archive_path"] == str(archive_path)
    assert "summary_api_key" not in d
    assert d["summary_api_key_configured"] is True
    assert "sk-test-key" not in json.dumps(d)
    assert d["debounce_interval_ms"] == 500
    assert d["max_watches"] == 50
    assert d["recall_interval_seconds"] == 3
    assert d["summary_model"] == "gpt-4o-mini"

    # Unset summary_api_key serializes as False without exposing raw field
    cfg_no_key = Config(
        db_dir=db_dir,
        wechat_base_dir=tmp_path,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=tmp_path / "decrypted",
        decoded_image_dir=tmp_path / "images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_serial",
    )
    d_no_key = cfg_no_key.to_dict()
    assert "summary_api_key" not in d_no_key
    assert d_no_key["summary_api_key_configured"] is False

    # Must be valid JSON string
    serialized = json.dumps(d)
    deserialized = json.loads(serialized)
    assert deserialized["wxid"] == "wxid_serial"


def test_config_precedence_explicit_argument_over_env_and_file(tmp_path: Path, monkeypatch):
    """Explicit load_config arguments take precedence over environment variables and JSON config."""
    file_db = tmp_path / "file_db"
    file_db.mkdir()
    env_db = tmp_path / "env_db"
    env_db.mkdir()
    arg_db = tmp_path / "arg_db"
    arg_db.mkdir()

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"db_dir": str(file_db), "api_port": 9000}), encoding="utf-8")

    monkeypatch.setenv("WECHAT_DB_DIR", str(env_db))
    monkeypatch.setenv("WECHAT_API_PORT", "9001")

    # Pass explicit arg_db
    cfg = load_config(config_file=cfg_file, db_dir=arg_db)
    assert cfg.db_dir == arg_db.resolve()
    # Env var takes precedence over file for api_port
    assert cfg.api_port == 9001


def test_config_env_vars_full_parsing(tmp_path: Path, monkeypatch):
    """Verify parsing of all environment variables."""
    db_storage = tmp_path / "my_account" / "db_storage"
    db_storage.mkdir(parents=True)
    archive = tmp_path / "my_archive.sqlite"

    monkeypatch.setenv("WECHAT_DB_DIR", str(db_storage))
    monkeypatch.setenv("WECHAT_API_HOST", "0.0.0.0")
    monkeypatch.setenv("WECHAT_API_PORT", "8400")
    monkeypatch.setenv("WECHAT_SYNC_INTERVAL", "45")
    monkeypatch.setenv("WECHAT_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("WECHAT_DEBOUNCE_INTERVAL_MS", "250")
    monkeypatch.setenv("WECHAT_MAX_WATCHES", "100")
    monkeypatch.setenv("WECHAT_RECALL_INTERVAL_SECONDS", "5")
    monkeypatch.setenv("WECHAT_RECALL_ARCHIVE_PATH", str(archive))
    monkeypatch.setenv("WECHAT_SUMMARY_BASE_URL", "https://custom.ai.api/v1")
    monkeypatch.setenv("WECHAT_SUMMARY_API_KEY", "env-secret-token")
    monkeypatch.setenv("WECHAT_SUMMARY_MODEL", "gpt-4o")
    monkeypatch.setenv("WECHAT_SUMMARY_DEFAULT_TONE", "executive")
    monkeypatch.setenv("WECHAT_SUMMARY_DEFAULT_TEMPLATE", "deep_dive")
    monkeypatch.setenv("WECHAT_SUMMARY_TIMEOUT_SECONDS", "60")

    cfg = load_config()
    assert cfg.db_dir == db_storage.resolve()
    assert cfg.wxid == "my_account"
    assert cfg.api_host == "0.0.0.0"
    assert cfg.api_port == 8400
    assert cfg.sync_interval_seconds == 45
    assert cfg.log_level == "DEBUG"
    assert cfg.debounce_interval_ms == 250
    assert cfg.max_watches == 100
    assert cfg.recall_interval_seconds == 5
    assert cfg.recall_archive_path == archive.resolve()
    assert cfg.summary_base_url == "https://custom.ai.api/v1"
    assert cfg.summary_api_key == "env-secret-token"
    assert cfg.summary_model == "gpt-4o"
    assert cfg.summary_default_tone == "executive"
    assert cfg.summary_default_template == "deep_dive"
    assert cfg.summary_timeout_seconds == 60


def test_config_json_file_loading(tmp_path: Path):
    """Verify loading complete configuration from a JSON file."""
    db_storage = tmp_path / "wxid_from_file" / "db_storage"
    db_storage.mkdir(parents=True)
    archive_file = tmp_path / "recall.sqlite"

    cfg_data = {
        "db_dir": str(db_storage),
        "api_host": "127.0.0.2",
        "api_port": 8500,
        "sync_interval_seconds": 15,
        "log_level": "WARNING",
        "debounce_interval_ms": 750,
        "max_watches": 80,
        "recall_interval_seconds": 4,
        "recall_archive_path": str(archive_file),
        "summary_base_url": "https://api.openai.com/v1",
        "summary_api_key": "file-secret-key",
        "summary_model": "gpt-4o-mini",
        "summary_default_tone": "conversational",
        "summary_default_template": "bullet_points",
        "summary_timeout_seconds": 40,
    }
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

    cfg = Config.load(config_file=cfg_file)
    assert cfg.db_dir == db_storage.resolve()
    assert cfg.wxid == "wxid_from_file"
    assert cfg.api_host == "127.0.0.2"
    assert cfg.api_port == 8500
    assert cfg.sync_interval_seconds == 15
    assert cfg.log_level == "WARNING"
    assert cfg.debounce_interval_ms == 750
    assert cfg.max_watches == 80
    assert cfg.recall_interval_seconds == 4
    assert cfg.recall_archive_path == archive_file.resolve()
    assert cfg.summary_api_key == "file-secret-key"
    assert cfg.summary_default_tone == "conversational"
    assert cfg.summary_default_template == "bullet_points"
    assert cfg.summary_timeout_seconds == 40
    assert cfg.config_file == cfg_file.resolve()


def test_config_missing_file_fallback(tmp_path: Path):
    """Non-existent config_file falls back cleanly without exception."""
    db_dir = tmp_path / "my_db"
    db_dir.mkdir()
    non_existent = tmp_path / "missing.json"

    cfg = load_config(config_file=non_existent, db_dir=db_dir)
    assert cfg.db_dir == db_dir.resolve()
    assert cfg.config_file is None
    assert cfg.api_port == 8300


def test_config_malformed_json_fallback(tmp_path: Path):
    """Malformed config_file falls back cleanly without crash."""
    db_dir = tmp_path / "my_db"
    db_dir.mkdir()
    broken_json = tmp_path / "broken.json"
    broken_json.write_text("{this is not valid json!@#$", encoding="utf-8")

    cfg = load_config(config_file=broken_json, db_dir=db_dir)
    assert cfg.db_dir == db_dir.resolve()
    assert cfg.api_port == 8300


def test_discover_accounts_sorted_by_activity(tmp_path: Path, monkeypatch):
    """Discovered accounts are sorted descending by last_active_time with is_active flag."""
    search_root = tmp_path / "xwechat_files"
    search_root.mkdir()

    # User 1: older activity
    u1 = search_root / "wxid_user_old"
    u1_db = u1 / "db_storage"
    u1_db.mkdir(parents=True)
    os.utime(u1_db, (1000.0, 1000.0))

    # User 2: newer activity
    u2 = search_root / "wxid_user_new"
    u2_db = u2 / "db_storage"
    u2_msg = u2_db / "message"
    u2_msg.mkdir(parents=True)
    os.utime(u2_msg, (5000.0, 5000.0))

    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [search_root])

    accounts = discover_accounts()
    assert len(accounts) == 2
    assert accounts[0].wxid == "wxid_user_new"
    assert accounts[0].is_active is True
    assert accounts[1].wxid == "wxid_user_old"
    assert accounts[1].is_active is False

    paths = discover_wechat_accounts()
    assert paths[0] == u2.resolve()
    assert paths[1] == u1.resolve()

    active_storage = get_active_db_storage()
    assert active_storage == u2_db.resolve()

    discovered_db = discover_wechat_db_dir()
    assert discovered_db == u2_db.resolve()


@pytest.mark.parametrize(("target", "method", "error"), [
    ("root", "is_dir", PermissionError),
    ("entry", "is_dir", PermissionError),
    ("storage", "resolve", RuntimeError),
])
def test_linux_discovery_skips_one_failure(tmp_path: Path, monkeypatch, target, method, error):
    root = tmp_path / "root"
    bad, good = root / "bad", root / "good"
    for entry in (bad, good):
        (entry / "db_storage").mkdir(parents=True)
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    failed = {"root": blocked, "entry": bad, "storage": bad / "db_storage"}[target]
    original = getattr(Path, method)
    iterdir = Path.iterdir

    def fail_one(path, *args, **kwargs):
        if path == failed:
            raise error
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [blocked, root])
    monkeypatch.setattr(Path, "iterdir", lambda p: iter([bad, good]) if p == root else iterdir(p))
    monkeypatch.setattr(Path, method, fail_one)
    expected = [bad, good] if target == "root" else [good]
    assert set(discover_wechat_accounts()) == {path.resolve() for path in expected}


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_discovery_storage_aliases(tmp_path: Path, monkeypatch, platform):
    first, second = tmp_path / "first", tmp_path / "second"
    storage = first / "sample/db_storage"
    storage.mkdir(parents=True)
    (second / "other").mkdir(parents=True)
    try:
        (second / "alias").symlink_to(storage.parent, target_is_directory=True)
        (second / "other/db_storage").symlink_to(storage, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [first, second])
    accounts = discover_accounts()
    assert len(accounts) == (1 if platform == "linux" else 3)
    assert accounts[0].account_dir == storage.parent.resolve()
    assert accounts[0].is_active


def test_discover_accounts_ignores_system_dirs(tmp_path: Path, monkeypatch):
    """System directories such as all_users, Backup, temp, crash are ignored."""
    search_root = tmp_path / "xwechat_files"
    search_root.mkdir()

    for sys_name in ["all_users", "Backup", "temp", "crash", ".DS_Store"]:
        d = search_root / sys_name / "db_storage"
        d.mkdir(parents=True)

    # Valid user
    valid = search_root / "wxid_legit" / "db_storage"
    valid.mkdir(parents=True)

    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [search_root])

    accounts = discover_accounts()
    assert len(accounts) == 1
    assert accounts[0].wxid == "wxid_legit"


def test_load_config_specific_wxid_matching(tmp_path: Path, monkeypatch):
    """Specifying wxid resolves that specific account even if not most active."""
    search_root = tmp_path / "xwechat_files"
    search_root.mkdir()

    u1 = search_root / "wxid_primary" / "db_storage"
    u1.mkdir(parents=True)
    os.utime(u1, (5000.0, 5000.0))

    u2 = search_root / "wxid_secondary" / "db_storage"
    u2.mkdir(parents=True)
    os.utime(u2, (1000.0, 1000.0))

    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [search_root])

    cfg = load_config(wxid="wxid_secondary")
    assert cfg.wxid == "wxid_secondary"
    assert cfg.db_dir == u2.resolve()


def test_load_config_nonexistent_wxid_raises_error(tmp_path: Path, monkeypatch):
    """Requesting an account wxid that doesn't exist raises WeChatConfigError."""
    search_root = tmp_path / "xwechat_files"
    search_root.mkdir()
    (search_root / "wxid_only" / "db_storage").mkdir(parents=True)

    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [search_root])

    with pytest.raises(WeChatConfigError, match="Specified WeChat account wxid 'wxid_missing' not found"):
        load_config(wxid="wxid_missing")


def test_load_config_no_accounts_raises_error(tmp_path: Path, monkeypatch):
    """When no accounts exist and no db_dir is passed, raises WeChatConfigError."""
    empty_root = tmp_path / "empty_roots"
    empty_root.mkdir()

    monkeypatch.setattr("chatvault_mcp.config.get_search_roots", lambda: [empty_root])
    monkeypatch.delenv("WECHAT_DB_DIR", raising=False)

    with pytest.raises(WeChatConfigError, match="No WeChat accounts found"):
        load_config()


def test_find_sqlcipher_binary_env_override(tmp_path: Path, monkeypatch):
    """find_sqlcipher_binary respects SQLCIPHER_PATH environment variable."""
    fake_bin = tmp_path / "fake_sqlcipher"
    fake_bin.touch(mode=0o755)

    monkeypatch.setenv("SQLCIPHER_PATH", str(fake_bin))
    found = find_sqlcipher_binary()
    assert found == fake_bin.resolve()


def test_find_sqlcipher_binary_fallback_none(monkeypatch):
    """find_sqlcipher_binary returns None when binary is not found anywhere."""
    monkeypatch.delenv("SQLCIPHER_PATH", raising=False)
    monkeypatch.delenv("WECHAT_SQLCIPHER_PATH", raising=False)
    monkeypatch.setattr("shutil.which", lambda cmd: None)

    with patch("pathlib.Path.is_file", return_value=False):
        found = find_sqlcipher_binary()
        assert found is None


def test_get_user_home_sudo_user(monkeypatch, tmp_path: Path):
    """get_user_home respects SUDO_USER when directory exists."""
    sudo_home = tmp_path / "sudo_user_home"
    sudo_home.mkdir()

    monkeypatch.setenv("SUDO_USER", "test_sudo_user")
    with patch("sys.platform", "darwin"):
        with patch("pathlib.Path.is_dir", lambda p: p == Path("/Users/test_sudo_user")):
            assert get_user_home() == Path("/Users/test_sudo_user")


def test_config_example_json_completeness():
    """Verify config.example.json contains all required fields without sensitive values."""
    config_path = Path(__file__).resolve().parent.parent / "config.example.json"
    assert config_path.is_file()

    data = json.loads(config_path.read_text(encoding="utf-8"))
    required_keys = [
        "wxid",
        "db_dir",
        "decrypted_dir",
        "keys_file",
        "decoded_image_dir",
        "runtime_dir",
        "sqlcipher_bin",
        "api_host",
        "api_port",
        "mcp_transport",
        "mcp_port",
        "sync_interval_seconds",
        "log_level",
        "debounce_interval_ms",
        "max_watches",
        "recall_interval_seconds",
        "recall_archive_path",
        "summary_base_url",
        "summary_api_key",
        "summary_model",
        "summary_default_tone",
        "summary_default_template",
        "summary_timeout_seconds",
    ]
    for key in required_keys:
        assert key in data, f"Missing key in config.example.json: {key}"

    # Sanitization check: no real passwords or tokens
    assert data["summary_api_key"] is None or data["summary_api_key"] == ""
    assert data["wxid"] == ""
    assert not any("/Users/" in str(v) for v in data.values() if isinstance(v, str))


def test_config_media_and_send_env_precedence_and_redaction(tmp_path: Path, monkeypatch):
    """New media/send settings load from env/JSON and never leak secrets in to_dict()."""
    db_dir = tmp_path / "wxid_test" / "db_storage"
    db_dir.mkdir(parents=True)
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "db_dir": str(db_dir),
                "image_aes_key": "00112233445566778899aabbccddeeff",
                "image_xor_key": "0xe5",
                "send_api_url": "http://127.0.0.1:18080/send_private_msg",
                "send_api_token": "secret-send-token",
                "send_allowed_targets": ["filehelper"],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("WECHAT_MEDIA_EXPORT_DIR", str(tmp_path / "custom_media"))
    monkeypatch.setenv("WECHAT_AUDIO_EXPORT_DIR", str(tmp_path / "custom_audio"))
    monkeypatch.setenv("WECHAT_SEND_BLOCKED_TARGETS", "wxid_bad1, wxid_bad2")

    cfg = load_config(config_file=cfg_file)
    assert cfg.media_export_dir == (tmp_path / "custom_media").resolve()
    assert cfg.audio_export_dir == (tmp_path / "custom_audio").resolve()
    assert cfg.image_xor_key == 0xE5
    assert cfg.image_aes_key == "00112233445566778899aabbccddeeff"
    assert cfg.send_api_url == "http://127.0.0.1:18080/send_private_msg"
    assert cfg.send_api_token == "secret-send-token"
    assert cfg.send_allowed_targets == ["filehelper"]
    assert cfg.send_blocked_targets == ["wxid_bad1", "wxid_bad2"]

    d = cfg.to_dict()
    assert d["image_aes_key_configured"] is True
    assert d["send_api_token_configured"] is True
    assert "00112233445566778899aabbccddeeff" not in json.dumps(d)
    assert "secret-send-token" not in json.dumps(d)


def test_config_whisper_and_transcribe_settings(tmp_path: Path, monkeypatch):
    """whisper_model_path and transcribe_cmd load cleanly from env and config JSON."""
    db_dir = tmp_path / "wxid_test" / "db_storage"
    db_dir.mkdir(parents=True)
    model_file = tmp_path / "ggml-base.bin"
    model_file.write_bytes(b"")

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({"db_dir": str(db_dir), "transcribe_cmd": "mlx_whisper {wav}"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("WECHAT_WHISPER_MODEL", str(model_file))

    cfg = load_config(config_file=cfg_file)
    assert cfg.whisper_model_path == model_file.resolve()
    assert cfg.transcribe_cmd == "mlx_whisper {wav}"
    d = cfg.to_dict()
    assert d["whisper_model_path"] == str(model_file.resolve())
    assert d["transcribe_cmd"] == "mlx_whisper {wav}"


@pytest.mark.parametrize(
    "raw_value",
    ["", "   ", "${user_config.config_path}"],
)
def test_blank_or_placeholder_config_file_env_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_value: str
) -> None:
    """Blank, whitespace, or unexpanded MCPB CHATVAULT_CONFIG_FILE falls back cleanly to default config."""
    from chatvault_mcp.config import load_send_config_fallback

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("WECHAT_CONFIG_FILE", raising=False)
    monkeypatch.setenv("CHATVAULT_CONFIG_FILE", raw_value)

    # No default config.json exists yet -> falls back cleanly without raising WeChatConfigError
    fallback_missing = load_send_config_fallback()
    assert fallback_missing.config_file is None

    # Default config.json exists -> loads it seamlessly
    from chatvault_mcp.platform.paths import get_app_dirs

    default_cfg = get_app_dirs(home=fake_home).config_file
    default_cfg.parent.mkdir(parents=True, exist_ok=True)
    db_dir = tmp_path / "wxid_default" / "db_storage"
    db_dir.mkdir(parents=True)
    default_cfg.write_text(json.dumps({"db_dir": str(db_dir)}), encoding="utf-8")

    fallback_present = load_send_config_fallback()
    assert fallback_present.config_file == default_cfg
    assert fallback_present.db_dir == db_dir.resolve()

    loaded = load_config()
    assert loaded.config_file == default_cfg
    assert loaded.db_dir == db_dir.resolve()

    # A real non-existent explicit path still fails strictly
    monkeypatch.setenv("CHATVAULT_CONFIG_FILE", str(tmp_path / "does_not_exist.json"))
    with pytest.raises(WeChatConfigError, match="Config file not found"):
        load_send_config_fallback()


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("api_port", "not-a-port"),
        ("api_port", 70000),
        ("api_port", 0),
        ("sync_interval_seconds", "abc"),
        ("debounce_interval_ms", -5),
        ("max_watches", "1.5"),
        ("recall_interval_seconds", "NaN"),
        ("summary_timeout_seconds", 0.5),
    ],
)
def test_config_invalid_numeric_fields_raise_named_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, bad_value
) -> None:
    """Malformed numeric config/env values report the setting name instead of leaking raw int errors."""
    for env_name in (
        "CHATVAULT_API_PORT",
        "WECHAT_API_PORT",
        "CHATVAULT_SYNC_INTERVAL",
        "CHATVAULT_SYNC_INTERVAL_SECONDS",
        "WECHAT_SYNC_INTERVAL",
        "CHATVAULT_DEBOUNCE_INTERVAL_MS",
        "WECHAT_DEBOUNCE_INTERVAL_MS",
        "CHATVAULT_MAX_WATCHES",
        "WECHAT_MAX_WATCHES",
        "CHATVAULT_RECALL_INTERVAL_SECONDS",
        "WECHAT_RECALL_INTERVAL_SECONDS",
        "CHATVAULT_SUMMARY_TIMEOUT_SECONDS",
        "WECHAT_SUMMARY_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(env_name, raising=False)
    db_dir = tmp_path / "wxid_cfg" / "db_storage"
    db_dir.mkdir(parents=True)
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"db_dir": str(db_dir), field: bad_value}), encoding="utf-8")

    with pytest.raises(WeChatConfigError, match=field):
        load_config(config_file=cfg_file)
    with pytest.raises(WeChatConfigError, match=field):
        load_send_config_fallback(config_file=cfg_file, require_explicit=True)


def test_config_env_invalid_api_port_raises_named_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CHATVAULT_CONFIG_FILE", raising=False)
    monkeypatch.delenv("WECHAT_CONFIG_FILE", raising=False)
    db_dir = tmp_path / "wxid_env" / "db_storage"
    db_dir.mkdir(parents=True)
    monkeypatch.setenv("CHATVAULT_API_PORT", "not-a-port")
    with pytest.raises(WeChatConfigError, match="api_port"):
        load_config(db_dir=db_dir)
    # CLI turns the config error into a readable failure with the setting name.
    from click.testing import CliRunner

    from chatvault_mcp.cli import main

    res = CliRunner().invoke(main, ["timeline", "--db-dir", str(tmp_path)])
    assert res.exit_code == 1
    assert "api_port" in res.output


def test_fallback_config_preserves_non_account_runtime_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshot-only fallback parses the same embed/media/summary/archive settings as full config."""
    from chatvault_mcp.config import load_send_config_fallback

    for name in (
        "CHATVAULT_API_HOST",
        "WECHAT_API_HOST",
        "CHATVAULT_API_PORT",
        "WECHAT_API_PORT",
        "CHATVAULT_SYNC_INTERVAL",
        "WECHAT_SYNC_INTERVAL",
        "CHATVAULT_LOG_LEVEL",
        "WECHAT_LOG_LEVEL",
        "CHATVAULT_DEBOUNCE_INTERVAL_MS",
        "WECHAT_DEBOUNCE_INTERVAL_MS",
        "CHATVAULT_MAX_WATCHES",
        "WECHAT_MAX_WATCHES",
        "CHATVAULT_RECALL_INTERVAL_SECONDS",
        "WECHAT_RECALL_INTERVAL_SECONDS",
        "CHATVAULT_RECALL_ARCHIVE_PATH",
        "WECHAT_RECALL_ARCHIVE_PATH",
        "CHATVAULT_SUMMARY_BASE_URL",
        "WECHAT_SUMMARY_BASE_URL",
        "CHATVAULT_SUMMARY_API_KEY",
        "WECHAT_SUMMARY_API_KEY",
        "CHATVAULT_SUMMARY_MODEL",
        "WECHAT_SUMMARY_MODEL",
        "CHATVAULT_SUMMARY_DEFAULT_TONE",
        "WECHAT_SUMMARY_DEFAULT_TONE",
        "CHATVAULT_SUMMARY_DEFAULT_TEMPLATE",
        "WECHAT_SUMMARY_DEFAULT_TEMPLATE",
        "CHATVAULT_SUMMARY_TIMEOUT_SECONDS",
        "WECHAT_SUMMARY_TIMEOUT_SECONDS",
        "CHATVAULT_IMAGE_AES_KEY",
        "WECHAT_IMAGE_AES_KEY",
        "CHATVAULT_IMAGE_XOR_KEY",
        "WECHAT_IMAGE_XOR_KEY",
        "CHATVAULT_WHISPER_MODEL",
        "WECHAT_WHISPER_MODEL",
        "CHATVAULT_TRANSCRIBE_CMD",
        "WECHAT_TRANSCRIBE_CMD",
        "CHATVAULT_EMBED_URL",
        "WECHAT_EMBED_URL",
        "CHATVAULT_EMBED_MODEL",
        "WECHAT_EMBED_MODEL",
        "CHATVAULT_EMBED_PROVIDER",
        "WECHAT_EMBED_PROVIDER",
        "CHATVAULT_EMBED_TIMEOUT_SECONDS",
        "WECHAT_EMBED_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    db_dir = tmp_path / "raw_wxid" / "db_storage"
    db_dir.mkdir(parents=True)
    runtime_dir = tmp_path / "runtime"
    cfg_data = {
        "db_dir": str(db_dir),
        "decrypted_dir": str(tmp_path / "snapshot"),
        "runtime_dir": str(runtime_dir),
        "api_host": "127.0.0.2",
        "api_port": 8456,
        "sync_interval_seconds": 12,
        "log_level": "DEBUG",
        "debounce_interval_ms": 123,
        "max_watches": 17,
        "recall_interval_seconds": 4,
        "recall_archive_path": str(tmp_path / "recalls.sqlite"),
        "summary_base_url": "http://127.0.0.1:9999/v1",
        "summary_api_key": "synthetic-key",
        "summary_model": "synthetic-model",
        "summary_default_tone": "casual",
        "summary_default_template": "deep_dive",
        "summary_timeout_seconds": 44,
        "image_aes_key": "0" * 32,
        "image_xor_key": "0xe5",
        "whisper_model_path": str(tmp_path / "ggml.bin"),
        "transcribe_cmd": "whisper {wav}",
        "embed_url": "http://127.0.0.1:11434",
        "embed_model": "nomic-embed-text",
        "embed_provider": "ollama",
        "embed_timeout_seconds": 9.5,
    }
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")

    full = load_config(config_file=cfg_file)
    fallback = load_send_config_fallback(config_file=cfg_file, require_explicit=True)
    fields = (
        "api_host",
        "api_port",
        "sync_interval_seconds",
        "log_level",
        "debounce_interval_ms",
        "max_watches",
        "recall_interval_seconds",
        "recall_archive_path",
        "summary_base_url",
        "summary_api_key",
        "summary_model",
        "summary_default_tone",
        "summary_default_template",
        "summary_timeout_seconds",
        "image_aes_key",
        "image_xor_key",
        "whisper_model_path",
        "transcribe_cmd",
        "embed_url",
        "embed_model",
        "embed_provider",
        "embed_timeout_seconds",
    )
    for field in fields:
        assert getattr(fallback, field) == getattr(full, field), field

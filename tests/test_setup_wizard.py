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

"""Unit tests for `wechat-mcp setup` config generation, safe merge, and checklist."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.setup_wizard import (
    SUPPORTED_CLIENTS,
    build_client_snippet,
    build_onboarding_steps,
    write_client_config,
)


def test_build_client_snippet_for_all_supported_clients():
    """Snippets generate valid JSON, TOML, or CLI commands across all supported clients."""
    for client in SUPPORTED_CLIENTS:
        live = build_client_snippet(client, command="/opt/homebrew/bin/wechat-mcp")
        demo = build_client_snippet(client, command="/opt/homebrew/bin/wechat-mcp", demo=True, core_only=True)

        assert live["server_name"] == "wechat"
        assert live["transport"] == "stdio"
        assert demo["server_name"] == "wechat-demo"
        assert "--demo" in demo["entry"]["args"]
        assert "--core-only" in demo["entry"]["args"]

        if live["format"] == "json":
            parsed = json.loads(live["snippet"])
            if client == "openclaw":
                assert "wechat" in parsed["mcp"]["servers"]
            else:
                assert "wechat" in parsed["mcpServers"]
        elif live["format"] == "toml":
            assert "[mcp_servers.wechat]" in live["snippet"]
            assert "[mcp_servers.wechat-demo]" in demo["snippet"]
        else:
            assert "claude mcp add wechat --" in live["snippet"]


def test_codex_toml_preserves_non_bmp_paths(tmp_path: Path):
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    info = build_client_snippet(
        "codex", command=str(tmp_path / "工具 🌟" / "chatvault-mcp"),
        demo=True, demo_dir=str(tmp_path / "测试 🚀"), toolsets="triage", read_only=True,
    )
    assert tomllib.loads(info["snippet"])["mcp_servers"]["wechat-demo"] == info["entry"]


@pytest.mark.parametrize("flags", [
    ["--read-only"], ["--no-read-only"], ["--core-only"], ["--no-core-only"],
    ["--toolsets", "triage"], ["--demo", "--demo-dir", "sample"],
])
def test_setup_http_cannot_apply_server_launch_flags(tmp_path, flags):
    target = tmp_path / "cursor.json"
    runner = CliRunner()
    args = ["setup", "--transport", "streamable-http", *flags]
    preview = runner.invoke(main, [*args, "--client", "codex", "--print"])
    assert preview.exit_code != 0 and "use --transport stdio" in preview.output
    result = runner.invoke(main, [
        *args, "--client", "cursor", "--write", "--config-path", str(target), "--json",
    ])
    assert result.exit_code != 0
    error = json.loads(result.stdout)["error"]
    assert "stdio" in error and "streamable-http" in error
    assert not target.exists()


def test_claude_code_json_exposes_unquoted_windows_arguments(monkeypatch):
    exe = r"C:\Program Files\ChatVault\chatvault-mcp.exe"
    monkeypatch.setattr("chatvault_mcp.setup_wizard.resolve_cli_command", lambda **kwargs: exe)
    result = CliRunner().invoke(main, [
        "setup", "--client", "claude-code", "--demo", "--read-only", "--toolsets", "triage", "--json",
    ])
    assert result.exit_code == 0
    config = json.loads(result.stdout)
    assert config["server_name"] == "wechat-demo"
    assert config["entry"] == {
        "command": exe,
        "args": ["mcp", "--transport", "stdio", "--toolsets", "triage", "--read-only", "--demo"],
    }


def test_setup_http_demo_explains_alias_without_polluting_snippets(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    args = ["setup", "--client", "cursor", "--transport", "streamable-http", "--demo"]
    runner = CliRunner()
    preview = runner.invoke(main, args)
    assert preview.exit_code == 0 and "only names the entry wechat-demo" in preview.output
    printed = runner.invoke(main, [*args, "--print"])
    assert json.loads(printed.output)["mcpServers"]["wechat-demo"] == {"url": "http://127.0.0.1:8302/mcp"}
    target = tmp_path / "cursor.json"
    result = runner.invoke(main, [*args, "-i", "--config-path", str(target)], input="cursor\ny\n")
    assert result.exit_code == 0 and "--core-only" not in result.output
    assert json.loads(target.read_text(encoding="utf-8")) == json.loads(printed.output)


def test_setup_http_invalid_scope_fails_before_outbound_write(tmp_path):
    target = tmp_path / "outbound.json"
    result = CliRunner().invoke(main, [
        "setup", "--client", "cursor", "--transport", "streamable-http",
        "--read-only", "--outbound", "--config", str(target),
    ])
    assert result.exit_code != 0 and "stdio" in result.output
    assert not target.exists()


def test_write_client_config_preserves_existing_servers_and_creates_backup(tmp_path: Path):
    """--write safely merges mcpServers with .bak backup and refuses corrupt JSON."""
    cfg_file = tmp_path / "claude_desktop_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "globalShortcut": "Option+Space",
                "mcpServers": {
                    "other-tool": {"command": "other", "args": []},
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    res = write_client_config(
        "claude-desktop",
        config_path=cfg_file,
        command="/opt/homebrew/bin/wechat-mcp",
        demo=True,
    )
    assert Path(res["backup_path"]).is_file()
    merged = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert merged["globalShortcut"] == "Option+Space"
    assert "other-tool" in merged["mcpServers"]
    assert merged["mcpServers"]["wechat-demo"]["args"] == ["mcp", "--transport", "stdio", "--demo"]
    if sys.platform != "win32":
        assert (cfg_file.stat().st_mode & 0o777) == 0o600

    # Refuses corrupt JSON without overwriting
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        write_client_config("cursor", config_path=corrupt, command="/opt/homebrew/bin/wechat-mcp")
    assert corrupt.read_text(encoding="utf-8") == "{broken"

    # Rejects non-JSON clients for --write
    with pytest.raises(ValueError):
        write_client_config("codex")


def test_setup_cli_print_write_and_overview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CLI `setup --print`, `--write`, and `--json` overview behave cleanly without mutating user home."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("WECHAT_MCP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(
        "chatvault_mcp.doctor.run_doctor",
        lambda config_file=None, db_dir=None: {
            "schema": "wechat.core.doctor.v1",
            "version": "0.2.1",
            "overall": "warn",
            "counts": {"ok": 4, "warn": 3, "fail": 0, "info": 1},
            "checks": [
                {"id": "full_disk_access", "status": "warn"},
                {"id": "keys_file", "status": "warn"},
                {"id": "sip_and_lldb", "status": "info"},
                {"id": "decrypted_snapshots", "status": "warn"},
            ],
        },
    )

    runner = CliRunner()
    res_print = runner.invoke(main, ["setup", "--client", "cursor", "--demo", "--print"])
    assert res_print.exit_code == 0
    parsed = json.loads(res_print.output)
    assert "wechat-demo" in parsed["mcpServers"]

    target = tmp_path / "custom_cursor.json"
    res_write = runner.invoke(
        main,
        ["setup", "--client", "cursor", "--demo", "--write", "--config-path", str(target), "--json"],
    )
    assert res_write.exit_code == 0
    assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["wechat-demo"]

    res_overview = runner.invoke(main, ["setup", "--json"])
    assert res_overview.exit_code == 0
    overview = json.loads(res_overview.output)
    assert overview["schema"] == "wechat.core.setup.v1"
    assert any("--demo" in s for s in overview["steps"])

    steps = build_onboarding_steps(
        {
            "checks": [
                {"id": "full_disk_access", "status": "ok"},
                {"id": "keys_file", "status": "ok"},
                {"id": "decrypted_snapshots", "status": "ok"},
            ]
        }
    )
    assert len(steps) == 1
    assert "ready" in steps[0].lower()

    # Partial failure numbers steps sequentially starting at 1
    partial_steps = build_onboarding_steps(
        {
            "checks": [
                {"id": "full_disk_access", "status": "ok"},
                {"id": "keys_file", "status": "ok"},
                {"id": "decrypted_snapshots", "status": "warn"},
            ]
        }
    )
    assert partial_steps[0].startswith("1. ")

    # Antigravity resolves to ~/.gemini/config/mcp_config.json
    from chatvault_mcp.setup_wizard import default_client_config_path

    assert default_client_config_path("antigravity", home=tmp_path) == tmp_path / ".gemini/config/mcp_config.json"

    # Refusing invalid mcpServers type does not create a stray .bak file
    bad_servers = tmp_path / "bad_servers.json"
    bad_servers.write_text(json.dumps({"mcpServers": ["not-a-dict"]}), encoding="utf-8")
    with pytest.raises(ValueError):
        write_client_config("cursor", config_path=bad_servers, command="/opt/homebrew/bin/wechat-mcp")
    assert not (tmp_path / "bad_servers.json.bak").exists()


def test_version_classification_recommendation_and_zero_sip_steps() -> None:
    from chatvault_mcp.setup_wizard import (
        classify_wechat_series,
        parse_wechat_version,
        recommend_onboarding_path,
    )

    assert parse_wechat_version("4.2.1.12") == (4, 2, 1)
    assert parse_wechat_version("4.1.12") == (4, 1, 12)
    assert parse_wechat_version("") is None
    assert classify_wechat_series("4.2.1.12") == "4.2+"
    assert classify_wechat_series("4.1.12") == "4.1"
    assert classify_wechat_series("4.0.6") == "4.0"
    assert classify_wechat_series(None) == "unknown"

    # SIP enabled + WeChat 4.2+ + BYOK detected -> byok_import + ilink_bot
    rec_byok = recommend_onboarding_path(
        {
            "checks": [
                {"id": "wechat_app", "status": "ok", "details": {"version": "4.2.1.12"}},
                {"id": "full_disk_access", "status": "ok"},
                {"id": "sip_and_lldb", "status": "warn"},
                {"id": "keys_file", "status": "fail"},
                {"id": "decrypted_snapshots", "status": "fail"},
                {"id": "external_byok_sources", "status": "ok", "details": {"available_count": 1}},
            ]
        }
    )
    assert rec_byok["key_strategy"] == "byok_import"
    assert rec_byok["outbound_strategy"] == "ilink_bot"
    assert "NSWindowSharingNone" in rec_byok["outbound_reason"]

    # SIP enabled + FDA ok + no BYOK -> shadow_bootstrap
    rec_shadow = recommend_onboarding_path(
        {
            "checks": [
                {"id": "wechat_app", "status": "ok", "details": {"version": "4.1.12"}},
                {"id": "full_disk_access", "status": "ok"},
                {"id": "sip_and_lldb", "status": "warn"},
                {"id": "keys_file", "status": "fail"},
                {"id": "decrypted_snapshots", "status": "fail"},
            ]
        }
    )
    assert rec_shadow["key_strategy"] == "shadow_bootstrap"
    assert rec_shadow["outbound_strategy"] == "ilink_or_wxsend_stage"

    # Zero-SIP onboarding steps mention --shadow-bootstrap and import-zip instead of requiring SIP disable
    steps_sip = build_onboarding_steps(
        {
            "checks": [
                {"id": "full_disk_access", "status": "ok"},
                {"id": "sip_and_lldb", "status": "warn"},
                {"id": "keys_file", "status": "fail"},
                {"id": "decrypted_snapshots", "status": "fail"},
            ]
        }
    )
    assert any("--shadow-bootstrap" in s and "import-zip" in s for s in steps_sip)


def test_verify_setup_query_demo_archive_and_cold_start_zero_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chatvault_mcp.demo import create_demo_workspace
    from chatvault_mcp.importers.forward_zip import import_forward_zip
    from chatvault_mcp.setup_wizard import verify_setup_query

    blank_home = tmp_path / "blank_home"
    blank_home.mkdir()
    monkeypatch.setenv("HOME", str(blank_home))
    for k in (
        "WECHAT_CONFIG_FILE",
        "WECHAT_DB_DIR",
        "WECHAT_DECRYPTED_DIR",
        "WECHAT_RUNTIME_DIR",
        "WECHAT_IMPORTED_ARCHIVE_PATH",
    ):
        monkeypatch.delenv(k, raising=False)

    # Read-only demo verify without existing demo workspace fails cleanly & creates nothing
    res_missing = verify_setup_query(demo=True, demo_dir=str(tmp_path / "missing_demo"))
    assert res_missing["ok"] is False
    assert res_missing["source"] == "demo"
    assert list(blank_home.iterdir()) == []

    # Non-demo cold-start verify also fails cleanly and writes zero files to blank HOME
    res_nondemo = verify_setup_query()
    assert res_nondemo["ok"] is False
    assert res_nondemo["source"] == "none"
    assert list(blank_home.iterdir()) == []

    # Malformed / non-numeric doctor reports degrade gracefully without raising
    from chatvault_mcp.setup_wizard import recommend_onboarding_path

    rec_empty = recommend_onboarding_path({})
    assert rec_empty["outbound_strategy"] == "ilink_bot"
    rec_bad = recommend_onboarding_path(
        {
            "checks": [
                "not-a-dict",
                {"id": "external_byok_sources", "status": "info", "details": {"available_count": "NaN"}},
            ]
        }
    )
    assert rec_bad["key_strategy"] in ("forward_zip", "shadow_bootstrap")

    # Populated demo workspace verifies read-only cleanly
    demo_dir = tmp_path / "demo_ws"
    create_demo_workspace(demo_dir)
    runner = CliRunner()
    cli_ok = runner.invoke(
        main,
        ["setup", "--demo", "--demo-dir", str(demo_dir), "--verify", "--json"],
    )
    assert cli_ok.exit_code == 0, cli_ok.output
    payload_ok = json.loads(cli_ok.output)
    assert payload_ok["schema"] == "wechat.core.setup-verify.v1"
    assert payload_ok["verify"]["ok"] is True
    assert payload_ok["verify"]["source"] == "demo"
    assert payload_ok["verify"]["sessions_found"] > 0

    # Forward-ZIP archive fallback works cleanly
    import zipfile

    zip_path = tmp_path / "chat.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "Alice/chat.txt",
            "Alice 2026-03-01 10:00:00\nhello setup verify\n",
        )
    arch_db = blank_home / ".local/share/chatvault-mcp/runtime/imported/imported.sqlite"
    import_forward_zip(zip_path, archive_db_path=arch_db)
    res_arch = verify_setup_query()
    assert res_arch["ok"] is True
    assert res_arch["source"] == "imported_archive"
    assert res_arch["sessions_found"] >= 1


def test_write_outbound_config_cli_and_interactive_wizard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from chatvault_mcp.setup_wizard import write_outbound_config

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    cfg_file = fake_home / ".config/chatvault-mcp/config.json"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps({"send_allowed_targets": ["filehelper", "wxid_alice"]}), encoding="utf-8")

    # Non-loopback http:// rejected cleanly
    with pytest.raises(ValueError, match="https://"):
        write_outbound_config(api_url="http://example.com/send", config_path=cfg_file)

    runner = CliRunner()
    res_out = runner.invoke(
        main,
        [
            "setup",
            "--config",
            str(cfg_file),
            "--outbound",
            "--outbound-url",
            "http://127.0.0.1:36060/send",
            "--outbound-mode",
            "ilink",
            "--approval-mode",
            "non_allowlist",
            "--json",
        ],
    )
    assert res_out.exit_code == 0, res_out.output
    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved["send_api_url"] == "http://127.0.0.1:36060/send"
    assert saved["send_outbound_mode"] == "ilink"
    assert saved["send_require_allowlist"] is True
    assert saved["send_approval_mode"] == "non_allowlist"
    assert saved["send_allowed_targets"] == ["filehelper", "wxid_alice"]
    if sys.platform != "win32":
        assert (os.stat(cfg_file).st_mode & 0o777) == 0o600
    assert (cfg_file.parent / "config.json.bak").is_file()

    # P0 CWE-59 regression: refuse existing symlink, symlink parent, dangling symlink, binary & corrupt JSON
    victim = tmp_path / "victim.json"
    victim.write_text('{"keep": true}\n', encoding="utf-8")
    link_cfg = tmp_path / "link_cfg.json"
    link_cfg.symlink_to(victim)
    with pytest.raises(ValueError, match="symlink"):
        write_outbound_config(api_url="http://127.0.0.1:36060/send", config_path=link_cfg)
    assert json.loads(victim.read_text(encoding="utf-8")) == {"keep": True}

    dangling = tmp_path / "dangling_link.json"
    dangling.symlink_to(tmp_path / "should_not_create" / "target.json")
    with pytest.raises(ValueError, match="symlink"):
        write_outbound_config(api_url="http://127.0.0.1:36060/send", config_path=dangling)
    assert not (tmp_path / "should_not_create").exists()

    symlink_parent = tmp_path / "dir_link"
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    symlink_parent.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        write_outbound_config(
            api_url="http://127.0.0.1:36060/send",
            config_path=symlink_parent / "config.json",
        )
    assert not (real_dir / "config.json").exists()

    bin_cfg = tmp_path / "bin_cfg.json"
    bin_cfg.write_bytes(b"\xff\xfe\x00\x01")
    with pytest.raises(ValueError):
        write_outbound_config(api_url="http://127.0.0.1:36060/send", config_path=bin_cfg)
    assert not (tmp_path / "bin_cfg.json.bak").exists()

    list_cfg = tmp_path / "list_cfg.json"
    list_cfg.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValueError):
        write_outbound_config(api_url="http://127.0.0.1:36060/send", config_path=list_cfg)
    assert not (tmp_path / "list_cfg.json.bak").exists()

    # Interactive wizard validates invalid bridge URL before saving, and works without mutating keys/snapshots
    client_cfg = tmp_path / "cursor_mcp.json"
    monkeypatch.setattr(
        "chatvault_mcp.doctor.run_doctor",
        lambda config_file=None: {
            "schema": "wechat.core.doctor.v1",
            "overall": "warn",
            "checks": [
                {"id": "wechat_app", "status": "ok", "details": {"version": "4.2.1.12"}},
                {"id": "full_disk_access", "status": "ok"},
                {"id": "sip_and_lldb", "status": "warn"},
                {"id": "keys_file", "status": "fail"},
                {"id": "decrypted_snapshots", "status": "fail"},
            ],
        },
    )
    cfg_before = json.loads(cfg_file.read_text(encoding="utf-8"))
    cfg_before.pop("send_outbound_mode", None)
    cfg_file.write_text(json.dumps(cfg_before), encoding="utf-8")
    wizard_input = "\n".join(
        [
            "cursor",  # choose MCP client
            "y",  # core-only
            "y",  # write config
            "y",  # configure outbound bridge
            "stage",  # blocked/warned GUI mode on 4.2+
            "n",  # decline forced re-login risk -> re-prompt mode
            "ilink",  # outbound mode
            "http://example.com/send",  # invalid remote http -> retry loop
            "http://127.0.0.1:36060/send",  # valid bridge URL
            "non_allowlist",  # approval mode
        ]
    ) + "\n"
    res_wizard = runner.invoke(
        main,
        ["setup", "--interactive", "--config", str(cfg_file), "--config-path", str(client_cfg)],
        input=wizard_input,
    )
    assert res_wizard.exit_code == 0, res_wizard.output
    assert "NSWindowSharingNone" in res_wizard.output
    assert "Invalid URL:" in res_wizard.output
    assert "ilink_bot" in res_wizard.output
    assert json.loads(cfg_file.read_text(encoding="utf-8"))["send_outbound_mode"] == "ilink"
    assert "--core-only" in json.loads(client_cfg.read_text(encoding="utf-8"))["mcpServers"]["wechat"]["args"]



def test_archive_ready_needs_no_debugger_or_sync():
    from chatvault_mcp.setup_wizard import build_onboarding_steps, recommend_onboarding_path

    report = {"checks": [
        {"id": "full_disk_access", "status": "ok"},
        {"id": "keys_file", "status": "warn"},
        {"id": "decrypted_snapshots", "status": "warn"},
        {"id": "imported_archive", "status": "ok"},
    ]}
    assert recommend_onboarding_path(report)["key_strategy"] == "forward_zip"
    steps = " ".join(build_onboarding_steps(report))
    assert "wechat_core_imported_search" in steps
    assert "shadow-bootstrap" not in steps and "sync" not in steps


def test_cross_platform_client_paths_and_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Client config paths resolve correctly across macOS, Windows (%APPDATA%), and Linux."""
    from chatvault_mcp.setup_wizard import default_client_config_path, detect_installed_clients

    fake_home = tmp_path / "user_home"
    fake_home.mkdir()
    win_appdata = tmp_path / "Roaming"
    linux_xdg = tmp_path / "xdg_cfg"

    # macOS Claude Desktop
    assert default_client_config_path("claude-desktop", home=fake_home, platform="darwin") == (
        fake_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    )

    # Windows Claude Desktop via explicit env APPDATA, os.environ APPDATA, and fallback
    assert default_client_config_path(
        "claude-desktop", home=fake_home, platform="win32", env={"APPDATA": str(win_appdata)}
    ) == (win_appdata / "Claude" / "claude_desktop_config.json")

    monkeypatch.setenv("APPDATA", str(win_appdata))
    assert default_client_config_path("claude-desktop", platform="win32") == (
        win_appdata / "Claude" / "claude_desktop_config.json"
    )
    assert default_client_config_path("claude-desktop", home=fake_home, platform="win32") == (
        fake_home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json"
    )

    # Linux Claude Desktop via XDG_CONFIG_HOME and ~/.config fallback
    assert default_client_config_path(
        "claude-desktop", home=fake_home, platform="linux", env={"XDG_CONFIG_HOME": str(linux_xdg)}
    ) == (linux_xdg / "Claude" / "claude_desktop_config.json")
    assert default_client_config_path("claude-desktop", home=fake_home, platform="linux") == (
        fake_home / ".config" / "Claude" / "claude_desktop_config.json"
    )

    # Windsurf and OpenClaw paths across platforms
    for plat in ("darwin", "win32", "linux"):
        assert default_client_config_path("windsurf", home=fake_home, platform=plat) == (
            fake_home / ".codeium" / "windsurf" / "mcp_config.json"
        )
        assert default_client_config_path("openclaw", home=fake_home, platform=plat) == (
            fake_home / ".openclaw" / "openclaw.json"
        )

    # Detection picks up Windsurf, OpenClaw, and Windows APPDATA Claude Desktop
    (win_appdata / "Claude").mkdir(parents=True)
    (fake_home / ".codeium" / "windsurf").mkdir(parents=True)
    (fake_home / ".openclaw").mkdir(parents=True)

    detected = {
        row["client"]: row
        for row in detect_installed_clients(
            home=fake_home, platform="win32", env={"APPDATA": str(win_appdata)}
        )
    }
    assert detected["claude-desktop"]["installed"] is True
    assert detected["claude-desktop"]["config_path"] == str(
        win_appdata / "Claude" / "claude_desktop_config.json"
    )
    assert detected["windsurf"]["installed"] is True
    assert detected["windsurf"]["writable"] is True
    assert detected["openclaw"]["installed"] is True
    assert detected["openclaw"]["writable"] is True


def test_windsurf_openclaw_write_and_streamable_http_snippets(tmp_path: Path) -> None:
    """Windsurf & OpenClaw merge cleanly, and streamable-http snippets follow client schemas."""
    # Streamable HTTP across all clients
    http_url = "http://127.0.0.1:8302/mcp"
    ws_http = build_client_snippet("windsurf", transport="streamable-http", http_url=http_url)
    assert ws_http["transport"] == "streamable-http"
    assert json.loads(ws_http["snippet"]) == {
        "mcpServers": {"wechat": {"serverUrl": http_url}}
    }

    oc_http = build_client_snippet("openclaw", transport="streamable-http", http_url=http_url)
    assert json.loads(oc_http["snippet"]) == {
        "mcp": {"servers": {"wechat": {"transport": "streamable-http", "url": http_url}}}
    }

    cur_http = build_client_snippet("cursor", transport="streamable-http")
    assert json.loads(cur_http["snippet"]) == {
        "mcpServers": {"wechat": {"url": "http://127.0.0.1:8302/mcp"}}
    }

    agy_http = build_client_snippet("antigravity", transport="streamable-http", http_url="http://localhost:8302/mcp")
    assert json.loads(agy_http["snippet"]) == {
        "mcpServers": {"wechat": {"serverUrl": "http://localhost:8302/mcp"}}
    }

    codex_http = build_client_snippet("codex", transport="streamable-http", http_url=http_url)
    assert "[mcp_servers.wechat]" in codex_http["snippet"]
    assert f'url = "{http_url}"' in codex_http["snippet"]

    cc_http = build_client_snippet("claude-code", transport="streamable-http", http_url=http_url)
    assert cc_http["snippet"] == f"claude mcp add --transport http wechat {http_url}"

    # Rejects claude-desktop + streamable-http (claude_desktop_config.json only supports stdio)
    with pytest.raises(ValueError, match="stdio"):
        build_client_snippet("claude-desktop", transport="streamable-http", http_url=http_url)
    with pytest.raises(ValueError, match="Connectors"):
        write_client_config("claude-desktop", config_path=tmp_path / "cd.json", transport="streamable-http")

    # Rejects unsupported transport and any non-loopback HTTP/HTTPS URL
    with pytest.raises(ValueError, match="Unsupported MCP transport"):
        build_client_snippet("windsurf", transport="grpc")
    with pytest.raises(ValueError, match="loopback"):
        build_client_snippet("openclaw", transport="streamable-http", http_url="http://example.com/mcp")
    with pytest.raises(ValueError, match="loopback"):
        build_client_snippet("antigravity", transport="streamable-http", http_url="https://mcp.example.com/mcp")

    # Windsurf safe merge + .bak + 0600
    ws_cfg = tmp_path / "windsurf_mcp_config.json"
    ws_cfg.write_text(
        json.dumps({"mcpServers": {"existing": {"command": "foo", "args": []}}}),
        encoding="utf-8",
    )
    ws_res = write_client_config(
        "windsurf",
        config_path=ws_cfg,
        transport="streamable-http",
        http_url=http_url,
    )
    assert Path(ws_res["backup_path"]).is_file()
    ws_saved = json.loads(ws_cfg.read_text(encoding="utf-8"))
    assert "existing" in ws_saved["mcpServers"]
    assert ws_saved["mcpServers"]["wechat"] == {"serverUrl": http_url}
    if sys.platform != "win32":
        assert (ws_cfg.stat().st_mode & 0o777) == 0o600

    # OpenClaw safe merge under mcp.servers preserving sibling keys + .bak + 0600
    oc_cfg = tmp_path / "openclaw.json"
    oc_cfg.write_text(
        json.dumps(
            {
                "theme": "dark",
                "mcp": {
                    "enabled": True,
                    "servers": {"other": {"transport": "streamable-http", "url": "http://127.0.0.1:9999/mcp"}},
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    oc_res = write_client_config(
        "openclaw",
        config_path=oc_cfg,
        transport="streamable-http",
        http_url=http_url,
        demo=True,
    )
    assert Path(oc_res["backup_path"]).is_file()
    oc_saved = json.loads(oc_cfg.read_text(encoding="utf-8"))
    assert oc_saved["theme"] == "dark"
    assert oc_saved["mcp"]["enabled"] is True
    assert "other" in oc_saved["mcp"]["servers"]
    assert oc_saved["mcp"]["servers"]["wechat-demo"] == {
        "transport": "streamable-http",
        "url": http_url,
    }
    if sys.platform != "win32":
        assert (oc_cfg.stat().st_mode & 0o777) == 0o600

    # OpenClaw refuses invalid non-dict mcp / mcp.servers without writing stray .bak
    bad_mcp = tmp_path / "bad_openclaw_mcp.json"
    bad_mcp.write_text(json.dumps({"mcp": "invalid"}), encoding="utf-8")
    with pytest.raises(ValueError, match="`mcp`"):
        write_client_config("openclaw", config_path=bad_mcp)
    assert not (tmp_path / "bad_openclaw_mcp.json.bak").exists()

    bad_servers = tmp_path / "bad_openclaw_servers.json"
    bad_servers.write_text(json.dumps({"mcp": {"servers": []}}), encoding="utf-8")
    with pytest.raises(ValueError, match="`mcp.servers`"):
        write_client_config("openclaw", config_path=bad_servers)
    assert not (tmp_path / "bad_openclaw_servers.json.bak").exists()

    # CLI setup supports --client windsurf/openclaw and --transport streamable-http
    runner = CliRunner()
    res_ws_print = runner.invoke(
        main,
        ["setup", "--client", "windsurf", "--transport", "streamable-http", "--print"],
    )
    assert res_ws_print.exit_code == 0, res_ws_print.output
    assert json.loads(res_ws_print.output)["mcpServers"]["wechat"]["serverUrl"] == http_url

    cli_oc_cfg = tmp_path / "cli_openclaw.json"
    res_oc_write = runner.invoke(
        main,
        [
            "setup",
            "--client",
            "openclaw",
            "--transport",
            "streamable-http",
            "--http-url",
            http_url,
            "--write",
            "--config-path",
            str(cli_oc_cfg),
            "--json",
        ],
    )
    assert res_oc_write.exit_code == 0, res_oc_write.output
    assert json.loads(cli_oc_cfg.read_text(encoding="utf-8"))["mcp"]["servers"]["wechat"] == {
        "transport": "streamable-http",
        "url": http_url,
    }


def test_setup_cli_and_interactive_handle_value_errors_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI and interactive wizard turn setup_wizard ValueErrors into clean ClickException exits."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(
        "chatvault_mcp.doctor.run_doctor",
        lambda config_file=None: {
            "schema": "wechat.core.doctor.v1",
            "overall": "ok",
            "checks": [
                {"id": "wechat_app", "status": "ok", "details": {"version": "4.2.1.12"}},
                {"id": "full_disk_access", "status": "ok"},
                {"id": "keys_file", "status": "ok"},
                {"id": "decrypted_snapshots", "status": "ok"},
            ],
        },
    )

    runner = CliRunner()

    # Non-interactive claude-desktop + streamable-http fails cleanly via ClickException
    res_cd = runner.invoke(
        main,
        ["setup", "--client", "claude-desktop", "--transport", "streamable-http", "--print"],
    )
    assert res_cd.exit_code != 0
    assert res_cd.exception is None or isinstance(res_cd.exception, SystemExit)
    assert "stdio" in res_cd.output

    # Interactive wizard catches build_client_snippet ValueError (claude-desktop + streamable-http)
    res_interactive_snip = runner.invoke(
        main,
        ["setup", "--interactive", "--transport", "streamable-http"],
        input="claude-desktop\ny\n",
    )
    assert res_interactive_snip.exit_code != 0
    assert res_interactive_snip.exception is None or isinstance(res_interactive_snip.exception, SystemExit)
    assert "Error:" in res_interactive_snip.output
    assert "stdio" in res_interactive_snip.output

    # Interactive wizard catches build_client_snippet ValueError (non-loopback --http-url)
    res_interactive_url = runner.invoke(
        main,
        ["setup", "--interactive", "--transport", "streamable-http", "--http-url", "https://mcp.example.com/mcp"],
        input="cursor\ny\n",
    )
    assert res_interactive_url.exit_code != 0
    assert res_interactive_url.exception is None or isinstance(res_interactive_url.exception, SystemExit)
    assert "Error:" in res_interactive_url.output
    assert "loopback" in res_interactive_url.output

    # Interactive wizard catches write_client_config ValueError (corrupt JSON target)
    corrupt_cfg = tmp_path / "corrupt_cursor.json"
    corrupt_cfg.write_text("{corrupt", encoding="utf-8")
    res_interactive_write = runner.invoke(
        main,
        ["setup", "--interactive", "--config-path", str(corrupt_cfg)],
        input="cursor\ny\ny\n",
    )
    assert res_interactive_write.exit_code != 0
    assert res_interactive_write.exception is None or isinstance(res_interactive_write.exception, SystemExit)
    assert "Error:" in res_interactive_write.output
    assert "corrupt JSON" in res_interactive_write.output


def test_setup_wizard_optional_toolsets_and_read_only(tmp_path: Path) -> None:
    """build_client_snippet, write_client_config, and setup CLI support optional toolsets/read_only while keeping defaults unchanged."""
    # Default snippet unchanged when toolsets/read_only are omitted
    default_snip = build_client_snippet("cursor", command="/opt/homebrew/bin/chatvault-mcp")
    assert default_snip["entry"]["args"] == ["mcp", "--transport", "stdio"]

    # Explicit toolsets + read_only across all supported clients
    for client in SUPPORTED_CLIENTS:
        lean = build_client_snippet(
            client,
            command="/opt/homebrew/bin/chatvault-mcp",
            toolsets="minimal, media",
            read_only=True,
        )
        assert lean["entry"]["args"] == [
            "mcp",
            "--transport",
            "stdio",
            "--toolsets",
            "minimal,media",
            "--read-only",
        ]
        assert "--toolsets" in lean["snippet"]
        assert "minimal,media" in lean["snippet"]
        assert "--read-only" in lean["snippet"]

    # Invalid toolset raises ValueError
    with pytest.raises(ValueError, match="Unknown toolset"):
        build_client_snippet("cursor", toolsets="does_not_exist")

    # CLI setup --print, --write, and invalid toolset validation
    runner = CliRunner()
    bad = runner.invoke(main, ["setup", "--client", "cursor", "--toolsets", "bad_set", "--print"])
    assert bad.exit_code == 2
    assert "Unknown toolset" in bad.output

    target = tmp_path / "cursor_mcp.json"
    res = runner.invoke(
        main,
        [
            "setup",
            "--client",
            "cursor",
            "--toolsets",
            "triage",
            "--read-only",
            "--write",
            "--config-path",
            str(target),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["mcpServers"]["wechat"]["args"] == [
        "mcp",
        "--transport",
        "stdio",
        "--toolsets",
        "triage",
        "--read-only",
    ]


@pytest.mark.parametrize("client", ["cursor", "openclaw"])
def test_repeat_write_preserves_original_backup_and_refuses_conflicts(tmp_path, client):
    target = tmp_path / "client.json"
    original = '{"other": true}\n'
    target.write_text(original, encoding="utf-8")
    first = write_client_config(client, config_path=target, command="custom", read_only=True)
    saved = target.read_bytes()
    backup = Path(first["backup_path"])
    write_client_config(client, config_path=target, command="custom", read_only=True)
    assert backup.read_text(encoding="utf-8") == original
    assert target.read_bytes() == saved
    with pytest.raises(ValueError, match="--print"):
        write_client_config(client, config_path=target, command="custom")
    assert backup.read_text(encoding="utf-8") == original
    assert target.read_bytes() == saved
    second = write_client_config(client, config_path=target, command="custom", demo=True)
    assert Path(second["backup_path"]).read_bytes() == saved
    assert backup.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("interactive", [False, True])
def test_client_directory_permission_error_is_actionable(tmp_path, monkeypatch, interactive):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: {"checks": []})

    def denied(*args, **kwargs):
        raise PermissionError("Permission denied")

    monkeypatch.setattr("chatvault_mcp.setup_wizard.private_output", denied)
    args = ["--interactive"] if interactive else ["--client", "cursor", "--write"]
    target = tmp_path / "client.json"
    result = CliRunner().invoke(main, ["setup", "--config-path", str(target), *args], input="cursor\ny\ny\n")
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "Permission denied" in result.output and "--print" in result.output
    assert not target.exists()


def test_explicit_source_config_survives_client_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    runner = CliRunner()
    printed = runner.invoke(main, ["--config", source.name, "setup", "--client", "cursor", "--print"])
    entry = json.loads(printed.output)["mcpServers"]["wechat"]
    assert entry["args"][-2:] == ["--config", str(source)]
    target = tmp_path / "client.json"
    saved = runner.invoke(main, [
        "setup", "--client", "cursor", "--config", source.name, "--write", "--config-path", str(target),
    ])
    assert saved.exit_code == 0
    assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["wechat"] == entry


def test_custom_demo_directory_survives_client_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    runner = CliRunner()
    demo_dir = tmp_path / "demo space"
    result = runner.invoke(main, ["demo", "--dir", demo_dir.name])
    assert result.exit_code == 0 and result.output.count("--demo-dir") == 2
    printed = runner.invoke(main, ["setup", "--client", "cursor", "--demo", "--demo-dir", demo_dir.name, "--print"])
    args = json.loads(printed.output)["mcpServers"]["wechat-demo"]["args"]
    assert args[-2:] == ["--demo-dir", str(demo_dir)]


@pytest.mark.parametrize("args", [["--interactive"], ["--verify", "--json"], ["--json"]])
def test_demo_onboarding_never_probes_live_account(tmp_path, monkeypatch, args):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: pytest.fail("live doctor"))
    runner = CliRunner()
    assert runner.invoke(main, ["demo"]).exit_code == 0
    result = runner.invoke(main, ["setup", "--demo", *args], input="skip\n")
    assert result.exit_code == 0
    assert "outbound bridge" not in result.output
    if "--json" in args:
        assert json.loads(result.output)["overall"] == "ok"


@pytest.mark.parametrize("args", [["--demo-dir", "sandbox"], ["--demo", "--verify"]])
def test_ambiguous_setup_flags_cannot_silently_skip_demo_or_write(tmp_path, monkeypatch, args):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: {"checks": []})
    target = tmp_path / "client.json"
    result = CliRunner().invoke(main, ["setup", "--client", "cursor", "--write", "--config-path", str(target), *args])
    assert result.exit_code == 2
    assert not target.exists()


def test_demo_safety_checks_before_startup_or_outbound_write(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.mcp.create_mcp_server", lambda *a, **kw: pytest.fail("live server"))
    runner = CliRunner()
    assert runner.invoke(main, ["mcp", "--demo-dir", str(tmp_path)]).exit_code == 2
    assert runner.invoke(main, ["setup", "--demo", "--outbound"]).exit_code == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("check", "status", "hint"), [
    ("wechat_app", "warn", "Install the desktop app."),
    ("full_disk_access", "warn", "Sign in once."),
    ("full_disk_access", "fail", "Grant Full Disk Access."),
])
def test_onboarding_shows_doctor_reason_before_first_prompt(tmp_path, monkeypatch, check, status, hint):
    monkeypatch.setenv("HOME", str(tmp_path))
    report = {"checks": [
        {"id": check, "status": status, "summary": "Storage unavailable", "hint": hint},
        {"id": "keys_file", "status": "warn"},
        {"id": "decrypted_snapshots", "status": "warn"},
    ]}
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: report)
    target = tmp_path / "client.json"
    result = CliRunner().invoke(main, ["setup", "-i", "--config-path", str(target)], input="")
    assert result.exit_code == 1 and "Aborted" in result.output
    assert hint in result.output and "--demo" in result.output
    assert not target.exists()
    assert hint in " ".join(build_onboarding_steps(report))


@pytest.mark.parametrize(("command", "args"), [
    ("/old/bin/chatvault-mcp", ["mcp", "--transport", "stdio"]),
    ("wechat-mcp", ["mcp"]),
    (r"C:\Old Tools\popcornnn-chatvault-mcp.exe", ["mcp"]),
    ("popcornnn-wechat-mcp", ["mcp"]),
    ("uv", ["tool", "run", "popcornnn-chatvault-mcp", "mcp"]),
    ("uv", ["run", "chatvault-mcp", "mcp"]),
    ("pipx", ["run", "--spec", "popcornnn-wechat-mcp", "wechat-mcp", "mcp"]),
    ("/old/python3.12", ["-m", "chatvault_mcp.cli", "mcp"]),
    ("python.exe", ["-m", "wechat_mcp.cli", "mcp"]),
    ("uvx", ["--from", "popcornnn-chatvault-mcp@0.9.0", "mcp"]),
    ("uvx", ["--from", "popcornnn-chatvault-mcp@0.9.0"]),
    ("/old/uvx", ["--from", "popcornnn-chatvault-mcp", "mcp"]),
    (r"C:\Tools\uvx.exe", ["--from", "popcornnn-wechat-mcp==0.9.0", "mcp"]),
])
def test_update_090_server_preserves_user_fields_and_backup(tmp_path, monkeypatch, command, args):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.setup_wizard.resolve_cli_command", lambda **kw: "/new/bin/chatvault-mcp")
    target = tmp_path / "client.json"
    extra = {"env": {"CUSTOM": "private-value"}, "disabled": True, "timeout": 12, "transport": "stdio"}
    previous = {"command": command, "args": args, **extra}
    original = json.dumps({"mcpServers": {"wechat": previous}, "title": "保留中文"}, ensure_ascii=False).encode()
    target.write_bytes(original)
    runner = CliRunner()
    flags = ["setup", "--client", "cursor", "--write", "--config-path", str(target), "--read-only", "--transport", "stdio"]
    result = runner.invoke(main, flags)
    assert result.exit_code == 0
    assert "command" in result.output and "args" in result.output
    assert "private-value" not in result.output
    assert (tmp_path / "client.json.bak").read_bytes() == original
    saved = target.read_text(encoding="utf-8")
    assert "保留中文" in saved
    assert json.loads(saved)["mcpServers"]["wechat"] == {
        "command": "/new/bin/chatvault-mcp", "args": ["mcp", "--transport", "stdio", "--read-only"], **extra,
    }
    repeat = runner.invoke(main, [*flags, "--json"])
    assert repeat.exit_code == 0
    assert json.loads(repeat.output)["backup_path"] is None and "private-value" not in repeat.output
    assert not (tmp_path / "client.json.bak.1").exists()


def test_update_only_args_openclaw(tmp_path):
    target = tmp_path / "client.json"
    write_client_config("openclaw", config_path=target, command="chatvault-mcp")
    res = write_client_config("openclaw", config_path=target, command="chatvault-mcp", core_only=True)
    assert res["changed_fields"] == ["args"]
    assert "--core-only" in json.loads(target.read_text(encoding="utf-8"))["mcp"]["servers"]["wechat"]["args"]


@pytest.mark.parametrize(("command", "args"), [
    ("npx", ["-y", "@thirdparty/wechat-mcp"]),
    ("docker", ["run", "ghcr.io/other/wechat-mcp"]),
    ("python3", ["other.py", "--workdir", "/tmp/chatvault-mcp"]),
    ("node", ["index.js", "/srv/wechat-mcp"]),
    ("wrapper", [r"C:\Tools\WECHAT-MCP.EXE", "mcp"]),
    ("wrapper", ["/old/bin/popcornnn-chatvault-mcp", "mcp"]),
    ("uvx", ["--from", "other", "chatvault-mcp", "mcp"]),
    ("uvx", ["--from", "popcornnn-chatvault-mcp", "other", "mcp"]),
    ("uv", ["run", "other", "--from", "popcornnn-wechat-mcp", "mcp"]),
    ("pipx", ["run", "other", "wechat-mcp"]),
    ("python3", ["-m", "other", "chatvault-mcp"]),
])
def test_unrelated_launcher_argument_never_authorizes_update(tmp_path, command, args):
    from chatvault_mcp.setup_wizard import _is_chatvault_server

    target = tmp_path / "client.json"
    entry = {"command": command, "args": args}
    assert not _is_chatvault_server(entry)
    original = json.dumps({"mcpServers": {"wechat": entry}}).encode()
    target.write_bytes(original)
    with pytest.raises(ValueError, match="another configuration"):
        write_client_config("cursor", config_path=target)
    assert target.read_bytes() == original and not (tmp_path / "client.json.bak").exists()


def _existing_client(tmp_path, args, command="chatvault-mcp"):
    target = tmp_path / "client.json"
    entry = {"command": command, "args": args, "env": {"CUSTOM": "keep"}}
    target.write_text(json.dumps({"mcpServers": {"wechat": entry}}), encoding="utf-8")
    return target


@pytest.mark.parametrize("interactive", [True, False])
def test_setup_preserves_unmentioned_restrictions(tmp_path, monkeypatch, interactive):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: {"checks": []})
    args = ["mcp", "--transport", "stdio", "--read-only", "--toolsets", "minimal", "--config", "source"]
    target = _existing_client(tmp_path, args, "/old/chatvault-mcp")
    flags = ["-i"] if interactive else ["--client", "cursor", "--write"]
    result = CliRunner().invoke(main, ["setup", "--config-path", str(target), *flags], input="cursor\ny\ny\nn\n")
    assert result.exit_code == 0
    saved = json.loads(target.read_bytes())["mcpServers"]["wechat"]
    assert saved["args"] == args + (["--core-only"] if interactive else [])
    assert saved["env"] == {"CUSTOM": "keep"}


def test_passthrough_every_mcp_option_without_reordering(tmp_path):
    from chatvault_mcp.cli import mcp

    # Check all declared spellings without running a server or touching any configured resources.
    for option in mcp.params:
        for flag in option.opts + option.secondary_opts:
            value = {"toolsets": "minimal", "transport": "stdio"}.get(option.name, "value")
            args = ["mcp", flag, *([] if option.is_flag else [value])]
            target = _existing_client(tmp_path, args, "wechat-mcp")
            write_client_config("cursor", config_path=target, command="chatvault-mcp")
            assert json.loads(target.read_bytes())["mcpServers"]["wechat"]["args"] == args


def test_write_print_includes_preserved_options_without_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    args = ["mcp", "--read-only", "--toolsets", "minimal"]
    target = _existing_client(tmp_path, args)
    result = CliRunner().invoke(main, ["setup", "--client", "cursor", "--write", "--print", "--config-path", str(target)])
    assert result.exit_code == 0
    printed = json.loads(result.output)["mcpServers"]["wechat"]
    assert "env" not in printed and printed["args"] == args
    assert printed["args"] == json.loads(target.read_bytes())["mcpServers"]["wechat"]["args"]


def test_launcher_migration_keeps_options_and_replaces_only_explicit_values(tmp_path):
    args = ["--from", "popcornnn-chatvault-mcp@0.9.0", "chatvault-mcp", "mcp",
            "--read-only", "--toolsets=all", "-c", "old", "--spotlighting-mode", "delimited"]
    target = _existing_client(tmp_path, args, "uvx")
    source = tmp_path / "new"
    write_client_config("cursor", config_path=target, command="chatvault-mcp", config_file=str(source), toolsets="minimal")
    saved = json.loads(target.read_bytes())["mcpServers"]["wechat"]["args"]
    assert saved == ["mcp", "--read-only", "--toolsets", "minimal", "--config", str(source),
                     "--spotlighting-mode", "delimited"]


@pytest.mark.parametrize(("flags", "loss"), [
    (["--toolsets", "triage"], "--toolsets"),
    (["--no-read-only"], "--read-only"),
    (["--no-core-only"], "--core-only"),
    (["--transport", "streamable-http"], "--read-only"),
])
def test_expanding_scope_requires_replace_and_names_lost_restriction(tmp_path, monkeypatch, flags, loss):
    monkeypatch.setenv("HOME", str(tmp_path))
    args = ["mcp", "--read-only", "--toolsets=minimal", "--core-only", "-c", "source"]
    target = _existing_client(tmp_path, args)
    original = target.read_bytes()
    cmd = ["setup", "--client", "cursor", "--write", "--config-path", str(target), *flags]
    runner = CliRunner()
    blocked = runner.invoke(main, cmd)
    assert blocked.exit_code == 1 and loss in blocked.output and "--replace" in blocked.output
    assert target.read_bytes() == original and not (tmp_path / "client.json.bak").exists()
    allowed = runner.invoke(main, [*cmd, "--replace"])
    assert allowed.exit_code == 0 and (tmp_path / "client.json.bak").read_bytes() == original
    assert loss in allowed.output
    saved = json.loads(target.read_bytes())["mcpServers"]["wechat"]
    if "--transport" in flags:
        assert "url" in saved and "args" not in saved
    else:
        assert "source" in saved["args"]
        if loss == "--toolsets":
            assert "triage" in saved["args"] and "--read-only" in saved["args"]
        else:
            assert loss not in saved["args"] and "--toolsets=minimal" in saved["args"]


@pytest.mark.parametrize("approve", [False, True])
def test_interactive_scope_expansion_needs_confirmation(tmp_path, monkeypatch, approve):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: {"checks": []})
    target = _existing_client(tmp_path, ["mcp", "--read-only", "--toolsets", "minimal"])
    original = target.read_bytes()
    result = CliRunner().invoke(
        main, ["setup", "-i", "--config-path", str(target), "--toolsets", "all"],
        input="cursor\ny\ny\n" + ("y" if approve else "n") + "\nn\n",
    )
    assert result.exit_code == 0 and "--toolsets" in result.output
    if approve:
        saved = json.loads(target.read_bytes())["mcpServers"]["wechat"]["args"]
        assert "all" in saved and "--read-only" in saved
    else:
        assert target.read_bytes() == original


@pytest.mark.parametrize(("previous", "requested", "expected", "lost"), [
    (["--connection-profile", "p", "--companion", "c", "--media-tools", "--read-only"], {"toolsets": "minimal"},
     ["--read-only", "--toolsets", "minimal"], ["--connection-profile", "--companion", "--media-tools"]),
    (["--connection-profile", "p"], {"config_file": "SOURCE"}, ["--config", "SOURCE"], ["--connection-profile"]),
    (["--transport", "sse", "--http-token-file", "t"], {"transport": "stdio"},
     ["--transport", "stdio"], ["--http-token-file"]),
    (["--transport", "sse", "--insecure-no-auth"], {"transport": "stdio"},
     ["--transport", "stdio"], ["--insecure-no-auth"]),
    (["--demo", "--demo-dir", "d", "--core-only"], {"config_file": "SOURCE"},
     ["--core-only", "--config", "SOURCE"], ["--demo", "--demo-dir"]),
])
def test_incompatible_old_options_need_replace_and_never_mix(tmp_path, previous, requested, expected, lost):
    source = str(tmp_path / "source")
    requested = {key: source if value == "SOURCE" else value for key, value in requested.items()}
    target = _existing_client(tmp_path, ["mcp", *previous])
    original = target.read_bytes()
    with pytest.raises(ValueError) as refused:
        write_client_config("cursor", config_path=target, **requested)
    assert target.read_bytes() == original
    assert all(flag in str(refused.value) for flag in lost)

    result = write_client_config("cursor", config_path=target, replace=True, **requested)
    assert result["removed_restrictions_or_options"] == lost
    saved = json.loads(target.read_bytes())["mcpServers"]["wechat"]["args"]
    assert saved == ["mcp", *(source if token == "SOURCE" else token for token in expected)]


def test_custom_demo_entry_drops_unused_live_source(tmp_path):
    target = tmp_path / "client.json"
    target.write_text(json.dumps({"mcpServers": {"wechat-demo": {
        "command": "chatvault-mcp", "args": ["mcp", "--config", "live"]}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="--config"):
        write_client_config("cursor", config_path=target, demo=True)
    write_client_config("cursor", config_path=target, demo=True, replace=True)
    saved = json.loads(target.read_bytes())["mcpServers"]["wechat-demo"]["args"]
    assert "--demo" in saved and "--config" not in saved


def test_unknown_option_is_never_silently_removed(tmp_path):
    target = _existing_client(tmp_path, ["mcp", "--future-mode", "value", "--read-only"])
    original = target.read_bytes()
    with pytest.raises(ValueError, match="--replace"):
        write_client_config("cursor", config_path=target)
    assert target.read_bytes() == original


def test_client_merge_does_not_escape_sibling_chinese(tmp_path):
    target = tmp_path / "client.json"
    target.write_text('{"mcpServers":{"其他工具":{"command":"other"}}}', encoding="utf-8")
    write_client_config("cursor", config_path=target)
    assert "其他工具" in target.read_text(encoding="utf-8")


@pytest.mark.parametrize("command", ["other", "not-chatvault-mcp", "uvx"])
def test_foreign_server_requires_explicit_replace(tmp_path, monkeypatch, command):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "client.json"
    old = {
        "command": command,
        "args": ["--from", "popcornnn-chatvault-mcp-other", "--cache=/tmp/chatvault-mcp"],
        "env": {"CUSTOM": "private-value"},
    }
    original = json.dumps({"mcpServers": {"wechat": old, "other": {}}}).encode()
    target.write_bytes(original)
    flags = ["setup", "--client", "cursor", "--write", "--config-path", str(target)]
    runner = CliRunner()
    conflict = runner.invoke(main, flags)
    assert conflict.exit_code == 1
    assert str(target) in conflict.output and command in conflict.output and "--replace" in conflict.output
    assert target.read_bytes() == original and not (tmp_path / "client.json.bak").exists()
    error = runner.invoke(main, [*flags, "--json"])
    assert error.exit_code == 1 and "--replace" in json.loads(error.output)["error"]
    assert "private-value" not in error.output
    replaced = runner.invoke(main, [*flags, "--replace", "--json"])
    assert replaced.exit_code == 0
    assert Path(json.loads(replaced.output)["backup_path"]).read_bytes() == original
    saved = json.loads(target.read_bytes())["mcpServers"]
    assert "other" in saved and "env" not in saved["wechat"]


@pytest.mark.parametrize("approve", [False, True])
def test_interactive_foreign_server_shows_changes_and_continues(tmp_path, monkeypatch, approve):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: {"checks": []})
    target = tmp_path / "client.json"
    original = b'{"mcpServers":{"wechat":{"command":"unrelated","env":{"CUSTOM":"private-value"}}}}'
    target.write_bytes(original)
    result = CliRunner().invoke(
        main, ["setup", "-i", "--config-path", str(target)],
        input="cursor\ny\ny\n" + ("y" if approve else "n") + "\nn\n",
    )
    assert result.exit_code == 0
    assert "unrelated" in result.output and "command" in result.output and "args" in result.output
    assert "private-value" not in result.output and "optional localhost outbound" in result.output
    if approve:
        assert target.read_bytes() != original
        assert (tmp_path / "client.json.bak").read_bytes() == original
    else:
        assert '"mcpServers"' in result.output and target.read_bytes() == original
        assert not (tmp_path / "client.json.bak").exists()


def test_interactive_approval_does_not_cover_concurrent_edit(tmp_path, monkeypatch):
    import click

    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "client.json"
    target.write_bytes(b'{"mcpServers":{"wechat-demo":{"command":"first"}}}')
    updated = b'{"mcpServers":{"wechat-demo":{"command":"second"}}}'
    confirm = click.confirm

    def edit_during_review(prompt, **kwargs):
        if prompt.startswith("Replace") and target.read_bytes() != updated:
            target.write_bytes(updated)
        return confirm(prompt, **kwargs)

    monkeypatch.setattr(click, "confirm", edit_during_review)
    result = CliRunner().invoke(
        main, ["setup", "-i", "--demo", "--config-path", str(target)], input="cursor\ny\ny\ny\nn\n",
    )
    assert result.exit_code == 0
    assert "first" in result.output and "second" in result.output
    assert target.read_bytes() == updated


def test_client_lock_covers_read_and_both_writes(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from chatvault_mcp import setup_wizard as wizard
    from chatvault_mcp.private_files import cross_process_file_lock, private_output

    target = tmp_path / "client.json"
    target.write_bytes(b"{}")
    events = []
    read_bytes = Path.read_bytes

    @contextmanager
    def locked(path):
        assert path == target
        with cross_process_file_lock(path):
            events.append("lock")
            yield
            events.append("unlock")

    def read(path):
        if path == target:
            events.append("read")
        return read_bytes(path)

    def write(path, *args, **kwargs):
        events.append("write" if path == target else "backup")
        return private_output(path, *args, **kwargs)

    monkeypatch.setattr(wizard, "cross_process_file_lock", locked, raising=False)
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(wizard, "private_output", write)
    write_client_config("cursor", config_path=target)
    assert events == ["lock", "read", "backup", "write", "unlock"]


def test_backup_race_retries_exclusive_creation(tmp_path, monkeypatch):
    from chatvault_mcp.private_files import private_output

    target = tmp_path / "client.json"
    target.write_bytes(b"{}")
    first = tmp_path / "client.json.bak"

    def race(path, *args, **kwargs):
        if path == first:
            first.write_bytes(b"other writer")
        return private_output(path, *args, **kwargs)

    monkeypatch.setattr("chatvault_mcp.setup_wizard.private_output", race)
    result = write_client_config("cursor", config_path=target)
    assert first.read_bytes() == b"other writer"
    assert Path(result["backup_path"]).read_bytes() == b"{}"


@pytest.mark.parametrize("args", [[], ["--client", "invalid"], ["--client", "codex"]])
def test_write_cli_errors_are_json(tmp_path, monkeypatch, args):
    monkeypatch.setenv("HOME", str(tmp_path))
    result = CliRunner().invoke(main, ["setup", "--write", "--json", *args])
    assert result.exit_code != 0 and json.loads(result.output)["error"]


def test_write_jsonc_explains_comments(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "client.json"
    original = b'{ // comment\n "mcpServers": {} }'
    target.write_bytes(original)
    corrupt = CliRunner().invoke(main, ["setup", "--write", "--json", "--config-path", str(target), "--client", "cursor"])
    assert corrupt.exit_code == 1 and "comments" in json.loads(corrupt.output)["error"]
    assert target.read_bytes() == original


def test_write_file_exists_is_not_permission_error(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    def collision(*args, **kwargs):
        raise FileExistsError()

    monkeypatch.setattr("chatvault_mcp.setup_wizard.write_client_config", collision)
    error = CliRunner().invoke(main, ["setup", "--write", "--json", "--client", "cursor"])
    message = json.loads(error.output)["error"].lower()
    assert error.exit_code == 1 and "retry" in message and "permission" not in message


@pytest.mark.parametrize("verify", [False, True])
def test_demo_schema_keeps_all_recommendation_and_doctor_fields(tmp_path, monkeypatch, verify):
    from chatvault_mcp import __version__
    from chatvault_mcp.setup_wizard import recommend_onboarding_path

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("chatvault_mcp.doctor.run_doctor", lambda **kw: pytest.fail("live doctor"))
    args = ["setup", "--demo", "--json"] + (["--verify"] if verify else [])
    result = CliRunner().invoke(main, args)
    assert result.exit_code == (1 if verify else 0)
    data = json.loads(result.output)
    rec = data["recommendation"]
    assert rec.keys() == recommend_onboarding_path({}).keys()
    assert rec["wechat_version"] is None and not rec["key_commands"] and not rec["outbound_commands"]
    if verify:
        doctor = data["doctor"]
        assert doctor["schema"] == "wechat.core.doctor.v1" and doctor["version"] == __version__
        assert doctor["counts"] == {"ok": 0, "warn": 0, "fail": 0, "info": 0}
        assert doctor["checks"] == []

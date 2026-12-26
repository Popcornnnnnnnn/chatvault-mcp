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

"""Unit tests for read-only wechat-mcp doctor diagnostics and secret redaction."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

from click.testing import CliRunner
import pytest

from tests.conftest import create_empty_sqlite_db_with_reserve
from chatvault_mcp.cli import main
from chatvault_mcp.crypto.decrypt import PAGE_SZ, derive_mac_key, encrypt_page
from chatvault_mcp.crypto.passphrase_keys import derive_db_key_from_passphrase
from chatvault_mcp.db import media_crypto
from chatvault_mcp.db.multimodal_index import INDEX_FILENAME
from chatvault_mcp.doctor import _derive_image_keys, format_doctor_report, run_doctor


def test_derive_image_keys_separates_logged_out_from_missing_samples(tmp_path: Path):
    """A logged-out container (cleared kvcomm UIN) must not be reported as a bare not_found."""
    docs = tmp_path / "Documents"
    base = docs / "xwechat_files" / "wxid_test"
    attach = base / "msg" / "attach"
    attach.mkdir(parents=True)

    assert _derive_image_keys(None, None) == (None, "not_found")
    assert _derive_image_keys(base, "wxid_test") == (None, "no_v2_samples")

    (attach / "s.dat").write_bytes(media_crypto.V2_MAGIC + b"\x00" * 256)
    assert _derive_image_keys(base, "wxid_test") == (None, "account_not_logged_in")

    kv = docs / "app_data" / "net" / "kvcomm"
    kv.mkdir(parents=True)
    (kv / "key_778899_0.statistic").write_bytes(b"\x00")
    assert _derive_image_keys(base, "wxid_test") == (None, "not_found")


def test_doctor_cold_start_read_only_and_redacts_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """doctor never creates missing files and never echoes secrets, keys, or raw wxids."""
    home = tmp_path / "home"
    cfg_dir = home / ".config" / "chatvault-mcp"
    dec_dir = home / ".local" / "share" / "chatvault-mcp" / "decrypted"
    cfg_dir.mkdir(parents=True)
    (dec_dir / "message").mkdir(parents=True)
    (dec_dir / "message" / "message_0.db").write_bytes(b"SQLite format 3\x00")

    secret_db_key = "deadbeef" * 8
    secret_img_key = "cafebabe" * 2
    secret_send_tok = "super-secret-send-token-123"
    secret_wxid = "wxid_test_account99"

    keys_file = cfg_dir / "keys.json"
    keys_file.write_text(
        json.dumps({"message/message_0.db": {"enc_key": secret_db_key}, "_image_aes_key": secret_img_key}),
        encoding="utf-8",
    )
    keys_file.chmod(0o644)  # Deliberately wide permissions to verify warn check

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("WECHAT_DECRYPTED_DIR", str(dec_dir))
    monkeypatch.setenv("WECHAT_KEYS_FILE", str(keys_file))
    monkeypatch.setenv("WECHAT_WXID", secret_wxid)
    monkeypatch.setenv("WECHAT_SEND_API", "http://127.0.0.1:58080/send_private_msg")
    monkeypatch.setenv("WECHAT_SEND_TOKEN", secret_send_tok)
    monkeypatch.setattr("chatvault_mcp.doctor.discover_accounts", lambda: [])

    report = run_doctor(wechat_app_path=tmp_path / "MissingWeChat.app")
    text = format_doctor_report(report)
    serialized = json.dumps(report, ensure_ascii=False) + "\n" + text

    assert report["schema"] == "wechat.core.doctor.v1"
    for forbidden in (secret_db_key, secret_img_key, secret_send_tok, secret_wxid):
        assert forbidden not in serialized

    by_id = {c["id"]: c for c in report["checks"]}
    if sys.platform != "win32":
        assert by_id["keys_file"]["status"] == "warn"
        assert "0o644" in by_id["keys_file"]["summary"]
    assert by_id["keys_file"]["details"]["image_keys_available"] is True
    assert by_id["decrypted_snapshots"]["status"] == "ok"
    assert by_id["outbound_send"]["details"]["configured"] is True

    # Must never create recall or multimodal SQLite files during doctor
    assert not (dec_dir / "recall-archive.sqlite").exists()
    assert not (dec_dir / INDEX_FILENAME).exists()


def test_doctor_cli_json_and_strict_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CLI `chatvault-mcp doctor --json` and `--strict` honor fail status."""
    monkeypatch.setattr(
        "chatvault_mcp.doctor.run_doctor",
        lambda config_file=None, db_dir=None: {
            "schema": "wechat.core.doctor.v1",
            "version": "0.2.0",
            "overall": "fail",
            "counts": {"ok": 5, "warn": 2, "fail": 1, "info": 0},
            "checks": [
                {"id": "full_disk_access", "title": "Full Disk Access", "status": "fail", "summary": "Denied"}
            ],
        },
    )
    runner = CliRunner()
    res_json = runner.invoke(main, ["doctor", "--json"])
    assert res_json.exit_code == 0
    assert json.loads(res_json.output)["overall"] == "fail"

    res_strict = runner.invoke(main, ["doctor", "--strict"])
    assert res_strict.exit_code == 1
    assert "[FAIL]" in res_strict.output


def test_doctor_sip_unknown_and_relaxed_wording(monkeypatch: pytest.MonkeyPatch):
    """Unknown csrutil/DevToolsSecurity never claims ok, and custom SIP keeps enabled wording."""
    import subprocess
    from chatvault_mcp.doctor import _check_sip_and_lldb

    monkeypatch.setattr("chatvault_mcp.doctor.sys.platform", "darwin")
    monkeypatch.setattr("chatvault_mcp.doctor.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("chatvault_mcp.doctor.Path.is_file", lambda _self: True)

    # Empty output -> info "Could not determine", not ok
    monkeypatch.setattr(
        "chatvault_mcp.doctor.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr=""),
    )
    chk_unknown = _check_sip_and_lldb()
    assert chk_unknown["status"] == "info"
    assert "Could not determine" in chk_unknown["summary"]

    # Custom Configuration (SIP enabled + Debugging Restrictions disabled)
    def _fake_run(cmd, **_kw):
        if "csrutil" in str(cmd[0]):
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "System Integrity Protection status: enabled (Custom Configuration).\n\n"
                    "Configuration:\n\tDebugging Restrictions: disabled\n"
                ),
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="Developer mode is currently enabled.\n", stderr="")

    monkeypatch.setattr("chatvault_mcp.doctor.subprocess.run", _fake_run)
    chk_relaxed = _check_sip_and_lldb()
    assert chk_relaxed["status"] == "ok"
    assert chk_relaxed["details"]["sip_enabled"] is True
    assert chk_relaxed["details"]["sip_debugging_relaxed"] is True
    assert "enabled (debugging relaxed)" in chk_relaxed["summary"]


def test_doctor_skips_update_cache_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """doctor never writes update-check.json even under an interactive TTY cache dir."""
    import io
    from chatvault_mcp import update

    class _TTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    assert update.should_check_updates("doctor", env={}, stderr=_TTY()) is False

    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("WECHAT_MCP_CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(
        "chatvault_mcp.doctor.run_doctor",
        lambda config_file=None, db_dir=None: {
            "schema": "wechat.core.doctor.v1",
            "version": "0.2.0",
            "overall": "ok",
            "counts": {"ok": 1, "warn": 0, "fail": 0, "info": 0},
            "checks": [],
        },
    )
    res = CliRunner().invoke(main, ["doctor", "--json"])
    assert res.exit_code == 0
    assert not (cache_dir / "update-check.json").exists()


def test_doctor_fda_ignores_decrypted_db_dir_and_warns_on_empty_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Passing --db-dir pointing to decrypted snapshots never falsifies Full Disk Access."""
    from chatvault_mcp.config import Config
    from chatvault_mcp.doctor import _check_full_disk_access

    monkeypatch.setattr("chatvault_mcp.doctor.sys.platform", "darwin")
    home = tmp_path / "home"
    dec_dir = tmp_path / "decrypted"
    dec_dir.mkdir(parents=True)
    cfg = Config(
        db_dir=dec_dir,
        wechat_base_dir=tmp_path,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=dec_dir,
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid="wxid_test_dec",
    )

    # Absent container -> warn, not ok
    monkeypatch.setattr("chatvault_mcp.doctor.discover_accounts", lambda: [])
    chk_missing = _check_full_disk_access(home, cfg)
    assert chk_missing["status"] == "warn"
    assert chk_missing["details"]["readable"] is False

    # Readable empty container with 0 accounts -> warn, not ok
    container = home / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
    container.mkdir(parents=True)
    chk_empty = _check_full_disk_access(home, cfg)
    assert chk_empty["status"] == "warn"
    assert chk_empty["details"]["account_count"] == 0


def test_doctor_invalid_config_and_offline_keys_without_keys_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Missing/corrupt --config produces a failing check; missing keys.json still reports derivable V2 keys."""
    import hashlib
    import struct
    from Crypto.Cipher import AES
    from chatvault_mcp.db import media_crypto

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("chatvault_mcp.doctor.discover_accounts", lambda: [])

    missing_cfg = tmp_path / "missing.json"
    rep_missing = run_doctor(config_file=str(missing_cfg), wechat_app_path=tmp_path / "NoApp.app")
    assert rep_missing["overall"] == "fail"
    by_id = {c["id"]: c for c in rep_missing["checks"]}
    assert by_id["config_file"]["status"] == "fail"
    assert by_id["config_file"]["details"]["exists"] is False

    corrupt_cfg = tmp_path / "bad.json"
    corrupt_cfg.write_text("{not-valid-json", encoding="utf-8")
    res_strict = CliRunner().invoke(main, ["doctor", "--strict", "--config", str(corrupt_cfg)])
    assert res_strict.exit_code == 1
    assert "Config File" in res_strict.output

    # Without keys.json, offline kvcomm + V2 sample derivation is still detected
    docs_root = tmp_path / "Documents"
    kv_dir = docs_root / "app_data" / "net" / "kvcomm"
    kv_dir.mkdir(parents=True)
    uin = "778899"
    wxid = "wxid_test_nolldb"
    acct_dir = docs_root / "xwechat_files" / wxid
    db_dir = acct_dir / "db_storage"
    (acct_dir / "msg" / "attach").mkdir(parents=True)
    db_dir.mkdir(parents=True)
    (kv_dir / f"key_{uin}_0.statistic").write_bytes(b"\x00")
    aes_hex = hashlib.md5(f"{uin}{wxid}".encode("utf-8")).hexdigest()[:16]
    plain_head = b"\xff\xd8\xff\xe0\x00\x10JFIF" + (b"\x11" * 1014)
    enc_head = AES.new(aes_hex.encode("latin-1"), AES.MODE_ECB).encrypt(plain_head + (b"\x10" * 16))
    (acct_dir / "msg" / "attach" / "s.dat").write_bytes(
        media_crypto.V2_MAGIC + struct.pack("<II", 1024, 0) + b"\x01" + enc_head + b"\xff\xd9"
    )
    rep_no_keys = run_doctor(db_dir=str(db_dir), wechat_app_path=tmp_path / "NoApp.app")
    kf = {c["id"]: c for c in rep_no_keys["checks"]}["keys_file"]
    assert kf["status"] == "warn"
    assert kf["details"]["image_keys_available"] is True
    assert kf["details"]["image_key_source"] == "derivable_offline"

    # Valid JSON config with wrong field types must fail cleanly instead of crashing
    typed_bad_cfg = tmp_path / "typed_bad.json"
    typed_bad_cfg.write_text(json.dumps({"keys_file": 123, "decrypted_dir": 456}), encoding="utf-8")
    rep_typed_bad = run_doctor(config_file=str(typed_bad_cfg), wechat_app_path=tmp_path / "NoApp.app")
    assert rep_typed_bad["overall"] == "fail"
    assert {c["id"]: c for c in rep_typed_bad["checks"]}["config_file"]["status"] == "fail"

    # Default ~/.config/chatvault-mcp/config.json with invalid types also fails cleanly when --config is omitted
    default_cfg_dir = home / ".config" / "chatvault-mcp"
    default_cfg_dir.mkdir(parents=True, exist_ok=True)
    (default_cfg_dir / "config.json").write_text(json.dumps({"keys_file": 999}), encoding="utf-8")
    rep_default_bad = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    assert rep_default_bad["overall"] == "fail"
    assert {c["id"]: c for c in rep_default_bad["checks"]}["config_file"]["status"] == "fail"


def _make_encrypted_sqlite(db_path: Path, passphrase: bytes, salt: bytes, sql: str) -> bytes:
    plain_path = db_path.with_suffix(".plain.tmp")
    create_empty_sqlite_db_with_reserve(plain_path)
    conn = sqlite3.connect(plain_path)
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()
    enc_key = derive_db_key_from_passphrase(passphrase, salt)
    mac_key = derive_mac_key(enc_key, salt)
    plain_bytes = plain_path.read_bytes()
    plain_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with db_path.open("wb") as fout:
        for pgno in range(1, (len(plain_bytes) // PAGE_SZ) + 1):
            page = plain_bytes[(pgno - 1) * PAGE_SZ : pgno * PAGE_SZ]
            fout.write(encrypt_page(enc_key, mac_key, page, pgno, salt=salt if pgno == 1 else None))
    return enc_key


def test_doctor_verifies_per_db_page1_hmac_pass_and_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """doctor performs fast read-only Page 1 HMAC checks across keyed DBs and flags mismatches cleanly."""
    home = tmp_path / "home"
    cfg_dir = home / ".config" / "chatvault-mcp"
    dec_dir = home / ".local" / "share" / "chatvault-mcp" / "decrypted"
    db_dir = home / "db_storage"
    cfg_dir.mkdir(parents=True)
    dec_dir.mkdir(parents=True)

    passphrase = bytes(range(10, 42))
    k_sess = _make_encrypted_sqlite(
        db_dir / "session" / "session.db",
        passphrase,
        b"S" * 16,
        "CREATE TABLE SessionTable(id INT);",
    )
    k_msg = _make_encrypted_sqlite(
        db_dir / "message" / "message_0.db",
        passphrase,
        b"M" * 16,
        "CREATE TABLE MSG(id INT);",
    )
    # Plaintext DB in db_dir must be ignored cleanly during encrypted HMAC checks
    plain_extra = db_dir / "auxiliary" / "plain.db"
    plain_extra.parent.mkdir(parents=True)
    plain_extra.write_bytes(b"SQLite format 3\x00" + b"\x00" * (PAGE_SZ - 16))

    keys_file = cfg_dir / "keys.json"
    keys_file.write_text(
        json.dumps(
            {
                "session/session.db": {"enc_key": k_sess.hex()},
                "message/message_0.db": {"enc_key": k_msg.hex()},
                "auxiliary/plain.db": {"enc_key": k_sess.hex()},
                "_image_aes_key": "0123456789abcdef0123456789abcdef",
            }
        ),
        encoding="utf-8",
    )
    keys_file.chmod(0o600)
    pp_file = cfg_dir / "passphrase.key"
    pp_file.write_text(f"{passphrase.hex()}\n", encoding="utf-8")
    pp_file.chmod(0o600)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("WECHAT_MCP_DISABLE_KEYCHAIN", "1")
    monkeypatch.delenv("WECHAT_PASSPHRASE_FILE", raising=False)
    monkeypatch.setenv("WECHAT_DB_DIR", str(db_dir))
    monkeypatch.setenv("WECHAT_KEYS_FILE", str(keys_file))
    monkeypatch.setenv("WECHAT_DECRYPTED_DIR", str(dec_dir))
    monkeypatch.setenv("WECHAT_WXID", "wxid_test_hmac")
    monkeypatch.setattr("chatvault_mcp.doctor.discover_accounts", lambda: [])

    rep_ok = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    kf_ok = {c["id"]: c for c in rep_ok["checks"]}["keys_file"]
    assert kf_ok["status"] == "ok"
    assert kf_ok["details"]["checked_db_count"] == 2
    assert kf_ok["details"]["verified_db_count"] == 2
    assert kf_ok["details"]["mismatched_dbs"] == []
    assert kf_ok["details"]["passphrase_saved"] is True
    assert "2/2 HMAC verified" in kf_ok["summary"]
    assert "passphrase auto-heal: ready" in kf_ok["summary"]
    assert k_sess.hex() not in json.dumps(rep_ok)
    assert passphrase.hex() not in json.dumps(rep_ok)

    # Simulate salt rotation on message_0.db without updating keys.json
    _make_encrypted_sqlite(
        db_dir / "message" / "message_0.db",
        passphrase,
        b"R" * 16,
        "CREATE TABLE MSG(id INT);",
    )
    rep_bad = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    kf_bad = {c["id"]: c for c in rep_bad["checks"]}["keys_file"]
    assert kf_bad["status"] == "fail"
    assert rep_bad["overall"] == "fail"
    assert kf_bad["details"]["checked_db_count"] == 2
    assert kf_bad["details"]["verified_db_count"] == 1
    assert kf_bad["details"]["mismatched_dbs"] == ["message/message_0.db"]
    assert "message/message_0.db" in kf_bad["summary"]
    assert "chatvault-mcp keys" in (kf_bad.get("hint") or "")
    assert k_msg.hex() not in json.dumps(rep_bad)
    assert passphrase.hex() not in json.dumps(rep_bad)

    # Embedded NUL byte in keys.json rel_path must not crash run_doctor (P2-11)
    keys_file.write_text(
        json.dumps(
            {
                "session/session.db": {"enc_key": k_sess.hex()},
                "bad\x00path.db": {"enc_key": k_msg.hex()},
            }
        ),
        encoding="utf-8",
    )
    rep_nul = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    kf_nul = {c["id"]: c for c in rep_nul["checks"]}["keys_file"]
    assert kf_nul["status"] == "ok"
    assert kf_nul["details"]["checked_db_count"] == 1
    assert kf_nul["details"]["verified_db_count"] == 1


def test_media_decoder_install_hints_use_published_package_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Doctor media_decoders hints and decode_silk_to_wav error cite popcornnn-chatvault-mcp[media]."""
    from chatvault_mcp.doctor import _check_media_decoders

    class _FakeBackend:
        def __init__(self, name: str, avail: bool) -> None:
            self.name = name
            self._avail = avail

        def available(self) -> bool:
            return self._avail

        def reason(self) -> str:
            return "not configured"

    monkeypatch.setattr("chatvault_mcp.doctor.importlib.util.find_spec", lambda name: None)
    monkeypatch.setattr("chatvault_mcp.doctor.find_libopus", lambda: None)
    monkeypatch.setattr(
        "chatvault_mcp.doctor.select_transcriber",
        lambda **_kw: _FakeBackend("none", False),
    )

    monkeypatch.setattr(
        "chatvault_mcp.doctor.select_ocr_backend",
        lambda: _FakeBackend("none", False),
    )
    chk_both_missing = _check_media_decoders(None)
    assert "popcornnn-chatvault-mcp[media]" in (chk_both_missing.get("hint") or "")
    assert "`chatvault-mcp[media]`" not in (chk_both_missing.get("hint") or "")

    monkeypatch.setattr(
        "chatvault_mcp.doctor.select_ocr_backend",
        lambda: _FakeBackend("apple_vision", True),
    )
    chk_pilk_missing = _check_media_decoders(None)
    assert "popcornnn-chatvault-mcp[media]" in (chk_pilk_missing.get("hint") or "")
    assert "`chatvault-mcp[media]`" not in (chk_pilk_missing.get("hint") or "")

    monkeypatch.setattr(media_crypto, "pilk", None)
    with pytest.raises(
        media_crypto.AudioDecoderUnavailableError,
        match=r"popcornnn-chatvault-mcp\[media\]",
    ):
        media_crypto.decode_silk_to_wav(
            b"\x02#!SILK_V3" + (b"\x00" * 32), tmp_path / "out.wav"
        )


def test_probe_window_sharing_non_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    """probe_window_sharing reports unavailable cleanly on non-macOS platforms."""
    from chatvault_mcp.platform.window_sharing import WindowSharingObservation, probe_window_sharing

    monkeypatch.setattr("chatvault_mcp.platform.window_sharing.sys.platform", "linux")
    assert probe_window_sharing(1234) == WindowSharingObservation(
        available=False,
        checked_windows=0,
        unsharable_windows=0,
    )


def test_doctor_window_sharing_check_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """_check_window_sharing maps non-macOS, not-running, hidden, minimized, untrusted, blocked, and sharable states."""
    from chatvault_mcp.doctor import _check_window_sharing
    from chatvault_mcp.platform.window_sharing import WindowSharingObservation

    monkeypatch.setattr("chatvault_mcp.doctor.sys.platform", "linux")
    chk_non_mac = _check_window_sharing(4242)
    assert chk_non_mac["id"] == "window_sharing"
    assert chk_non_mac["title"] == "WeChat Window Sharing"
    assert chk_non_mac["status"] == "info"
    assert chk_non_mac["summary"] == "macOS-only check skipped"

    monkeypatch.setattr("chatvault_mcp.doctor.sys.platform", "darwin")
    chk_not_running = _check_window_sharing(None)
    assert chk_not_running["status"] == "info"
    assert "not running" in chk_not_running["summary"]
    assert chk_not_running["details"] == {"running": False}

    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=False,
            checked_windows=0,
            unsharable_windows=0,
            error="CoreGraphics load failed for wxid_test_secret99",
        ),
    )
    chk_unavail = _check_window_sharing(4242)
    assert chk_unavail["status"] == "info"
    assert "unavailable" in chk_unavail["summary"]
    assert "wxid_test_secret99" not in chk_unavail["summary"]

    # Legacy/minimal observation (ax_checked=False) stays backward-compatible.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
        ),
    )
    chk_none_visible = _check_window_sharing(4242)
    assert chk_none_visible["status"] == "info"
    assert "No visible on-screen WeChat standard window" in chk_none_visible["summary"]
    assert chk_none_visible["details"] == {"checked_windows": 0, "unsharable_windows": 0}

    # Screen locked -> indeterminate info (never concludes no visible window or hidden).
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            screen_locked=True,
            gui_session_available=True,
        ),
    )
    chk_locked = _check_window_sharing(4242)
    assert chk_locked["status"] == "info"
    assert "locked" in chk_locked["summary"].lower()
    assert "database reading" in (chk_locked.get("hint") or "").lower()
    assert chk_locked["details"] == {
        "checked_windows": 0,
        "unsharable_windows": 0,
        "sharing_disabled": None,
        "hidden_from_window_list": None,
        "indeterminate": True,
        "screen_locked": True,
        "gui_session_available": True,
    }

    # No active graphical session -> indeterminate info.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            screen_locked=False,
            gui_session_available=False,
        ),
    )
    chk_no_gui = _check_window_sharing(4242)
    assert chk_no_gui["status"] == "info"
    assert "graphical session" in chk_no_gui["summary"].lower()
    assert chk_no_gui["details"]["indeterminate"] is True
    assert chk_no_gui["details"]["gui_session_available"] is False

    # AXWindows returned non-window entries (e.g. AXApplication) -> indeterminate info.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_indeterminate=True,
        ),
    )
    chk_ax_indet = _check_window_sharing(4242)
    assert chk_ax_indet["status"] == "info"
    assert "Cannot determine" in chk_ax_indet["summary"]
    assert chk_ax_indet["details"] == {
        "checked_windows": 0,
        "unsharable_windows": 0,
        "sharing_disabled": None,
        "hidden_from_window_list": None,
        "indeterminate": True,
        "ax_checked": True,
        "ax_trusted": True,
        "ax_indeterminate": True,
    }

    # Window on another Space (sharable) -> info with sharing_disabled=False.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=1,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=1,
            hidden_from_window_list=False,
            window_on_other_space=True,
        ),
    )
    chk_other_space_ok = _check_window_sharing(4242)
    assert chk_other_space_ok["status"] == "info"
    assert "another Space" in chk_other_space_ok["summary"]
    assert chk_other_space_ok["details"] == {
        "checked_windows": 1,
        "unsharable_windows": 0,
        "sharing_disabled": False,
        "hidden_from_window_list": False,
        "window_on_other_space": True,
        "ax_checked": True,
        "ax_trusted": True,
        "ax_visible_windows": 1,
        "ax_minimized_windows": 0,
    }

    # Window on another Space with kCGWindowSharingState=0 -> warn with sharing_disabled=True.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=1,
            unsharable_windows=1,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=1,
            hidden_from_window_list=False,
            window_on_other_space=True,
        ),
    )
    chk_other_space_blocked = _check_window_sharing(4242)
    assert chk_other_space_blocked["status"] == "warn"
    assert "another Space" in chk_other_space_blocked["summary"]
    assert "NSWindowSharingNone" in chk_other_space_blocked["summary"]
    assert chk_other_space_blocked["details"]["sharing_disabled"] is True
    assert chk_other_space_blocked["details"]["window_on_other_space"] is True
    assert chk_other_space_blocked["details"]["hidden_from_window_list"] is False

    # Hidden from CGWindowList (including OptionAll) but visible via Accessibility.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=1,
            ax_minimized_windows=0,
            hidden_from_window_list=True,
        ),
    )
    chk_hidden = _check_window_sharing(4242)
    assert chk_hidden["status"] == "warn"
    assert "screenshots are unavailable" in chk_hidden["summary"]
    assert "database reading is unaffected" in chk_hidden["summary"]
    assert "database reading" in (chk_hidden.get("hint") or "").lower()
    assert "screenshot" in (chk_hidden.get("hint") or "").lower()
    assert chk_hidden["details"] == {
        "checked_windows": 0,
        "unsharable_windows": 0,
        "sharing_disabled": True,
        "hidden_from_window_list": True,
        "window_on_other_space": False,
        "ax_checked": True,
        "ax_trusted": True,
        "ax_visible_windows": 1,
        "ax_minimized_windows": 0,
    }

    # No Accessibility permission: report indeterminate honestly as info (not warn/fail).
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=False,
        ),
    )
    chk_no_ax = _check_window_sharing(4242)
    assert chk_no_ax["status"] == "info"
    assert "Cannot determine" in chk_no_ax["summary"]
    assert "Accessibility permission" in chk_no_ax["summary"]
    assert "database reading" in (chk_no_ax.get("hint") or "").lower()
    assert chk_no_ax["details"] == {
        "checked_windows": 0,
        "unsharable_windows": 0,
        "sharing_disabled": None,
        "hidden_from_window_list": None,
        "indeterminate": True,
        "ax_checked": True,
        "ax_trusted": False,
    }

    # Accessibility error: report indeterminate honestly as info and redact sensitive strings.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_error="AXWindows query failed for wxid_test_secret99",
        ),
    )
    chk_ax_err = _check_window_sharing(4242)
    assert chk_ax_err["status"] == "info"
    assert "Cannot determine" in chk_ax_err["summary"]
    assert "wxid_test_secret99" not in chk_ax_err["summary"]
    assert chk_ax_err["details"]["indeterminate"] is True

    # Minimized standard window confirmed via Accessibility.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=0,
            ax_minimized_windows=1,
            hidden_from_window_list=False,
        ),
    )
    chk_minimized = _check_window_sharing(4242)
    assert chk_minimized["status"] == "info"
    assert "minimized" in chk_minimized["summary"].lower()
    assert chk_minimized["details"] == {
        "checked_windows": 0,
        "unsharable_windows": 0,
        "hidden_from_window_list": False,
        "ax_checked": True,
        "ax_trusted": True,
        "ax_visible_windows": 0,
        "ax_minimized_windows": 1,
        "ax_app_hidden": False,
    }

    # App hidden via Cmd+H confirmed via Accessibility.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_app_hidden=True,
            hidden_from_window_list=False,
        ),
    )
    chk_app_hidden = _check_window_sharing(4242)
    assert chk_app_hidden["status"] == "info"
    assert "Cmd+H" in chk_app_hidden["summary"]
    assert chk_app_hidden["details"]["ax_app_hidden"] is True
    assert chk_app_hidden["details"]["hidden_from_window_list"] is False

    # Marked unsharable (kCGWindowSharingState=0).
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=2,
            unsharable_windows=1,
        ),
    )
    chk_blocked = _check_window_sharing(4242)
    assert chk_blocked["status"] == "warn"
    assert "1/2" in chk_blocked["summary"]
    assert "NSWindowSharingNone" in chk_blocked["summary"]
    assert "database reading is unaffected" in chk_blocked["summary"]
    assert "截图时隐藏当前窗口" in (chk_blocked.get("hint") or "")
    assert chk_blocked["details"] == {
        "checked_windows": 2,
        "unsharable_windows": 1,
        "sharing_disabled": True,
        "hidden_from_window_list": False,
    }

    # Sharable.
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=2,
            unsharable_windows=0,
        ),
    )
    chk_ok = _check_window_sharing(4242)
    assert chk_ok["status"] == "ok"
    assert chk_ok["details"] == {
        "checked_windows": 2,
        "unsharable_windows": 0,
        "sharing_disabled": False,
        "hidden_from_window_list": False,
    }


def test_doctor_run_wires_window_sharing_after_wechat_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_doctor includes window_sharing right after wechat_app, reuses PID lookup, and never sets overall=fail."""
    from chatvault_mcp.platform.window_sharing import WindowSharingObservation

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr("chatvault_mcp.doctor.sys.platform", "darwin")
    monkeypatch.setattr("chatvault_mcp.doctor.discover_accounts", lambda: [])

    pid_calls = 0

    def _fake_pid() -> int:
        nonlocal pid_calls
        pid_calls += 1
        return 7777

    monkeypatch.setattr("chatvault_mcp.doctor.find_wechat_pid", _fake_pid)
    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda pid: WindowSharingObservation(
            available=True,
            checked_windows=1,
            unsharable_windows=1 if pid == 7777 else 0,
        ),
    )

    rep_warn = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    assert pid_calls == 1
    ids = [c["id"] for c in rep_warn["checks"]]
    assert ids[ids.index("wechat_app") + 1] == "window_sharing"
    ws_warn = {c["id"]: c for c in rep_warn["checks"]}["window_sharing"]
    assert ws_warn["status"] == "warn"
    assert "NSWindowSharingNone" in ws_warn["summary"]
    assert "截图时隐藏当前窗口" in (ws_warn.get("hint") or "")
    assert ws_warn["details"]["sharing_disabled"] is True
    assert rep_warn["counts"]["fail"] == 0
    assert rep_warn["overall"] == "warn"

    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=1,
            hidden_from_window_list=True,
        ),
    )
    rep_hidden = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    ws_hidden = {c["id"]: c for c in rep_hidden["checks"]}["window_sharing"]
    assert ws_hidden["status"] == "warn"
    assert ws_hidden["details"]["sharing_disabled"] is True
    assert ws_hidden["details"]["hidden_from_window_list"] is True
    assert rep_hidden["counts"]["fail"] == 0
    assert rep_hidden["overall"] == "warn"

    monkeypatch.setattr(
        "chatvault_mcp.doctor.probe_window_sharing",
        lambda _pid: WindowSharingObservation(
            available=True,
            checked_windows=1,
            unsharable_windows=0,
        ),
    )
    rep_ok = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    ws_ok = {c["id"]: c for c in rep_ok["checks"]}["window_sharing"]
    assert ws_ok["status"] == "ok"
    assert ws_ok["details"]["sharing_disabled"] is False
    assert rep_ok["counts"]["fail"] == 0

    monkeypatch.setattr("chatvault_mcp.doctor.find_wechat_pid", lambda: None)
    rep_idle = run_doctor(wechat_app_path=tmp_path / "NoApp.app")
    ws_idle = {c["id"]: c for c in rep_idle["checks"]}["window_sharing"]
    assert ws_idle["status"] == "info"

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

"""Unit tests for isolated synthetic demo sandbox (`wechat-mcp demo` & `--demo`)."""
from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.db import media_crypto
from chatvault_mcp.db.dossier import DossierBuilder
from chatvault_mcp.db.favorites import FavoritesReader
from chatvault_mcp.db.media import MediaManager
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.demo import clean_demo_workspace, create_demo_workspace
from chatvault_mcp.watcher.recall import RecallArchive


@pytest.mark.parametrize("charset", ["cp1252", "gbk"])
def test_redirected_cli_outputs_utf8_on_legacy_code_pages(tmp_path: Path, monkeypatch, charset):
    """Windows pipes default to the ANSI code page even with a Unicode console."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHATVAULT_MCP_NO_UPDATE_CHECK", "1")
    ws = create_demo_workspace(tmp_path / "sandbox")
    runner = CliRunner(charset=charset)
    for flags in (["--json"], []):
        result = runner.invoke(main, ["timeline", "--db-dir", str(ws.decrypted_dir), *flags])
        assert result.exit_code == 0, result.exception
        text = result.stdout_bytes.decode("utf-8")
        assert "明天下午" in text
        if flags:
            assert json.loads(text)["messages"]


def test_demo_workspace_populates_full_end_to_end_synthetic_data(tmp_path: Path):
    """Demo workspace seeds chats, V2 image, SILK voice, Favorites, Moments, Recalls, and Dossier."""
    demo_root = tmp_path / "sandbox"
    ws = create_demo_workspace(demo_root)

    assert ws.root_dir == demo_root.resolve()
    assert (demo_root / ".demo-ready.json").is_file()
    assert set(ws.sessions) == {"wxid_alice", "demo_team@chatroom", "wxid_bob"}

    reader = HistoryReader(ws.decrypted_dir)
    stats = reader.get_stats()
    assert stats["chats"] >= 3
    assert stats["messages"] >= 8

    # Offline V2 DAT image decodes automatically via kvcomm + wxid derivation
    mgr = MediaManager(
        reader=reader,
        wechat_base_dir=ws.account_dir,
        decoded_image_dir=ws.decoded_image_dir,
        audio_export_dir=ws.audio_export_dir,
        media_export_dir=ws.media_export_dir,
        keys_file=ws.config.keys_file,
    )
    img_res = mgr.derive_image("default", "wxid_alice", "5001")
    assert img_res["format"] == "PNG"
    assert img_res["source_container"] == "dat_v2"
    img_bytes = Path(img_res["image_path"]).read_bytes()
    assert img_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    if media_crypto.pilk is not None:
        aud_res = mgr.derive_audio("default", "wxid_alice", "5002")
        assert aud_res["sample_rate"] == 16000
        assert Path(aud_res["wav_path"]).is_file()

    favs = FavoritesReader(ws.decrypted_dir)
    assert favs.list_favorites()["total"] == 2

    moments = MomentsReader(ws.decrypted_dir)
    assert len(moments.posts()["posts"]) == 1

    recalls = RecallArchive(ws.decrypted_dir, archive_path=ws.decrypted_dir / "recall-archive.sqlite")
    assert len(recalls.list_recalls()) == 1

    idx = MultimodalIndex(ws.decrypted_dir)
    assert idx.stats()["total"] >= 2

    dossier = DossierBuilder(
        reader,
        moments_reader=moments,
        recall_archive=recalls,
        favorites_reader=favs,
        self_wxid=ws.wxid,
    ).build("Alice")
    assert dossier["contact"]["username"] == "wxid_alice"
    assert len(dossier["shared_groups"]) >= 1

    # Idempotent reuse without overwriting marker
    marker_mtime = (demo_root / ".demo-ready.json").stat().st_mtime
    ws_reused = create_demo_workspace(demo_root)
    assert ws_reused.summary["v2_image_md5"] == ws.summary["v2_image_md5"]
    assert (demo_root / ".demo-ready.json").stat().st_mtime == marker_mtime


def test_demo_clean_refuses_non_demo_dir_and_cli_lifecycle(tmp_path: Path):
    """clean_demo_workspace refuses unrelated dirs; CLI demo --json/--reset/--clean work safely."""
    unrelated = tmp_path / "important_data"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("do not delete", encoding="utf-8")

    with pytest.raises(ValueError):
        clean_demo_workspace(unrelated)
    assert (unrelated / "keep.txt").is_file()

    runner = CliRunner()
    target = tmp_path / "cli_demo"
    res_create = runner.invoke(main, ["demo", "--dir", str(target), "--json"])
    assert res_create.exit_code == 0
    payload = json.loads(res_create.output)
    assert payload["schema"] == "wechat.core.demo.v1"
    assert Path(payload["decrypted_dir"]).is_dir()

    res_clean = runner.invoke(main, ["demo", "--dir", str(target), "--clean", "--json"])
    assert res_clean.exit_code == 0
    assert json.loads(res_clean.output)["removed"] is True
    assert not target.exists()


def test_demo_reset_marker_guard_reseed_and_send_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """--reset and --clean refuse unmarked/symlink dirs; marker loss reseeds cleanly; demo_mode blocks send env."""
    from chatvault_mcp.mcp.server import create_mcp_server

    # 1. --reset refuses an arbitrary directory lacking .demo-ready.json
    unrelated = tmp_path / "important_user_data"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("precious", encoding="utf-8")

    with pytest.raises(ValueError):
        create_demo_workspace(unrelated, force=True)
    assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "precious"

    res_cli_reset = CliRunner().invoke(main, ["demo", "--dir", str(unrelated), "--reset"])
    assert res_cli_reset.exit_code != 0
    assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "precious"

    # 2. Even default_demo_dir() requires .demo-ready.json for clean_demo_workspace, and symlinks are refused
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    unmarked_default = fake_home / ".local" / "share" / "chatvault-mcp" / "demo"
    unmarked_default.mkdir(parents=True)
    (unmarked_default / "note.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError):
        clean_demo_workspace()
    assert (unmarked_default / "note.txt").is_file()

    symlink_demo = tmp_path / "link_demo"
    symlink_demo.symlink_to(unrelated)
    with pytest.raises(ValueError):
        clean_demo_workspace(symlink_demo)
    with pytest.raises(ValueError):
        create_demo_workspace(symlink_demo, force=True)

    # 3. Losing/corrupting .demo-ready.json recovers cleanly instead of crashing with table-already-exists
    sandbox = tmp_path / "recoverable_demo"
    create_demo_workspace(sandbox)
    (sandbox / ".demo-ready.json").unlink()
    reseeded = create_demo_workspace(sandbox)
    assert (sandbox / ".demo-ready.json").is_file()
    assert reseeded.decrypted_dir.is_dir()

    # 4. demo_mode isolates send adapter and outbound ledger from real env vars
    forbidden_ledger = tmp_path / "forbidden_outbound.sqlite"
    monkeypatch.setenv("WECHAT_SEND_API", "http://127.0.0.1:59999/send_private_msg")
    monkeypatch.setenv("WECHAT_SEND_TOKEN", "real-secret-token")
    monkeypatch.setenv("WECHAT_SEND_LEDGER", str(forbidden_ledger))

    server = create_mcp_server(
        reseeded.config,
        reader=HistoryReader(reseeded.decrypted_dir),
        demo_mode=True,
    )
    health = server.call_tool_sync("wechat_core_health", {})
    assert health["demo_mode"] is True
    assert health["send_scope"] == "disabled"
    assert "send" not in health["capabilities"]

    send_res = server.call_tool_sync(
        "wechat_core_send_text",
        {"body": "hello", "idempotency_key": "k-demo-1", "target": "wxid_alice"},
    )
    assert send_res["error_type"] == "DemoModeSendDisabled"
    assert not forbidden_ledger.exists()

    # 5. Symlinked demo subpath is refused on no-force create/reseed without mutating external files
    import shutil

    ext_dir = tmp_path / "external_decrypted"
    (ext_dir / "contact").mkdir(parents=True)
    ext_sentinel = ext_dir / "contact" / "contact.db"
    ext_sentinel.write_text("external-data", encoding="utf-8")

    (sandbox / ".demo-ready.json").unlink()
    shutil.rmtree(sandbox / "decrypted")
    (sandbox / "decrypted").symlink_to(ext_dir)
    with pytest.raises(ValueError):
        create_demo_workspace(sandbox)
    assert ext_sentinel.read_text(encoding="utf-8") == "external-data"

    # 6. CLI handles invalid non-directory file & symlink demo-dir cleanly with ClickException
    existing_file = tmp_path / "not_a_dir.txt"
    existing_file.write_text("file", encoding="utf-8")
    res_file_dir = CliRunner().invoke(main, ["demo", "--dir", str(existing_file)])
    assert res_file_dir.exit_code != 0
    assert res_file_dir.exception is None or isinstance(res_file_dir.exception, SystemExit)
    assert "not a directory" in res_file_dir.output.lower()

    res_mcp_symlink = CliRunner().invoke(main, ["mcp", "--demo", "--demo-dir", str(symlink_demo)])
    assert res_mcp_symlink.exit_code != 0
    assert res_mcp_symlink.exception is None or isinstance(res_mcp_symlink.exception, SystemExit)
    assert "symlink" in res_mcp_symlink.output.lower()


def test_demo_check_uses_temporary_stdio_server_without_touching_existing_demo(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    demo = tmp_path / ".local/share/chatvault-mcp/demo"
    demo.mkdir(parents=True)
    existing = demo / "existing.txt"
    existing.write_text("keep", encoding="utf-8")
    result = CliRunner().invoke(main, ["demo", "--check", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "schema": "wechat.core.demo_check.v1", "ok": True, "demo_mode": True, "send_scope": "disabled",
        "read_only_tools": 10, "sessions": 3, "meeting_found": True,
    }
    assert list(demo.iterdir()) == [existing] and existing.read_text() == "keep"


@pytest.mark.parametrize("args", [["--clean"], ["--reset"], ["--dir", "demo"]])
def test_demo_check_rejects_workspace_options(args):
    result = CliRunner().invoke(main, ["demo", "--check", *args])
    assert result.exit_code == 2 and "temporary demo" in result.output


def test_demo_check_stops_before_query_when_source_is_unconfirmed(monkeypatch):
    from chatvault_mcp import demo_check

    calls = []

    async def wrong_source(session, name, **kwargs):
        calls.append(name)
        return {"demo_mode": False, "db_available": True, "send_scope": "disabled", "private": "do not print"}

    monkeypatch.setattr(demo_check, "_query", wrong_source)
    result = CliRunner().invoke(main, ["demo", "--check", "--json"])
    assert calls == ["health"]
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert not payload["ok"] and payload["stage"] == "health"
    assert "do not print" not in result.output

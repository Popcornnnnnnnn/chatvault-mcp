# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import json
import os
from pathlib import Path
import stat

import pytest

from chatvault_mcp.mcp.errors import safe_error
from chatvault_mcp.privacy import redact_message
from chatvault_mcp.private_files import cross_process_file_lock, private_output
from chatvault_mcp.reports.exporters import export_obsidian_markdown, export_offline_html_transcript
from chatvault_mcp.reports.obsidian_sync import sync_obsidian_vault
from chatvault_mcp.setup_wizard import write_outbound_config


def test_outbound_backup_preserves_bytes_and_survives_noop(tmp_path):
    config = tmp_path / "config.json"
    original = b'{\r\n  "keep": true\r\n}\r\n'
    config.write_bytes(original)
    options = dict(api_url="http://127.0.0.1:36060/send", config_path=config)
    backup = Path(write_outbound_config(**options)["backup_path"])
    saved = config.stat()
    assert write_outbound_config(**options)["backup_path"] is None
    assert os.path.samestat(saved, config.stat())
    assert backup.read_bytes() == original
    if os.name != "nt":
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600


def test_error_redaction_including_paths_and_structured_fields():
    message = (
        r"failed D:\users\test_user Name\app C:/USERS/test_user Name/app /home/test_user Name/app "
        r"wxid_bob 1234@im.chatroom 5678@chatroom ?api_key=sample-value "
        r"sk-test_synthetic123456789"
    )
    error = safe_error(
        message, details={"nested": [{"access_token": "sample-value", "X-Api-Key": "sample-value", "count": 3}]}
    )
    assert error["details"]["nested"][0]["count"] == 3
    for marker in ("test_user", "Name", "wxid_bob", "@im.chatroom", "@chatroom", "sample-value", "synthetic123"):
        assert marker not in json.dumps(error)


def test_message_redaction_preserves_cdata_and_scrubs_nested_fields():
    message = {
        "content": "<url><![CDATA[https://example.org/?token=sample-value]]></url>",
        "reply_to": {"quote": "bob@example.org"},
        "merged_messages": [{"text": "bob@example.org"}],
    }
    clean, counts = redact_message(message)
    assert clean["content"].endswith("?token=[REDACTED_TOKEN]]]></url>")
    assert "bob@example.org" not in json.dumps(clean)
    assert counts == {"token": 1, "email": 2}
    assert redact_message(clean)[0] == clean


def test_redact_after_parsing_rich_content(tmp_path):
    messages = [
        {
            "sender": "wxid_bob",
            "content": "<msg><appmsg><title>visible</title>"
            "<refermsg><displayname>bob&#64;example.org</displayname>"
            "<content>Bearer sample&#45;value</content></refermsg></appmsg></msg>",
        },
        {"content": "hello", "merged_messages": [{"speaker": "wxid_bob", "text": "bob@example.org"}]},
        {
            "content": "<msg><appmsg><title>public</title><url>https://example.org/?token=sample-value&amp;q=bob%40example.org</url>"
            "</appmsg></msg>"
        },
    ]
    result = export_obsidian_markdown("Team", messages, tmp_path, redact=True)
    html = export_offline_html_transcript("Team", messages, tmp_path / "log.html", redact=True)
    for path in (Path(result["path"]), html):
        text = path.read_text(encoding="utf-8")
        assert "visible" in text and "hello" in text
        assert not any(
            marker in text for marker in ("wxid_bob", "bob@example.org", "bob%40example.org", "sample-value")
        )


@pytest.mark.skipif(os.name == "nt", reason="symlink privilege")
@pytest.mark.parametrize("incremental", [False, True])
def test_note_link_never_replaces_another_vault_note(tmp_path, incremental):
    note = tmp_path / "keep.md"
    note.write_text("keep", encoding="utf-8")
    (tmp_path / "Team.md").symlink_to(note)
    messages = [{"content": "hello", "create_time": 10, "local_id": 1}]
    with pytest.raises((ValueError, OSError)):
        if incremental:
            sync_obsidian_vault({"Team": messages}, tmp_path)
        else:
            export_obsidian_markdown("Team", messages, tmp_path)
    assert note.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(os.name == "nt", reason="symlink privilege")
def test_media_copy_rejects_linked_parents_and_preserves_existing_files(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    media = tmp_path / "photo.png"
    media.write_bytes(b"new")
    msg = {"media_path": str(media)}
    linked = tmp_path / "alias"
    linked.symlink_to(tmp_path, target_is_directory=True)
    other = tmp_path / "other"
    other.mkdir()
    attachments = vault / "attachments"
    attachments.symlink_to(other, target_is_directory=True)
    with pytest.raises(OSError):
        export_obsidian_markdown("Team", [msg], vault, copy_media=True)
    assert not list(other.iterdir())
    attachments.unlink()
    attachments.mkdir()
    for name in ("photo.png", "photo_1.png"):
        (attachments / name).write_bytes(b"keep")
    result = export_obsidian_markdown("Team", [msg, {"media_path": str(linked / media.name)}], vault, copy_media=True)
    assert (attachments / "photo_1.png").read_bytes() == b"keep"
    assert len(result["copied_media"]) == 1
    assert (attachments / result["copied_media"][0]).read_bytes() == b"new"


def test_portable_note_names_and_long_collision_suffix(tmp_path):
    assert export_obsidian_markdown("CON.txt", [], tmp_path)["filename"] != "CON.txt.md"
    names = [
        export_obsidian_markdown("Team", [], tmp_path, filename_stem="资" * 96 + tail)["filename"]
        for tail in ("", "-abcdef01")
    ]
    assert names[0] != names[1]


def test_failed_private_write_cleans_up_even_if_close_fails(tmp_path, monkeypatch):
    path = tmp_path / "archive"
    path.write_bytes(b"previous")
    with pytest.raises(OSError):
        with private_output(path) as output:
            close = output.close

            def failed_close():
                close()
                raise OSError("synthetic close failure")

            monkeypatch.setattr(output, "close", failed_close)
            output.write(b"partial")
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == b"previous"


def test_windows_reparse_parent_rejected_before_writing(tmp_path, monkeypatch):
    from types import SimpleNamespace

    directory = tmp_path / "junction"
    directory.mkdir()
    lstat = os.lstat

    def reparse(path, *args, **kwargs):
        if path == directory:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", reparse)
    with pytest.raises(OSError):
        with private_output(directory / "note"):
            pytest.fail("reparse point accepted")
    assert not list(directory.iterdir())


def test_incremental_redaction_keeps_identifiers_out_of_note_and_media_errors(tmp_path, caplog):
    class UnavailableMedia:
        def derive_image(self, *args):
            raise OSError("synthetic-private-path")

    caplog.set_level("DEBUG", logger="chatvault_mcp.reports.obsidian_sync")
    messages = [{"content": "visible", "type": 3, "server_id": 42, "create_time": 5}]
    for _ in range(2):
        result = sync_obsidian_vault(
            {"wxid_bob": messages},
            tmp_path,
            redact=True,
            with_media=True,
            media_manager=UnavailableMedia(),
        )
        note = Path(result["files"][0]["path"]).read_text(encoding="utf-8")
        assert "visible" in note
        assert "wxid_bob" not in note + json.dumps(result) + caplog.text
    assert "Skipping unavailable media" in caplog.text
    assert "synthetic-private-path" not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_lock_does_not_chmod_another_files_hardlink(tmp_path):
    other = tmp_path / "other"
    other.touch()
    other.chmod(0o644)
    os.link(other, tmp_path / ".archive.lock")
    with pytest.raises(OSError):
        with cross_process_file_lock(tmp_path / "archive"):
            pytest.fail("hardlinked lock accepted")
    assert stat.S_IMODE(other.stat().st_mode) == 0o644

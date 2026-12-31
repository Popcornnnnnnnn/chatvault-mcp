# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import hashlib
import json
import os
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from chatvault_mcp.cli import main
from chatvault_mcp.demo import _make_demo_png
from chatvault_mcp.reports import archive
from chatvault_mcp.update import should_check_updates
from tests.fixtures.wechat_generator import SyntheticWeChatFixture, md5_table

ROOM = "archive_test@chatroom"
CONTRACT = b"Final contract, revision 2\n"
PHOTO = _make_demo_png(8, 8)
OTHER_PHOTO = _make_demo_png(9, 8)


def _md5(data):
    return hashlib.md5(data).hexdigest()


def _document(name, data):
    return (f"<msg><appmsg><title>{name}</title><type>6</type><appattach><totallen>{len(data)}</totallen>"
            f"<md5>{_md5(data)}</md5></appattach></appmsg></msg>")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("CHATVAULT_", "WECHAT_")):
            monkeypatch.delenv(key)


@pytest.fixture
def source(tmp_path):
    if os.name != "posix":
        pytest.skip("Requires POSIX ownership checks")
    base = tmp_path / "source"
    db = base / "snapshot"
    seed = SyntheticWeChatFixture(db)
    seed.build_contact_db([{"username": "alice", "nick_name": "Alice"}, {"username": "hidden", "nick_name": "Hidden"}],
                          [{"username": ROOM, "owner": "alice", "members": ["alice", "hidden"]}])
    seed.build_session_db([{"username": ROOM, "last_timestamp": 109}])
    messages = [
        (1, "before range"), (1, "visible alice@example.org <script>alert(1)</script>"),
        (49, _document("contract-1.txt", b"first")),
        (49, _document("contract-2.txt", CONTRACT)),
        (3, f'<msg><img md5="{_md5(PHOTO)}" hdlength="9999" /></msg>'),
        (49, '<msg><appmsg><title>Photos</title><type>19</type><recorditem><recordinfo><datalist>'
             '<dataitem datatype="2"><sourcename>Alice</sourcename><datatitle>Picture</datatitle>'
             '</dataitem></datalist></recordinfo></recorditem></appmsg></msg>'),
        (49, _document("unindexed.txt", b"not enough evidence")),
        (49, _document("hidden-document.txt", CONTRACT)),
        (1, "after range"),
    ]
    seed.build_shards({0: [
        dict(chat=ROOM, type=kind, content=text, create_time=100+i, sender="hidden" if i == 7 else "alice",
             server_id=1000+i, local_id=i+1)
        for i, (kind, text) in enumerate(messages)
    ] + [dict(chat="alice", type=1, content="another session", create_time=102, sender="alice", server_id=2001)]},
        num_shards=1)
    seed.build_hardlink_db(dir2id={1: "2026-01", 2: "pictures"}, files=[
        dict(md5=_md5(data), file_name=name, file_size=len(data), dir2=0)
        for name, data in [("contract-2.txt", CONTRACT), ("contract-1.txt", b"first")]
    ], images=[dict(md5=_md5(PHOTO), file_name="photo_t.dat", file_size=len(PHOTO))])
    docs = base / "msg/file/2026-01"
    docs.mkdir(parents=True)
    (docs / "contract-2.txt").write_bytes(CONTRACT)
    images = base / "msg/attach/2026-01/pictures/Img"
    images.mkdir(parents=True)
    (images / "photo_t.dat").write_bytes(PHOTO)
    (base / "config.json").write_text(json.dumps({"db_dir": str(base / "db_storage"), "decrypted_dir": str(db),
                                                  "excluded_contacts": ["hidden"]}))
    return base


def _export(source, output="bundle", **options):
    args = {"session": ROOM, "since": "101", "until": "107", "output": output, **options}
    return CliRunner().invoke(main, ["archive", "export", "-c", str(source / "config.json"), "--json",
                                    *(s for key, value in args.items() for s in ("--" + key, value))])


def _verify(*args):
    return CliRunner().invoke(main, ["archive", "verify", *args])


def test_windows_refuses_export_and_verify_without_owner_checks(tmp_path, monkeypatch):
    # Patch only the archive module. Changing os.name globally breaks pathlib on POSIX.
    monkeypatch.setattr(archive, "os", SimpleNamespace(name="nt"))
    (tmp_path / "config.json").write_text("{}")
    for result in (_export(tmp_path), _verify("bundle", "--json")):
        assert result.exit_code == 1
        assert json.loads(result.output) == {"verified": False, "errors": ["owner_only_filesystem_required"]}
    assert not Path("bundle").exists()
    human = _verify("bundle")
    assert human.exit_code == 1
    assert "Windows" in human.output and "POSIX" in human.output and "owner-only" in human.output


@pytest.mark.parametrize(("data", "declared", "status", "reason"), [
    (PHOTO, len(PHOTO), "original", "matched_hd"),
    (PHOTO, len(PHOTO) + 1, "preview_only", "local_image"),
    (OTHER_PHOTO, len(OTHER_PHOTO), "preview_only", "local_image"),
    (None, len(PHOTO), "missing", "indexed_path_absent"),
    (b"broken", len(PHOTO), "unknown", "unverified"),
], ids=["matched", "wrong-length", "wrong-digest", "absent", "unreadable"])
def test_indexed_hd_image_evidence(source, data, declared, status, reason):
    images = source / "msg/attach/2026-01/pictures/Img"
    (images / "photo_t.dat").unlink()
    if data is not None:
        (images / "photo_h.dat").write_bytes(data)
    with closing(sqlite3.connect(source / "snapshot/hardlink/hardlink.db")) as db, db:
        db.execute("UPDATE image_hardlink_info_v4 SET file_name='photo_h.dat', file_size=?", (len(data or PHOTO),))
    with closing(sqlite3.connect(source / "snapshot/message/message_0.db")) as db, db:
        db.execute(f'UPDATE "{md5_table(ROOM)}" SET message_content=? WHERE server_id=1004',
                   (f'<msg><img md5="{_md5(PHOTO)}" hdlength="{declared}" /></msg>',))
    result = _export(source, since="104", until="104")
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    item, = report["attachments"]
    assert (item["status"], item["reason"]) == (status, reason)
    if status in ("original", "preview_only"):
        assert (Path("bundle") / item["file"]["name"]).read_bytes() == data
    else:
        assert item["file"] is None and not list(Path("bundle").glob("asset-*"))
    assert json.loads(_verify("bundle", "--json").output) == report


def test_moved_offline_archive(source, tmp_path, monkeypatch):
    result = _export(source)
    assert result.exit_code == 0, (result.output, result.exception)
    report = json.loads(result.output)
    assert report["verified"] and report["messages"] == 6
    assert report["counts"] == {"original": 1, "preview_only": 1, "missing": 1, "unknown": 2}
    root = tmp_path / "bundle"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in root.iterdir())
    moved = shutil.copytree(root, tmp_path / "other-machine" / "archive")
    shutil.rmtree(root)
    shutil.rmtree(source)
    monkeypatch.chdir(moved.parent)
    monkeypatch.setattr("chatvault_mcp.cli.load_send_config_fallback", lambda *a, **kw: pytest.fail("config read"))
    monkeypatch.setattr("socket.socket.connect", lambda *a: pytest.fail("network access"))
    assert not should_check_updates("archive", env={}, stderr=type("TTY", (), {"isatty": lambda self: True})())
    assert json.loads(_verify("archive", "--json").output) == report
    human = _verify("archive")
    assert human.exit_code == 0 and "contract-2.txt" in human.output and "forward_contents_unchecked" in human.output
    uncertain, forward, thumb, contract, missing = report["attachments"]
    assert uncertain["status"] == "unknown" and uncertain["file"] is None
    assert forward["kind"] == "merged_forward" and forward["status"] == "unknown"
    assert missing["status"] == "missing" and missing["title"] == "contract-1.txt"
    assert contract["status"] == "original" and contract["title"] == "contract-2.txt"
    assert (moved / contract["file"]["name"]).read_bytes() == CONTRACT
    assert thumb["status"] == "preview_only" and (moved / thumb["file"]["name"]).read_bytes() == PHOTO
    page = (moved / "index.html").read_text()
    assert f'href="{contract["file"]["name"]}"' in page and "&lt;script&gt;" in page and "<script" not in page
    combined = page + (moved / "manifest.json").read_text() + human.output + result.output
    for private in ("before range", "after range", "hidden-document", "another session", "alice@example.org",
                    str(source), ROOM, "<recorditem>", _md5(CONTRACT)):
        assert private not in combined


@pytest.mark.parametrize("attack", ["traversal", "symlink", "hardlink", "tamper", "deleted", "html", "public", "extra"])
def test_verification_rejects_unsafe_or_changed_files(source, attack):
    assert _export(source).exit_code == 0
    root = Path("bundle")
    manifest = root / "manifest.json"
    document = next(root.glob("*.txt"))
    other = Path("outside.txt")
    other.write_bytes(CONTRACT)
    if attack == "traversal":
        manifest.write_text(manifest.read_text().replace(document.name, "../outside.txt"))
    elif attack == "symlink":
        document.unlink()
        document.symlink_to(other.absolute())
    elif attack == "hardlink":
        other.unlink()
        os.link(document, other)
    elif attack == "tamper":
        document.write_bytes(b"!" * len(CONTRACT))
    elif attack == "deleted":
        document.unlink()
    elif attack == "html":
        (root / "index.html").write_text("<script>alert(1)</script>")
    elif attack == "public":
        document.chmod(0o644)
    else:
        (root / "extra").touch()
    result = _verify("bundle", "--json")
    assert result.exit_code == 1 and not json.loads(result.output)["verified"]
    assert other.read_bytes() == CONTRACT and "outside.txt" not in result.output


@pytest.mark.parametrize("damage", ["truncated", "duplicate_field", "wrong_message", "false_original", "unverified_copy"])
def test_invalid_manifest_fails_without_disclosing_inventory(source, damage):
    assert _export(source, since="104", until="104").exit_code == 0
    root = Path("bundle")
    manifest = root / "manifest.json"
    raw = manifest.read_bytes()
    if damage == "truncated":
        raw = raw[:-1]
    elif damage == "duplicate_field":
        raw = b'{"session":"private-marker",' + raw[1:]
    elif damage == "wrong_message":
        raw = raw.replace(b"asset-00001.", b"asset-00002.")
    else:
        # Rebuild the page to isolate contradictions in the manifest from a stale HTML digest.
        if damage == "false_original":
            raw = raw.replace(b'"preview_only"', b'"original"')
        else:
            raw = raw.replace(b'"preview_only"', b'"unknown"').replace(b'"local_image"', b'"unverified"')
        (root / "index.html").write_bytes(archive._index(archive.Manifest.model_validate_json(raw), raw))
    manifest.write_bytes(raw)
    result = _verify("bundle", "--json")
    assert result.exit_code == 1
    report = json.loads(result.output)
    assert report == {"verified": False, "errors": ["invalid_manifest"]}
    assert "private-marker" not in result.output


def test_verify_rejects_unsafe_directory_without_changing_permissions(source):
    assert _export(source, "parent").exit_code == 0
    root = Path("parent")
    Path("alias").symlink_to(root, target_is_directory=True)
    for path in ("alias", "parent/../parent"):
        result = _verify(path, "--json")
        assert result.exit_code == 1 and not json.loads(result.output)["verified"]
    root.chmod(0o755)
    result = _verify("parent", "--json")
    assert result.exit_code == 1 and json.loads(result.output)["errors"] == ["private_directory_required"]
    assert stat.S_IMODE(root.stat().st_mode) == 0o755


def test_visibility_range_and_safe_destination(source):
    config = source / "config.json"
    settings = json.loads(config.read_text())
    Path("existing").mkdir()
    assert _export(source, "existing").exit_code == 1
    assert not list(Path("existing").iterdir())
    Path("alias").symlink_to(source, target_is_directory=True)
    assert _export(source, "alias/bundle").exit_code == 1
    assert not (source / "bundle").exists()
    assert _export(source, "existing/../bundle").exit_code == 1
    assert _export(source, since="108").exit_code == 1
    config.write_text(json.dumps({**settings, "excluded_groups": [ROOM]}))
    assert _export(source).exit_code == 1
    assert not Path("bundle").exists()


def test_unsafe_source_and_mismatched_bytes_are_unknown(source):
    docs = source / "msg/file/2026-01"
    (docs / "contract-1.txt").symlink_to(docs / "contract-2.txt")
    (docs / "contract-2.txt").write_bytes(b"!" * len(CONTRACT))
    result = _export(source, since="102", until="103")
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["counts"]["unknown"] == 2
    assert not list(Path("bundle").glob("asset-*"))


def test_missing_cache_root_is_not_evidence_of_deletion(source):
    shutil.rmtree(source / "msg")
    result = _export(source, since="102", until="104")
    assert result.exit_code == 0
    assert json.loads(result.output)["counts"]["unknown"] == 3


def test_corrupt_hd_falls_back_to_readable_thumbnail(source):
    (source / "msg/attach/2026-01/pictures/Img/photo_h.dat").write_bytes(b"bad")
    with closing(sqlite3.connect(source / "snapshot/hardlink/hardlink.db")) as db, db:
        db.execute("INSERT INTO image_hardlink_info_v4 VALUES (?, 'photo_h.dat', 3, 1, 2, 2)", (_md5(PHOTO),))
    result = _export(source, since="104", until="104")
    assert result.exit_code == 0
    item, = json.loads(result.output)["attachments"]
    assert item["status"] == "preview_only" and (Path("bundle") / item["file"]["name"]).read_bytes() == PHOTO


def test_snapshot_override_never_reuses_another_cache(source):
    options = {"db-dir": str(source / "snapshot"), "since": "103", "until": "103"}
    detached = _export(source, **options)
    assert detached.exit_code == 0 and json.loads(detached.output)["counts"]["unknown"] == 1
    attached = _export(source, "attached", **options, **{"media-root": str(source)})
    assert attached.exit_code == 0 and json.loads(attached.output)["counts"]["original"] == 1


def test_unverified_format_preserves_bytes_without_launchable_name(source):
    with closing(sqlite3.connect(source / "snapshot/message/message_0.db")) as db, db:
        db.execute(f'UPDATE "{md5_table(ROOM)}" SET message_content=? WHERE server_id=1003',
                   (_document("../../unsafe.pdf", CONTRACT),))
    result = _export(source, since="103", until="103")
    assert result.exit_code == 0
    item, = json.loads(result.output)["attachments"]
    assert item["status"] == "unknown" and item["reason"] == "unsupported_format"
    assert item["file"]["name"] == "asset-00001.bin"
    assert (Path("bundle") / item["file"]["name"]).read_bytes() == CONTRACT

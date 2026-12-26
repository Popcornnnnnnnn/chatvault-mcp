# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Never infer ownership from a file extension or from a path provided by a caller."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from chatvault_mcp import update
from chatvault_mcp.db.multimodal_index import VisionOCRBackend
from chatvault_mcp.maintenance import cache
from chatvault_mcp.maintenance.common import MaintenanceError

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Cleanup requires directory descriptors")


def saved():
    destination = update.default_cache_path()
    release = update.ReleaseInfo("v1.2.0", "1.2.0", f"https://github.com/{update.REPO}/releases/tag/v1.2.0")
    update.refresh_cache(destination, fetch_fn=lambda **kw: release, now=1000)
    return destination


def test_first_refresh_creates_private_cache_with_group_writable_umask(home):
    previous = os.umask(0o002)
    try:
        target = saved()
    finally:
        os.umask(previous)
    assert target.stat().st_mode & 0o077 == 0
    assert target.parent.stat().st_mode & 0o077 == 0
    assert cache.inspect("release")["state"] == "ready"


def compiled(monkeypatch):
    backend = VisionOCRBackend(swiftc_bin="/usr/bin/false")

    def write_fixture(args, **kwargs):
        from subprocess import CompletedProcess

        Path(args[args.index("-o") + 1]).write_bytes(b"generated optical helper")
        return CompletedProcess(args, 0)

    monkeypatch.setattr("chatvault_mcp.db.multimodal_index.subprocess.run", write_fixture)
    path = backend._ensure_compiled_binary()
    assert path and path.is_file()
    return path


def test_preview_and_confirm_remove_only_reviewed_generated_entries(home, monkeypatch):
    assert {item["state"] for item in cache.inventory()} == {"missing"}
    assert not list(home.iterdir())
    release = saved()
    helper = compiled(monkeypatch)
    preserved = {}
    for name in [
        "outbound.sqlite",
        "desk.sqlite",
        "assets/photo.png",
        "update-check.json.old",
        "keys.json",
        "media/jobs.sqlite",
        "downloads/voice.wav",
        "vision-ocr-unrelated",
        "events.log",
        "social-exports/a.zip",
    ]:
        for root in (helper.parent, release.parent):
            item = root / name
            item.parent.mkdir(parents=True, exist_ok=True)
            item.write_bytes(b"keep")
            preserved[item] = item.stat()
    assert {item["state"] for item in cache.inventory()} == {"ready"}
    for kind, path in (("release", release), ("vision", helper)):
        before = path.read_bytes()
        plan = cache.review(kind, now=100)
        assert plan["bytes"] >= len(before) and plan["expires_at"] == 220 and path.read_bytes() == before
        assert str(home) not in json.dumps(plan)
        with pytest.raises(MaintenanceError, match="confirmation_required"):
            cache.clear(plan, approved=False, now=102)
        with pytest.raises(MaintenanceError, match="confirmation_expired"):
            cache.clear(plan, approved=True, now=220)
        result = cache.clear(plan, approved=True, now=219)
        assert result["state"] == "cleared" and result["bytes"] == plan["bytes"]
        assert not path.exists()
        assert kind != "release" or helper.read_bytes() == b"generated optical helper"
        with pytest.raises(MaintenanceError):
            cache.clear(plan, approved=True, now=219)
    assert all(p.read_bytes() == b"keep" and p.stat().st_ino == original.st_ino for p, original in preserved.items())
    assert {item["state"] for item in cache.inventory()} == {"missing"}


def test_newer_or_replaced_cache_cannot_be_cleared_by_old_plan(home):
    target = saved()
    plan = cache.review("release")
    fresh = target.with_suffix(".replacement")
    fresh.write_bytes(target.read_bytes())
    fresh.chmod(0o600)
    os.replace(fresh, target)
    with pytest.raises(MaintenanceError, match="cache_changed"):
        cache.clear(plan, approved=True)
    assert target.is_file()
    plan = cache.review("release")
    target.write_bytes(b"owner data")
    with pytest.raises(MaintenanceError):
        cache.clear(plan, approved=True)
    assert target.read_bytes() == b"owner data"
    assert cache.inspect("release")["state"] == "protected"


def test_replacement_during_claim_restores_the_unreviewed_file(home, monkeypatch):
    target = saved()
    plan = cache.review("release")
    current = os.rename
    changed = False

    def swap(src, dst, **kwargs):
        nonlocal changed
        if not changed and src == target.name:
            changed = True
            target.replace(target.with_suffix(".prior"))
            target.write_bytes(b"concurrent replacement")
        return current(src, dst, **kwargs)

    monkeypatch.setattr(cache.os, "rename", swap)
    with pytest.raises(MaintenanceError, match="cache_changed"):
        cache.clear(plan, approved=True)
    assert changed and target.read_bytes() == b"concurrent replacement"


def test_links_custom_paths_and_preexisting_helpers_are_protected(home, monkeypatch):
    target = saved()
    prior = target.read_bytes()
    copy = home / "other"
    target.replace(copy)
    target.symlink_to(copy)
    assert cache.inspect("release")["state"] == "protected"
    update.write_cache(target, {"bad": "do not replace"})
    assert copy.read_bytes() == prior and target.is_symlink()
    target.unlink()
    os.link(copy, target)
    assert cache.inspect("release")["state"] == "protected"
    target.unlink()
    copy.rename(target)
    renamed = home / "moved"
    target.parent.rename(renamed)
    target.parent.symlink_to(renamed, target_is_directory=True)
    assert cache.inspect("release")["state"] == "protected"
    monkeypatch.setenv("WECHAT_MCP_CACHE_DIR", str(renamed))
    assert cache.inspect("release")["state"] == "protected"
    old = VisionOCRBackend()._cache_binary_path()
    old.parent.mkdir(mode=0o700, parents=True)
    old.write_bytes(b"user asset")
    old.chmod(0o755)
    with pytest.raises(MaintenanceError):
        cache.review("vision")
    assert old.read_bytes() == b"user asset"


def test_only_one_confirmation_wins_and_handles_are_scoped(home):
    saved()
    plan = cache.review("release", scope="window-a")
    with pytest.raises(MaintenanceError):
        cache.clear(plan, scope="window-b", approved=True)

    def apply(_):
        try:
            return cache.clear(plan, scope="window-a", approved=True)["state"]
        except MaintenanceError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(apply, range(4)))
    assert results.count("cleared") == 1
    assert set(results) <= {"cleared", "cache_changed", "busy"}


def test_owner_cli_requires_the_exact_review_and_preserves_a_sibling_ledger(home):
    from click.testing import CliRunner

    from chatvault_mcp.cli import main

    release = saved()
    asset = release.parent / "outbound.sqlite"
    asset.write_bytes(b"owner's ledger")
    runner = CliRunner()

    def run(*args, input=None):
        return runner.invoke(main, ["maintenance", *args], input=input)

    assert run("cache").exit_code == 0
    assert run("preview", "../outbound.sqlite").exit_code == 2
    preview = run("preview", "release")
    assert preview.exit_code == 0 and release.exists()
    data = json.loads(preview.stdout)
    assert run("clear", input=preview.stdout).exit_code == 1
    tampered = dict(data, plan=dict(data["plan"], bytes=12345678))
    for bad in [
        json.dumps(tampered),
        json.dumps(dict(data, path=str(asset))),
        "{}",
        '{"plan":1,"plan":2}',
        "[" + " " * 4096,
    ]:
        res = run("clear", "--confirm", input=bad)
        assert res.exit_code == 1 and not res.stdout and str(asset) not in res.output
        assert release.is_file()
    assert run("clear", "--confirm", input=preview.stdout).exit_code == 0
    assert not release.exists() and asset.read_bytes() == b"owner's ledger"


def test_changed_provenance_and_recreated_vision_helper_are_protected(home, monkeypatch):
    path = compiled(monkeypatch)
    receipt = path.parent / ("." + path.name + ".receipt.json")
    proposal = cache.review("vision")
    receipt.write_bytes(b"{}")
    with pytest.raises(MaintenanceError):
        cache.clear(proposal, approved=True)
    assert path.exists()
    assert cache.inspect("vision")["state"] == "protected"
    path.write_bytes(b"replacement")
    assert cache.inspect("vision")["state"] == "protected"


def test_pathless_inventory_does_not_overwrite_unrecognized_or_linked_files(home):
    target = saved()
    target.write_text("unrecognized data")
    assert cache.inspect("release")["state"] == "protected"
    saved()
    assert target.read_text() == "unrecognized data"
    os.chmod(target.parent, 0o777)
    assert cache.inspect("release")["state"] == "protected"
    assert target.parent.stat().st_mode & 0o777 == 0o777


def test_failed_helper_never_removes_a_newer_caller_replacement(home, monkeypatch):
    helper = compiled(monkeypatch)
    original = helper.lstat()
    other = helper.with_name("replacement")
    other.write_bytes(b"keep despite an old failure")
    other.replace(helper)
    cache.discard_failed_vision(helper, original, custom=False)
    assert helper.read_bytes() == b"keep despite an old failure"


def test_second_refresh_is_consistent_and_owns_only_the_exact_release_file(home):
    path = saved()
    original = cache.review("release")
    saved()
    with pytest.raises(MaintenanceError, match="cache_changed"):
        cache.clear(original, approved=True)
    assert path.is_file() and list(path.parent.iterdir()) == [path]
    assert cache.inspect("release")["state"] == "ready"


def test_helper_publication_failure_never_installs_unmarked_executable(home, monkeypatch):
    target = VisionOCRBackend()._cache_binary_path()
    target.parent.mkdir(mode=0o700, parents=True)
    source = home / "compiled"
    source.write_bytes(b"generated only")
    source.chmod(0o700)

    def fail(*args, **kwargs):
        raise OSError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(cache.storage, "publish", fail)
        with pytest.raises(OSError):
            cache.install_vision(source, target)
    assert not target.exists() and source.is_file()
    with monkeypatch.context() as patch:
        original = os.link

        def fail_install(src, dst, **kwargs):
            if dst == target.name:
                fail()
            return original(src, dst, **kwargs)

        patch.setattr(cache.os, "link", fail_install)
        with pytest.raises(OSError):
            cache.install_vision(source, target)
    assert not target.exists() and source.is_file()
    cache.install_vision(source, target)
    assert cache.inspect("vision")["state"] == "ready"
    assert target.read_bytes() == b"generated only"


def test_unrecognized_old_receipt_or_io_failure_is_preserved(home, monkeypatch):
    target = VisionOCRBackend()._cache_binary_path()
    target.parent.mkdir(mode=0o700, parents=True)
    marker = target.with_name(f".{target.name}.receipt.json")
    marker.write_text(json.dumps({"schema": "wechat.vision-cache.v1", "source": target.name, "other": "preserve"}))
    source = home / "compiled"
    source.write_bytes(b"generated only")
    source.chmod(0o700)
    with pytest.raises(MaintenanceError, match="protected"):
        cache.install_vision(source, target)
    assert source.exists() and not target.exists() and "preserve" in marker.read_text()
    release = saved()
    plan = cache.review("release")

    def fail(*args, **kwargs):
        raise PermissionError()

    monkeypatch.setattr(cache.storage, "retire", fail)
    with pytest.raises(MaintenanceError, match="cleanup_incomplete"):
        cache.clear(plan, approved=True)
    assert release.exists()

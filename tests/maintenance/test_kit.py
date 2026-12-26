# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Only synthetic archive bytes and local temporary outputs. Never launch supplied files."""

import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from tools import kit_contents as contents
from tools import offline_kit as kit

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Native kits require POSIX")
VERSION = "1.2.3"


def sample(tmp_path):
    source = tmp_path / "input"
    source.mkdir(mode=0o700)
    for name in contents.artifacts(VERSION):
        artifact = source / name
        artifact.write_bytes(name.encode())
        artifact.chmod(0o700 if name in kit.NATIVE else 0o600)
    report = {
        "schema": kit.SCHEMA,
        "state": "offline_passed",
        "version": VERSION,
        "commit": "a" * 40,
        "files": kit.inventory(source, VERSION),
        "distribution": "local_development_kit",
        "configuration": "release",
        "swift": "6.2",
        "checks": {
            "runtime": {
                "version": VERSION,
                "installed_version": VERSION,
                "system": "Darwin",
                "system_version": "14.6",
                "architecture": "arm64",
                "python": "3.13.0",
                "sqlite": "3.45.0",
                "companion_protocol": 1,
                "desktop_protocol": 1,
            },
            "fixture_build": "demo-v1",
            "profiles": 2,
            "window": {
                "players": ["moments"],
                "views": 32,
                "menu_checks": 20,
                "maintenance_views": 6,
                "lock_accessibility_presses": 2,
                "native_actions": 3,
                "native_text_inputs": 2,
            },
            "stdio_tools": {"base": 9, "desktop": 17, "sandboxes": 44, "combined": 52},
            "maintenance": {
                "blank_home": "unchanged",
                "comparison": "offline",
                "cleanup": "release_only",
                "receipt_after_restart": "unknown_held",
            },
            "observations": [
                {"actor": actor, "capability": what, "result": result}
                for actor, after in [("synthetic_a", "denied"), ("synthetic_b", "ready")]
                for what, result in [
                    ("startup", "ready"),
                    ("restart", "ready"),
                    ("cross_profile", "denied"),
                    ("wrong_generation", "denied"),
                    ("desktop_status", "ok"),
                    ("after_a_revoked", after),
                ]
            ],
        },
        "external_dispatch": False,
        "client_build": None,
        "gates": kit.GATES,
    }
    return source, report


def test_integrity_check_is_read_only_requires_an_independent_digest_and_never_replaces(tmp_path, monkeypatch):
    source, report = sample(tmp_path)
    output = tmp_path / "output"
    marker = tmp_path / "asset"
    marker.write_bytes(b"keep")
    sha = kit.store(source, output, report)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("executed a supplied artifact"))
    assert kit.check_output(output, sha) == report
    with pytest.raises(FileExistsError):
        kit.store(source, output, report)
    for name in ("../file", "/an/absolute/file", "file//name", r"bad\name", "a/./b"):
        with pytest.raises(kit.InvalidBuild):
            contents.path_of(name)
    with pytest.raises(kit.InvalidBuild, match="digest"):
        kit.check_output(output, "0" * 64)
    extra = output / "unexpected"
    extra.write_bytes(b"other")
    with pytest.raises(kit.InvalidBuild):
        kit.check_output(output, sha)
    extra.unlink()
    selected = output / kit.NATIVE[0]
    selected.write_bytes(b"replacement")
    with pytest.raises(kit.InvalidBuild):
        kit.check_output(output, sha)
    selected.unlink()
    selected.symlink_to(marker)
    with pytest.raises(kit.InvalidBuild):
        kit.check_output(output, sha)
    assert marker.read_bytes() == b"keep"


@pytest.mark.parametrize(
    "changed",
    [
        {"gates": {}},
        {"external_dispatch": True},
        {"client_build": "other"},
        {"state": "verified"},
        {"configuration": "debug"},
        {"distribution": "public_release"},
        {"swift": ""},
        {"schema": "unknown"},
    ],
)
def test_offline_report_cannot_assert_client_support(tmp_path, changed):
    source, report = sample(tmp_path)
    path = source / kit.REPORT
    raw = json.dumps({**report, **changed}).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    with pytest.raises(kit.InvalidBuild, match="verification scope"):
        kit.check_output(source, contents.digest(raw))


def test_interrupted_or_changed_build_has_no_completion_record(tmp_path):
    source, report = sample(tmp_path)
    output = tmp_path / "out"
    (source / kit.NATIVE[1]).write_text("different")
    with pytest.raises(kit.InvalidBuild, match="changed"):
        kit.store(source, output, report)
    assert not (output / kit.REPORT).exists()
    with pytest.raises(FileExistsError):
        kit.store(source, output, report)


@pytest.mark.parametrize("names", [["../outside"], ["one", "one"], ["other"], [], ["link"]])
def test_unknown_duplicate_link_and_missing_source_files_are_rejected(tmp_path, names):
    archive = tmp_path / "source.tar"
    with tarfile.open(archive, "w") as out:
        for name in names:
            item = tarfile.TarInfo(name)
            if name == "link":
                item.type = tarfile.SYMTYPE
                item.linkname = "outside"
            else:
                item.size = 1
            out.addfile(item, io.BytesIO(b"a"))
    with pytest.raises(kit.InvalidBuild):
        contents.extract(archive, tmp_path / "dest", {"one"} if names != ["link"] else {"link"})
    assert not (tmp_path / "outside").exists()


def test_cannot_certify_a_dirty_checkout_or_mixed_versions(tmp_path, monkeypatch):
    def dirty(*args):
        if args[0] == "rev-parse":
            return str(kit.ROOT).encode()
        return b" M src/file"

    monkeypatch.setattr(kit, "git", dirty)
    with pytest.raises(kit.InvalidBuild, match="clean checkout"):
        kit.revision()
    manifest = {"version": VERSION, "packages": [{"identifier": contents.PROJECT, "version": "1.0.0"}]}
    (tmp_path / "server.json").write_text(json.dumps(manifest))
    with pytest.raises(kit.InvalidBuild, match="metadata mismatch"):
        contents.version_of(tmp_path)


def test_clean_child_environment_excludes_ambient_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: str(tmp_path / "cache"))
    monkeypatch.setenv("SYNTHETIC_SENTINEL", "yes")
    env = kit.environment(tmp_path, "uv")
    assert "SYNTHETIC_SENTINEL" not in env and "PYTHONPATH" not in env
    assert env["WECHAT_MCP_NO_UPDATE_CHECK"] == env["UV_OFFLINE"] == "1"
    assert Path(env["HOME"]).parent == Path(env["UV_PROJECT_ENVIRONMENT"]).parent == tmp_path
    assert env["UV_PYTHON_DOWNLOADS"] == "never"


@pytest.mark.parametrize(
    "scope,key,value",
    [
        ("runtime", "version", "2.3.4"),
        ("runtime", "desktop_protocol", 2),
        ("window", "players", []),
        ("window", "native_actions", 0),
        ("window", "lock_accessibility_presses", 0),
        ("maintenance", "receipt_after_restart", "sent"),
        ("stdio_tools", "combined", 53),
    ],
)
def test_incomplete_kit_evidence_does_not_create_an_output(tmp_path, scope, key, value):
    folder, report = sample(tmp_path)
    target = tmp_path / "result"
    report["checks"][scope][key] = value
    with pytest.raises(kit.InvalidBuild, match="Incomplete"):
        kit.store(folder, target, report)
    assert not target.exists()


def test_both_login_observations_are_required_and_distinct(tmp_path):
    folder, report = sample(tmp_path)
    rows = report["checks"]["observations"]
    rows[-1] = rows[-2]
    with pytest.raises(kit.InvalidBuild, match="Missing scoped"):
        kit.store(folder, tmp_path / "result", report)


def test_backend_retry_only_handles_an_offline_parser_resolution_failure(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    monkeypatch.setattr(kit, "sys", SimpleNamespace(version_info=(3, 10), stderr=sys.stderr))
    error = b"missing tomli because the network was disabled"

    def failure(cmd, **args):
        return subprocess.CompletedProcess(cmd, 1, b"", error)

    monkeypatch.setattr(subprocess, "run", failure)
    command = ["uv", "--offline", "build"]
    with pytest.raises(kit.MissingBuildParser):
        kit.run("package", command, tmp_path, {})
    for other in (command + ["--no-build-isolation"], ["uv", "--offline", "sync"]):
        with pytest.raises(kit.InvalidBuild, match="Failed check"):
            kit.run("package", other, tmp_path, {})
    error = b"no wheel"
    with pytest.raises(kit.InvalidBuild, match="Failed check"):
        kit.run("package", command, tmp_path, {})

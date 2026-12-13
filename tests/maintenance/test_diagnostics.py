# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import json

from click.testing import CliRunner

from tests.companion.test_connections import publish, rows
from wechat_mcp import __version__
from wechat_mcp.cli import main
from wechat_mcp.desk.store import initialize
from wechat_mcp.maintenance import diagnostics
from wechat_mcp.social.workspace import initialize as social


def codes(result):
    return {row["id"]: row["code"] for row in result["checks"]}


def test_startup_without_profile_never_reads_user_configuration(home, monkeypatch):
    monkeypatch.setattr(diagnostics, "_installed", lambda: __version__)
    runner = CliRunner()
    report = runner.invoke(main, ["maintenance", "diagnose", "--strict"])
    assert report.exit_code == 0 and not list(home.iterdir())
    data = json.loads(report.output)
    assert codes(data) == {"python": "ok", "package": "ok", "search": "ok"}
    assert not data["client_accessed"] and not data["network_used"]
    info = runner.invoke(main, ["maintenance", "about"])
    assert info.exit_code == 0 and json.loads(info.output)["version"] == __version__
    monkeypatch.setattr(diagnostics, "_installed", lambda: "0.0.0")
    report = runner.invoke(main, ["maintenance", "diagnose", "--strict"])
    assert report.exit_code == 1 and codes(json.loads(report.stdout))["package"] == "version_mismatch"
    assert not list(home.iterdir())


def test_diagnostics_select_bound_instance_and_never_report_identity(profile, binary, monkeypatch):
    monkeypatch.setattr(diagnostics, "_installed", lambda: __version__)
    social(profile)
    initialize(profile)

    def run():
        info = diagnostics.diagnose(profile=profile.root, companion=binary)
        assert all(
            k not in json.dumps(info) for k in ("wxid_", profile.account, str(profile.root), "demo-alpha", "@chatroom")
        )
        return info

    before = run()
    assert before["state"] == "ready", before
    (first,) = rows(profile)
    other = dict(first, id="other")
    publish(profile, dict(first, connected=False), other)
    assert codes(run())["workspace"] == "disconnected"
    publish(profile, dict(first, generation=2), other)
    assert codes(run())["workspace"] == "wrong_login"
    publish(profile, dict(first, build="different"), other)
    assert codes(run())["workspace"] == "unsupported_build"
    profile.update(enabled=False)
    assert codes(run())["workspace"] == "disabled"


def test_unauthorized_or_missing_stores_are_not_repaired(profile, binary):
    root = profile.root
    assert diagnostics.diagnose(profile=root, companion=binary)["state"] == "blocked"
    assert not (root / "desktop").exists()
    assert codes(diagnostics.diagnose(profile=root))["workspace"] == "companion_required"
    bad = root / "unexpected-name"
    bad.symlink_to(binary)
    assert codes(diagnostics.diagnose(profile=root, companion=bad))["companion"] == "untrusted_executable"
    social(profile)
    initialize(profile)
    store = profile.root / "desktop" / "desk.sqlite"
    journal = store.with_suffix(".sqlite-journal")
    journal.write_bytes(b"keep intact")
    snapshot = store.read_bytes()
    assert codes(diagnostics.diagnose(profile=root, companion=binary))["workspace"] == "store_busy"
    assert journal.read_bytes() == b"keep intact" and store.read_bytes() == snapshot


def test_strict_diagnostics_for_invalid_binary_metadata(monkeypatch, tmp_path):
    item = tmp_path / "wechat-desk"
    item.write_bytes(b"no execution")
    monkeypatch.setattr(diagnostics, "executable_path", lambda p: item)
    for change, reason in [
        ({"version": "999.0.0"}, "version_mismatch"),
        ({"protocol": "42"}, "unsupported_protocol"),
        ({"product": "other"}, "wrong_product"),
    ]:
        payload = {"product": "wechat-desk", "protocol": "1", "version": __version__, **change}

        monkeypatch.setattr(diagnostics, "component_report", lambda source, body=payload: json.dumps(body).encode())
        assert codes(diagnostics.diagnose(app=item))["desktop"] == reason


def test_component_size_and_timeout_are_bounded(tmp_path):
    import os

    import pytest

    from wechat_mcp.maintenance.common import MaintenanceError

    if os.name != "posix":
        pytest.skip("Component checks require POSIX executables")
    item = tmp_path / "wechat-desk"
    item.write_text('#!/bin/sh\n[ "$1" = "--build-info" ] && [ -z "$HOME" ] && printf ready\n')
    item.chmod(0o700)
    assert diagnostics.component_report(item) == b"ready"
    item.write_text("#!/bin/sh\nprintf '%5000s' data\n")
    with pytest.raises(MaintenanceError, match="invalid_document"):
        diagnostics.component_report(item)
    item.write_text("#!/bin/sh\nexec /bin/sleep 3\n")
    with pytest.raises(MaintenanceError, match="component_unavailable"):
        diagnostics.component_report(item, timeout=0.1)


def test_diagnostic_store_change_does_not_report_ready(profile, binary, monkeypatch):
    import os

    social(profile)
    initialize(profile)
    stamp = diagnostics._store_stamp
    visits = []

    def race(path):
        if visits:
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns - 1_000_000_000))
        visits.append(path)
        return stamp(path)

    monkeypatch.setattr(diagnostics, "_store_stamp", race)
    report = diagnostics.diagnose(profile=profile.root, companion=binary)
    assert report["state"] == "blocked" and codes(report)["workspace"] == "store_changed"


def test_store_schema_mismatch_is_distinct_from_a_crossed_workspace(profile, binary):
    import sqlite3
    from contextlib import closing

    social(profile)
    initialize(profile)
    path = profile.root / "desktop/desk.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE owner SET version=2")
        for i in range(75):
            db.execute(f"CREATE TABLE extension_{i}(id INTEGER)")
    before = path.read_bytes()
    report = diagnostics.diagnose(profile=profile.root, companion=binary)
    assert codes(report)["workspace"] == "unsupported_store" and report["state"] == "blocked"
    assert path.read_bytes() == before

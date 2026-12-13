# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Offline comparisons and a fake connection to the one permitted release endpoint."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest
from click.testing import CliRunner

from wechat_mcp import __version__, update
from wechat_mcp.cli import main
from wechat_mcp.maintenance import releases
from wechat_mcp.maintenance.common import MaintenanceError


def published(version=__version__):
    tag = "v" + version
    return {"tag_name": tag, "draft": False, "prerelease": False, "html_url": f"{releases.PROJECT}/releases/tag/{tag}"}


class Response:
    def __init__(self, content, status=200):
        self.content = content
        self.status = status

    def read(self, limit):
        assert limit == releases.MAX_RESPONSE + 1
        return self.content[:limit]


@pytest.fixture
def fake(monkeypatch, home):
    monkeypatch.delenv(update.ENV_DISABLE, raising=False)
    monkeypatch.delenv("CI", raising=False)
    opened = []

    class Connection:
        def __init__(self, host, timeout):
            assert host == "api.github.com" and 0 < timeout <= 5
            opened.append(self)
            self.closed = False

        def request(self, method, path, headers):
            assert method == "GET" and path == f"/repos/{update.REPO}/releases/latest"
            assert set(headers) == {"Accept", "User-Agent"}

        def getresponse(self):
            return Connection.response

        def close(self):
            self.closed = True

    Connection.response = Response(json.dumps(published("9.1.0")).encode())
    Connection.opened = opened
    monkeypatch.setattr(releases.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Unexpected subprocess"))
    monkeypatch.setattr(
        update, "_spawn_background_refresh", lambda *a, **k: pytest.fail("Unexpected background request")
    )
    monkeypatch.setattr(update, "run_upgrade", lambda *a, **k: pytest.fail("Install not permitted"))
    return Connection


def test_stdin_and_missing_cache_do_not_request_or_write(home, fake):
    assert releases.cached()["state"] == "not_checked"
    assert not update.should_check_updates("maintenance", env={}, stderr=type("Out", (), {"isatty": lambda s: True})())
    for version, state, newer in [
        (__version__, "current", False),
        ("0.0.1", "ahead", False),
        ("99.0.0", "available", True),
    ]:
        result = CliRunner().invoke(
            main, ["maintenance", "updates", "--from-stdin"], input=json.dumps(published(version))
        )
        assert result.exit_code == 0, result.output
        report = json.loads(result.output)
        assert report["state"] == state and report["update_available"] is newer
        assert not report["network_used"] and not report["cached"]
    assert not fake.opened and list(home.iterdir()) == []


@pytest.mark.parametrize(
    "change",
    [
        {"tag_name": "v1.2.3-rc1"},
        {"tag_name": "v1.2\n3"},
        {"tag_name": "v01.2.3"},
        {"tag_name": 123},
        {"tag_name": "v1.2.3 " + "x" * 4000},
        {"html_url": "https://elsewhere.invalid/releases/tag/v1.2.3"},
        {"html_url": releases.PROJECT + "/releases/tag/v1.2.4"},
        {"draft": True},
        {"prerelease": True},
        {"draft": 0},
        {"prerelease": None},
    ],
)
def test_non_final_wrong_project_or_ambiguous_release_is_rejected(change, home):
    with pytest.raises(MaintenanceError):
        releases.check("supplied", release={**published("1.2.3"), **change})
    assert not list(home.iterdir())


def test_explicit_check_caches_only_project_metadata_and_handles_clock_skew(fake, home):
    payload = {
        **published("9.1.0"),
        "body": "untrusted content",
        "assets": [{"browser_download_url": "https://elsewhere.invalid/not-a-wheel"}],
    }
    fake.response = Response(json.dumps(payload).encode())
    result = releases.check("github")
    assert result["state"] == "available" and result["cached"]
    path = update.default_cache_path()
    assert not any(x in path.read_text() for x in ("untrusted", "elsewhere"))
    assert os.name != "posix" or path.stat().st_mode & 0o777 == 0o600
    assert releases.cached(result["checked_at"])["state"] == "available"
    for value in [-1, update.CHECK_INTERVAL_SECONDS]:
        snapshot = releases.cached(result["checked_at"] + value)
        assert snapshot["state"] == "stale" and snapshot["update_available"] is None
    assert len(fake.opened) == 1 and fake.opened[0].closed


def test_no_redirect_or_installer_on_failed_check(fake, home, monkeypatch):
    releases.check("github")
    file = update.default_cache_path()
    before = file.read_bytes()
    for reply in [
        Response(before, 302),
        Response(b"no", 404),
        Response(b"x" * (releases.MAX_RESPONSE + 1)),
        Response(b'{"tag_name":"first","tag_name":"second"}'),
        Response(b"not-json"),
        Response(b'{"draft":NaN}'),
        Response(json.dumps(published("0.1.0rc2")).encode()),
    ]:
        fake.response = reply
        with pytest.raises(MaintenanceError):
            releases.check("github")
        assert fake.opened[-1].closed and file.read_bytes() == before
    monkeypatch.setattr(fake, "getresponse", lambda self: (_ for _ in ()).throw(TimeoutError("internal detail")))
    error = CliRunner().invoke(main, ["maintenance", "updates", "--github"])
    assert error.exit_code == 1 and "internal detail" not in error.output and "update_unavailable" in error.output
    assert file.read_bytes() == before


def test_disabled_or_ci_disallows_network_including_explicit_click(fake, monkeypatch):
    for env in ("CI", update.ENV_DISABLE):
        monkeypatch.setenv(env, "1")
        with pytest.raises(MaintenanceError, match="updates_disabled"):
            releases.check("github")
        monkeypatch.delenv(env)
    assert not fake.opened


def test_bad_or_partial_legacy_record_cannot_be_an_authoritative_check(home, fake):
    file = update.default_cache_path()
    file.parent.mkdir(parents=True, mode=0o700)
    file.write_text(json.dumps({"latest_version": "9.1.0", "checked_at": int(time.time())}))
    assert releases.cached()["state"] == "invalid_cache"
    assert releases.check("github")["cached"] is False
    assert file.is_file() and "release_url" not in file.read_text()
    assert CliRunner().invoke(main, ["maintenance", "updates", "--from-stdin", "--github"]).exit_code == 2


def test_legacy_writer_and_prerelease_installation(fake, home, monkeypatch):
    path = update.default_cache_path()
    tag = "v1.2.3"
    remote = update.ReleaseInfo(
        tag,
        "1.2.3",
        f"{releases.PROJECT}/releases/tag/{tag}",
        f"{releases.PROJECT}/releases/download/{tag}/popcornnn_wechat_mcp-1.2.3-py3-none-any.whl",
    )
    payload = update.refresh_cache(path, fetch_fn=lambda **kwargs: remote)
    assert releases.validate_cache(path.read_bytes()) == payload
    for local in ("1.2.3rc1", "1.2.3.dev1", "1.2.3b1"):
        monkeypatch.setattr(releases, "__version__", local)
        assert releases.cached()["state"] == "available"
        assert releases.check("supplied", release=published("1.2.3"))["state"] == "available"
    assert not fake.opened


def test_background_worker_skips_unrecognized_fresh_and_disabled_caches(home, fake, monkeypatch):
    import sys

    path = update.default_cache_path()
    monkeypatch.setattr(sys, "argv", ["worker", "--refresh-cache", "--cache-path", str(path)])
    calls = []

    def refresh(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(update, "refresh_cache", refresh)
    assert update._cli_entry() == 0 and len(calls) == 1
    assert releases.check("github")["cached"]
    assert update._cli_entry() == 0 and len(calls) == 1
    data = json.loads(path.read_bytes())
    path.write_text(json.dumps(dict(data, checked_at=10)))
    assert update._cli_entry() == 0 and len(calls) == 2
    for record in (b"not-json", b'{"latest_version":"1.2.3","checked_at":10}', b"{}"):
        path.write_bytes(record)
        assert update._cli_entry() == 0 and len(calls) == 2
        assert path.read_bytes() == record
    path.unlink()
    monkeypatch.setenv(update.ENV_DISABLE, "1")
    assert update._cli_entry() == 0 and len(calls) == 2

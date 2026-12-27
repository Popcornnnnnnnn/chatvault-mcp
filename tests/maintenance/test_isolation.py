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

"""Two-config storage checks are explicit, local and free of sensitive output."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.maintenance.common import MaintenanceError
from chatvault_mcp.maintenance.isolation import compare_storage

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Private POSIX configuration files")
FIELDS = ("decrypted_dir", "runtime_dir", "keys_file", "decoded_image_dir", "audio_export_dir", "media_export_dir")


@pytest.fixture(autouse=True)
def private_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in tuple(os.environ):
        if key.startswith("WECHAT_") or key == "SUDO_USER":
            monkeypatch.delenv(key)
    monkeypatch.setenv("WECHAT_MCP_NO_UPDATE_CHECK", "1")

    def no_discovery():
        pytest.fail("An isolation check must not discover accounts")

    monkeypatch.setattr("chatvault_mcp.config.discover_accounts", no_discovery)


def config(root: Path, label: str, *, scoped=True, **overrides) -> Path:
    local = root / label
    local.mkdir(mode=0o700, exist_ok=True)
    data = {"db_dir": str(local / "source/db_storage"), "summary_api_key": "omit-this-fixture"}
    if scoped:
        data.update({key: str(local / key) for key in FIELDS})
    path = local / "config.json"
    path.write_text(json.dumps({**data, **overrides}))
    path.chmod(0o600)
    return path


def run(left, right):
    result = CliRunner().invoke(main, ["maintenance", "isolation", str(left), str(right), "--strict"])
    assert not any(s in result.output for s in (str(left.parent), str(right.parent), "omit-this-fixture"))
    return result


def test_omitted_directories_collide_and_private_configs_do_not_create_stores(tmp_path):
    left, right = [config(tmp_path, name, scoped=False) for name in ("alpha", "bravo")]
    result = run(left, right)
    assert result.exit_code == 1
    report = json.loads(result.output)
    assert report["state"] == "blocked"
    assert set(FIELDS) <= {p["left"] for p in report["conflicts"] if p["left"] == p["right"]}
    left, right = [config(tmp_path, name) for name in ("alpha", "bravo")]
    before = set(tmp_path.rglob("*"))
    result = run(left, right)
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["state"] == "ready" and report["conflicts"] == []
    assert report["scope"] == "configured_paths_only"
    assert not report["native_verified"] and not report["external_dispatch"]
    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize(
    ("variable", "field"),
    [
        ("WECHAT_MEDIA_EXPORT_DIR", "media_export_dir"),
        ("CHATVAULT_MCP_HTTP_TOKEN_FILE", "mcp_http_token"),
        ("WECHAT_RUNTIME_DIR", "runtime_dir"),
        ("WECHAT_SEND_LEDGER", "outbound_ledger"),
        ("WECHAT_RECALL_ARCHIVE_PATH", "recall_archive_path"),
        ("WECHAT_IMPORTED_ARCHIVE_PATH", "imported_archive_path"),
        ("WECHAT_DB_DIR", "wechat_base_dir"),
    ],
)
def test_shared_override_blocks_separate_settings(tmp_path, monkeypatch, variable, field):
    left, right = [config(tmp_path, name) for name in ("alpha", "bravo")]
    monkeypatch.setenv(variable, str(tmp_path / "shared" / "overridden.sqlite"))
    result = run(left, right)
    assert result.exit_code == 1
    assert {"left": field, "right": field} in json.loads(result.output)["conflicts"]


def test_aliases_and_nested_cross_role_overlaps(tmp_path):
    a = config(tmp_path, "alpha")
    actual = a.parent / "runtime_dir"
    actual.mkdir()
    alias = tmp_path / "link"
    alias.symlink_to(actual, target_is_directory=True)
    left_keys = a.parent / "keys_file"
    left_keys.write_text("fixture only")
    other = tmp_path / "linked"
    os.link(left_keys, other)
    b = config(
        tmp_path,
        "bravo",
        media_export_dir=str(alias / "output"),
        keys_file=str(other),
        decrypted_dir=str(a.parent / "DECODED_image_dir"),
    )
    conflicts = compare_storage(a, b)["conflicts"]
    assert {"left": "runtime_dir", "right": "media_export_dir"} in conflicts
    assert {"left": "keys_file", "right": "keys_file"} in conflicts
    case_alias = {"left": "decoded_image_dir", "right": "decrypted_dir"}
    assert (case_alias in conflicts) == (sys.platform == "darwin")


def test_missing_source_unsafe_file_and_implicit_lookup_cannot_pass(tmp_path, monkeypatch):
    a, b = [config(tmp_path, name) for name in ("alpha", "bravo")]
    monkeypatch.setenv("WECHAT_WXID", "unwanted-selection")
    with pytest.raises(MaintenanceError, match="implicit_discovery_disabled"):
        compare_storage(a, b)
    monkeypatch.delenv("WECHAT_WXID")
    b.chmod(0o644)
    assert run(a, b).exit_code == 1
    assert b.stat().st_mode & 0o777 == 0o644
    b.chmod(0o600)
    for bad in ("{}", '{"db_dir":"one","db_dir":"two"}', '{"db_dir":true}', "not json"):
        b.write_text(bad)
        assert run(a, b).exit_code == 1


@pytest.mark.parametrize("change", ["storage", "config"])
def test_replaced_config_or_storage_during_check_is_refused(tmp_path, monkeypatch, change):
    from chatvault_mcp.maintenance import isolation

    a, b = [config(tmp_path, name) for name in ("alpha", "bravo")]
    original = isolation.private_bytes
    calls = 0

    def edit(path, limit):
        nonlocal calls
        calls += 1
        if calls == 3:  # Both configurations have been resolved, just before revalidation.
            if change == "storage":
                (a.parent / "runtime_dir").mkdir()
            else:
                a.write_text("{}")
        return original(path, limit)

    monkeypatch.setattr(isolation, "private_bytes", edit)
    with pytest.raises(MaintenanceError, match=change + "_changed"):
        compare_storage(a, b)
    b.unlink()
    with pytest.raises(MaintenanceError, match="storage_check_unavailable") as info:
        compare_storage(a, b)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_shared_token_file_identity_blocks_distinct_runtimes(tmp_path):
    a, b = [config(tmp_path, name) for name in ("alpha", "bravo")]
    for base in (a, b):
        (base.parent / "runtime_dir").mkdir()
    first = a.parent / "runtime_dir/api-token"
    first.touch()
    os.link(first, b.parent / "runtime_dir/mcp-http-token")
    report = compare_storage(a, b)
    assert {"left": "api_token", "right": "mcp_http_token"} in report["conflicts"]

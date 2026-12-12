# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

import hashlib
import json
import stat
import zipfile
from pathlib import Path

import pytest
from click.testing import CliRunner

from tests.social.conftest import LOGIN
from tests.social.helpers import approve, request
from tests.social.test_stdio import cli, initialize
from wechat_mcp.cli import main
from wechat_mcp.social.demo import ALICE, PEER


def args(root, binary):
    return ["companion", "social", "--profile", str(root), "--companion", str(binary)]


@pytest.mark.parametrize(
    "language,heading,error", [("zh", "联系人 2", "选择无效"), ("en", "People 2", "Invalid selection")]
)
def test_interactive_picker_disambiguates_names(tmp_path, binary, language, heading, error):
    root = tmp_path / "alpha"
    initialize(root)
    command = [
        *args(root, binary),
        "pick",
        "--instance",
        LOGIN.instance,
        "--generation",
        "1",
        "--language",
        language,
        "--limit",
        "1",
    ]
    result = CliRunner().invoke(main, command, input="g\na\n/alice\n3\nn\nb\nn\n1\n")
    assert result.exit_code == 0, result.output
    assert heading in result.stderr and error in result.stderr
    assert f"[{ALICE}]" in result.stderr and f"[{PEER}]" in result.stderr
    assert json.loads(result.stdout)["selection"]["id"] == PEER
    cancelled = CliRunner().invoke(main, command, input="q\n")
    assert json.loads(cancelled.stdout)["state"] == "cancelled"


def test_picker_rechecks_policy_after_human_input(social, profile, binary, monkeypatch):
    def choose(*args, **kwargs):
        profile.update(conversations=[social.workspace.actor, ALICE, PEER])
        return "1"

    monkeypatch.setattr("click.prompt", choose)
    command = [
        *args(profile.root, binary),
        "pick",
        "--instance",
        LOGIN.instance,
        "--generation",
        "1",
        "--query",
        "Alice",
    ]
    result = CliRunner().invoke(main, command)
    assert result.exit_code == 1 and "selection_changed" in result.stderr and not result.stdout


def test_cli_strict_input_and_safe_errors(tmp_path, binary):
    root = tmp_path / "alpha"
    initialize(root)
    runner = CliRunner()
    command = args(root, binary)
    raw = json.dumps(LOGIN.model_dump())
    for payload in (
        "[]",
        "{" + " " * 65536 + "}",
        '{"login":' + raw + ',"login":' + raw + "}",
        '{"login":' + raw + ',"limit":"20"}',
        '{"login":' + raw + ',"path":"private-text"}',
    ):
        result = runner.invoke(main, [*command, "search"], input=payload)
        assert result.exit_code == 2
        assert not result.stdout and "private-text" not in result.stderr and "Traceback" not in result.stderr
    for op in ("preview", "simulate", "operation_get", "archive", "archive_read", "send"):
        result = runner.invoke(main, [*command, op], input="{}")
        assert result.exit_code == 2 and not result.stdout


def test_owner_save_and_reopen_receipt_across_cli_calls(tmp_path, binary):
    root = tmp_path / "alpha"
    initialize(root)
    command = args(root, binary)
    login = LOGIN.model_dump()
    selection = {"login": login, "author": ALICE, "include_media": True}
    saved = cli(*command, "save", payload={"selection": selection})
    path = Path(saved["path"])
    assert saved["state"] == "partial" and saved["posts"] == saved["missing"] == 1
    assert path.parent == root / "social-exports"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert hashlib.sha256(path.read_bytes()).hexdigest() == saved["sha256"]
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["posts"][0]["author"] == ALICE and "location" not in manifest["posts"][0]
    req = request("contact_setting", ALICE, setting="starred", enabled=True).model_dump()
    preview = cli(*command, "preview", "--sandbox", payload={"request": req})
    result = cli(*command, "simulate", "--sandbox", payload={"request": req, "approval": approve(preview).model_dump()})
    assert result["state"] == "simulated" and result["fixture_verified"]
    assert result == cli(
        *command, "operation_get", "--sandbox", payload={"login": login, "idempotency_key": req["idempotency_key"]}
    )
    person = cli(*command, "profile", payload={"login": login, "contact_id": ALICE, "fields": ["starred"]})
    assert person["starred"] is True and person["revision"] == 2


@pytest.mark.parametrize("label", ["guest", "pending", "peer"])
def test_demo_profile_labels_do_not_collide_with_fixture_names(tmp_path, binary, label):
    root = tmp_path / label
    initialize(root)
    directory = cli(*args(root, binary), "search", payload={"login": {"instance": "demo-" + label, "generation": 1}})
    assert directory["total"] == 13 and len({item["id"] for item in directory["items"]}) == 13


def test_picker_marks_clipped_names_and_strips_controls():
    from wechat_mcp.social.picker import line

    assert line("Name\x1b\n") == "Name  "
    assert line("名" * 80) == "名" * 71 + "…"

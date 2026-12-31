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

"""Exercise the group digest CLI against a synthetic, offline snapshot."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.crypto.sync import SyncSummary, write_sync_status_file
from chatvault_mcp.daemon import DEFAULT_STATUS_REL
from tests.fixtures.wechat_generator import SyntheticWeChatFixture

ROOM = "team@chatroom"
OTHER = "other@chatroom"
DAY = "2025-03-09"
SINCE = int(datetime.fromisoformat(f"{DAY}T00:00:00+08:00").timestamp())
UNTIL = SINCE + 86400
LONG_TEXT = "日报" * 700
SERVER_ID = 2**53 + 1
ARGS = ["--group", ROOM, "--date", DAY]


@pytest.fixture
def snapshot(isolated_account_root, monkeypatch):
    monkeypatch.chdir(isolated_account_root)
    for name in tuple(os.environ):
        if name.startswith(("CHATVAULT_", "WECHAT_")):
            monkeypatch.delenv(name)

    db = SyntheticWeChatFixture(isolated_account_root / "snapshot")
    names = {ROOM: "Team", OTHER: "Private team", "wxid_alice": "Alice", "wxid_bob": "Bob"}
    db.build_contact_db([{"username": username, "nick_name": name} for username, name in names.items()])
    db.build_session_db([{"username": username, "last_timestamp": UNTIL} for username in names])

    def row(offset, text, *, chat=ROOM, sender="wxid_alice", kind=1):
        return dict(
            chat=chat,
            sender=sender,
            type=kind,
            content=f"{sender}:\n{text}",
            create_time=SINCE + offset,
            server_id=SERVER_ID + offset,
        )

    db.build_shards(
        {
            0: [
                row(86400, "next day"),
                row(86399, "last second", sender="wxid_bob"),
                row(1, "photo", kind=3),
                row(2, "voice", kind=34),
                row(3, "link", kind=49),
                row(4, "notice", kind=10000),
                row(5, "<msg><img /></msg>"),
                row(6, "other group", chat=OTHER),
                row(7, "direct message", chat="wxid_alice"),
                row(8, "video", kind=43),
                row(9, "sticker", kind=47),
                row(10, "contact card", kind=42),
                {**row(11, "file", kind=49), "subtype": 6},
                {**row(12, "forwarded chat", kind=49), "subtype": 19},
            ],
            1: [row(-1, "previous day"), {**row(0, LONG_TEXT), "compression": "zstd"}],
        },
        num_shards=2,
    )
    config = {"decrypted_dir": str(db.root), "excluded_groups": [OTHER], "excluded_contacts": ["wxid_bob"]}
    Path("privacy.json").write_text(json.dumps(config), encoding="utf-8")
    return ["--db-dir", str(db.root)]


def digest(*args):
    result = CliRunner().invoke(main, ["group-digest", *args])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.output)


def test_local_day_exact_groups_and_complete_text(snapshot, monkeypatch):
    from chatvault_mcp.db import reader

    # Check scope before decoding, including the mislabeled XML row rejected later.
    decoded = []
    decode = reader._fast_decode

    def record_decode(*args, **kwargs):
        content = decode(*args, **kwargs)
        decoded.append(content)
        return content

    monkeypatch.setattr(reader, "_fast_decode", record_decode)
    data = digest(*snapshot, *ARGS, "--group", "absent@chatroom")
    assert decoded == [f"wxid_alice:\n{LONG_TEXT}", "wxid_alice:\n<msg><img /></msg>", "wxid_bob:\nlast second"]
    assert data["schema"] == "chatvault.group-digest.v1"
    assert (data["timezone"], data["date"]) == ("Asia/Shanghai", DAY)
    assert (data["since"], data["until"]) == (SINCE, UNTIL)
    assert data["since_iso"] == "2025-03-09T00:00:00+08:00"
    assert data["until_iso"] == "2025-03-10T00:00:00+08:00"
    team, missing = data["groups"]
    assert team["session"] == ROOM and team["display_name"] == "Team" and team["found"] is True
    assert team["text_message_count"] == 2
    first, last = team["messages"]
    assert first["text"] == LONG_TEXT
    assert (first["sender"], first["sender_display_name"]) == ("wxid_alice", "Alice")
    assert (first["server_id"], first["server_id_str"]) == (SERVER_ID, str(SERVER_ID))
    assert (first["timestamp"], first["time_iso"]) == (SINCE, data["since_iso"])
    assert (last["timestamp"], last["text"]) == (UNTIL - 1, "last second")
    assert missing["session"] == "absent@chatroom" and missing["found"] is False
    assert missing["messages"] == [] and missing["text_message_count"] == 0


def test_scoped_privacy_and_explicit_override(snapshot):
    args = ["-c", "privacy.json", *ARGS, "--group", OTHER]
    data = digest(*args)
    team, hidden = data["groups"]
    assert team["text_message_count"] == 1 and team["messages"][0]["text"] == LONG_TEXT
    assert hidden["found"] is False and hidden["messages"] == [] and hidden["text_message_count"] == 0
    for excluded in ("wxid_bob", "Bob", "last second", "Private team", "other group"):
        assert excluded not in json.dumps(data)
    team, other = digest(*args, "--include-hidden")["groups"]
    assert [msg["sender"] for msg in team["messages"]] == ["wxid_alice", "wxid_bob"]
    assert other["found"] is True and other["messages"][0]["text"] == "other group"


def test_unresolved_sender_cannot_bypass_contact_exclusion(snapshot):
    with closing(sqlite3.connect(Path(snapshot[1]) / "message/message_0.db")) as db, db:
        db.execute("DELETE FROM Name2Id WHERE user_name = 'wxid_bob'")
    (team,) = digest("-c", "privacy.json", *ARGS)["groups"]
    assert [m["sender"] for m in team["messages"]] == ["wxid_alice"]


def test_pinned_grant_blocks_snapshot_substitution_and_revocation(snapshot):
    root = Path(snapshot[1])
    grant = {"kind": "local", "id": "synthetic", "active": True}
    config = {
        "source_grant": grant, "wxid": "test_account", "db_dir": str(root / "test_account/db_storage"),
        "decrypted_dir": str(root), "runtime_dir": str(root / "runtime"),
        "keys_file": str(root / "keys.json"), "imported_archive_path": str(root / "archive.sqlite"),
    }
    path = Path("pinned.json")
    path.write_text(json.dumps(config), encoding="utf-8")
    args = ["-c", str(path), *ARGS, "--include-hidden"]
    assert digest(*args)["groups"][0]["found"]
    runner = CliRunner()
    override = runner.invoke(main, ["group-digest", *args, "--db-dir", "."])
    assert override.exit_code != 0 and "authorized snapshot" in override.output
    grant["active"] = False
    path.write_text(json.dumps(config), encoding="utf-8")
    revoked = runner.invoke(main, ["group-digest", *args])
    assert revoked.exit_code != 0 and "revoked" in revoked.output


def test_closed_wal_snapshot_stays_unchanged_and_pending_journal_fails(snapshot):
    root = Path(snapshot[1])
    for path in root.rglob("*.db"):
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL").fetchall()
    before = {path: path.stat().st_mtime_ns for path in root.rglob("*")}
    assert digest("-c", "privacy.json", *ARGS)["groups"][0]["text_message_count"] == 1
    assert {path: path.stat().st_mtime_ns for path in root.rglob("*")} == before
    with closing(sqlite3.connect(root / "message/message_0.db")) as db:
        db.execute("CREATE TABLE pending(id INTEGER)")
        result = CliRunner().invoke(main, ["group-digest", *snapshot, *ARGS])
        assert result.exit_code != 0 and "journal" in result.output


def test_default_daemon_status_and_partial_snapshot(snapshot):
    path = Path.home() / DEFAULT_STATUS_REL
    write_sync_status_file(path, SyncSummary(total=2, up_to_date=1, skipped=1))
    data = digest(*snapshot, *ARGS)
    assert data["last_sync"]["state"] == "ok" and data["last_sync"]["skipped"] == 1
    assert data["missing_ranges"] == [{"since": SINCE, "until": UNTIL, "reason": "sync_incomplete"}]
    write_sync_status_file(path, SyncSummary(total=2, synced=1, failed=1), cli_exit=1)
    data = digest(*snapshot, *ARGS)
    assert data["last_sync"]["failed"] == 1 and data["last_sync"]["state"] == "failed"
    assert data["missing_ranges"] == [{"since": SINCE, "until": UNTIL, "reason": "sync_failed"}]


@pytest.mark.parametrize("hours", [-1, 12, 24, 25])
def test_sync_coverage_is_clipped_to_requested_day(snapshot, hours):
    stamp = (datetime.fromisoformat("2025-03-08T16:00:00+00:00") + timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    Path("sync.status").write_text(f"{stamp} ok (CLI exit 0)\n  Total: 1\n  Synced: 1\n", encoding="utf-8")
    data = digest(*snapshot, *ARGS, "--status-file", "sync.status")
    assert data["last_sync"] == {"timestamp": stamp, "state": "ok", "cli_exit": 0, "total": 1, "synced": 1}
    expected = (
        []
        if hours >= 24
        else [{"since": SINCE + max(hours, 0) * 3600, "until": UNTIL, "reason": "after_last_successful_sync"}]
    )
    assert data["missing_ranges"] == expected


@pytest.mark.parametrize(
    "status", [None, "broken", "bad-date ok (CLI exit 0)", "2025-03-10T00:00:00Z failed (CLI exit 1)"]
)
def test_unverified_sync_marks_full_day(snapshot, status):
    if status:
        Path("sync.status").write_text(status, encoding="utf-8")
    data = digest(*snapshot, *ARGS, "--status-file", "sync.status")
    (gap,) = data["missing_ranges"]
    assert (gap["since"], gap["until"]) == (SINCE, UNTIL) and gap["reason"]
    if status is None:
        assert data["last_sync"] is None


def test_dst_and_yesterday_use_local_calendar(snapshot):
    data = digest(*snapshot, *ARGS, "--timezone", "America/New_York")
    assert data["until"] - data["since"] == 23 * 3600
    zone = ZoneInfo("Asia/Shanghai")
    before = datetime.now(zone).date()
    day = digest(*snapshot, "--group", ROOM, "--yesterday")["date"]
    assert before <= datetime.fromisoformat(day).date() + timedelta(days=1) <= datetime.now(zone).date()


def test_output_is_private_and_preserved_on_error(snapshot):
    output = Path("digest.json")
    output.write_text("old", encoding="utf-8")
    args = ["group-digest", "--output", str(output), *ARGS]
    result = CliRunner().invoke(main, [*args, *snapshot])
    assert result.exit_code == 0 and result.output == "", (result.output, result.exception)
    saved = output.read_bytes()
    assert json.loads(saved)["groups"][0]["text_message_count"] == 2
    if os.name != "nt":
        assert output.stat().st_mode & 0o777 == 0o600
    result = CliRunner().invoke(main, [*args, "--db-dir", "missing"])
    assert result.exit_code != 0 and output.read_bytes() == saved


def test_output_cannot_replace_relative_config_or_publish_partial_data(snapshot, monkeypatch):
    config = Path("privacy.json")
    before = config.read_bytes()
    args = ["group-digest", "-c", str(config), *ARGS, "--output"]
    result = CliRunner().invoke(main, [*args, str(config)])
    assert result.exit_code != 0 and config.read_bytes() == before

    def fail_flush(_fd):
        raise OSError("simulated disk failure")

    output = Path("digest.json")
    output.write_bytes(b"previous")
    monkeypatch.setattr(os, "fsync", fail_flush)
    result = CliRunner().invoke(main, [*args, str(output)])
    assert result.exit_code != 0 and output.read_bytes() == b"previous"


@pytest.mark.parametrize(
    "args",
    [
        ["--date", DAY],
        ["--group", ROOM],
        ["--group", "", "--date", DAY],
        ["--group", "@chatroom", "--date", DAY],
        ["--group", "*@chatroom", "--date", DAY],
        ["--group", "wxid_alice", "--date", DAY],
        ["--group", "Team", "--date", DAY],
        [*ARGS, "--group", ROOM],
        ["--group", ROOM, "--date", "2025-02-29"],
        ["--group", ROOM, "--date", "20250309"],
        [*ARGS, "--timezone", "Invalid/Zone"],
        [*ARGS, "--yesterday"],
    ],
)
def test_reject_ambiguous_or_invalid_requests(snapshot, args):
    result = CliRunner().invoke(main, ["group-digest", *snapshot, *args])
    assert result.exit_code != 0 and "Error" in result.output and "No such command" not in result.output

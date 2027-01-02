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

"""Scoped per-group member exclusions in privacy configuration and filters."""

import json

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.config import WeChatConfigError, _extract_privacy_and_live_settings
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import PolicyProvider

ROOM = "team@chatroom"
OTHER = "other@chatroom"


def metadata():
    return {
        ROOM: {"username": ROOM, "display_name": "Team", "is_group": True},
        OTHER: {"username": OTHER, "display_name": "Other", "is_group": True},
        "wxid_bob": {
            "username": "wxid_bob", "display_name": "Bob", "remark": "Bob Remark",
            "nick_name": "Bobby", "alias": "bob_alias", "is_group": False,
            "group_aliases": [[ROOM, "TeamBob"]],
        },
        "wxid_alice": {
            "username": "wxid_alice", "display_name": "Alice", "remark": "Alice Remark",
            "is_group": False,
        },
    }


def message(**extra):
    return {
        "session": ROOM, "sender_wxid": "wxid_bob", "sender": "Bob",
        "content": "hello", "type": 1, **extra,
    }


def test_group_member_rule_is_limited_to_matching_group_and_identity():
    meta = metadata()
    policy = PrivacyPolicy(excluded_group_members={ROOM: ["wxid_bob"]})
    assert policy.filter_message(message(), meta) is None
    assert policy.filter_message(message(session=OTHER), meta) is not None
    assert policy.filter_message(message(session="wxid_bob", is_group=False), meta) is not None
    assert policy.filter_message(message(sender_wxid="wxid_alice", sender="Alice"), meta) is not None

    by_name = PrivacyPolicy(excluded_group_members={"Team": ["Bob Remark"]})
    assert by_name.filter_message(message(), meta) is None
    assert by_name.filter_message(message(session=OTHER), meta) is not None

    alias_rule = PrivacyPolicy(excluded_group_members={ROOM: ["teambob"]})
    assert alias_rule.filter_message(message(), meta) is None
    assert alias_rule.filter_message(message(session=OTHER), meta) is not None

    assert policy.summary() == {
        "active": True,
        "excluded_contacts_count": 0,
        "excluded_groups_count": 0,
        "excluded_tags_count": 0,
        "excluded_group_members_count": 1,
        "total_rules": 1,
    }
    assert policy.has_sender_exclusions is True
    assert PrivacyPolicy().has_sender_exclusions is False


def test_group_member_rule_hides_session_preview_and_quote():
    meta = metadata()
    policy = PrivacyPolicy(excluded_group_members={ROOM: ["wxid_bob"]})
    preview = {
        "username": ROOM, "is_group": True, "display_name": "Team",
        "last_msg_sender": "wxid_bob", "summary": "Bob: private preview",
    }
    clean, hidden = policy.sanitize_session_with_status(preview, meta)
    assert hidden is True and clean["summary"] == "[已隐藏]" and clean["last_msg_sender"] == ""
    other = {**preview, "username": OTHER, "display_name": "Other"}
    clean_other, hidden_other = policy.sanitize_session_with_status(other, meta)
    assert hidden_other is False and clean_other["summary"] == "Bob: private preview"

    quoted = message(sender_wxid="wxid_alice", sender="Alice", content="ok", type=49, sub_type=57)
    quoted["quoted"] = {"sender_wxid": "wxid_bob", "sender": "Bob", "content": "private quote"}
    out = policy.filter_message(quoted, meta)
    assert out is not None and "quoted" not in out


def test_group_member_config_and_env_parsing():
    parsed = _extract_privacy_and_live_settings(
        {"privacy": {"excluded_group_members": {ROOM: ["wxid_bob", "Bob Remark"]}}}
    )
    assert parsed["excluded_group_members"] == {ROOM: ["wxid_bob", "Bob Remark"]}
    env = {"CHATVAULT_EXCLUDED_GROUP_MEMBERS": json.dumps({ROOM: ["wxid_alice"]})}
    assert _extract_privacy_and_live_settings(
        {"privacy": {"excluded_group_members": {ROOM: ["wxid_bob"]}}}, env=env
    )["excluded_group_members"] == {ROOM: ["wxid_alice"]}
    for bad in ("not-json", "[]", '{"":["bob"]}', '{"room":[42]}'):
        with pytest.raises(WeChatConfigError):
            _extract_privacy_and_live_settings(
                {"privacy": {"excluded_group_members": {ROOM: ["wxid_bob"]}}},
                env={"CHATVAULT_EXCLUDED_GROUP_MEMBERS": bad},
            )
    policy = PrivacyPolicy.from_env_and_config(
        parsed, env={"CHATVAULT_EXCLUDED_GROUP_MEMBERS": json.dumps({ROOM: ["wxid_bob"]})}
    )
    assert policy.filter_message(message(), metadata()) is None
    provider = PolicyProvider({"excluded_group_members": {ROOM: ["wxid_bob"]}}, env={})
    assert provider.get().filter_message(message(), metadata()) is None


def test_cli_triage_applies_group_member_filter(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"privacy": {"excluded_group_members": {ROOM: ["wxid_bob"]}}}))
    rows = [
        dict(message(), server_id=1, create_time=1800000000, content="urgent?"),
        dict(message(session=OTHER), server_id=2, create_time=1800000001, content="urgent?"),
    ]
    result = CliRunner().invoke(
        main,
        ["--config", str(config), "triage"],
        input="".join(json.dumps(row) + "\n" for row in rows),
    )
    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    alert = json.loads(lines[0])
    assert alert["schema"] == "chatvault.superagent.alert.v1"

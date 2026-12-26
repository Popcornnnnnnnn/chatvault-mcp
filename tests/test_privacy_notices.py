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

"""Group notices have no sender, so the hide list must read their participants."""

from __future__ import annotations

import pytest

from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.privacy import PrivacyPolicy

ROOM = "synthetic_room@chatroom"
META = {
    ROOM: {"username": ROOM, "display_name": "Room", "is_group": True},
    "wxid_hidden": {"username": "wxid_hidden", "nick_name": "Same Name", "group_aliases": [(ROOM, "Card Name")]},
    "wxid_twin": {"username": "wxid_twin", "nick_name": "Same Name"},
    "wxid_alice": {"username": "wxid_alice", "nick_name": "Alice"},
}


def _pat(actor: str, target: str, title: str) -> tuple[int, int, str]:
    return 49, 62, (
        f"<msg><appmsg><title>{title}</title><type>62</type><patinfo><fromusername>{actor}</fromusername>"
        f"<chatusername>{ROOM}</chatusername><pattedusername>{target}</pattedusername>"
        f"<template>${{{actor}}} 拍了拍 ${{{target}}}</template></patinfo></appmsg></msg>"
    )


def _joined(uid: str, name: str) -> tuple[int, int, str]:
    return 10000, 0, (
        '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template><template>"$names$"加入了群聊</template>'
        f"<link_list><link><memberlist><member><username>{uid}</username><nickname>{name}</nickname></member>"
        "</memberlist></link></link_list></content_template></sysmsgtemplate></sysmsg>"
    )


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize(
    ("notice", "visible"),
    [
        (_pat("wxid_hidden", "wxid_alice", '"Same Name" 拍了拍 "Alice"'), False),
        (_pat("wxid_alice", "wxid_hidden", '"Alice" 拍了拍 "Same Name"'), False),
        (_pat("wxid_twin", "wxid_alice", '"Same Name" 拍了拍 "Alice"'), True),
        (_joined("wxid_hidden", "Same Name"), False),
        (_joined("wxid_twin", "Same Name"), True),
        ((10000, 0, '"Card Name" 拍了拍 "Alice"'), False),
        ((10000, 0, '"Alice"邀请"Same Name"加入了群聊'), False),
        ((10000, 0, "你通过扫描二维码加入群聊，群聊参与人还有：Alice、Same Name、Bob"), False),
        ((10000, 0, "你加入了群聊，群聊参与人还有：Alice、Bob"), True),
        ((10000, 0, '"Alice"修改群名为“Weekend”'), True),
        ((10000, 0, "收到红包，请在手机上查看"), True),
    ],
)
def test_group_notice_follows_its_participants(notice, visible: bool, compact: bool):
    base_type, sub_type, content = notice
    if compact:
        content = format_message_for_agent(content, base_type, sub_type)["text"]
    row = {"session": ROOM, "type": base_type, "sub_type": sub_type, "sender_wxid": "", "content": content}

    assert (PrivacyPolicy(excluded_contacts=("wxid_hidden",)).filter_message(row, META) is not None) is visible
    assert PrivacyPolicy().filter_message(row, META) == row

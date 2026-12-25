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

"""Tests for local VoIP call records, conservative screening, and the calls CLI."""

from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.voice import (
    DEFAULT_DISCLOSURE,
    ScreeningPolicy,
    VoiceCallScreener,
    decide_incoming_call,
    list_call_records,
    parse_call_record,
)


def test_parse_call_record_answered_voice_and_video():
    voice = '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 01:20</msg><room_type>1</room_type></VoIPBubbleMsg></voipmsg>'
    video = '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>通话时长 05:00</msg><room_type>0</room_type></VoIPBubbleMsg></voipmsg>'
    rv = parse_call_record(voice)
    assert rv is not None
    assert rv.kind == "voice"
    assert rv.outcome == "answered"
    assert rv.duration_sec == 80
    assert rv.summary == "[语音通话 · 通话时长 01:20]"
    assert not rv.is_missed

    rr = parse_call_record(video)
    assert rr is not None
    assert rr.kind == "video"
    assert rr.outcome == "answered"
    assert rr.duration_sec == 300
    assert rr.summary == "[视频通话 · 通话时长 05:00]"


def test_parse_call_record_missed_declined_cancelled_and_plain_text():
    missed = parse_call_record("<voipmsg><VoIPBubbleMsg><msg>未接听</msg><room_type>1</room_type></VoIPBubbleMsg></voipmsg>")
    assert missed is not None
    assert missed.outcome == "missed" and missed.is_missed and missed.kind == "voice"
    assert missed.summary == "[语音通话 · 未接听]"

    declined = parse_call_record("<voipmsg><VoIPBubbleMsg><msg>已拒绝</msg><room_type>1</room_type></VoIPBubbleMsg></voipmsg>")
    assert declined is not None and declined.outcome == "declined"

    cancelled = parse_call_record("对方已取消")
    assert cancelled is not None and cancelled.outcome == "cancelled"

    busy = parse_call_record("<voipmsg><VoIPBubbleMsg><msg>忙线</msg></VoIPBubbleMsg></voipmsg>")
    assert busy is not None and busy.outcome == "missed"

    plain = parse_call_record("wxid_alice:\n通话时长 2:05", sender_wxid="wxid_alice")
    assert plain is not None and plain.duration_sec == 125 and plain.outcome == "answered"

    assert parse_call_record("hello") is None
    assert parse_call_record("") is None


def test_parse_call_record_never_leaks_unrelated_xml_fields():
    rec = parse_call_record('<voip><aeskey>SECRET</aeskey></voip>')
    assert rec is None
    fmt = format_message_for_agent("<voip><aeskey>SECRET</aeskey></voip>", 50)
    assert fmt["text"] == "[语音/视频通话]"
    assert "SECRET" not in fmt["text"]


def test_format_message_for_agent_exposes_call_metadata():
    fmt = format_message_for_agent(
        '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg>未接听</msg><room_type>1</room_type></VoIPBubbleMsg></voipmsg>',
        50,
    )
    assert fmt["text"] == "[语音通话 · 未接听]"
    assert fmt["kind"] == "voip_call"
    assert fmt["call_kind"] == "voice"
    assert fmt["call_outcome"] == "missed"
    assert fmt["call_status"] == "未接听"


class _FakeReader:
    wxid = "wxid_me"

    def __init__(self):
        self.chats = [
            {"username": "wxid_alice", "display_name": "Alice", "is_group": False, "last_timestamp": 200},
            {"username": "wxid_bob", "display_name": "Bob", "is_group": False, "last_timestamp": 150},
        ]

    def list_chats(self, limit=100, since_time=None):
        return list(self.chats)

    def get_messages(self, username, **kwargs):
        assert kwargs["type_"] == 50
        if username == "wxid_alice":
            return {
                "messages": [
                    {
                        "server_id": 12,
                        "create_time": 200,
                        "time": "2026-01-01 00:03:20",
                        "sender": "Alice",
                        "sender_wxid": "wxid_alice",
                        "content": "<voipmsg><VoIPBubbleMsg><msg>未接听</msg><room_type>1</room_type></VoIPBubbleMsg></voipmsg>",
                    },
                    {
                        "server_id": 11,
                        "create_time": 190,
                        "time": "2026-01-01 00:03:10",
                        "sender": "Me",
                        "sender_wxid": "wxid_me",
                        "content": "<voipmsg><VoIPBubbleMsg><msg>通话时长 00:42</msg><room_type>0</room_type></VoIPBubbleMsg></voipmsg>",
                    },
                ]
            }
        return {
            "messages": [
                {
                    "server_id": 10,
                    "create_time": 150,
                    "time": "2026-01-01 00:02:30",
                    "sender": "Bob",
                    "sender_wxid": "wxid_bob",
                    "content": "<voip><aeskey>SECRET</aeskey></voip>",
                }
            ]
        }


def test_list_call_records_orders_filters_and_directions():
    rows = list_call_records(_FakeReader(), since_time=100, limit=10)
    assert [r["server_id"] for r in rows] == [12, 11, 10]
    assert rows[0]["direction"] == "inbound" and rows[0]["call_outcome"] == "missed"
    assert rows[0]["summary"] == "[语音通话 · 未接听]"
    assert rows[1]["direction"] == "outbound" and rows[1]["call_duration_sec"] == 42
    assert rows[1]["call_kind"] == "video"
    assert rows[2]["call_kind"] == "unknown" and rows[2]["call_outcome"] == "unknown"
    assert rows[2]["call_status"] == ""

    missed = list_call_records(_FakeReader(), missed_only=True, limit=10)
    assert [r["server_id"] for r in missed] == [12]
    one_session = list_call_records(_FakeReader(), session="wxid_bob", limit=10)
    assert [r["server_id"] for r in one_session] == [10]


def test_policy_is_disabled_and_fail_closed_by_default():
    p = ScreeningPolicy()
    decision = decide_incoming_call(policy=p, caller_keys=["wxid_alice", "Alice"])
    assert decision.action == "notify" and decision.reason == "disabled"

    assert decide_incoming_call(
        policy=ScreeningPolicy(enabled=True), caller_keys=["wxid_alice"]
    ).action == "notify"
    assert decide_incoming_call(
        policy=ScreeningPolicy(enabled=True, auto_answer=True, allowlist=["wxid_alice"]),
        caller_keys=["wxid_other"],
    ).reason == "not_allowlisted"
    assert decide_incoming_call(
        policy=ScreeningPolicy(enabled=True, auto_answer=True, allowlist=["wxid_alice"], blocklist=["wxid_alice"]),
        caller_keys=["wxid_alice"],
    ).action == "ignore"
    assert decide_incoming_call(
        policy=ScreeningPolicy(enabled=True, auto_answer=True, allowlist=["wxid_alice"], human_only=["Alice"]),
        caller_keys=["wxid_alice", "Alice"],
    ).reason == "human_only"
    assert decide_incoming_call(
        policy=ScreeningPolicy(enabled=True, auto_answer=True, allowlist=["wxid_alice"], disclosure="  "),
        caller_keys=["wxid_alice"],
    ).reason == "missing_disclosure"


def test_mapping_parsing_and_limits():
    p = ScreeningPolicy.from_mapping(
        {
            "enabled": True,
            "auto_answer": True,
            "allowlist": "Alice, wxid_alice",
            "vip": ["Boss"],
            "max_call_seconds": 1,
        }
    )
    assert p.allowlist == ("Alice", "wxid_alice")
    assert p.human_only == ("Boss",)
    assert p.max_call_seconds == 10


class _Backend:
    def __init__(self, *, accept=True, transcript="Please call back after 6.", fail=None):
        self.accept = accept
        self.transcript = transcript
        self.fail = fail
        self.calls = []

    def accept_call(self):
        self.calls.append(("accept",))
        return self.accept

    def speak(self, text):
        self.calls.append(("speak", text))

    def converse(self, disclosure, *, max_seconds):
        self.calls.append(("converse", disclosure, max_seconds))
        if self.fail == "converse":
            raise RuntimeError("audio lost")
        return self.transcript

    def hang_up(self):
        self.calls.append(("hangup",))


def test_screener_auto_answers_with_disclosure_and_hangs_up():
    policy = ScreeningPolicy(enabled=True, auto_answer=True, allowlist=["wxid_alice"], max_call_seconds=45)
    notes = []
    backend = _Backend()
    screener = VoiceCallScreener(policy, notifier=notes.append, clock=lambda: 1000.0)
    outcome = screener.screen_incoming_call(backend, caller_keys=["wxid_alice", "Alice"])
    assert outcome.action == "auto_answer" and outcome.answered
    assert outcome.disclosure == DEFAULT_DISCLOSURE
    assert outcome.transcript == "Please call back after 6."
    assert backend.calls == [
        ("accept",),
        ("speak", DEFAULT_DISCLOSURE),
        ("converse", DEFAULT_DISCLOSURE, 45),
        ("hangup",),
    ]
    assert [e["event"] for e in outcome.events] == [
        "decision",
        "accepted",
        "disclosure_spoken",
        "conversation_finished",
        "hangup",
    ]
    assert notes == []


def test_screener_notifies_when_disabled_or_accept_fails_or_backend_missing():
    notes = []
    screener = VoiceCallScreener(ScreeningPolicy(), notifier=notes.append)
    backend = _Backend()
    out = screener.screen_incoming_call(backend, caller_keys=["wxid_alice"])
    assert out.action == "notify" and not out.answered and backend.calls == []
    assert notes == ["disabled"]

    policy = ScreeningPolicy(enabled=True, auto_answer=True, allowlist=["wxid_alice"])
    notes.clear()
    screener = VoiceCallScreener(policy, notifier=notes.append)
    out = screener.screen_incoming_call(_Backend(accept=False), caller_keys=["wxid_alice"])
    assert out.action == "notify" and out.reason == "accept_failed" and notes == ["accept_failed"]
    out = screener.screen_incoming_call(None, caller_keys=["wxid_alice"])
    assert out.action == "notify" and out.reason == "backend_missing"


def test_screener_hangs_up_on_backend_error():
    policy = ScreeningPolicy(enabled=True, auto_answer=True, allowlist=["wxid_alice"])
    backend = _Backend(fail="converse")
    outcome = VoiceCallScreener(policy).screen_incoming_call(backend, caller_keys=["wxid_alice"])
    assert outcome.answered
    assert outcome.reason == "backend_error"
    assert outcome.error == "audio lost"
    assert backend.calls[-1] == ("hangup",)

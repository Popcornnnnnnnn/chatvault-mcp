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

"""Synthetic handoff summaries for saved local call transcripts."""
import json

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.voice import transcripts
from chatvault_mcp.voice.handoff import MAX_EXCERPT_CHARS


def _runner(tmp_path, monkeypatch):
    monkeypatch.setenv("CHATVAULT_RUNTIME_DIR", str(tmp_path))
    opened = []
    monkeypatch.setattr(transcripts.webbrowser, "open", lambda url: opened.append(url))
    return CliRunner(), tmp_path / "call-transcripts", opened


def _save(directory, *, engine="local", taken_over=False, turns=(), close=True):
    call = transcripts.Conversation(engine, directory)
    call.status("connecting")
    for index, role, text in turns:
        call.text(index, role, text)
    if taken_over:
        assert call.manual_takeover() is True
    if close:
        call.close()
    return call


def test_ordinary_handoff_text_json_alias_and_existing_output(tmp_path, monkeypatch):
    runner, directory, opened = _runner(tmp_path, monkeypatch)
    long_request = "Please move the delivery to the front desk. " * 20
    call = _save(directory, turns=(
        (0, "caller", long_request),
        (1, "assistant", "I will pass that on."),
    ))

    for flag in ("--handoff", "--handoff-summary"):
        result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, flag])
        assert result.exit_code == 0, result.output
        assert "Call handoff summary" in result.output
        assert "Observed state: not taken over; ended" in result.output
        assert "Caller request (turn 0; truncated):" in result.output
        assert "Assistant response (turn 1): I will pass that on." in result.output
        assert "Missing evidence" not in result.output
        assert "urgent" not in result.output.lower() and "agree" not in result.output.lower()
    assert not opened

    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--handoff", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["schema"] == "chatvault.call.handoff.v1"
    assert payload["id"] == call.id and payload["engine"] == "local"
    assert payload["observed"] == {"taken_over": False, "ended": True, "incomplete": False}
    assert payload["caller_request"]["role"] == "caller" and payload["caller_request"]["turn"] == 0
    assert payload["assistant_response"] == {
        "role": "assistant", "turn": 1, "text": "I will pass that on.", "truncated": False,
    }
    assert len(payload["caller_request"]["text"]) == MAX_EXCERPT_CHARS
    assert payload["caller_request"]["truncated"] is True
    assert payload["missing_evidence"] == []
    assert payload["assistant_response_precedes_caller_request"] is False

    monkeypatch.setattr(transcripts.Conversation, "open_view", lambda self: None)
    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--json"])
    assert result.exit_code == 0, result.output
    old = json.loads(result.output)
    assert old["id"] == call.id and old["transcript"] == call.turns
    assert "handoff_summary" not in old and "missing_evidence" not in old


@pytest.mark.parametrize("turns, missing", [
    ((), ("caller_request", "assistant_response")),
    (((0, "caller", "Please call me back."),), ("assistant_response",)),
    (((0, "assistant", "Hello, how can I help?"),), ("caller_request",)),
])
def test_missing_evidence_is_explicit_without_inventing_content(tmp_path, monkeypatch, turns, missing):
    runner, directory, _ = _runner(tmp_path, monkeypatch)
    call = _save(directory, turns=turns)
    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--handoff", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["missing_evidence"] == list(missing)
    if "caller_request" in missing:
        assert payload["caller_request"] is None
    if "assistant_response" in missing:
        assert payload["assistant_response"] is None

    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--handoff"])
    assert result.exit_code == 0, result.output
    for key in missing:
        label = "Caller request" if key == "caller_request" else "Assistant response"
        assert f"{label}: missing (no recorded text)" in result.output
    assert "Missing evidence: " + ", ".join(missing) in result.output


def test_partial_transcript_marks_end_not_observed(tmp_path, monkeypatch):
    runner, directory, _ = _runner(tmp_path, monkeypatch)
    call = _save(directory, turns=((0, "caller", "Synthetic request"),))
    path = directory / (call.id + ".jsonl")
    with path.open("ab") as stream:
        stream.write(b'{"index":1,"role":"assistant","text":"partial')

    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--handoff", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["observed"] == {"taken_over": False, "ended": False, "incomplete": True}
    assert payload["assistant_response"] is None
    assert payload["missing_evidence"] == ["assistant_response", "end_state"]
    assert payload["caller_request"]["text"] == "Synthetic request"

    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--handoff"])
    assert result.exit_code == 0, result.output
    assert "end not observed (transcript may be incomplete)" in result.output
    assert "Missing evidence: assistant_response, end_state" in result.output


def test_taken_over_call_and_assistant_before_later_caller_turn(tmp_path, monkeypatch):
    runner, directory, _ = _runner(tmp_path, monkeypatch)
    call = _save(directory, engine="openai-live", taken_over=True, turns=(
        (0, "assistant", "Hello, I am the AI assistant."),
        (1, "caller", "Please tell the owner the parcel arrived."),
    ))
    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--handoff", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["observed"] == {"taken_over": True, "ended": True, "incomplete": False}
    assert payload["assistant_response"]["turn"] == 0
    assert payload["caller_request"]["turn"] == 1
    assert payload["assistant_response_precedes_caller_request"] is True
    assert "assistant_response_after_caller_request" in payload["missing_evidence"]

    result = runner.invoke(main, ["calls", "--transcripts", "--open", call.id, "--handoff"])
    assert result.exit_code == 0, result.output
    assert "Observed state: taken over; ended" in result.output
    assert "precedes the caller request" in result.output
    assert "no response after that request was recorded" in result.output
    assert "Assistant response (turn 0): Hello, I am the AI assistant." in result.output
    assert "Caller request (turn 1): Please tell the owner the parcel arrived." in result.output


def test_handoff_requires_transcripts_open_and_targets_one_call(tmp_path, monkeypatch):
    runner, directory, _ = _runner(tmp_path, monkeypatch)
    call = _save(directory, turns=((0, "caller", "Synthetic request"), (1, "assistant", "Noted.")))
    cases = [
        ["calls", "--handoff"],
        ["calls", "--handoff", "--json"],
        ["calls", "--transcripts", "--handoff"],
        ["calls", "--handoff", "--open", call.id],
        ["calls", "--transcripts", "--open", call.id, "--handoff", "--days", "1"],
        ["calls", "--tasks", "--handoff"],
        ["calls", "--transcripts", "--open", call.id, "--handoff", "--done", "abc"],
    ]
    for args in cases:
        result = runner.invoke(main, args)
        assert result.exit_code == 2, (args, result.output)
        assert "Traceback" not in result.output
    assert "--handoff requires --transcripts --open ID" in runner.invoke(main, ["calls", "--handoff"]).output
    assert "--handoff requires --open ID" in runner.invoke(
        main, ["calls", "--transcripts", "--handoff"]
    ).output


def test_handoff_safe_errors_do_not_leak_paths_or_tracebacks(tmp_path, monkeypatch):
    runner, directory, _ = _runner(tmp_path, monkeypatch)
    call = _save(directory, turns=((0, "caller", "Synthetic request"), (1, "assistant", "Noted.")))
    missing_id = "20000101-000000-000000000000"
    corrupted_id = "20000101-000001-000000000000"
    directory.mkdir(exist_ok=True)
    (directory / (corrupted_id + ".jsonl")).write_text("{not json", encoding="utf-8")
    for bad_id in (missing_id, corrupted_id, "../" + call.id):
        result = runner.invoke(
            main, ["calls", "--transcripts", "--open", bad_id, "--handoff", "--json"]
        )
        assert result.exit_code == 1, result.output
        assert "Cannot read call transcripts. Check the ID and runtime directory." in result.output
        assert str(tmp_path) not in result.output and "Traceback" not in result.output


def test_handoff_uses_turn_order_and_rejects_non_object_rows(tmp_path, monkeypatch):
    runner, directory, _ = _runner(tmp_path, monkeypatch)
    call = _save(directory, turns=((2, "caller", "Latest\u202e request"), (0, "caller", "Earlier")))
    args = ["calls", "--transcripts", "--open", call.id, "--handoff", "--json"]
    result = runner.invoke(main, args)
    assert result.exit_code == 0
    assert json.loads(result.output)["caller_request"]["text"] == "Latest request"
    with (directory / (call.id + ".jsonl")).open("ab") as stream:
        stream.write(b"[]\n")
    failed = runner.invoke(main, args)
    assert failed.exit_code == 1 and "Cannot read call transcripts" in failed.output
    assert "Latest" not in failed.output

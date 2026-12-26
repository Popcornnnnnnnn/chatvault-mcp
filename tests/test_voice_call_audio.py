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

"""Offline tests for virtual-audio plumbing, VAD, brains, and call assistant wiring."""

from array import array
import json
import os
from pathlib import Path
import stat
import sys

import pytest

from chatvault_mcp.voice import macos_audio
from chatvault_mcp.voice.assistant import (
    BrainReply,
    CommandBrain,
    ScriptedScreeningBrain,
    VirtualAudioCallBackend,
    classify_urgency,
    urgency_status,
)
from chatvault_mcp.voice.audio import (
    AudioDevice,
    AudioDeviceError,
    EnergyVad,
    VirtualAudioSession,
    choose_playback_device,
    normalize_pcm16,
    parse_capture_devices,
    parse_playback_devices,
    pcm16_rms,
    resolve_device,
    restore_pending_audio_state,
)
from chatvault_mcp.voice.screening import ScreeningPolicy, VoiceCallScreener, decide_incoming_call


def _pcm(samples):
    arr = array("h", samples)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def _silence(frames=960):
    return _pcm([0] * frames)


def _tone(frames=960, amplitude=1500):
    return _pcm([amplitude if i % 2 == 0 else -amplitude for i in range(frames)])


def test_parse_capture_and_playback_device_fixtures():
    cap_text = """
[AVFoundation indev @ 0x1] AVFoundation video devices:
[AVFoundation indev @ 0x1] [0] FaceTime HD Camera  [uid:ABC]
[AVFoundation indev @ 0x1] AVFoundation audio devices:
[AVFoundation indev @ 0x1] [0] BlackHole 2ch  [uid:BlackHole2ch_UID]
[AVFoundation indev @ 0x1] [1] USB Microphone  [uid:AppleUSBAudioEngine:Vendor:Name:Serial] [serial:Serial]
[AVFoundation indev @ 0x1] [2] MacBook Pro Microphone  [uid:BuiltInMicrophoneDevice]
"""
    assert parse_capture_devices(cap_text) == [
        AudioDevice(index=0, name="BlackHole 2ch"),
        AudioDevice(index=1, name="USB Microphone"),
        AudioDevice(index=2, name="MacBook Pro Microphone"),
    ]
    play_text = """
[AudioToolbox @ 0x2] CoreAudio devices:
[AudioToolbox @ 0x2] [0]                   DELL U2725QE, UUID1
[AudioToolbox @ 0x2] [3]                  BlackHole 2ch, BlackHole2ch_UID
[AudioToolbox @ 0x2] [6]         OrayVirtualAudioDevice, OrayVirtualAudioDevice_UID
"""
    assert parse_playback_devices(play_text) == [
        AudioDevice(index=0, name="DELL U2725QE"),
        AudioDevice(index=3, name="BlackHole 2ch"),
        AudioDevice(index=6, name="OrayVirtualAudioDevice"),
    ]


def test_resolve_device_by_index_name_and_substring():
    devices = [
        AudioDevice(0, "BlackHole 2ch"),
        AudioDevice(1, "USB Microphone"),
        AudioDevice(2, "OrayVirtualAudioDevice"),
    ]
    assert resolve_device("0", devices, kind="capture") == devices[0]
    assert resolve_device("blackhole 2ch", devices, kind="capture") == devices[0]
    assert resolve_device("Oray", devices, kind="playback") == devices[2]
    try:
        resolve_device("BlackHole 16ch", devices, kind="playback")
    except AudioDeviceError as exc:
        assert "BlackHole 16ch" in str(exc) and "available" in str(exc)
    else:
        raise AssertionError("expected AudioDeviceError")


def test_choose_playback_device_prefers_distinct_blackhole_and_rejects_same_only():
    capture = AudioDevice(0, "BlackHole 2ch")
    with_second = [
        AudioDevice(3, "BlackHole 2ch"),
        AudioDevice(4, "BlackHole 16ch"),
        AudioDevice(5, "OrayVirtualAudioDevice"),
    ]
    assert choose_playback_device(capture, with_second) == AudioDevice(4, "BlackHole 16ch")
    devices = [
        AudioDevice(3, "BlackHole 2ch"),
        AudioDevice(4, "OrayVirtualAudioDevice"),
    ]
    try:
        choose_playback_device(capture, devices)
    except AudioDeviceError as exc:
        assert "second loopback" in str(exc)
    else:
        raise AssertionError("expected AudioDeviceError")
    try:
        choose_playback_device(capture, [AudioDevice(3, "BlackHole 2ch"), AudioDevice(4, "DELL U2725QE")])
    except AudioDeviceError as exc:
        assert "second loopback" in str(exc)
    else:
        raise AssertionError("expected AudioDeviceError")


def test_pcm_rms_and_normalization():
    assert pcm16_rms(b"") == 0.0
    assert pcm16_rms(_silence()) == 0.0
    quiet = _pcm([10, -10] * 480)
    assert 9 < pcm16_rms(quiet) < 11
    loud = normalize_pcm16(quiet, target_peak=1000, max_gain=64)
    samples = array("h")
    samples.frombytes(loud)
    assert max(abs(x) for x in samples) <= 1000
    assert max(abs(x) for x in samples) >= 600
    assert normalize_pcm16(_silence(), target_peak=1000) == _silence()


def test_energy_vad_emits_one_utterance_after_silence():
    vad = EnergyVad(rms_threshold=200.0, min_speech_ms=180, silence_ms=240, pre_roll_ms=60)
    assert vad.frame_bytes == 1920
    out = None
    for _ in range(3):
        out, voiced = vad.feed(_silence())
        assert out is None and not voiced
    for _ in range(4):
        out, voiced = vad.feed(_tone())
        assert out is None and voiced
    for _ in range(4):
        out, voiced = vad.feed(_silence())
    assert out is not None
    assert len(out) > 4 * 1920  # includes pre-roll and trailing silence
    assert pcm16_rms(out) > 0
    out_again, _ = vad.feed(_silence())
    assert out_again is None


def test_energy_vad_drops_short_click_below_min_speech():
    vad = EnergyVad(rms_threshold=200.0, min_speech_ms=180, silence_ms=240, pre_roll_ms=60)
    out, _ = vad.feed(_tone())
    assert out is None
    for _ in range(5):
        out, _ = vad.feed(_silence())
    assert out is None
    assert not vad._in_speech


def test_allow_any_policy_is_explicit_and_still_honors_block_and_human_lists():
    policy = ScreeningPolicy(enabled=True, auto_answer=True, allow_any=True, disclosure="hello")
    decision = decide_incoming_call(policy=policy, caller_keys=["wxid_unknown"])
    assert decision.action == "auto_answer" and decision.disclosure == "hello"
    blocked = ScreeningPolicy(enabled=True, auto_answer=True, allow_any=True, blocklist=["wxid_bad"], disclosure="hello")
    assert decide_incoming_call(policy=blocked, caller_keys=["wxid_bad"]).action == "ignore"
    human = ScreeningPolicy(enabled=True, auto_answer=True, allow_any=True, human_only=["Boss"], disclosure="hello")
    assert decide_incoming_call(policy=human, caller_keys=["Boss"]).reason == "human_only"
    parsed = ScreeningPolicy.from_mapping({"enabled": True, "auto_answer": True, "allow_any": True})
    assert parsed.allow_any is True


def test_scripted_brain_is_one_turn_with_urgency_and_summary():
    brain = ScriptedScreeningBrain()
    normal = brain.respond(disclosure="d", caller_utterances=["不急，明天下午开会，麻烦确认一下"], transcript=[])
    assert normal.done and normal.urgent is False
    assert "转告" in normal.text
    assert normal.summary == "非紧急：不急，明天下午开会，麻烦确认一下（原始转写，可能有误）"
    uncertain = brain.respond(disclosure="d", caller_utterances=["明天下午开会，麻烦确认一下"], transcript=[])
    assert uncertain.done and uncertain.urgent is True
    assert uncertain.summary == "紧急（未明确，按紧急处理）：明天下午开会，麻烦确认一下（原始转写，可能有误）"
    urgent = brain.respond(disclosure="d", caller_utterances=["很急，马上回电话"], transcript=[])
    assert urgent.done and urgent.urgent is True and "马上" in urgent.text
    assert urgent.summary == "紧急：很急，马上回电话（原始转写，可能有误）"
    not_urgent = brain.respond(disclosure="d", caller_utterances=["不着急，晚点回我"], transcript=[])
    assert not_urgent.urgent is False
    assert urgency_status("不急") == "non_urgent"
    assert urgency_status("有急事") == "urgent"
    assert urgency_status("明天开会") == "uncertain"
    assert classify_urgency("不急") is False
    assert classify_urgency("有急事") is True
    assert classify_urgency("明天开会") is True


def test_command_brain_json_plain_and_failure():
    ok_cmd = (
        f"{sys.executable} -c \"import json,sys; d=json.load(sys.stdin); "
        "print(json.dumps({'reply': d['last_utterance'] + ' noted', 'done': True}))\""
    )
    brain = CommandBrain(ok_cmd, timeout_seconds=10)
    reply = brain.respond(disclosure="d", caller_utterances=["hello"], transcript=[])
    assert reply == BrainReply("hello noted", True)

    plain_cmd = f"{sys.executable} -c \"print('plain reply')\""
    assert CommandBrain(plain_cmd, timeout_seconds=10).respond(
        disclosure="d", caller_utterances=["x"], transcript=[]
    ) == BrainReply("plain reply", False)

    fail_cmd = f"{sys.executable} -c \"import sys; sys.stderr.write('bad'); sys.exit(3)\""
    try:
        CommandBrain(fail_cmd, timeout_seconds=10).respond(disclosure="d", caller_utterances=["x"], transcript=[])
    except RuntimeError as exc:
        assert "exited 3" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


class _FakeCapture:
    def __init__(self):
        self.closed = False

    def drain(self):
        return b""

    def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, frames=None, *, wait_result=True, fail_start=False):
        self.frames = list(frames or [])
        self.wait_result = wait_result
        self.fail_start = fail_start
        self.started = False
        self.closed = False
        self.spoken = []
        self.warnings = []
        self.time = 0.0

    def start(self):
        if self.fail_start:
            raise RuntimeError("start failed")
        self.started = True

    def read_frame(self, nbytes, *, timeout=0.5):
        self.time += 0.06
        if self.frames:
            return self.frames.pop(0)
        self.time += max(timeout, 0.2)
        return b""

    def flush(self):
        pass

    def wait_for_audio(self, **kwargs):
        return self.wait_result

    def speak(self, text):
        self.spoken.append(text)

    def close(self):
        self.closed = True


class _FakeTranscriber:
    def __init__(self, texts):
        self.texts = list(texts)

    def transcribe(self, wav_path):
        assert Path(wav_path).is_file()
        return self.texts.pop(0) if self.texts else ""


def _call_frames():
    frames = [_silence(), _silence()]
    frames += [_tone() for _ in range(4)]
    frames += [_silence() for _ in range(18)]
    return frames


def test_backend_plan_a_one_turn_with_summary_metrics_and_transcript():
    session = _FakeSession(_call_frames())
    transcriber = _FakeTranscriber(["很急，明天下午三点开会"])
    logs = []
    backend = VirtualAudioCallBackend(
        session=session,
        transcriber=transcriber,
        brain=ScriptedScreeningBrain(),
        vad=EnergyVad(rms_threshold=200.0, min_speech_ms=180, silence_ms=240),
        idle_timeout_seconds=0.5,
        logger=logs.append,
        clock=lambda: session.time,
    )
    policy = ScreeningPolicy(
        enabled=True,
        auto_answer=True,
        allow_any=True,
        disclosure="你好，我是本地助理，请问有什么事？",
        max_call_seconds=60,
    )
    screener = VoiceCallScreener(policy)
    outcome = screener.screen_incoming_call(backend, caller_keys=["wxid_alice"])
    assert outcome.action == "auto_answer" and outcome.answered
    assert session.started and session.closed
    assert session.spoken[0] == "你好，我是本地助理，请问有什么事？"
    assert any("马上通知机主" in s for s in session.spoken)
    assert backend.caller_utterances == ["很急，明天下午三点开会"]
    assert [m["role"] for m in backend.transcript] == ["assistant", "caller", "assistant"]
    assert backend.urgent is True
    assert backend.summary_text == "紧急：很急，明天下午三点开会（原始转写，可能有误）"
    assert "Caller: 很急，明天下午三点开会" in outcome.transcript
    assert any("[caller] transcript captured" in line for line in logs)
    assert not any("很急，明天下午三点开会" in line for line in logs)
    for key in (
        "startup_seconds",
        "disclosure_playback_seconds",
        "stt_seconds",
        "brain_seconds",
        "reply_playback_seconds",
        "total_seconds",
        "call_start_to_reply_seconds",
        "caller_speech_to_reply_seconds",
    ):
        assert key in backend.metrics, key


def test_backend_wait_timeout_and_start_failure_clean_up():
    session = _FakeSession(wait_result=False)
    backend = VirtualAudioCallBackend(
        session=session,
        transcriber=_FakeTranscriber([]),
        brain=ScriptedScreeningBrain(),
        wait_for_audio=True,
        wait_timeout_seconds=1.0,
        clock=lambda: session.time,
    )
    notes = []
    policy = ScreeningPolicy(enabled=True, auto_answer=True, allow_any=True, disclosure="d")
    outcome = VoiceCallScreener(policy, notifier=notes.append).screen_incoming_call(
        backend, caller_keys=["x"]
    )
    assert outcome.action == "notify" and outcome.reason == "accept_failed"
    assert session.closed and notes == ["accept_failed"]

    failing = _FakeSession(fail_start=True)
    backend2 = VirtualAudioCallBackend(
        session=failing,
        transcriber=_FakeTranscriber([]),
        brain=ScriptedScreeningBrain(),
        clock=lambda: failing.time,
    )
    assert backend2.accept_call() is False
    assert backend2.caller_utterances == []


def test_backend_brain_failure_speaks_safe_fallback():
    session = _FakeSession(_call_frames())

    class BoomBrain:
        def respond(self, **kwargs):
            raise RuntimeError("brain down")

    backend = VirtualAudioCallBackend(
        session=session,
        transcriber=_FakeTranscriber(["你好"]),
        brain=BoomBrain(),
        vad=EnergyVad(rms_threshold=200.0, min_speech_ms=180, silence_ms=240),
        idle_timeout_seconds=0.5,
        clock=lambda: session.time,
    )
    policy = ScreeningPolicy(enabled=True, auto_answer=True, allow_any=True, disclosure="d")
    outcome = VoiceCallScreener(policy).screen_incoming_call(backend, caller_keys=["x"])
    assert outcome.answered and session.closed
    assert any("暂时有点问题" in s for s in session.spoken)
    assert backend.summary_text


def test_virtual_audio_session_restores_volume_and_defaults_on_failure(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(
        macos_audio,
        "find_device",
        lambda name: macos_audio.CoreAudioDevice(78 if name == "BlackHole 2ch" else 100, name),
    )
    monkeypatch.setattr(macos_audio, "get_output_volume_state", lambda dev_id: {0: 0.4375})
    monkeypatch.setattr(macos_audio, "set_output_volume", lambda dev_id, value: events.append(("vol", dev_id, value)) or True)
    monkeypatch.setattr(macos_audio, "restore_output_volume_state", lambda dev_id, state: events.append(("restore_vol", dev_id, state)) or True)
    monkeypatch.setattr(macos_audio, "get_default_device", lambda kind: 139 if kind == "input" else 117)
    monkeypatch.setattr(macos_audio, "set_default_device", lambda kind, dev_id: events.append(("default", kind, dev_id)) or True)
    monkeypatch.setattr("chatvault_mcp.voice.audio.speak_with_say", lambda *a, **k: None)

    cap = AudioDevice(0, "BlackHole 2ch")
    play = AudioDevice(3, "BlackHole 16ch")
    capture = _FakeCapture()

    def factory(dev):
        class Stream:
            def start(self_inner):
                return capture

        return Stream()

    session = VirtualAudioSession(
        capture_device=cap,
        playback_device=play,
        ffmpeg=str(tmp_path / "fake-ffmpeg"),
        switch_defaults=True,
        capture_factory=factory,
        use_coreaudio=True,
        state_path=tmp_path / "audio-state.json",
    )
    session.start()
    assert (tmp_path / "audio-state.json").is_file()
    assert events[:3] == [("vol", 100, 1.0), ("default", "output", 78), ("default", "input", 100)]
    session.close()
    assert ("restore_vol", 100, {0: 0.4375}) in events
    assert ("default", "input", 139) in events and ("default", "output", 117) in events
    assert capture.closed
    assert not (tmp_path / "audio-state.json").exists()


def test_virtual_audio_session_restores_routes_when_capture_start_fails(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(macos_audio, "find_device", lambda name: macos_audio.CoreAudioDevice(78, name))
    monkeypatch.setattr(macos_audio, "get_output_volume_state", lambda dev_id: {0: 0.5})
    monkeypatch.setattr(macos_audio, "set_output_volume", lambda dev_id, value: events.append(("vol", dev_id, value)) or True)
    monkeypatch.setattr(macos_audio, "restore_output_volume_state", lambda dev_id, state: events.append(("restore_vol", dev_id)) or True)
    monkeypatch.setattr(macos_audio, "get_default_device", lambda kind: 139 if kind == "input" else 117)
    monkeypatch.setattr(macos_audio, "set_default_device", lambda kind, dev_id: events.append(("default", kind, dev_id)) or True)

    def failing_factory(dev):
        class Stream:
            def start(self_inner):
                raise RuntimeError("ffmpeg missing")

        return Stream()

    session = VirtualAudioSession(
        capture_device=AudioDevice(0, "BlackHole 2ch"),
        playback_device=AudioDevice(3, "BlackHole 16ch"),
        ffmpeg=str(tmp_path / "fake-ffmpeg"),
        switch_defaults=True,
        capture_factory=failing_factory,
        use_coreaudio=True,
        state_path=tmp_path / "audio-state.json",
    )
    try:
        session.start()
    except RuntimeError as exc:
        assert "ffmpeg missing" in str(exc)
    else:
        raise AssertionError("expected start failure")
    assert ("restore_vol", 78) in events
    assert ("default", "input", 139) in events and ("default", "output", 117) in events
    assert not (tmp_path / "audio-state.json").exists()


def test_pending_audio_state_recovers_after_simulated_kill(monkeypatch, tmp_path):
    import chatvault_mcp.voice.audio as audio_mod

    monkeypatch.setattr(audio_mod.sys, "platform", "darwin")
    monkeypatch.setattr(audio_mod, "_process_identity", lambda pid: ("", ""))
    events = []
    state_path = tmp_path / "audio-state.json"
    monkeypatch.setattr(
        macos_audio,
        "find_device",
        lambda name: macos_audio.CoreAudioDevice(78 if name == "BlackHole 2ch" else 100, name),
    )
    monkeypatch.setattr(macos_audio, "get_output_volume_state", lambda dev_id: {0: 0.4375})
    monkeypatch.setattr(macos_audio, "set_output_volume", lambda dev_id, value: events.append(("vol", dev_id, value)) or True)
    monkeypatch.setattr(macos_audio, "restore_output_volume_state", lambda dev_id, state: events.append(("restore_vol", dev_id, state)) or True)
    monkeypatch.setattr(macos_audio, "get_default_device", lambda kind: 139 if kind == "input" else 117)
    monkeypatch.setattr(macos_audio, "set_default_device", lambda kind, dev_id: events.append(("default", kind, dev_id)) or True)

    capture = _FakeCapture()

    def factory(dev):
        class Stream:
            def start(self_inner):
                return capture

        return Stream()

    # Simulate a run that was SIGKILLed after switching defaults/volume.
    killed = VirtualAudioSession(
        capture_device=AudioDevice(0, "BlackHole 2ch"),
        playback_device=AudioDevice(3, "BlackHole 16ch"),
        ffmpeg=str(tmp_path / "fake-ffmpeg"),
        switch_defaults=True,
        capture_factory=factory,
        use_coreaudio=True,
        state_path=state_path,
    )
    killed.start()
    assert state_path.is_file()
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["default_input"] == 139 and saved["default_output"] == 117
    assert saved["playback_volume"] == {"0": 0.4375}
    assert saved["playback_volume_applied"] == {"0": 1.0}
    # Simulate a dead owner pid from the previous process.
    saved["pid"] = 999999
    saved["pid_lstart"] = "Sat Dec 26 10:00:00 2026"
    state_path.write_text(json.dumps(saved), encoding="utf-8")

    # Next process recovers the pending state before recording new values.
    events.clear()
    monkeypatch.setattr(
        macos_audio,
        "find_device",
        lambda name: macos_audio.CoreAudioDevice(78 if name == "BlackHole 2ch" else 100, name),
    )
    assert restore_pending_audio_state(state_path) is True
    assert ("default", "input", 139) in events
    assert ("default", "output", 117) in events
    assert ("restore_vol", 100, {0: 0.4375}) in events
    assert not state_path.exists()


def test_pending_state_restores_volume_and_defaults_without_ffmpeg(monkeypatch, tmp_path):
    import chatvault_mcp.voice.audio as audio_mod

    monkeypatch.setattr(audio_mod.sys, "platform", "darwin")
    events = []
    state_path = tmp_path / "audio-state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema": "chatvault.call_audio_route.v1",
                "pid": 123,
                "playback_device_id": 100,
                "playback_volume": {"0": 0.4375},
                "playback_volume_applied": {"0": 1.0},
                "defaults_switched": True,
                "default_input": 139,
                "default_output": 117,
                "default_input_applied": 100,
                "default_output_applied": 78,
                "capture_device_id": 78,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(macos_audio, "get_output_volume_state", lambda dev_id: {0: 1.0})
    monkeypatch.setattr(
        macos_audio,
        "restore_output_volume_state",
        lambda dev_id, state: events.append(("restore_vol", dev_id, state)) or True,
    )
    monkeypatch.setattr(
        macos_audio,
        "get_default_device",
        lambda kind: 100 if kind == "input" else 78,
    )
    monkeypatch.setattr(
        macos_audio,
        "set_default_device",
        lambda kind, dev_id: events.append(("default", kind, dev_id)) or True,
    )
    import chatvault_mcp.voice.audio as audio_mod

    monkeypatch.setattr(
        audio_mod,
        "ffmpeg_executable",
        lambda: (_ for _ in ()).throw(AssertionError("ffmpeg must not be required to restore state")),
    )
    assert restore_pending_audio_state(state_path) is True
    assert ("restore_vol", 100, {0: 0.4375}) in events
    assert ("default", "input", 139) in events
    assert ("default", "output", 117) in events
    assert not state_path.exists()


def test_pending_state_preserves_user_changed_volume_and_defaults(monkeypatch, tmp_path):
    import chatvault_mcp.voice.audio as audio_mod

    monkeypatch.setattr(audio_mod.sys, "platform", "darwin")
    events = []
    state_path = tmp_path / "audio-state.json"
    state_path.write_text(
        json.dumps(
            {
                "schema": "chatvault.call_audio_route.v1",
                "pid": 123,
                "playback_device_id": 100,
                "playback_volume": {"0": 0.4375},
                "playback_volume_applied": {"0": 1.0},
                "defaults_switched": True,
                "default_input": 139,
                "default_output": 117,
                "default_input_applied": 100,
                "default_output_applied": 78,
                "capture_device_id": 78,
            }
        ),
        encoding="utf-8",
    )
    # User changed volume to 0.6 and default devices after the crash.
    monkeypatch.setattr(macos_audio, "get_output_volume_state", lambda dev_id: {0: 0.6})
    monkeypatch.setattr(
        macos_audio,
        "restore_output_volume_state",
        lambda dev_id, state: events.append(("restore_vol", dev_id, state)) or True,
    )
    monkeypatch.setattr(
        macos_audio,
        "get_default_device",
        lambda kind: 55 if kind == "input" else 56,
    )
    monkeypatch.setattr(
        macos_audio,
        "set_default_device",
        lambda kind, dev_id: events.append(("default", kind, dev_id)) or True,
    )
    assert restore_pending_audio_state(state_path) is True
    assert ("restore_vol", 100, {0: 0.6}) in events
    assert ("default", "input", 55) in events
    assert ("default", "output", 56) in events


def test_stale_capture_kill_requires_matching_ffmpeg_identity(monkeypatch, tmp_path):
    import chatvault_mcp.voice.audio as audio_mod

    monkeypatch.setattr(audio_mod.sys, "platform", "darwin")

    state_path = tmp_path / "audio-state.json"
    payload = {
        "schema": "chatvault.call_audio_route.v1",
        "pid": 123,
        "playback_device_id": 100,
        "playback_volume": {"0": 0.4375},
        "playback_volume_applied": {"0": 1.0},
        "defaults_switched": False,
        "capture_pid": 4242,
        "capture_lstart": "Sat Dec 26 10:00:00 2026",
        "capture_device_index": 0,
    }
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(macos_audio, "get_output_volume_state", lambda dev_id: {0: 1.0})
    monkeypatch.setattr(macos_audio, "restore_output_volume_state", lambda dev_id, state: True)
    killed = []
    monkeypatch.setattr(audio_mod.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(
        audio_mod,
        "_process_identity",
        lambda pid: ("/opt/homebrew/bin/ffmpeg -f avfoundation -i :0 ...", "Sat Dec 26 10:00:00 2026"),
    )
    assert restore_pending_audio_state(state_path) is True
    assert killed == [4242]

    # Reused pid with a different process/start time is not killed.
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    killed.clear()
    monkeypatch.setattr(
        audio_mod,
        "_process_identity",
        lambda pid: ("/opt/homebrew/bin/ffmpeg -f avfoundation -i :0 ...", "Sat Dec 26 10:05:00 2026"),
    )
    assert restore_pending_audio_state(state_path) is True
    assert killed == []
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        audio_mod,
        "_process_identity",
        lambda pid: ("/usr/bin/python3 some-other-job", "Sat Dec 26 10:00:00 2026"),
    )
    assert restore_pending_audio_state(state_path) is True
    assert killed == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX 0600/0700 private permissions")
def test_call_temp_workspace_is_private_and_stale_dirs_cleaned(monkeypatch, tmp_path):
    import chatvault_mcp.voice.audio as audio_mod

    monkeypatch.setattr(audio_mod, "CALL_TEMP_ROOT", tmp_path / "call-tmp")
    stale = audio_mod.call_temp_root() / "999999-stt-old"
    stale.mkdir(mode=0o700)
    live = audio_mod.call_temp_root() / f"{audio_mod.os.getpid()}-stt-live"
    live.mkdir(mode=0o700)
    assert audio_mod.cleanup_stale_call_temp_dirs() == 1
    assert not stale.exists() and live.exists()

    seen = {}

    class RecordingTranscriber:
        def transcribe(self, wav_path):
            seen["path"] = Path(wav_path)
            seen["file_mode"] = stat.S_IMODE(wav_path.stat().st_mode)
            seen["dir_mode"] = stat.S_IMODE(wav_path.parent.stat().st_mode)
            return "原话"

    backend = VirtualAudioCallBackend(
        session=_FakeSession([]),
        transcriber=RecordingTranscriber(),
        brain=ScriptedScreeningBrain(),
    )
    assert backend._transcribe_pcm(_tone()) == "原话"
    assert seen["file_mode"] == 0o600
    assert seen["dir_mode"] == 0o700
    assert not seen["path"].exists()
    assert not seen["path"].parent.exists()


def test_summary_preserves_raw_transcript_with_external_summary():
    backend = VirtualAudioCallBackend(
        session=_FakeSession([]),
        transcriber=_FakeTranscriber([]),
        brain=ScriptedScreeningBrain(),
    )
    backend.caller_utterances = ["原话可能有同音字"]
    backend.urgent = False
    backend._finalize_summary(BrainReply("ok", True, summary="自定义摘要"))
    assert backend.summary_text == "自定义摘要：原话可能有同音字（原始转写，可能有误）"


def test_backend_log_transcript_opt_in():
    logs = []
    backend = VirtualAudioCallBackend(
        session=_FakeSession([]),
        transcriber=_FakeTranscriber([]),
        brain=ScriptedScreeningBrain(),
        logger=logs.append,
        log_transcript=True,
    )
    backend.speak("测试回复")
    assert any("[assistant] 测试回复" in line for line in logs)



def test_process_identity_parses_lstart_and_full_command(monkeypatch):
    from types import SimpleNamespace

    import chatvault_mcp.voice.audio as audio_mod

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "Sat Dec 26 10:15:32 2026     /opt/homebrew/bin/ffmpeg "
                "-hide_banner -loglevel error -f avfoundation -i :0 -t 2 -f null -\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(audio_mod.subprocess, "run", fake_run)
    command, lstart = audio_mod._process_identity(4242)
    assert calls and calls[0][0][:4] == ["ps", "-ww", "-p", "4242"]
    assert calls[0][1]["env"]["LC_ALL"] == "C"
    assert lstart == "Sat Dec 26 10:15:32 2026"
    assert command.startswith("/opt/homebrew/bin/ffmpeg")
    assert ":0" in command.split()


def test_pending_state_refuses_restore_while_owner_alive(monkeypatch, tmp_path):
    import chatvault_mcp.voice.audio as audio_mod

    monkeypatch.setattr(audio_mod.sys, "platform", "darwin")

    state_path = tmp_path / "audio-state.json"
    payload = {
        "schema": "chatvault.call_audio_route.v1",
        "pid": 4242,
        "pid_lstart": "Sat Dec 26 10:00:00 2026",
        "playback_device_id": 100,
        "playback_volume": {"0": 0.4375},
        "playback_volume_applied": {"0": 1.0},
        "defaults_switched": False,
    }
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        audio_mod,
        "_process_identity",
        lambda pid: ("python call-assistant", "Sat Dec 26 10:00:00 2026") if int(pid) == 4242 else ("", ""),
    )
    events = []
    monkeypatch.setattr(
        macos_audio,
        "restore_output_volume_state",
        lambda dev_id, state: events.append(("restore_vol", dev_id, state)) or True,
    )
    assert restore_pending_audio_state(state_path) is False
    assert events == []
    assert state_path.exists()

    session = VirtualAudioSession(
        capture_device=AudioDevice(0, "BlackHole 2ch"),
        playback_device=AudioDevice(3, "BlackHole 16ch"),
        ffmpeg=str(tmp_path / "fake-ffmpeg"),
        use_coreaudio=True,
        state_path=state_path,
    )
    try:
        session.start()
    except AudioDeviceError as exc:
        assert "Another call-assistant" in str(exc)
    else:
        raise AssertionError("expected AudioDeviceError for live owner")
    session.close()
    assert state_path.exists()


def test_close_without_start_preserves_pending_journal(tmp_path):
    state_path = tmp_path / "audio-state.json"
    state_path.write_text("{}", encoding="utf-8")
    session = VirtualAudioSession(
        capture_device=AudioDevice(0, "BlackHole 2ch"),
        playback_device=AudioDevice(3, "BlackHole 16ch"),
        ffmpeg=str(tmp_path / "fake-ffmpeg"),
        use_coreaudio=False,
        state_path=state_path,
    )
    session.close()
    assert state_path.exists()


def test_close_retries_failed_restore_and_clears_journal_on_success(monkeypatch, tmp_path):
    import chatvault_mcp.voice.audio as audio_mod

    state_path = tmp_path / "audio-state.json"
    monkeypatch.setattr(audio_mod, "_process_identity", lambda pid: ("python", "Sat Dec 26 10:00:00 2026"))
    monkeypatch.setattr(
        macos_audio,
        "find_device",
        lambda name: macos_audio.CoreAudioDevice(100, name),
    )
    monkeypatch.setattr(macos_audio, "get_output_volume_state", lambda dev_id: {0: 0.4375})
    monkeypatch.setattr(macos_audio, "set_output_volume", lambda dev_id, value: True)
    restore_results = [False, True]

    def fake_restore(dev_id, state):
        return restore_results.pop(0)

    monkeypatch.setattr(macos_audio, "restore_output_volume_state", fake_restore)

    capture = _FakeCapture()

    def factory(dev):
        class Stream:
            def start(self_inner):
                return capture

        return Stream()

    session = VirtualAudioSession(
        capture_device=AudioDevice(0, "BlackHole 2ch"),
        playback_device=AudioDevice(3, "BlackHole 16ch"),
        ffmpeg=str(tmp_path / "fake-ffmpeg"),
        capture_factory=factory,
        use_coreaudio=True,
        state_path=state_path,
    )
    session.start()
    assert state_path.exists()
    session.close()
    assert state_path.exists()
    session.close()
    assert not state_path.exists()


def test_call_assistant_cli_reports_macos_only_on_non_darwin(monkeypatch):
    from click.testing import CliRunner

    from chatvault_mcp.cli import main as cli_main

    monkeypatch.setattr(sys, "platform", "win32")
    result = CliRunner().invoke(cli_main, ["call-assistant"])
    assert result.exit_code == 1
    assert "supports macOS virtual audio devices only" in result.output


def test_package_cli_help_works_on_windows(monkeypatch):
    from click.testing import CliRunner

    from chatvault_mcp.cli import main as cli_main

    monkeypatch.setattr(sys, "platform", "win32")
    result = CliRunner().invoke(cli_main, ["--help"])
    assert result.exit_code == 0
    assert "call-assistant" in result.output


def test_allow_any_default_is_closed():
    assert ScreeningPolicy().allow_any is False
    assert ScreeningPolicy.from_mapping({"enabled": True, "auto_answer": True}).allow_any is False


def test_live_coreaudio_helper_readonly_when_on_macos():
    if sys.platform != "darwin":
        return
    devices = macos_audio.list_devices()
    if not devices:
        pytest.skip("headless macOS runner has no CoreAudio devices")
    assert any(d.name for d in devices)
    if macos_audio.get_default_device("output") is None:
        pytest.skip("headless macOS runner has no CoreAudio default output")


def test_call_assistant_cli_requires_caller_when_allow_any_is_default_off(monkeypatch):
    from click.testing import CliRunner

    import chatvault_mcp.voice.audio as audio_mod
    from chatvault_mcp.cli import main as cli_main

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(audio_mod, "list_capture_devices", lambda: [AudioDevice(0, "BlackHole 2ch")])
    monkeypatch.setattr(
        audio_mod,
        "list_playback_devices",
        lambda: [AudioDevice(3, "BlackHole 2ch")],
    )
    result = CliRunner().invoke(
        cli_main,
        [
            "call-assistant",
            "--capture-device",
            "BlackHole 2ch",
            "--playback-device",
            "BlackHole 2ch",
            "--transcribe-cmd",
            "true",
        ],
    )
    assert result.exit_code == 1
    assert "Pass --caller" in result.output


def test_whisper_cli_prompt_is_passed_without_shell(monkeypatch, tmp_path):
    from types import SimpleNamespace

    import chatvault_mcp.db.multimodal_index as multimodal

    model = tmp_path / "ggml-test.bin"
    model.write_bytes(b"x")
    wav = tmp_path / "utterance.wav"
    wav.write_bytes(b"x")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout="测试转写\n", stderr="")

    monkeypatch.setattr(multimodal.subprocess, "run", fake_run)
    transcriber = multimodal.WhisperCliTranscriber(
        model_path=model,
        binary=sys.executable,
        language="zh",
        prompt="请用简体中文转写。",
    )
    assert transcriber.available()
    assert transcriber.transcribe(wav) == "测试转写"
    assert calls and calls[0][0][-2:] == ["--prompt", "请用简体中文转写。"]
    assert "-l" in calls[0][0] and calls[0][0][calls[0][0].index("-l") + 1] == "zh"
    assert calls[0][1].get("shell") is not True

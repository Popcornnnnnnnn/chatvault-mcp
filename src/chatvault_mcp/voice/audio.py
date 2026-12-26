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

"""Local audio plumbing for the virtual-sound-card call assistant (macOS)."""
from __future__ import annotations

from array import array
from collections import deque
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional, Tuple
import wave

from chatvault_mcp.voice import macos_audio

CAPTURE_SAMPLE_RATE = 16000
PLAYBACK_SAMPLE_RATE = 48000
DEFAULT_FRAME_MS = 60
_AUDIO_STATE_SCHEMA = "chatvault.call_audio_route.v1"
DEFAULT_AUDIO_STATE_PATH = Path.home() / ".cache" / "chatvault-mcp" / "call-assistant-audio-state.json"
CALL_TEMP_ROOT = Path.home() / ".cache" / "chatvault-mcp" / "call-tmp"
_RE_CAPTURE_DEVICE = re.compile(r"\]\s*\[(\d+)\]\s+(.*)$")
_RE_PLAYBACK_DEVICE = re.compile(r"\[AudioToolbox[^\]]*\]\s*\[(\d+)\]\s+(.*)$")


class AudioDeviceError(RuntimeError):
    pass


class AudioCaptureError(RuntimeError):
    pass


class AudioPlaybackError(RuntimeError):
    pass


@dataclass(frozen=True)
class AudioDevice:
    index: int
    name: str


def ffmpeg_executable() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise AudioDeviceError("ffmpeg not found on PATH; install it (brew install ffmpeg) to route call audio")
    return path


def parse_capture_devices(text: str) -> List[AudioDevice]:
    devices: List[AudioDevice] = []
    in_audio = False
    for line in text.splitlines():
        if "AVFoundation audio devices:" in line:
            in_audio = True
            continue
        if not in_audio:
            continue
        m = _RE_CAPTURE_DEVICE.search(line)
        if not m:
            continue
        raw = m.group(2).strip()
        name = re.split(r"\s+\[(?:uid|serial):", raw, maxsplit=1)[0].strip()
        devices.append(AudioDevice(index=int(m.group(1)), name=name))
    return devices


def parse_playback_devices(text: str) -> List[AudioDevice]:
    devices: List[AudioDevice] = []
    in_list = False
    for line in text.splitlines():
        if "CoreAudio devices:" in line:
            in_list = True
            continue
        if not in_list:
            continue
        m = _RE_PLAYBACK_DEVICE.search(line)
        if not m:
            continue
        raw = m.group(2).strip()
        name = raw.rsplit(", ", 1)[0].strip() if ", " in raw else raw
        devices.append(AudioDevice(index=int(m.group(1)), name=name))
    return devices


def list_capture_devices(ffmpeg: Optional[str] = None) -> List[AudioDevice]:
    exe = ffmpeg or ffmpeg_executable()
    proc = subprocess.run(
        [exe, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    return parse_capture_devices(proc.stderr or "")


def list_playback_devices(ffmpeg: Optional[str] = None) -> List[AudioDevice]:
    exe = ffmpeg or ffmpeg_executable()
    proc = subprocess.run(
        [
            exe,
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=mono",
            "-t",
            "0.05",
            "-f",
            "audiotoolbox",
            "-list_devices",
            "true",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    return parse_playback_devices(proc.stderr or "")


def resolve_device(spec: str, devices: List[AudioDevice], *, kind: str) -> AudioDevice:
    raw = str(spec or "").strip()
    if not raw:
        raise AudioDeviceError(f"No {kind} device specified")
    if raw.isdigit():
        idx = int(raw)
        for dev in devices:
            if dev.index == idx:
                return dev
        raise AudioDeviceError(f"No {kind} device with index {idx}; available: {_device_names(devices)}")
    needle = raw.casefold()
    exact = [d for d in devices if d.name.strip().casefold() == needle]
    if exact:
        return exact[0]
    partial = [d for d in devices if needle in d.name.strip().casefold()]
    if len(partial) == 1:
        return partial[0]
    available = _device_names(devices)
    if len(partial) > 1:
        raise AudioDeviceError(f"Ambiguous {kind} device {raw!r}; available: {available}")
    raise AudioDeviceError(f"{kind.title()} device {raw!r} not found; available: {available}")


def _device_names(devices: List[AudioDevice]) -> str:
    return ", ".join(f"[{d.index}] {d.name}" for d in devices) or "(none)"


def choose_playback_device(capture: AudioDevice, devices: List[AudioDevice]) -> AudioDevice:
    """Pick a distinct loopback output for TTS injection, preferring BlackHole variants."""
    preferred = ["BlackHole 16ch", "BlackHole 64ch"]
    for name in preferred:
        for dev in devices:
            if dev.name.strip().casefold() == name.casefold() and dev.name != capture.name:
                return dev
    candidates = [
        d
        for d in devices
        if d.name != capture.name
        and any(tag in d.name.casefold() for tag in ("blackhole", "loopback"))
    ]
    if candidates:
        return candidates[0]
    raise AudioDeviceError(
        "Need a second loopback output device for the assistant voice (distinct from "
        f"{capture.name!r}). Install one with 'brew install --cask blackhole-16ch' "
        "or pass --playback-device explicitly. Available: " + _device_names(devices)
    )


def pcm16_rms(frame: bytes) -> float:
    """Root-mean-square amplitude of signed little-endian 16-bit PCM."""
    usable = len(frame) - (len(frame) % 2)
    if usable <= 0:
        return 0.0
    samples = array("h")
    samples.frombytes(frame[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return 0.0
    total = sum(s * s for s in samples)
    return math.sqrt(total / len(samples))


def normalize_pcm16(pcm: bytes, *, target_peak: int = 18000, max_gain: float = 64.0) -> bytes:
    """Lift quiet virtual-device captures without amplifying pure silence."""
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return b""
    samples = array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    peak = max((abs(s) for s in samples), default=0)
    if peak == 0:
        return pcm[:usable]
    gain = min(max_gain, max(1.0, target_peak / float(peak)))
    out = array("h", (max(-32768, min(32767, int(round(s * gain)))) for s in samples))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def call_temp_root() -> Path:
    root = CALL_TEMP_ROOT
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def cleanup_stale_call_temp_dirs(root: Optional[Path] = None) -> int:
    """Remove per-pid call temp dirs whose owning process is gone."""
    base = Path(root) if root is not None else CALL_TEMP_ROOT
    if not base.is_dir():
        return 0
    removed = 0
    for child in base.iterdir():
        if not child.is_dir():
            continue
        match = re.match(r"^(\d+)-", child.name)
        if not match:
            continue
        pid = int(match.group(1))
        if pid == os.getpid():
            continue
        alive = True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
        except OSError:
            alive = False
        if not alive:
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed


def call_temp_dir(prefix: str = "call") -> tempfile.TemporaryDirectory[str]:
    base = call_temp_root()
    cleanup_stale_call_temp_dirs(base)
    return tempfile.TemporaryDirectory(prefix=f"{os.getpid()}-{prefix}-", dir=base)


def write_wav(path: Path, pcm: bytes, *, sample_rate: int = CAPTURE_SAMPLE_RATE) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    try:
        Path(path).chmod(0o600)
    except OSError:
        pass


class EnergyVad:
    """Small dependency-free frame-energy VAD with pre-roll and max utterance length."""

    def __init__(
        self,
        *,
        sample_rate: int = CAPTURE_SAMPLE_RATE,
        frame_ms: int = DEFAULT_FRAME_MS,
        rms_threshold: float = 250.0,
        min_speech_ms: int = 180,
        silence_ms: int = 900,
        max_utterance_ms: int = 15000,
        pre_roll_ms: int = 180,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = max(10, int(frame_ms))
        self.frame_bytes = int(sample_rate * self.frame_ms / 1000) * 2
        self.rms_threshold = max(1.0, float(rms_threshold))
        self.min_speech_ms = max(self.frame_ms, int(min_speech_ms))
        self.silence_ms = max(self.frame_ms, int(silence_ms))
        self.max_utterance_ms = max(self.min_speech_ms, int(max_utterance_ms))
        self._pre_roll: deque[bytes] = deque(maxlen=max(1, math.ceil(pre_roll_ms / self.frame_ms)))
        self._current = bytearray()
        self._in_speech = False
        self._voiced_ms = 0
        self._silence_ms = 0
        self._total_ms = 0
        self.last_voiced = False

    def reset(self) -> None:
        self._pre_roll.clear()
        self._current.clear()
        self._in_speech = False
        self._voiced_ms = 0
        self._silence_ms = 0
        self._total_ms = 0
        self.last_voiced = False

    def feed(self, frame: bytes) -> Tuple[Optional[bytes], bool]:
        if not frame:
            return None, False
        voiced = pcm16_rms(frame) >= self.rms_threshold
        self.last_voiced = voiced
        if not self._in_speech:
            if voiced:
                self._in_speech = True
                self._current = bytearray()
                for pre in self._pre_roll:
                    self._current.extend(pre)
                    self._total_ms += self.frame_ms
                self._current.extend(frame)
                self._total_ms += self.frame_ms
                self._voiced_ms = self.frame_ms
                self._silence_ms = 0
            else:
                self._pre_roll.append(bytes(frame))
            return None, voiced

        self._current.extend(frame)
        self._total_ms += self.frame_ms
        if voiced:
            self._voiced_ms += self.frame_ms
            self._silence_ms = 0
        else:
            self._silence_ms += self.frame_ms

        if self._voiced_ms < self.min_speech_ms:
            if self._silence_ms >= self.silence_ms:
                self._finish_without_emit()
            return None, voiced
        if self._silence_ms >= self.silence_ms or self._total_ms >= self.max_utterance_ms:
            utterance = self._finish()
            return utterance, voiced
        return None, voiced

    def _finish_without_emit(self) -> None:
        self._in_speech = False
        self._current.clear()
        self._voiced_ms = 0
        self._silence_ms = 0
        self._total_ms = 0
        self._pre_roll.clear()

    def _finish(self) -> bytes:
        pcm = bytes(self._current)
        self._in_speech = False
        self._current.clear()
        self._voiced_ms = 0
        self._silence_ms = 0
        self._total_ms = 0
        self._pre_roll.clear()
        return pcm


class CaptureStream:
    """ffmpeg avfoundation raw 16 kHz mono capture subprocess."""

    def __init__(
        self,
        device: AudioDevice,
        *,
        ffmpeg: Optional[str] = None,
        sample_rate: int = CAPTURE_SAMPLE_RATE,
        frame_bytes: Optional[int] = None,
    ) -> None:
        self.device = device
        self.ffmpeg = ffmpeg or ffmpeg_executable()
        self.sample_rate = sample_rate
        self._proc: Optional[subprocess.Popen] = None
        self._buffer = bytearray()

    def start(self) -> "CaptureStream":
        cmd = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "avfoundation",
            "-i",
            f":{self.device.index}",
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(self.sample_rate),
            "-f",
            "s16le",
            "-",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        return self

    def read(self, nbytes: int, *, timeout: float = 0.5) -> bytes:
        assert self._proc is not None and self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + max(0.0, timeout)
        while len(self._buffer) < nbytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                break
            chunk = os.read(fd, max(4096, nbytes - len(self._buffer)))
            if not chunk:
                break
            self._buffer.extend(chunk)
        if len(self._buffer) < nbytes:
            data = bytes(self._buffer)
            self._buffer.clear()
            return data
        data = bytes(self._buffer[:nbytes])
        del self._buffer[:nbytes]
        return data

    def drain(self) -> bytes:
        assert self._proc is not None and self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        discarded = bytearray()
        while True:
            ready, _, _ = select.select([fd], [], [], 0.0)
            if not ready:
                break
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            discarded.extend(chunk)
        self._buffer.clear()
        return bytes(discarded)

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc is not None else None

    def close(self) -> None:
        if self._proc is None:
            return
        proc, self._proc = self._proc, None
        try:
            if proc.stdout is not None:
                proc.stdout.close()
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
        except Exception:
            pass
        finally:
            if proc.stderr is not None:
                proc.stderr.close()

    def __enter__(self) -> "CaptureStream":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()


def speak_with_say(
    text: str,
    *,
    playback_device: AudioDevice,
    voice: str = "",
    ffmpeg: Optional[str] = None,
    say_bin: Optional[str] = None,
) -> None:
    """Render text with the macOS `say` voice, then play it into the chosen output device."""
    content = str(text or "").strip()
    if not content:
        return
    say_exe = say_bin or shutil.which("say") or "/usr/bin/say"
    exe = ffmpeg or ffmpeg_executable()
    timeout = max(15.0, len(content) * 0.6 + 8.0)
    with call_temp_dir("tts") as tmp:
        aiff = Path(tmp) / "speech.aiff"
        cmd = [say_exe]
        if voice:
            cmd += ["-v", voice]
        cmd += ["-o", str(aiff), "-f", "-"]
        try:
            proc = subprocess.run(
                cmd,
                input=content,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AudioPlaybackError(f"say failed: {exc}") from exc
        if proc.returncode != 0 or not aiff.is_file() or aiff.stat().st_size == 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:200]
            raise AudioPlaybackError(f"say failed ({proc.returncode}): {detail}")
        try:
            aiff.chmod(0o600)
        except OSError:
            pass
        play_cmd = [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(aiff),
            "-ar",
            str(PLAYBACK_SAMPLE_RATE),
            "-ac",
            "1",
            "-f",
            "audiotoolbox",
            "-audio_device_index",
            str(playback_device.index),
            "-",
        ]
        try:
            proc = subprocess.run(
                play_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AudioPlaybackError(f"audio playback failed: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()[:200]
            raise AudioPlaybackError(f"audio playback failed ({proc.returncode}): {detail}")


def _write_private_json(path: Path, payload: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _process_identity(pid: int) -> Tuple[str, str]:
    """Return (command, lstart) for a pid, or empty strings when unavailable."""
    env = {**os.environ, "LC_ALL": "C"}
    try:
        proc = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "lstart=", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return "", ""
    if proc.returncode != 0:
        return "", ""
    line = proc.stdout.strip()
    if not line:
        return "", ""
    # With LC_ALL=C on macOS, lstart is columns 1-5 (Day Mon DD HH:MM:SS YYYY),
    # followed by the full command line because -ww prevents truncation.
    match = re.match(
        r"^([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(.*)$",
        line,
    )
    if not match:
        return line, ""
    return match.group(2).strip(), " ".join(match.group(1).split())


def _kill_stale_capture(data: Dict[str, object]) -> None:
    stale_pid = data.get("capture_pid")
    expected_lstart = str(data.get("capture_lstart") or "")
    if not stale_pid or not expected_lstart:
        return
    try:
        pid = int(stale_pid)
    except (ValueError, TypeError):
        return
    command, lstart = _process_identity(pid)
    if not lstart or lstart != expected_lstart:
        return
    low = command.casefold()
    if "ffmpeg" not in low or "avfoundation" not in low:
        return
    device_index = data.get("capture_device_index")
    if device_index is not None and f":{device_index}" not in command.split():
        return
    try:
        os.kill(pid, 15)
    except OSError:
        pass


def _volume_state_for_restore(
    playback_id: int,
    previous: Dict[int, float],
    applied: Dict[int, float],
) -> Dict[int, float]:
    target = {int(k): float(v) for k, v in previous.items()}
    if not applied:
        return target
    try:
        current = macos_audio.get_output_volume_state(playback_id)
    except Exception:
        current = {}
    if not isinstance(current, dict):
        return target
    for key, applied_value in applied.items():
        cur = current.get(int(key))
        if cur is not None and abs(float(cur) - float(applied_value)) > 0.01:
            target[int(key)] = float(cur)
    return target


def _restore_state_payload(data: Dict[str, object]) -> bool:
    _kill_stale_capture(data)
    ok = True
    if data.get("defaults_switched"):
        prev_in = data.get("default_input")
        prev_out = data.get("default_output")
        current_in = macos_audio.get_default_device("input")
        current_out = macos_audio.get_default_device("output")
        applied_in = data.get("default_input_applied")
        applied_out = data.get("default_output_applied")
        target_in = prev_in
        if prev_in and applied_in and current_in not in (None, int(applied_in)):
            target_in = current_in
        target_out = prev_out
        if prev_out and applied_out and current_out not in (None, int(applied_out)):
            target_out = current_out
        if target_in:
            ok = macos_audio.set_default_device("input", int(target_in)) and ok
        if target_out:
            ok = macos_audio.set_default_device("output", int(target_out)) and ok
    playback_id = data.get("playback_device_id")
    raw_volume = data.get("playback_volume")
    raw_applied = data.get("playback_volume_applied")
    if playback_id and isinstance(raw_volume, dict) and raw_volume:
        volume_state = {int(k): float(v) for k, v in raw_volume.items()}
        applied_state = (
            {int(k): float(v) for k, v in raw_applied.items()}
            if isinstance(raw_applied, dict)
            else {}
        )
        target = _volume_state_for_restore(int(playback_id), volume_state, applied_state)
        ok = macos_audio.restore_output_volume_state(int(playback_id), target) and ok
    return ok


def _state_owner_is_alive(data: Dict[str, object]) -> bool:
    pid = data.get("pid")
    expected_lstart = str(data.get("pid_lstart") or "")
    if not pid or not expected_lstart:
        return False
    try:
        pid_int = int(pid)
    except (ValueError, TypeError):
        return False
    command, lstart = _process_identity(pid_int)
    return bool(command and lstart and lstart == expected_lstart)


def restore_pending_audio_state(state_path: Optional[Path] = None) -> bool:
    """Restore routes saved by a previous run that was killed before cleanup."""
    path = Path(state_path) if state_path else DEFAULT_AUDIO_STATE_PATH
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        try:
            path.unlink()
        except OSError:
            pass
        return False
    if not isinstance(data, dict) or data.get("schema") != _AUDIO_STATE_SCHEMA:
        try:
            path.unlink()
        except OSError:
            pass
        return False
    if sys.platform != "darwin":
        return False
    if _state_owner_is_alive(data):
        return False
    ok = _restore_state_payload(data)
    if ok:
        try:
            path.unlink()
        except OSError:
            pass
    return ok


class VirtualAudioSession:
    """Two-loopback session: capture call audio on one device, inject TTS on another."""

    def __init__(
        self,
        *,
        capture_device: AudioDevice,
        playback_device: AudioDevice,
        ffmpeg: Optional[str] = None,
        tts_voice: str = "",
        switch_defaults: bool = False,
        capture_factory=None,
        speaker=None,
        use_coreaudio: Optional[bool] = None,
        state_path: Optional[Path] = None,
    ) -> None:
        self.capture_device = capture_device
        self.playback_device = playback_device
        self.ffmpeg = ffmpeg or ""
        self.tts_voice = tts_voice
        self.switch_defaults = bool(switch_defaults)
        self.state_path = Path(state_path) if state_path is not None else None
        self._capture_factory = capture_factory or (
            lambda dev: CaptureStream(dev, ffmpeg=self.ffmpeg or None)
        )
        self._speaker = speaker or (
            lambda text: speak_with_say(
                text,
                playback_device=self.playback_device,
                voice=self.tts_voice,
                ffmpeg=self.ffmpeg or None,
            )
        )
        self._use_coreaudio = sys.platform == "darwin" if use_coreaudio is None else bool(use_coreaudio)
        self._capture: Optional[CaptureStream] = None
        self._playback_id: Optional[int] = None
        self._capture_id: Optional[int] = None
        self._volume_state: Dict[int, float] = {}
        self._volume_applied: Dict[int, float] = {}
        self._prev_default_input: Optional[int] = None
        self._prev_default_output: Optional[int] = None
        self._defaults_switched = False
        self._applied_default_input: Optional[int] = None
        self._applied_default_output: Optional[int] = None
        self._active = False
        self._started = False
        self._journal_payload: Optional[Dict[str, object]] = None
        self.warnings: List[str] = []

    def _save_state(self, payload: Dict[str, object]) -> None:
        if self.state_path is None:
            return
        try:
            _write_private_json(self.state_path, payload)
        except OSError as exc:
            self.warnings.append(f"could not save audio route state: {exc}")

    def _clear_state(self) -> None:
        if self.state_path is not None:
            try:
                self.state_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def start(self) -> None:
        if self._started:
            return
        if self._use_coreaudio and self.state_path is not None:
            if self.state_path.is_file():
                try:
                    pending = json.loads(self.state_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pending = None
                if isinstance(pending, dict) and _state_owner_is_alive(pending):
                    raise AudioDeviceError(
                        "Another call-assistant process still owns the saved audio route; refusing to overwrite it"
                    )
            try:
                restore_pending_audio_state(self.state_path)
            except Exception as exc:
                self.warnings.append(f"pending audio route recovery failed: {exc}")
        self._active = True
        try:
            if self._use_coreaudio:
                play_core = macos_audio.find_device(self.playback_device.name)
                cap_core = None
                if self.switch_defaults:
                    cap_core = macos_audio.find_device(self.capture_device.name)
                    if cap_core is None or play_core is None:
                        raise AudioDeviceError(
                            "Cannot switch system defaults: capture or playback device missing from CoreAudio"
                        )
                    self._capture_id = cap_core.device_id
                    self._prev_default_input = macos_audio.get_default_device("input")
                    self._prev_default_output = macos_audio.get_default_device("output")
                if play_core is not None:
                    self._playback_id = play_core.device_id
                    self._volume_state = macos_audio.get_output_volume_state(play_core.device_id)
                else:
                    self.warnings.append(f"playback device {self.playback_device.name!r} not found in CoreAudio")
                if self.state_path is not None:
                    self._volume_applied = {key: 1.0 for key in self._volume_state}
                    self._applied_default_input = self._playback_id if self.switch_defaults else None
                    self._applied_default_output = self._capture_id if self.switch_defaults else None
                    _, main_lstart = _process_identity(os.getpid())
                    self._journal_payload = {
                        "schema": _AUDIO_STATE_SCHEMA,
                        "pid": os.getpid(),
                        "pid_lstart": main_lstart,
                        "playback_device_id": self._playback_id,
                        "playback_volume": {str(k): v for k, v in self._volume_state.items()},
                        "playback_volume_applied": {
                            str(k): v for k, v in self._volume_applied.items()
                        },
                        "defaults_switched": bool(self.switch_defaults),
                        "default_input": self._prev_default_input,
                        "default_output": self._prev_default_output,
                        "default_input_applied": self._applied_default_input,
                        "default_output_applied": self._applied_default_output,
                        "capture_device_id": self._capture_id,
                    }
                    self._save_state(self._journal_payload)
                if play_core is not None:
                    if not macos_audio.set_output_volume(play_core.device_id, 1.0):
                        self.warnings.append("playback volume could not be raised")
                if self.switch_defaults:
                    self._defaults_switched = True
                    if not macos_audio.set_default_device("output", self._capture_id):
                        raise AudioDeviceError("Failed to set system default output to capture device")
                    if not macos_audio.set_default_device("input", self._playback_id):
                        raise AudioDeviceError("Failed to set system default input to playback device")
            stream = self._capture_factory(self.capture_device)
            self._capture = stream.start()
            if self._journal_payload is not None:
                capture_pid = getattr(self._capture, "pid", None)
                self._journal_payload["capture_pid"] = capture_pid
                self._journal_payload["capture_device_index"] = self.capture_device.index
                if capture_pid:
                    _, lstart = _process_identity(int(capture_pid))
                    if lstart:
                        self._journal_payload["capture_lstart"] = lstart
                self._save_state(self._journal_payload)
            self._started = True
        except BaseException:
            self.close()
            raise

    def flush(self) -> None:
        if self._capture is not None:
            self._capture.drain()

    def read_frame(self, nbytes: int, *, timeout: float = 0.5) -> bytes:
        if self._capture is None:
            raise AudioCaptureError("Audio capture is not started")
        data = self._capture.read(nbytes, timeout=timeout)
        if not data:
            time.sleep(min(0.05, max(0.0, timeout)))
        return data

    def wait_for_audio(
        self,
        *,
        timeout: float,
        rms_threshold: float,
        frame_bytes: int,
        min_active_ms: int = 200,
        frame_ms: int = DEFAULT_FRAME_MS,
    ) -> bool:
        if self._capture is None:
            raise AudioCaptureError("Audio capture is not started")
        deadline = time.monotonic() + max(0.1, float(timeout))
        active_ms = 0
        while time.monotonic() < deadline:
            data = self.read_frame(frame_bytes, timeout=min(0.25, max(0.05, deadline - time.monotonic())))
            if not data:
                continue
            if pcm16_rms(data) >= rms_threshold:
                active_ms += frame_ms
                if active_ms >= min_active_ms:
                    return True
            else:
                active_ms = 0
        return False

    def speak(self, text: str) -> None:
        self._speaker(text)

    def close(self) -> None:
        if self._capture is not None:
            try:
                self._capture.close()
            finally:
                self._capture = None
        if not self._active:
            self._started = False
            return
        had_journal = self._journal_payload is not None
        restored_ok = True
        if self._use_coreaudio:
            if self._defaults_switched:
                current_in = macos_audio.get_default_device("input")
                current_out = macos_audio.get_default_device("output")
                target_in = self._prev_default_input
                if (
                    self._prev_default_input is not None
                    and self._applied_default_input is not None
                    and current_in not in (None, self._applied_default_input)
                ):
                    target_in = current_in
                target_out = self._prev_default_output
                if (
                    self._prev_default_output is not None
                    and self._applied_default_output is not None
                    and current_out not in (None, self._applied_default_output)
                ):
                    target_out = current_out
                in_ok = True
                out_ok = True
                if target_in is not None:
                    in_ok = bool(macos_audio.set_default_device("input", int(target_in)))
                if target_out is not None:
                    out_ok = bool(macos_audio.set_default_device("output", int(target_out)))
                if in_ok and out_ok:
                    self._defaults_switched = False
                restored_ok = in_ok and out_ok and restored_ok
            if self._playback_id is not None and self._volume_state:
                target_volume = _volume_state_for_restore(
                    self._playback_id, self._volume_state, self._volume_applied
                )
                volume_ok = bool(
                    macos_audio.restore_output_volume_state(self._playback_id, target_volume)
                )
                if volume_ok:
                    self._volume_state = {}
                    self._volume_applied = {}
                restored_ok = volume_ok and restored_ok
        if restored_ok:
            if had_journal:
                self._clear_state()
            self._journal_payload = None
            self._active = False
        self._started = False


__all__ = [
    "AudioCaptureError",
    "AudioDevice",
    "AudioDeviceError",
    "AudioPlaybackError",
    "CAPTURE_SAMPLE_RATE",
    "CALL_TEMP_ROOT",
    "CaptureStream",
    "DEFAULT_AUDIO_STATE_PATH",
    "DEFAULT_FRAME_MS",
    "EnergyVad",
    "PLAYBACK_SAMPLE_RATE",
    "VirtualAudioSession",
    "call_temp_dir",
    "call_temp_root",
    "choose_playback_device",
    "cleanup_stale_call_temp_dirs",
    "ffmpeg_executable",
    "list_capture_devices",
    "list_playback_devices",
    "normalize_pcm16",
    "parse_capture_devices",
    "parse_playback_devices",
    "pcm16_rms",
    "resolve_device",
    "restore_pending_audio_state",
    "speak_with_say",
    "write_wav",
]

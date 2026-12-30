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

"""Opt-in desktop workflow for joining WeChat groups from QR images.

The default ChatVault surface stays read-only. When ``auto_join_group`` is
explicitly enabled in ``config.json``, this module watches image messages in
allowlisted source chats, recognizes group QR codes, and delegates the
official-client interaction to a local adapter command. Results are recorded
locally, appended to a private JSONL event log, and optionally posted to a
loopback webhook.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as _dt
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shlex
import stat
import string
import subprocess
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
import urllib.request
from string import Formatter

from chatvault_mcp.db.embeddings import _NoRedirectHandler, validate_loopback_embed_url
from chatvault_mcp.env import get_env
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.private_files import (
    _make_private_directory,
    _reject_path_symlinks,
    cross_process_file_lock,
    open_private_input,
    private_output,
)

logger = logging.getLogger("chatvault_mcp.group_join")

SCHEMA_EVENT = "wechat.core.group_join.v1"
ADAPTER_DEBUG_ENV = "CHATVAULT_GROUP_JOIN_ADAPTER_DEBUG"
SCHEMA_REQUEST = "wechat.core.group_join.request.v1"
SCHEMA_RESULT = "wechat.core.group_join.result.v1"

VALID_ADAPTER_STATUSES = frozenset(
    {
        "joined",
        "pending",
        "already_member",
        "expired",
        "full",
        "not_group",
        "unclear",
        "failed",
    }
)
# Kept for readability in tests and docs.
TERMINAL_STATUSES = frozenset(
    {
        "joined",
        "pending",
        "already_member",
        "expired",
        "full",
        "not_group",
        "unclear",
        "failed",
    }
)
RETRYABLE_RECORD_STATUSES = frozenset({"adapter_unavailable"})

DEFAULT_APPLY_REASON = "Hi, I'd like to join the group."
_ALLOWED_TEMPLATE_FIELDS = frozenset(
    {"source_group", "source_session", "sender", "date", "time", "qr_digest"}
)
DEFAULT_GROUP_QR_PATTERNS = (
    r"^https?://weixin\.qq\.com/g/[A-Za-z0-9_-]+",
    r"^https?://u\.wechat\.com/[A-Za-z0-9_-]+",
)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_MAX_QR_LENGTH = 4096
_MAX_REASON_LENGTH = 200
_MAX_MESSAGE_LENGTH = 240
_MAX_GROUP_NAME_LENGTH = 120
_MAX_EVENT_LOG_BYTES = 8 * 1024 * 1024
_MAX_STATE_BYTES = 8 * 1024 * 1024
_MAX_ADAPTER_STDOUT = 1024 * 1024
_MAX_EVENT_RECORDS = 8000
_MAX_SESSION_DONE_KEYS = 4000
_MAX_SCAN_IMAGES = 200
_IMAGE_WAIT_SECONDS = 60


class GroupJoinError(RuntimeError):
    """Base error for group-join configuration and workflow failures."""


class GroupJoinConfigError(GroupJoinError, ValueError):
    """Invalid auto_join_group configuration."""


class QrDecodeError(GroupJoinError):
    """A local image could not be decoded as a QR code."""


class QrDecoderUnavailable(QrDecodeError):
    """No local QR decoder command or optional dependency is available."""


class AdapterNotConfiguredError(GroupJoinError):
    """The desktop adapter command is missing."""


class AdapterSpawnError(GroupJoinError):
    """The adapter process could not be started, so nothing was submitted."""


class AdapterUncertainError(GroupJoinError):
    """The adapter ran but its outcome cannot be trusted; never resubmit."""


class GroupJoinStateError(GroupJoinError):
    """The local state or event archive is corrupt or unsupported."""




def _split_command(command: str) -> List[str]:
    """Split a local command line while preserving Windows backslashes."""
    posix = os.name != "nt"
    parts = shlex.split(command, posix=posix)
    if not posix:
        cleaned = []
        for part in parts:
            if len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
                part = part[1:-1]
            cleaned.append(part)
        return cleaned
    return parts


def _clean_text(value: Any, *, max_len: int = 200) -> str:
    cleaned = _CTRL_RE.sub(" ", str(value or ""))
    return re.sub(r"\s+", " ", cleaned).strip()[:max_len]


def _coerce_bool(value: Any, *, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
    raise GroupJoinConfigError(f"{name} must be a boolean")


def _coerce_groups(raw: Any) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        parts = []
        for item in raw:
            if not isinstance(item, str):
                raise GroupJoinConfigError("auto_join_group.monitor_groups entries must be strings")
            parts.append(item.strip())
    else:
        raise GroupJoinConfigError("auto_join_group.monitor_groups must be a string or array")
    out: List[str] = []
    seen = set()
    for part in parts:
        if not part:
            continue
        cf = part.casefold()
        if cf not in seen:
            seen.add(cf)
            out.append(part)
    if len(out) > 100:
        raise GroupJoinConfigError("auto_join_group.monitor_groups supports at most 100 chats")
    return tuple(out)


def _coerce_patterns(raw: Any) -> Tuple[str, ...]:
    if raw is None:
        return DEFAULT_GROUP_QR_PATTERNS
    if isinstance(raw, str):
        items = (raw,)
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = tuple(raw)
    else:
        raise GroupJoinConfigError("auto_join_group.group_qr_patterns must be an array of regexes")
    patterns: List[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise GroupJoinConfigError("group_qr_patterns entries must be non-empty strings")
        try:
            re.compile(item)
        except re.error as exc:
            raise GroupJoinConfigError(f"Invalid group QR regex: {exc}") from exc
        patterns.append(item)
    return tuple(patterns) or DEFAULT_GROUP_QR_PATTERNS


def _validate_reason_template(template: str) -> str:
    if not isinstance(template, str):
        raise GroupJoinConfigError("auto_join_group.apply_reason must be a string")
    raw = template.strip()
    if len(raw) > 500:
        raise GroupJoinConfigError("auto_join_group.apply_reason is too long (max 500 characters)")
    if not raw:
        return ""
    try:
        parsed = list(Formatter().parse(raw))
    except ValueError as exc:
        raise GroupJoinConfigError(f"Invalid apply_reason template: {exc}") from exc
    for _, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if not field_name or any(ch in field_name for ch in ".["):
            raise GroupJoinConfigError(
                f"Unsupported apply_reason template field: {field_name!r}; "
                f"use only {', '.join('{' + n + '}' for n in sorted(_ALLOWED_TEMPLATE_FIELDS))}"
            )
        if field_name not in _ALLOWED_TEMPLATE_FIELDS:
            raise GroupJoinConfigError(
                f"Unsupported apply_reason template field: {field_name!r}; "
                f"use only {', '.join('{' + n + '}' for n in sorted(_ALLOWED_TEMPLATE_FIELDS))}"
            )
        if conversion:
            raise GroupJoinConfigError("apply_reason templates do not support conversion flags")
        if format_spec and not re.fullmatch(r"[<^>]?\d{0,3}", format_spec):
            raise GroupJoinConfigError("apply_reason templates support only plain width/alignment formats")
    return raw


def render_apply_reason(
    template: str,
    *,
    source_group: str = "",
    source_session: str = "",
    sender: str = "",
    when: Optional[_dt.datetime] = None,
    qr_digest: str = "",
) -> str:
    """Render the configured join-request message with bounded local values."""
    ts = when or _dt.datetime.now()
    values = {
        "source_group": _clean_text(source_group, max_len=120),
        "source_session": _clean_text(source_session, max_len=120),
        "sender": _clean_text(sender, max_len=80),
        "date": ts.strftime("%Y-%m-%d"),
        "time": ts.strftime("%H:%M"),
        "qr_digest": (qr_digest or "")[:16],
    }
    try:
        rendered = template.format(**values)
    except (KeyError, ValueError, IndexError) as exc:
        raise GroupJoinConfigError(f"Could not render apply_reason template: {exc}") from exc
    rendered = _clean_text(rendered, max_len=_MAX_REASON_LENGTH)
    return rendered


@dataclass(frozen=True)
class AutoJoinConfig:
    """Resolved opt-in configuration for the desktop group-join workflow."""

    enabled: bool = False
    monitor_groups: Tuple[str, ...] = ()
    apply_reason: str = DEFAULT_APPLY_REASON
    auto_submit: bool = False
    deduplicate: bool = True
    adapter_cmd: str = ""
    qr_decoder_cmd: str = ""
    group_qr_patterns: Tuple[str, ...] = DEFAULT_GROUP_QR_PATTERNS
    event_log: Optional[Path] = None
    webhook_url: Optional[str] = None
    state_path: Optional[Path] = None
    adapter_timeout_seconds: float = 45.0
    decoder_timeout_seconds: float = 20.0
    backfill_seconds: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise GroupJoinConfigError("auto_join_group.enabled must be a boolean")
        if self.enabled:
            if not self.monitor_groups:
                raise GroupJoinConfigError(
                    "auto_join_group.enabled requires at least one entry in monitor_groups"
                )
            if not self.adapter_cmd.strip():
                raise GroupJoinConfigError(
                    "auto_join_group.enabled requires adapter_cmd (the desktop adapter command)"
                )
        args = self.adapter_cmd.strip()
        if args:
            try:
                if not _split_command(args):
                    raise ValueError("empty command")
            except ValueError as exc:
                raise GroupJoinConfigError(f"Invalid auto_join_group.adapter_cmd: {exc}") from exc
        if self.qr_decoder_cmd.strip():
            try:
                if not _split_command(self.qr_decoder_cmd.strip()):
                    raise ValueError("empty command")
            except ValueError as exc:
                raise GroupJoinConfigError(
                    f"Invalid auto_join_group.qr_decoder_cmd: {exc}"
                ) from exc
        if self.webhook_url:
            try:
                validated = validate_loopback_embed_url(self.webhook_url)
            except ValueError as exc:
                raise GroupJoinConfigError(
                    f"auto_join_group.webhook_url must be a loopback URL: {exc}"
                ) from exc
            object.__setattr__(self, "webhook_url", validated)
        _validate_reason_template(self.apply_reason)
        _coerce_patterns(self.group_qr_patterns)
        if self.adapter_timeout_seconds <= 0 or self.adapter_timeout_seconds > 600:
            raise GroupJoinConfigError(
                "auto_join_group.adapter_timeout_seconds must be between 0 and 600"
            )
        if self.decoder_timeout_seconds <= 0 or self.decoder_timeout_seconds > 300:
            raise GroupJoinConfigError(
                "auto_join_group.decoder_timeout_seconds must be between 0 and 300"
            )
        if self.backfill_seconds < 0:
            raise GroupJoinConfigError("auto_join_group.backfill_seconds cannot be negative")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, base_dir: Optional[Path] = None) -> "AutoJoinConfig":
        if not isinstance(data, Mapping):
            raise GroupJoinConfigError("auto_join_group must be a JSON object")

        def path_value(key: str) -> Optional[Path]:
            raw = data.get(key)
            if raw is None or raw == "":
                return None
            if not isinstance(raw, str):
                raise GroupJoinConfigError(f"auto_join_group.{key} must be a path string")
            path = Path(raw).expanduser()
            if not path.is_absolute() and base_dir is not None:
                path = base_dir / path
            return path

        env_adapter = get_env("CHATVAULT_GROUP_JOIN_ADAPTER_CMD")
        env_decoder = get_env("CHATVAULT_GROUP_JOIN_QR_DECODER_CMD")
        adapter_cmd = (
            env_adapter if env_adapter is not None and env_adapter.strip()
            else str(data.get("adapter_cmd") or "")
        )
        decoder_cmd = (
            env_decoder if env_decoder is not None and env_decoder.strip()
            else str(data.get("qr_decoder_cmd") or "")
        )
        try:
            adapter_timeout = float(data.get("adapter_timeout_seconds", 45.0))
            decoder_timeout = float(data.get("decoder_timeout_seconds", 20.0))
            backfill = int(data.get("backfill_seconds", 0))
        except (TypeError, ValueError) as exc:
            raise GroupJoinConfigError(f"Invalid numeric auto_join_group setting: {exc}") from exc
        return cls(
            enabled=_coerce_bool(data.get("enabled", False), name="auto_join_group.enabled"),
            monitor_groups=_coerce_groups(data.get("monitor_groups")),
            apply_reason=str(data.get("apply_reason", DEFAULT_APPLY_REASON)),
            auto_submit=_coerce_bool(
                data.get("auto_submit", False), name="auto_join_group.auto_submit"
            ),
            deduplicate=_coerce_bool(
                data.get("deduplicate", True), name="auto_join_group.deduplicate"
            ),
            adapter_cmd=adapter_cmd.strip(),
            qr_decoder_cmd=decoder_cmd.strip(),
            group_qr_patterns=_coerce_patterns(data.get("group_qr_patterns")),
            event_log=path_value("event_log"),
            webhook_url=str(data.get("webhook_url") or "").strip() or None,
            state_path=path_value("state_path"),
            adapter_timeout_seconds=adapter_timeout,
            decoder_timeout_seconds=decoder_timeout,
            backfill_seconds=backfill,
        )

    @classmethod
    def from_file(
        cls,
        config_file: Optional[Path | str] = None,
        *,
        base_dir: Optional[Path] = None,
        data: Optional[Mapping[str, Any]] = None,
    ) -> "AutoJoinConfig":
        """Read ``auto_join_group`` from config.json or an explicit mapping."""
        if data is None:
            if config_file is None:
                from chatvault_mcp.config import config_path

                path = config_path()
            else:
                path = Path(config_file).expanduser()
            _reject_path_symlinks(path, check_leaf=True)
            if not path.is_file():
                data = {}
            else:
                try:
                    with open_private_input(path, require_owner=False) as fh:
                        loaded = json.load(fh)
                except (OSError, ValueError, TypeError) as exc:
                    raise GroupJoinConfigError(f"Cannot read config.json: {exc}") from exc
                if not isinstance(loaded, Mapping):
                    raise GroupJoinConfigError("config.json must contain a JSON object")
                section = loaded.get("auto_join_group", {})
                if section is None:
                    section = {}
                if not isinstance(section, Mapping):
                    raise GroupJoinConfigError("auto_join_group must be a JSON object")
                data = section
                if base_dir is None:
                    base_dir = path.parent
        return cls.from_dict(data, base_dir=base_dir)


def is_group_qr(qr_content: str, patterns: Sequence[str] = DEFAULT_GROUP_QR_PATTERNS) -> bool:
    """Return True when decoded QR text matches the configured group invite patterns."""
    text = (qr_content or "").strip()
    if not text:
        return False
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def normalize_qr_text(value: Any) -> str:
    if not isinstance(value, str):
        raise QrDecodeError("QR decoder returned a non-string payload")
    text = _CTRL_RE.sub("", value).strip()
    if len(text) > _MAX_QR_LENGTH:
        raise QrDecodeError("QR payload is unexpectedly large")
    return text


def _decode_qr_with_cv2(image_path: Path) -> Optional[str]:
    try:
        import cv2  # type: ignore[import-not-found]
    except ImportError as exc:
        raise QrDecoderUnavailable(
            "No QR decoder installed. Install the optional 'qr' extra "
            "(opencv-python-headless) or configure qr_decoder_cmd."
        ) from exc
    try:
        image = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
    except Exception as exc:  # pragma: no cover - depends on native library
        raise QrDecodeError("OpenCV could not read the image") from exc
    if image is None:
        raise QrDecodeError("Image could not be read for QR recognition")
    try:
        detector = cv2.QRCodeDetector()
        text, _points, _straight = detector.detectAndDecode(image)
        if isinstance(text, str) and text.strip():
            return normalize_qr_text(text)
        try:
            ok, texts, _pts, _straight = detector.detectAndDecodeMulti(image)
        except Exception:
            return None
        if ok and isinstance(texts, (list, tuple)):
            unique = [normalize_qr_text(t) for t in texts if isinstance(t, str) and t.strip()]
            unique = list(dict.fromkeys(unique))
            if not unique:
                return None
            if len(unique) > 1:
                raise QrDecodeError("Multiple QR codes found in the image")
            return unique[0]
        return None
    except QrDecodeError:
        raise
    except Exception as exc:  # pragma: no cover - depends on native library
        raise QrDecodeError("QR recognition failed") from exc


def _run_qr_decoder_command(
    command: str, image_path: Path, *, timeout: float
) -> Optional[str]:
    argv = _split_command(command)
    if not argv:
        raise QrDecoderUnavailable("qr_decoder_cmd is empty")
    request = {
        "schema": SCHEMA_REQUEST,
        "action": "decode_qr",
        "image_path": str(image_path),
    }
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise QrDecoderUnavailable("Configured qr_decoder_cmd executable was not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise QrDecodeError("QR decoder timed out") from exc
    except OSError as exc:
        raise QrDecoderUnavailable("Configured qr_decoder_cmd could not be started") from exc
    if proc.returncode != 0:
        raise QrDecodeError("QR decoder exited nonzero")
    if len(proc.stdout) > _MAX_ADAPTER_STDOUT:
        raise QrDecodeError("QR decoder produced too much output")
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise QrDecodeError("QR decoder returned invalid JSON") from exc
    if not isinstance(payload, Mapping):
        raise QrDecodeError("QR decoder result must be a JSON object")
    raw_text = payload.get("text")
    if raw_text is None or raw_text == "":
        return None
    if not isinstance(raw_text, str):
        raise QrDecodeError("QR decoder 'text' must be a string or null")
    return normalize_qr_text(raw_text)


def decode_qr_image(
    image_path: Path | str,
    *,
    decoder_cmd: str = "",
    timeout: float = 20.0,
) -> Optional[str]:
    """Decode one local image file, returning None when it contains no QR code."""
    path = Path(image_path)
    try:
        info = path.lstat()
    except OSError as exc:
        raise QrDecodeError("Source image is missing") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > 25 * 1024 * 1024:
        raise QrDecodeError("Source image is not a regular image file")
    if decoder_cmd.strip():
        return _run_qr_decoder_command(decoder_cmd.strip(), path, timeout=timeout)
    return _decode_qr_with_cv2(path)


@dataclass(frozen=True)
class AdapterResult:
    status: str
    submitted: bool
    group_name: str = ""
    message: str = ""
    retryable: bool = False


def _parse_adapter_result(payload: Any) -> AdapterResult:
    if not isinstance(payload, Mapping):
        raise AdapterUncertainError("Adapter result must be a JSON object")
    status = str(payload.get("status") or "").strip().lower()
    if status not in VALID_ADAPTER_STATUSES:
        raise AdapterUncertainError(f"Adapter returned unknown status: {status!r}")
    raw_submitted = payload.get("submitted")
    if raw_submitted is None:
        submitted = status != "not_group"
    elif isinstance(raw_submitted, bool):
        submitted = raw_submitted
    else:
        raise AdapterUncertainError("Adapter 'submitted' must be a boolean")
    raw_retryable = payload.get("retryable", False)
    if not isinstance(raw_retryable, bool):
        raise AdapterUncertainError("Adapter 'retryable' must be a boolean")
    return AdapterResult(
        status=status,
        submitted=submitted,
        group_name=_clean_text(redact_sensitive(str(payload.get("group_name") or "")), max_len=_MAX_GROUP_NAME_LENGTH),
        message=_clean_text(redact_sensitive(str(payload.get("message") or "")), max_len=_MAX_MESSAGE_LENGTH),
        retryable=raw_retryable,
    )


def run_group_join_adapter(
    adapter_cmd: str,
    request: Mapping[str, Any],
    *,
    timeout: float = 45.0,
) -> AdapterResult:
    """Invoke the external desktop adapter and validate its JSON response."""
    args = adapter_cmd.strip()
    if not args:
        raise AdapterNotConfiguredError("auto_join_group.adapter_cmd is not configured")
    argv = _split_command(args)
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(dict(request), ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AdapterSpawnError("Adapter executable was not found") from exc
    except PermissionError as exc:
        raise AdapterSpawnError("Adapter executable is not permitted to run") from exc
    except OSError as exc:
        raise AdapterSpawnError("Adapter process could not be started") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdapterUncertainError("Adapter timed out; outcome unknown") from exc
    if proc.returncode != 0:
        raise AdapterUncertainError("Adapter exited nonzero; outcome unknown")
    if len(proc.stdout) > _MAX_ADAPTER_STDOUT:
        raise AdapterUncertainError("Adapter produced too much output; outcome unknown")
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AdapterUncertainError("Adapter returned invalid JSON; outcome unknown") from exc
    return _parse_adapter_result(payload)


class MonitorGroupError(GroupJoinError):
    """A configured monitor group could not be resolved unambiguously."""


def resolve_monitor_sessions(
    reader: Any, monitor_groups: Sequence[str]
) -> List[Tuple[str, str]]:
    """Resolve configured source chats to unique group session IDs.

    Users may enter a group's local wxid or its exact display name. Missing or
    ambiguous names fail closed rather than falling back to a different chat.
    """
    chats = reader.list_chats(limit=1000)
    if not isinstance(chats, list):
        chats = []
    resolved: List[Tuple[str, str]] = []
    for configured in monitor_groups:
        target = str(configured).strip()
        if not target:
            continue
        target_cf = target.casefold()
        matches: List[Tuple[str, str]] = []
        seen = set()
        for chat in chats:
            if not isinstance(chat, Mapping):
                continue
            uname = str(chat.get("username") or "").strip()
            if not uname or uname in seen:
                continue
            is_group = bool(chat.get("is_group")) or uname.lower().endswith(
                ("@chatroom", "@im.chatroom")
            )
            if not is_group:
                continue
            display = str(chat.get("display_name") or uname).strip() or uname
            names = {
                uname.casefold(),
                display.casefold(),
                str(chat.get("remark") or "").strip().casefold(),
                str(chat.get("nick_name") or "").strip().casefold(),
            }
            if target_cf in names:
                seen.add(uname)
                matches.append((uname, display))
        if not matches and target.lower().endswith(("@chatroom", "@im.chatroom")):
            resolved.append((target, target))
            continue
        if not matches:
            raise MonitorGroupError(
                f"Monitor group {target!r} was not found among local group chats"
            )
        if len(matches) > 1:
            raise MonitorGroupError(
                f"Monitor group {target!r} is ambiguous; use its local group ID"
            )
        resolved.append(matches[0])
    return resolved


def _empty_state() -> Dict[str, Any]:
    return {"version": 1, "records": {}}


def _load_state(path: Path) -> Dict[str, Any]:
    _reject_path_symlinks(path, check_leaf=True)
    try:
        with open_private_input(path, require_owner=False) as fh:
            payload = json.load(fh)
    except FileNotFoundError:
        return _empty_state()
    except (OSError, ValueError, TypeError) as exc:
        raise GroupJoinStateError(f"Cannot read group-join state: {exc}") from exc
    if not isinstance(payload, Mapping) or payload.get("version") != 1:
        raise GroupJoinStateError("Unsupported group-join state format")
    records = payload.get("records")
    if not isinstance(records, Mapping):
        raise GroupJoinStateError("Invalid group-join state records")
    clean_records: Dict[str, Any] = {}
    for key, value in records.items():
        if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) and isinstance(value, Mapping):
            clean_records[key] = dict(value)
    return {"version": 1, "records": clean_records}


def _save_state(path: Path, state: Mapping[str, Any]) -> None:
    records = dict(state.get("records") or {})
    if len(records) > _MAX_EVENT_RECORDS:
        ordered = sorted(
            records.items(),
            key=lambda item: int(item[1].get("updated_at") or 0),
        )
        records = dict(ordered[-_MAX_EVENT_RECORDS:])
    raw = json.dumps({"version": 1, "records": records}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if len(raw) > _MAX_STATE_BYTES:
        raise GroupJoinStateError("Group-join state file is too large")
    with private_output(path, "wb", replace=True) as fh:
        fh.write(raw)


def _append_event_log(path: Path, event: Mapping[str, Any]) -> None:
    _reject_path_symlinks(path, check_leaf=True)
    _make_private_directory(path.parent, None)
    _reject_path_symlinks(path, check_leaf=True)
    line = (json.dumps(dict(event), ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(
        path,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0),
        0o600,
    )
    try:
        view = memoryview(line)
        written = 0
        while written < len(view):
            chunk = os.write(fd, view[written:])
            if chunk <= 0:
                raise OSError("Short write appending group-join event")
            written += chunk
    finally:
        os.close(fd)
    try:
        if path.stat().st_size > _MAX_EVENT_LOG_BYTES:
            rotated = path.with_name(path.name + ".1")
            _reject_path_symlinks(rotated, check_leaf=True)
            os.replace(path, rotated)
    except OSError:
        pass


def _post_webhook(url: str, event: Mapping[str, Any]) -> bool:
    payload = json.dumps(dict(event), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=5.0) as resp:
            _ = resp.read(1024 * 1024)
            return True
    except Exception as exc:
        logger.warning("Group-join webhook delivery failed: %s", type(exc).__name__)
        return False


class GroupJoinEngine:
    """Stateful QR -> adapter coordinator with cross-process dedup."""

    def __init__(
        self,
        config: AutoJoinConfig,
        *,
        state_path: Optional[Path | str] = None,
        event_log: Optional[Path | str] = None,
        dry_run: bool = False,
        adapter_runner: Optional[Any] = None,
        decoder: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.dry_run = bool(dry_run)
        self.state_path = (
            Path(state_path).expanduser()
            if state_path is not None
            else (config.state_path or Path.home() / ".local/share/chatvault-mcp/group-join-state.json")
        )
        self.event_log = (
            Path(event_log).expanduser()
            if event_log is not None
            else (config.event_log or self.state_path.with_name("group-join-events.jsonl"))
        )
        self._adapter_runner = adapter_runner or run_group_join_adapter
        self._decoder = decoder
        self._lock = threading.RLock()

    def decode_image(self, image_path: Path | str) -> Optional[str]:
        if self._decoder is not None:
            return self._decoder(Path(image_path))
        return decode_qr_image(
            image_path,
            decoder_cmd=self.config.qr_decoder_cmd,
            timeout=self.config.decoder_timeout_seconds,
        )

    def process_message(
        self,
        session: str,
        msg: Mapping[str, Any],
        *,
        image_path: Path | str,
        source_display_name: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Process one image message: ignore non-group QRs, otherwise join once."""
        when = _dt.datetime.now()
        sender = str(msg.get("sender") or msg.get("sender_wxid") or "")
        try:
            qr_text = self.decode_image(image_path)
        except QrDecodeError as exc:
            status = "decoder_unavailable" if isinstance(exc, QrDecoderUnavailable) else "decode_failed"
            event = self._base_event(
                status=status,
                submitted=False,
                source_session=session,
                source_display_name=source_display_name,
                source_server_id=int(msg.get("server_id") or 0),
                sender=sender,
                code_digest="",
            )
            event["message"] = _clean_text(str(exc), max_len=_MAX_MESSAGE_LENGTH)
            self._emit_event(event)
            return event
        if not qr_text:
            return None
        if not is_group_qr(qr_text, self.config.group_qr_patterns):
            return None
        return self.process_qr(
            qr_text,
            source_session=session,
            source_display_name=source_display_name,
            source_server_id=int(msg.get("server_id") or 0),
            sender=sender,
            when=when,
            image_path=image_path,
        )

    def _base_event(
        self,
        *,
        status: str,
        submitted: bool,
        source_session: str,
        source_display_name: str,
        source_server_id: int,
        sender: str,
        code_digest: str,
    ) -> Dict[str, Any]:
        now = int(time.time())
        identity = f"{code_digest}|{status}|{source_session}|{source_server_id}|{now}|{time.time_ns()}".encode()
        event: Dict[str, Any] = {
            "schema": SCHEMA_EVENT,
            "event_id": hashlib.blake2b(identity, digest_size=16).hexdigest(),
            "timestamp": now,
            "status": status,
            "submitted": bool(submitted),
            "deduplicated": False,
            "source_session": _clean_text(source_session, max_len=120),
            "source_display_name": _clean_text(source_display_name, max_len=120),
            "source_server_id": int(source_server_id or 0),
            "sender": _clean_text(sender, max_len=80),
            "qr_digest": code_digest,
        }
        return event

    def process_qr(
        self,
        qr_content: str,
        *,
        source_session: str = "",
        source_display_name: str = "",
        source_server_id: int = 0,
        sender: str = "",
        when: Optional[_dt.datetime] = None,
        image_path: Optional[Path | str] = None,
    ) -> Dict[str, Any]:
        text = normalize_qr_text(qr_content)
        if not text:
            raise GroupJoinError("QR payload is empty")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        when = when or _dt.datetime.now()
        reason = render_apply_reason(
            self.config.apply_reason,
            source_group=source_display_name or source_session,
            source_session=source_session,
            sender=sender,
            when=when,
            qr_digest=digest,
        )
        event: Dict[str, Any]
        with self._lock:
            with cross_process_file_lock(self.state_path):
                state = _load_state(self.state_path)
                records: Dict[str, Any] = state["records"]
                existing = records.get(digest)
                if self.config.deduplicate and existing is not None:
                    prev_status = str(existing.get("status") or "unclear")
                    if prev_status in RETRYABLE_RECORD_STATUSES:
                        existing = None
                    else:
                        if prev_status == "submitting":
                            # A prior process died during adapter invocation. The
                            # click may have happened, so report unclear and never resubmit.
                            records[digest] = {
                                **existing,
                                "status": "unclear",
                                "submitted": True,
                                "message": "Previous submission outcome unknown; not resubmitting.",
                                "updated_at": int(time.time()),
                            }
                            _save_state(self.state_path, state)
                            event = self._base_event(
                                status="unclear",
                                submitted=True,
                                source_session=source_session,
                                source_display_name=source_display_name,
                                source_server_id=source_server_id,
                                sender=sender,
                                code_digest=digest,
                            )
                            event["message"] = "Previous submission outcome unknown; not resubmitting."
                            event["group_name"] = str(existing.get("group_name") or "")
                            event["outcome_unclear"] = True
                            event["deduplicated"] = True
                            self._emit_event(event)
                            return event
                        event = self._base_event(
                            status="duplicate",
                            submitted=bool(existing.get("submitted", False)),
                            source_session=source_session,
                            source_display_name=source_display_name,
                            source_server_id=source_server_id,
                            sender=sender,
                            code_digest=digest,
                        )
                        event["reported_status"] = prev_status
                        event["group_name"] = str(existing.get("group_name") or "")
                        event["message"] = str(existing.get("message") or "")
                        event["deduplicated"] = True
                        self._emit_event(event)
                        return event
                if self.dry_run:
                    event = self._base_event(
                        status="dry_run",
                        submitted=False,
                        source_session=source_session,
                        source_display_name=source_display_name,
                        source_server_id=source_server_id,
                        sender=sender,
                        code_digest=digest,
                    )
                    event["reason_preview"] = reason
                    self._emit_event(event)
                    return event

                # Persist "submitting" before the adapter can touch WeChat. If we
                # crash after this point, a restart reports unclear, never resubmits.
                now_ts = int(time.time())
                records[digest] = {
                    "status": "submitting",
                    "submitted": True,
                    "group_name": "",
                    "message": "",
                    "source_session": _clean_text(source_session, max_len=120),
                    "source_server_id": int(source_server_id or 0),
                    "created_at": int((existing or {}).get("created_at") or now_ts),
                    "updated_at": now_ts,
                }
                _save_state(self.state_path, state)
                request = {
                    "schema": SCHEMA_REQUEST,
                    "action": "join_group",
                    "qr_content": text,
                    "qr_content_kind": "group_invite",
                    "reason": reason,
                    "auto_submit": bool(self.config.auto_submit),
                    "source_session": _clean_text(source_session, max_len=120),
                    "source_display_name": _clean_text(source_display_name, max_len=120),
                    "source_server_id": int(source_server_id or 0),
                    "sender": _clean_text(sender, max_len=80),
                    "dedup_key": digest,
                    "image_path": str(Path(image_path).expanduser()) if image_path else "",
                }
                try:
                    result = self._adapter_runner(
                        self.config.adapter_cmd,
                        request,
                        timeout=self.config.adapter_timeout_seconds,
                    )
                except AdapterSpawnError as exc:
                    records[digest] = {
                        **records[digest],
                        "status": "adapter_unavailable",
                        "submitted": False,
                        "message": _clean_text(str(exc), max_len=_MAX_MESSAGE_LENGTH),
                        "updated_at": int(time.time()),
                    }
                    _save_state(self.state_path, state)
                    event = self._base_event(
                        status="adapter_unavailable",
                        submitted=False,
                        source_session=source_session,
                        source_display_name=source_display_name,
                        source_server_id=source_server_id,
                        sender=sender,
                        code_digest=digest,
                    )
                    event["message"] = _clean_text(str(exc), max_len=_MAX_MESSAGE_LENGTH)
                    self._emit_event(event)
                    return event
                except (AdapterUncertainError, AdapterNotConfiguredError, Exception) as exc:
                    msg_text = (
                        _clean_text(str(exc), max_len=_MAX_MESSAGE_LENGTH)
                        if isinstance(exc, (AdapterUncertainError, AdapterNotConfiguredError))
                        else "Adapter failed unexpectedly; outcome unknown"
                    )
                    records[digest] = {
                        **records[digest],
                        "status": "unclear",
                        "submitted": True,
                        "message": msg_text,
                        "updated_at": int(time.time()),
                    }
                    _save_state(self.state_path, state)
                    event = self._base_event(
                        status="unclear",
                        submitted=True,
                        source_session=source_session,
                        source_display_name=source_display_name,
                        source_server_id=source_server_id,
                        sender=sender,
                        code_digest=digest,
                    )
                    event["message"] = msg_text
                    event["outcome_unclear"] = True
                    self._emit_event(event)
                    return event

                now_ts = int(time.time())
                record_status = (
                    "adapter_unavailable"
                    if result.retryable and not result.submitted
                    else result.status
                )
                records[digest] = {
                    **records[digest],
                    "status": record_status,
                    "submitted": bool(result.submitted),
                    "group_name": result.group_name,
                    "message": result.message,
                    "updated_at": now_ts,
                }
                _save_state(self.state_path, state)
                event = self._base_event(
                    status=result.status,
                    submitted=result.submitted,
                    source_session=source_session,
                    source_display_name=source_display_name,
                    source_server_id=source_server_id,
                    sender=sender,
                    code_digest=digest,
                )
                event["group_name"] = result.group_name
                event["message"] = result.message
                if result.retryable:
                    event["retryable"] = True
                if result.status == "unclear":
                    event["outcome_unclear"] = True
                self._emit_event(event)
                return event

    def _emit_event(self, event: Dict[str, Any]) -> None:
        if not self.dry_run and self.event_log is not None:
            try:
                _append_event_log(self.event_log, event)
            except OSError as exc:
                logger.warning("Could not append group-join event log: %s", type(exc).__name__)
                event["event_log_error"] = True
        if self.config.webhook_url and not self.dry_run:
            delivered = _post_webhook(self.config.webhook_url, event)
            event["webhook_delivered"] = delivered


class GroupJoinWatcher:
    """Incremental image scanner for explicitly allowlisted source chats."""

    def __init__(
        self,
        reader: Any,
        config: AutoJoinConfig,
        *,
        media_manager: Any = None,
        engine: Optional[GroupJoinEngine] = None,
        state_path: Optional[Path | str] = None,
        scan_state_path: Optional[Path | str] = None,
        dry_run: bool = False,
        backfill_seconds: Optional[int] = None,
        privacy_policy: Optional[Any] = None,
    ) -> None:
        self.reader = reader
        self.config = config
        self.privacy_policy = privacy_policy
        self.media_manager = media_manager
        self.has_pending_images = False
        self.dry_run = bool(dry_run)
        base_state = (
            Path(state_path).expanduser()
            if state_path is not None
            else (config.state_path or Path.home() / ".local/share/chatvault-mcp/group-join-state.json")
        )
        self.state_path = base_state
        self.scan_state_path = (
            Path(scan_state_path).expanduser()
            if scan_state_path is not None
            else base_state.with_name(base_state.stem + "-scan.json")
        )
        self.backfill_seconds = (
            int(backfill_seconds) if backfill_seconds is not None else int(config.backfill_seconds)
        )
        self.engine = engine or GroupJoinEngine(
            config,
            state_path=base_state,
            dry_run=dry_run,
        )
        self._lock = threading.RLock()

    def _load_scan_state(self) -> Dict[str, Any]:
        _reject_path_symlinks(self.scan_state_path, check_leaf=True)
        try:
            with open_private_input(self.scan_state_path, require_owner=False) as fh:
                payload = json.load(fh)
        except FileNotFoundError:
            return {"version": 1, "sessions": {}}
        except (OSError, ValueError, TypeError) as exc:
            raise GroupJoinStateError(f"Cannot read group-join scan state: {exc}") from exc
        if not isinstance(payload, Mapping) or payload.get("version") != 1:
            raise GroupJoinStateError("Unsupported group-join scan state format")
        sessions = payload.get("sessions")
        return {"version": 1, "sessions": dict(sessions) if isinstance(sessions, Mapping) else {}}

    def _save_scan_state(self, state: Mapping[str, Any]) -> None:
        if self.dry_run:
            return
        raw = json.dumps(dict(state), ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(raw) > _MAX_STATE_BYTES:
            raise GroupJoinStateError("Group-join scan state file is too large")
        with private_output(self.scan_state_path, "wb", replace=True) as fh:
            fh.write(raw)

    @staticmethod
    def _message_keys(msg: Mapping[str, Any]) -> List[str]:
        keys: List[str] = []
        sid = int(msg.get("server_id") or 0)
        lid = int(msg.get("local_id") or 0)
        ts = int(msg.get("create_time") or 0)
        if sid:
            keys.append(f"s:{sid}")
        if lid:
            keys.append(f"l:{msg.get('shard') or ''}:{lid}:{ts}")
        if not keys:
            keys.append(f"t:{ts}:{sid}:{lid}")
        return keys

    def _resolve_image_path(
        self,
        session: str,
        msg: Mapping[str, Any],
    ) -> Path:
        if self.media_manager is None:
            raise GroupJoinError("Media manager is required to resolve source images")
        derive = getattr(self.media_manager, "derive_image", None)
        if derive is None:
            raise GroupJoinError("Media manager cannot derive images")
        result = derive("default", session, str(int(msg.get("server_id") or 0)))
        if not isinstance(result, Mapping) or not result.get("image_path"):
            raise GroupJoinError("Media manager returned no decoded image path")
        return Path(str(result["image_path"]))

    def _image_unavailable(
        self, session: str, display: str, sid: int, sender: str, message: str,
    ) -> Dict[str, Any]:
        event = self.engine._base_event(
            status="image_unavailable",
            submitted=False,
            source_session=session,
            source_display_name=display,
            source_server_id=sid,
            sender=sender,
            code_digest="",
        )
        event["message"] = _clean_text(redact_sensitive(message), max_len=_MAX_MESSAGE_LENGTH)
        self.engine._emit_event(event)
        return event

    def evaluate_once(self) -> Dict[str, Any]:
        """Scan newly arrived image messages once and process group QR candidates."""
        result: Dict[str, Any] = {
            "schema": SCHEMA_EVENT,
            "scanned_sessions": 0,
            "scanned_images": 0,
            "events": [],
            "ignored": 0,
            "errors": [],
            "dry_run": self.dry_run,
        }
        if not self.config.enabled:
            return result
        now = int(time.time())
        with self._lock:
            scan_state = self._load_scan_state()
            sessions_state = scan_state.setdefault("sessions", {})
            try:
                resolved = resolve_monitor_sessions(self.reader, self.config.monitor_groups)
            except MonitorGroupError as exc:
                self.has_pending_images = any(
                    isinstance(state, Mapping) and state.get("waiting")
                    for state in sessions_state.values()
                )
                result["errors"].append(_clean_text(str(exc), max_len=_MAX_MESSAGE_LENGTH))
                return result
            if self.privacy_policy is not None and not getattr(self.privacy_policy, "is_empty", True):
                resolved = [
                    (session, display)
                    for session, display in resolved
                    if not self.privacy_policy.is_excluded(
                        session, display_name=display, is_group=True
                    )
                ]
            result["scanned_sessions"] = len(resolved)
            pending = False
            for session, display in resolved:
                state = sessions_state.get(session)
                if not isinstance(state, Mapping) or "floor" not in state:
                    seed_floor = max(0, now - max(0, self.backfill_seconds))
                    state = {"floor": seed_floor, "done": []}
                else:
                    state = dict(state)
                sessions_state[session] = state
                floor = int(state.get("floor") or 0)
                done_list = list(state.get("done") or [])
                seen_keys = set(done_list)
                try:
                    page = self.reader.get_messages(
                        session,
                        limit=_MAX_SCAN_IMAGES,
                        since_time=floor,
                        order="asc",
                        type_=3,
                        compact=True,
                    )
                    messages = page.get("messages", []) if isinstance(page, Mapping) else []
                except Exception as exc:
                    result["errors"].append(
                        f"Could not read {display}: {type(exc).__name__}"
                    )
                    messages = []
                unseen = dict(state.get("waiting", {}))
                next_waiting = {}
                earliest_missing = None
                timeout_message = "Timed out waiting for local image data"
                max_ts = floor
                for raw_msg in messages:
                    if not isinstance(raw_msg, Mapping):
                        continue
                    try:
                        ts = int(raw_msg.get("create_time") or 0)
                    except (TypeError, ValueError):
                        continue
                    max_ts = max(max_ts, ts)
                    keys = self._message_keys(raw_msg)
                    deadline = now + _IMAGE_WAIT_SECONDS
                    for key in keys:
                        deadline = min(deadline, unseen.pop(key, deadline))
                    if any(k in seen_keys for k in keys):
                        continue
                    # A second shard may repeat this server ID. Skip it for this
                    # scan without marking a still-downloading image as done.
                    seen_keys.update(keys)
                    sid = int(raw_msg.get("server_id") or 0)
                    if sid <= 0 and int(raw_msg.get("local_id") or 0) <= 0:
                        done_list.extend(keys)
                        continue
                    result["scanned_images"] += 1
                    event: Optional[Dict[str, Any]] = None
                    try:
                        if now >= deadline:
                            raise GroupJoinError(timeout_message)
                        try:
                            image_path = self._resolve_image_path(session, raw_msg)
                        except FileNotFoundError:
                            # Only retry local lookup. Once processing begins an
                            # exception may represent an uncertain external outcome.
                            if self.dry_run:
                                raise
                            next_waiting[keys[0]] = deadline
                            earliest_missing = ts if earliest_missing is None else min(earliest_missing, ts)
                            continue
                        event = self.engine.process_message(
                            session,
                            raw_msg,
                            image_path=image_path,
                            source_display_name=display,
                        )
                        if event is None:
                            result["ignored"] += 1
                        else:
                            result["events"].append(event)
                    except Exception as exc:
                        result["events"].append(self._image_unavailable(
                            session, display, sid, str(raw_msg.get("sender") or ""), str(exc),
                        ))
                    done_list.extend(keys)
                # A partial or failed read can omit a waiting message. Preserve
                # the inclusive scan boundary and deadline, even across restarts.
                for key, deadline in unseen.items():
                    if now < deadline:
                        next_waiting[key] = deadline
                        earliest_missing = floor
                    else:
                        done_list.append(key)
                        sid = int(key[2:]) if key.startswith("s:") else 0
                        result["events"].append(
                            self._image_unavailable(session, display, sid, "", timeout_message)
                        )
                if len(done_list) > _MAX_SESSION_DONE_KEYS:
                    done_list = done_list[-_MAX_SESSION_DONE_KEYS:]
                state["floor"] = max(floor, earliest_missing if next_waiting else max_ts)
                state["waiting"] = next_waiting
                pending |= bool(next_waiting)
                state["done"] = done_list
                sessions_state[session] = state
            self._save_scan_state(scan_state)
            self.has_pending_images = pending
        return result


def read_group_join_state(
    path: Path | str,
) -> Dict[str, Any]:
    """Read a recent-only summary of persisted group-join outcomes."""
    state = _load_state(Path(path).expanduser())
    records = state["records"]
    items = []
    for digest, record in records.items():
        items.append(
            {
                "qr_digest": digest,
                "status": record.get("status", "unclear"),
                "submitted": bool(record.get("submitted", False)),
                "group_name": str(record.get("group_name") or ""),
                "message": str(record.get("message") or ""),
                "source_session": str(record.get("source_session") or ""),
                "source_server_id": int(record.get("source_server_id") or 0),
                "updated_at": int(record.get("updated_at") or 0),
            }
        )
    items.sort(key=lambda item: item["updated_at"], reverse=True)
    return {
        "schema": SCHEMA_EVENT,
        "records": items,
        "count": len(items),
        "freshness": int(time.time()),
    }

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Accept a short-lived, owner-supplied observation. No screen or database access."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import time

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.companion.session_counts import SessionCounts
from wechat_mcp.maintenance.common import MaintenanceError, document, require

TOOL = "wechat_visible_sessions"
_TTL = 30
_LIMIT = 1024
_FIELDS = {"version", "session_binding", "observed_at", "visible_rows", "red_badges"}


def _receive(fd: int) -> dict:
    # Only accept a prefilled, closed pipe from the owner launching this process.
    require(os.name == "posix" and fd > 2, "invalid_sample_pipe")
    info = os.fstat(fd)
    require(stat.S_ISFIFO(info.st_mode) and info.st_uid == os.geteuid(), "invalid_sample_pipe")
    with os.fdopen(fd, "rb", buffering=0) as stream:
        os.set_blocking(fd, False)
        raw = stream.read(_LIMIT + 1)
        require(raw and stream.read(1) == b"", "incomplete_sample")
    return document(raw, _LIMIT)


class VisibleSessions:
    def __init__(self, config: Path, fd: int):
        sample = _receive(fd)
        require(sample.keys() == _FIELDS, "invalid_sample")
        require(all(type(sample[k]) is int for k in _FIELDS - {"session_binding"}), "invalid_sample")
        require(sample["version"] == 1 and 0 <= sample["red_badges"] <= sample["visible_rows"] <= 512, "invalid_sample")
        self.reader = SessionCounts(config)
        binding = sample["session_binding"]
        require(isinstance(binding, list) and all(type(n) is int for n in binding), "invalid_sample")
        self.binding = tuple(binding)
        self.reader.check_observation_binding(self.binding)
        self.rows = sample["visible_rows"]
        self.badges = sample["red_badges"]
        self.observed = sample["observed_at"]
        self.started = time.monotonic()
        self.age = time.time() - self.observed
        require(0 <= self.age < _TTL, "expired_sample")

    def read(self) -> dict:
        base = {
            "schema": "wechat.visible-sessions.v1",
            "scope": "visible_rows_only",
            "source": "owner_observation",
            "account_totals_verified": False,
            "native_verified": False,
            "external_dispatch": False,
        }
        try:
            self.reader.check_observation_binding(self.binding)
        except (MaintenanceError, ConnectionProblem, OSError, RuntimeError, ValueError):
            return {**base, "state": "unavailable", "code": "binding_changed"}
        if not (0 <= time.time() - self.observed < _TTL and 0 <= time.monotonic() - self.started < _TTL - self.age):
            return {**base, "state": "unavailable", "code": "expired_sample"}
        return {
            **base,
            "state": "observed",
            "observed_at": self.observed,
            "expires_at": self.observed + _TTL,
            "visible_rows": self.rows,
            "red_badges": self.badges,
        }

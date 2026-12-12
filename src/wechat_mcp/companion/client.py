# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Versioned private pipe to a single, explicitly selected macOS Companion."""

from __future__ import annotations

import json
import os
import secrets
import selectors
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from wechat_mcp.bridge_client import response_object
from wechat_mcp.companion.profile import (
    Account,
    ConnectionProblem,
    ConversationID,
    Grant,
    Identifier,
    Positive,
    Profile,
    StrictRecord,
    private_bytes,
    write_json,
)
from wechat_mcp.private_files import cross_process_file_lock

PROTOCOL = 1
MAX_FRAME = 512 * 1024
MAX_REGISTRY = 256 * 1024


class Change(StrictRecord):
    seq: Positive
    kind: Literal["snapshot_changed", "messages_changed", "media_changed"]


class Conversation(StrictRecord):
    id: ConversationID
    head: int = Field(ge=0, le=2**53 - 1)
    events: list[Change] = Field(max_length=256)

    @model_validator(mode="after")
    def ordered_tail(self) -> Conversation:
        if [e.seq for e in self.events] != list(range(self.head - len(self.events) + 1, self.head + 1)):
            raise ValueError("Expected a contiguous retained event tail")
        return self


class Instance(StrictRecord):
    account: Account
    id: Identifier
    build: Identifier
    generation: Positive
    observed_at: Positive
    connected: bool
    logged_in: bool
    enabled: bool
    grants: list[Grant] = Field(max_length=4)
    conversations: list[Conversation] = Field(max_length=128)

    @model_validator(mode="after")
    def unique(self) -> Instance:
        if len({room.id for room in self.conversations}) != len(self.conversations):
            raise ValueError("Duplicate conversation")
        if len(set(self.grants)) != len(self.grants):
            raise ValueError("Duplicate grant")
        return self


class Inventory(StrictRecord):
    instances: list[Instance] = Field(max_length=32)

    @model_validator(mode="after")
    def unique(self) -> Inventory:
        if len({instance.id for instance in self.instances}) != len(self.instances):
            raise ValueError("Duplicate instance")
        return self


class Registration(Inventory):
    version: int = Field(ge=1, le=1)

    @classmethod
    def decode(cls, data: bytes) -> Registration:
        if len(data) > MAX_REGISTRY:
            raise ConnectionProblem("input_too_large")
        try:
            return cls.model_validate(json.loads(data.decode(), object_pairs_hook=response_object))
        except (ValueError, RecursionError):
            raise ConnectionProblem("invalid_registration") from None


def publish_registration(profile: Profile, data: bytes) -> int:
    """Accept a full typed observation from a local publisher, never a client command."""
    registry = Registration.decode(data)
    if any(item.account != profile.account for item in registry.instances):
        raise ConnectionProblem("account_mismatch")
    path = profile.root / "instances.json"
    with cross_process_file_lock(path):
        profile.policy()
        previous = Registration.decode(private_bytes(path, MAX_REGISTRY))
        by_id = {item.id: item for item in previous.instances}
        for item in registry.instances:
            old = by_id.get(item.id)
            if not old:
                continue
            if item.generation < old.generation or item.observed_at < old.observed_at:
                raise ConnectionProblem("stale_registration")
            if item.generation == old.generation:
                if not old.logged_in and item.logged_in:
                    raise ConnectionProblem("stale_login")
                old_rooms = {room.id: room for room in old.conversations}
                for room in item.conversations:
                    prior = old_rooms.get(room.id)
                    if not prior:
                        continue
                    saved = {change.seq: change.kind for change in prior.events}
                    if room.head < prior.head or any(
                        saved.get(change.seq, change.kind) != change.kind for change in room.events
                    ):
                        raise ConnectionProblem("stale_events")
        write_json(path, registry.model_dump(), replace=True)
    return len(registry.instances)


def executable_path(path: Path) -> Path:
    """The owner selects the executable locally. A profile or remote request cannot select it."""
    try:
        if sys.platform != "darwin":
            raise ConnectionProblem("unsupported_platform")
        source = path.expanduser()
        if not source.is_absolute() or source.is_symlink():
            raise ConnectionProblem("untrusted_executable")
        binary = source.resolve(strict=True)
        info = binary.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not os.access(binary, os.X_OK)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o6022
        ):
            raise ConnectionProblem("untrusted_executable")
        for parent in binary.parents:
            st = parent.stat()
            if st.st_uid not in (os.geteuid(), 0) or st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
                raise ConnectionProblem("untrusted_executable")
        return binary
    except (OSError, RuntimeError):
        raise ConnectionProblem("executable_unavailable") from None


class CompanionClient:
    """At most one outstanding request. Close on errors and renegotiate on the next read."""

    def __init__(self, profile: Profile, executable: Path, *, timeout: float = 2.0):
        self.profile = profile
        self.executable = executable
        self.timeout = timeout
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._closed = False
        self._boot = ""
        self._retry_at = 0.0
        self._failure = "disconnected"
        self._cache: tuple[tuple[int, ...], float, Inventory] | None = None

    def _stop(self) -> None:
        self._cache = None
        proc, self._process, self._boot = self._process, None, ""
        if proc is None:
            return
        if proc.stdin:
            proc.stdin.close()
        if proc.stdout:
            proc.stdout.close()
        try:
            proc.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.0)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop()

    def _start(self) -> None:
        binary = executable_path(self.executable)
        fd = os.open(self.profile.root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            self._process = subprocess.Popen(
                [str(binary), "--directory-fd", str(fd)],
                pass_fds=(fd,),
                bufsize=0,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
                cwd="/",
            )
        finally:
            os.close(fd)
        proc = self._process
        assert proc.stdin and proc.stdout
        os.set_blocking(proc.stdin.fileno(), False)
        os.set_blocking(proc.stdout.fileno(), False)
        hello = self._exchange("hello", versions=[PROTOCOL], account=self.profile.account)
        if (
            hello.get("platform") != "macos"
            or hello.get("max_frame") != MAX_FRAME
            or hello.get("capabilities") != ["discover", "events"]
        ):
            raise ConnectionProblem("unsupported_protocol")
        self._boot = hello["boot"]

    def _exchange(self, op: str, **fields: Any) -> dict[str, Any]:
        proc = self._process
        assert proc and proc.stdin and proc.stdout
        request_id = secrets.token_hex(16)
        frame = json.dumps({"id": request_id, "op": op, **fields}, separators=(",", ":")).encode() + b"\n"
        if len(frame) > 4096 or os.write(proc.stdin.fileno(), frame) != len(frame):
            raise ConnectionProblem("disconnected")
        deadline = time.monotonic() + self.timeout
        raw = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while not raw.endswith(b"\n"):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ConnectionProblem("timeout")
                block = os.read(proc.stdout.fileno(), 16384)
                if not block:
                    raise ConnectionProblem("disconnected")
                raw.extend(block)
                if len(raw) > MAX_FRAME + 1 or b"\n" in raw[:-1]:
                    raise ConnectionProblem("invalid_frame")
        response = json.loads(raw.decode(), object_pairs_hook=response_object)
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise ConnectionProblem("invalid_frame")
        if type(response.get("version")) is not int or response["version"] != PROTOCOL:
            raise ConnectionProblem("unsupported_protocol")
        boot = response.get("boot")
        if not isinstance(boot, str) or not 16 <= len(boot) <= 64 or (self._boot and self._boot != boot):
            raise ConnectionProblem("connection_changed")
        if "error" in response:
            reason = {
                "unsupported": "unsupported_protocol",
                "unavailable": "disconnected",
                "permission": "private_file_required",
                "tooLarge": "input_too_large",
            }.get(response["error"])
            raise ConnectionProblem(reason or "invalid_registration")
        return response

    def discover(self) -> tuple[str, list[Instance]]:
        with self._lock:
            if self._closed:
                raise ConnectionProblem("disconnected")
            if time.monotonic() < self._retry_at:
                raise ConnectionProblem(self._failure)
            try:
                if self._process is None:
                    self._start()
                # Coalesce readers of a single published inventory. Policy and freshness
                # still run on every observation and any replacement invalidates the cache.
                info = (self.profile.root / "instances.json").lstat()
                stamp = (
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mode,
                    info.st_nlink,
                    info.st_uid,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
                if self._cache and self._process and self._process.poll() is None:
                    cached_stamp, expires, inventory = self._cache
                    if cached_stamp == stamp and time.monotonic() < expires:
                        return self._boot, inventory.instances
                response = self._exchange("discover", boot=self._boot)
                inventory = Inventory.model_validate({"instances": response.get("instances")})
                if any(item.account != self.profile.account for item in inventory.instances):
                    raise ConnectionProblem("account_mismatch")
                self._cache = stamp, time.monotonic() + 1.0, inventory
                return self._boot, inventory.instances
            except (
                OSError,
                ValueError,
                TypeError,
                RecursionError,
                subprocess.SubprocessError,
                ConnectionProblem,
            ) as exc:
                self._stop()
                self._retry_at = time.monotonic() + 0.5
                if isinstance(exc, ConnectionProblem):
                    self._failure = exc.code
                elif isinstance(exc, (ValidationError, ValueError, TypeError, RecursionError)):
                    self._failure = "invalid_frame"
                else:
                    self._failure = "disconnected"
                raise ConnectionProblem(self._failure) from None

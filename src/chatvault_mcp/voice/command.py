# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One JSON exchange per operation with a trusted, explicitly selected call helper."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from tempfile import TemporaryFile
from typing import Literal, TypeVar

from pydantic import Field

from chatvault_mcp.bridge_client import response_object
from chatvault_mcp.companion.profile import StrictRecord
from chatvault_mcp.messaging.model import digest

COMMAND_TIMEOUT = 30
UNTIMED_WAIT = 3600
_Response = TypeVar("_Response", bound=StrictRecord)


class _Contact(StrictRecord):
    target_id: str = Field(min_length=1, max_length=256)
    display_name: str = Field(min_length=1, max_length=256)


class _Matches(StrictRecord):
    matches: list[_Contact]


class _Handle(StrictRecord):
    target_id: str
    attempt_key: str
    native_verified: bool = False


class _Wait(_Handle):
    ended: bool
    elapsed: int = Field(ge=0, le=2**53 - 1)


class _Hangup(_Handle):
    ok: bool


class CommandAdapter:
    synthetic: Literal[False] = False

    def __init__(self, command: str):
        argv = shlex.split(command)
        if not argv or not argv[0] or "\x00" in command:
            raise ValueError("Invalid adapter command")
        executable = argv[0] if os.path.dirname(argv[0]) else shutil.which(argv[0])
        if not executable:
            raise ValueError("Invalid adapter command")
        self.cwd = Path.cwd()
        self.argv = (str(self.cwd / executable), *argv[1:])
        self.fingerprint = digest("call-command.v1", argv, self.argv[0], str(self.cwd))

    def request(self, op: str, response: type[_Response], *, wait: int = 0, **args) -> _Response:
        payload = json.dumps({"op": op, **args}).encode() + b"\n"
        try:
            # Bound the data read into memory even if a helper dumps diagnostic output.
            with TemporaryFile() as output:
                subprocess.run(
                    self.argv, cwd=self.cwd, input=payload, stdout=output, stderr=subprocess.DEVNULL,
                    timeout=COMMAND_TIMEOUT + wait, check=True,
                )
                output.seek(0)
                raw = output.read(65537)
            if len(raw) > 65536:
                raise ValueError("Oversized response")
            result = response.model_validate(json.loads(raw.decode(), object_pairs_hook=response_object))
            if isinstance(result, _Handle) and (
                result.target_id != args["target_id"] or result.attempt_key != args["attempt_key"]
            ):
                raise ValueError("Unexpected call identity")
            return result
        except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
            raise ValueError("Call helper unavailable or invalid response") from None

    def matches(self, target: str) -> list[tuple[str, str]]:
        result = self.request("matches", _Matches, target=target)
        return [(item.target_id, item.display_name) for item in result.matches]

    def dial(self, target_id: str, attempt_key: str) -> CommandCall:
        handle = self.request("dial", _Handle, target_id=target_id, attempt_key=attempt_key)
        return CommandCall(self, handle)


class CommandCall:
    def __init__(self, adapter: CommandAdapter, handle: _Handle):
        self.adapter = adapter
        self.target_id = handle.target_id
        self.attempt_key = handle.attempt_key
        self.native_verified = handle.native_verified
        self.elapsed = 0

    def wait_for_end(self, timeout: int | None) -> bool:
        result = self.adapter.request(
            "wait", _Wait, target_id=self.target_id, attempt_key=self.attempt_key,
            timeout=timeout, wait=UNTIMED_WAIT if timeout is None else timeout,
        )
        if result.elapsed < self.elapsed:
            raise ValueError("Invalid connected duration")
        self.elapsed = result.elapsed
        self.native_verified &= result.native_verified
        return result.ended

    def hang_up(self) -> None:
        result = self.adapter.request("hangup", _Hangup, target_id=self.target_id, attempt_key=self.attempt_key)
        if not result.ok:
            raise ValueError("Unconfirmed hangup")
        self.native_verified &= result.native_verified

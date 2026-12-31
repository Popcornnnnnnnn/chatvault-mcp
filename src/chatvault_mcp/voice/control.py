# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Approval and durable claims for synthetic or explicitly configured outbound calls."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import secrets
import time
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from chatvault_mcp.messaging.model import digest
from chatvault_mcp.private_files import cross_process_file_lock, open_private_input, private_output
from chatvault_mcp.voice.command import CommandAdapter, CommandCall

PREVIEW_TTL = 300
Seconds = Annotated[int, Field(strict=True, ge=1, le=3600)]
State = Literal["queued", "dialing", "connected", "hangup", "ended", "unknown"]


class CallError(ValueError):
    """A public, non-sensitive refusal reason."""


class ConnectedCall(Protocol):
    """A handle to this exact attempt, never the currently active desktop call."""

    attempt_key: str
    target_id: str
    elapsed: int

    def wait_for_end(self, timeout: int | None) -> bool: ...
    def hang_up(self) -> None: ...


class CallAdapter(Protocol):
    @property
    def synthetic(self) -> bool: ...

    def matches(self, target: str) -> list[tuple[str, str]]: ...
    def dial(self, target_id: str, attempt_key: str) -> ConnectedCall: ...


class SyntheticCall:
    """Advance virtual connected time immediately. The peer leaves at 60 seconds."""

    def __init__(self, target_id: str, attempt_key: str):
        self.target_id = target_id
        self.attempt_key = attempt_key
        self.elapsed = 0
        self.ended = False

    def wait_for_end(self, timeout: int | None) -> bool:
        if not self.ended:
            self.elapsed = 60 if timeout is None else min(60, self.elapsed + timeout)
            self.ended = self.elapsed == 60
        return self.ended

    def hang_up(self) -> None:
        self.ended = True


class SyntheticAdapter:
    synthetic: Literal[True] = True
    directory = (("demo-alice", "Alice"), ("demo-sam-1", "Sam"), ("demo-sam-2", "Sam"))

    def matches(self, target: str) -> list[tuple[str, str]]:
        return [entry for entry in self.directory if target in entry]

    def dial(self, target_id: str, attempt_key: str) -> SyntheticCall:
        return SyntheticCall(target_id, attempt_key)


class _Plan(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    attempt_key: str
    target: str
    target_id: str
    display_name: str
    hangup_after: Seconds | None


class _External(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    command_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: int
    native_verified: bool = False

    def check_expiry(self) -> None:
        if not 0 < self.expires_at - time.time() <= PREVIEW_TTL:
            raise CallError("Call preview expired or clock changed")


class _Receipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    plan: _Plan
    external: _External | None = None
    nonce: str = Field(pattern=r"^[a-f0-9]{32}$")
    events: list[State] = Field(min_length=1)
    connected_seconds: int = 0
    result: Literal["peer_ended", "timeout", "unknown"] | None = None

    @property
    def preview_id(self) -> str:
        if self.external:
            return digest("wechat.call.v1", self.nonce, self.plan.model_dump(),
                          self.external.command_hash, self.external.expires_at)
        return digest("wechat.sandbox.call.v1", self.nonce, self.plan.model_dump())

    def view(self) -> dict:
        return {
            "schema": "wechat.call.v1" if self.external else "wechat.sandbox.call.v1",
            "simulation": self.external is None,
            "native_verified": self.external.native_verified if self.external else False,
            "external_dispatch": self.external is not None,
            **({"expires_at": self.external.expires_at} if self.external else {}),
            "state": self.events[-1],
            "preview_id": self.preview_id,
            "hangup_authorized": self.plan.hangup_after is not None and "dialing" in self.events,
            **self.plan.model_dump(),
            **self.model_dump(exclude={"nonce", "plan", "external"}),
        }


def _save(path: Path, receipt: _Receipt) -> None:
    with private_output(path, mode="w", replace=receipt.events != ["queued"]) as output:
        output.write(receipt.model_dump_json(exclude={"external"} if receipt.external is None else set()))


class CallControl:
    """An explicit sandbox scopes the idempotency key across CLI and MCP processes."""

    def __init__(self, *, sandbox: Path, adapter: CallAdapter | None = None):
        self.directory = sandbox / "call-attempts"
        self.adapter = adapter if adapter is not None else SyntheticAdapter()
        if isinstance(self.adapter, CommandAdapter):
            self.command_hash = self.adapter.fingerprint
        elif self.adapter.synthetic is True:
            self.command_hash = None
        else:
            raise CallError("Synthetic adapter required")

    def _load(self, path: Path, key: str) -> _Receipt:
        with open_private_input(path, require_owner=True, mode="rb") as source:
            data = source.read(8193)
        if len(data) > 8192:
            raise CallError("Oversized receipt")
        receipt = _Receipt.model_validate_json(data)
        if receipt.plan.attempt_key != key:
            raise CallError("Attempt key mismatch")
        if (receipt.external.command_hash if receipt.external else None) != self.command_hash:
            raise CallError("Call adapter does not match preview")
        return receipt

    def _path(self, key: str) -> Path:
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
            raise CallError("Invalid attempt key")
        return self.directory / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def _verify(self, target: str) -> tuple[str, str]:
        def lookup(value: str) -> list[tuple[str, str]]:
            try:
                return self.adapter.matches(value)
            except ValueError:
                raise CallError("Call target lookup failed") from None

        matches = lookup(target)
        if not matches:
            raise CallError("Unknown target")
        if len(matches) != 1:
            raise CallError("Ambiguous target")
        target_id, name = matches[0]
        if not target_id or target not in (target_id, name) or lookup(target_id) != matches:
            raise CallError("Unverified target identity")
        return target_id, name

    def preview(self, attempt_key: str, target: str, hangup_after: int | None = None) -> dict:
        path = self._path(attempt_key)
        target_id, name = self._verify(target)
        plan = _Plan(
            attempt_key=attempt_key, target=target, target_id=target_id, display_name=name, hangup_after=hangup_after
        )
        with cross_process_file_lock(path):
            try:
                existing = self._load(path, attempt_key)
            except FileNotFoundError:
                receipt = _Receipt(plan=plan, nonce=secrets.token_hex(16), events=["queued"])
                if self.command_hash:
                    receipt.external = _External(
                        command_hash=self.command_hash, expires_at=int(time.time()) + PREVIEW_TTL
                    )
                _save(path, receipt)
                return receipt.view()
            if existing.plan != plan:
                raise CallError("Attempt key already bound to another preview")
            return existing.view()

    def status(self, attempt_key: str) -> dict:
        try:
            return self._load(self._path(attempt_key), attempt_key).view()
        except FileNotFoundError:
            raise CallError("Unknown attempt key") from None

    def approve(self, attempt_key: str, preview_id: str, *, authorize_hangup_after: int | None = None) -> dict:
        path = self._path(attempt_key)
        with cross_process_file_lock(path):
            try:
                receipt = self._load(path, attempt_key)
            except FileNotFoundError:
                raise CallError("Preview required") from None
            plan = receipt.plan
            if receipt.preview_id != preview_id:
                raise CallError("Preview ID mismatch")
            if authorize_hangup_after != plan.hangup_after or (
                authorize_hangup_after is not None and type(authorize_hangup_after) is not int
            ):
                raise CallError("Auto-hangup authorization must match the preview")
            if receipt.events != ["queued"]:
                return receipt.view()
            if receipt.external:
                receipt.external.check_expiry()
            if self._verify(plan.target) != (plan.target_id, plan.display_name):
                raise CallError("Target changed since preview")
            if receipt.external:
                receipt.external.check_expiry()
            # Commit the claim before crossing the adapter boundary. Even a crash
            # between this write and dial consumes the key. Never reclaim it.
            receipt.events.append("dialing")
            _save(path, receipt)

        try:
            identity = (plan.target_id, attempt_key)
            call = self.adapter.dial(*identity)
            if (call.target_id, call.attempt_key) != identity:
                raise CallError("Unexpected call identity")
            receipt.events.append("connected")
            _save(path, receipt)
            peer_ended = call.wait_for_end(authorize_hangup_after)
            if type(peer_ended) is not bool or (call.target_id, call.attempt_key) != identity:
                raise CallError("Unverified call state")
            receipt.connected_seconds = call.elapsed
            if not peer_ended:
                if authorize_hangup_after is None or call.elapsed < authorize_hangup_after:
                    raise CallError("Cannot verify hangup")
                receipt.events.append("hangup")
                _save(path, receipt)
                call.hang_up()
                if call.wait_for_end(0) is not True or (call.target_id, call.attempt_key) != identity:
                    raise CallError("Hangup not observed")
        except Exception:
            # Never copy adapter error details or replay an uncertain action.
            receipt.events.append("unknown")
            receipt.result = "unknown"
        else:
            if receipt.external and isinstance(call, CommandCall):
                receipt.external.native_verified = call.native_verified
                receipt.connected_seconds = call.elapsed
            receipt.events.append("ended")
            receipt.result = "peer_ended" if peer_ended else "timeout"
        _save(path, receipt)
        return receipt.view()

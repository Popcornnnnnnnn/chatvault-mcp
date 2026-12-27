# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Private account profiles. Changes are explicit, atomic and checked again at use."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from chatvault_mcp.bridge_client import response_object
from chatvault_mcp.private_files import _reject_path_symlinks, cross_process_file_lock, private_output
from chatvault_mcp.reply.receipts import account_scope


class ConnectionProblem(Exception):
    """Public diagnostics are codes only. Do not reflect file contents, paths or exception messages."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def checked_directory(path: Path) -> Path:
    try:
        root = _reject_path_symlinks(path.expanduser())
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ConnectionProblem("private_directory_required")
        return root.resolve(strict=True)
    except (OSError, AttributeError):
        raise ConnectionProblem("profile_unavailable") from None


def private_bytes(path: Path, limit: int = 65536) -> bytes:
    """Read bounded, regular, owner-only input. Do not change an unsafe input's permissions."""
    try:
        for attempt in range(4):
            _reject_path_symlinks(path)
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ConnectionProblem("private_file_required")
                if info.st_nlink == 0:
                    # A concurrent atomic os.replace() unlinked the old inode between
                    # os.open() and os.fstat(). Retry opening the newly replaced path;
                    # hardlinks (st_nlink >= 2) never retry and always fail closed.
                    if attempt < 3:
                        time.sleep(0.005 * (attempt + 1))
                        continue
                    raise ConnectionProblem("private_file_required")
                if info.st_nlink != 1:
                    raise ConnectionProblem("private_file_required")
                if info.st_size > limit:
                    raise ConnectionProblem("input_too_large")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(limit + 1)
                if len(raw) > limit:
                    raise ConnectionProblem("input_too_large")
                return raw
            finally:
                os.close(fd)
        raise ConnectionProblem("private_file_required")
    except (OSError, AttributeError):
        raise ConnectionProblem("input_unavailable") from None


def read_json(path: Path) -> dict[str, Any]:
    try:
        obj = json.loads(private_bytes(path).decode(), object_pairs_hook=response_object)
        if isinstance(obj, dict):
            return obj
    except (ValueError, RecursionError):
        pass
    raise ConnectionProblem("invalid_profile")


def write_json(path: Path, obj: dict[str, Any], *, replace: bool = False) -> None:
    with private_output(path, "w", replace=replace) as stream:
        json.dump(obj, stream, separators=(",", ":"), ensure_ascii=False)


Account = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9._-]{0,95}$")]
ConversationID = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9._@:-]{0,191}$")]
Grant = Literal["read", "media", "events", "write"]
Positive = Annotated[int, Field(ge=1, le=2**53 - 1)]


class StrictRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class PolicyChange(StrictRecord):
    revision: Positive
    changed_at: Positive
    enabled: bool
    grants: list[Grant] = Field(max_length=4)
    conversation_count: int = Field(ge=0, le=128)


class Policy(StrictRecord):
    version: int = Field(ge=1, le=1)
    account: Account
    source: Literal["synthetic", "registered"]
    build: Identifier
    revision: Positive
    enabled: bool
    grants: list[Grant] = Field(max_length=4)
    conversations: list[ConversationID] = Field(max_length=128)
    instance: Identifier | None = None
    max_age: int = Field(ge=1, le=3600)
    changes: list[PolicyChange] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique(self) -> Policy:
        if len(set(self.conversations)) != len(self.conversations) or len(set(self.grants)) != len(self.grants):
            raise ValueError("Duplicate grant")
        return self

    def check(self, grant: Grant, conversation: str | None = None) -> None:
        if not self.enabled:
            raise ConnectionProblem("disabled")
        if grant not in self.grants or (conversation is not None and conversation not in self.conversations):
            raise ConnectionProblem("permission_denied")


class Profile:
    """Pin one actor and directory for the process lifetime. A policy revision can revoke access."""

    def __init__(self, root: Path):
        self.root = checked_directory(root)
        self._identity = self._directory_id()
        self._lock = threading.RLock()
        self._policy = self._load()
        self.account = self._policy.account

    def _directory_id(self) -> tuple[int, int]:
        try:
            st = checked_directory(self.root).stat()
            return st.st_dev, st.st_ino
        except OSError:
            raise ConnectionProblem("profile_unavailable") from None

    def _load(self) -> Policy:
        if self._identity != self._directory_id():
            raise ConnectionProblem("profile_changed")
        try:
            return Policy.model_validate(read_json(self.root / "policy.json"))
        except ValidationError:
            raise ConnectionProblem("invalid_profile") from None

    def policy(self) -> Policy:
        with self._lock:
            value = self._load()
            prev = self._policy
            if (value.account, value.source, value.build) != (prev.account, prev.source, prev.build):
                raise ConnectionProblem("profile_changed")
            if value.revision <= prev.revision and value != prev:
                raise ConnectionProblem("stale_policy")
            self._policy = value
            return value

    def update(self, **changes: Any) -> Policy:
        """Local owner operation only. MCP cannot change permissions."""
        with self._lock, cross_process_file_lock(self.root / "policy.json"):
            current = self.policy()
            if not changes.keys() <= {"enabled", "grants", "conversations", "instance"}:
                raise ConnectionProblem("invalid_profile")
            try:
                new = Policy.model_validate({**current.model_dump(), **changes, "revision": current.revision + 1})
            except ValidationError:
                raise ConnectionProblem("invalid_profile") from None
            if (
                current.enabled == new.enabled
                and current.instance == new.instance
                and set(current.grants) == set(new.grants)
                and set(current.conversations) == set(new.conversations)
            ):
                return current
            change = PolicyChange(
                revision=new.revision,
                changed_at=int(time.time()),
                enabled=new.enabled,
                grants=new.grants,
                conversation_count=len(new.conversations),
            )
            new = new.model_copy(update={"changes": [*current.changes[-31:], change]})
            write_json(self.root / "policy.json", new.model_dump(), replace=True)
            return self.policy()

    def snapshot(self) -> Path:
        root = checked_directory(self.root / "snapshot")
        db = checked_directory(root / "decrypted")
        if read_json(db / "binding.json") != {"account": self.account}:
            raise ConnectionProblem("snapshot_mismatch")
        # Reject a redirected shard or store, including a renamed directory link.
        try:
            for name in ("message", "contact", "session", "hardlink", "favorite", "sns"):
                folder = db / name
                if folder.is_symlink() or (folder.is_dir() and any(child.is_symlink() for child in folder.iterdir())):
                    raise ConnectionProblem("snapshot_mismatch")
        except OSError:
            raise ConnectionProblem("snapshot_unavailable") from None
        return root

    @property
    def scope_id(self) -> str:
        return hashlib.sha256(json.dumps([self.account, str(self.root), self._identity]).encode()).hexdigest()[:32]

    def queue_stamp(self, account: str, target: str) -> str:
        """Bind queued work to the profile revision that originally admitted it."""
        if not account or account_scope(account) != self.account:
            raise ConnectionProblem("account_mismatch")
        policy = self.policy()
        policy.check("read", target)
        policy.check("write", target)
        value = json.dumps([policy.model_dump(), target], sort_keys=True)
        return self.scope_id + "." + hashlib.sha256(value.encode()).hexdigest()

    def check_approval(self, account: str, target: str, stamp: str | None) -> None:
        try:
            if self.queue_stamp(account, target) == stamp:
                return
        except ConnectionProblem:
            pass
        raise ValueError("Connection profile no longer permits this approval")

    @staticmethod
    def tag(account: str) -> str:
        return hashlib.sha256(("connection:" + account).encode()).hexdigest()[:16]


def _create_profile_directory(root: Path) -> Path:
    if os.name != "posix":
        raise ConnectionProblem("unsupported_platform")
    root = _reject_path_symlinks(root.expanduser())
    root.mkdir(mode=0o700, exist_ok=False)
    return root


def initialize_demo(root: Path, name: str) -> Profile:
    """Build an entirely new synthetic snapshot, private token and demo registration."""
    from chatvault_mcp.demo import create_demo_workspace

    if not name.isascii() or not name.isalnum() or len(name) > 24:
        raise ConnectionProblem("invalid_demo_name")
    root = _create_profile_directory(root)
    workspace = create_demo_workspace(root / "snapshot", profile_name=name)
    actor = account_scope(workspace.wxid)
    settings = Policy(
        version=1,
        source="synthetic",
        build="demo-v1",
        account=actor,
        revision=1,
        enabled=True,
        grants=["read", "media", "events"],
        conversations=workspace.sessions,
        max_age=3600,
    )
    instance = {
        "account": actor,
        "id": f"demo-{name}",
        "build": settings.build,
        "generation": 1,
        "observed_at": int(time.time()),
        "connected": True,
        "logged_in": True,
        "enabled": True,
        "grants": settings.grants,
        "conversations": [
            {"id": session, "head": 1, "events": [{"seq": 1, "kind": "snapshot_changed"}]}
            for session in workspace.sessions
        ],
    }
    write_json(workspace.decrypted_dir / "binding.json", {"account": actor})
    return _seed_profile(root, settings, [instance])


def initialize_registered(root: Path, actor: str, build: str) -> Profile:
    """Prepare an empty, disabled registration directory. Do not discover client data."""
    try:
        policy = Policy(
            version=1,
            source="registered",
            build=build,
            account=account_scope(actor),
            revision=1,
            enabled=False,
            grants=[],
            conversations=[],
            max_age=60,
        )
    except ValidationError:
        raise ConnectionProblem("invalid_profile") from None
    root = _create_profile_directory(root)
    (root / "snapshot").mkdir(mode=0o700)
    return _seed_profile(root, policy, [])


def _seed_profile(root: Path, settings: Policy, instances: list[dict[str, Any]]) -> Profile:
    write_json(root / "instances.json", {"version": 1, "instances": instances})
    with private_output(root / "http-token", "w", replace=False) as output:
        output.write(secrets.token_urlsafe(32) + "\n")
    write_json(root / "policy.json", settings.model_dump())
    return Profile(root)

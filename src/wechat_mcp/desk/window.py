# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Own one native window child over inherited pipes. No socket, ambient discovery or command evaluation."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from contextlib import ExitStack
from pathlib import Path

from pydantic import Field, ValidationError

from wechat_mcp.bridge_client import response_object
from wechat_mcp.companion.client import executable_path
from wechat_mcp.companion.profile import ConnectionProblem, Identifier, StrictRecord, checked_directory
from wechat_mcp.desk.api import Local, connect
from wechat_mcp.desk.store import encoded
from wechat_mcp.maintenance.common import MaintenanceError
from wechat_mcp.maintenance.window import ACTIONS, Controls
from wechat_mcp.privacy_scope import PrivacyMetadataError
from wechat_mcp.social.scope import require

MAX_REQUEST = 256 * 1024
MAX_REPLY = 8 * 1024 * 1024


class Query(StrictRecord):
    op: Identifier
    profile: Identifier | None = None
    args: dict = Field(default_factory=dict)
    view: Identifier | None = None


class Windows:
    def __init__(self, locals_: list[Local], *, online: bool = False, verification: bool = False):
        self.controls = Controls(online=online, verification=verification)
        self.clients = {entry.desk.store.id: entry for entry in locals_}
        require(0 < len(self.clients) == len(locals_) <= 8, "invalid_profiles")

    def answer(self, raw: bytes) -> bytes:
        try:
            req = Query.model_validate(json.loads(raw, object_pairs_hook=response_object))
            if self.controls.verification:
                require(
                    req.op in {"profiles", "startup", "dashboard", "review", "status", "video", "maintenance_state"},
                    "verification_read_only",
                )
            if req.op == "profiles":
                require(not req.args and not req.profile and not req.view, "invalid_profiles")
                result = {
                    "maintenance": self.controls.capabilities(),
                    "profiles": [
                        {
                            **item.desk.store.login.model_dump(),
                            "id": key,
                            "account": item.desk.store.profile.tag(item.desk.store.profile.account),
                            "synthetic": item.desk.store.access.synthetic,
                        }
                        for key, item in self.clients.items()
                    ],
                }
            else:
                active = require(self.clients.get(req.profile), "profile_required")
                require("login" not in req.args, "login_already_bound")
                store = active.desk.store
                require(req.op in ("dashboard", "startup") or req.view, "view_required")
                with store.from_view(req.view):
                    if req.op == "startup":
                        require(not req.args and req.view is None, "invalid_request")
                        result = self.controls.startup(store)
                    elif req.op in ACTIONS:
                        result = self.controls.run(store, req.view, req.op, req.args)
                    else:
                        result = active.run(req.op, {"login": store.login.model_dump(), **req.args})
            payload = encoded(result).encode()
            require(len(payload) <= MAX_REPLY, "result_too_large")
            return payload
        except (ConnectionProblem, MaintenanceError) as exc:
            return encoded({"state": "unavailable", "code": exc.code}).encode()
        except ValidationError:
            return b'{"state":"unavailable","code":"invalid_input"}'
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            LookupError,
            OverflowError,
            RecursionError,
            PrivacyMetadataError,
        ):
            return b'{"state":"unavailable","code":"invalid_or_unavailable"}'


def launch(
    profiles: tuple[Path, ...], companion: Path, app: Path, verify: Path | None, *, online: bool = False
) -> dict:
    binary = executable_path(app)
    require(binary.name == "wechat-desk", "untrusted_executable")
    require(1 <= len(profiles) <= 8, "invalid_profiles")
    with ExitStack() as stack:
        require(not (verify and online), "verification_read_only")
        window = Windows(
            [Local(stack.enter_context(connect(p, companion))) for p in profiles],
            online=online,
            verification=verify is not None,
        )
        args = [str(binary)]
        if verify:
            require(all(e.desk.store.access.synthetic for e in window.clients.values()), "synthetic_profile_required")
            parent = checked_directory(verify.absolute().parent)
            require(verify.name not in (".", "..", ""), "invalid_output")
            folder = parent / verify.name
            folder.mkdir(mode=0o700)
            args.extend(["--verify-ui", str(checked_directory(folder))])
        env = {
            key: os.environ[key]
            for key in ("HOME", "TMPDIR", "LANG", "LC_ALL", "LC_MESSAGES", "PATH")
            if key in os.environ
        }
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as child:
            try:
                while line := child.stdout.readline(MAX_REQUEST + 1):
                    require(len(line) <= MAX_REQUEST and line.endswith(b"\n"), "request_too_large")
                    child.stdin.write(window.answer(line) + b"\n")
                    child.stdin.flush()
                require(child.wait(timeout=10) == 0, "window_failed")
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        child.kill()
    return {"state": "closed", "external_dispatch": False, "profiles": len(profiles)}

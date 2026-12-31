# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One approved Moments operation per local helper process."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.maintenance.common import MaintenanceError, document
from chatvault_mcp.social.plan import Plan

COMMAND_ENV = "CHATVAULT_MOMENTS_ADAPTER_CMD"
TIMEOUT = 30


def configured_command() -> list[str]:
    raw = os.getenv(COMMAND_ENV, "")
    if not raw.strip():
        raise ConnectionProblem("moments_adapter_command_missing")
    try:
        argv = shlex.split(raw)
    except ValueError:
        raise ConnectionProblem("moments_adapter_command_invalid") from None
    executable = shutil.which(argv[0]) if argv and argv[0].strip() else None
    if not executable:
        raise ConnectionProblem("moments_adapter_command_invalid")
    return [os.path.abspath(executable), *argv[1:]]


def _payload(plan: Plan) -> dict:
    change = plan.change
    effect = plan.facts["expected"]
    data = {
        "operation_id": plan.operation_id,
        "action": effect["action"],
        "actor": plan.actor,
        "account": plan.facts["account"],
        "target": plan.subject,
        "post_id": effect["post_id"],
        "author": plan.facts["author"],
        "revision": getattr(change, "revision", effect["revision"]),
    }
    if plan.result_id:
        data["new_id"] = plan.result_id
    if plan.publication:
        data.update(
            text=change.text,
            audience=change.audience,
            recipients=plan.affected,
            people=change.people,
            labels=change.labels,
            mentions=change.mentions,
            assets=change.assets,
            media=plan.facts["assets"],
        )
    elif change.kind == "post_comment":
        data.update(text=change.text, parent=change.parent, comment_id=plan.result_id, destination=plan.destination)
    else:
        data["enabled"] = change.enabled
    return data


def dispatch(argv: list[str], plan: Plan) -> bool | None:
    """Return the helper's verification bit, or None for an uncertain write. Never retry."""
    try:
        result = subprocess.run(
            argv,
            input=(json.dumps(_payload(plan), ensure_ascii=False) + "\n").encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT,
            check=True,
        )
        reply = document(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, MaintenanceError):
        return None
    if reply.get("ok") is not True or reply.get("operation_id", plan.operation_id) != plan.operation_id:
        return None
    verified = reply.get("native_verified", False)
    return verified if isinstance(verified, bool) else None

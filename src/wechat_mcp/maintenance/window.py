# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Owner-only controls for one local desktop process. Never added to an MCP catalog."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

from wechat_mcp import __version__
from wechat_mcp.maintenance import cache, diagnostics, releases
from wechat_mcp.maintenance.common import require

if TYPE_CHECKING:
    from wechat_mcp.desk.store import Store

ACTIONS = {"maintenance_state", "maintenance_refresh", "maintenance_preview", "maintenance_clear"}


class Controls:
    def __init__(self, *, online: bool = False, verification: bool = False):
        self._session = secrets.token_hex(24)
        # Capabilities and refresh both run in the owner (Python parent). The
        # native child cannot grant this permission via a request or its env.
        self.online = online and not verification and releases.online_allowed()
        self.verification = verification

    def capabilities(self) -> dict:
        return {
            "protocol": str(diagnostics.DESKTOP_PROTOCOL),
            "version": __version__,
            "can_check": self.online and releases.online_allowed(),
            "verification": self.verification,
        }

    def startup(self, store: Store) -> dict:
        return diagnostics.diagnose(manager=store.access.sources.manager, login=store.login)

    def run(self, store: Store, view: str, op: str, args: dict) -> dict:
        scope = f"{self._session}/{store.id}/{view}"
        if op == "maintenance_refresh":
            require(self.online and args == {"approved": True} and args.get("approved") is True, "updates_disabled")
            # Check the active view on both sides of the request. Never hold a workspace
            # transaction across the optional metadata request.
            with store.open(store.login):
                pass
            result = releases.check("github")
            with store.open(store.login):
                return {"state": "ok", "release": result, "items": cache.inventory()}
        with store.open(store.login) as ctx:
            if op == "maintenance_state":
                require(not args, "invalid_request")
                if self.verification:
                    # Offscreen rendering must not inspect any existing user cache.
                    return {"state": "ok", "release": {"state": "not_checked"}, "items": []}
                return {"state": "ok", "release": releases.cached(), "items": cache.inventory()}
            require(not self.verification, "verification_read_only")
            if op == "maintenance_preview":
                require(args.keys() == {"kind"} and args["kind"] in cache.KINDS, "invalid_request")
                return {"state": "previewed", "plan": cache.review(args["kind"], scope=scope)}
            require(op == "maintenance_clear" and args.keys() == {"plan", "approved"}, "invalid_request")
            ctx.view.scope.validate()
            result = cache.clear(args["plan"], approved=args["approved"], scope=scope)
            return {**result, "release": releases.cached(), "items": cache.inventory()}

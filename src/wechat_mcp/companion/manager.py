# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Route a single profile's read requests, with revocable handles and scoped event cursors."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wechat_mcp.companion.client import MAX_REGISTRY, PROTOCOL, CompanionClient, Conversation, Instance, Registration
from wechat_mcp.companion.profile import ConnectionProblem, Grant, Policy, Profile, private_bytes


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Route:
    instance: Instance
    room: Conversation
    handle: str
    stream: str

    def cursor(self, seq: int) -> str:
        return f"wc1.{self.stream}.{seq}"


class ConnectionManager:
    """No automatic choice by display name, position in a list or most recent login."""

    def __init__(self, profile: Profile, executable: Path | None = None):
        self.profile = profile
        self._client = CompanionClient(profile, executable) if executable else None
        self._lock = threading.RLock()
        self._key = secrets.token_bytes(32)
        self._seen: dict[str, tuple[int, int]] = {}
        self._logged_out: set[str] = set()
        self._epochs: dict[str, tuple[str, str]] = {}
        self._heads: dict[str, tuple[int, dict[str, int]]] = {}
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._epochs.clear()
            if self._client:
                self._client.close()

    def _check_instance(self, item: Instance, policy: Policy, now: int) -> str:
        if item.build != policy.build:
            return "unsupported_build"
        generation, timestamp = self._seen.get(item.id, (0, 0))
        if item.generation < generation or item.observed_at < timestamp:
            return "stale_registration"
        if not -5 <= now - item.observed_at <= policy.max_age:
            return "stale_registration"
        if not generation and len(self._seen) >= 256:
            return "instance_limit"
        if item.generation > generation:
            self._logged_out.discard(item.id)
        self._seen[item.id] = item.generation, item.observed_at
        if not item.logged_in:
            self._logged_out.add(item.id)
            return "logged_out"
        if item.id in self._logged_out:
            return "stale_login"
        if not item.connected:
            return "disconnected"
        if not item.enabled:
            return "disabled"
        if "read" not in item.grants:
            return "permission_denied"
        if policy.instance is not None and item.id != policy.instance:
            return "unselected"
        generation, heads = self._heads.get(item.id, (0, {}))
        if generation != item.generation:
            heads = {}
        if any(room.head < heads.get(room.id, 0) for room in item.conversations):
            return "stale_events"
        if len(set(heads).union(room.id for room in item.conversations)) > 1024:
            return "conversation_limit"
        heads.update({room.id: room.head for room in item.conversations})
        self._heads[item.id] = item.generation, heads
        return "ready"

    def _inventory(self, policy: Policy) -> list[tuple[Instance, str]]:
        if self._closed or not self._client:
            raise ConnectionProblem("disconnected" if self._closed else "not_configured")
        try:
            boot, instances = self._client.discover()
            if policy != self.profile.policy():
                raise ConnectionProblem("policy_changed")
        except ConnectionProblem:
            self._epochs.clear()
            raise
        now = int(time.time())
        active: dict[str, tuple[str, str]] = {}
        result = []
        for item in instances:
            state = self._check_instance(item, policy, now)
            result.append((item, state))
            if state == "ready":
                binding = _digest(
                    boot,
                    item.generation,
                    policy.revision,
                    sorted(item.grants),
                    sorted(room.id for room in item.conversations),
                )
                previous = self._epochs.get(item.id)
                active[item.id] = previous if previous and previous[0] == binding else (binding, secrets.token_hex(16))
        self._epochs = active
        return result

    def status(self) -> dict[str, Any]:
        """Return bounded diagnostics for one account. Never include conversations or events."""
        result: dict[str, Any] = {
            "schema": "wechat.connection.v1",
            "protocol": None,
            "read_only": True,
            "native_send": False,
            "instances": [],
            "snapshot": "unavailable",
        }
        with self._lock:
            try:
                policy = self.profile.policy()
                policy.check("read")
                result.update(
                    account=self.profile.tag(policy.account),
                    revision=policy.revision,
                    source=policy.source,
                    grants=sorted(set(policy.grants) - {"write"}),
                )
                try:
                    self.profile.snapshot()
                    result["snapshot"] = "available"
                except ConnectionProblem:
                    pass
                inventory = self._inventory(policy)
                result["protocol"] = PROTOCOL
                for item, state in inventory:
                    granted = set(item.grants).intersection(policy.grants) - {"write"} if state == "ready" else set()
                    result["instances"].append(
                        {
                            "id": item.id,
                            "build": item.build,
                            "generation": item.generation,
                            "observed_at": item.observed_at,
                            "connected": item.connected,
                            "logged_in": item.logged_in,
                            "enabled": item.enabled,
                            "state": state,
                            "grants": sorted(granted),
                        }
                    )
                states = [state for _, state in inventory]
                result["state"] = (
                    "ready"
                    if "ready" in states
                    else (states[0] if len(set(states)) == 1 else "unavailable" if states else "disconnected")
                )
            except ConnectionProblem as problem:
                self._epochs.clear()
                result["state"] = problem.code
        return result

    def resolve(
        self,
        session: str,
        grant: Grant = "read",
        *,
        instance: str | None = None,
        generation: int | None = None,
        handle: str | None = None,
    ) -> Route:
        with self._lock:
            policy = self.profile.policy()
            policy.check("read", session)
            policy.check(grant, session)
            if grant == "write":
                raise ConnectionProblem("unsupported_capability")
            return self._select(
                policy, self._inventory(policy), session, grant, instance=instance, generation=generation, handle=handle
            )

    def _stream(self, policy: Policy, item: Instance, session: str) -> str:
        return _digest(self.profile.scope_id, policy.revision, item.id, item.generation, session)[:32]

    def progress_identity(self, session: str, instance: str, generation: int) -> tuple[str, str, list[str]]:
        """Check a local registration for progress only. Never mint a route or restore a handle."""
        with self._lock:
            policy = self.profile.policy()
            policy.check("read", session)
            policy.check("media", session)
            registry = Registration.decode(private_bytes(self.profile.root / "instances.json", MAX_REGISTRY))
            item = next((row for row in registry.instances if row.id == instance), None)
            seen_generation, seen_time = self._seen.get(instance, (0, 0))
            if (
                not item
                or item.account != policy.account
                or item.build != policy.build
                or policy.instance not in (None, instance)
                or item.generation != generation
                or not -5 <= time.time() - item.observed_at <= policy.max_age
                or generation < seen_generation
                or item.observed_at < seen_time
                or instance in self._logged_out
                or not item.enabled
                or not item.logged_in
                or not {"read", "media"}.issubset(item.grants)
                or not any(room.id == session for room in item.conversations)
            ):
                raise ConnectionProblem("no_eligible_instance")
            return session, self._stream(policy, item, session), sorted(item.grants)

    def media_routes(self, instance: str, generation: int) -> dict[str, Route]:
        return self.login_routes(instance, generation, media=True)

    def login_routes(self, instance: str, generation: int, *, media: bool) -> dict[str, Route]:
        """Intersect one selected login with profile grants. Never issue a write route."""
        capability: Grant = "media" if media else "read"
        with self._lock:
            policy = self.profile.policy()
            policy.check("read")
            policy.check(capability)
            inventory = self._inventory(policy)
            matches = [item for item, state in inventory if item.id == instance and state == "ready"]
            if len(matches) != 1 or capability not in matches[0].grants:
                raise ConnectionProblem("no_eligible_instance")
            if matches[0].generation != generation:
                raise ConnectionProblem("stale_login")
            return {
                room.id: self._select(policy, inventory, room.id, capability, instance=instance, generation=generation)
                for room in matches[0].conversations
                if room.id in policy.conversations
            }

    def _select(
        self,
        policy: Policy,
        inventory: list[tuple[Instance, str]],
        session: str,
        grant: Grant,
        *,
        instance: str | None = None,
        generation: int | None = None,
        handle: str | None = None,
        previous: str | None = None,
    ) -> Route:
        matches: list[Route] = []
        prior_found = False
        for item, state in inventory:
            if instance is not None and instance != item.id:
                continue
            room = next((room for room in item.conversations if room.id == session), None)
            # A handle can explicitly select one of several eligible instances. Never
            # resolve ambiguity using inventory order or a matching generation alone.
            stream = self._stream(policy, item, session)
            if stream == previous:
                prior_found = True
                if (
                    state not in ("ready", "disconnected", "stale_registration")
                    or not item.logged_in
                    or not item.enabled
                    or grant not in item.grants
                    or "read" not in item.grants
                    or room is None
                ):
                    raise ConnectionProblem("scope_changed")
            if state != "ready" or grant not in item.grants or "read" not in item.grants or room is None:
                continue
            binding = _digest(stream, self._epochs[item.id], grant)
            expected = hmac.new(self._key, binding.encode(), "sha256").hexdigest()
            if handle is None or hmac.compare_digest(handle.encode(), expected.encode()):
                matches.append(Route(item, room, expected, stream))
        if previous and inventory and not prior_found:
            raise ConnectionProblem("scope_changed")
        if not matches and handle is not None:
            raise ConnectionProblem("stale_handle")
        if len(matches) != 1:
            raise ConnectionProblem("ambiguous_instance" if matches else "no_eligible_instance")
        if generation is not None and matches[0].instance.generation != generation:
            raise ConnectionProblem("stale_login")
        return matches[0]

    def events(
        self, session: str, cursor: str | None, limit: int = 100, *, handle: str | None = None
    ) -> dict[str, Any]:
        route = self.resolve(session, "events", handle=handle)
        room = route.room
        retained = room.head - len(room.events)
        gap = None
        after = 0
        if cursor is not None:
            match = re.fullmatch(r"wc1\.([a-f0-9]{32})\.(0|[1-9][0-9]{0,15})", cursor)
            if not match:
                gap = "invalid_cursor"
            elif match[1] != route.stream:
                gap = "scope_changed"
            else:
                after = int(match[2])
        if gap is None and after < retained:
            gap = "retention"
        if gap is None and after > room.head:
            gap = "ahead_of_head"
        # Never silently reset. Callers must explicitly accept the earliest retained position.
        page = [] if gap else [event for event in room.events if event.seq > after][: max(1, min(100, limit))]
        end = page[-1].seq if page else after
        return {
            "schema": "wechat.connection.events.v1",
            "status": "gap" if gap else "ok",
            "gap": gap,
            "head_cursor": route.cursor(room.head),
            "resume_cursor": route.cursor(retained),
            "next_cursor": None if gap else route.cursor(end),
            "has_more": not gap and end < room.head,
            "events": [event.model_dump() for event in page],
        }

    def head(self, chatroom_id: str) -> dict[str, str]:
        return self._head(self.resolve(chatroom_id, "events"))

    @staticmethod
    def _head(route: Route) -> dict[str, str]:
        cursor = route.cursor(route.room.head)
        return {"head_cursor": cursor, "change_token": cursor, "subscription_scope": route.stream}

    def poll_heads(self, subscriptions: list[tuple[str, str]]) -> list[dict[str, str] | ConnectionProblem]:
        """Check one session's resource hints against a single, current inventory."""
        with self._lock:
            policy = self.profile.policy()
            policy.check("read")
            policy.check("events")
            inventory = self._inventory(policy)
            result: list[dict[str, str] | ConnectionProblem] = []
            for session, previous in subscriptions:
                try:
                    policy.check("events", session)
                    route = self._select(policy, inventory, session, "events", previous=previous)
                    result.append(self._head(route))
                except ConnectionProblem as exc:
                    result.append(exc)
            return result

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

"""Event subscription and resource push (wechat-core://events/{group}) over MCP resource protocol."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import quote, unquote

import anyio
from pydantic import AnyUrl

logger = logging.getLogger("chatvault_mcp.mcp.push")

SCHEMA = "wechat.core.event-resource.v1"


class EventPush:
    """Bounded, per-session resource hints over durable WeChat events."""

    def __init__(
        self,
        journal: Optional[Any] = None,
        groups: Optional[List[str]] = None,
        interval: float = 1.0,
        send_timeout: float = 2.0,
        *,
        scoped: bool = False,
        head_reader: Optional[Callable[[str], dict]] = None,
        privacy_active: Optional[Callable[[], bool]] = None,
    ):
        if not 0.01 <= interval <= 60 or not 0.01 <= send_timeout <= 60:
            raise ValueError("Bounded subscription timing required")

        self.journal = journal
        self.interval = interval
        self.send_timeout = send_timeout
        self.scoped = scoped
        self.head_reader = head_reader
        self.privacy_active = privacy_active

        initial_groups = list(groups or [])
        if journal and hasattr(journal, "groups"):
            initial_groups.extend(journal.groups)
        if not initial_groups and not scoped:
            initial_groups = ["robot_test@chatroom"]

        self.resources: Dict[str, str] = {f"wechat-core://events/{quote(g, safe='')}": g for g in initial_groups}
        self._sessions: Dict[int, Dict[str, Any]] = {}
        self._closed = False

    def group(self, uri: Union[str, AnyUrl]) -> str:
        """Resolve group identifier from URI."""
        value = str(uri)
        if value in self.resources:
            return self.resources[value]

        prefix = "wechat-core://events/"
        if value.startswith(prefix) and len(value) <= 768:
            grp = unquote(value[len(prefix) :])
            if grp and not any(c in grp for c in "/?#"):
                return grp

        raise ValueError("Resource outside configured event scope")

    async def read(self, uri: Union[str, AnyUrl]) -> Dict[str, Any]:
        """Read current resource head state."""
        group = self.group(uri)
        try:
            if self.head_reader or (self.journal and hasattr(self.journal, "head")):
                head = await asyncio.to_thread(self.head_reader or self.journal.head, group)
            else:
                head = {
                    "group": group,
                    "change_token": "token_0",
                    "head_cursor": "0",
                }
        except Exception as error:
            return {
                "schema": SCHEMA,
                "group": group,
                "state": "unavailable",
                "error_type": type(error).__name__,
                "recovery": "query_persisted_cursor_without_automatic_reset",
            }

        if self.privacy_active and self.privacy_active() and (head.get("excluded") or head.get("head_cursor") == "0"):
            return {"schema": SCHEMA, "state": "unavailable", "head_cursor": "0"}
        head = dict(head)
        head.pop("subscription_scope", None)
        return {
            **head,
            "schema": SCHEMA,
            "group": group,
            "state": "available",
            "transport": "mcp_resource_updated",
            "notifications": "coalesced_hints_not_delivery_acknowledgements",
            "resume": "wechat_core_events_from_persisted_processing_cursor",
        }

    async def discoverable(self, uri: Union[str, AnyUrl]) -> bool:
        head = await self.read(uri)
        return head.get("state") == "available" and head.get("head_cursor") != "0"

    async def _token(self, group: str) -> Tuple[str, str, str]:
        try:
            if self.head_reader or (self.journal and hasattr(self.journal, "head")):
                head = await asyncio.to_thread(self.head_reader or self.journal.head, group)
                return self._head_token(head)
            return ("available", "static_token", "")
        except Exception as error:
            return self._head_token(error)

    @staticmethod
    def _head_token(head: dict[str, str] | Exception) -> Tuple[str, str, str]:
        if isinstance(head, Exception):
            if isinstance(head, (OSError, TimeoutError)) or getattr(head, "code", None) in (
                "disconnected",
                "timeout",
                "input_unavailable",
                "profile_unavailable",
                "no_eligible_instance",
                "ambiguous_instance",
                "stale_registration",
            ):
                return ("interrupted", type(head).__name__, "")
            return ("unavailable", type(head).__name__, "")
        if head.get("excluded"):
            return ("excluded", "", "")
        return ("available", head.get("change_token", "default"), head.get("subscription_scope", ""))

    async def subscribe(
        self, session: Any, uri: Union[str, AnyUrl], *, active: Callable[[], bool] | None = None
    ) -> None:
        """Subscribe session to URI notifications."""
        group = self.group(uri)
        if session is None or self._closed:
            raise ValueError("Subscription manager is closed")

        value = str(uri)
        key = id(session)
        existing = self._sessions.get(key)
        if existing and value in existing["subscriptions"]:
            return

        token = await self._token(group)
        if token[0] == "excluded" or (self.scoped and not token[2]):
            raise ValueError("Resource outside configured event scope")
        if self._closed or (active is not None and not active()):
            raise ValueError("No active event session")

        state = self._sessions.get(key)
        if state is not None and value in state["subscriptions"]:
            return
        if self.subscription_count >= 256 or (state and len(state["subscriptions"]) >= 32):
            raise ValueError("Subscription limit reached")

        if state is None:
            state = {"session": session, "subscriptions": {}, "task": None}
            self._sessions[key] = state

        state["subscriptions"][value] = {"group": group, "token": token}
        if state["task"] is None:
            state["task"] = asyncio.create_task(self._run(key, state))

    async def unsubscribe(self, session: Any, uri: Union[str, AnyUrl]) -> None:
        """Unsubscribe session from URI notifications."""
        self.group(uri)
        key = id(session)
        state = self._sessions.get(key)
        if state is None:
            return

        state["subscriptions"].pop(str(uri), None)
        if not state["subscriptions"]:
            await self.close_session(session)

    async def close_session(self, session: Any) -> None:
        """The SDK runs a separate lifespan for each HTTP session."""
        state = self._sessions.pop(id(session), None)
        if state and state["task"]:
            state["task"].cancel()
            with suppress(asyncio.CancelledError):
                await state["task"]

    async def _run(self, key: int, state: Dict[str, Any]) -> None:
        try:
            while not self._closed and state["subscriptions"]:
                await asyncio.sleep(self.interval)
                subscriptions = list(state["subscriptions"].items())
                batch = None
                if self.scoped and hasattr(self.journal, "poll_heads"):
                    previous = [(sub["group"], sub["token"][2]) for _, sub in subscriptions]
                    try:
                        batch = await asyncio.to_thread(self.journal.poll_heads, previous)
                    except Exception as exc:
                        batch = [exc] * len(previous)
                for index, (uri, subscription) in enumerate(subscriptions):
                    token = (
                        self._head_token(batch[index])
                        if batch is not None
                        else await self._token(subscription["group"])
                    )
                    if state["subscriptions"].get(uri) is not subscription:
                        continue
                    if token[0] == "excluded":
                        state["subscriptions"].pop(uri, None)
                        continue
                    if self.scoped and token[0] == "interrupted":
                        # No notification during an outage. Signal a re-read on safe recovery
                        # even if the provider still reports the previous head.
                        subscription["interrupted"] = True
                        continue
                    if self.scoped and (not token[2] or token[2] != subscription["token"][2]):
                        # On revocation or a new login, even an update hint is out of scope.
                        state["subscriptions"].pop(uri, None)
                        continue
                    if token == subscription["token"] and not subscription.get("interrupted"):
                        continue

                    try:
                        session = state["session"]
                        if hasattr(session, "send_resource_updated"):
                            # A slow receiver can outlive a revocation. Refresh remaining
                            # resources individually after the first notification awaits I/O.
                            batch = None
                            await asyncio.wait_for(
                                session.send_resource_updated(AnyUrl(uri)),
                                timeout=self.send_timeout,
                            )
                    except asyncio.TimeoutError:
                        continue
                    except Exception:
                        return
                    subscription["token"] = token
                    subscription.pop("interrupted", None)
        finally:
            if self._sessions.get(key) is state:
                self._sessions.pop(key, None)

    async def aclose(self) -> None:
        """Shut down all active push subscriptions."""
        self._closed = True
        tasks = [state["task"] for state in self._sessions.values() if state["task"]]
        self._sessions.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def subscription_count(self) -> int:
        return sum(len(state["subscriptions"]) for state in self._sessions.values())


def install_event_push(
    server: Any,
    journal: Optional[Any] = None,
    interval: float = 1.0,
    send_timeout: float = 2.0,
    *,
    scoped: bool = False,
    head_reader: Optional[Callable[[str], dict]] = None,
    privacy_active: Optional[Callable[[], bool]] = None,
) -> EventPush:
    """Attach standard resources/subscribe to the FastMCP server."""
    low = getattr(server, "_mcp_server", None)
    push = EventPush(
        journal=journal, interval=interval, send_timeout=send_timeout, scoped=scoped,
        head_reader=head_reader, privacy_active=privacy_active,
    )
    owners: dict[int, list[Any]] = {}

    # Reading a hidden-only group must look like reading an unknown group,
    # even though the underlying static registry was built from raw journal IDs.
    if scoped or (journal and privacy_active and privacy_active()):

        @server.resource("wechat-core://events/{group}", mime_type="application/json")
        async def event_head(group: str) -> str:
            """Read the current per-conversation cursor without advancing it."""
            return json.dumps(await push.read(f"wechat-core://events/{group}"), ensure_ascii=False)

    for uri in list(push.resources.keys()):
        grp = push.group(uri)

        def _make_reader(res_uri: str):
            async def read_resource() -> str:
                return json.dumps(await push.read(res_uri), ensure_ascii=False)

            return read_resource

        try:
            server.resource(
                uri,
                name=f"WeChat events: {grp}",
                description="Subscribe for change hints, then replay wechat_core_events using saved cursor.",
                mime_type="application/json",
            )(_make_reader(uri))
        except Exception as e:
            logger.debug("Resource registration note: %s", e)

    if low and hasattr(low, "subscribe_resource"):

        def session_owner() -> tuple[Any, Callable[[], bool]]:
            context = low.request_context
            session = getattr(context, "session", None)
            key = id(getattr(context, "lifespan_context", None))
            owned = owners.get(key)
            if session is None or owned is None or (owned and owned[0] is not session):
                raise ValueError("No active event session")
            if not owned:
                owned.append(session)
            return session, lambda: owners.get(key) is owned

        @low.subscribe_resource()
        async def subscribe(uri: AnyUrl) -> None:
            session, active = session_owner()
            # Reading the initial head can outlive teardown. Check ownership again
            # immediately before publishing the subscription into the task map.
            await push.subscribe(session, uri, active=active)

        @low.unsubscribe_resource()
        async def unsubscribe(uri: AnyUrl) -> None:
            session, _ = session_owner()
            await push.unsubscribe(session, uri)

        if hasattr(low, "get_capabilities"):
            orig_caps = low.get_capabilities

            def capabilities(*args: Any, **kwargs: Any) -> Any:
                res = orig_caps(*args, **kwargs)
                if hasattr(res, "resources") and res.resources is not None:
                    res.resources.subscribe = True
                return res

            low.get_capabilities = capabilities

        if hasattr(low, "lifespan"):
            orig_lifespan = low.lifespan

            @asynccontextmanager
            async def lifespan(app: Any):
                async with orig_lifespan(app) as ctx:
                    # The SDK passes this exact object to every request in the session,
                    # independent of which task handles a request.
                    if id(ctx) in owners:
                        raise RuntimeError("MCP sessions require separate lifespan contexts")
                    owned: List[Any] = []
                    owners[id(ctx)] = owned
                    try:
                        yield ctx
                    finally:
                        owners.pop(id(ctx), None)
                        with anyio.CancelScope(shield=True):
                            for session in owned:
                                await push.close_session(session)

            low.lifespan = lifespan

    server._wechat_event_push = push
    return push

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Local owner commands. No credential, permission or directory setters are exposed over MCP."""

from __future__ import annotations

import json
import secrets
import sqlite3
import sys
from functools import wraps
from pathlib import Path

import click

from wechat_mcp.companion.client import MAX_REGISTRY, executable_path, publish_registration
from wechat_mcp.companion.manager import ConnectionManager
from wechat_mcp.companion.profile import ConnectionProblem, Profile, initialize_demo, initialize_registered
from wechat_mcp.private_files import private_output


def _local(command):
    @wraps(command)
    def run(*args, **kwargs):
        try:
            result = command(*args, **kwargs)
        except ConnectionProblem as exc:
            raise click.ClickException(exc.code) from None
        except (OSError, ValueError, TimeoutError, sqlite3.Error) as exc:
            raise click.ClickException(f"Profile operation failed ({type(exc).__name__})") from None
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))

    return run


profile_option = click.option(
    "--profile",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Private directory for exactly one account",
)
executable_option = click.option(
    "--companion",
    type=click.Path(path_type=Path, dir_okay=False),
    help="Absolute path to the trusted wechat-companion binary",
)


@click.group()
def companion() -> None:
    """Manage an optional read-only Companion profile. Commands print JSON, never tokens."""


@companion.command("init")
@profile_option
@click.option("--build", required=True, help="Exact expected publisher build label")
@_local
def init_profile(profile: Path, build: str) -> dict:
    """Create an empty disabled profile for a local registration publisher."""
    account = click.prompt("Configured account ID", hide_input=True, err=True)
    bound = initialize_registered(profile, account, build)
    return {"source": "registered", "account": bound.tag(bound.account), "enabled": False, "native_send": False}


@companion.command("register")
@profile_option
@_local
def register(profile: Path) -> dict:
    """Publish one complete metadata-only registration document from stdin."""
    bound = Profile(profile)
    count = publish_registration(bound, sys.stdin.buffer.read(MAX_REGISTRY + 1))
    return {"account": bound.tag(bound.account), "registered": count, "native_send": False}


@companion.command("init-demo")
@profile_option
@click.option("--name", default="demo", show_default=True, help="Synthetic account label (letters and digits)")
@click.option("--with-media", is_flag=True, help="Create a private job store and synthetic media fixtures")
@click.option("--with-actions", is_flag=True, help="Create isolated action fixtures and grant synthetic write access")
@_local
def init_demo(profile: Path, name: str, with_actions: bool, with_media: bool) -> dict:
    """Create an isolated synthetic profile in a new directory. Existing paths are refused."""
    bound = initialize_demo(profile, name)
    if with_media:
        from wechat_mcp.media_jobs.store import initialize

        initialize(bound)
    if with_actions:
        from wechat_mcp.messaging.workspace import initialize_workspace

        initialize_workspace(bound)
    return {
        "source": "synthetic",
        "action_sandbox": with_actions,
        "media_tools": with_media,
        "account": bound.tag(bound.account),
        "conversations": bound.policy().conversations,
        "native_send": False,
    }


@companion.command()
@profile_option
@executable_option
@_local
def status(profile: Path, companion: Path | None) -> dict:
    """Check policy, snapshot binding, negotiation, instance readiness and freshness."""
    manager = ConnectionManager(Profile(profile), companion)
    try:
        return manager.status()
    finally:
        manager.close()


@companion.command("client-config")
@profile_option
@executable_option
@click.option("--transport", type=click.Choice(["stdio", "streamable-http"]), default="stdio")
@click.option("--host", type=click.Choice(["127.0.0.1", "::1", "localhost"]), default="127.0.0.1")
@click.option("--port", type=click.IntRange(1, 65535), default=8302, show_default=True)
@click.option("--message-tools", is_flag=True, help="Add session and count tools to the stdio server")
@click.option("--media-tools", is_flag=True, help="Include private media jobs and message tools over stdio")
@click.option("--action-sandbox", is_flag=True, help="Include synthetic stdio actions and message tools")
@_local
def client_config(
    profile: Path,
    companion: Path | None,
    transport: str,
    host: str,
    port: int,
    message_tools: bool,
    action_sandbox: bool,
    media_tools: bool,
) -> dict:
    """Print a client entry without writing client settings or including credentials."""
    bound = Profile(profile)
    if media_tools:
        from wechat_mcp.media_jobs.store import Store

        if transport != "stdio" or companion is None:
            raise click.UsageError("--media-tools requires --companion and stdio.")
        Store(bound)
    if action_sandbox:
        from wechat_mcp.companion.profile import checked_directory
        from wechat_mcp.messaging.workspace import synthetic_actor

        if transport != "stdio" or companion is None:
            raise click.UsageError("--action-sandbox requires --companion and stdio.")
        synthetic_actor(bound)
        checked_directory(bound.root / "action-sandbox")
    if transport == "stdio":
        args = ["-m", "wechat_mcp.cli", "mcp", "--connection-profile", str(bound.root)]
        if companion is not None:
            args.extend(["--companion", str(executable_path(companion))])
        if media_tools:
            args.append("--media-tools")
        if action_sandbox:
            args.append("--action-sandbox")
        elif message_tools and not media_tools:
            args.append("--message-tools")
        entry = {"command": sys.executable, "args": args}
    else:
        from wechat_mcp.mcp.http import http_address

        if companion is not None or message_tools:
            raise click.UsageError("Specify --companion and --message-tools on the HTTP server.")
        address = http_address("127.0.0.1" if host == "localhost" else host, port)
        entry = {"url": f"http://{address}/mcp", "headers": {"Authorization": "Bearer ${WECHAT_MCP_HTTP_TOKEN}"}}
    return {"mcpServers": {f"wechat-{bound.tag(bound.account)}": entry}}


@companion.command()
@profile_option
@click.option("--enabled/--disabled", default=None, help="Enable or revoke this account")
@click.option("--grants", help="Replace grants (comma-separated read,media,events,write). An empty list revokes all")
@click.option("--conversation", multiple=True, help="Replace exact conversation allowlist. Repeat per conversation")
@click.option("--instance", help="Pin one instance, or use an empty string to require unambiguous routing")
@_local
def policy(
    profile: Path, enabled: bool | None, grants: str | None, conversation: tuple[str, ...], instance: str | None
) -> dict:
    """Inspect or atomically revise one profile's policy. Changes invalidate earlier grants."""
    bound = Profile(profile)
    changes = {}
    if enabled is not None:
        changes["enabled"] = enabled
    if grants is not None:
        changes["grants"] = [grant.strip() for grant in grants.split(",") if grant.strip()]
    if conversation:
        changes["conversations"] = list(conversation)
    if instance is not None:
        changes["instance"] = instance or None
    result = bound.update(**changes) if changes else bound.policy()
    status = {**result.model_dump(), "account": bound.tag(bound.account), "native_send": False}
    if changes and (bound.root / "media-jobs").is_dir():
        from wechat_mcp.media_jobs.store import Store

        try:
            Store(bound).discard_stale()
        except (ConnectionProblem, OSError, sqlite3.Error):
            # The policy is already durable. Never imply a failed cleanup restored access.
            status["media_cleanup"] = "unavailable"
    return status


@companion.command("rotate-token")
@profile_option
@_local
def rotate_token(profile: Path) -> dict:
    """Replace only the selected profile's HTTP token. Clients must reconnect."""
    bound = Profile(profile)
    with private_output(bound.root / "http-token", "w") as output:
        output.write(secrets.token_urlsafe(32) + "\n")
    return {"account": bound.tag(bound.account), "rotated": True, "reconnect": True}


@companion.command("init-media")
@profile_option
@_local
def init_media(profile: Path) -> dict:
    """Initialize local snapshot exports on an existing registered profile. No acquisition."""
    from wechat_mcp.media_jobs.store import initialize

    bound = Profile(profile)
    if bound.policy().source != "registered":
        raise click.UsageError("Use init-demo --with-media for synthetic media.")
    initialize(bound)
    return {"media_tools": True, "native_verified": False, "source": "registered"}


@companion.command("media-job")
@profile_option
@executable_option
@click.argument(
    "operation",
    type=click.Choice(
        [
            "search",
            "info",
            "stickers",
            "preview",
            "start",
            "get",
            "run",
            "cancel",
            "read",
            "save",
            "authorize",
            "rule",
            "scan",
        ]
    ),
)
@_local
def media_job(profile: Path, companion: Path | None, operation: str) -> dict:
    """Read one JSON argument object from stdin. Only synthetic profiles accept rules or acquisition."""
    from contextlib import closing

    from pydantic import validate_call

    from wechat_mcp.bridge_client import response_object
    from wechat_mcp.mcp.connection import Snapshot
    from wechat_mcp.media_jobs.service import Jobs, envelope
    from wechat_mcp.media_jobs.source import Sources
    from wechat_mcp.privacy_scope import PrivacyMetadataError

    if not companion and operation not in ("get", "cancel"):
        raise click.UsageError("Specify --companion and the selected profile.")
    raw = sys.stdin.buffer.read(65537)
    if not raw or len(raw) > 65536:
        raise click.UsageError("Expected one JSON object of at most 65536 bytes.")
    try:
        payload = json.loads(raw, object_pairs_hook=response_object)
    except (ValueError, RecursionError):
        raise click.UsageError("Invalid JSON object.") from None
    if not isinstance(payload, dict):
        raise click.UsageError("Expected a JSON argument object.")
    bound = Profile(profile)
    executable = executable_path(companion) if companion else None
    with closing(ConnectionManager(bound, executable)) as manager, closing(Snapshot(bound)) as snapshot:
        jobs = Jobs(Sources(manager, snapshot))
        methods = {
            "search": jobs.sources.search,
            "info": jobs.inspect,
            "stickers": jobs.stickers,
            "preview": jobs.preview,
            "start": jobs.start,
            "get": jobs.get,
            "run": jobs.run,
            "cancel": jobs.cancel,
            "read": jobs.read,
            "save": jobs.save,
            "authorize": jobs.authorize,
            "rule": jobs.configure,
            "scan": jobs.scan,
        }
        try:
            return envelope(jobs, validate_call(methods[operation], config={"strict": True})(**payload))
        except (TypeError, ValueError, PrivacyMetadataError):
            raise click.UsageError("Invalid or unavailable media request.") from None

# Copyright (C) 2026 chatvault-mcp contributors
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

from chatvault_mcp.companion.client import MAX_REGISTRY, executable_path, publish_registration
from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.companion.profile import ConnectionProblem, Profile, initialize_demo, initialize_registered
from chatvault_mcp.private_files import private_output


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
@click.option(
    "--with-social", is_flag=True, help="Add a synthetic directory, groups, Moments, notes and private receipts"
)
@click.option("--with-desktop", is_flag=True, help="Add local rules, history, alerts and the social fixtures")
@_local
def init_demo(
    profile: Path, name: str, with_actions: bool, with_media: bool, with_social: bool, with_desktop: bool
) -> dict:
    """Create an isolated synthetic profile in a new directory. Existing paths are refused."""
    bound = initialize_demo(profile, name)
    if with_media:
        from chatvault_mcp.media_jobs.store import initialize

        initialize(bound)
    if with_actions:
        from chatvault_mcp.messaging.workspace import initialize_workspace

        initialize_workspace(bound)
    if with_social or with_desktop:
        from chatvault_mcp.social.workspace import initialize as initialize_social

        clip = None
        if with_desktop:
            from chatvault_mcp.desk.demo import preview_clip

            clip = preview_clip()
        initialize_social(bound, clip=clip)
    if with_desktop:
        from chatvault_mcp.desk.store import initialize as initialize_desktop

        initialize_desktop(bound)
    return {
        "source": "synthetic",
        **({"social_sandbox": True} if with_social or with_desktop else {}),
        **({"desktop": True, "login": {"instance": "demo-" + name, "generation": 1}} if with_desktop else {}),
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
@click.option("--social-tools", is_flag=True, help="Include scoped directory, groups, Moments and notes over stdio")
@click.option("--social-sandbox", is_flag=True, help="Enable social actions (command adapter can change WeChat)")
@click.option("--desktop-tools", is_flag=True, help="Include read-only desktop projections over stdio")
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
    social_tools: bool,
    social_sandbox: bool,
    desktop_tools: bool,
) -> dict:
    """Print a client entry without writing client settings or including credentials."""
    bound = Profile(profile)
    if desktop_tools:
        if transport != "stdio" or companion is None:
            raise click.UsageError("--desktop-tools requires --companion and stdio.")
        from chatvault_mcp.desk.api import connect
        from chatvault_mcp.desk.store import Store as DesktopStore

        with connect(profile, companion) as access:
            DesktopStore(access)
    if social_tools or social_sandbox:
        from chatvault_mcp.social.workspace import Workspace

        if transport != "stdio" or companion is None:
            raise click.UsageError("--social-tools and --social-sandbox require --companion and stdio.")
        if social_sandbox or bound.policy().source == "synthetic":
            Workspace(bound)
    if media_tools:
        from chatvault_mcp.media_jobs.store import Store

        if transport != "stdio" or companion is None:
            raise click.UsageError("--media-tools requires --companion and stdio.")
        Store(bound)
    if action_sandbox:
        from chatvault_mcp.companion.profile import checked_directory
        from chatvault_mcp.messaging.workspace import synthetic_actor

        if transport != "stdio" or companion is None:
            raise click.UsageError("--action-sandbox requires --companion and stdio.")
        synthetic_actor(bound)
        checked_directory(bound.root / "action-sandbox")
    if transport == "stdio":
        args = ["-m", "chatvault_mcp.cli", "mcp", "--connection-profile", str(bound.root)]
        if companion is not None:
            args.extend(["--companion", str(executable_path(companion))])
        if media_tools:
            args.append("--media-tools")
        if action_sandbox:
            args.append("--action-sandbox")
        elif message_tools and not media_tools:
            args.append("--message-tools")
        if social_tools or social_sandbox:
            args.append("--social-sandbox" if social_sandbox else "--social-tools")
        if desktop_tools:
            args.append("--desktop-tools")
        entry = {"command": sys.executable, "args": args}
    else:
        from chatvault_mcp.mcp.http import http_address

        if companion is not None or message_tools:
            raise click.UsageError("Specify --companion and --message-tools on the HTTP server.")
        address = http_address("127.0.0.1" if host == "localhost" else host, port)
        entry = {"url": f"http://{address}/mcp", "headers": {"Authorization": "Bearer ${CHATVAULT_MCP_HTTP_TOKEN}"}}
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
        from chatvault_mcp.media_jobs.store import Store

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
    from chatvault_mcp.media_jobs.store import initialize

    bound = Profile(profile)
    if bound.policy().source != "registered":
        raise click.UsageError("Use init-demo --with-media for synthetic media.")
    initialize(bound)
    return {"media_tools": True, "native_verified": False, "source": "registered"}


def _arguments() -> dict:
    from chatvault_mcp.bridge_client import response_object

    raw = sys.stdin.buffer.read(65537)
    if not raw or len(raw) > 65536:
        raise click.UsageError("Expected one JSON object of at most 65536 bytes.")
    try:
        payload = json.loads(raw, object_pairs_hook=response_object)
    except (ValueError, RecursionError):
        raise click.UsageError("Invalid JSON object.") from None
    if not isinstance(payload, dict):
        raise click.UsageError("Expected a JSON argument object.")
    return payload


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

    from chatvault_mcp.mcp.connection import Snapshot
    from chatvault_mcp.media_jobs.service import Jobs, envelope
    from chatvault_mcp.media_jobs.source import Sources
    from chatvault_mcp.privacy_scope import PrivacyMetadataError

    if not companion and operation not in ("get", "cancel"):
        raise click.UsageError("Specify --companion and the selected profile.")
    payload = _arguments()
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


@companion.command("social")
@profile_option
@executable_option
@click.argument("operation")
@click.option("--sandbox", is_flag=True, help="Enable demo actions (command adapter can change WeChat)")
@click.option("--instance", help="Exact instance for the interactive picker")
@click.option("--generation", type=click.IntRange(min=1), help="Exact login generation for the picker")
@click.option("--language", type=click.Choice(["zh", "en"]), help="Picker language, defaults to the locale")
@click.option("--query", default="", help="Initial picker search")
@click.option("--kind", type=click.Choice(["person", "group", "official", "service", "unknown"]), help="Picker section")
@click.option("--limit", type=click.IntRange(1, 100), help="Picker page size, defaults to 10")
@_local
def social(
    profile: Path,
    companion: Path | None,
    operation: str,
    sandbox: bool,
    instance: str | None,
    generation: int | None,
    language: str | None,
    query: str,
    kind: str | None,
    limit: int | None,
) -> dict:
    """Read a JSON object from stdin for search, profile, tags, group, shared,
    timeline, post, favorites, note, attachment or save. Demo profiles also
    provide requests, group_code and assets. Use pick for interactive selection.
    Add --sandbox for preview, simulate or operation_get on an initialized demo.
    For verified Moments likes, comments, replies and posts, set
    request.moments_adapter to synthetic for rehearsals. With command,
    simulate runs an external helper that can change WeChat. Review the
    author, text and audience before approval. See docs/SOCIAL.md.
    """
    from contextlib import closing

    from pydantic import validate_call

    from chatvault_mcp.mcp.connection import Snapshot
    from chatvault_mcp.media_jobs.model import Login
    from chatvault_mcp.media_jobs.source import Sources
    from chatvault_mcp.privacy_scope import PrivacyMetadataError
    from chatvault_mcp.social.api import ACTIONS, envelope, methods
    from chatvault_mcp.social.directory import Directory
    from chatvault_mcp.social.picker import default_language, pick
    from chatvault_mcp.social.scope import Access

    if not companion:
        raise click.UsageError("Specify --companion and the selected profile.")
    if operation in ACTIONS and not sandbox:
        raise click.UsageError("Social actions require --sandbox and a demo initialized with --with-social.")
    if operation != "pick" and any((instance, generation, language, query, kind, limit)):
        raise click.UsageError("Picker options only apply to pick. Supply one JSON object on stdin.")
    bound = Profile(profile)
    with closing(ConnectionManager(bound, executable_path(companion))) as manager, closing(Snapshot(bound)) as snapshot:
        access = Access(Sources(manager, snapshot), sandbox=sandbox)
        try:
            if operation == "pick":
                if not instance or not generation:
                    raise click.UsageError("The picker requires --instance and --generation.")
                result = pick(
                    Directory(access),
                    Login(instance=instance, generation=generation),
                    language or default_language(),
                    query,
                    kind,
                    limit or 10,
                )
            else:
                method = methods(access, cli=True).get(operation)
                if not method:
                    raise click.UsageError("Unknown or unavailable social operation.")
                result = validate_call(method, config={"strict": True})(**_arguments())
            return envelope(access, result)
        except (TypeError, ValueError, LookupError, OverflowError, RecursionError, PrivacyMetadataError):
            raise click.UsageError("Invalid or unavailable social request.") from None


@companion.command("init-desktop")
@profile_option
@executable_option
@click.option("--instance", required=True)
@click.option("--generation", type=click.IntRange(min=1), required=True)
@_local
def init_desktop(profile: Path, companion: Path | None, instance: str, generation: int) -> dict:
    """Initialize a private local desktop store for an already registered snapshot."""
    from chatvault_mcp.desk.api import connect
    from chatvault_mcp.desk.store import initialize
    from chatvault_mcp.media_jobs.model import Login
    from chatvault_mcp.social.scope import require

    if companion is None:
        raise click.UsageError("Specify --companion.")
    login = Login(instance=instance, generation=generation)
    with connect(profile, companion) as access:
        require(not access.synthetic, "registered_profile_required")
        access.profile.policy().check("events")
        with access.read(login) as view:
            require(view.actor in view.allowed and view.actor in view.data.contacts, "actor_unavailable")
            access.sources.manager.resolve(view.actor, "events", instance=instance, generation=generation)
        initialize(access.profile, login)
    return {"source": "registered", "desktop": True, "login": login.model_dump(), "native_send": False}


@companion.command("desk")
@profile_option
@executable_option
@click.argument("operation")
@_local
def desk_command(profile: Path, companion: Path | None, operation: str) -> dict:
    """Read a JSON argument object from stdin. See docs/DESKTOP.md for commands.

    Inspect status, dashboard, settings, decisions, recalls, payments and notices.
    Use review before confirm. Local observations never dispatch to an adapter.
    """
    from chatvault_mcp.desk.api import Local, connect
    from chatvault_mcp.privacy_scope import PrivacyMetadataError

    if companion is None:
        raise click.UsageError("Specify --companion.")
    args = _arguments()
    try:
        with connect(profile, companion) as access:
            return Local(access).run(operation, args)
    except (ValueError, TypeError, LookupError, OverflowError, RecursionError, PrivacyMetadataError):
        raise click.UsageError("Invalid or unavailable desktop request.") from None


@companion.command("desktop")
@click.option(
    "--profile",
    "profiles",
    type=click.Path(path_type=Path, file_okay=False),
    multiple=True,
    required=True,
    help="One to eight initialized profiles. Repeat for each separate login.",
)
@executable_option
@click.option(
    "--app", type=click.Path(path_type=Path, dir_okay=False), required=True, help="Trusted wechat-desk executable"
)
@click.option(
    "--verify-ui",
    type=click.Path(path_type=Path, file_okay=False),
    help="Render a demo-only check in a new private directory",
)
@click.option(
    "--allow-update-check",
    is_flag=True,
    help="Allow a manual GitHub release check from the window. No automatic network access.",
)
@_local
def desktop_window(
    profiles: tuple[Path, ...], companion: Path | None, app: Path, verify_ui: Path | None, allow_update_check: bool
) -> dict:
    """Open the independent macOS window. The owner and window use inherited pipes."""
    from chatvault_mcp.desk.window import launch

    if companion is None:
        raise click.UsageError("Specify --companion.")
    return launch(profiles, companion, app, verify_ui, online=allow_update_check)


@companion.command("window-status")
@click.option(
    "--app",
    required=True,
    type=click.Path(path_type=Path, dir_okay=False),
    help="Absolute path to a trusted wechat-desk with window observation support.",
)
@click.option("--stdio", is_flag=True, help="Serve only wechat_window_status over stdio.")
def window_status(app: Path, stdio: bool) -> None:
    """Observe signed Mac WeChat windows without opening a client, account or conversation."""
    import asyncio

    from chatvault_mcp.companion.window_status import Survey, serve

    try:
        observer = Survey(app)
        if stdio:
            asyncio.run(serve(observer))
        else:
            click.echo(json.dumps(observer.read(), indent=2))
    except ConnectionProblem as exc:
        raise click.ClickException(exc.code) from None
    except (OSError, ValueError):
        raise click.ClickException("desktop_unavailable") from None


@companion.command("init-session-source")
@click.option("--directory", required=True, type=click.Path(path_type=Path), help="New private reader directory.")
@click.pass_context
def init_session_source(ctx: click.Context, directory: Path) -> None:
    """Bind a new counts reader to one absolute db_storage path supplied on stdin."""
    from chatvault_mcp.companion.session_counts import SessionCounts, init_source
    from chatvault_mcp.maintenance.common import MaintenanceError

    if (ctx.obj or {}).get("config_file"):
        raise click.ClickException("ambiguous_source")
    try:
        if sys.stdin.isatty():
            value = click.prompt("Absolute db_storage path", hide_input=True, err=True)
        else:
            value = sys.stdin.buffer.read(8193).decode("utf-8").removesuffix("\n")
            if len(value.encode()) >= 8192 or "\n" in value or "\r" in value:
                raise click.ClickException("invalid_source")
        path = init_source(directory, Path(value))
        click.echo(json.dumps(SessionCounts(path).read(), indent=2))
    except (ConnectionProblem, MaintenanceError) as exc:
        raise click.ClickException(exc.code) from None
    except FileExistsError:
        raise click.ClickException("destination_exists") from None
    except (OSError, ValueError, RuntimeError):
        raise click.ClickException("source_unavailable") from None


@companion.command("session-counts")
@click.option(
    "--config", required=True, type=click.Path(path_type=Path), help="Private config with both absolute paths."
)
@click.option("--stdio", is_flag=True, help="Serve only wechat_session_counts over stdio.")
@click.pass_context
def session_counts(ctx: click.Context, config: Path, stdio: bool) -> None:
    """Read session and unread totals from one verified local sync output."""
    import asyncio

    from chatvault_mcp.companion.observation import serve_observation
    from chatvault_mcp.companion.session_counts import TOOL, SessionCounts
    from chatvault_mcp.maintenance.common import MaintenanceError

    if (ctx.obj or {}).get("config_file"):
        raise click.ClickException("ambiguous_source")
    try:
        observer = SessionCounts(config)
    except (ConnectionProblem, MaintenanceError) as exc:
        raise click.ClickException(exc.code) from None
    except (OSError, ValueError, RuntimeError):
        raise click.ClickException("snapshot_unavailable") from None
    if stdio:
        description = "Count sessions, unread sessions and unread messages in one local snapshot. No message content."
        asyncio.run(serve_observation(TOOL, description, observer.read))
    else:
        click.echo(json.dumps(observer.read(), indent=2))


@companion.command("visible-sessions")
@click.option("--config", required=True, type=click.Path(path_type=Path), help="Private pinned source config.")
@click.option(
    "--sample-fd", required=True, type=click.IntRange(min=3), help="Inherited pipe with one completed observation."
)
@click.option("--stdio", is_flag=True, help="Serve this sample only. Cannot request new observations.")
@click.pass_context
def visible_sessions(ctx: click.Context, config: Path, sample_fd: int, stdio: bool) -> None:
    """Read a trusted owner's visible list counts. Does not capture the screen."""
    import asyncio

    from chatvault_mcp.companion.observation import serve_observation
    from chatvault_mcp.companion.visible_sessions import TOOL, VisibleSessions
    from chatvault_mcp.maintenance.common import MaintenanceError

    if (ctx.obj or {}).get("config_file"):
        raise click.ClickException("ambiguous_source")
    try:
        observer = VisibleSessions(config, sample_fd)
    except (ConnectionProblem, MaintenanceError) as exc:
        raise click.ClickException(exc.code) from None
    except (OSError, ValueError, RuntimeError, OverflowError):
        raise click.ClickException("sample_unavailable") from None
    if stdio:
        description = "Read a single expiring observation of visible rows and red markers. Never infer account totals."
        asyncio.run(serve_observation(TOOL, description, observer.read))
    else:
        click.echo(json.dumps(observer.read(), indent=2))

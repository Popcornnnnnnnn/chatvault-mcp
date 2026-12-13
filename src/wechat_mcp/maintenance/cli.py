# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Project maintenance. All commands are local and non-mutating except an explicit refresh or cleanup."""

from __future__ import annotations

import json
import sys
from functools import wraps
from pathlib import Path

import click

from wechat_mcp.maintenance import cache, diagnostics, releases
from wechat_mcp.maintenance.common import MaintenanceError, document, require


def _input(limit: int) -> dict:
    return document(sys.stdin.buffer.read(limit + 1), limit)


def _command(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        try:
            result = fn(*args, **kwargs)
        except MaintenanceError as exc:
            raise click.ClickException(exc.code) from None
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            raise click.ClickException("maintenance_unavailable") from None
        click.echo(json.dumps({"schema": diagnostics.SCHEMA, **result}, indent=2))
        if kwargs.get("strict") and result.get("state") != "ready":
            raise click.exceptions.Exit(1)

    return run


@click.group()
def maintenance():
    """Inspect this project, check release metadata and review disposable caches."""


@maintenance.command()
@_command
def about():
    """Show project, package, platform and protocol versions as JSON."""
    return diagnostics.about()


@maintenance.command()
@click.option(
    "--profile", type=click.Path(path_type=Path, file_okay=False), help="Explicitly initialized desktop profile."
)
@click.option(
    "--companion", type=click.Path(path_type=Path, dir_okay=False), help="Absolute path to a trusted wechat-companion."
)
@click.option("--app", type=click.Path(path_type=Path, dir_okay=False), help="Absolute path to a trusted wechat-desk.")
@click.option("--strict", is_flag=True, help="Exit 1 on warnings or blocked checks.")
@_command
def diagnose(profile: Path | None, companion: Path | None, app: Path | None, strict: bool):
    """Check runtime and selected project components without starting a client."""
    return diagnostics.diagnose(profile=profile, companion=companion, app=app)


@maintenance.command("isolation")
@click.argument("left", type=click.Path(path_type=Path))
@click.argument("right", type=click.Path(path_type=Path))
@click.option("--strict", is_flag=True, help="Exit 1 if the configured storage locations overlap.")
@_command
def isolation(left: Path, right: Path, strict: bool):
    """Compare private config files on POSIX without opening their stores or starting a client."""
    from wechat_mcp.maintenance.isolation import compare_storage

    return compare_storage(left, right)


@maintenance.command()
@click.option("--github", is_flag=True, help="Explicitly check this project's public release metadata once.")
@click.option("--from-stdin", is_flag=True, help="Compare a supplied release JSON object offline without saving it.")
@_command
def updates(github: bool, from_stdin: bool):
    """Read the existing update cache by default. Never runs an installer."""
    if github and from_stdin:
        raise click.UsageError("Choose only one release source.")
    if from_stdin:
        return releases.check("supplied", release=_input(releases.MAX_RESPONSE))
    return releases.check("github" if github else "cache")


@maintenance.command("cache")
@_command
def inspect_cache():
    """List eligible release metadata and the generated Vision OCR helper."""
    return {"items": cache.inventory()}


@maintenance.command("preview")
@click.argument("kind", type=click.Choice(cache.KINDS))
@_command
def preview(kind: str):
    """Review one project cache. Save this JSON privately for up to 120 seconds."""
    return {"state": "previewed", "plan": cache.review(kind)}


@maintenance.command("clear")
@click.option("--confirm", is_flag=True, help="Approve the exact preview supplied on stdin.")
@_command
def clear(confirm: bool):
    """Remove only previously reviewed files after checking their identities again."""
    require(confirm, "confirmation_required")
    result = _input(4096)
    require(
        result.keys() == {"schema", "state", "plan"}
        and result["schema"] == diagnostics.SCHEMA
        and result["state"] == "previewed",
        "invalid_plan",
    )
    return cache.clear(result["plan"], approved=confirm)

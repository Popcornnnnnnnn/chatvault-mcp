# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Offline encrypted sync commands. Never load an account, print a path or accept secrets on argv."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import click

from chatvault_mcp.sync_e2e.crypto import DecryptionError, SyncError
from chatvault_mcp.sync_e2e.demo import run_demo
from chatvault_mcp.sync_e2e.relay import RelayError
from chatvault_mcp.sync_e2e.snapshot import DirectoryTransport, HttpSnapshotTransport, SnapshotClient


@click.group("e2e-sync")
@click.option(
    "--state-dir",
    type=Path,
    default="~/.local/share/chatvault-mcp/e2e/client",
    show_default=True,
    help="Private state for this client and vault.",
)
@click.option(
    "--relay",
    type=Path,
    default="~/.local/share/chatvault-mcp/e2e/relay",
    show_default=True,
    help="Directory shared by clients of one vault.",
)
@click.option(
    "--relay-url",
    default=None,
    help="HTTP(S) URL of one opaque snapshot object, used instead of --relay.",
)
@click.option("--passphrase-stdin", is_flag=True, help="Read one passphrase line from stdin instead of prompting.")
@click.pass_context
def e2e_sync(
    ctx: click.Context, state_dir: Path, relay: Path, relay_url: str | None, passphrase_stdin: bool,
) -> None:
    """Exchange encrypted export snapshots or run the offline delta demo."""
    ctx.obj = (state_dir, relay, relay_url, passphrase_stdin)


def _run(operation, *args: Path) -> None:
    state_dir, relay, relay_url, from_stdin = click.get_current_context().obj
    transport = None
    if relay_url is not None:
        try:
            transport = HttpSnapshotTransport(relay_url, token=os.environ.get("CHATVAULT_E2E_RELAY_TOKEN"))
        except ValueError:
            raise click.ClickException("Invalid relay URL. Use http or https.") from None
    if from_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = click.prompt(
            "Vault passphrase", hide_input=True, confirmation_prompt=operation is SnapshotClient.init
        )
    try:
        if transport is None:
            transport = DirectoryTransport(relay)
        client = SnapshotClient(state_dir, transport)
        status = operation(client, password, *args)
    except DecryptionError:
        raise click.ClickException("Authentication failed. Check passphrase, relay and client state.") from None
    except SyncError as exc:
        raise click.ClickException(str(exc)) from None
    except (OSError, ValueError, RuntimeError):
        raise click.ClickException("Snapshot I/O failed. Check paths, links, permissions and free space.") from None
    click.echo(json.dumps(asdict(status), sort_keys=True))


@e2e_sync.command()
def init() -> None:
    """Create a vault or join an existing one using the shared passphrase."""
    _run(SnapshotClient.init)


@e2e_sync.command()
@click.argument("source", type=Path)
def push(source: Path) -> None:
    """Publish all files under SOURCE. Use a static, reviewed export directory."""
    _run(SnapshotClient.push, source)


@e2e_sync.command()
@click.argument("source", type=Path)
def diff(source: Path) -> None:
    """Preview counts of files that push would add, change or remove without writing."""
    _run(SnapshotClient.diff, source)


@e2e_sync.command()
@click.argument("output", type=Path)
def pull(output: Path) -> None:
    """Restore into a new OUTPUT directory under an existing parent."""
    _run(SnapshotClient.pull, output)


@e2e_sync.command()
def status() -> None:
    """Authenticate the relay and compare the local and published versions."""
    _run(SnapshotClient.status)


@e2e_sync.command()
def demo() -> None:
    """Verify incremental sync on two temporary synthetic devices. Ignores snapshot options."""
    try:
        with TemporaryDirectory(prefix="chatvault-sync-") as root:
            report = run_demo(Path(root))
    except (SyncError, RelayError, OSError, ValueError, RuntimeError):
        raise click.ClickException("Offline sync demo failed verification.") from None
    click.echo(json.dumps(report, sort_keys=True))

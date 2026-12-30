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

"""Local, JSON-first workflow commands."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import click
from pydantic import ValidationError

from chatvault_mcp.config import WeChatConfigError
from chatvault_mcp.privacy import redact_data
from chatvault_mcp.workflow.adapters import AdapterError
from chatvault_mcp.workflow.ledger import LedgerError
from chatvault_mcp.workflow.policy import PolicyError
from chatvault_mcp.workflow.runner import workspace
from chatvault_mcp.workflow.sources import AdapterSpec, Event, Rule, Rules, db_events, file_events, load_rules


class WorkflowGroup(click.Group):
    def invoke(self, ctx):
        try:
            result = super().invoke(ctx)
        except (LedgerError, PolicyError, AdapterError) as exc:
            raise click.ClickException(str(exc)) from None
        except ValidationError as exc:
            # Avoid echoing input, paths and rule selectors from Pydantic diagnostics.
            first = exc.errors(include_input=False, include_context=False)[0]
            fields = {key for model in (Rules, Rule, AdapterSpec, Event) for key in model.model_fields}
            location = ".".join(str(k) for k in first["loc"] if isinstance(k, int) or k in fields)
            detail = first["type"]
            if exc.title == "Rules" and detail == "value_error":
                # Only our rule validators supply these static messages.
                detail = first["msg"]
            label = f"{exc.title}.{location}" if location else exc.title
            raise click.ClickException(f"Invalid {label} ({detail}). Check workflow input.") from None
        except (ValueError, OverflowError, RecursionError, WeChatConfigError):
            raise click.ClickException("Invalid workflow input, configuration or ledger.") from None
        except (OSError, sqlite3.Error) as exc:
            message = f"Workflow I/O failed ({type(exc).__name__}). Check paths and permissions."
            raise click.ClickException(message) from None
        click.echo(json.dumps(redact_data(result), ensure_ascii=False, indent=2))
        return result


@click.group(cls=WorkflowGroup)
@click.option("--rules", type=click.Path(path_type=Path, dir_okay=False), required=True, help="Workflow rules JSON.")
@click.option(
    "--workspace",
    "directory",
    type=click.Path(path_type=Path, file_okay=False),
    help="Dedicated private directory. Defaults to .chatvault-workflow beside the rules.",
)
@click.pass_context
def workflow(ctx: click.Context, rules: Path, directory: Path | None):
    """Review and explicitly approve local workflow exports. All results are JSON."""
    ctx.obj = (directory or rules.parent / ".chatvault-workflow", load_rules(rules))


@workflow.command()
@click.option("--input", "source", type=click.Path(path_type=Path, dir_okay=False), help="JSON or JSONL events.")
@click.option("--db-dir", type=click.Path(path_type=Path, file_okay=False, exists=True), help="Decrypted archive.")
@click.option("--since", type=click.IntRange(min=0), help="Inclusive Unix seconds, required with --db-dir.")
@click.option("--until", type=click.IntRange(min=0), help="Inclusive Unix seconds for --db-dir.")
@click.option("--dry-run", is_flag=True, help="Preview evaluation without saving a ledger.")
@click.pass_context
def evaluate(ctx, source, db_dir, since, until, dry_run):
    """Create proposals without executing them."""
    if (source is None) == (db_dir is None):
        raise click.UsageError("Choose exactly one of --input or --db-dir.")
    if source is not None:
        if since is not None or until is not None:
            raise click.UsageError("Time bounds apply only to --db-dir.")
        events = file_events(source)
    else:
        if since is None or (until is not None and until < since):
            raise click.UsageError("Specify --since and an optional --until at or after it.")
        events = db_events(ctx.obj[1], db_dir, ctx.find_root().obj["config_file"], since, until)
    with workspace(*ctx.obj, write=not dry_run) as runner:
        return {"dry_run": dry_run, **runner.evaluate(events)}


@workflow.command("list")
@click.pass_obj
def list_proposals(options):
    """List proposals, including notices and closed decisions."""
    with workspace(*options, write=False) as runner:
        return {"proposals": [runner.summary(r) for r in runner.by_id.values()]}


@workflow.command()
@click.option(
    "--limit",
    type=click.IntRange(1, 100),
    default=20,
    show_default=True,
    help="Maximum pending proposals to review.",
)
@click.pass_obj
def review(options, limit):
    """Review pending changes, freshness and conflicts without writing."""
    with workspace(*options, write=False) as runner:
        return runner.review(limit=limit)


@workflow.command()
@click.argument("proposal_id")
@click.pass_obj
def show(options, proposal_id):
    """Show the exact diff, evidence hashes and audit trail."""
    with workspace(*options, write=False) as runner:
        return runner.show(proposal_id)


@workflow.command("dry-run")
@click.argument("proposal_id")
@click.pass_obj
def dry_run_proposal(options, proposal_id):
    """Check the proposal and preview its export row without writing."""
    with workspace(*options, write=False) as runner:
        return runner.execute(proposal_id, dry_run=True)


@workflow.command()
@click.argument("proposal_id")
@click.option("--approver", required=True, help="An allowed reviewer name.")
@click.pass_obj
def approve(options, proposal_id, approver):
    """Approve a specific proposal without executing it."""
    with workspace(*options, write=True) as runner:
        return runner.decide(proposal_id, approver, reject=False)


@workflow.command()
@click.argument("proposal_id")
@click.option("--approver", required=True, help="An allowed reviewer name.")
@click.pass_obj
def reject(options, proposal_id, approver):
    """Close a pending or approved proposal without executing it."""
    with workspace(*options, write=True) as runner:
        return runner.decide(proposal_id, approver, reject=True)


@workflow.command()
@click.argument("proposal_id")
@click.pass_obj
def compensate(options, proposal_id):
    """Propose reversing an applied export. Requires separate approval and execution."""
    with workspace(*options, write=True) as runner:
        return runner.compensate(proposal_id)


@workflow.command()
@click.argument("proposal_id")
@click.pass_obj
def execute(options, proposal_id):
    """Publish one approved proposal or resume an interrupted export."""
    with workspace(*options, write=True) as runner:
        return runner.execute(proposal_id, dry_run=False)

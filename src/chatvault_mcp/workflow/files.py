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

"""Local, append-equivalent exports with exact pre/post image checks."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from chatvault_mcp.private_files import private_output, reject_path_symlinks
from chatvault_mcp.workflow.adapters import AdapterError, ConflictError, ResourceState, WorkflowAdapter
from chatvault_mcp.workflow.model import ActionProposal, Precondition


class StaleProposal(ConflictError):
    """The target row no longer matches the reviewed snapshot."""


class FileAdapter(WorkflowAdapter):
    def __init__(
        self,
        name: str,
        path: Path,
        initial: dict[str, dict],
        history: list[ActionProposal],
    ):
        self.name = name
        self.path = path
        self.fields = sorted({key for row in initial.values() for key in row})
        self.resources = {target: ResourceState(1, row) for target, row in initial.items()}
        self.rows = []
        for proposal in history:
            self.rows.append(self.row(proposal))
            self.resources[proposal.target] = ResourceState(
                proposal.preconditions.expected_revision + 1,
                proposal.post_state,
            )

    def read(self, resource: str) -> ResourceState:
        return self.resources[resource]

    @staticmethod
    def row(proposal: ActionProposal) -> dict[str, Any]:
        return {
            "proposal_id": proposal.proposal_id,
            "target": proposal.target,
            "revision": proposal.preconditions.expected_revision + 1,
            **proposal.post_state,
        }

    def _render(self, rows: list[dict]) -> bytes:
        if self.path.suffix == ".jsonl":
            return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows).encode()
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=["proposal_id", "target", "revision", *self.fields])
        writer.writeheader()
        writer.writerows(rows)
        return buffer.getvalue().encode()

    def check(self, proposal: ActionProposal, *, recovering: bool) -> None:
        current = self.read(proposal.target)
        if current.revision != proposal.preconditions.expected_revision or current.fields != proposal.pre_state:
            raise StaleProposal("stale proposal")
        self._needs_write(self.row(proposal), recovering=recovering)

    def _needs_write(self, row: dict, *, recovering: bool) -> bool:
        reject_path_symlinks(self.path)
        if not self.path.exists():
            if self.rows:
                raise ConflictError("previous export missing")
            return True
        if not self.path.is_file():
            raise ConflictError("expected a regular export file")
        existing = self.path.read_bytes()
        if recovering and existing == self._render([*self.rows, row]):
            return False
        if not self.rows or existing != self._render(self.rows):
            raise ConflictError("export differs from ledger")
        return True

    def apply(
        self,
        resource: str,
        *,
        preconditions: Precondition,
        post_state: dict[str, Any],
        idempotency_key: str,
    ) -> None:
        current = self.read(resource)
        if current.revision != preconditions.expected_revision or any(
            current.fields.get(key) != value for key, value in preconditions.expected_fields.items()
        ):
            raise StaleProposal("stale proposal")
        row = {"proposal_id": idempotency_key, "target": resource, "revision": current.revision + 1, **post_state}
        if self._needs_write(row, recovering=True):
            with private_output(self.path, replace=bool(self.rows)) as output:
                output.write(self._render([*self.rows, row]))
        self.rows.append(row)
        self.resources[resource] = ResourceState(current.revision + 1, post_state)

    def rollback(self, *args, **kwargs) -> None:
        raise AdapterError("exports do not support rollback")

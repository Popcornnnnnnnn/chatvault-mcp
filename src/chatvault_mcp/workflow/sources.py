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

"""Strict workflow rules and local event sources."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from chatvault_mcp.config import load_send_config_fallback
from chatvault_mcp.privacy import PrivacyPolicy, redact_sensitive
from chatvault_mcp.privacy_scope import SessionMetaIndex, is_session_excluded
from chatvault_mcp.workflow.ledger import LedgerError
from chatvault_mcp.workflow.parser import WorkflowMessage
from chatvault_mcp.workflow.policy import default_field_rules


def digest(*parts: object) -> str:
    data = json.dumps(parts, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_min_length=1, allow_inf_nan=False)


class Event(StrictModel):
    message_id: str
    session: str
    sender: str
    text: str
    timestamp: int = Field(default=0, ge=0)

    def message(self, target: str) -> WorkflowMessage:
        return WorkflowMessage(
            message_id=digest(target, self.session, self.message_id),
            session=digest(self.session),
            sender=digest(self.sender),
            text=self.text,
            timestamp=self.timestamp,
        )


class Rule(StrictModel):
    adapter: str
    target: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}$")
    session: str
    sender: str
    contains: str | None = None
    initial: dict[str, int | float | str] = Field(min_length=1)
    yesterday_quantity: int | None = Field(default=None, ge=1, le=1_000_000)

    def matches(self, event: Event) -> bool:
        return (
            event.session == self.session
            and event.sender == self.sender
            and (self.contains is None or self.contains in event.text)
        )

    @model_validator(mode="after")
    def validate_initial(self) -> Rule:
        fields = default_field_rules()
        for key, value in self.initial.items():
            if key not in fields or fields[key].problem(value):
                raise ValueError("invalid initial order field")
            if isinstance(value, str) and (
                value.lstrip().startswith(("=", "+", "-", "@")) or value != redact_sensitive(value)
            ):
                raise ValueError("invalid initial text")
        if "quantity" not in self.initial:
            raise ValueError("initial quantity required")
        return self


class AdapterSpec(StrictModel):
    type: Literal["csv", "jsonl"]


class Rules(StrictModel):
    approvers: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]] = Field(min_length=1)
    min_confidence: float = Field(default=0.6, ge=0, le=1)
    adapters: dict[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")], AdapterSpec] = Field(min_length=1)
    rules: list[Rule] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_routes(self) -> Rules:
        if any(
            value != redact_sensitive(value)
            for value in (
                *self.approvers,
                *self.adapters,
                *(rule.target for rule in self.rules),
            )
        ):
            raise ValueError("use public labels for approvers, adapters and targets")
        if len({rule.target for rule in self.rules}) != len(self.rules):
            raise ValueError("duplicate target")
        if any(rule.adapter not in self.adapters for rule in self.rules):
            raise ValueError("unknown adapter")
        return self


def _unique(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def load_rules(path: Path) -> Rules:
    return Rules.model_validate(json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique))


def file_events(path: Path) -> Iterator[Event]:
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text, object_pairs_hook=_unique)
    except json.JSONDecodeError:
        for line in text.splitlines():
            if line.strip():
                yield Event.model_validate(json.loads(line, object_pairs_hook=_unique))
    else:
        for item in data if isinstance(data, list) else [data]:
            yield Event.model_validate(item)


def db_events(
    rules: Rules,
    db_dir: Path,
    config: str | None,
    since: int,
    until: int | None,
) -> Iterator[Event]:
    """Read only text messages from explicitly routed sessions, with ChatVault hide-lists."""
    from chatvault_mcp.db.reader import HistoryReader

    policy = PrivacyPolicy.from_env_and_config(load_send_config_fallback(config))
    with HistoryReader(db_dir) as reader:
        if not reader.shards.inventory_complete():
            raise LedgerError("Decrypted message archive is missing or incomplete.")
        meta = SessionMetaIndex.build(reader, policy=policy)
        for session in sorted({rule.session for rule in rules.rules}):
            if is_session_excluded(policy, session, meta):
                continue
            page = reader.get_messages(
                session,
                type_=1,
                since_time=since,
                until_time=until,
                limit=1000,
                order="asc",
            )
            if page["total"] > len(page["messages"]):
                raise LedgerError("More than 1000 messages in a session. Narrow --since and --until.")
            for msg in page["messages"]:
                if not policy.is_empty:
                    msg = policy.filter_message(
                        msg,
                        session=session,
                        session_meta_map=meta.meta_map,
                        _name_index=meta.name_index,
                    )
                if not msg or not msg.get("content") or not msg.get("sender_wxid"):
                    continue
                # Prefer stable local identity across server acknowledgements.
                if msg.get("local_id"):
                    ref = f"local:{msg['shard']}:{msg['local_id']}:{msg['create_time']}"
                elif msg.get("server_id"):
                    ref = f"server:{msg['server_id']}"
                else:
                    continue
                yield Event(
                    message_id=ref,
                    session=session,
                    sender=msg["sender_wxid"],
                    text=msg["content"],
                    timestamp=msg["create_time"],
                )

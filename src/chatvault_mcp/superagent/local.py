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

"""Offline message triage. Only metadata from accepted alerts reaches SQLite or the sink."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import fields
import hashlib
from pathlib import Path
import sqlite3
from typing import Callable, Iterator, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from chatvault_mcp.privacy import PrivacyPolicy, strip_invisible_controls
from chatvault_mcp.private_files import prepare_private_database
from chatvault_mcp.superagent.events import _clean_identifier, generate_message_events
from chatvault_mcp.superagent.firewall import AttentionFirewall, AttentionPolicy
from chatvault_mcp.superagent.triage import Tier0Rules, TriageEngine

ALERT_SCHEMA = "chatvault.superagent.alert.v1"
_RETENTION = 86400


class Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    self_id: str = ""
    self_names: list[str] = []
    min_priority: Literal["P0", "P1", "P2", "P3"] = "P2"
    cooldown_seconds: int = Field(default=60, ge=0, le=_RETENTION)
    max_per_minute: int = Field(default=10, ge=1, le=600)
    tier0: dict = {}
    attention: dict = {}

    @field_validator("tier0", "attention")
    @classmethod
    def validate_policy(cls, value, info):
        # The spike's Python constructors coerce values such as bool("false").
        # Check JSON types before passing options through to their range checks.
        policy = Tier0Rules if info.field_name == "tier0" else AttentionPolicy
        defaults = {f.name: f.default for f in fields(policy)}
        for name, item in value.items():
            if name not in defaults:
                raise ValueError("Unknown policy option")
            default = defaults[name]
            if isinstance(default, tuple):
                if not isinstance(item, list) or not all(isinstance(s, str) and s.strip() for s in item):
                    raise ValueError("Expected an array of non-empty strings")
            elif default is None:
                if not isinstance(item, str):
                    raise ValueError("Expected HH:MM")
            elif type(item) is not type(default):
                raise ValueError("Invalid policy option type")
        if policy is AttentionPolicy and abs(value.get("utc_offset_minutes", 0)) > 14 * 60:
            raise ValueError("UTC offset must be within 14 hours")
        policy(**value)
        return value


class _Message(BaseModel):
    """Allow only message fields, including the two aliases in trigger archives."""

    model_config = ConfigDict(strict=True, extra="ignore", hide_input_in_errors=True)

    session: str = Field(min_length=1, max_length=200)
    create_time: int = Field(validation_alias=AliasChoices("create_time", "timestamp"), gt=0, le=253402300799)
    content: str = Field(validation_alias=AliasChoices("content", "preview"))
    session_display_name: str = ""
    sender: str = ""
    sender_wxid: str = Field(default="", max_length=200)
    server_id: int = 0
    local_id: int = Field(default=0, ge=0)
    shard: str = Field(default="", max_length=64)
    type: int = Field(default=1, gt=0)
    source: str = ""

    @field_validator("sender", "session_display_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        return strip_invisible_controls(value)

    @field_validator("session", "sender_wxid", "shard")
    @classmethod
    def canonical_id(cls, value: str) -> str:
        if value != _clean_identifier(value):
            raise ValueError("Invalid identifier")
        return value


@contextmanager
def alert_history(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    if path is not None:
        path = path.absolute()
        prepare_private_database(path)
    with closing(sqlite3.connect(path or ":memory:")) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and tables != {"alerts_v1"}:
                raise ValueError("Expected a dedicated triage database")
            db.execute("CREATE TABLE IF NOT EXISTS alerts_v1 (id TEXT PRIMARY KEY, chat TEXT, at INTEGER)")
            db.execute("CREATE INDEX IF NOT EXISTS by_chat ON alerts_v1(chat, at)")
            db.execute("CREATE INDEX IF NOT EXISTS by_time ON alerts_v1(at)")
        yield db


class LocalTriage:
    def __init__(self, settings: Settings, privacy: PrivacyPolicy, history: sqlite3.Connection):
        if privacy.excluded_tags:
            raise ValueError("JSONL has no authoritative tag metadata")
        self.settings = settings
        self.privacy = privacy
        self.history = history
        self.engine = TriageEngine(Tier0Rules(**settings.tier0))
        self.firewall = AttentionFirewall(AttentionPolicy(**settings.attention))

    def process(self, row: dict, emit: Callable[[dict], None]) -> str:
        """Process a single row and commit the limit counters only after successful output."""
        msg = _Message.model_validate(row).model_dump()
        visible = self.privacy.filter_message(msg)
        if visible is None:
            return "excluded"
        events = generate_message_events(
            visible,
            self_wxid=self.settings.self_id,
            self_names=self.settings.self_names,
            spotlight_mode="envelope",
        )
        if not events:
            return "self"
        # One message can also produce a question or file. Prefer specific events on ties.
        event, result = min(
            ((e, self.engine.evaluate(e)) for e in reversed(events)),
            key=lambda pair: (pair[1].priority, -pair[1].score),
        )
        if result.suppressed or result.priority > self.settings.min_priority:
            return "filtered"
        at = event["occurred_at"]
        digest = self.firewall.evaluate([(event, result)], now=at)
        chat = hashlib.blake2b(event["session"].encode(), digest_size=16).hexdigest()
        alert = {
            "schema": ALERT_SCHEMA,
            "alert_id": events[0]["event_id"],
            "session_ref": chat,
            "occurred_at": at,
            "event_type": result.event_type,
            "priority": result.priority,
            "score": result.score,
            "reasons": list(dict.fromkeys(reason.split(":", 1)[0] for reason in result.reasons)),
            "mode": digest["mode"],
            "route": "interrupt" if digest["interrupts"] else "digest",
            "notification_sent": False,
        }
        return self._deliver(alert, emit)

    def _deliver(self, alert: dict, emit: Callable[[dict], None]) -> str:
        at = alert["occurred_at"]
        chat = alert["session_ref"]
        with self.history as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM alerts_v1 WHERE id=?", (alert["alert_id"],)).fetchone():
                return "duplicate"
            # Watch archives interleave chats. Check both sides of a late arrival so
            # replay cannot revive a previously throttled row after the clock advances.
            now = max(at, db.execute("SELECT MAX(at) FROM alerts_v1").fetchone()[0] or 0)
            if at <= now - _RETENTION:
                return "expired"
            cooldown = self.settings.cooldown_seconds
            if db.execute(
                "SELECT 1 FROM alerts_v1 WHERE chat=? AND at>? AND at<?",
                (chat, at - cooldown, at + cooldown),
            ).fetchone():
                return "cooldown"
            recent = db.execute("SELECT COUNT(*) FROM alerts_v1 WHERE at>? AND at<?", (at - 60, at + 60)).fetchone()[0]
            if recent >= self.settings.max_per_minute:
                return "rate_limited"
            db.execute("DELETE FROM alerts_v1 WHERE at<=?", (now - 2 * _RETENTION,))
            db.execute("INSERT INTO alerts_v1 VALUES (?,?,?)", (alert["alert_id"], chat, at))
            emit(alert)
        return "emitted"

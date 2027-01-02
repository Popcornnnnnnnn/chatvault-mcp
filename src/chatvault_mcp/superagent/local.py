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

"""Local message triage. Alert outputs contain metadata only."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import fields
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Callable, Iterator, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from chatvault_mcp.privacy import PrivacyPolicy, strip_invisible_controls
from chatvault_mcp.privacy_scope import SessionMetaIndex
from chatvault_mcp.private_files import prepare_private_database
from chatvault_mcp.superagent.events import _clean_identifier, generate_message_events
from chatvault_mcp.superagent.firewall import AttentionFirewall, AttentionPolicy
from chatvault_mcp.superagent.triage import Tier0Rules, TriageEngine

ALERT_SCHEMA = "chatvault.superagent.alert.v1"
ALERT_DIGEST_SCHEMA = "chatvault.superagent.alert_digest.v1"
_RETENTION = 86400
MAX_DIGEST_GROUPS = 100
MAX_DIGEST_ALERTS = 10_000


class NotificationPolicy(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    routes: list[Literal["interrupt", "digest"]] = Field(default_factory=lambda: ["interrupt"])
    retry_seconds: int = Field(default=30, ge=5, le=3600)
    max_attempts: int = Field(default=3, ge=1, le=10)
    digest_times: list[str] = Field(default_factory=list)
    utc_offset_minutes: int = Field(default=0, ge=-14 * 60, le=14 * 60)

    @field_validator("routes")
    @classmethod
    def unique_routes(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate notification route")
        return value

    @field_validator("digest_times")
    @classmethod
    def valid_digest_times(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate digest time")
        for item in value:
            if (
                len(item) != 5
                or item[2] != ":"
                or not item[:2].isascii()
                or not item[:2].isdigit()
                or not item[3:].isascii()
                or not item[3:].isdigit()
                or int(item[:2]) > 23
                or int(item[3:]) > 59
            ):
                raise ValueError("Digest time must be HH:MM")
        return sorted(value)


def next_digest_slot(at: int, times: list[str], offset_minutes: int = 0) -> int:
    """Return the first scheduled local minute strictly after ``at``."""
    if not times:
        return 0
    local = int(at) + offset_minutes * 60
    day, second = divmod(local, 86400)
    ordered = sorted(times)
    for item in ordered:
        slot = day * 86400 + (int(item[:2]) * 60 + int(item[3:])) * 60
        if slot > local:
            return slot - offset_minutes * 60
    first = ordered[0]
    next_day = day + 1
    return next_day * 86400 + (int(first[:2]) * 60 + int(first[3:])) * 60 - offset_minutes * 60


class Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    self_id: str = ""
    self_names: list[str] = []
    min_priority: Literal["P0", "P1", "P2", "P3"] = "P2"
    cooldown_seconds: int = Field(default=60, ge=0, le=_RETENTION)
    max_per_minute: int = Field(default=10, ge=1, le=600)
    tier0: dict = {}
    attention: dict = {}
    notify: NotificationPolicy = Field(default_factory=NotificationPolicy)

    @classmethod
    def from_file(cls, path: Path) -> Settings:
        from chatvault_mcp.maintenance.common import document

        with path.expanduser().open("rb") as source:
            return cls.model_validate(document(source.read(65537)))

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
def alert_history(path: Path | None = None, *, watch: bool = False) -> Iterator[sqlite3.Connection]:
    if path is not None:
        path = path.absolute()
        prepare_private_database(path)
    with closing(sqlite3.connect(path or ":memory:")) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            expected = {"alerts_v1", "watch_offsets"} if watch else {"alerts_v1"}
            allowed = expected | ({"notifications_v1"} if watch else set())
            if tables and not expected <= tables <= allowed:
                raise ValueError("Expected a dedicated triage database")
            if watch:
                db.execute("CREATE TABLE IF NOT EXISTS watch_offsets (stream TEXT PRIMARY KEY, position INTEGER)")
                db.execute("CREATE TABLE IF NOT EXISTS alerts_v1 (id TEXT PRIMARY KEY, chat TEXT, at INTEGER, summary TEXT)")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS notifications_v1 ("
                    "alert_id TEXT PRIMARY KEY, route TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                    "status TEXT NOT NULL DEFAULT 'pending', next_attempt_at INTEGER NOT NULL DEFAULT 0, "
                    "last_outcome TEXT, digest_slot_at INTEGER NOT NULL DEFAULT 0)"
                )
                columns = {row[1] for row in db.execute("PRAGMA table_info(notifications_v1)")}
                if "digest_slot_at" not in columns:
                    db.execute("ALTER TABLE notifications_v1 ADD COLUMN digest_slot_at INTEGER NOT NULL DEFAULT 0")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS notifications_due "
                    "ON notifications_v1(status, next_attempt_at)"
                )
            else:
                db.execute("CREATE TABLE IF NOT EXISTS alerts_v1 (id TEXT PRIMARY KEY, chat TEXT, at INTEGER)")
            db.execute("CREATE INDEX IF NOT EXISTS by_chat ON alerts_v1(chat, at)")
            db.execute("CREATE INDEX IF NOT EXISTS by_time ON alerts_v1(at)")
        yield db


class DigestLimitError(Exception):
    """The bounded batch digest cannot accept more alerts or conversations."""


class BatchDigest:
    """Collapse digest-routed alerts per opaque session without retaining message data."""

    def __init__(self) -> None:
        self._total = 0
        self._groups: dict[str, list[int]] = {}

    def add(self, alert: dict) -> None:
        if self._total >= MAX_DIGEST_ALERTS:
            raise DigestLimitError(f"Batch digest supports at most {MAX_DIGEST_ALERTS} alerts.")
        session_ref = alert["session_ref"]
        at = int(alert["occurred_at"])
        group = self._groups.get(session_ref)
        if group is None:
            if len(self._groups) >= MAX_DIGEST_GROUPS:
                raise DigestLimitError(
                    f"Batch digest supports at most {MAX_DIGEST_GROUPS} conversations."
                )
            self._groups[session_ref] = [1, at, at]
        else:
            group[0] += 1
            group[1] = min(group[1], at)
            group[2] = max(group[2], at)
        self._total += 1

    def entries(self) -> list[dict]:
        ordered = sorted(self._groups.items(), key=lambda item: (item[1][1], item[0]))
        return [
            {
                "schema": ALERT_DIGEST_SCHEMA,
                "session_ref": session_ref,
                "count": count,
                "first_occurred_at": first_at,
                "last_occurred_at": last_at,
                "span_seconds": last_at - first_at,
                "route": "digest",
                "notification_sent": False,
            }
            for session_ref, (count, first_at, last_at) in ordered
        ]


class LocalTriage:
    def __init__(
        self, settings: Settings, privacy: PrivacyPolicy, history: sqlite3.Connection,
        *, metadata: SessionMetaIndex | None = None, notify_now: int | None = None,
    ):
        if privacy.excluded_tags and metadata is None:
            raise ValueError("JSONL has no authoritative tag metadata")
        self.metadata = metadata
        self.settings = settings
        self.privacy = privacy
        self.history = history
        self.notify_now = notify_now
        self.engine = TriageEngine(Tier0Rules(**settings.tier0))
        self.firewall = AttentionFirewall(AttentionPolicy(**settings.attention))

    def process(self, row: dict, emit: Callable[[dict], None]) -> str:
        """Process a single row and commit the limit counters only after successful output."""
        msg = _Message.model_validate(row).model_dump()
        alert = self.classify(msg)
        if isinstance(alert, str):
            return alert
        with self.history as db:
            db.execute("BEGIN IMMEDIATE")
            status = self.record(alert)
            if status == "emitted":
                emit(alert)
            return status

    def classify(self, msg: dict) -> dict | str:
        """Filter the full source row before generating events or storing any alert."""
        meta = self.metadata
        visible = self.privacy.filter_message(
            msg, session_meta_map=meta.meta_map if meta else None, _name_index=meta.name_index if meta else None,
        )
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
        return {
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

    def record(self, alert: dict, *, archive: bool = False) -> str:
        """Reserve budget inside the caller's transaction. Watch summaries also serve as durable IDs."""
        db = self.history
        at = alert["occurred_at"]
        chat = alert["session_ref"]
        if db.execute("SELECT 1 FROM alerts_v1 WHERE id=?", (alert["alert_id"],)).fetchone():
            return "duplicate"
        if not archive:
            now = max(at, db.execute("SELECT MAX(at) FROM alerts_v1").fetchone()[0] or 0)
            if at <= now - _RETENTION:
                return "expired"
        # Check both sides of a late arrival, even across restarts.
        cooldown = self.settings.cooldown_seconds
        if db.execute(
            "SELECT 1 FROM alerts_v1 WHERE chat=? AND at>? AND at<?",
            (chat, at - cooldown, at + cooldown),
        ).fetchone():
            return "cooldown"
        recent = db.execute("SELECT COUNT(*) FROM alerts_v1 WHERE at>? AND at<?", (at - 60, at + 60)).fetchone()[0]
        if recent >= self.settings.max_per_minute:
            return "rate_limited"
        if archive:
            db.execute("INSERT INTO alerts_v1 VALUES (?,?,?,?)", (alert["alert_id"], chat, at, json.dumps(alert)))
            if (
                self.settings.notify.enabled
                and alert["route"] in self.settings.notify.routes
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notifications_v1'"
                ).fetchone()
            ):
                next_attempt = 0
                digest_slot = 0
                if alert["route"] == "digest" and self.settings.notify.digest_times:
                    scheduled_from = at if self.notify_now is None else self.notify_now
                    next_attempt = next_digest_slot(
                        scheduled_from, self.settings.notify.digest_times, self.settings.notify.utc_offset_minutes,
                    )
                    digest_slot = next_attempt
                db.execute(
                    "INSERT OR IGNORE INTO notifications_v1(alert_id, route, next_attempt_at, digest_slot_at) "
                    "VALUES (?,?,?,?)",
                    (alert["alert_id"], alert["route"], next_attempt, digest_slot),
                )
        else:
            db.execute("DELETE FROM alerts_v1 WHERE at<=?", (now - 2 * _RETENTION,))
            db.execute("INSERT INTO alerts_v1 VALUES (?,?,?)", (alert["alert_id"], chat, at))
        return "emitted"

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

"""Opt-in local triage of appended rows in synced message shards."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time
from typing import Callable

from chatvault_mcp.config import Config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.platform.notifier import send_notification
from chatvault_mcp.privacy_scope import PolicyProvider, PrivacyMetadataError, SessionMetaIndex, is_session_excluded
from chatvault_mcp.superagent.local import LocalTriage, Settings, alert_history


class WatchTriage:
    def __init__(self, config: Config, rules: Path):
        self.settings = Settings.from_file(rules)
        if not self.settings.self_id:
            self.settings.self_id = config.wxid
        self.policy = PolicyProvider(config)
        self.directory = config.decrypted_dir
        scope = "\0".join((config.wxid, str(config.db_dir.resolve()), str(self.directory.resolve())))
        key = hashlib.blake2b(scope.encode(), digest_size=16).hexdigest()
        self.path = config.runtime_dir / "superagent" / f"{key}.sqlite"

    def alerts(self, limit: int = 50) -> list[dict]:
        """Read recent archived alerts without creating or changing the watch database."""
        if not 1 <= limit <= 500:
            raise ValueError("Limit must be between 1 and 500.")
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(
                "SELECT summary FROM alerts_v1 ORDER BY at DESC, id DESC LIMIT ?", (limit,),
            ).fetchall()
        alerts = []
        for (raw,) in rows:
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get("schema") != "chatvault.superagent.alert.v1":
                raise ValueError("Invalid triage state.")
            alerts.append(value)
        return alerts

    def notify_once(
        self, *, now: int | None = None, notifier: Callable[..., str] | None = None,
    ) -> Counter[str]:
        """Deliver pending metadata-only alerts with durable retry and no duplicate sends."""
        policy = self.settings.notify
        counts: Counter[str] = Counter()
        if not policy.enabled or not self.path.exists():
            return counts
        current = int(time.time()) if now is None else int(now)
        send = notifier or send_notification
        with alert_history(self.path, watch=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT n.alert_id,n.attempts,n.route,n.next_attempt_at,n.digest_slot_at,a.summary "
                "FROM notifications_v1 n JOIN alerts_v1 a ON a.id=n.alert_id "
                "WHERE n.status='pending' AND n.attempts < ? AND n.next_attempt_at <= ? "
                "ORDER BY a.at, n.alert_id",
                (policy.max_attempts, current),
            ).fetchall()
            batches: list[tuple[str, int, list[tuple]]] = []
            digest_groups: dict[int, list[tuple]] = {}
            for row in rows:
                _alert_id, _attempts, route, next_attempt_at, digest_slot_at, _raw = row
                if route == "digest" and int(digest_slot_at) > 0:
                    slot = int(digest_slot_at)
                    group = digest_groups.get(slot)
                    if group is None:
                        group = []
                        digest_groups[slot] = group
                        batches.append(("digest", slot, group))
                    group.append(row)
                else:
                    batches.append(("single", 0, [row]))

            def finish(alert_id: str, summary: str, attempts: int, outcome: str, success: bool) -> None:
                attempts += 1
                if success:
                    try:
                        alert = json.loads(summary)
                        alert["notification_sent"] = True
                        db.execute("UPDATE alerts_v1 SET summary=? WHERE id=?", (json.dumps(alert), alert_id))
                    except Exception as exc:
                        raise RuntimeError("Cannot mark notification state") from exc
                    db.execute(
                        "UPDATE notifications_v1 SET attempts=?,status='sent',last_outcome=? WHERE alert_id=?",
                        (attempts, str(outcome)[:64], alert_id),
                    )
                    counts["sent"] += 1
                elif attempts >= policy.max_attempts:
                    db.execute(
                        "UPDATE notifications_v1 SET attempts=?,status='abandoned',last_outcome=?,next_attempt_at=0 "
                        "WHERE alert_id=?",
                        (attempts, str(outcome)[:64], alert_id),
                    )
                    counts["abandoned"] += 1
                else:
                    db.execute(
                        "UPDATE notifications_v1 SET attempts=?,status='pending',last_outcome=?,next_attempt_at=? "
                        "WHERE alert_id=?",
                        (attempts, str(outcome)[:64], current + policy.retry_seconds, alert_id),
                    )
                    counts["retry"] += 1

            for kind, _slot, group in batches:
                if kind == "digest":
                    outcome = ""
                    alerts: list[dict] = []
                    summaries = [(row[0], row[5], row[1]) for row in group]
                    try:
                        for _alert_id, _attempts, _route, _next, _slot, raw in group:
                            alert = json.loads(raw)
                            if not isinstance(alert, dict) or alert.get("schema") != "chatvault.superagent.alert.v1":
                                raise ValueError("Invalid triage state.")
                            alerts.append(alert)
                        sessions = {str(alert.get("session_ref") or "") for alert in alerts}
                        outcome = send(
                            title=f"ChatVault · digest ({len(group)})",
                            message=f"{len(group)} alerts · {len(sessions)} conversations",
                            subtitle="scheduled digest",
                            platform=sys.platform,
                        )
                    except Exception:
                        outcome = "notify_error"
                    success = isinstance(outcome, str) and outcome.startswith("notified_")
                    for alert_id, raw, attempts in summaries:
                        finish(alert_id, raw, attempts, outcome, success)
                    continue
                for alert_id, attempts, _route, _next, _slot, raw in group:
                    try:
                        alert = json.loads(raw)
                        if not isinstance(alert, dict) or alert.get("schema") != "chatvault.superagent.alert.v1":
                            raise ValueError("Invalid triage state.")
                        priority = str(alert.get("priority") or "P2")[:8]
                        event_type = str(alert.get("event_type") or "message")[:60]
                        route = str(alert.get("route") or "digest")[:16]
                        reference = str(alert.get("session_ref") or "")[:8]
                        reasons = [str(reason)[:40] for reason in alert.get("reasons", [])[:2]]
                        detail = " · ".join(part for part in (route, reference, ", ".join(reasons)) if part)
                        outcome = send(
                            title=f"ChatVault · {priority}", message=detail, subtitle=event_type,
                            platform=sys.platform,
                        )
                    except Exception:
                        outcome = "notify_error"
                    success = isinstance(outcome, str) and outcome.startswith("notified_")
                    finish(alert_id, raw, attempts, outcome, success)
        return counts

    def evaluate_once(self, *, now: int | None = None) -> Counter[str]:
        """Commit the alerts, limits and offsets together. Failed cycles can be replayed."""
        policy = self.policy.get()
        clock = int(time.time()) if now is None else int(now)
        with HistoryReader(self.directory) as reader, alert_history(self.path, watch=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            before = reader.message_revision(include_metadata=True)
            if not policy.is_empty and not reader.contact_db.is_file():
                raise PrivacyMetadataError("Contact metadata unavailable")
            metadata = SessionMetaIndex.build(reader, policy=policy)
            pipeline = LocalTriage(self.settings, policy, db, metadata=metadata, notify_now=clock)
            counts = self._scan(reader, pipeline)
            if before != reader.message_revision(include_metadata=True) or policy != self.policy.get():
                raise RuntimeError("Snapshot or exclusions changed during triage")
            return counts

    @staticmethod
    def _scan(reader: HistoryReader, pipeline: LocalTriage) -> Counter[str]:
        db = pipeline.history
        counts: Counter[str] = Counter()
        offsets = dict(db.execute("SELECT stream, position FROM watch_offsets"))
        # No time watermark: rowids are independent across shards and chat tables.
        for source, shard, table, end in reader.iter_message_streams():
            stream = f"{shard}:{table}"
            last = offsets.get(stream, 0)
            if last == end:
                continue
            if offsets and end > last:
                info = reader.resolve_table_info(table)
                session = info["session"]
                if not session:
                    continue  # Session metadata may be synced after the message.
                if not is_session_excluded(pipeline.privacy, session, pipeline.metadata):
                    for msg in reader.iter_appended_messages(source, shard, session, last):
                        if not pipeline.privacy.is_empty and not getattr(msg["sender_wxid"], "verified", False):
                            continue
                        msg["session_display_name"] = info["chat_name"]
                        alert = pipeline.classify(msg)
                        if isinstance(alert, dict) and pipeline.record(alert, archive=True) == "emitted":
                            counts[alert["route"]] += 1
            db.execute("INSERT OR REPLACE INTO watch_offsets VALUES (?,?)", (stream, end))
        if not offsets:
            # Distinguish an empty initial snapshot from a newly created chat.
            db.execute("INSERT INTO watch_offsets VALUES ('initialized', 1)")
        return counts

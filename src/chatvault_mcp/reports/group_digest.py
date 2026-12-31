# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Read one local calendar day of plain text from explicitly selected groups."""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from pathlib import Path
import re
import sqlite3

from chatvault_mcp.daemon import _read_status_snapshot
from chatvault_mcp.db.message_format import format_message_for_agent
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import SnapshotUnstable, md5_table
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import PolicyProvider, PrivacyMetadataError, SessionMetaIndex, is_session_excluded


def _coverage(path: Path, since: int, until: int) -> tuple[dict | None, list[dict]]:
    """Use only the daemon's aggregate fields. Never infer coverage from message times."""
    try:
        status = _read_status_snapshot(path)
        if status is None:
            return None, [{"since": since, "until": until, "reason": "sync_status_unavailable"}]
        instant = datetime.strptime(status["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
        synced_at = int(instant.timestamp())
    except (ValueError, OverflowError, OSError):
        return None, [{"since": since, "until": until, "reason": "invalid_sync_status"}]

    if status["state"] != "ok" or status["cli_exit"] or status.get("failed"):
        reason = "sync_failed"
    elif (
        status.get("source_busy") or status.get("using_previous_snapshot") or status.get("skipped")
        or status.get("total") == 0
        or status.get("synced") == status.get("up_to_date") == 0
    ):
        reason = "sync_incomplete"
    elif synced_at >= until:
        return status, []
    else:
        reason = "after_last_successful_sync"
        since = max(since, synced_at)
    return status, [{"since": since, "until": until, "reason": reason}]


def _text_messages(
    reader: HistoryReader, session: str, window: tuple[int, int], zone: tzinfo,
    policy: PrivacyPolicy, meta: SessionMetaIndex,
) -> list[dict]:
    messages = []
    for raw in reader.iter_transcript(session, message_type=1, window=window):
        if (policy.excluded_contacts or policy.excluded_tags) and not getattr(raw["sender_wxid"], "verified", False):
            # A shard-local numeric fallback cannot establish whether this sender is hidden.
            continue
        formatted = format_message_for_agent(
            raw["content"], raw["type"], raw["sub_type"], sender_wxid=raw["sender_wxid"], max_chars=0,
        )
        text = formatted["text"]
        # Reject mislabeled envelopes before the policy can turn a card into a text preview.
        if formatted["kind"] != "text" or not text or re.match(r"<[!?/a-zA-Z_][^>]*>", text.lstrip("\ufeff")):
            continue
        msg = policy.filter_message(
            {**raw, "content": text}, session=session, session_meta_map=meta.meta_map, _name_index=meta.name_index,
        )
        if msg is None:
            continue
        messages.append({
            "timestamp": msg["create_time"],
            "time_iso": datetime.fromtimestamp(msg["create_time"], zone).isoformat(),
            "server_id": msg["server_id"],
            "server_id_str": str(msg["server_id"]),
            "sender": msg["sender_wxid"],
            "sender_display_name": msg["sender"],
            "text": msg["content"],
        })
    return messages


def build_group_digest(
    reader: HistoryReader, provider: PolicyProvider, sessions: tuple[str, ...],
    start: datetime, status_file: Path, *, include_hidden: bool,
) -> dict:
    end = start + timedelta(days=1)
    since, until = int(start.timestamp()), int(end.timestamp())
    # Read status first so a sync finishing after the scan cannot certify an older snapshot.
    last_sync, missing = _coverage(status_file, since, until)
    revision = reader.message_revision(include_metadata=True)
    configured = provider.get()
    policy = PrivacyPolicy() if include_hidden else configured
    if not policy.is_empty and not reader.contact_db.is_file():
        raise PrivacyMetadataError("Missing contact database")
    # Contact/tag metadata suffices for exact IDs. Never enumerate other chats' summaries.
    meta = SessionMetaIndex.build(reader, include_chats=False, policy=policy)
    if not reader.shards.inventory_complete():
        raise sqlite3.DatabaseError("Incomplete snapshot")

    groups = []
    for session in sessions:
        found = not is_session_excluded(policy, session, meta, is_group=True) and (
            reader.shards.table_exists_anywhere(md5_table(session))
        )
        messages = []
        if found:
            messages = _text_messages(reader, session, (since, until), start.tzinfo, policy, meta)
        groups.append({
            "session": session,
            "display_name": reader.sender.resolve_display_name(session) if found else None,
            "found": found,
            "text_message_count": len(messages),
            "messages": messages,
        })

    if provider.get() != configured or reader.message_revision(include_metadata=True) != revision:
        raise SnapshotUnstable("Snapshot or privacy settings changed during the digest. Try again.")
    return {
        "schema": "chatvault.group-digest.v1",
        "timezone": str(start.tzinfo),
        "date": start.date().isoformat(),
        "since": since, "until": until,
        "since_iso": start.isoformat(), "until_iso": end.isoformat(),
        "groups": groups,
        "privacy_bypassed": include_hidden and not configured.is_empty,
        "last_sync": last_sync,
        "missing_ranges": missing,
    }

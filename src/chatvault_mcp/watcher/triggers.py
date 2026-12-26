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

"""Config-driven read-only watch triggers for incremental sync cycles."""
from __future__ import annotations

import base64
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union
import urllib.request

import zstandard

from chatvault_mcp.db.embeddings import _NoRedirectHandler, validate_loopback_embed_url
from chatvault_mcp.db.open_loops import message_mentions_self, resolve_self_names
from chatvault_mcp.platform.notifier import send_notification
from chatvault_mcp.privacy import PrivacyPolicy, redact_sensitive
from chatvault_mcp.privacy_scope import SessionMetaIndex, is_session_excluded
from chatvault_mcp.private_files import (
    _make_private_directory,
    _reject_path_symlinks,
    cross_process_file_lock,
    open_private_input,
    private_output,
)

logger = logging.getLogger("chatvault_mcp.watcher.triggers")

VALID_TRIGGER_ACTIONS = ("notify", "webhook", "archive_file", "log")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_BACKOFF = (5, 10, 20, 40, 80, 160, 320)
_MAX_ATTEMPTS = len(_BACKOFF) + 1
_MAX_TIMESTAMP = 2**63 - 1
_DEFAULT_LOOKBACK_SECONDS = 300
_MAX_PROCESSED_KEYS_PER_SESSION = 2000
_MAX_TOTAL_PROCESSED_KEYS = 8000
_MAX_STATE_FILE_BYTES = 512 * 1024
_RESIDENT_SESSIONS = 256
_MAX_UNPACKED_BYTES = 64 * 1024 * 1024


def _message_keys(msg: Mapping[str, Any], ts: int) -> list[str]:
    """Local identity survives the server acknowledgement. Server identity spans shards."""
    keys = []
    sid = int(msg.get("server_id") or 0)
    lid = int(msg.get("local_id") or 0)
    if sid:
        keys.append(f"s:{sid}")
    if lid:
        keys.append(f"l:{msg.get('shard') or ''}:{lid}:{ts}")
    return keys or [f"t:{ts}:{int(msg.get('type') or 0)}"]


def _coerce_str_tuple(raw: Any) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return tuple(parts)
    if isinstance(raw, Sequence):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    raise ValueError(f"Expected string or list of strings, got {type(raw).__name__}")


def _clean_text(val: Any, *, max_len: int = 200) -> str:
    cleaned = _CTRL_RE.sub(" ", str(val or ""))
    return re.sub(r"\s+", " ", cleaned).strip()[:max_len]


@dataclass(frozen=True)
class TriggerRule:
    """Declarative read-only watch trigger rule (never sends WeChat messages)."""

    name: str
    enabled: bool = True
    keywords: Tuple[str, ...] = ()
    regex: Optional[str] = None
    senders: Tuple[str, ...] = ()
    sessions: Tuple[str, ...] = ()
    mentions_me: bool = False
    include_groups: bool = True
    action: str = "log"
    webhook_url: Optional[str] = None
    archive_path: Optional[str] = None
    cooldown_seconds: int = 300

    def __post_init__(self) -> None:
        clean_name = str(self.name or "").strip()
        if not clean_name:
            raise ValueError("TriggerRule.name cannot be empty")
        object.__setattr__(self, "name", clean_name)

        norm_action = str(self.action or "log").strip().lower()
        if norm_action not in VALID_TRIGGER_ACTIONS:
            raise ValueError(
                f"Invalid trigger action {self.action!r}: expected one of {VALID_TRIGGER_ACTIONS}"
            )
        object.__setattr__(self, "action", norm_action)

        if not (
            self.keywords
            or (self.regex and self.regex.strip())
            or self.senders
            or self.sessions
            or self.mentions_me
        ):
            raise ValueError(
                f"TriggerRule {clean_name!r} must specify at least one matcher "
                "(keywords, regex, senders, sessions, or mentions_me)"
            )

        compiled: Optional[re.Pattern[str]] = None
        if self.regex and str(self.regex).strip():
            compiled = re.compile(str(self.regex), re.IGNORECASE)
        object.__setattr__(self, "_compiled_regex", compiled)

        if norm_action == "webhook":
            if not self.webhook_url:
                raise ValueError(
                    f"TriggerRule {clean_name!r} with action='webhook' requires webhook_url"
                )
            object.__setattr__(
                self, "webhook_url", validate_loopback_embed_url(self.webhook_url)
            )
        elif self.webhook_url:
            object.__setattr__(
                self, "webhook_url", validate_loopback_embed_url(self.webhook_url)
            )

        if norm_action == "archive_file":
            if not self.archive_path or not str(self.archive_path).strip():
                raise ValueError(
                    f"TriggerRule {clean_name!r} with action='archive_file' requires archive_path"
                )
            raw_arch = Path(str(self.archive_path).strip()).expanduser()
            if ".." in raw_arch.parts:
                raise ValueError("Trigger archive_path must not contain '..' segments")
            _reject_path_symlinks(raw_arch, check_leaf=True)
            object.__setattr__(self, "archive_path", str(raw_arch))

        eff_cd = max(0, int(self.cooldown_seconds))
        object.__setattr__(self, "cooldown_seconds", eff_cd)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TriggerRule:
        if not isinstance(data, Mapping):
            raise ValueError("Trigger rule definition must be a JSON object")
        return cls(
            name=str(data.get("name") or "").strip(),
            enabled=bool(data.get("enabled", True)),
            keywords=_coerce_str_tuple(data.get("keywords")),
            regex=str(data["regex"]) if data.get("regex") is not None else None,
            senders=_coerce_str_tuple(data.get("senders")),
            sessions=_coerce_str_tuple(data.get("sessions")),
            mentions_me=bool(data.get("mentions_me", False)),
            include_groups=bool(data.get("include_groups", True)),
            action=str(data.get("action") or "log"),
            webhook_url=str(data["webhook_url"]) if data.get("webhook_url") else None,
            archive_path=str(data["archive_path"]) if data.get("archive_path") else None,
            cooldown_seconds=int(data.get("cooldown_seconds", 300)),
        )

    def matches(
        self,
        msg: Mapping[str, Any],
        *,
        session: str,
        session_display_name: str,
        is_group: bool,
        self_wxid: str = "",
        self_names: Sequence[str] = (),
    ) -> bool:
        """Evaluate whether one message matches this rule."""
        if not self.enabled:
            return False
        if is_group and not self.include_groups:
            return False

        if self.sessions:
            sess_cf = session.casefold()
            disp_cf = session_display_name.casefold()
            if not any(
                s.casefold() == sess_cf or (disp_cf and s.casefold() in disp_cf)
                for s in self.sessions
            ):
                return False

        if self.senders:
            sender_id = str(msg.get("sender_wxid") or "").strip().casefold()
            sender_name = str(msg.get("sender") or "").strip().casefold()
            if not any(
                s.casefold() == sender_id or (sender_name and s.casefold() in sender_name)
                for s in self.senders
            ):
                return False

        if self.mentions_me:
            if not message_mentions_self(
                msg, self_wxid=self_wxid, self_names=self_names
            ):
                return False

        text = str(msg.get("content") or "")
        if self.keywords:
            text_cf = text.casefold()
            if not any(kw.casefold() in text_cf for kw in self.keywords):
                return False

        compiled: Optional[re.Pattern[str]] = getattr(self, "_compiled_regex", None)
        if compiled is not None:
            if not compiled.search(text):
                return False

        return True


def load_trigger_rules(
    source: Union[Path, str, Mapping[str, Any], Sequence[Mapping[str, Any]], None],
) -> List[TriggerRule]:
    """Load and validate read-only trigger rules from config object, dict, or JSON file."""
    if source is None:
        return []
    raw_list: Any
    if isinstance(source, (str, Path)):
        path = Path(source).expanduser()
        _reject_path_symlinks(path, check_leaf=True)
        if not path.is_file():
            return []
        with open_private_input(path, require_owner=False) as f:
            payload = json.load(f)
        if isinstance(payload, list):
            raw_list = payload
        elif isinstance(payload, Mapping):
            raw_list = payload.get("triggers") or []
        else:
            raise ValueError("Trigger config file must contain a JSON object or array")
    elif isinstance(source, Mapping):
        raw_list = source.get("triggers") or []
    elif hasattr(source, "triggers"):
        raw_list = getattr(source, "triggers") or []
    elif isinstance(source, Sequence):
        raw_list = source
    else:
        raise ValueError(f"Unsupported trigger source type: {type(source).__name__}")

    if not isinstance(raw_list, list):
        raise ValueError("'triggers' must be a JSON array")
    return [TriggerRule.from_dict(item) for item in raw_list]


def _session(floor: int) -> dict:
    # Only seconds strictly below safe have been completely scanned.
    return {"floor": floor, "safe": floor, "done": {}, "pending": {}}


def _initial_state(start: int) -> dict:
    return {"version": 3, "start": start, "sessions": {}, "last_fired": {}, "seen_keys": []}


def _timestamp(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_TIMESTAMP:
        raise ValueError("Invalid trigger timestamp")
    return value


def _decode_state(data: dict, now: int) -> dict:
    if not isinstance(data, dict) or type(data.get("version", 1)) is not int:
        raise ValueError("Invalid trigger state")
    version = data.get("version", 1)
    if version in (1, 2):
        # 0.9.0 had no version field. IDs cannot order late rows within a second.
        state = _initial_state(now)
        if "cursors" not in data and "seen_keys" not in data:
            raise ValueError("Missing legacy trigger state")
        for name, pair in data.get("cursors", {}).items():
            if not isinstance(pair, list) or len(pair) != 2 or type(pair[1]) is not int:
                raise ValueError("Invalid trigger cursor")
            state["sessions"][name] = _session(min(_MAX_TIMESTAMP, _timestamp(pair[0]) + 1))
        state["seen_keys"] = data.get("seen_keys", [])
        state["last_fired"] = data.get("last_fired", {})
        data = state
    elif version != 3:
        raise ValueError("Unknown trigger state version")

    data["_migrating"] = version in (1, 2)
    data.pop("idle", None)
    if "packed_seen" in data:
        data["seen_keys"] = _unpack(data.pop("packed_seen"))
    if "packed_floors" in data:
        data["idle"] = _unpack(data["packed_floors"])
        for floor in data["idle"].values():
            _timestamp(floor)
    _validate_state(data, now)
    return data


def _validate_state(data: dict, now: int) -> None:
    _timestamp(data["start"])
    seen = data["seen_keys"]
    if not isinstance(seen, list) or not all(isinstance(k, str) for k in seen):
        raise ValueError("Invalid trigger keys")
    for ts in data["last_fired"].values():
        _timestamp(ts)
    for session in data["sessions"].values():
        floor = _timestamp(session["floor"])
        if _timestamp(session["safe"]) < floor or any(
            _timestamp(t) < floor for t in session["done"].values()
        ):
            raise ValueError("Invalid trigger floor")
        session["safe"] = min(session["safe"], max(floor, now + 1))
        owners = set()
        for key, pending in session["pending"].items():
            if _timestamp(pending["time"]) < floor or not pending["rules"]:
                raise ValueError("Invalid pending trigger")
            aliases = pending.get("aliases", [])
            if not isinstance(aliases, list) or not all(isinstance(k, str) for k in aliases):
                raise ValueError("Invalid trigger aliases")
            for alias in (key, *aliases):
                if alias in session["done"] or alias in owners:
                    raise ValueError("Conflicting trigger identities")
                owners.add(alias)
            for retry in pending["rules"].values():
                attempts, retry_at = retry
                if not 0 <= _timestamp(attempts) < _MAX_ATTEMPTS:
                    raise ValueError("Invalid trigger attempts")
                delay = _BACKOFF[attempts - 1] if attempts else 0
                retry[1] = min(_timestamp(retry_at), now + delay)


def _resolve_pending(session: dict, owners: dict, missing: set, keys: list[str], room: int) -> tuple[list[str], int]:
    """Unify ACK aliases before consulting done, retaining only unfinished actions."""
    pending = session["pending"]
    matches = list(dict.fromkeys(owners[k] for k in keys if k in owners))
    if not matches:
        return keys, room
    missing.difference_update(matches)
    primary = matches[0]
    record = pending[primary]
    known = [primary, *record.get("aliases", ())]
    for other in matches[1:]:
        merged = pending.pop(other)
        known.extend([other, *merged.get("aliases", ())])
        # An action completed under either identity must not run again.
        record["rules"] = {
            r: max(retry, merged["rules"][r]) for r, retry in record["rules"].items() if r in merged["rules"]
        }
    for alias in keys:
        if alias in known:
            continue
        cost = len(_encode({"aliases": [alias]}))
        if alias in session["done"]:
            del session["done"][alias]
        elif cost > room:
            continue
        known.append(alias)
        room -= cost
    if len(known) > 1:
        record["aliases"] = known[1:]
    owners.update(dict.fromkeys(known, primary))
    if not record["rules"]:
        _finish(session, primary)
        for alias in known:
            owners.pop(alias, None)
    return known, room


def _finish(session: dict, key: str) -> None:
    pending = session["pending"].pop(key)
    for alias in (key, *pending.get("aliases", ())):
        session["done"][alias] = pending["time"]


def _abandon(session: dict, key: str, result: dict, removed: set[str]) -> None:
    if not removed:
        return
    rules = session["pending"][key]["rules"]
    for rule in removed:
        del rules[rule]
    if not rules:
        _finish(session, key)
    result["abandoned"] += len(removed)
    logger.warning("Abandoned %d unavailable trigger actions", len(removed))


def _trim_seen(state: dict, idle: dict) -> None:
    def relevant(entry: str) -> bool:
        # 0.9.0 stored rule|chat|server_id|timestamp. v2 server keys lack a timestamp.
        parts = entry.rsplit("|", 3)
        if len(parts) == 4 and parts[-1].isdecimal():
            name, ts = parts[1], parts[-1]
        elif len(parts) >= 3 and parts[-1].startswith(("l:", "t:")):
            name = parts[-2]
            ts = parts[-1].split(":")[-1 if parts[-1].startswith("l:") else 1]
        else:
            return len(parts) >= 3 and parts[-1].startswith("s:")
        session = state["sessions"].get(name)
        floor = session["floor"] if session else idle.get(name, state["start"])
        return ts.isdecimal() and len(ts) <= 19 and int(ts) >= floor

    state["seen_keys"] = list(dict.fromkeys(k for k in state["seen_keys"] if relevant(k)))


def _boundary(session: dict) -> int:
    earliest = min((p["time"] for p in session["pending"].values()), default=session["safe"])
    return min(session["safe"], earliest)


def _advance(session: dict, floor: int) -> None:
    floor = min(floor, _boundary(session))
    if floor > session["floor"]:
        session["floor"] = floor
        session["done"] = {key: t for key, t in session["done"].items() if t >= floor}


def _compact(sessions: list[dict], excess: int) -> bool:
    """Make room only by closing whole seconds, never by dropping individual keys."""
    eligible = []
    for index, session in enumerate(sessions):
        boundary = _boundary(session)
        counts = Counter(t for t in session["done"].values() if t < boundary)
        eligible.extend((t, index, count) for t, count in counts.items())
    floors = {}
    for t, index, count in sorted(eligible):
        floors[index] = t + 1
        excess -= count
        if excess <= 0:
            break
    for index, floor in floors.items():
        _advance(sessions[index], floor)
    return bool(floors)


def _encode(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _pack(value: dict | list) -> str:
    raw = _encode(value)
    if len(raw) > _MAX_UNPACKED_BYTES:
        raise _StateFull
    return base64.b64encode(zstandard.compress(raw)).decode("ascii")


def _unpack(value: str):
    raw = base64.b64decode(value, validate=True)
    if not 0 <= zstandard.frame_content_size(raw) <= _MAX_UNPACKED_BYTES:
        raise ValueError("Invalid compressed trigger metadata")
    return json.loads(zstandard.decompress(raw))


def _evict_idle(state: dict, idle: dict, keep: str | None = None) -> bool:
    # Dict order is least to most recently scanned. Retain exact floors, since
    # even two never-scanned legacy chats can have different backlogs.
    sessions = state["sessions"]
    cutoff = int(time.time()) - _DEFAULT_LOOKBACK_SECONDS
    target = min(_RESIDENT_SESSIONS // 4, len(sessions) // 2)
    before = len(sessions)
    for name, session in list(sessions.items()):
        if name == keep or session["pending"]:
            continue
        if session["done"] and max(session["done"].values()) < cutoff:
            _advance(session, cutoff)
        if session["done"]:
            continue
        floor = sessions.pop(name)["floor"]
        if floor != state["start"] or name in idle or "migration_index" in state:
            idle[name] = floor
        if len(sessions) <= target:
            break
    if len(sessions) == before:
        return False
    if idle:
        state["packed_floors"] = _pack(idle)
    return True


def _reservation(name: str, keys: list[str], ts: int, actions: dict) -> int:
    if not actions:
        return len(_encode(dict.fromkeys(keys, ts)))
    # Any subset of actions may fail. Allow room for both retries and cooldowns.
    retries = {r: [_MAX_ATTEMPTS - 1, _MAX_TIMESTAMP] for r in actions}
    cooldowns = {f"{r}|{name}": _MAX_TIMESTAMP for r in actions}
    pending = {"time": ts, "rules": retries}
    if len(keys) > 1:
        pending["aliases"] = keys[1:]
    return len(_encode({keys[0]: pending})) + len(_encode(cooldowns))


def _headroom(state: dict, idle: dict, keep: str, needed: int = 0) -> int:
    # Pending actions must still fit after a restart, including unfinished
    # siblings whose initial retry time is zero.
    cooldowns = state["last_fired"].copy()
    padding = 0
    for name, session in state["sessions"].items():
        for field in ("safe", "floor"):
            padding += len(str(_MAX_TIMESTAMP)) - len(str(session[field]))
        for pending in session["pending"].values():
            for rule, (_, at) in pending["rules"].items():
                cooldowns[f"{rule}|{name}"] = _MAX_TIMESTAMP
                padding += len(str(_MAX_TIMESTAMP)) - len(str(at))
    sessions = list(state["sessions"].values())
    while True:
        available = _MAX_STATE_FILE_BYTES - padding - len(_encode({**state, "last_fired": cooldowns}))
        if available >= needed:
            return available
        if _evict_idle(state, idle, keep):
            return _headroom(state, idle, keep, needed)
        # Do not destroy every window for an entry that cannot possibly fit.
        if available + sum(len(_encode(s["done"])) - 2 for s in sessions) < needed:
            return available
        if not _compact(sessions, 1):
            return available
        if state["seen_keys"]:
            _trim_seen(state, idle)


class _StateFull(Exception):
    def __init__(self):
        super().__init__("Trigger state full. Checkpoint preserved and delivery deferred.")


class WatchTriggerEngine:
    """Stateful incremental trigger evaluator with cold-start safety and read-only actions."""

    def __init__(
        self,
        reader: Any,
        rules: Sequence[TriggerRule],
        *,
        state_path: Optional[Union[Path, str]] = None,
        self_wxid: Optional[str] = None,
        self_names: Sequence[str] = (),
        privacy_policy: Optional[PrivacyPolicy] = None,
        dry_run: bool = False,
        backfill_seconds: int = 0,
        session_limit: int = 30,
        messages_per_session: int = 40,
        lookback_seconds: int = _DEFAULT_LOOKBACK_SECONDS,
    ) -> None:
        self._started_at = int(time.time())
        self._initialized = False
        self.reader = reader
        self.rules = [r for r in rules if r.enabled]
        self.self_wxid = (self_wxid or getattr(reader, "wxid", "") or "").strip()
        self.self_names = resolve_self_names(reader, self.self_wxid, self_names)
        self.privacy_policy = privacy_policy
        self.dry_run = bool(dry_run)
        self.backfill_seconds = max(0, int(backfill_seconds))
        self.session_limit = max(1, min(int(session_limit), 200))
        self.messages_per_session = max(1, min(int(messages_per_session), 200))
        self.lookback_seconds = max(0, int(lookback_seconds))

        raw_state = (
            Path(state_path).expanduser()
            if state_path
            else (
                Path(getattr(reader, "db_dir", ".")).resolve()
                / "trigger-state.json"
            )
        )
        _reject_path_symlinks(raw_state, check_leaf=True)
        self.state_path = raw_state
        self._state_lock = threading.RLock()

    def _load_state(self, now: int) -> tuple[dict, bool, str]:
        try:
            with open_private_input(self.state_path, require_owner=False) as f:
                return _decode_state(json.load(f), now), False, ""
        except FileNotFoundError:
            if self._initialized:
                return _initial_state(now), True, "Trigger state removed. Starting at current time without backfill."
            state = _initial_state(max(0, self._started_at - self.backfill_seconds))
            if self.backfill_seconds:
                # Pin the original cutoff even if the first dispatch never returns.
                self._save_state(state)
            return state, not self.backfill_seconds, ""
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError, zstandard.ZstdError):
            warning = "Corrupt or unsupported trigger state"
            if not self.dry_run:
                self.state_path.rename(self.state_path.with_name(f"{self.state_path.name}.corrupt-{time.time_ns()}"))
                warning += " quarantined"
            warning += ". Starting at current time without backfill."
            state = _initial_state(now)
            self._save_state(state)
            return state, True, warning

    def _migration_index(self, state: dict, idle: dict) -> tuple[dict, set]:
        """Keep an immutable migration baseline only if the original metadata cannot fit."""
        migrating = state.pop("_migrating", False)
        digest = state.get("migration_index")
        if digest is not None:
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Invalid trigger migration index")
            path = self.state_path.with_name(f"{self.state_path.name}.legacy-{digest}")
            with open_private_input(path, mode="rb") as src:
                raw = src.read()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Invalid trigger migration index")
            floors, keys = json.loads(raw)
            return floors, set(keys)

        seen = set(state["seen_keys"])
        try:
            if seen and len(_encode(state["seen_keys"])) > _MAX_STATE_FILE_BYTES // 4:
                state["packed_seen"] = _pack(state["seen_keys"])
                state["seen_keys"] = []
            if len(state["sessions"]) > _RESIDENT_SESSIONS:
                _evict_idle(state, idle)
            packed = len(state.get("packed_seen", "")) + len(state.get("packed_floors", ""))
            if not migrating or packed < _MAX_STATE_FILE_BYTES * 0.9:
                return {}, seen
        except _StateFull:
            if not migrating:
                raise

        # Publish before the referencing checkpoint. A crash can only leave an
        # unused immutable copy, which the next migration reuses by digest.
        raw = _encode([idle, sorted(seen)])
        digest = hashlib.sha256(raw).hexdigest()
        path = self.state_path.with_name(f"{self.state_path.name}.legacy-{digest}")
        if not self.dry_run:
            try:
                with private_output(path, "wb", replace=False) as dst:
                    dst.write(raw)
            except FileExistsError:
                with open_private_input(path, mode="rb") as src:
                    if src.read() != raw:
                        raise ValueError("Invalid trigger migration index")
        state["migration_index"] = digest
        state.pop("packed_seen", None)
        state.pop("packed_floors", None)
        state["seen_keys"] = []
        baseline = idle.copy()
        idle.clear()
        return baseline, seen

    def _save_state(self, state: dict) -> None:
        if self.dry_run:
            return
        sessions = list(state["sessions"].values())
        for session in sessions:
            excess = len(session["done"]) - _MAX_PROCESSED_KEYS_PER_SESSION
            if excess > 0:
                _compact([session], excess)
        total = sum(len(s["done"]) for s in sessions)
        if total > _MAX_TOTAL_PROCESSED_KEYS:
            _compact(sessions, total - _MAX_TOTAL_PROCESSED_KEYS)
        _validate_state(state, int(time.time()))
        raw = _encode(state)
        if len(raw) > _MAX_STATE_FILE_BYTES:
            raise _StateFull
        with private_output(self.state_path, "wb", replace=True) as f:
            f.write(raw)

    def _messages(self, name: str, session: dict, now: int, result: dict, missing: set) -> Iterator[tuple[dict, int]]:
        # Keep the query fixed even if a checkpoint advances floor mid-page.
        since = session["floor"]
        session["safe"] = since
        ceiling = max(since, min(now + 1, _MAX_TIMESTAMP))
        page_size = min(1000, len(session["done"]) + len(session["pending"]) + self.messages_per_session + 1)
        offset = 0
        while True:
            try:
                page = self.reader.get_messages(
                    name, limit=page_size, offset=offset, since_time=since,
                    order="asc", latest=False, compact=True,
                )["messages"]
            except Exception as exc:
                missing.clear()  # An interrupted scan cannot prove deletion.
                logger.warning("Trigger scan interrupted (%s)", type(exc).__name__)
                return
            for msg in page:
                try:
                    value = msg.get("create_time")
                    ts = _timestamp(int(value) if isinstance(value, str) else value)
                except (TypeError, ValueError, OverflowError):
                    result["skipped_invalid"] += 1
                    continue
                if ts >= since:
                    session["safe"] = min(ts, ceiling)
                    yield msg, ts
            if len(page) < page_size:
                session["safe"] = min(ceiling, session["safe"] + 1)
                return
            offset += len(page)

    def _dispatch_action(self, rule: TriggerRule, event: Mapping[str, Any]) -> str:
        """Execute a strictly read-only side effect for a matched trigger event."""
        if self.dry_run:
            return "dry_run"

        if rule.action == "log":
            logger.info(
                "Watch trigger %s matched [%s] %s: %s",
                rule.name,
                redact_sensitive(str(event["session_display_name"])),
                redact_sensitive(str(event["sender"])),
                event["preview"],
            )
            return "logged"

        if rule.action == "archive_file":
            assert rule.archive_path is not None
            arch = Path(rule.archive_path)
            _reject_path_symlinks(arch, check_leaf=True)
            _make_private_directory(arch.parent, None)
            _reject_path_symlinks(arch, check_leaf=True)
            raw_line = (json.dumps(dict(event), ensure_ascii=False) + "\n").encode("utf-8")
            fd = os.open(
                arch,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_APPEND
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0),
                0o600,
            )
            try:
                view = memoryview(raw_line)
                written = 0
                while written < len(view):
                    chunk = os.write(fd, view[written:])
                    if chunk <= 0:
                        raise OSError("Short write appending trigger archive line")
                    written += chunk
            finally:
                os.close(fd)
            return "archived"

        if rule.action == "webhook":
            assert rule.webhook_url is not None
            payload = json.dumps(dict(event), ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                rule.webhook_url,
                data=payload,
                method="POST",
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            opener = urllib.request.build_opener(_NoRedirectHandler())
            with opener.open(req, timeout=5.0) as resp:
                _ = resp.read(1024 * 1024)
            return f"webhook_{getattr(resp, 'status', 200)}"

        if rule.action == "notify":
            title = f"WeChat · {event['rule']}"
            subtitle = _clean_text(event["session_display_name"], max_len=60)
            msg = f"{_clean_text(event['sender'], max_len=40)}: {_clean_text(event['preview'], max_len=140)}"
            return send_notification(
                title=title,
                message=msg,
                subtitle=subtitle,
                platform=sys.platform,
            )

        return "ignored"

    def _attempt(self, rule: TriggerRule, event: dict, remaining: dict, result: dict) -> bool:
        attempts, _ = remaining.pop(rule.name)
        try:
            event["outcome"] = self._dispatch_action(rule, event)
            if event["outcome"] == "notify_unsupported":
                raise RuntimeError("Desktop notifications unavailable")
        except Exception as exc:
            attempts += 1
            event["error"] = redact_sensitive(str(exc))
            event["attempts"] = attempts
            if attempts >= _MAX_ATTEMPTS:
                event["outcome"] = "abandoned"
                result["abandoned"] += 1
                logger.warning("Trigger action abandoned after %d attempts (%s)", attempts, type(exc).__name__)
            else:
                event["outcome"] = "error"
                event["retry_at"] = min(_MAX_TIMESTAMP, int(time.time()) + _BACKOFF[attempts - 1])
                remaining[rule.name] = [attempts, event["retry_at"]]
        else:
            return True
        return False

    def evaluate_once(
        self,
        changed_sessions: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Evaluate newly synced messages against enabled trigger rules."""
        result: dict = {
            "schema": "wechat.core.triggers.v1",
            "seeded": False,
            "scanned_sessions": 0,
            "matched": 0,
            "fired": 0,
            "abandoned": 0,
            "skipped_invalid": 0,
            "events": [],
        }
        with self._state_lock:
            try:
                if self.dry_run:
                    return self._evaluate_once_locked(result, changed_sessions)
                with cross_process_file_lock(self.state_path):
                    return self._evaluate_once_locked(result, changed_sessions)
            except _StateFull as exc:
                logger.warning(str(exc))
                result.update(deferred=True, warning=str(exc))
                return result

    def _evaluate_once_locked(
        self,
        result: dict,
        changed_sessions: Optional[Sequence[str]],
    ) -> Dict[str, Any]:
        """Execute one trigger evaluation cycle while holding state locks."""
        now_ts = int(time.time())
        has_policy = self.privacy_policy is not None and not self.privacy_policy.is_empty
        meta_index = (
            SessionMetaIndex.build(self.reader, include_chats=True, policy=self.privacy_policy)
            if has_policy
            else SessionMetaIndex.empty()
        )

        raw_chats = self.reader.list_chats(
            limit=self.session_limit * 2 if has_policy else self.session_limit
        )
        chats = [dict(c) for c in (raw_chats or []) if isinstance(c, Mapping)]
        if changed_sessions:
            wanted = {str(s).strip() for s in changed_sessions if str(s).strip()}
            if wanted:
                chats = [c for c in chats if str(c.get("username") or "").strip() in wanted]

        if has_policy and self.privacy_policy is not None:
            meta_map: Dict[str, Dict[str, Any]] = dict(meta_index.meta_map)
            for c in chats:
                u = str(c.get("username") or "").strip()
                if u and u not in meta_map:
                    meta_map[u] = c
            chats = [
                self.privacy_policy.sanitize_session(
                    c,
                    session_meta_map=meta_map,
                    _name_index=meta_index.name_index,
                )
                for c in chats
                if not is_session_excluded(
                    self.privacy_policy,
                    str(c.get("username") or "").strip(),
                    meta_index,
                    extra_display=str(c.get("display_name") or ""),
                    extra_remark=str(c.get("remark") or ""),
                    extra_nick=str(c.get("nick_name") or c.get("nickname") or ""),
                    extra_alias=str(c.get("alias") or ""),
                    extra_tags=(
                        None
                        if str(c.get("username") or "").strip() in meta_index.meta_map
                        else c.get("tags")
                    ),
                    is_group=c.get("is_group") if isinstance(c.get("is_group"), bool) else None,
                )
            ]
        else:
            meta_map = {
                str(c.get("username") or "").strip(): c
                for c in chats
                if c.get("username")
            }
        chats = chats[: self.session_limit]

        state, seeded, warning = self._load_state(now_ts)
        result.update(seeded=seeded, scanned_sessions=len(chats))
        if warning:
            logger.warning(warning)
            result["warning"] = warning
        if not self.dry_run:
            self._initialized = True

        cooldowns = {rule.name: rule.cooldown_seconds for rule in self.rules}
        state["last_fired"] = {
            k: last for k, last in state["last_fired"].items()
            if 0 <= now_ts - last < cooldowns.get(k.rpartition("|")[0], 0)
        }
        idle = state.pop("idle", {})
        if state["seen_keys"]:
            _trim_seen(state, idle)
        try:
            baseline, seen = self._migration_index(state, idle)
        except (OSError, ValueError):
            result["deferred"] = True
            result["warning"] = "Trigger migration index unavailable. Delivery deferred."
            logger.warning(result["warning"])
            return result
        for name, session in state["sessions"].items():
            if not session["pending"]:
                continue
            hidden = has_policy and is_session_excluded(self.privacy_policy, name, meta_index)
            for key, item in list(session["pending"].items()):
                removed = set(item["rules"]) if hidden else item["rules"].keys() - cooldowns.keys()
                _abandon(session, key, result, removed)

        for chat in chats:
            name = str(chat.get("username") or "").strip()
            if not name:
                continue
            display = str(chat.get("display_name") or name).strip() or name
            group = bool(chat.get("is_group")) or name.lower().endswith(("@chatroom", "@im.chatroom"))
            sessions = state["sessions"]
            new_session = name not in sessions
            if new_session and len(sessions) >= _RESIDENT_SESSIONS:
                _evict_idle(state, idle)
            session = sessions.pop(name, None) or _session(idle.get(name, baseline.get(name, state["start"])))
            sessions[name] = session
            room = _headroom(state, idle, name)
            if new_session and room < 0:
                del state["sessions"][name]
                result["deferred"] = True
                continue
            if seeded:
                continue
            latest = session["floor"]
            fresh = retries = 0
            deferred_at = None
            pending_rows = session["pending"]
            missing = set(pending_rows)
            last_retry = max((p["time"] for p in pending_rows.values()), default=0)
            owners = {alias: k for k, p in pending_rows.items() for alias in (k, *p.get("aliases", ()))}
            for msg, ts in self._messages(name, session, now_ts, result, missing):
                if deferred_at is not None:
                    session["safe"] = deferred_at
                    if ts > last_retry:
                        break
                latest = max(latest, ts)
                keys = _message_keys(msg, ts)
                done = session["done"]
                if owners:
                    keys, room = _resolve_pending(session, owners, missing, keys, room)
                if any(k in done for k in keys):
                    for alias in keys:
                        if alias not in done:
                            cost = len(_encode({alias: ts}))
                            if cost <= room:
                                done[alias] = ts
                                room -= cost
                    continue
                key = keys[0]
                pending = pending_rows.get(key)
                if pending:
                    if retries >= self.messages_per_session or all(
                        at > now_ts for _, at in pending["rules"].values()
                    ):
                        continue
                    retries += 1
                elif deferred_at is not None:
                    continue
                elif fresh >= self.messages_per_session:
                    if not missing:
                        break
                    deferred_at = session["safe"]
                    continue
                else:
                    fresh += 1

                rules = self.rules
                if has_policy and self.privacy_policy is not None:
                    filtered = self.privacy_policy.filter_messages(
                        [msg], session_meta_map=meta_map, name_index=meta_index.name_index
                    )
                    if not filtered or self.privacy_policy._is_person_excluded(
                        str(filtered[0].get("sender_wxid") or "").strip(),
                        str(filtered[0].get("sender") or "").strip(), meta_map, meta_index.name_index,
                    ):
                        rules = []
                    else:
                        msg = filtered[0]

                sid = int(msg.get("server_id") or 0)
                actions = {}
                for rule in rules:
                    if pending and rule.name not in pending["rules"]:
                        continue
                    if not rule.matches(
                        msg, session=name, session_display_name=display, is_group=group,
                        self_wxid=self.self_wxid, self_names=self.self_names,
                    ):
                        continue
                    if not pending or pending["rules"][rule.name][1] <= now_ts:
                        result["matched"] += 1
                    cd_key = f"{rule.name}|{name}"
                    if seen and (f"{cd_key}|{sid}|{ts}" in seen or any(f"{cd_key}|{k}" in seen for k in keys)):
                        continue
                    if not pending and cd_key in state["last_fired"]:
                        continue
                    actions.setdefault(rule.name, rule)

                if pending:
                    _abandon(session, key, result, pending["rules"].keys() - actions.keys())
                else:
                    needed = _reservation(name, keys, ts, actions)
                    if needed > room:
                        room = _headroom(state, idle, name, needed)
                    if needed > room:
                        # Keep scanning only for already-admitted retries.
                        deferred_at = session["safe"]
                        result["deferred"] = True
                        continue
                    room -= needed

                if not actions:
                    if pending:
                        for alias in keys:
                            owners.pop(alias, None)
                    else:
                        session["done"].update(dict.fromkeys(keys, ts))
                    continue

                # Persist only unfinished rules. Siblings already sent must not replay
                # if a later action fails or the process dies between two actions.
                previous = pending["rules"] if pending else {}
                remaining = {r: previous.get(r, [0, 0]) for r in actions}
                pending_rows[key] = {"time": ts, "rules": remaining}
                if len(keys) > 1:
                    pending_rows[key]["aliases"] = keys[1:]
                owners.update(dict.fromkeys(keys, key))
                for rule in actions.values():
                    if remaining[rule.name][1] > now_ts:
                        continue
                    identity = json.dumps([rule.name, name, key]).encode()
                    event = {
                        "event_id": hashlib.blake2b(identity, digest_size=16).hexdigest(),
                        "rule": rule.name,
                        "action": rule.action,
                        "session": name,
                        "session_display_name": display,
                        "sender": _clean_text(msg.get("sender") or msg.get("sender_wxid") or "", max_len=60),
                        "sender_wxid": str(msg.get("sender_wxid") or ""),
                        "server_id": sid,
                        "timestamp": ts,
                        "preview": _clean_text(redact_sensitive(str(msg.get("content") or "")), max_len=200),
                    }
                    if self._attempt(rule, event, remaining, result):
                        result["fired"] += 1
                        if rule.cooldown_seconds:
                            state["last_fired"][f"{rule.name}|{name}"] = now_ts
                    result["events"].append(event)
                    if not remaining:
                        _finish(session, key)
                        for alias in keys:
                            owners.pop(alias, None)
                    self._save_state(state)
            for key in missing:
                _abandon(session, key, result, set(pending_rows[key]["rules"]))
            if deferred_at is not None:
                session["safe"] = deferred_at
            _advance(session, min(latest, now_ts) - self.lookback_seconds)

        if result.get("deferred"):
            logger.warning("Trigger state full. Deferring new messages until space is available.")
        self._save_state(state)
        return result

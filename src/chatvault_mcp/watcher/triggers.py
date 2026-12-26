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

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import shutil  # noqa: F401
import sys
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
import urllib.request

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
_MAX_SEEN_KEYS = 500
_DEFAULT_LOOKBACK_SECONDS = 300
_MAX_PROCESSED_KEYS_PER_SESSION = 2000
_MAX_TOTAL_PROCESSED_KEYS = 8000
_MAX_STATE_FILE_BYTES = 512 * 1024
_MAX_SCAN_PAGES_PER_SESSION = 50


def _message_stable_key(msg: Mapping[str, Any]) -> str:
    """Return a parser-independent stable dedupe key (never uses content or sender name)."""
    sid = int(msg.get("server_id") or 0)
    if sid != 0:
        return f"s:{sid}"
    lid = int(msg.get("local_id") or 0)
    ct = int(msg.get("create_time") or 0)
    if lid != 0:
        shard = str(msg.get("shard") or "")
        return f"l:{shard}:{lid}:{ct}"
    mtype = int(msg.get("type") or 0)
    return f"t:{ct}:{mtype}"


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

    def _load_state(self) -> Dict[str, Any]:
        if not self.state_path.is_file():
            return {}
        try:
            with open_private_input(self.state_path, require_owner=False) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.debug("Ignoring unreadable trigger state %s: %s", self.state_path, exc)
            return {}

    def _save_state(self, state: Mapping[str, Any]) -> None:
        payload: Dict[str, Any] = {
            "version": 2,
            "cursors": dict(state.get("cursors") or {}),
            "processed_keys": {
                str(u): {str(k): int(ts) for k, ts in kv.items()}
                for u, kv in (state.get("processed_keys") or {}).items()
                if isinstance(kv, Mapping)
            },
            "legacy_floors": {
                str(u): [int(pair[0]), int(pair[1])]
                for u, pair in (state.get("legacy_floors") or {}).items()
                if isinstance(pair, (list, tuple)) and len(pair) >= 2
            },
            "pruned_floors": {
                str(u): int(ts)
                for u, ts in (state.get("pruned_floors") or {}).items()
                if int(ts) > 0
            },
            "last_fired": dict(state.get("last_fired") or {}),
            "seen_keys": list(state.get("seen_keys") or [])[-_MAX_SEEN_KEYS:],
            "updated_at": int(state.get("updated_at") or int(time.time())),
        }

        # Enforce global entry cap across processed_keys
        total_keys = sum(len(kv) for kv in payload["processed_keys"].values())
        if total_keys > _MAX_TOTAL_PROCESSED_KEYS:
            ranked = sorted(
                (ts, u, k)
                for u, kv in payload["processed_keys"].items()
                for k, ts in kv.items()
            )
            drop_count = total_keys - _MAX_TOTAL_PROCESSED_KEYS
            for ts, u, k in ranked[:drop_count]:
                payload["processed_keys"][u].pop(k, None)
                if ts > 0:
                    payload["pruned_floors"][u] = max(payload["pruned_floors"].get(u, 0), ts)

        # Enforce hard file-size cap on serialized trigger-state.json
        def _dump_bytes() -> bytes:
            return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        raw_bytes = _dump_bytes()
        while len(raw_bytes) > _MAX_STATE_FILE_BYTES:
            ranked = sorted(
                (ts, u, k)
                for u, kv in payload["processed_keys"].items()
                for k, ts in kv.items()
            )
            if ranked:
                drop_n = max(1, len(ranked) // 4)
                for ts, u, k in ranked[:drop_n]:
                    payload["processed_keys"][u].pop(k, None)
                    if ts > 0:
                        payload["pruned_floors"][u] = max(payload["pruned_floors"].get(u, 0), ts)
            elif payload["seen_keys"]:
                payload["seen_keys"] = payload["seen_keys"][max(1, len(payload["seen_keys"]) // 2) :]
            elif payload["last_fired"]:
                oldest = sorted(payload["last_fired"].items(), key=lambda kv: kv[1])
                for k, _ in oldest[: max(1, len(oldest) // 2)]:
                    payload["last_fired"].pop(k, None)
            else:
                break
            raw_bytes = _dump_bytes()

        with private_output(self.state_path, "wb", replace=True) as f:
            f.write(raw_bytes)

    def _seed_session_window(
        self,
        uname: str,
        latest_ct: int,
    ) -> Dict[str, int]:
        """Record existing messages within the lookback window on cold start so they never re-fire."""
        seeded_keys: Dict[str, int] = {}
        if latest_ct <= 0 or self.lookback_seconds <= 0:
            return seeded_keys
        window_start = max(0, latest_ct - self.lookback_seconds)
        page_size = 200
        scan_offset = 0
        for _ in range(_MAX_SCAN_PAGES_PER_SESSION):
            try:
                resp = self.reader.get_messages(
                    uname,
                    limit=page_size,
                    offset=scan_offset,
                    since_time=window_start,
                    order="asc",
                    latest=False,
                    compact=True,
                )
            except Exception:
                break
            batch = list(resp.get("messages", []) if isinstance(resp, Mapping) else [])
            if not batch:
                break
            for m in batch:
                ct = int(m.get("create_time") or 0)
                if ct > latest_ct:
                    continue
                seeded_keys[_message_stable_key(m)] = ct
            if len(batch) < page_size or len(seeded_keys) >= _MAX_PROCESSED_KEYS_PER_SESSION:
                break
            scan_offset += len(batch)
        if len(seeded_keys) > _MAX_PROCESSED_KEYS_PER_SESSION:
            keep = sorted(seeded_keys.items(), key=lambda kv: (kv[1], kv[0]))[
                -_MAX_PROCESSED_KEYS_PER_SESSION:
            ]
            seeded_keys = dict(keep)
        return seeded_keys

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

    def evaluate_once(
        self,
        changed_sessions: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Evaluate newly synced messages against enabled trigger rules."""
        with self._state_lock:
            if self.dry_run:
                return self._evaluate_once_locked(changed_sessions)
            with cross_process_file_lock(self.state_path):
                return self._evaluate_once_locked(changed_sessions)

    def _evaluate_once_locked(
        self,
        changed_sessions: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Execute one trigger evaluation cycle while holding state locks."""
        state = self._load_state()
        initialized = isinstance(state.get("cursors"), dict)
        cursors: Dict[str, List[int]] = dict(state.get("cursors") or {})
        raw_processed = state.get("processed_keys")
        has_v2_processed = isinstance(raw_processed, dict)
        processed_keys: Dict[str, Dict[str, int]] = (
            {
                str(u): {str(k): int(ts) for k, ts in kv.items()}
                for u, kv in raw_processed.items()
                if isinstance(kv, Mapping)
            }
            if has_v2_processed
            else {}
        )
        legacy_floors: Dict[str, List[int]] = {
            str(u): [int(pair[0]), int(pair[1])]
            for u, pair in (state.get("legacy_floors") or {}).items()
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        }
        pruned_floors: Dict[str, int] = {
            str(u): int(ts)
            for u, ts in (state.get("pruned_floors") or {}).items()
            if int(ts) > 0
        }
        # Upgrade any v1 cursor without processed_keys into a legacy_floor so old messages never re-fire
        for u, pair in cursors.items():
            if (
                u not in processed_keys
                and u not in legacy_floors
                and isinstance(pair, list)
                and len(pair) >= 2
            ):
                legacy_floors[u] = [int(pair[0]), int(pair[1])]
                processed_keys[u] = {}
        last_fired: Dict[str, int] = {
            str(k): int(v) for k, v in (state.get("last_fired") or {}).items()
        }
        seen_keys: List[str] = [str(x) for x in (state.get("seen_keys") or [])]
        seen_set = set(seen_keys)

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

        now_ts = int(time.time())
        events: List[Dict[str, Any]] = []
        matched = 0
        fired = 0
        seeded = False

        # Cold-start: establish high-water cursors cleanly without triggering alert storms
        if not initialized and self.backfill_seconds <= 0:
            seeded = True
            for chat in chats:
                uname = str(chat.get("username") or "").strip()
                if not uname:
                    continue
                try:
                    resp = self.reader.get_messages(uname, limit=1, latest=True, compact=True)
                except Exception:
                    continue
                msgs = list(resp.get("messages", []) if isinstance(resp, Mapping) else [])
                if msgs:
                    latest = msgs[-1]
                    latest_ct = int(latest.get("create_time") or now_ts)
                    cursors[uname] = [
                        latest_ct,
                        int(latest.get("server_id") or 0),
                    ]
                    processed_keys[uname] = self._seed_session_window(uname, latest_ct)
                else:
                    cursors[uname] = [int(chat.get("last_timestamp") or now_ts), 0]
                    processed_keys[uname] = {}

            if not self.dry_run:
                self._save_state(
                    {
                        "cursors": cursors,
                        "processed_keys": processed_keys,
                        "legacy_floors": legacy_floors,
                        "pruned_floors": pruned_floors,
                        "last_fired": last_fired,
                        "seen_keys": seen_keys[-_MAX_SEEN_KEYS:],
                        "updated_at": now_ts,
                    }
                )
            return {
                "schema": "wechat.core.triggers.v1",
                "seeded": True,
                "scanned_sessions": len(chats),
                "matched": 0,
                "fired": 0,
                "events": [],
            }

        backfill_cutoff = (now_ts - self.backfill_seconds) if not initialized else 0
        name_index = (
            meta_index.name_index
            if has_policy
            else {}
        )

        for chat in chats:
            uname = str(chat.get("username") or "").strip()
            if not uname:
                continue
            disp = str(chat.get("display_name") or uname).strip() or uname
            is_group = bool(chat.get("is_group")) or uname.lower().endswith(
                ("@chatroom", "@im.chatroom")
            )
            prev_pair = cursors.get(uname)
            if initialized and prev_pair is None:
                # Newly discovered session after initial seed: seed high-water cursor without alert storm
                try:
                    seed_resp = self.reader.get_messages(uname, limit=1, latest=True, compact=True)
                except Exception:
                    continue
                seed_msgs = list(seed_resp.get("messages", []) if isinstance(seed_resp, Mapping) else [])
                if seed_msgs:
                    latest_m = seed_msgs[-1]
                    latest_ct = int(latest_m.get("create_time") or now_ts)
                    cursors[uname] = [
                        latest_ct,
                        int(latest_m.get("server_id") or 0),
                    ]
                    processed_keys[uname] = self._seed_session_window(uname, latest_ct)
                else:
                    cursors[uname] = [int(chat.get("last_timestamp") or now_ts), 0]
                    processed_keys[uname] = {}
                continue

            prev_tuple = (
                (int(prev_pair[0]), int(prev_pair[1]))
                if isinstance(prev_pair, list) and len(prev_pair) >= 2
                else (backfill_cutoff - 1, -1)
            )
            session_processed = processed_keys.setdefault(uname, {})
            raw_legacy = legacy_floors.get(uname)
            legacy_floor: Optional[Tuple[int, int]] = (
                (int(raw_legacy[0]), int(raw_legacy[1]))
                if isinstance(raw_legacy, list) and len(raw_legacy) >= 2
                else None
            )
            pruned_floor = int(pruned_floors.get(uname, 0))
            if prev_tuple[0] > 0:
                window_start = max(0, prev_tuple[0] - self.lookback_seconds, pruned_floor)
            else:
                window_start = max(backfill_cutoff, pruned_floor)
            since_q: Optional[int] = window_start if window_start > 0 else None

            high_ct, high_sid = prev_tuple
            unprocessed_handled = 0
            backlog_remaining = False
            page_size = min(1000, max(self.messages_per_session * 2, 100))
            scan_offset = 0

            for _ in range(_MAX_SCAN_PAGES_PER_SESSION):
                try:
                    resp = self.reader.get_messages(
                        uname,
                        limit=page_size,
                        offset=scan_offset,
                        since_time=since_q,
                        order="asc",
                        latest=False,
                        compact=True,
                    )
                except Exception:
                    break

                page_msgs = list(resp.get("messages", []) if isinstance(resp, Mapping) else [])
                if not page_msgs:
                    break

                for msg in page_msgs:
                    ct = int(msg.get("create_time") or 0)
                    sid = int(msg.get("server_id") or 0)
                    msg_key = _message_stable_key(msg)

                    if msg_key in session_processed:
                        continue
                    if legacy_floor is not None and (ct, sid) <= legacy_floor:
                        session_processed[msg_key] = ct
                        continue
                    if unprocessed_handled >= self.messages_per_session:
                        backlog_remaining = True
                        break

                    unprocessed_handled += 1
                    if (ct, sid) > (high_ct, high_sid):
                        high_ct, high_sid = ct, sid
                    session_processed[msg_key] = ct

                    eval_msg: Optional[Mapping[str, Any]] = msg
                    if has_policy and self.privacy_policy is not None:
                        filtered_list = self.privacy_policy.filter_messages(
                            [msg],
                            session_meta_map=meta_map,
                            name_index=name_index,
                        )
                        if not filtered_list:
                            continue
                        eval_msg = filtered_list[0]
                        suid = str(eval_msg.get("sender_wxid") or "").strip()
                        sname = str(eval_msg.get("sender") or "").strip()
                        if self.privacy_policy._is_person_excluded(
                            suid, sname, meta_map, name_index
                        ):
                            continue

                    for rule in self.rules:
                        if not rule.matches(
                            eval_msg,
                            session=uname,
                            session_display_name=disp,
                            is_group=is_group,
                            self_wxid=self.self_wxid,
                            self_names=self.self_names,
                        ):
                            continue

                        matched += 1
                        dedupe_key = f"{rule.name}|{uname}|{msg_key}"
                        legacy_dedupe_key = f"{rule.name}|{uname}|{sid}|{ct}"
                        if dedupe_key in seen_set or legacy_dedupe_key in seen_set:
                            continue
                        cd_key = f"{rule.name}|{uname}"
                        last_ts = last_fired.get(cd_key, 0)
                        if rule.cooldown_seconds > 0 and (now_ts - last_ts) < rule.cooldown_seconds:
                            continue

                        ev = {
                            "rule": rule.name,
                            "action": rule.action,
                            "session": uname,
                            "session_display_name": disp,
                            "sender": _clean_text(
                                eval_msg.get("sender") or eval_msg.get("sender_wxid") or "",
                                max_len=60,
                            ),
                            "sender_wxid": str(eval_msg.get("sender_wxid") or ""),
                            "server_id": sid,
                            "timestamp": ct,
                            "preview": _clean_text(
                                redact_sensitive(str(eval_msg.get("content") or "")), max_len=200
                            ),
                        }
                        try:
                            outcome = self._dispatch_action(rule, ev)
                            ev["outcome"] = outcome
                            fired += 1
                            last_fired[cd_key] = now_ts
                            seen_set.add(dedupe_key)
                            seen_keys.append(dedupe_key)
                        except Exception as exc:
                            ev["outcome"] = "error"
                            ev["error"] = redact_sensitive(str(exc))
                        events.append(ev)

                if backlog_remaining or len(page_msgs) < page_size:
                    break
                scan_offset += len(page_msgs)

            if (high_ct, high_sid) > prev_tuple:
                cursors[uname] = [high_ct, high_sid]
            elif uname not in cursors and high_ct >= 0:
                cursors[uname] = [high_ct, max(0, high_sid)]

            if legacy_floor is not None and (not backlog_remaining or high_ct > legacy_floor[0]):
                legacy_floors.pop(uname, None)

            # Prune processed keys outside the lookback window and enforce per-session cap
            if high_ct > 0:
                prune_cutoff = max(0, high_ct - self.lookback_seconds)
                if pruned_floor > 0 and prune_cutoff >= pruned_floor:
                    pruned_floors.pop(uname, None)
                stale = [k for k, ts in session_processed.items() if ts < prune_cutoff]
                for k in stale:
                    session_processed.pop(k, None)
            if len(session_processed) > _MAX_PROCESSED_KEYS_PER_SESSION:
                ordered_keys = sorted(session_processed.items(), key=lambda kv: (kv[1], kv[0]))
                drop_n = len(ordered_keys) - _MAX_PROCESSED_KEYS_PER_SESSION
                max_evicted_ts = 0
                for k, ts in ordered_keys[:drop_n]:
                    session_processed.pop(k, None)
                    if ts > max_evicted_ts:
                        max_evicted_ts = ts
                if max_evicted_ts > 0:
                    pruned_floors[uname] = max(pruned_floors.get(uname, 0), max_evicted_ts)

        if not self.dry_run:
            self._save_state(
                {
                    "cursors": cursors,
                    "processed_keys": processed_keys,
                    "legacy_floors": legacy_floors,
                    "pruned_floors": pruned_floors,
                    "last_fired": last_fired,
                    "seen_keys": seen_keys[-_MAX_SEEN_KEYS:],
                    "updated_at": now_ts,
                }
            )
        return {
            "schema": "wechat.core.triggers.v1",
            "seeded": seeded,
            "scanned_sessions": len(chats),
            "matched": matched,
            "fired": fired,
            "events": events,
        }

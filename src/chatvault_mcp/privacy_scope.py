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

"""Canonical privacy policy provider, session metadata index, and filtering helpers."""
from __future__ import annotations

from collections import deque
import contextlib
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from chatvault_mcp.db.shards import consistent_read, md5_table
from chatvault_mcp.privacy import ForwardSummary, PrivacyPolicy

logger = logging.getLogger("chatvault_mcp.privacy_scope")

_GROUP_SUFFIXES = ("@chatroom", "@im.chatroom")
_ENV_POLICY_KEYS = (
    "CHATVAULT_EXCLUDED_CONTACTS",
    "CHATVAULT_EXCLUDED_GROUPS",
    "CHATVAULT_EXCLUDED_TAGS",
    "WECHAT_EXCLUDED_CONTACTS",
    "WECHAT_EXCLUDED_GROUPS",
    "WECHAT_EXCLUDED_TAGS",
)
_CFG_POLICY_KEYS = (
    "excluded_contacts",
    "excluded_groups",
    "excluded_tags",
)
_MAX_METADATA_BATCHES = 500
_METADATA_BATCH_SIZE = 1000


class PrivacyMetadataError(RuntimeError):
    """Raised when privacy metadata cannot be loaded reliably (fail-closed)."""


def _freeze_policy_value(value: Any) -> Any:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, Iterable):
        frozen: List[Any] = []
        for item in value:
            if item is None or isinstance(item, (str, int, float, bool)):
                frozen.append(item)
            else:
                frozen.append(str(item))
        return tuple(frozen)
    return value


def _extract_config_field(config: Any, key: str) -> Any:
    if config is None:
        return None
    if isinstance(config, Mapping):
        if key in config and config[key] is not None:
            return config[key]
        nested = config.get("privacy")
        if isinstance(nested, Mapping) and key in nested:
            return nested[key]
        return None
    return getattr(config, key, None)


class PolicyProvider:
    """Thread-safe cached PrivacyPolicy provider reading env, config, and optional config_path atomically."""

    def __init__(
        self,
        config: Optional[Any] = None,
        *,
        env: Optional[Mapping[str, str]] = None,
        config_path: Optional[Union[Path, str]] = None,
    ) -> None:
        self._config = config
        self._env = env
        raw_path = config_path if config_path is not None else getattr(config, "config_file", None)
        self._config_path: Optional[Path] = Path(raw_path).expanduser() if raw_path else None
        self._lock = threading.Lock()
        self._initial_in_mem: Tuple[Any, ...] = tuple(
            _freeze_policy_value(_extract_config_field(config, k)) for k in _CFG_POLICY_KEYS
        )
        self._require_file: bool = bool(
            config_path is not None
            or (
                self._config_path is not None
                and (self._config_path.exists() or self._config_path.is_symlink())
            )
        )
        self._cache_key: Optional[Tuple[Any, ...]] = None
        self._policy: PrivacyPolicy = PrivacyPolicy()

    def _file_sig(self) -> Optional[Tuple[int, int, int, int, int, int, int]]:
        if self._config_path is None:
            return None
        path = self._config_path
        try:
            if path.is_symlink():
                self._cache_key = None
                raise PrivacyMetadataError("Refusing symlink config file during privacy evaluation")
            st = path.stat()
            self._require_file = True
            return (
                st.st_mtime_ns,
                st.st_ctime_ns,
                st.st_size,
                st.st_ino,
                st.st_mode,
                st.st_uid,
                st.st_gid,
            )
        except FileNotFoundError:
            if self._require_file:
                self._cache_key = None
                raise PrivacyMetadataError("Config file missing during privacy evaluation") from None
            return None
        except OSError as exc:
            self._cache_key = None
            raise PrivacyMetadataError(f"Failed to stat config file: {type(exc).__name__}") from exc

    def get(self) -> PrivacyPolicy:
        """Return a PrivacyPolicy consistent with an atomic snapshot of env + config (+ live config file)."""
        with self._lock:
            env_map: Mapping[str, str] = os.environ if self._env is None else self._env
            env_snap = tuple(env_map.get(k) for k in _ENV_POLICY_KEYS)
            in_mem_snap = tuple(
                _freeze_policy_value(_extract_config_field(self._config, k))
                for k in _CFG_POLICY_KEYS
            )
            file_sig = self._file_sig()
            use_disk = file_sig is not None and (
                self._config is None or in_mem_snap == self._initial_in_mem
            )
            cache_key = (env_snap, file_sig if use_disk else in_mem_snap, use_disk)
            if self._cache_key != cache_key:
                snap_env: Dict[str, str] = {
                    k: v for k, v in zip(_ENV_POLICY_KEYS, env_snap) if v is not None
                }
                if use_disk and self._config_path is not None:
                    from chatvault_mcp.config import (
                        _extract_privacy_and_live_settings,
                        _read_config_file_strict,
                    )

                    try:
                        _, json_cfg = _read_config_file_strict(
                            config_file=self._config_path, require_explicit=True
                        )
                        parsed = _extract_privacy_and_live_settings(json_cfg, env=snap_env)
                    except Exception as exc:
                        self._cache_key = None
                        raise PrivacyMetadataError(
                            f"Invalid privacy config file: {type(exc).__name__}"
                        ) from exc
                    snap_cfg = {k: parsed[k] for k in _CFG_POLICY_KEYS}
                else:
                    snap_cfg = {k: v for k, v in zip(_CFG_POLICY_KEYS, in_mem_snap)}
                self._policy = PrivacyPolicy.from_env_and_config(snap_cfg, env=snap_env)
                self._cache_key = cache_key
            return self._policy

    def invalidate(self) -> None:
        """Clear cached policy so the next get() recomputes from env + config."""
        with self._lock:
            self._cache_key = None

    def __call__(self) -> PrivacyPolicy:
        return self.get()


def _first_nonempty(*vals: Any) -> str:
    for val in vals:
        text = str(val or "").strip()
        if text:
            return text
    return ""


def _merge_tags(*tag_sources: Any) -> List[str]:
    merged: List[str] = []
    for src in tag_sources:
        if isinstance(src, str):
            items: Iterable[Any] = src.split(",")
        elif isinstance(src, (list, tuple, set)):
            items = src
        else:
            continue
        for item in items:
            tag = str(item or "").strip()
            if tag and tag not in merged:
                merged.append(tag)
    return merged


def _merge_meta_entry(
    existing: Mapping[str, Any], incoming: Mapping[str, Any]
) -> Dict[str, Any]:
    """Merge metadata entries without overwriting populated fields with blanks or Msg_ hashes."""
    out = dict(existing)
    ex_uname = str(out.get("username") or "").strip()
    in_uname = str(incoming.get("username") or "").strip()
    if (
        (not ex_uname or ex_uname.startswith("Msg_"))
        and in_uname
        and not in_uname.startswith("Msg_")
    ):
        out["username"] = in_uname
    for field in ("remark", "nick_name", "alias", "display_name"):
        ex_val = str(out.get(field) or "").strip()
        in_val = str(incoming.get(field) or "").strip()
        if (
            (not ex_val or ex_val.startswith("Msg_"))
            and in_val
            and not in_val.startswith("Msg_")
        ):
            out[field] = in_val
    out["tags"] = _merge_tags(out.get("tags"), incoming.get("tags"))
    out["is_group"] = bool(out.get("is_group")) or bool(incoming.get("is_group"))
    return out


def _load_contact_metadata(contact_db: Any) -> Tuple[Dict[str, List[str]], Dict[str, set[Tuple[str, str]]]]:
    """Load contact tags and room aliases from contact.db, failing closed on symlink or SQLite read error."""
    if not isinstance(contact_db, Path):
        return {}, {}
    if contact_db.is_symlink():
        raise PrivacyMetadataError("Refusing symlink contact.db during privacy evaluation")
    if not contact_db.is_file():
        return {}, {}

    aliases: Dict[str, set[Tuple[str, str]]] = {}
    tags_by_user: Dict[str, List[str]] = {}
    try:
        with contextlib.closing(
            sqlite3.connect(
                f"{contact_db.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=15.0,
            )
        ) as db:
            db.execute("PRAGMA busy_timeout = 15000;")
            db.row_factory = sqlite3.Row
            cols = {r[1] for r in db.execute("PRAGMA table_info(contact);").fetchall()}
            if "tags" in cols and "username" in cols:
                for row in db.execute(
                    "SELECT username, tags FROM contact WHERE tags IS NOT NULL AND tags != '';"
                ).fetchall():
                    uname = str(row["username"] or "").strip()
                    raw_tags = str(row["tags"] or "").strip()
                    if uname and raw_tags:
                        tags_by_user[uname] = [
                            t.strip() for t in raw_tags.split(",") if t.strip()
                        ]
            member_cols = {r[1] for r in db.execute("PRAGMA table_info(chatroom_member)")}
            room_cols = {r[1] for r in db.execute("PRAGMA table_info(chat_room)")}
            if {"room_id", "member_id"} <= member_cols and {"id", "username"} <= room_cols:
                # member_id refers to name2id when available. Contact ids are a separate namespace.
                if "username" in {r[1] for r in db.execute("PRAGMA table_info(name2id)")}:
                    join = "name2id c ON c.rowid=m.member_id"
                elif {"id", "username"} <= cols:
                    join = "contact c ON c.id=m.member_id"
                else:
                    return tags_by_user, aliases
                for field in member_cols & {"alias", "display_name", "nick_name", "nickname"}:
                    for room, uid, alias in db.execute(
                        f"SELECT r.username, c.username, m.{field} FROM chatroom_member m "
                        f"JOIN chat_room r ON r.id=m.room_id JOIN {join} WHERE m.{field} != ''"
                    ):
                        if room and uid and alias:
                            aliases.setdefault(uid, set()).add((room, alias))
    except sqlite3.Error as exc:
        raise PrivacyMetadataError(
            f"Failed to read contact metadata for privacy evaluation: {type(exc).__name__}"
        ) from exc
    return tags_by_user, aliases


def _paginate_reader_items(
    fetch_fn: Callable[..., Any],
    *,
    label: str,
    batch_size: int = _METADATA_BATCH_SIZE,
    max_batches: int = _MAX_METADATA_BATCHES,
) -> List[Mapping[str, Any]]:
    """Exhaustively paginate a reader list method without truncating at 2000 items."""
    collected: List[Mapping[str, Any]] = []
    seen_usernames: set[str] = set()
    offset = 0
    for _ in range(max_batches):
        try:
            batch = fetch_fn(limit=batch_size, offset=offset)
        except TypeError:
            if offset > 0:
                break
            try:
                batch = fetch_fn(limit=batch_size)
            except Exception as exc:
                raise PrivacyMetadataError(
                    f"Failed to load {label} for privacy evaluation: {type(exc).__name__}"
                ) from exc
        except Exception as exc:
            raise PrivacyMetadataError(
                f"Failed to load {label} for privacy evaluation: {type(exc).__name__}"
            ) from exc

        if not batch or not isinstance(batch, Iterable) or isinstance(batch, (str, bytes, Mapping)):
            break
        batch_items = [item for item in batch if isinstance(item, Mapping)]
        if not batch_items:
            break

        new_usernames = 0
        for item in batch_items:
            uname = str(item.get("username") or "").strip()
            if uname:
                if uname not in seen_usernames:
                    seen_usernames.add(uname)
                    new_usernames += 1
            collected.append(item)

        if len(batch_items) < batch_size:
            break
        # Guard against test stubs that ignore offset and return the same page forever.
        if offset > 0 and seen_usernames and new_usernames == 0:
            break
        offset += len(batch_items)
    return collected


def _build_all_name_index(
    meta_map: Mapping[str, Mapping[str, Any]],
) -> Dict[str, List[Mapping[str, Any]]]:
    """Build O(1) casefolded lookup from username/display/remark/nick/alias -> entries."""
    index: Dict[str, List[Mapping[str, Any]]] = {}
    seen_by_key: Dict[str, set[str]] = {}
    for entry in meta_map.values():
        if not isinstance(entry, Mapping):
            continue
        uname = str(entry.get("username") or "").strip()
        dedup_id = uname or str(id(entry))
        for field in ("username", "display_name", "remark", "nick_name", "nickname", "alias"):
            val = str(entry.get(field) or "").strip().casefold()
            if not val:
                continue
            seen = seen_by_key.setdefault(val, set())
            if dedup_id in seen:
                continue
            seen.add(dedup_id)
            index.setdefault(val, []).append(entry)
    return index


class SessionMetaIndex:
    """Canonical session/contact metadata index with O(1) name lookup and Msg_<md5> aliases."""

    def __init__(
        self,
        meta_map: Dict[str, Dict[str, Any]],
        *,
        name_index: Optional[Dict[str, List[Mapping[str, Any]]]] = None,
        all_name_index: Optional[Dict[str, List[Mapping[str, Any]]]] = None,
    ) -> None:
        self.sessions: Dict[str, Mapping[str, Any]] = {}
        self.meta_map: Dict[str, Dict[str, Any]] = meta_map
        self.name_index: Dict[str, List[Mapping[str, Any]]] = (
            name_index
            if name_index is not None
            else PrivacyPolicy().build_name_meta_index(meta_map)
        )
        self.all_name_index: Dict[str, List[Mapping[str, Any]]] = (
            all_name_index if all_name_index is not None else _build_all_name_index(meta_map)
        )

    @classmethod
    def empty(cls) -> SessionMetaIndex:
        return cls({}, name_index={}, all_name_index={})

    @classmethod
    def build(
        cls,
        reader: Any,
        *,
        include_chats: bool = True,
        policy: Optional[PrivacyPolicy] = None,
    ) -> SessionMetaIndex:
        """Build canonical meta-map combining all contacts, tags, chats, and Msg_<md5> aliases.

        Fails closed by raising ``PrivacyMetadataError`` if metadata sources fail to load.
        """
        if policy is not None and policy.is_empty:
            return cls.empty()

        contact_cache: Dict[str, Dict[str, Any]] = {}
        extra_known_users: set[str] = set()

        sender = getattr(reader, "sender", None)
        if sender is not None:
            snapshot_fn = getattr(sender, "snapshot_contacts", None)
            if callable(snapshot_fn):
                try:
                    snap = snapshot_fn()
                except Exception as exc:
                    raise PrivacyMetadataError(
                        f"Failed to load sender contacts for privacy evaluation: {type(exc).__name__}"
                    ) from exc
                if isinstance(snap, Mapping):
                    for uname, info in snap.items():
                        u = str(uname or "").strip()
                        if u and isinstance(info, Mapping):
                            contact_cache[u] = dict(info)
                snap_n2i_fn = getattr(sender, "snapshot_name2id", None)
                if callable(snap_n2i_fn):
                    try:
                        n2i_snap = snap_n2i_fn()
                        if isinstance(n2i_snap, Mapping):
                            for shard_map in n2i_snap.values():
                                if isinstance(shard_map, Mapping):
                                    for uname in shard_map.values():
                                        u = str(uname or "").strip()
                                        if u:
                                            extra_known_users.add(u)
                    except Exception as exc:
                        raise PrivacyMetadataError(
                            f"Failed to load Name2Id mappings for privacy evaluation: {type(exc).__name__}"
                        ) from exc
            else:
                raw_cache = getattr(sender, "_contact_cache", None)
                if isinstance(raw_cache, Mapping):
                    ensure_fn = getattr(sender, "_ensure_loaded", None)
                    if callable(ensure_fn):
                        try:
                            ensure_fn()
                        except Exception as exc:
                            raise PrivacyMetadataError(
                                f"Failed to load sender contacts for privacy evaluation: {type(exc).__name__}"
                            ) from exc
                    lock = getattr(sender, "_lock", None)
                    if lock is not None:
                        with lock:
                            raw_copy = dict(getattr(sender, "_contact_cache", {}) or {})
                    else:
                        raw_copy = dict(getattr(sender, "_contact_cache", {}) or {})
                    for uname, info in raw_copy.items():
                        u = str(uname or "").strip()
                        if u and isinstance(info, Mapping):
                            contact_cache[u] = dict(info)

        # Fallback to full paginated list_contacts when sender cache is unavailable/empty
        # (e.g., lightweight test/mock readers or custom HistoryReader implementations).
        if not contact_cache:
            list_contacts_fn = getattr(reader, "list_contacts", None)
            if callable(list_contacts_fn):
                for row in _paginate_reader_items(list_contacts_fn, label="contacts"):
                    uname = str(row.get("username") or "").strip()
                    if not uname:
                        continue
                    existing = contact_cache.get(uname)
                    if existing is None:
                        contact_cache[uname] = dict(row)
                    else:
                        contact_cache[uname] = _merge_meta_entry(existing, row)

        contact_db = getattr(reader, "contact_db", None)
        tags_by_user, group_aliases = _load_contact_metadata(contact_db)

        chats_by_user: Dict[str, Mapping[str, Any]] = {}
        if include_chats:
            list_chats_fn = getattr(reader, "list_chats", None)
            if callable(list_chats_fn):
                for chat in _paginate_reader_items(list_chats_fn, label="chats"):
                    uname = str(chat.get("username") or "").strip()
                    if not uname:
                        continue
                    prev_chat = chats_by_user.get(uname)
                    if prev_chat is None:
                        chats_by_user[uname] = chat
                    else:
                        chats_by_user[uname] = _merge_meta_entry(prev_chat, chat)

        all_non_msg_users = (
            set(contact_cache) | set(tags_by_user) | set(group_aliases) | set(chats_by_user) | extra_known_users
        )
        reverse_md5: Dict[str, str] = {}
        for uname in all_non_msg_users:
            if uname and not uname.startswith("Msg_"):
                reverse_md5[md5_table(uname)] = uname

        msg_chat_by_canon: Dict[str, Mapping[str, Any]] = {}
        unmapped_msg_chats: List[str] = []
        for key, chat in chats_by_user.items():
            if key.startswith("Msg_"):
                canon = reverse_md5.get(key)
                if canon:
                    msg_chat_by_canon[canon] = chat
                else:
                    unmapped_msg_chats.append(key)

        canonical_users = sorted(
            u
            for u in (
                set(contact_cache)
                | set(tags_by_user)
                | set(group_aliases)
                | set(chats_by_user)
                | set(msg_chat_by_canon)
            )
            if u and not u.startswith("Msg_")
        )

        # Pass 1: build canonical non-Msg_ entries (plus unmapped standalone Msg_ entries).
        meta_map: Dict[str, Dict[str, Any]] = {}
        for uname in canonical_users:
            info = contact_cache.get(uname, {})
            chat = chats_by_user.get(uname, {})
            msg_chat = msg_chat_by_canon.get(uname, {})
            tbl = md5_table(uname)

            chat_disp = _first_nonempty(chat.get("display_name"))
            if chat_disp == tbl:
                chat_disp = ""
            info_disp = _first_nonempty(info.get("display_name"))
            if info_disp == tbl:
                info_disp = ""
            msg_disp = _first_nonempty(msg_chat.get("display_name"))
            if msg_disp == tbl:
                msg_disp = ""

            remark = _first_nonempty(chat.get("remark"), info.get("remark"), msg_chat.get("remark"))
            nick_name = _first_nonempty(
                chat.get("nick_name"),
                chat.get("nickname"),
                info.get("nick_name"),
                info.get("nickname"),
                msg_chat.get("nick_name"),
                msg_chat.get("nickname"),
            )
            alias = _first_nonempty(chat.get("alias"), info.get("alias"), msg_chat.get("alias"))
            display_name = _first_nonempty(
                chat_disp, info_disp, remark, nick_name, alias, msg_disp, uname
            )
            tags = _merge_tags(
                chat.get("tags"),
                info.get("tags"),
                tags_by_user.get(uname),
                msg_chat.get("tags"),
            )
            is_group = (
                bool(chat.get("is_group") or info.get("is_group") or msg_chat.get("is_group"))
                or uname.lower().endswith(_GROUP_SUFFIXES)
            )
            meta_map[uname] = {
                "username": uname,
                "display_name": display_name,
                "remark": remark,
                "nick_name": nick_name,
                "alias": alias,
                "tags": tags,
                "is_group": is_group,
            }

            if uname not in contact_cache:
                meta_map[uname]["is_contact"] = False
            if uname in group_aliases:
                meta_map[uname]["group_aliases"] = sorted(group_aliases[uname])

        for msg_key in unmapped_msg_chats:
            chat = chats_by_user[msg_key]
            remark = _first_nonempty(chat.get("remark"))
            nick_name = _first_nonempty(chat.get("nick_name"), chat.get("nickname"))
            alias = _first_nonempty(chat.get("alias"))
            display_name = _first_nonempty(
                chat.get("display_name"), remark, nick_name, alias, msg_key
            )
            meta_map[msg_key] = {
                "username": msg_key,
                "display_name": display_name,
                "remark": remark,
                "nick_name": nick_name,
                "alias": alias,
                "tags": _merge_tags(chat.get("tags")),
                "is_group": bool(chat.get("is_group")),
            }

        # Pass 2: attach Msg_<md5> table aliases without clobbering richer canonical fields.
        for uname in canonical_users:
            tbl = md5_table(uname)
            canon_entry = meta_map[uname]
            if tbl in meta_map:
                meta_map[tbl] = _merge_meta_entry(meta_map[tbl], canon_entry)
            else:
                meta_map[tbl] = canon_entry

        person_name_index = (policy or PrivacyPolicy()).build_name_meta_index(meta_map)
        all_name_index = _build_all_name_index(meta_map)
        index = cls(meta_map, name_index=person_name_index, all_name_index=all_name_index)
        index.sessions = chats_by_user
        return index

    def resolve_matches_by_name(self, identifier: str) -> List[Mapping[str, Any]]:
        ident = str(identifier or "").strip()
        if not ident:
            return []
        direct = self.meta_map.get(ident)
        if direct is not None:
            return [direct]
        return list(self.all_name_index.get(ident.casefold(), ()))


MetaSource = Union[SessionMetaIndex, Mapping[str, Mapping[str, Any]]]


def _unwrap_meta(
    meta: MetaSource,
) -> Tuple[
    Mapping[str, Mapping[str, Any]],
    Optional[Mapping[str, List[Mapping[str, Any]]]],
    Optional[Mapping[str, List[Mapping[str, Any]]]],
]:
    if isinstance(meta, SessionMetaIndex):
        return meta.meta_map, meta.name_index, meta.all_name_index
    return meta, None, None


def resolve_meta_matches_by_name(
    identifier: str, meta: MetaSource
) -> List[Mapping[str, Any]]:
    """Resolve an identifier/display name/remark/nickname/alias to metadata entries."""
    if isinstance(meta, SessionMetaIndex):
        return meta.resolve_matches_by_name(identifier)
    ident = str(identifier or "").strip()
    if not ident:
        return []
    direct = meta.get(ident)
    if direct is not None:
        return [direct]
    ident_cf = ident.casefold()
    matches: List[Mapping[str, Any]] = []
    seen_users: set[str] = set()
    for entry in meta.values():
        uname = str(entry.get("username") or "").strip()
        if not uname or uname in seen_users:
            continue
        if any(
            str(entry.get(k) or "").strip().casefold() == ident_cf
            for k in ("username", "display_name", "remark", "nick_name", "nickname", "alias")
        ):
            seen_users.add(uname)
            matches.append(entry)
    return matches


def is_session_excluded(
    policy: PrivacyPolicy,
    session_id: str,
    meta: MetaSource,
    *,
    extra_display: str = "",
    extra_remark: str = "",
    extra_nick: str = "",
    extra_alias: str = "",
    extra_tags: Any = None,
    is_group: Optional[bool] = None,
) -> bool:
    """Return True if a session or contact identifier is excluded under policy + metadata."""
    if policy.is_empty:
        return False
    meta_map, _, _ = _unwrap_meta(meta)
    entry = meta_map.get(session_id) or {}
    resolved_is_group = (
        is_group
        if is_group is not None
        else (entry["is_group"] if isinstance(entry.get("is_group"), bool) else None)
    )
    canonical_id = str(entry.get("username") or session_id)
    # 1. Check authoritative contact/session metadata without letting snapshot extras shadow it.
    if policy.is_excluded(
        canonical_id,
        display_name=str(entry.get("display_name") or ""),
        remark=str(entry.get("remark") or ""),
        tags=entry.get("tags"),
        nick_name=str(entry.get("nick_name") or entry.get("nickname") or ""),
        alias=str(entry.get("alias") or ""),
        is_group=resolved_is_group,
    ):
        return True
    # 2. Also check snapshot/extra attributes independently so stale names in policy still hide.
    if any(
        (
            extra_display,
            extra_remark,
            extra_nick,
            extra_alias,
            extra_tags is not None,
        )
    ):
        if policy.is_excluded(
            canonical_id,
            display_name=extra_display,
            remark=extra_remark,
            tags=extra_tags,
            nick_name=extra_nick,
            alias=extra_alias,
            is_group=resolved_is_group,
        ):
            return True
    return False


def filter_session(
    policy: PrivacyPolicy, sess: Mapping[str, Any], meta: SessionMetaIndex, query: str = "",
    *, require_visible_preview: bool = False,
) -> Optional[Dict[str, Any]]:
    """Match only visible session fields, before applying pagination."""
    uid = str(sess.get("username") or sess.get("session_id") or sess.get("session") or "")
    if is_session_excluded(
        policy, uid, meta, extra_display=str(sess.get("display_name") or ""),
        extra_remark=str(sess.get("remark") or ""), extra_nick=str(sess.get("nick_name") or sess.get("nickname") or ""),
        extra_alias=str(sess.get("alias") or ""), extra_tags=sess.get("tags", sess.get("labels")), is_group=sess.get("is_group"),
    ):
        return None
    snapshot = meta.sessions.get(uid, {})
    probe = dict(sess)
    if "last_msg_sender" not in probe and snapshot.get("last_msg_sender"):
        probe["last_msg_sender"] = snapshot["last_msg_sender"]
    if not policy.is_empty and "summary" in probe and isinstance(snapshot.get("summary"), ForwardSummary):
        probe["summary"] = snapshot["summary"]
    clean, preview_hidden = policy.sanitize_session_with_status(probe, meta.meta_map, _name_index=meta.name_index)
    if "last_msg_sender" not in sess:
        clean.pop("last_msg_sender", None)
    if preview_hidden:
        if require_visible_preview:
            return None
        for key in ("summary", "last_timestamp", "last_time", "unread_count"):
            clean.pop(key, None)
    needle = query.strip().casefold()
    if needle:
        entry = meta.meta_map.get(uid) or {}
        fields = [clean.get(k) or entry.get(k) for k in ("username", "display_name", "remark", "nick_name", "alias")]
        if not preview_hidden:
            fields.append(clean.get("summary"))
        if not any(needle in str(field).casefold() for field in fields if field):
            return None
    return clean


def recent_visible_messages(
    reader: Any, policy: PrivacyPolicy, session: str, meta: SessionMetaIndex, limit: int,
    *, since: Optional[int] = None, compact: bool = False,
    max_scan: Optional[int] = None, scan_info: Optional[Dict[str, bool]] = None,
) -> list[dict]:
    """Read backward until the chronological preview contains enough visible rows."""
    visible = []
    cursor = None
    scanned = 0
    batch_sz = min(200, max(limit * 4, 32)) if max_scan is not None else max(32, limit)
    while len(visible) < limit and (max_scan is None or scanned < max_scan):
        take = min(batch_sz, max_scan - scanned) if max_scan is not None else batch_sz
        pairs, more = reader.fetch_message_keyset_batch(
            session, limit=take, desc=True, since_time=since, compact=compact, after_key=cursor,
        )
        if not pairs:
            break
        scanned += len(pairs)
        for _, raw in pairs:
            row = policy.filter_message(raw, meta.meta_map, session=session, _name_index=meta.name_index)
            if row is not None:
                visible.append(row)
                if len(visible) == limit:
                    break
        if not more or cursor == pairs[-1][0]:
            break
        if max_scan is not None and len(visible) < limit and scanned >= max_scan:
            if scan_info is not None:
                scan_info["scan_limit_reached"] = True
            break
        cursor = pairs[-1][0]
        if max_scan is not None:
            batch_sz = min(200, batch_sz * 2)
    return list(reversed(visible))


def resolve_visible_session(
    reader: Any, policy: PrivacyPolicy, query: str, limit: int, *, allowed_sessions=None
) -> Dict[str, Any]:
    """Filter before ranking so even limit=1 preserves ambiguity among visible matches."""
    options = {} if allowed_sessions is None else {"allowed_sessions": allowed_sessions}
    if not policy.is_empty:
        meta = SessionMetaIndex.build(reader, policy=policy)
        options["candidate_filter"] = lambda row: filter_session(policy, row, meta)
    return reader.resolve_session(query, limit=limit, **options)


def excluded_search_sessions(policy: PrivacyPolicy, meta: MetaSource) -> List[str]:
    """Skip known hidden tables before paging. Sender filtering still runs on each hit."""
    if policy.is_empty:
        return []
    mapping, _, _ = _unwrap_meta(meta)
    return [
        sid for sid in mapping
        if sid and not sid.startswith("Msg_") and is_session_excluded(policy, sid, mapping)
    ]


def is_target_excluded(
    policy: PrivacyPolicy,
    target: str,
    meta: MetaSource,
    *,
    extra_display: str = "",
    is_group: Optional[bool] = None,
) -> bool:
    """Return True if a target wxid, Msg_<md5>, or display/remark/nick/alias is excluded."""
    if policy.is_empty:
        return False
    meta_map, _, _ = _unwrap_meta(meta)
    t = str(target or "").strip()
    if is_session_excluded(
        policy, t, meta_map, extra_display=extra_display, is_group=is_group
    ):
        return True
    if t and t not in meta_map:
        for entry in resolve_meta_matches_by_name(t, meta):
            uname = str(entry.get("username") or "")
            if is_session_excluded(policy, uname, meta_map, is_group=is_group):
                return True
    return False


def _is_chat_record_favorite(fav: Mapping[str, Any]) -> bool:
    return fav.get("type") in (14, 17) or str(fav.get("type_name") or "").strip().lower() in (
        "chat_log",
        "chat_record",
    )


def _node_source_ids_and_names(node: Mapping[str, Any]) -> Tuple[List[str], List[str], List[str]]:
    person_ids, chat_ids = [], []
    for raw in (*node.get("_source_person_ids", ()), *node.get("_source_from_users", ()),
                *node.get("source_from_users", ()), node.get("from_user"), node.get("sender_wxid")):
        if val := str(raw or "").strip():
            (chat_ids if val.lower().endswith(("@chatroom", "@im.chatroom")) else person_ids).append(val)
    for raw in (*node.get("_source_chats", ()), *node.get("source_chats", ()),
                node.get("chat"), node.get("session")):
        if val := str(raw or "").strip():
            chat_ids.append(val)
    names = [
        val for raw in (*node.get("_source_names", ()), *(node.get(k) for k in (
            "source_name", "from_name", "sender", "sender_name", "author")))
        if (val := str(raw or "").strip())
    ]
    return person_ids, chat_ids, names


def _favorite_node_excluded(
    policy: PrivacyPolicy,
    node: Mapping[str, Any],
    meta: MetaSource,
    *,
    depth: int = 0,
    check_nested_items: bool = True,
) -> bool:
    if depth > 4:
        return False
    node_tags = node.get("tags")
    if node_tags and policy.is_excluded("", tags=node_tags):
        return True
    outer = node.get("_outer_sources") if not check_nested_items else None
    src = outer if isinstance(outer, Mapping) else node
    chat_id = str(src.get("chat") or src.get("session") or "").strip()
    chat_name = str(node.get("chat_name") or "").strip() if (src is node or chat_id) else ""
    if chat_id:
        if is_session_excluded(policy, chat_id, meta, extra_display=chat_name):
            return True
    elif chat_name:
        if is_target_excluded(policy, chat_name, meta):
            return True

    person_pairs = (
        ("from_user", "from_name"),
        ("sender_wxid", "sender"),
        ("sender_wxid", "sender_name"),
    )
    for id_key, name_key in person_pairs:
        uid = str(src.get(id_key) or "").strip()
        uname = str(node.get(name_key) or "").strip() if (src is node or uid) else ""
        if uid:
            if is_session_excluded(policy, uid, meta, extra_display=uname, is_group=False):
                return True
        if uname and not uid:
            if is_target_excluded(policy, uname, meta, is_group=False):
                return True

    for name_only_key in ("author", "source_name"):
        val = str(src.get(name_only_key) or "").strip()
        if val and is_target_excluded(policy, val, meta, is_group=False):
            return True

    for extra_uid in (*node.get("_source_from_users", ()), *node.get("source_from_users", ())):
        uid = str(extra_uid or "").strip()
        if uid and (is_session_excluded(policy, uid, meta, is_group=False) or is_target_excluded(policy, uid, meta, is_group=False)):
            return True
    for extra_chat in (*node.get("_source_chats", ()), *node.get("source_chats", ())):
        cid = str(extra_chat or "").strip()
        if cid and (is_session_excluded(policy, cid, meta) or is_target_excluded(policy, cid, meta)):
            return True

    if check_nested_items:
        nested_items = node.get("items")
        if isinstance(nested_items, list):
            for sub in nested_items:
                if not isinstance(sub, Mapping):
                    continue
                if str(sub.get("data_type") or "").strip() in ("14", "17"):
                    sub_persons, _, sub_names = _node_source_ids_and_names(sub)
                    if not sub_persons and not sub_names:
                        return True
                if _favorite_node_excluded(policy, sub, meta, depth=depth + 1):
                    return True
    return False


def is_favorite_visible(
    policy: PrivacyPolicy,
    fav: Mapping[str, Any],
    meta: MetaSource,
) -> bool:
    """Return True when a favorite (including nested items/authors) is not excluded."""
    if policy.is_empty:
        return True
    return not _favorite_node_excluded(
        policy,
        fav,
        meta,
        check_nested_items=not _is_chat_record_favorite(fav),
    )


def _placeholder_favorite(fav: Mapping[str, Any]) -> Dict[str, Any]:
    """Allowlist-only placeholder: carries only local_id, type, update_time, and placeholder text."""
    from chatvault_mcp.privacy import _FORWARD_HIDDEN

    return {
        "local_id": fav.get("local_id", 0), "type": fav.get("type", 17),
        "type_name": fav.get("type_name") or "chat_record", "update_time": fav.get("update_time", 0),
        "title": _FORWARD_HIDDEN, "text": _FORWARD_HIDDEN, "description": "", "url": "",
        "tags": [], "source": "", "from_user": "", "from_name": "", "chat": "", "chat_name": "",
        "starred": False, "data_format": "", "file_size": None, "duration": None,
        "full_md5": "", "msg_id": "", "location": None, "items": [], "parse_error": False,
        "redacted": True,
    }


def _visible_record_items(policy, fav, meta_map, name_index):
    """Project the same checked XML as messages, including any nested records."""
    from chatvault_mcp.db.favorites import _parse_record_items

    if fav.get("parse_error"):
        return []
    if raw := fav.get("_raw_xml"):
        root = policy.filter_record_xml(raw, meta_map, name_index)
        return [] if root is None else _parse_record_items(root)

    # Dossier projections can already have had internal XML stripped.
    items = fav.get("items") or []
    for item in items:
        if not isinstance(item, Mapping) or policy.record_author_hidden(
            *_node_source_ids_and_names(item), meta_map, name_index
        ):
            return []
    return items


def query_visible_favorites(
    policy: PrivacyPolicy,
    favorites_reader: Any,
    meta: MetaSource,
    *,
    query: str = "",
    type_filter: Optional[Any] = None,
    tag: Optional[str] = None,
    since: Optional[int] = None,
    until: Optional[int] = None,
    include_placeholders: bool = True,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Load favorites once, enforce privacy first, then filter type/tag/query on visible results."""
    from chatvault_mcp.db.favorites import FavoritesReader

    if favorites_reader is None or not favorites_reader.available():
        return False, []
    resolved_type = (
        favorites_reader._resolve_type_filter(type_filter)
        if type_filter is not None and type_filter != ""
        else None
    )
    if type_filter is not None and type_filter != "" and resolved_type is None:
        return True, []
    avail, items = favorites_reader.query_all(since=since, until=until)
    if not avail:
        return False, []
    needle = (query or "").strip()
    tag_needle = (tag or "").strip().lower()
    visible: List[Dict[str, Any]] = []
    for item in items:
        if needle and (policy.is_empty or not _is_chat_record_favorite(item)):
            if not FavoritesReader.matches_query(item, needle):
                continue
        cleaned = filter_favorite(policy, item, meta, query=needle)
        if cleaned is None:
            continue
        is_ph = bool(cleaned.get("redacted"))
        if is_ph and not include_placeholders:
            continue
        if resolved_type is not None and cleaned.get("type") != resolved_type:
            continue
        if tag_needle:
            if is_ph or not any(tag_needle in str(t).lower() for t in (cleaned.get("tags") or ())):
                continue
        if needle and not FavoritesReader.matches_query(cleaned, needle):
            continue
        visible.append(cleaned)
    return True, visible


def favorite_to_index_hit(
    fav: Mapping[str, Any],
    query: str = "",
    *,
    base_hit: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a canonical index search hit strictly from a current visible favorite."""
    lid = fav.get("local_id")
    title = str(fav.get("title") or "").strip()
    text = str(fav.get("text") or "").strip()
    hit: Dict[str, Any] = {
        "doc_key": f"fav:{lid}",
        "source_kind": "favorite",
        "session": str(fav.get("chat") or fav.get("from_user") or ""),
        "source_id": str(lid),
        "title": title,
        "text": text,
        "snippet": _build_visible_snippet(title, text, query),
        "created_at": int(fav.get("update_time") or 0),
        "backend": "favorite_xml",
        "metadata": {
            "type_name": fav.get("type_name"),
            "tags": list(fav.get("tags") or ()),
            "url": fav.get("url", ""),
            "from_user": fav.get("from_user", ""),
            "from_name": fav.get("from_name", ""),
            "chat": fav.get("chat", ""),
            "chat_name": fav.get("chat_name", ""),
        },
    }
    if isinstance(base_hit, Mapping):
        for k in ("score", "semantic_score", "rrf_score", "lexical_rank", "indexed_at"):
            if k in base_hit:
                hit[k] = base_hit[k]
    return hit


def filter_favorite(
    policy: PrivacyPolicy,
    fav: Mapping[str, Any],
    meta: MetaSource,
    *,
    query: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Filter one favorite item; replace hidden chat-record favorites with a minimal placeholder."""
    if not isinstance(fav, Mapping):
        return None
    from chatvault_mcp.db.favorites import FavoritesReader, strip_internal_favorite_fields

    if policy.is_empty:
        return strip_internal_favorite_fields(dict(fav))

    is_chat_record = _is_chat_record_favorite(fav)
    if _favorite_node_excluded(
        policy, fav, meta, check_nested_items=not is_chat_record
    ):
        return None

    meta_map, name_index, _ = _unwrap_meta(meta)
    resolved_name_index = (
        name_index if name_index is not None else policy.build_name_meta_index(meta_map)
    )
    if is_chat_record:
        items = _visible_record_items(policy, fav, meta_map, resolved_name_index)
        if not items:
            return None if query and query.strip() else _placeholder_favorite(fav)
        bodies = [" ".join(filter(None, (item.get("title"), item.get("description")))) for item in items]
        fav = dict(fav, items=items, title="聊天记录", description=" | ".join(bodies[:3])[:140],
                   text="\n".join(["聊天记录", *bodies]))
    out = strip_internal_favorite_fields(dict(fav))
    content_modified = is_chat_record

    # Scrub quoted reply or embedded <refermsg> from excluded authors across text fields.
    quoted_obj = out.get("quoted")
    is_quoted = isinstance(quoted_obj, Mapping)
    if is_quoted or any(isinstance(out.get(f), str) and "<refermsg" in out[f].lower() for f in ("content", "text", "description")):
        should_pop_quoted = False
        fields = [f for f in ("content", "text", "description") if isinstance(out.get(f), str)]
        for fld in fields or ([None] if is_quoted else []):
            val = out[fld] if fld else ""
            probe = {"content": val, **({"quoted": quoted_obj} if is_quoted else {})}
            cleaned = policy.filter_message(probe, session_meta_map=meta_map, _name_index=resolved_name_index)
            if cleaned is None:
                return None
            if fld and cleaned.get("content", val) != val:
                out[fld] = cleaned["content"]
                content_modified = True
            if is_quoted and "quoted" not in cleaned:
                should_pop_quoted = True
        if should_pop_quoted:
            out.pop("quoted", None)
            content_modified = True
    if content_modified and query and query.strip() and not FavoritesReader.matches_query(out, query):
        return None
    return out


def filter_event(
    policy: PrivacyPolicy, event: Mapping[str, Any], meta: SessionMetaIndex
) -> Optional[Dict[str, Any]]:
    """Require an attributable group sender even for legacy journal payloads."""
    if policy.is_empty:
        return dict(event)
    group = str(event.get("chatroom_id") or "")
    if is_target_excluded(policy, group, meta):
        return None
    out = dict(event)
    actor = str(event.get("sender_id") or "")
    if actor and is_target_excluded(policy, actor, meta):
        return None
    for key in ("payload", "metadata"):
        data = event.get(key)
        if data is None:
            continue
        if not isinstance(data, (Mapping, str)):
            return None
        msg = dict(data) if isinstance(data, Mapping) else {"content": data}
        sender = str(msg.get("sender_id") or "")
        if sender and is_target_excluded(policy, sender, meta):
            return None
        if key == "payload":
            actor = actor or sender or str(msg.get("sender_wxid") or "")
        has_id = "sender_wxid" in msg
        if not has_id and actor:
            msg["sender_wxid"] = actor
        clean = policy.filter_message(msg, meta.meta_map, _name_index=meta.name_index, session=group)
        if clean is None:
            return None
        if not has_id:
            clean.pop("sender_wxid", None)
        if isinstance(clean.get("text"), str):
            text = policy.filter_message(
                {"content": clean["text"]}, meta.meta_map, _name_index=meta.name_index, session=group
            )
            if text is None:
                return None
            clean["text"] = text["content"]
        out[key] = clean if isinstance(data, Mapping) else clean["content"]
    if group.endswith(_GROUP_SUFFIXES) and (not actor or actor.isdecimal()):
        return None
    return out


def visible_event_page(
    policy: PrivacyPolicy, journal: Any, group: str, meta: SessionMetaIndex,
    *, cursor: Optional[str] = None, limit: int = 0,
) -> Dict[str, Any]:
    """Keep journal cursors stable across policy changes. Seek backwards for the visible head."""
    if not group or is_target_excluded(policy, group, meta):
        return {"excluded": True, "head_cursor": "0"}
    start = int(cursor or 0)
    events = []
    head = 0
    if journal is not None:
        before = 2**63 - 1
        while not head:
            tail = journal.drain(chatroom_id=group, before=before, limit=32)
            head = next((row["seq"] for row in tail if filter_event(policy, row, meta) is not None), 0)
            if len(tail) < 32:
                break
            before = tail[-1]["seq"]
        pos = start
        while pos < head and len(events) < limit:
            page = journal.drain(chatroom_id=group, cursor=pos, limit=max(32, limit - len(events)))
            if not page or page[-1]["seq"] <= pos:
                break
            for row in page:
                if row["seq"] > head:
                    break
                event = filter_event(policy, row, meta)
                if event is not None:
                    events.append(event)
                    if len(events) == limit:
                        break
            pos = page[-1]["seq"]
    end = events[-1]["seq"] if events else start
    return {"events": events, "head_cursor": str(head), "next_cursor": str(end), "has_more": end < head}


def media_source_visible(
    policy: PrivacyPolicy, reader: Any, session: str, server_id: str, meta: SessionMetaIndex,
    *, item: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Check the exact author before lookup or derivation, including sender-less inbox rows."""
    if policy.is_empty:
        return True
    if not session or is_target_excluded(policy, session, meta):
        return False
    room = session.endswith(_GROUP_SUFFIXES) or (meta.meta_map.get(session) or {}).get("is_group")
    needs_actor = room or session.startswith("Msg_")
    if item is None or (needs_actor and "sender_wxid" not in item):
        lookup = getattr(reader, "get_message_by_server_id", None)
        item = lookup(session, server_id) if callable(lookup) else None
    if not item:
        return False
    actor = str(item.get("sender_wxid") or "").strip()
    if needs_actor and (not actor or actor.isdecimal()):
        return False
    clean = policy.filter_message(item, meta.meta_map, _name_index=meta.name_index, session=session)
    # Never let the media parser follow a reference removed by the message policy.
    return clean is not None and clean.get("content") == item.get("content") and clean.get("quoted") == item.get("quoted")


def is_recall_visible(
    policy: PrivacyPolicy,
    rec: Mapping[str, Any],
    meta: MetaSource,
) -> bool:
    """Return True if a recall record's session and sender are permitted by policy."""
    if policy.is_empty:
        return True
    rec_chat = str(
        rec.get("chatroom") or rec.get("chatroom_id") or rec.get("session") or ""
    ).strip()
    if rec_chat and is_target_excluded(policy, rec_chat, meta):
        return False
    sender_wxid = str(rec.get("sender_wxid") or "").strip()
    sender_name = str(rec.get("sender") or rec.get("sender_name") or "").strip()
    if (sender_wxid or sender_name) and is_session_excluded(
        policy,
        sender_wxid,
        meta,
        extra_display=sender_name,
        is_group=False,
    ):
        return False
    if not sender_wxid and sender_name and is_target_excluded(
        policy, sender_name, meta, is_group=False
    ):
        return False
    return True


def filter_recall(
    policy: PrivacyPolicy,
    rec: Mapping[str, Any],
    meta: MetaSource,
) -> Optional[Dict[str, Any]]:
    """Filter and scrub one recall record using both session/sender checks and message scrubbing."""
    if not isinstance(rec, Mapping):
        return None
    if policy.is_empty:
        return dict(rec)
    if not is_recall_visible(policy, rec, meta):
        return None
    meta_map, name_index, _ = _unwrap_meta(meta)
    resolved_name_index = (
        name_index if name_index is not None else policy.build_name_meta_index(meta_map)
    )
    return policy.filter_message(
        rec, session_meta_map=meta_map, _name_index=resolved_name_index
    )


def is_moment_author_excluded(
    policy: PrivacyPolicy,
    post: Mapping[str, Any],
    meta: MetaSource,
) -> bool:
    """Return True if a Moments post author is excluded by policy."""
    if policy.is_empty:
        return False
    meta_map, _, _ = _unwrap_meta(meta)
    author_id = str(
        post.get("user_name") or post.get("username") or post.get("author") or ""
    ).strip()
    nickname = str(
        post.get("nickname") or post.get("nick_name") or post.get("display_name") or ""
    ).strip()
    if is_session_excluded(
        policy,
        author_id,
        meta_map,
        extra_display=nickname,
        extra_nick=nickname,
        is_group=False,
    ):
        return True
    if author_id not in meta_map and nickname:
        if is_target_excluded(policy, nickname, meta, is_group=False):
            return True
    return False


def is_moment_finder_excluded(
    policy: PrivacyPolicy,
    finder: Any,
    meta: MetaSource,
) -> bool:
    """Return True if a Moments shared Finder (视频号) author is excluded by policy."""
    if policy.is_empty or not isinstance(finder, Mapping):
        return False
    return is_moment_author_excluded(
        policy,
        {
            "user_name": finder.get("username") or finder.get("user_name") or "",
            "nickname": finder.get("nickname") or finder.get("display_name") or "",
        },
        meta,
    )


def _norm_ref(val: Any) -> str:
    return str(val or "").strip().casefold()


def filter_moment_post(
    policy: PrivacyPolicy,
    post: Mapping[str, Any],
    meta: MetaSource,
    *,
    max_comments: Optional[int] = 100,
    max_likes: Optional[int] = 100,
) -> Optional[Dict[str, Any]]:
    """Filter one Moments post across all surfaces (MCP, Resource, HTTP, Dossier).

    Enforces:
    - Post author exclusion.
    - Shared Finder (视频号) source exclusion + scrubbing of Finder-derived description/media.
    - Comment and like exclusion with post-filter count recomputation and bounded caps.
    - Parent comment reference validation: strips ``reply_to`` and ``reply_comment_id``
      whenever the referenced parent comment is hidden, missing, inconsistent, or ambiguous.
    """
    if not isinstance(post, Mapping):
        return None
    if not policy.is_empty and is_moment_author_excluded(policy, post, meta):
        return None

    cleaned = dict(post)
    desc_from_finder = bool(cleaned.pop("_description_from_finder", False))

    # 1. Scrub excluded Finder share source and any derived/share-level metadata/media
    finder_excluded = False
    raw_finder = cleaned.get("finder")
    ctype = cleaned.get("content_type")
    cname = str(cleaned.get("content_type_name") or "")
    is_finder_share = ctype in (28, 34) or cname in ("finder_feed", "finder_live")
    if isinstance(raw_finder, Mapping) and not policy.is_empty and is_moment_finder_excluded(
        policy, raw_finder, meta
    ):
        finder_excluded = True
        cleaned.pop("finder", None)
        finder_desc = str(raw_finder.get("description") or "").strip()
        cur_desc = str(cleaned.get("description") or "").strip()
        if desc_from_finder or is_finder_share or (finder_desc and cur_desc == finder_desc):
            cleaned["description"] = ""
        if is_finder_share:
            cleaned["title"] = ""
            cleaned["url"] = ""

    raw_media = cleaned.get("media")
    if isinstance(raw_media, list):
        clean_media: List[Any] = []
        for item in raw_media:
            if isinstance(item, Mapping):
                if finder_excluded and (item.get("_from_finder") or is_finder_share):
                    continue
                if "_from_finder" in item:
                    m_copy = {k: v for k, v in item.items() if k != "_from_finder"}
                    clean_media.append(m_copy)
                else:
                    clean_media.append(dict(item))
            else:
                clean_media.append(item)
        cleaned["media"] = clean_media

    def _set_cap(key: str, vis: List[Dict[str, Any]], raw_len: int, cap: Optional[int]) -> None:
        tk, ck = ("comments_truncated", "comment_count") if key == "comments" else ("likes_truncated", "like_count")
        pc = post.get(ck)
        if post.get(tk) and isinstance(pc, int) and not isinstance(pc, bool) and pc > raw_len:
            tot, trunc = max(len(vis), pc - (raw_len - len(vis))), True
        else:
            tot, trunc = len(vis), False
        if cap is not None and len(vis) > cap:
            vis, trunc = vis[:cap], True
        cleaned[key], cleaned[tk], cleaned[ck] = vis, trunc, tot

    # 2. Filter comments, validate parent references (by ID and/or reply_to), and cap
    raw_comments = cleaned.get("comments")
    if isinstance(raw_comments, list):
        id_counts: Dict[str, int] = {}
        classified: List[Tuple[Mapping[str, Any], bool]] = []
        for c in raw_comments:
            if not isinstance(c, Mapping):
                continue
            cid = str(c.get("id") or "").strip()
            if cid:
                id_counts[cid] = id_counts.get(cid, 0) + 1
            excluded_c = (
                not policy.is_empty and is_moment_author_excluded(policy, c, meta)
            )
            classified.append((c, excluded_c))

        visible_by_id: Dict[str, Mapping[str, Any]] = {}
        hidden_ref_tokens: set[str] = set()
        visible_authors_by_ref: Dict[str, set[str]] = {}
        for c, excluded_c in classified:
            cid = str(c.get("id") or "").strip()
            u_raw = str(c.get("user_name") or c.get("username") or "").strip()
            n_raw = str(c.get("nickname") or "").strip()
            u_norm = _norm_ref(u_raw)
            n_norm = _norm_ref(n_raw)
            if excluded_c:
                if u_norm:
                    hidden_ref_tokens.add(u_norm)
                if n_norm:
                    hidden_ref_tokens.add(n_norm)
                continue
            if cid and id_counts.get(cid, 0) == 1:
                visible_by_id[cid] = c
            author_key = u_norm or n_norm or f"__cid:{cid}"
            if u_norm:
                visible_authors_by_ref.setdefault(u_norm, set()).add(author_key)
            if n_norm:
                visible_authors_by_ref.setdefault(n_norm, set()).add(author_key)

        def _is_ref_excluded(ref_val: str) -> bool:
            if policy.is_empty or not ref_val:
                return False
            return is_target_excluded(
                policy, ref_val, meta, is_group=False
            ) or is_session_excluded(policy, ref_val, meta, is_group=False)

        visible_comments: List[Dict[str, Any]] = []
        for c, excluded_c in classified:
            if excluded_c:
                continue
            c_copy = dict(c)
            if not policy.is_empty:
                reply_id = str(c_copy.get("reply_comment_id") or "").strip()
                reply_to = str(c_copy.get("reply_to") or "").strip()
                if reply_id or reply_to:
                    ref_valid = False
                    if reply_id:
                        parent = visible_by_id.get(reply_id)
                        if parent is not None:
                            if not reply_to:
                                ref_valid = True
                            elif not _is_ref_excluded(reply_to):
                                p_user = _norm_ref(
                                    parent.get("user_name") or parent.get("username")
                                )
                                p_nick = _norm_ref(parent.get("nickname"))
                                r_norm = _norm_ref(reply_to)
                                if r_norm in {t for t in (p_user, p_nick) if t}:
                                    ref_valid = True
                    else:
                        # Only reply_to is set (no reply_comment_id): require non-excluded,
                        # non-hidden, and uniquely matched to an existing visible commenter.
                        r_norm = _norm_ref(reply_to)
                        if (
                            not _is_ref_excluded(reply_to)
                            and r_norm not in hidden_ref_tokens
                            and len(visible_authors_by_ref.get(r_norm, ())) == 1
                        ):
                            ref_valid = True
                    if not ref_valid:
                        if "reply_to" in c_copy:
                            c_copy["reply_to"] = ""
                        if "reply_comment_id" in c_copy:
                            c_copy["reply_comment_id"] = ""
            visible_comments.append(c_copy)

        _set_cap("comments", visible_comments, len(classified), max_comments)

    raw_likes = cleaned.get("likes")
    if isinstance(raw_likes, list):
        raw_like_mappings = [like for like in raw_likes if isinstance(like, Mapping)]
        visible_likes = [
            dict(like) for like in raw_like_mappings
            if policy.is_empty or not is_moment_author_excluded(policy, like, meta)
        ]
        _set_cap("likes", visible_likes, len(raw_like_mappings), max_likes)

    return cleaned


def _load_live_favorite(
    local_id: int, favorites_reader: Optional[Any], favorites_cache: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    if favorites_reader is None:
        return None
    if favorites_cache is not None:
        if "__items__" not in favorites_cache:
            avail, items = favorites_reader.query_all() if hasattr(favorites_reader, "query_all") else (False, [])
            favorites_cache["__items__"] = {int(i["local_id"]): i for i in items if i.get("local_id") is not None} if avail else None
        return (favorites_cache["__items__"] or {}).get(local_id)
    return favorites_reader.get_by_local_id(local_id) if hasattr(favorites_reader, "get_by_local_id") else None


def _build_visible_snippet(title: str, text: str, query: str) -> str:
    body = (text or title or "").strip()
    if not body:
        return ""
    needle = (query or "").strip().lower()
    pos = body.lower().find(needle) if needle else -1
    return body[max(0, pos - 40) : min(len(body), pos + len(needle) + 80)] if pos >= 0 else body[:160]


def _index_source_visible(
    policy: PrivacyPolicy,
    hit: Mapping[str, Any],
    meta: MetaSource,
) -> bool:
    """Check non-favorite index hit source visibility (favorites are always verified live)."""
    if policy.is_empty:
        return True
    meta_map, name_index, _ = _unwrap_meta(meta)
    resolved_name_index = (
        name_index if name_index is not None else policy.build_name_meta_index(meta_map)
    )
    if policy.is_index_hit_excluded(hit, meta_map, _name_index=resolved_name_index):
        return False
    hit_meta = hit.get("metadata") if isinstance(hit.get("metadata"), Mapping) else {}
    sess = str(hit.get("session") or hit_meta.get("table") or "").strip()
    if sess and is_target_excluded(policy, sess, meta):
        return False
    for wxid_key, name_key in (("sender_wxid", "sender"), ("from_user", "from_name")):
        uid = str(hit_meta.get(wxid_key) or "").strip()
        uname = str(hit_meta.get(name_key) or "").strip()
        if (uid or uname) and is_session_excluded(
            policy, uid, meta_map, extra_display=uname, is_group=False
        ):
            return False
        if uname and not uid and is_target_excluded(policy, uname, meta, is_group=False):
            return False
    for disp_key in ("chat_name", "session_display_name"):
        disp = str(hit.get(disp_key) or hit_meta.get(disp_key) or "").strip()
        if disp and sess not in meta_map and is_target_excluded(policy, disp, meta):
            return False
    return True


def filter_index_hit(
    policy: PrivacyPolicy,
    hit: Mapping[str, Any],
    meta: MetaSource,
    query: str = "",
    *,
    favorites_reader: Optional[Any] = None,
    favorites_cache: Optional[Dict[str, Any]] = None,
    semantic: bool = False,
    session: Optional[str] = None,
    verified_sources: Optional[dict[tuple[str, str], tuple[int, int]]] = None,
) -> Optional[Dict[str, Any]]:
    """Recheck stored chat XML, derived media, and semantic Favorites; lexical favorites bypass index."""
    if policy.is_empty:
        return dict(hit)
    if str(hit.get("source_kind") or "").strip().lower() == "favorite":
        if not semantic:
            return None
        raw_sid = str(hit.get("source_id") or "").strip()
        if not raw_sid.isdigit():
            return None
        live_fav = _load_live_favorite(int(raw_sid), favorites_reader, favorites_cache)
        if live_fav is None:
            return None
        visible_fav = filter_favorite(policy, live_fav, meta)
        if visible_fav is None or visible_fav.get("redacted"):
            return None
        if session and session not in (visible_fav.get("chat"), visible_fav.get("from_user")):
            return None
        if (
            hit.get("lexical_rank") is not None
            and hit.get("semantic_score") is None
            and query.strip()
        ):
            from chatvault_mcp.db.favorites import FavoritesReader

            if not FavoritesReader.matches_query(visible_fav, query):
                return None
        return favorite_to_index_hit(visible_fav, query, base_hit=hit)

    if session and str(hit.get("session") or "").strip() != session:
        return None
    if hit.get("source_kind") in _DERIVED_MEDIA:
        key = (hit.get("session"), str(hit.get("source_id")))
        source = (verified_sources or {}).get(key)
        if not source or source[0] != _DERIVED_MEDIA[hit["source_kind"]]:
            return None
        if hit.get("created_at") and hit["created_at"] != source[1]:
            return None
    if not _index_source_visible(policy, hit, meta):
        return None
    out = dict(hit)
    if hit.get("source_kind") == "chat":
        mapping, names, _ = _unwrap_meta(meta)
        for key in ("text", "content", "snippet"):
            text = out.get(key)
            if not isinstance(text, str):
                continue
            # This also rechecks a lexical or vector match after any redaction.
            clean = policy.filter_message(
                {"content": text, "title": None}, mapping, _name_index=names, query=query, session=hit.get("session") or ""
            )
            if clean is None:
                return None
            if clean["content"] != text or clean.get("title"):
                out[key] = clean["content"]
                out.pop("title", None)
                if clean.get("title"):
                    out["title"] = clean["title"]
                if key != "snippet":
                    out.pop("snippet", None)
    return out


_DERIVED_MEDIA = {"image_ocr": 3, "voice": 34, "file": 49}


def filter_index_batch(
    policy: PrivacyPolicy,
    reader: Any,
    hits: list,
    meta: MetaSource,
    query: str = "",
    *,
    favorites_reader: Any = None,
    favorites_cache: Optional[Dict[str, Any]] = None,
    semantic: bool = False,
    session: Optional[str] = None,
) -> list:
    """Keep raw page positions (None for hidden hits) so pagination advances by source rows."""
    if policy.is_empty:
        return hits
    groups: dict[str, set[int]] = {}
    for hit in hits:
        if hit.get("source_kind") in _DERIVED_MEDIA:
            sid = str(hit.get("source_id") or "")
            sess = hit.get("session")
            if sess and sid.isascii() and sid.isdecimal() and len(sid) <= 19 and 0 < int(sid) < 2**63:
                groups.setdefault(sess, set()).add(int(sid))
    verified = {}
    for sess, ids in groups.items():
        if not hasattr(reader, "iter_media_messages") or is_target_excluded(policy, sess, meta):
            continue
        seen = set()
        for row in reader.iter_media_messages(session=sess, server_ids=ids):
            key = (sess, str(row["server_id"]))
            actor = str(row.get("sender_wxid") or "").strip()
            if key in seen:
                verified.pop(key, None)
            elif (actor and not actor.isdecimal()) or (
                actor == "0" and policy._is_known_direct_chat(row, meta.meta_map)
            ):
                if media_source_visible(policy, reader, *key, meta, item=row):
                    verified[key] = (row["type"], row["create_time"])
            seen.add(key)
    return [
        filter_index_hit(
            policy, hit, meta, query, favorites_reader=favorites_reader,
            favorites_cache=favorites_cache, semantic=semantic, session=session, verified_sources=verified,
        )
        for hit in hits
    ]


def _hit_sort_key(hit: Mapping[str, Any]) -> Tuple[int, int, str]:
    return (-int(hit.get("created_at") or 0), -int(hit.get("indexed_at") or 0), str(hit.get("doc_key") or ""))


def _excluded_index_sessions(policy: PrivacyPolicy, meta: MetaSource) -> List[str]:
    out = list(excluded_search_sessions(policy, meta))
    seen = set(out)
    for sid in (*list(out), *policy.excluded_contacts, *policy.excluded_groups):
        s = str(sid or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if s and not s.startswith("Msg_") and (tbl := md5_table(s)) not in seen:
            seen.add(tbl)
            out.append(tbl)
    return out


def search_scoped_index(
    policy: PrivacyPolicy,
    index: Any,
    favorites_reader: Any,
    meta: MetaSource,
    query: str,
    *,
    reader: Any = None,
    mode: str = "lexical",
    kind: Optional[str] = None,
    session: Optional[str] = None,
    limit: int = 20,
    offset: int = 0,
    embed_client: Optional[Any] = None,
    visible_favorites: Optional[List[Dict[str, Any]]] = None,
    check_cancelled: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Unified privacy-scoped index search shared by REST API, MCP, and CLI."""
    norm_mode = (mode or "lexical").strip().lower()
    eff_limit = max(1, min(int(limit), 1000))
    eff_offset = max(0, int(offset))
    base = {"schema": "wechat.core.v1", "mode": norm_mode, "query": query, "offset": eff_offset, "limit": eff_limit}
    if session and is_target_excluded(policy, session, meta):
        return {**base, "available": index.exists(), "results": [], "total": 0, "has_more": False, "excluded": True}
    raw_q = (query or "").strip()
    if norm_mode == "semantic" and embed_client is None:
        return {
            **base, "available": False, "requested_mode": "semantic",
            "results": [], "total": 0, "has_more": False, "fallback_reason": "embedding_client_unconfigured",
        }
    if not raw_q:
        out = {**base, "available": index.exists(), "results": [], "total": 0, "has_more": False}
        if norm_mode == "hybrid":
            out.update(mode="lexical", requested_mode="hybrid")
        elif norm_mode == "semantic":
            out["requested_mode"] = "semantic"
        return out

    def _fallback_lexical(reason: Optional[str] = None, err: Optional[str] = None) -> Dict[str, Any]:
        res = search_scoped_index(
            policy, index, favorites_reader, meta, query, reader=reader, mode="lexical",
            kind=kind, session=session, limit=eff_limit, offset=eff_offset,
            visible_favorites=visible_favorites, check_cancelled=check_cancelled,
        )
        res["requested_mode"] = "hybrid"
        if reason:
            res["fallback_reason"] = reason
        if err:
            res["semantic_error"] = err
        return res

    excl_sessions = _excluded_index_sessions(policy, meta)

    # Path 1: Semantic / Hybrid — single candidate query (1 embedding call), chunked filtering + lazy hydration.
    if norm_mode != "lexical":
        if norm_mode == "hybrid" and (embed_client is None or not index.exists()):
            return _fallback_lexical("embedding_client_unconfigured" if (embed_client is None and index.exists()) else None)
        if check_cancelled is not None:
            check_cancelled()
        idx_session = None if (session and (kind is None or kind == "favorite")) else session
        try:
            raw = index.search_hybrid(
                query, client=embed_client, mode=norm_mode, kind=kind,
                session=idx_session, exclude_sessions=excl_sessions, candidate_only=True,
            )
        except TypeError:
            raw = index.search_hybrid(query, client=embed_client, mode=norm_mode, limit=eff_offset + eff_limit)
        if not isinstance(raw, Mapping):
            raw = {"available": False, "results": []}
        if norm_mode == "hybrid" and raw.get("mode") == "lexical":
            return _fallback_lexical(raw.get("fallback_reason"), raw.get("semantic_error"))
        if norm_mode == "semantic" and not raw.get("available"):
            return {**base, **raw, "offset": eff_offset, "limit": eff_limit, "results": [], "total": 0, "has_more": False}

        candidates = raw.get("results") or ()
        sess_excl_cache: Dict[str, bool] = {}

        def _is_sess_excl(sess: str) -> bool:
            if not sess:
                return False
            if sess not in sess_excl_cache:
                sess_excl_cache[sess] = is_target_excluded(policy, sess, meta)
            return sess_excl_cache[sess]

        def _cand_to_dict(cand: Any) -> Dict[str, Any]:
            if isinstance(cand, tuple):
                d: Dict[str, Any] = {
                    "doc_key": cand[0], "source_kind": cand[1], "session": cand[2],
                    "source_id": cand[3], "created_at": cand[4], "indexed_at": cand[5],
                }
                if cand[6] is not None:
                    d["semantic_score"] = cand[6]
                if cand[7] is not None:
                    d["lexical_rank"] = cand[7]
                if cand[8] is not None:
                    d["rrf_score"] = cand[8]
                return d
            return dict(cand)

        fav_ctx = (
            favorites_reader.open_lookup()
            if favorites_reader is not None and hasattr(favorites_reader, "open_lookup")
            else contextlib.nullcontext(None)
        )
        fallback_fav_cache: Dict[str, Any] = {}
        page: List[Dict[str, Any]] = []
        visible_total = 0
        with fav_ctx as fav_fetch:
            for start in range(0, len(candidates), 500):
                if check_cancelled is not None:
                    check_cancelled()
                chunk = candidates[start : start + 500]
                need_hydrate: List[str] = []
                need_fav_ids: List[int] = []
                surviving: List[Tuple[bool, Any]] = []
                for cand in chunk:
                    is_t = isinstance(cand, tuple)
                    sk = (cand[1] if is_t else str(cand.get("source_kind") or "")).strip().lower()
                    if sk == "favorite":
                        sid = (cand[3] if is_t else str(cand.get("source_id") or "")).strip()
                        if sid.isdigit():
                            need_fav_ids.append(int(sid))
                            surviving.append((True, cand))
                    else:
                        csess = (cand[2] if is_t else str(cand.get("session") or "")).strip()
                        if (session and csess != session) or _is_sess_excl(csess):
                            continue
                        dk = cand[0] if is_t else str(cand.get("doc_key") or "")
                        if (is_t or "text" not in cand) and dk:
                            need_hydrate.append(dk)
                        surviving.append((False, cand))

                hydrated = index.fetch_entries(need_hydrate) if need_hydrate and hasattr(index, "fetch_entries") else {}
                fav_map = fav_fetch(need_fav_ids) if (fav_fetch is not None and need_fav_ids) else None
                non_fav_inputs: List[Dict[str, Any]] = []
                for is_fav, cand in surviving:
                    if not is_fav:
                        base_c = _cand_to_dict(cand)
                        dk = base_c.get("doc_key", "")
                        entry = dict(hydrated[dk]) if dk in hydrated else base_c
                        for rk in ("rrf_score", "semantic_score", "lexical_rank"):
                            if rk in base_c:
                                entry[rk] = base_c[rk]
                        non_fav_inputs.append(entry)
                non_fav_checked = (
                    filter_index_batch(policy, reader, non_fav_inputs, meta, query, session=session)
                    if non_fav_inputs
                    else []
                )
                nf_i = 0
                for is_fav, cand in surviving:
                    if not is_fav:
                        cleaned = non_fav_checked[nf_i]
                        nf_i += 1
                    else:
                        lid = int((cand[3] if isinstance(cand, tuple) else str(cand.get("source_id"))).strip())
                        live = (
                            fav_map.get(lid)
                            if fav_map is not None
                            else _load_live_favorite(lid, favorites_reader, fallback_fav_cache)
                        )
                        if live is None:
                            continue
                        if session and session not in (live.get("chat"), live.get("from_user")):
                            continue
                        cleaned = filter_index_hit(
                            policy, _cand_to_dict(cand), meta, query, favorites_reader=favorites_reader,
                            favorites_cache={"__items__": {lid: live}}, semantic=True, session=session,
                        )
                    if cleaned is not None:
                        if eff_offset <= visible_total < eff_offset + eff_limit:
                            page.append(cleaned)
                        visible_total += 1

        out = {**base, **raw}
        out.update(offset=eff_offset, limit=eff_limit, results=page, total=visible_total, has_more=(eff_offset + len(page)) < visible_total)
        return out

    # Path 2: Lexical — SQL session pushdown + live favorites ordered merge.
    live_favs = kind is None or kind == "favorite"
    if live_favs and not index.exists():
        return {**base, "available": False, "results": [], "total": 0, "has_more": False}

    fav_hits: List[Dict[str, Any]] = []
    if live_favs:
        vis_favs = visible_favorites
        if vis_favs is None:
            _, vis_favs = query_visible_favorites(policy, favorites_reader, meta, query=query, include_placeholders=False)
        if session:
            vis_favs = [f for f in vis_favs if session in (f.get("chat"), f.get("from_user"))]
        fav_hits = sorted((favorite_to_index_hit(f, query) for f in vis_favs), key=_hit_sort_key)
        if kind == "favorite":
            page = fav_hits[eff_offset : eff_offset + eff_limit]
            return {**base, "available": True, "results": page, "total": len(fav_hits), "has_more": (eff_offset + len(page)) < len(fav_hits)}

    envelope_box: Dict[str, Any] = {}
    exclude_kinds = ("favorite",) if live_favs else None
    batch_size = 200
    eff_max_batches = min(_MAX_METADATA_BATCHES, max(25, ((eff_offset + eff_limit) // batch_size) + 25))
    idx_buf: deque[Dict[str, Any]] = deque()
    scan_offset = batches_used = non_fav_total = 0
    idx_exhausted = False

    def _raw_fetch(lim: int, off: int) -> Any:
        if check_cancelled is not None:
            check_cancelled()
        try:
            return index.search(
                query, kind=kind, exclude_kinds=exclude_kinds, session=session,
                exclude_sessions=excl_sessions, limit=lim, offset=off,
            )
        except TypeError:
            try:
                return index.search(query, kind=kind, exclude_kinds=exclude_kinds, session=session, limit=lim, offset=off)
            except TypeError:
                return index.search(query, limit=lim) if off == 0 else None

    def _refill() -> bool:
        nonlocal scan_offset, batches_used, idx_exhausted, non_fav_total
        while not idx_buf and not idx_exhausted and batches_used < eff_max_batches:
            raw = _raw_fetch(batch_size, scan_offset)
            batches_used += 1
            if not isinstance(raw, Mapping):
                idx_exhausted = True
                break
            if not envelope_box:
                envelope_box.update(raw)
            rows = list(raw.get("results") or [])
            if not rows:
                idx_exhausted = True
                break
            scan_offset += len(rows)
            for item in filter_index_batch(policy, reader, rows, meta, query, favorites_reader=favorites_reader):
                if item is not None:
                    idx_buf.append(item)
                    non_fav_total += 1
            if len(rows) < batch_size:
                idx_exhausted = True
                break
        return bool(idx_buf)

    page: List[Dict[str, Any]] = []
    fav_i, fav_n, merged_pos, need = 0, len(fav_hits), 0, eff_offset + eff_limit
    while merged_pos < need:
        has_idx = bool(idx_buf) or _refill()
        if not has_idx:
            if fav_i >= fav_n:
                break
            nxt, fav_i = fav_hits[fav_i], fav_i + 1
        elif fav_i >= fav_n or _hit_sort_key(idx_buf[0]) <= _hit_sort_key(fav_hits[fav_i]):
            nxt = idx_buf.popleft()
        else:
            nxt, fav_i = fav_hits[fav_i], fav_i + 1
        if merged_pos >= eff_offset:
            page.append(nxt)
        merged_pos += 1

    idx_buf.clear()
    while not idx_exhausted and batches_used < eff_max_batches:
        _refill()
        idx_buf.clear()

    out = {**base, **(envelope_box if envelope_box else {"available": index.exists()})}
    out.update(offset=eff_offset, limit=eff_limit, results=page)
    known_total = non_fav_total + fav_n
    if idx_exhausted:
        out["total"] = known_total
        out["has_more"] = (eff_offset + len(page)) < known_total
    else:
        out.pop("total", None)
        out["total_omitted"] = True
        out["has_more"] = (eff_offset + len(page)) < known_total
    return out


def scoped_recall_stats(
    policy: PrivacyPolicy, archive: Any, meta: SessionMetaIndex, *, reader: Any = None
) -> Dict[str, Any]:
    if policy.is_empty:
        return archive.get_recall_stats()
    from chatvault_mcp.watcher.recall_merge import collect_known_usernames, filter_recall_dict

    eff_reader = reader if reader is not None else getattr(archive, "reader", None)
    known_u = collect_known_usernames(eff_reader, meta.meta_map)
    db_cache: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    signals = {"tip": 0, "diff": 0}
    total = offset = 0
    while True:
        rows = archive.list_recalls(limit=1000, offset=offset)
        for row in rows:
            if (
                filter_recall_dict(
                    row,
                    reader=eff_reader,
                    policy=policy,
                    meta_index=meta,
                    known_usernames=known_u,
                    db_cache=db_cache,
                )
                is not None
            ):
                total += 1
                source = row.get("source")
                if source in signals:
                    signals[source] += 1
        if len(rows) < 1000:
            break
        offset += len(rows)
    return {
        "total": total, "total_recalls": total, **signals, "signals": signals,
        "privacy_scoped": True, "indexed_messages_omitted": True,
        "note": "The in-memory recall index has no verifiable visible message count.",
    }


def scoped_index_stats(
    policy: PrivacyPolicy,
    index: Any,
    meta: SessionMetaIndex,
    reader: Any = None,
) -> Dict[str, Any]:
    if policy.is_empty:
        return index.stats()
    exists = index.exists()
    result = {"schema": "wechat.core.v1", "privacy_scoped": True, "available": exists, "exists": exists}
    by_kind: Dict[str, int] = {}
    last = None
    if exists:
        try:
            with contextlib.closing(index._connect_ro()) as conn:
                cursor = conn.execute("SELECT * FROM index_entries")
                while rows := cursor.fetchmany(200):
                    hits = [index._row_to_entry(row) for row in rows]
                    for entry in filter_index_batch(policy, reader, hits, meta):
                        if entry is None:
                            continue
                        kind = entry["source_kind"]
                        by_kind[kind] = by_kind.get(kind, 0) + 1
                        last = max(last or 0, entry["indexed_at"])
        except (sqlite3.Error, TypeError, ValueError):
            return {**result, "available": False, "totals_omitted": True,
                    "note": "Visible index coverage could not be verified."}
    return {
        **result, "total": sum(by_kind.values()), "by_kind": by_kind, "last_indexed_at": last,
        "embeddings_omitted": True, "favorites_omitted": True,
        "note": "Stored vectors and favorite counts are omitted under a hide list.",
    }


def scoped_history_stats(policy: PrivacyPolicy, reader: Any) -> Dict[str, Any]:
    """Retry the metadata and all shard counts together on file replacement."""
    return _history_counts(reader, policy)


@consistent_read
def _history_counts(reader: Any, policy: PrivacyPolicy) -> Dict[str, Any]:
    """Group by shard-local sender before accumulating counts or either time bound."""
    meta = SessionMetaIndex.build(reader, policy=policy)
    out: Dict[str, Any] = {"privacy_scoped": True}
    for key in ("chats", "contacts"):
        fetch = getattr(reader, "list_" + key, None)
        if callable(fetch):
            out[key] = sum(
                not is_session_excluded(policy, str(item.get("username") or ""), meta)
                for item in _paginate_reader_items(fetch, label=key)
            )
    total = visible_shards = 0
    first = last = None
    try:
        shards = reader.shards
        with shards.pinned():
            sources = list(shards.iter_shard_connections())
            if (sources and not shards.inventory_complete()) or len(sources) != len(shards.discover_shards()):
                raise ValueError("Incomplete shard inventory")
            for label, db in sources:
                before = total
                for (table,) in db.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name GLOB 'Msg_*'"):
                    if is_session_excluded(policy, table, meta):
                        continue
                    name = table.replace('"', '""')
                    for rid, count, lo, hi in db.execute(
                        f'SELECT real_sender_id, COUNT(*), MIN(CASE WHEN create_time>0 THEN create_time END), '
                        f'MAX(create_time) FROM main."{name}" GROUP BY real_sender_id'
                    ):
                        actor, display = reader.sender.resolve(label, rid or 0)
                        if (not actor or actor.isdecimal()) and (policy.excluded_contacts or policy.excluded_tags):
                            raise ValueError("Unresolved sender")
                        if policy.filter_message({"sender_wxid": actor, "sender": display},
                                                 meta.meta_map, _name_index=meta.name_index) is None:
                            continue
                        total += count
                        if lo:
                            first = min(first or lo, lo)
                            last = max(last or hi, hi)
                visible_shards += int(total > before)
    except (AttributeError, OSError, sqlite3.Error, TypeError, ValueError):
        return {**out, "messages_omitted": True, "time_span_omitted": True,
                "note": "Exact visible message count and time span could not be verified."}
    out.update(messages=total, shard_count=visible_shards)
    if first is not None:
        out.update({"from": first, "to": last})
    else:
        out.update(time_span_omitted=True, note="No visible message timestamps.")
    return out


class DossierFavorite(dict):
    """A public projection of a favorite already checked before its items were removed."""


def filter_dossier_payload(
    policy: PrivacyPolicy,
    built: Dict[str, Any],
    meta: MetaSource,
) -> Dict[str, Any]:
    """Canonical defense-in-depth dossier filtering shared by MCP and REST."""
    if policy.is_empty or not isinstance(built, Mapping):
        return dict(built) if isinstance(built, Mapping) else built
    meta_map, name_index, _ = _unwrap_meta(meta)
    resolved_name_index = (
        name_index if name_index is not None else policy.build_name_meta_index(meta_map)
    )

    c_info = built.get("contact") if isinstance(built.get("contact"), Mapping) else {}
    c_uname = str(c_info.get("username") or "").strip()
    if c_uname and (
        is_session_excluded(
            policy,
            c_uname,
            meta_map,
            extra_display=str(c_info.get("display_name") or ""),
            extra_remark=str(c_info.get("remark") or ""),
            extra_nick=str(c_info.get("nick_name") or ""),
            extra_alias=str(c_info.get("alias") or ""),
            is_group=False,
        )
        or is_target_excluded(policy, c_uname, meta, is_group=False)
    ):
        return {"schema": "wechat.core.v1", "found": False, "excluded": True}

    out = dict(built)
    if isinstance(out.get("direct_messages"), list):
        # DossierBuilder has already sanitized the complete XML before clipping to 300 chars.
        out["direct_messages"] = [
            dm for dm in out["direct_messages"] if isinstance(dm, Mapping)
            and not policy._is_person_excluded(
                str(dm.get("sender_wxid") or (c_uname if dm.get("sender") == "contact" else "")),
                str(dm.get("sender_name") or dm.get("sender") or ""),
                meta_map, resolved_name_index, c_uname,
            )
        ]

    if isinstance(out.get("candidates"), list):
        out["candidates"] = [
            cand
            for cand in out["candidates"]
            if isinstance(cand, Mapping)
            and not is_session_excluded(
                policy,
                str(cand.get("username") or ""),
                meta_map,
                extra_display=str(cand.get("display_name") or ""),
                extra_remark=str(cand.get("remark") or ""),
                extra_nick=str(cand.get("nick_name") or ""),
                extra_alias=str(cand.get("alias") or ""),
                is_group=None,
            )
        ]

    if isinstance(out.get("shared_groups"), list):
        filtered_groups = [
            grp
            for grp in out["shared_groups"]
            if isinstance(grp, Mapping)
            and not is_session_excluded(
                policy,
                str(grp.get("group_id") or grp.get("username") or ""),
                meta_map,
                extra_display=str(grp.get("display_name") or ""),
                is_group=True,
            )
        ]
        out["shared_groups"] = filtered_groups
        if isinstance(out.get("relationship"), Mapping):
            rel = dict(out["relationship"])
            rel["shared_group_count"] = len(filtered_groups)
            out["relationship"] = rel

    if isinstance(out.get("shared_media"), list):
        filtered_media: List[Any] = []
        for item in out["shared_media"]:
            if not isinstance(item, Mapping):
                filtered_media.append(item)
                continue
            cleaned_media = policy.filter_message(
                item, session_meta_map=meta_map, _name_index=resolved_name_index
            )
            if cleaned_media is not None:
                filtered_media.append(cleaned_media)
        out["shared_media"] = filtered_media

    if isinstance(out.get("favorites"), list):
        filtered_favs: List[Dict[str, Any]] = []
        for fav in out["favorites"]:
            cleaned_fav = fav if isinstance(fav, DossierFavorite) else filter_favorite(policy, fav, meta)
            if cleaned_fav is not None:
                filtered_favs.append(cleaned_fav)
        out["favorites"] = filtered_favs

    if isinstance(out.get("moments"), list):
        filtered_moments: List[Dict[str, Any]] = []
        for post in out["moments"]:
            if not isinstance(post, Mapping):
                continue
            cleaned_post = filter_moment_post(policy, post, meta)
            if cleaned_post is not None:
                filtered_moments.append(cleaned_post)
        out["moments"] = filtered_moments

    if isinstance(out.get("recalls"), list):
        filtered_recalls: List[Any] = []
        for rec in out["recalls"]:
            if not isinstance(rec, Mapping):
                filtered_recalls.append(rec)
                continue
            cleaned_rec = filter_recall(policy, rec, meta)
            if cleaned_rec is not None:
                filtered_recalls.append(cleaned_rec)
        out["recalls"] = filtered_recalls

    return out


@dataclass(frozen=True)
class PagedFilterResult:
    """Result of privacy-filtered batched pagination."""

    items: List[Dict[str, Any]]
    has_more: bool
    total: int
    total_is_exact: bool


def filter_transform_paged_items(
    fetch_page: Callable[[int, int], List[Dict[str, Any]]],
    transform_fn: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
    *,
    limit: int,
    offset: int,
    max_batch: int = 1000,
    count_total: bool = False,
    max_batches: int = 25,
) -> PagedFilterResult:
    """Collect, transform, and paginate bounded items across batched reader fetches.

    Supports arbitrary large offsets without hard single-fetch caps and optionally
    computes an accurate total visible count when ``count_total=True``.
    """
    eff_limit = max(1, min(int(limit), 1000))
    eff_offset = max(0, int(offset))
    cap = max(1, min(int(max_batch), 1000))
    if count_total or eff_offset >= 200:
        batch_size = min(cap, max(eff_limit * 2, eff_offset + eff_limit, min(cap, 200)))
    else:
        batch_size = min(cap, max(eff_limit * 2, min(cap, 200)))
    eff_max_batches = min(
        _MAX_METADATA_BATCHES,
        max(int(max_batches), ((eff_offset + eff_limit) // batch_size) + 25),
    )

    page: List[Dict[str, Any]] = []
    visible_count = 0
    scan_offset = 0
    exhausted = False

    for _ in range(eff_max_batches):
        raw = fetch_page(batch_size, scan_offset)
        if not raw:
            exhausted = True
            break
        for item in raw:
            transformed = transform_fn(item)
            if transformed is not None:
                if eff_offset <= visible_count < eff_offset + eff_limit:
                    page.append(transformed)
                visible_count += 1
                if not count_total and visible_count > eff_offset + eff_limit:
                    return PagedFilterResult(
                        items=page,
                        has_more=True,
                        total=visible_count,
                        total_is_exact=False,
                    )
        if len(raw) < batch_size:
            exhausted = True
            break
        scan_offset += len(raw)

    has_more = (eff_offset + len(page)) < visible_count or (not exhausted)
    return PagedFilterResult(
        items=page,
        has_more=has_more,
        total=visible_count,
        total_is_exact=exhausted,
    )


def filter_paged_items(
    fetch_page: Callable[[int, int], List[Dict[str, Any]]],
    keep_fn: Callable[[Dict[str, Any]], bool],
    *,
    limit: int,
    offset: int,
    max_batch: int = 1000,
    count_total: bool = False,
    max_batches: int = 25,
) -> PagedFilterResult:
    """Collect bounded filtered page accurately across batched reader fetches."""
    return filter_transform_paged_items(
        fetch_page,
        lambda item: dict(item) if keep_fn(item) else None,
        limit=limit,
        offset=offset,
        max_batch=max_batch,
        count_total=count_total,
        max_batches=max_batches,
    )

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

"""FastMCP server registering exactly 49 tools (39 Core + 10 legacy aliases) with safe error envelopes."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import unquote

import mcp.types as mcp_types
from mcp.server.fastmcp import Context, FastMCP

from chatvault_mcp.config import (
    Config,
    WeChatConfigError,
    _read_config_file_strict,
    load_config,
    load_send_config_fallback,
    resolve_imported_archive_path,
)
from chatvault_mcp.cursors import InvalidCursor, parse_snapshot_cursor
from chatvault_mcp.env import get_env, get_env_raw
from chatvault_mcp.db.doc_parser import extract_document_text
from chatvault_mcp.db.decompress import truncate_utf8_bytes
from chatvault_mcp.db.dossier import DossierBuilder, format_dossier_markdown
from chatvault_mcp.db.embeddings import build_embedding_client
from chatvault_mcp.db.favorites import FavoritesReader, strip_internal_favorite_fields
from chatvault_mcp.db.media import MediaManager, media_list_counts, prepare_inline_image
from chatvault_mcp.db.media_crypto import MediaDecodeError
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.open_loops import OpenLoopsTracker, format_open_loops_markdown
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.relationships import RelationshipAnalyzer
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.db.threads import is_noise_message, reconstruct_threads
from chatvault_mcp.db.timeline import TimelineReader
from chatvault_mcp.importers.forward_zip import ImportedArchiveReader, import_forward_zip
from chatvault_mcp.mcp.elicitation import (
    MAX_ELICITATION_BODY_CHARS,
    client_supports_elicitation,
    elicit_send_confirmation,
    preflight_send_policy,
)
from chatvault_mcp.mcp.errors import safe_error
from chatvault_mcp.mcp.media_enrichment import (
    DEFAULT_MAX_ENRICH,
    EnrichMediaMode,
    clamp_max_enrich,
    enrich_messages,
    enrich_session_message_groups,
    normalize_enrich_media,
    summarize_enrichment,
)
from chatvault_mcp.mcp.metadata import (
    TOOLSETS,
    main_server_instructions,
    resolve_allowed_tools,
    tool_annotation_for,
)
from chatvault_mcp.mcp.progress import (
    check_cancelled,
    report_progress,
    run_sync_with_progress,
)
from chatvault_mcp.mcp.protocol import ChatVaultMCP
from chatvault_mcp.mcp.push import install_event_push
from chatvault_mcp.mcp.spotlighting import (
    ToxicFlowGuard,
    apply_spotlighting,
    resolve_spotlighting_enabled,
    resolve_spotlighting_mode,
    sanitize_untrusted_text,
)
from chatvault_mcp.privacy import PrivacyPolicy, redact_message, redact_sensitive, redact_text
from chatvault_mcp.privacy_scope import (
    excluded_search_sessions,
    PolicyProvider,
    PrivacyMetadataError,
    SessionMetaIndex,
    filter_dossier_payload,
    filter_favorite,
    filter_favorites_payload,
    filter_moment_post,
    filter_paged_items,
    filter_recall,
    filter_transform_paged_items,
    filter_index_hit,
    scoped_recall_stats,
    scoped_index_stats,
    media_source_visible,
    visible_event_page,
    is_moment_author_excluded,
    is_moment_finder_excluded,
    is_session_excluded,
    is_target_excluded,
    resolve_meta_matches_by_name,
)
from chatvault_mcp.reply.ledger import LedgerUnavailable, OutboundLedger
from chatvault_mcp.reply.receipts import account_scope, operation_view
from chatvault_mcp.reply.reconcile import check_history
from chatvault_mcp.send import (
    SendAdapterConfig,
    approve_and_send as _approve_and_send,
    resolve_outbound_ledger_path,
    send_text as _send_text,
)
from chatvault_mcp.send_policy import SendSafetyPolicy, TOXIC_FLOW_REVIEW_REASON
from chatvault_mcp.watcher.recall import RecallArchive, _safe_int
from chatvault_mcp.watcher.recall_merge import (
    DEFAULT_MESSAGE_SCAN_CAP,
    RecalledRecord,
    StreamKey,
    compute_page_window_bounds,
    decode_message_cursor,
    load_recalls_readonly,
    merge_recalls_inline,
    paginate_unified_messages,
)

logger = logging.getLogger("chatvault_mcp.mcp.server")

# Authoritative required argument schema for all 49 FastMCP tools
TOOL_REQUIRED: Dict[str, List[str]] = {
    # 39 Core tools
    "wechat_core_health": [],
    "wechat_core_sessions": [],
    "wechat_core_stats": [],
    "wechat_core_sync_history": [],
    "wechat_core_contacts": [],
    "wechat_core_group_members": ["group"],
    "wechat_core_resolve_session": ["query"],
    "wechat_core_messages": ["session"],
    "wechat_core_threads": ["session"],
    "wechat_core_context": ["session"],
    "wechat_core_unread": [],
    "wechat_core_dossier": ["contact"],
    "wechat_core_relationships": [],
    "wechat_core_favorites": [],
    "wechat_core_timeline": [],
    "wechat_core_recalls": [],
    "wechat_core_recall_stats": [],
    "wechat_core_search": ["query", "session"],
    "wechat_core_search_all": ["query"],
    "wechat_core_import_zip": ["zip_path"],
    "wechat_core_imported_search": ["query"],
    "wechat_core_moments": [],
    "wechat_core_moments_search": ["query"],
    "wechat_core_moments_image_export": ["tid"],
    "wechat_core_moments_cache_export": [],
    "wechat_core_refresh": [],
    "wechat_core_events": ["group"],
    "wechat_core_media_status": ["group", "source_server_id"],
    "wechat_core_media_inbox": [],
    "wechat_core_download_original": ["session", "source_server_id"],
    "wechat_core_media_operation": ["operation_id"],
    "wechat_core_media_retention": [],
    "wechat_core_media_export": ["resource_id", "session", "source_server_id"],
    "wechat_core_audio_derive": ["resource_id", "session", "source_server_id"],
    "wechat_core_image_derive": ["resource_id", "session", "source_server_id"],
    "wechat_core_send_text": ["body", "idempotency_key", "target"],
    "wechat_core_reply_quote": ["body", "idempotency_key", "source_server_id", "target"],
    "wechat_core_operation_get": ["idempotency_key"],
    "wechat_core_reconcile": ["idempotency_key"],
    "wechat_core_queue_control": ["paused"],
    # 10 Legacy alias tools
    "wechat_stats": [],
    "wechat_chats": [],
    "wechat_messages": ["username"],
    "wechat_search": ["q"],
    "wechat_contacts": [],
    "wechat_sync": [],
    "wechat_moments": [],
    "wechat_moments_search": ["query"],
    "wechat_moments_image_export": ["tid"],
    "wechat_moments_cache_export": [],
}

_MAX_MCP_CONTENT_BYTES = 256 * 1024
_MCP_CAPPED_TEXT_KEYS = frozenset(
    {
        "content",
        "body",
        "text",
        "original_content",
        "recalled_content",
        "quote_content",
        "quoted_content",
        "description",
        "markdown",
    }
)


def _cap_mcp_payload_content(payload: Any, *, max_bytes: int = _MAX_MCP_CONTENT_BYTES) -> Any:
    """Bound individual message text fields returned over MCP so 2 MiB DB payloads cannot bloat tool JSON."""
    if isinstance(payload, dict):
        changed = False
        out: Dict[str, Any] = {}
        for k, v in payload.items():
            if k in _MCP_CAPPED_TEXT_KEYS and isinstance(v, str):
                if len(v) * 4 > max_bytes:
                    enc = v.encode("utf-8", errors="replace")
                    if len(enc) > max_bytes:
                        out[k] = truncate_utf8_bytes(enc, max_bytes) + "... [TRUNCATED]"
                        changed = True
                        continue
                out[k] = v
            else:
                nv = _cap_mcp_payload_content(v, max_bytes=max_bytes)
                if nv is not v:
                    changed = True
                out[k] = nv
        return out if changed else payload
    if isinstance(payload, list):
        changed = False
        out_list = []
        for item in payload:
            ni = _cap_mcp_payload_content(item, max_bytes=max_bytes)
            if ni is not item:
                changed = True
            out_list.append(ni)
        return out_list if changed else payload
    return payload


def create_mcp_server(
    config: Optional[Config] = None,
    reader: Optional[HistoryReader] = None,
    journal: Optional[Any] = None,
    recall_archive: Optional[Any] = None,
    core_only: Optional[bool] = None,
    outbound_ledger: Optional[OutboundLedger] = None,
    media_manager: Optional[MediaManager] = None,
    *,
    toolsets: Optional[Union[str, Iterable[str]]] = None,
    read_only: Optional[bool] = None,
    demo_mode: bool = False,
    spotlighting: Optional[bool] = None,
    spotlighting_mode: Optional[str] = None,
    toxic_flow_guard: Optional[ToxicFlowGuard] = None,
) -> FastMCP:
    """Create and configure the FastMCP server (50 tools by default, or filtered via core_only/toolsets/read_only)."""
    if core_only is None:
        raw_core = (get_env("CHATVAULT_MCP_CORE_ONLY") or "").strip().lower()
        resolved_core_only = raw_core in ("1", "true", "yes", "on")
    else:
        resolved_core_only = bool(core_only)

    if read_only is None:
        raw_read_only = (get_env("CHATVAULT_MCP_READ_ONLY") or "").strip().lower()
        if not raw_read_only:
            resolved_read_only = False
        elif raw_read_only in ("1", "true", "yes", "on"):
            resolved_read_only = True
        elif raw_read_only in ("0", "false", "no", "off"):
            resolved_read_only = False
        else:
            raise ValueError(
                f"Invalid CHATVAULT_MCP_READ_ONLY value: {raw_read_only!r}. "
                "Expected one of 1/true/yes/on/0/false/no/off."
            )
    else:
        resolved_read_only = bool(read_only)

    if toolsets is None:
        raw_toolsets = get_env("CHATVAULT_MCP_TOOLSETS")
        resolved_toolsets: Optional[Union[str, Iterable[str]]] = (
            raw_toolsets.strip() if raw_toolsets is not None and raw_toolsets.strip() else None
        )
    else:
        resolved_toolsets = toolsets

    allowed_tools = resolve_allowed_tools(
        resolved_toolsets,
        core_only=resolved_core_only,
        read_only=resolved_read_only,
    )

    resolved_spotlighting = resolve_spotlighting_enabled(spotlighting)
    resolved_spotlighting_mode = resolve_spotlighting_mode(spotlighting_mode)

    instructions = main_server_instructions(allowed_tools, read_only=resolved_read_only, demo=demo_mode)
    server = ChatVaultMCP("wechat", instructions=instructions)
    sync_handlers = server.sync_handlers

    def _register_tool(
        name: Optional[str] = None, **kwargs: Any
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            annotation = tool_annotation_for(tool_name)
            if tool_name not in allowed_tools:
                return fn
            if resolved_read_only and annotation.readOnlyHint is not True:
                return fn
            sync_handlers.setdefault(tool_name, fn)
            return server.tool(
                name=name,
                annotations=annotation,
                **kwargs,
            )(fn)

        return _decorator

    reader_was_auto_created = reader is None
    if reader is None and config is None:
        try:
            _read_config_file_strict(require_explicit=False)
            config = load_config()
        except WeChatConfigError as e:
            if "No WeChat accounts found" in str(e):
                config = load_send_config_fallback()
            else:
                raise
        except Exception as e:
            logger.warning("Could not auto-load config for HistoryReader: %s", redact_sensitive(str(e)))

    auto_sync_core: Optional[Callable[[], Any]] = None
    core_refresh_syncer: Optional[Callable[[], Any]] = None
    explicit_syncer: Optional[Callable[[], Any]] = None
    if (
        reader_was_auto_created
        and not demo_mode
        and config is not None
        and getattr(config, "db_dir", None) is not None
        and getattr(config, "keys_file", None) is not None
        and config.db_dir.is_dir()
        and config.keys_file.is_file()
    ):
        from chatvault_mcp.crypto.sync import SyncManager

        sync_manager = SyncManager(config)
        auto_sync_raw = (get_env("CHATVAULT_MCP_AUTO_SYNC", default="1") or "1").strip().lower()
        auto_sync_enabled = auto_sync_raw not in ("0", "false", "off", "no")
        try:
            auto_sync_interval = max(
                0.0, float(get_env("CHATVAULT_MCP_AUTO_SYNC_INTERVAL", default="2.0") or "2.0")
            )
        except ValueError:
            auto_sync_interval = 2.0

        def _release_reader_handles_win32() -> None:
            if sys.platform == "win32" and reader is not None:
                shards = getattr(reader, "shards", None)
                if shards is not None:
                    shards.close()

        def _explicit_syncer() -> Any:
            _release_reader_handles_win32()
            return sync_manager.sync_all(force=False, failure_cooldown_seconds=0.0)

        def _core_refresh_syncer() -> Any:
            _release_reader_handles_win32()
            return sync_manager.sync_core_if_stale(
                min_interval_seconds=0.0, force=False, failure_cooldown_seconds=0.0
            )

        explicit_syncer = _explicit_syncer
        core_refresh_syncer = _core_refresh_syncer
        if auto_sync_enabled:
            def _auto_sync_core() -> Any:
                _release_reader_handles_win32()
                return sync_manager.sync_core_if_stale(min_interval_seconds=auto_sync_interval)

            auto_sync_core = _auto_sync_core

    # An injected snapshot must not silently borrow a different account's
    # configured cache, privacy rules or ledger.
    reader_dir = getattr(reader, "db_dir", None)
    if config is not None and isinstance(reader_dir, (str, Path)):
        if Path(reader_dir).resolve() != Path(config.decrypted_dir).resolve():
            raise WeChatConfigError("MCP snapshot does not match the configured data directory")
    recall_dir = reader_dir or (config.decrypted_dir if config else None)
    if reader is None:
        reader = HistoryReader(
            recall_dir if recall_dir is not None else Path("decrypted"),
            syncer=explicit_syncer,
        )
    moments_reader = MomentsReader(
        recall_dir if recall_dir is not None else Path("decrypted"),
        container_dir=config.wechat_base_dir if config else None,
        account_id=config.wxid if config else None,
        image_aes_key=config.image_aes_key if config else None,
        image_xor_key=config.image_xor_key if config else None,
        keys_file=config.keys_file if config else None,
    )
    active_media = media_manager or MediaManager(
        reader=reader,
        wechat_base_dir=config.wechat_base_dir if config else None,
        media_export_dir=config.media_export_dir if config else None,
        decoded_image_dir=config.decoded_image_dir if config else None,
        audio_export_dir=config.audio_export_dir if config else None,
        image_aes_key=config.image_aes_key if config else None,
        image_xor_key=config.image_xor_key if config else None,
        keys_file=config.keys_file if config else None,
        account_id=config.wxid if config else None,
    )

    # The default reader can look for legacy data without opting into an archive write.
    configured_recall_path = (
        config.recall_archive_path
        if config is not None and config.recall_archive_path is not None
        else None
    )
    if recall_archive is None and recall_dir is not None:
        try:
            recall_archive = RecallArchive(
                recall_dir,
                archive_path=configured_recall_path,
                reader=reader,
                create_if_missing=False,
            )
        except Exception as e:
            logger.debug("RecallArchive auto-initialization note: %s", e)
            recall_archive = None

    def _get_recall_archive_path() -> Optional[Path]:
        if recall_archive is not None:
            arch_path = getattr(recall_archive, "archive_path", None)
            if arch_path is not None:
                return Path(arch_path)
        if configured_recall_path is not None:
            return Path(configured_recall_path)
        if recall_dir is not None:
            return Path(recall_dir) / "recall-archive.sqlite"
        return None

    def _resolve_recall_display_name(
        sess_id: str, meta_map: Mapping[str, Mapping[str, Any]]
    ) -> str:
        meta = meta_map.get(sess_id)
        if meta and meta.get("display_name"):
            return str(meta["display_name"])
        sender_res = getattr(reader, "sender", None)
        if sender_res is not None and hasattr(sender_res, "resolve_display_name"):
            try:
                disp = sender_res.resolve_display_name(sess_id)
                if disp:
                    return str(disp)
            except Exception:
                pass
        return sess_id

    base_data_dir = Path(recall_dir) if recall_dir is not None else Path("decrypted")
    favorites_reader = FavoritesReader(base_data_dir, reader=reader)
    multimodal_index = MultimodalIndex(base_data_dir)

    def _resolve_stt_config() -> Tuple[Optional[Union[str, Path]], Optional[str]]:
        model_p = (config.whisper_model_path if config else None) or get_env(
            "CHATVAULT_WHISPER_MODEL"
        )
        cmd_str = (config.transcribe_cmd if config else None) or get_env(
            "CHATVAULT_TRANSCRIBE_CMD"
        )
        return model_p, cmd_str
    def _new_dossier_builder(policy: PrivacyPolicy) -> DossierBuilder:
        return DossierBuilder(
            reader,
            moments_reader=moments_reader,
            recall_archive=recall_archive,
            favorites_reader=favorites_reader,
            self_wxid=config.wxid if config else None,
            privacy_policy=policy,
        )

    server.recall_archive = recall_archive
    server.journal = journal

    initial_send_policy = (
        SendSafetyPolicy() if demo_mode else SendSafetyPolicy.from_env_and_config(config)
    )
    active_toxic_guard = toxic_flow_guard or ToxicFlowGuard(
        ttl_seconds=initial_send_policy.toxic_flow_ttl_seconds,
        min_overlap_chars=initial_send_policy.toxic_flow_min_overlap_chars,
    )
    server.spotlighting_enabled = resolved_spotlighting
    server.spotlighting_mode = resolved_spotlighting_mode
    server.toxic_flow_guard = active_toxic_guard

    ledger_cache: Dict[str, Optional[OutboundLedger]] = {"instance": outbound_ledger}

    def _resolve_ledger_path() -> Optional[Path]:
        if demo_mode:
            if config is not None and config.runtime_dir is not None:
                return (Path(config.runtime_dir) / "outbound.sqlite").resolve()
            return None
        env_override = get_env("CHATVAULT_SEND_LEDGER")
        if env_override:
            path = Path(env_override).expanduser()
            return path if resolved_read_only else path.resolve()
        return resolve_outbound_ledger_path(config=config)

    def _get_outbound_ledger(create: bool = False) -> Optional[OutboundLedger]:
        if resolved_read_only:
            # Never reuse a writable injected ledger: even get/counts can recover leases.
            path = outbound_ledger.db_path if outbound_ledger is not None else _resolve_ledger_path()
            return OutboundLedger.open_read_only(path) if path is not None else None
        if ledger_cache["instance"] is not None:
            return ledger_cache["instance"]
        path = _resolve_ledger_path()
        if path is None:
            return None
        if not create and not path.is_file():
            return None
        ledger_cache["instance"] = OutboundLedger(path)
        return ledger_cache["instance"]

    def safe(method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Wrap method in safe error envelope to redact personal info and prevent crashes."""
        try:
            return method(*args, **kwargs)
        except Exception as error:
            return safe_error(error)

    def _wrap_untrusted(
        payload: Any,
        *,
        source_session: Optional[str] = None,
        ingest_toxic_flow: bool = True,
    ) -> Any:
        if isinstance(payload, Mapping) and payload.get("schema") == "wechat.core.error.v1":
            return payload
        bounded = _cap_mcp_payload_content(payload)
        if ingest_toxic_flow:
            active_toxic_guard.record_payload(bounded, default_session=source_session)
        return apply_spotlighting(
            bounded,
            enabled=resolved_spotlighting,
            mode=resolved_spotlighting_mode,
        )

    def safe_untrusted(
        method: Callable[..., Any],
        *args: Any,
        source_session: Optional[str] = None,
        ingest_toxic_flow: bool = True,
        **kwargs: Any,
    ) -> Any:
        """Execute read/search/media tool safely, ingest toxic-flow digests, and apply Spotlighting."""
        return _wrap_untrusted(
            safe(method, *args, **kwargs),
            source_session=source_session,
            ingest_toxic_flow=ingest_toxic_flow,
        )

    def _media_mode(value: EnrichMediaMode) -> EnrichMediaMode:
        mode = normalize_enrich_media(value)
        return "cached" if resolved_read_only and mode == "auto" else mode

    def _refresh_reader() -> None:
        if demo_mode and resolved_read_only:
            reader.invalidate_caches()
        else:
            reader.refresh()

    def _ensure_fresh(refresh: bool = False) -> None:
        """Keep core DBs fresh automatically or via explicit refresh without failing reads."""
        if reader is None:
            return
        if refresh:
            if core_refresh_syncer is not None:
                core_refresh_syncer()
                if hasattr(reader, "invalidate_caches"):
                    reader.invalidate_caches()
                    return
            _refresh_reader()
            return
        if auto_sync_core is not None:
            try:
                summary = auto_sync_core()
                if summary is not None and getattr(summary, "synced", 0) > 0:
                    if hasattr(reader, "invalidate_caches"):
                        reader.invalidate_caches()
                    else:
                        shards = getattr(reader, "shards", None)
                        if shards is not None:
                            shards.close()
                        sender_obj = getattr(reader, "sender", None)
                        if sender_obj is not None:
                            sender_obj.reload()
            except Exception as exc:
                logger.debug("Pre-query auto-sync skipped: %s", type(exc).__name__)

    policy_provider = PolicyProvider(config)
    _get_privacy_policy = policy_provider.get

    def _list_all_chats(
        max_batches: int = 20, batch_size: int = 1000
    ) -> List[Mapping[str, Any]]:
        if not hasattr(reader, "list_chats"):
            return []
        chats: List[Mapping[str, Any]] = []
        offset = 0
        for _ in range(max_batches):
            try:
                batch = reader.list_chats(limit=batch_size, offset=offset)
            except TypeError:
                batch = reader.list_chats(limit=batch_size) if offset == 0 else []
            if not batch:
                break
            chats.extend(chat for chat in batch if isinstance(chat, Mapping))
            if len(batch) < batch_size:
                break
            offset += len(batch)
        return chats

    meta_index_cache: Optional[tuple[tuple, SessionMetaIndex]] = None

    def _meta_source_fp() -> Optional[tuple]:
        if not isinstance(reader, HistoryReader):
            return None
        try:
            paths = [reader.contact_db, reader.session_db, *reader.shards.discover_shards()]
            if any(p.is_symlink() or Path(f"{p}-wal").exists() for p in paths):
                return None
            return tuple((p, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                         for p in paths for st in (p.stat(),))
        except OSError:
            return None

    def _build_session_meta_index(
        policy: Optional[PrivacyPolicy] = None, *, include_chats: bool = True
    ) -> SessionMetaIndex:
        nonlocal meta_index_cache
        if policy is not None and policy.is_empty:
            return SessionMetaIndex.empty()
        source = _meta_source_fp()
        key = (source, include_chats, policy)
        cached = meta_index_cache
        if source is not None and cached is not None and cached[0] == key:
            return cached[1]
        built = SessionMetaIndex.build(reader, include_chats=include_chats, policy=policy)
        if source is not None and source == _meta_source_fp():
            meta_index_cache = (key, built)
        return built

    def _filter_favorites_response(res: Dict[str, Any]) -> Dict[str, Any]:
        policy = _get_privacy_policy()
        if not isinstance(res.get("favorites"), list):
            return res
        meta_index = _build_session_meta_index(policy) if not policy.is_empty else SessionMetaIndex.empty()
        return filter_favorites_payload(policy, res, meta_index)

    def _parse_offset_cursor(cursor: Optional[str], offset: int) -> int:
        if cursor and offset > 0:
            raise InvalidCursor("Use either a snapshot cursor or offset, not both")
        if cursor is not None and cursor != "":
            return parse_snapshot_cursor(cursor)
        return max(0, int(offset))

    unavailable_session = {
        "session_found": False,
        "hint": "Review the filters and use wechat_core_resolve_session to select a conversation.",
    }

    def _session_status(session: str, rows: list) -> dict:
        """Call only after privacy filtering. A contact alone is not a conversation."""
        if rows:
            return {"session_found": True}
        if not isinstance(reader, HistoryReader):
            return {}
        if reader.shards.table_exists_anywhere(md5_table(session)) or (
            reader.session_db.is_file() and reader.list_chats(limit=1, allowed_sessions=frozenset({session}))
        ):
            return {"session_found": True}
        return unavailable_session

    def _apply_max_chars_budget(
        messages: List[Dict[str, Any]],
        max_chars: Optional[int],
        *,
        keep_tail: bool,
    ) -> tuple[List[Dict[str, Any]], bool, int]:
        if max_chars is None or max_chars <= 0 or not messages:
            return messages, False, 0
        budget = max(200, min(int(max_chars), 200_000))
        sizes = [
            len(json.dumps(m, ensure_ascii=False, separators=(",", ":")))
            for m in messages
        ]
        # Account roughly for JSON array commas/brackets.
        total_size = sum(sizes) + max(0, len(sizes) - 1) + 2
        if total_size <= budget:
            return messages, False, 0

        ordered_indices = (
            list(range(len(messages) - 1, -1, -1))
            if keep_tail
            else list(range(len(messages)))
        )
        kept_indices: List[int] = []
        used = 2
        for idx in ordered_indices:
            item_cost = sizes[idx] + (1 if kept_indices else 0)
            if not kept_indices:
                kept_indices.append(idx)
                used += sizes[idx]
            elif used + item_cost <= budget:
                kept_indices.append(idx)
                used += item_cost
            else:
                break

        if keep_tail:
            kept_indices.reverse()

        kept = [messages[i] for i in kept_indices]
        if len(kept) == 1 and used > budget:
            single = dict(kept[0])
            media_text = single.get("media_text")
            if (
                isinstance(media_text, Mapping)
                and isinstance(media_text.get("text"), str)
                and media_text["text"]
            ):
                mt_copy = dict(media_text)
                mt_val = mt_copy["text"]
                cur_size = (
                    len(json.dumps(single, ensure_ascii=False, separators=(",", ":"))) + 2
                )
                if cur_size > budget:
                    overhead = cur_size - len(json.dumps(mt_val, ensure_ascii=False))
                    avail = max(16, budget - overhead - 32)
                    if len(mt_val) > avail:
                        mt_copy["text"] = mt_val[:avail] + "… [truncated]"
                        mt_copy["truncated"] = True
                        single["media_text"] = mt_copy
            cur_size = len(json.dumps(single, ensure_ascii=False, separators=(",", ":"))) + 2
            content = single.get("content")
            if cur_size > budget and isinstance(content, str) and content:
                overhead = cur_size - len(json.dumps(content, ensure_ascii=False))
                avail = max(16, budget - overhead - 16)
                if len(content) > avail:
                    single["content"] = content[:avail] + "… [truncated]"
            kept = [single]
        omitted = len(messages) - len(kept)
        return kept, True, omitted

    def _search_reader(
        q_str: str,
        *,
        limit: int,
        offset: int = 0,
        session: Optional[str] = None,
        since_time: Optional[int] = None,
        until_time: Optional[int] = None,
        type_: Optional[int] = None,
        sender: Optional[str] = None,
        compact: bool = False,
        excluded_sessions: Optional[Iterable[str]] = None,
    ) -> tuple[List[Dict[str, Any]], bool]:
        """Call reader.search_messages with supported Phase-A kwargs while preserving filters."""
        full_kw: Dict[str, Any] = {"limit": limit, "offset": offset}
        if session is not None:
            full_kw["session"] = session
        if since_time is not None:
            full_kw["since_time"] = since_time
        if until_time is not None:
            full_kw["until_time"] = until_time
        if type_ is not None:
            full_kw["type_"] = type_
        if sender is not None:
            full_kw["sender"] = sender
        if compact:
            full_kw["compact"] = True
        if excluded_sessions:
            full_kw["excluded_sessions"] = excluded_sessions

        supports_offset = False
        call_kw: Dict[str, Any] = full_kw
        try:
            sig = inspect.signature(reader.search_messages)
            params = sig.parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if accepts_var_kw:
                supports_offset = True
                call_kw = full_kw
            else:
                supports_offset = "offset" in params
                call_kw = {k: v for k, v in full_kw.items() if k in params}
        except (TypeError, ValueError):
            supports_offset = True
            call_kw = full_kw

        try:
            return list(reader.search_messages(q_str, **call_kw)), supports_offset
        except TypeError:
            base_kw: Dict[str, Any] = {"limit": limit}
            if session is not None:
                base_kw["session"] = session
            return list(reader.search_messages(q_str, **base_kw)), False

    def _run_privacy_filtered_search(
        q_str: str,
        *,
        eff_limit: int,
        parsed_offset: int,
        policy: PrivacyPolicy,
        meta_map: Mapping[str, Mapping[str, Any]],
        name_index: Mapping[str, List[Mapping[str, Any]]],
        session: Optional[str] = None,
        since_time: Optional[int] = None,
        until_time: Optional[int] = None,
        type_: Optional[int] = None,
        sender: Optional[str] = None,
        compact: bool = False,
    ) -> tuple[List[Dict[str, Any]], bool]:
        """Run privacy-aware paginated search, handling readers without offset support."""
        excluded_sessions: Optional[List[str]] = None
        if session is None and not policy.is_empty:
            excluded_sessions = excluded_search_sessions(policy, meta_map)

        can_tight_probe = bool(
            excluded_sessions
            and not policy.excluded_contacts
            and not policy.excluded_tags
        )
        if can_tight_probe:
            probe_limit = min(1000, max((parsed_offset + eff_limit) * 2, 40))
        else:
            probe_limit = (
                min(1000, max((parsed_offset + eff_limit) * 4, 250))
                if parsed_offset == 0
                else min(1000, max((parsed_offset + eff_limit) * 2, 200))
            )
        first_raw, supports_offset = _search_reader(
            q_str,
            limit=probe_limit,
            offset=parsed_offset,
            session=session,
            since_time=since_time,
            until_time=until_time,
            type_=type_,
            sender=sender,
            compact=compact,
            excluded_sessions=excluded_sessions,
        )
        if not supports_offset:
            raw_res = first_raw
            filtered_all = [
                fm
                for fm in (
                    policy.filter_message(
                        m,
                        session_meta_map=meta_map,
                        _name_index=name_index,
                        query=q_str,
                    )
                    for m in raw_res
                )
                if fm is not None
            ]
            need_count = parsed_offset + eff_limit
            if (
                len(filtered_all) <= need_count
                and len(raw_res) == probe_limit
                and probe_limit < 1000
            ):
                raw_res, _ = _search_reader(
                    q_str,
                    limit=1000,
                    offset=0,
                    session=session,
                    since_time=since_time,
                    until_time=until_time,
                    type_=type_,
                    sender=sender,
                    compact=compact,
                    excluded_sessions=excluded_sessions,
                )
                filtered_all = [
                    fm
                    for fm in (
                        policy.filter_message(
                            m,
                            session_meta_map=meta_map,
                            _name_index=name_index,
                            query=q_str,
                        )
                        for m in raw_res
                    )
                    if fm is not None
                ]
                has_more_uncapped = len(raw_res) == 1000
            else:
                has_more_uncapped = len(raw_res) == probe_limit and probe_limit == 1000
            page = filtered_all[parsed_offset : parsed_offset + eff_limit]
            return page, (len(filtered_all) > need_count or has_more_uncapped)

        if parsed_offset == 0:
            kept_first = [
                fm
                for fm in (
                    policy.filter_message(
                        m,
                        session_meta_map=meta_map,
                        _name_index=name_index,
                        query=q_str,
                    )
                    for m in first_raw
                )
                if fm is not None
            ]
            if len(kept_first) > eff_limit or len(first_raw) < probe_limit:
                return kept_first[:eff_limit], len(kept_first) > eff_limit

        paged = filter_transform_paged_items(
            lambda lim, off: _search_reader(
                q_str,
                limit=lim,
                offset=off,
                session=session,
                since_time=since_time,
                until_time=until_time,
                type_=type_,
                sender=sender,
                compact=compact,
                excluded_sessions=excluded_sessions,
            )[0],
            lambda msg: policy.filter_message(
                msg,
                session_meta_map=meta_map,
                _name_index=name_index,
                query=q_str,
            ),
            limit=eff_limit,
            offset=parsed_offset,
        )
        return paged.items, paged.has_more

    # -----------------------------------------------------------------------
    # 39 Core Tools
    # -----------------------------------------------------------------------

    def _queue_info() -> dict:
        try:
            ledger = _get_outbound_ledger(create=False)
            counts = ledger.counts() if ledger is not None else {}
            state = ledger.queue_state() if ledger is not None else {}
        except LedgerUnavailable as exc:
            return {"available": False, "reason": "ledger_unavailable", "hint": str(exc)}

        info = {
            "paused": state.get("paused", False),
            "paused_reason": redact_sensitive(state["paused_reason"]) if state.get("paused_reason") else None,
            "consecutive_failures": state.get("consecutive_failures", 0),
            **{key: counts.get(key, 0) for key in (
                "pending", "sending", "submitted", "unknown", "unbound", "staged", "sent", "failed",
                "awaiting_approval", "rejected",
            )},
        }
        if counts.get("inferred_unknown"):
            info.update(
                inferred_unknown=counts["inferred_unknown"], inference_reason="lease_expired", inference_persisted=False,
            )
        return info

    @_register_tool()
    def wechat_core_health() -> dict:
        """Version, service health, configured read/event/send scope and queue state."""
        def _impl() -> dict:
            shards = getattr(reader, "shards", None)
            contact_db = getattr(reader, "contact_db", None)
            session_db = getattr(reader, "session_db", None)
            reader_db_dir = getattr(reader, "db_dir", None)
            db_avail = bool(
                (shards is not None and shards.discover_shards())
                or (contact_db is not None and contact_db.exists())
                or (session_db is not None and session_db.exists())
            )
            send_cfg = SendAdapterConfig() if demo_mode else SendAdapterConfig.from_env_and_config(config)
            send_policy = SendSafetyPolicy() if demo_mode else SendSafetyPolicy.from_env_and_config(config)
            caps = ["history", "events"]
            if moments_reader.db_path.is_file():
                caps.append("moments")
            if reader_db_dir is not None and (
                (Path(reader_db_dir) / "hardlink" / "hardlink.db").is_file()
                or any((Path(reader_db_dir) / "message").glob("media_*.db"))
            ):
                caps.append("media")
            if send_cfg.api_url:
                caps.append("send")
            if favorites_reader.available():
                caps.append("favorites")
            if multimodal_index.exists():
                caps.append("multimodal_index")
            try:
                if resolve_imported_archive_path(config, ignore_env=demo_mode).is_file():
                    caps.append("imported_archive")
            except WeChatConfigError:
                pass

            queue_info = _queue_info()
            policy = _get_privacy_policy()
            visible_blocked_targets = list(send_cfg.blocked_targets)
            if not policy.is_empty and visible_blocked_targets:
                try:
                    health_meta = _build_session_meta_index(policy)
                except PrivacyMetadataError:
                    visible_blocked_targets = []
                else:
                    visible_blocked_targets = [
                        t
                        for t in visible_blocked_targets
                        if not is_target_excluded(policy, t, health_meta)
                    ]
            payload = {
                "schema": "wechat.core.v1",
                "status": "ok",
                "service": "running",
                "wechat_version": "4.x",
                "db_available": db_avail,
                "send_scope": send_cfg.send_scope,
                "send_policy": send_policy.to_summary_dict(),
                "blocked_targets": visible_blocked_targets,
                "blocked_targets_count": len(send_cfg.blocked_targets),
                "capabilities": caps,
                "queue": queue_info,
                "privacy": policy.summary(),
                "spotlighting": {
                    "enabled": resolved_spotlighting,
                    "mode": resolved_spotlighting_mode,
                },
            }
            if demo_mode:
                payload["demo_mode"] = True
            return payload
        return safe(_impl)

    @_register_tool()
    def wechat_core_sessions(
        limit: int = 100,
        offset: int = 0,
        refresh: bool = False,
        query: str = "",
        is_group: Optional[bool] = None,
        unread_only: bool = False,
        since: Optional[int] = None,
    ) -> dict:
        """Read existing all-account history sessions with optional filters; freshness is explicit."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            filter_kw: Dict[str, Any] = {}
            if query:
                filter_kw["query"] = query
            if is_group is not None:
                filter_kw["is_group"] = is_group
            if unread_only:
                filter_kw["unread_only"] = True
            if since is not None:
                filter_kw["since_time"] = since

            eff_limit = max(1, min(int(limit), 1000))
            eff_offset = max(0, int(offset))
            policy = _get_privacy_policy()
            if policy.is_empty:
                fetch_lim = min(1000, eff_limit + 1)
                raw_sessions = reader.list_chats(limit=fetch_lim, offset=eff_offset, **filter_kw)
                has_more = len(raw_sessions) > eff_limit or (
                    eff_limit == 1000 and len(raw_sessions) == 1000
                )
                sessions = raw_sessions[:eff_limit]
            else:
                meta_index = _build_session_meta_index(policy)
                q_low = (query or "").strip().lower()
                # Fetch without SQL-side query so hidden raw summaries are scrubbed BEFORE matching.
                # Redacted placeholder text (e.g. "[已隐藏]") is also excluded from query matching so
                # searching placeholder characters cannot reveal hidden summaries via count or has_more.
                unqueried_filter_kw = {k: v for k, v in filter_kw.items() if k != "query"}

                def _filter_sanitize_session(sess: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                    uname = str(sess.get("username") or "")
                    if is_session_excluded(
                        policy,
                        uname,
                        meta_index,
                        extra_display=str(sess.get("display_name") or ""),
                        extra_remark=str(sess.get("remark") or ""),
                        extra_nick=str(sess.get("nick_name") or ""),
                        extra_alias=str(sess.get("alias") or ""),
                        extra_tags=sess.get("tags"),
                        is_group=sess.get("is_group")
                        if isinstance(sess.get("is_group"), bool)
                        else None,
                    ):
                        return None
                    sanitized = policy.sanitize_session(
                        sess,
                        session_meta_map=meta_index.meta_map,
                        _name_index=meta_index.name_index,
                    )
                    if q_low:
                        summary_hidden = sanitized.get("summary") != sess.get("summary")
                        meta = meta_index.meta_map.get(uname) or {}
                        visible_haystack = (
                            uname,
                            sanitized.get("display_name", ""),
                            sess.get("remark") or meta.get("remark", ""),
                            sess.get("nick_name") or meta.get("nick_name", ""),
                            sess.get("alias") or meta.get("alias", ""),
                            "" if summary_hidden else sanitized.get("summary", ""),
                        )
                        if not any(q_low in str(val).lower() for val in visible_haystack if val):
                            return None
                    return sanitized

                paged = filter_transform_paged_items(
                    lambda lim, off: reader.list_chats(limit=lim, offset=off, **unqueried_filter_kw),
                    _filter_sanitize_session,
                    limit=eff_limit,
                    offset=eff_offset,
                )
                sessions, has_more = paged.items, paged.has_more
            return {
                "schema": "wechat.core.v1",
                "sessions": sessions,
                "total": len(sessions),
                "offset": eff_offset,
                "limit": eff_limit,
                "has_more": has_more,
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_stats(refresh: bool = False) -> dict:
        """Count stored sessions/messages and their time span across all existing shards."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            if policy.is_empty:
                s = reader.get_stats()
                return {
                    "schema": "wechat.core.v1",
                    "chats": s["chats"],
                    "messages": s["messages"],
                    "contacts": s["contacts"],
                    "from": s["from"],
                    "to": s["to"],
                    "shard_count": s.get("shard_count", 0),
                    "freshness": int(time.time()),
                }

            meta_index = _build_session_meta_index(policy)

            def _count_visible_contacts() -> int:
                if isinstance(reader, HistoryReader) and reader.contact_db.exists():
                    try:
                        with contextlib.closing(
                            sqlite3.connect(
                                f"{reader.contact_db.resolve().as_uri()}?mode=ro",
                                uri=True,
                            )
                        ) as db:
                            db.row_factory = sqlite3.Row
                            vis = 0
                            for r in db.execute(
                                "SELECT username, nick_name, remark, alias FROM contact;"
                            ):
                                uname = str(r["username"] or "")
                                if not is_session_excluded(
                                    policy,
                                    uname,
                                    meta_index,
                                    extra_remark=str(r["remark"] or ""),
                                    extra_nick=str(r["nick_name"] or ""),
                                    extra_alias=str(r["alias"] or ""),
                                ):
                                    vis += 1
                            return vis
                    except Exception as exc:
                        logger.debug("Scoped contact count fallback: %s", exc)
                if hasattr(reader, "list_contacts"):
                    paged_c = filter_paged_items(
                        lambda lim, off: reader.list_contacts(limit=lim, offset=off),
                        lambda c: not is_session_excluded(
                            policy,
                            str(c.get("username") or ""),
                            meta_index,
                            extra_remark=str(c.get("remark") or ""),
                            extra_nick=str(c.get("nick_name") or ""),
                            extra_alias=str(c.get("alias") or ""),
                            extra_tags=c.get("tags"),
                        ),
                        limit=1,
                        offset=0,
                        count_total=True,
                    )
                    return paged_c.total
                return 0

            def _count_visible_sessions() -> int:
                if isinstance(reader, HistoryReader) and reader.session_db.exists():
                    try:
                        with contextlib.closing(
                            sqlite3.connect(
                                f"{reader.session_db.resolve().as_uri()}?mode=ro",
                                uri=True,
                            )
                        ) as db:
                            vis = 0
                            for (uname_raw,) in db.execute(
                                "SELECT username FROM SessionTable;"
                            ):
                                uname = str(uname_raw or "")
                                if not is_session_excluded(policy, uname, meta_index):
                                    vis += 1
                            return vis
                    except Exception as exc:
                        logger.debug("Scoped session count fallback: %s", exc)
                vis_chats = 0
                for sess in _list_all_chats():
                    uname = str(sess.get("username") or "")
                    if not is_session_excluded(
                        policy,
                        uname,
                        meta_index,
                        extra_display=str(sess.get("display_name") or ""),
                        extra_remark=str(sess.get("remark") or ""),
                        extra_nick=str(sess.get("nick_name") or ""),
                        extra_alias=str(sess.get("alias") or ""),
                        extra_tags=sess.get("tags"),
                        is_group=sess.get("is_group")
                        if isinstance(sess.get("is_group"), bool)
                        else None,
                    ):
                        vis_chats += 1
                return vis_chats

            visible_contacts = _count_visible_contacts()
            visible_chats = _count_visible_sessions()

            if not isinstance(reader, HistoryReader):
                return {
                    "schema": "wechat.core.v1",
                    "chats": visible_chats,
                    "contacts": visible_contacts,
                    "shard_count": 0,
                    "privacy_scoped": True,
                    "messages_omitted": True,
                    "time_span_omitted": True,
                    "note": "Message count and time span omitted under active privacy policy because per-shard visibility could not be verified.",
                    "freshness": int(time.time()),
                }

            reader.sender.reload_if_changed()
            with reader.shards._lock:
                discovered_shards = reader.shards.discover_shards()
                shard_count = len(discovered_shards)
                if not discovered_shards:
                    return {
                        "schema": "wechat.core.v1",
                        "chats": visible_chats,
                        "messages": 0,
                        "contacts": visible_contacts,
                        "shard_count": 0,
                        "privacy_scoped": True,
                        "time_span_omitted": True,
                        "note": "Time span omitted because no visible messages are present.",
                        "freshness": int(time.time()),
                    }

                all_tables = reader.shards.list_all_chat_tables()
                visible_tables: List[str] = []
                for tname in all_tables:
                    tinfo = reader.resolve_table_info(tname)
                    sess_id = str(tinfo.get("session") or tname)
                    if is_session_excluded(
                        policy,
                        sess_id,
                        meta_index,
                        extra_display=str(tinfo.get("chat_name") or ""),
                        is_group=bool(tinfo.get("is_group")) if tinfo.get("session") else None,
                    ):
                        continue
                    visible_tables.append(tname)

                if visible_chats == 0:
                    visible_chats = len(visible_tables)

                needs_sender_filter = bool(policy.excluded_contacts or policy.excluded_tags)
                excluded_rids_by_label: Dict[str, List[int]] = {}
                exact_unavailable = False

                if needs_sender_filter:
                    n2i_snap = reader.sender.snapshot_name2id()
                    shard_labels = list(reader.shards.attached_labels()) + [
                        lbl for lbl, _ in reader.shards.iter_overflow_connections()
                    ]
                    for lbl in shard_labels:
                        mapping = n2i_snap.get(lbl)
                        if mapping is None:
                            exact_unavailable = True
                            break
                        excl_rids = [
                            int(rid)
                            for rid, wxid in mapping.items()
                            if wxid
                            and is_session_excluded(
                                policy, str(wxid), meta_index, is_group=False
                            )
                        ]
                        if len(excl_rids) > 500:
                            exact_unavailable = True
                            break
                        excluded_rids_by_label[lbl] = sorted(excl_rids)

                if exact_unavailable:
                    return {
                        "schema": "wechat.core.v1",
                        "chats": visible_chats,
                        "contacts": visible_contacts,
                        "shard_count": shard_count,
                        "privacy_scoped": True,
                        "messages_omitted": True,
                        "time_span_omitted": True,
                        "note": "Exact visible message count and time span omitted under active privacy policy.",
                        "freshness": int(time.time()),
                    }

                total_messages = 0
                msg_min_ts: Optional[int] = None
                msg_max_ts: Optional[int] = None
                try:
                    conn = reader.shards.get_connection()
                    overflow_tables = reader.shards.get_overflow_tables()
                    visible_set = set(visible_tables)

                    def _accumulate_table(
                        db_conn: sqlite3.Connection,
                        table_expr: str,
                        excl_rids: Sequence[int],
                    ) -> None:
                        nonlocal total_messages, msg_min_ts, msg_max_ts
                        if excl_rids:
                            ph = ", ".join("?" for _ in excl_rids)
                            sender_cond = f"(real_sender_id IS NULL OR real_sender_id NOT IN ({ph}))"
                            c_row = db_conn.execute(
                                f"SELECT COUNT(*) FROM {table_expr} WHERE {sender_cond};",
                                excl_rids,
                            ).fetchone()
                            if c_row and c_row[0]:
                                total_messages += int(c_row[0])
                                mn_row = db_conn.execute(
                                    f"SELECT MIN(create_time) FROM {table_expr} WHERE create_time > 0 AND {sender_cond};",
                                    excl_rids,
                                ).fetchone()
                                mx_row = db_conn.execute(
                                    f"SELECT MAX(create_time) FROM {table_expr} WHERE create_time > 0 AND {sender_cond};",
                                    excl_rids,
                                ).fetchone()
                                if mn_row and mn_row[0]:
                                    msg_min_ts = mn_row[0] if msg_min_ts is None else min(msg_min_ts, mn_row[0])
                                if mx_row and mx_row[0]:
                                    msg_max_ts = mx_row[0] if msg_max_ts is None else max(msg_max_ts, mx_row[0])
                        else:
                            c_row = db_conn.execute(f"SELECT COUNT(*) FROM {table_expr};").fetchone()
                            if c_row and c_row[0]:
                                total_messages += int(c_row[0])
                                mn_row = db_conn.execute(
                                    f"SELECT MIN(create_time) FROM {table_expr} WHERE create_time > 0;"
                                ).fetchone()
                                mx_row = db_conn.execute(
                                    f"SELECT MAX(create_time) FROM {table_expr} WHERE create_time > 0;"
                                ).fetchone()
                                if mn_row and mn_row[0]:
                                    msg_min_ts = mn_row[0] if msg_min_ts is None else min(msg_min_ts, mn_row[0])
                                if mx_row and mx_row[0]:
                                    msg_max_ts = mx_row[0] if msg_max_ts is None else max(msg_max_ts, mx_row[0])

                    if not needs_sender_filter:
                        attached_tables = set(reader.shards.list_chat_tables())
                        for tname in visible_tables:
                            if tname in attached_tables and reader.shards.ensure_table_view(tname):
                                _accumulate_table(conn, f'"v_{tname}"', ())
                            for _lbl, oconn in overflow_tables.get(tname, ()):
                                _accumulate_table(oconn, f'"{tname}"', ())
                    else:
                        for schema in reader.shards.attached_schemas():
                            lbl = reader.shards._shard_labels.get(schema, schema)
                            excl_rids = excluded_rids_by_label.get(lbl, ())
                            for tname, owners in reader.shards._table_shards.items():
                                if tname in visible_set and schema in owners:
                                    safe_t = tname.replace('"', '""')
                                    _accumulate_table(conn, f'{schema}."{safe_t}"', excl_rids)
                        for tname in visible_tables:
                            safe_t = tname.replace('"', '""')
                            for lbl, oconn in overflow_tables.get(tname, ()):
                                excl_rids = excluded_rids_by_label.get(lbl, ())
                                _accumulate_table(oconn, f'"{safe_t}"', excl_rids)
                except Exception as exc:
                    logger.debug("Scoped stats query failed: %s", exc)
                    return {
                        "schema": "wechat.core.v1",
                        "chats": visible_chats,
                        "contacts": visible_contacts,
                        "shard_count": shard_count,
                        "privacy_scoped": True,
                        "messages_omitted": True,
                        "time_span_omitted": True,
                        "note": "Exact visible message count and time span omitted due to shard read error.",
                        "freshness": int(time.time()),
                    }

            out_stats: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "chats": visible_chats,
                "messages": total_messages,
                "contacts": visible_contacts,
                "shard_count": shard_count,
                "privacy_scoped": True,
                "freshness": int(time.time()),
            }
            if total_messages > 0 and msg_min_ts is not None and msg_max_ts is not None:
                out_stats["from"] = msg_min_ts
                out_stats["to"] = msg_max_ts
            else:
                out_stats["time_span_omitted"] = True
                out_stats["note"] = "Time span omitted because no visible messages are present."
            return out_stats
        return safe(_impl)

    def _sync_wechat_core_sync_history() -> dict:
        def _impl() -> dict:
            check_cancelled()
            res = reader.refresh()
            check_cancelled()
            report_progress(1, total=2, message="History sync finished.")
            payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "status": "synced",
                "refresh_performed": True,
                "native_send_performed": False,
                "event_cursor_advanced": False,
                "timestamp": int(time.time()),
            }
            if isinstance(res, Mapping) and isinstance(res.get("sync_summary"), Mapping):
                payload["sync_summary"] = dict(res["sync_summary"])
            return payload
        return safe(_impl)

    sync_handlers["wechat_core_sync_history"] = _sync_wechat_core_sync_history

    @_register_tool()
    async def wechat_core_sync_history(ctx: Optional[Context] = None) -> dict:
        """Refresh all already-authorized history snapshots; no event cursor or send scope change."""
        return await run_sync_with_progress(
            ctx,
            _sync_wechat_core_sync_history,
            start_message="Starting WeChat history sync...",
            done_message="WeChat history sync complete.",
        )

    @_register_tool()
    def wechat_core_contacts(
        query: str = "", limit: int = 50, refresh: bool = False, offset: int = 0
    ) -> dict:
        """Search the existing local contact directory literally."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            if policy.is_empty:
                contacts = reader.list_contacts(query=query, limit=limit, offset=offset)
                has_more = len(contacts) == limit
            else:
                meta_index = _build_session_meta_index(policy, include_chats=False)
                paged = filter_paged_items(
                    lambda lim, off: reader.list_contacts(query=query, limit=lim, offset=off),
                    lambda c: not is_session_excluded(
                        policy,
                        str(c.get("username") or ""),
                        meta_index,
                        extra_remark=str(c.get("remark") or ""),
                        extra_nick=str(c.get("nick_name") or ""),
                        extra_alias=str(c.get("alias") or ""),
                        extra_tags=c.get("tags"),
                    ),
                    limit=limit,
                    offset=offset,
                )
                contacts, has_more = paged.items, paged.has_more
            return {
                "schema": "wechat.core.v1",
                "contacts": contacts,
                "total": len(contacts),
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, ingest_toxic_flow=False)

    @_register_tool()
    def wechat_core_group_members(
        group: str, limit: int = 100, offset: int = 0, refresh: bool = False
    ) -> dict:
        """Read exact stored group member relations, not a guaranteed live server roster."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            if policy.is_empty:
                return reader.get_group_members(group, limit=limit, offset=offset)

            meta_index = _build_session_meta_index(policy)
            eff_limit = max(1, min(int(limit), 1000))
            eff_offset = max(0, int(offset))
            if is_target_excluded(policy, group, meta_index, is_group=True):
                return {
                    "schema": "wechat.core.v1",
                    "group": group,
                    "owner": "",
                    "members": [],
                    "count": 0,
                    "total": 0,
                    "unresolved_count": 0,
                    "offset": eff_offset,
                    "limit": eff_limit,
                    "has_more": False,
                    "excluded": True,
                    "freshness": int(time.time()),
                }

            all_members: List[Dict[str, Any]] = []
            owner = ""
            schema = "wechat.core.v1"
            scan_offset = 0
            batch_size = 1000
            for batch_idx in range(20):
                try:
                    res = reader.get_group_members(group, limit=batch_size, offset=scan_offset)
                except TypeError:
                    res = reader.get_group_members(group, limit=batch_size) if batch_idx == 0 else {}
                if not isinstance(res, Mapping):
                    break
                if batch_idx == 0:
                    owner = str(res.get("owner") or "")
                    schema = str(res.get("schema") or "wechat.core.v1")
                batch = res.get("members") or []
                if not batch:
                    break
                all_members.extend(dict(m) for m in batch if isinstance(m, Mapping))
                raw_total = int(res.get("total") or len(all_members))
                scan_offset += len(batch)
                if len(batch) < batch_size or scan_offset >= raw_total or batch_idx == 0 and res.get("offset") is None:
                    break

            visible_members = [
                m
                for m in all_members
                if not is_session_excluded(
                    policy,
                    str(m.get("username") or ""),
                    meta_index,
                    extra_display=str(m.get("display_name") or ""),
                    extra_remark=str(m.get("remark") or ""),
                    extra_nick=str(m.get("nick_name") or ""),
                    extra_alias=str(m.get("alias") or ""),
                    extra_tags=m.get("tags"),
                    is_group=False,
                )
            ]
            if owner and is_session_excluded(policy, owner, meta_index, is_group=False):
                owner = ""
            page_members = visible_members[eff_offset : eff_offset + eff_limit]
            total_visible = len(visible_members)
            unresolved_visible = sum(
                1 for m in visible_members if not str(m.get("username") or "").strip()
            )
            return {
                "schema": schema,
                "group": group,
                "owner": owner,
                "members": page_members,
                "count": len(page_members),
                "total": total_visible,
                "unresolved_count": unresolved_visible,
                "offset": eff_offset,
                "limit": eff_limit,
                "has_more": (eff_offset + len(page_members)) < total_visible,
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, source_session=group, ingest_toxic_flow=False)

    @_register_tool()
    def wechat_core_resolve_session(
        query: str,
        limit: int = 10,
        refresh: bool = False,
    ) -> dict:
        """Resolve a fuzzy name, remark, alias, or wxid into ranked session candidates with ambiguity detection."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            eff_limit = max(1, min(int(limit), 100))
            needle_l = (query or "").strip().lower()
            policy = _get_privacy_policy()
            if policy.is_empty:
                res = dict(reader.resolve_session(query, limit=eff_limit))
            else:
                meta_index = _build_session_meta_index(policy)
                fetch_lim = min(100, max(eff_limit * 4, 20))
                raw_res = reader.resolve_session(query, limit=fetch_lim)
                raw_cands = list(raw_res.get("candidates") or [])
                visible_cands = [
                    dict(c)
                    for c in raw_cands
                    if isinstance(c, Mapping)
                    and not is_session_excluded(
                        policy,
                        str(c.get("username") or c.get("session") or ""),
                        meta_index,
                        extra_display=str(c.get("display_name") or ""),
                        extra_remark=str(c.get("remark") or ""),
                        extra_nick=str(c.get("nick_name") or ""),
                        extra_alias=str(c.get("alias") or ""),
                        is_group=c.get("is_group") if isinstance(c.get("is_group"), bool) else None,
                    )
                ]
                if not visible_cands:
                    res = {
                        "query": query,
                        "found": False,
                        "ambiguous": False,
                        "session": None,
                        "display_name": None,
                        "is_group": False,
                        "candidates": [],
                    }
                else:
                    first = visible_cands[0]
                    first_uname = str(first.get("username") or "").lower()
                    if len(visible_cands) == 1 or first_uname == needle_l:
                        ambiguous = False
                    else:
                        ambiguous = first.get("match_type") == visible_cands[1].get("match_type")
                    winner = None if ambiguous else first
                    res = {
                        "query": query,
                        "found": True,
                        "ambiguous": ambiguous,
                        "session": winner.get("username") if winner else None,
                        "display_name": winner.get("display_name") if winner else None,
                        "is_group": bool(winner.get("is_group")) if winner else False,
                        "candidates": visible_cands[:eff_limit],
                    }
            return {
                "schema": "wechat.core.v1",
                **res,
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, ingest_toxic_flow=False)

    @_register_tool()
    def wechat_core_messages(
        session: str,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
        cursor: Optional[str] = None,
        refresh: bool = False,
        offset: int = 0,
        order: str = "asc",
        latest: bool = False,
        compact: bool = False,
        sender: Optional[str] = None,
        max_chars: Optional[int] = None,
        type_: Optional[int] = None,
        include_recalls: bool = True,
        enrich_media: EnrichMediaMode = "none",
        max_enrich: int = DEFAULT_MAX_ENRICH,
        exclude_noise: bool = False,
    ) -> dict:
        """Read one session. Use latest=True to start from the newest messages, and pass next_cursor to continue. compact=True and exclude_noise=True reduce output. Read-only mode uses cached OCR/STT even for enrich_media='auto'."""
        def _impl() -> dict:
            if order not in ("asc", "desc"):
                raise ValueError(f"Invalid order: {order!r}; expected 'asc' or 'desc'")
            norm_enrich = _media_mode(enrich_media)
            eff_max_enrich = clamp_max_enrich(max_enrich)
            eff_limit = max(1, min(int(limit), 1000))
            scan_desc = bool(latest or order == "desc")
            expected_dir = "desc" if scan_desc else "asc"
            parsed_cur = decode_message_cursor(cursor, offset, expected_direction=expected_dir)

            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            meta_index = SessionMetaIndex.empty()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if is_session_excluded(policy, session, meta_index) or (
                    sender
                    and is_target_excluded(
                        policy, sender, meta_index, is_group=False
                    )
                ):
                    excl_out: Dict[str, Any] = {
                        "schema": "wechat.core.v1",
                        "session": session,
                        **unavailable_session,
                        "messages": [],
                        "total": 0,
                        "count": 0,
                        "offset": parsed_cur.display_offset,
                        "limit": eff_limit,
                        "has_more": False,
                        "next_cursor": None,
                        "excluded": True,
                        "meta": {"excluded": True},
                        "freshness": int(time.time()),
                    }
                    if exclude_noise:
                        excl_out["exclude_noise"] = True
                        excl_out["filtered_count"] = 0
                        excl_out["filtered_noise_count"] = 0
                    return excl_out

            since_val = since or None
            recalls: List[RecalledRecord] = []
            db_recall_rows: Dict[int, List[Dict[str, Any]]] = {}
            if include_recalls:
                arch_path = _get_recall_archive_path()
                if arch_path is not None:
                    # Load all recalls for this session (not pre-clipped by page) so ownership &
                    # revoke-tip suppression are 100% invariant across all page boundaries.
                    recalls = load_recalls_readonly(arch_path, session=session)
                    if recalls:
                        recall_sids = [r.server_id for r in recalls if r.server_id > 0]
                        if hasattr(reader, "find_recall_db_rows"):
                            db_recall_rows = reader.find_recall_db_rows(session, recall_sids)
                        else:
                            # Fallback for lightweight mock readers in tests
                            try:
                                probe_res = reader.get_messages(session, limit=1000)
                            except TypeError:
                                probe_res = reader.get_messages(session)
                            for pm in (probe_res.get("messages") or []) if isinstance(probe_res, Mapping) else ():
                                psid = _safe_int(pm.get("server_id"), 0)
                                if psid > 0 and psid in recall_sids:
                                    db_recall_rows.setdefault(psid, []).append(dict(pm))

            # When recalls exist and compact=True, fetch raw DB content so <newmsgid> XML stays intact
            # for exact revoke-tip suppression, then compact emitted DB rows inside the unified stream.
            has_recalls = bool(recalls)
            fetch_compact = bool(compact and not has_recalls)
            compact_after_merge = bool(compact and has_recalls)

            if hasattr(reader, "fetch_message_keyset_batch"):
                def _fetch_db_batch(
                    after_key: Optional[StreamKey],
                    batch_limit: int,
                    init_off: int,
                ) -> Tuple[List[Tuple[StreamKey, Dict[str, Any]]], bool]:
                    return reader.fetch_message_keyset_batch(
                        session,
                        limit=batch_limit,
                        since_time=since_val,
                        until_time=until,
                        type_=type_,
                        sender=sender,
                        desc=scan_desc,
                        after_key=after_key,
                        initial_offset=init_off,
                        compact=fetch_compact,
                    )

                def _count_unfiltered() -> int:
                    if hasattr(reader, "count_messages"):
                        try:
                            return int(
                                reader.count_messages(
                                    session,
                                    since_time=since_val,
                                    until_time=until,
                                    type_=type_,
                                    sender=sender,
                                )
                            )
                        except Exception:
                            pass
                    probe = reader.get_messages(
                        session,
                        limit=1,
                        offset=0,
                        since_time=since_val,
                        until_time=until,
                        type_=type_,
                        sender=sender,
                    )
                    return int(probe.get("total", 0))
            else:
                # Fallback adapter for mock/stub readers without fetch_message_keyset_batch
                mock_state = {"offset": 0, "started": False, "last_total": None}
                try:
                    gm_params = inspect.signature(reader.get_messages).parameters
                    gm_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in gm_params.values())
                except (TypeError, ValueError):
                    gm_params = {}
                    gm_var_kw = True

                def _mock_call_kw(lim: int, off: int) -> Dict[str, Any]:
                    full: Dict[str, Any] = {
                        "limit": lim,
                        "offset": off,
                        "since_time": since_val,
                        "until_time": until,
                        "type_": type_,
                        "sender": sender,
                        "order": "desc" if scan_desc else "asc",
                        "compact": fetch_compact,
                    }
                    if not gm_var_kw:
                        full = {k: v for k, v in full.items() if k in gm_params}
                    return {k: v for k, v in full.items() if v is not None or k in ("limit", "offset")}

                def _fetch_db_batch(
                    after_key: Optional[StreamKey],
                    batch_limit: int,
                    init_off: int,
                ) -> Tuple[List[Tuple[StreamKey, Dict[str, Any]]], bool]:
                    if not mock_state["started"]:
                        mock_state["started"] = True
                        mock_state["offset"] = init_off if after_key is None else 0
                    out_pairs: List[Tuple[StreamKey, Dict[str, Any]]] = []
                    more_db = False
                    while len(out_pairs) < batch_limit:
                        off = mock_state["offset"]
                        res_b = reader.get_messages(session, **_mock_call_kw(batch_limit, off))
                        raw_b = list(res_b.get("messages") or []) if isinstance(res_b, Mapping) else []
                        if isinstance(res_b, Mapping) and res_b.get("total") is not None:
                            mock_state["last_total"] = int(res_b["total"])
                        if not raw_b:
                            more_db = False
                            break
                        mock_state["offset"] += len(raw_b)
                        for idx_r, m in enumerate(raw_b):
                            m_dict = dict(m)
                            ct = _safe_int(m_dict.get("create_time") or m_dict.get("ts"), 0)
                            ss = _safe_int(m_dict.get("sort_seq"), 0)
                            sh = str(m_dict.get("shard") or "main")
                            lid = _safe_int(m_dict.get("local_id"), off + idx_r + 1)
                            k: StreamKey = (ct, ss, 0, sh, lid)
                            if after_key is not None:
                                if scan_desc and not (k < after_key):
                                    continue
                                if not scan_desc and not (k > after_key):
                                    continue
                            out_pairs.append((k, m_dict))
                        if len(raw_b) < batch_limit or "offset" not in gm_params and not gm_var_kw:
                            more_db = False
                            break
                        more_db = True
                    return out_pairs, more_db

                def _count_unfiltered() -> int:
                    if mock_state["last_total"] is not None:
                        return int(mock_state["last_total"])
                    return 0

            filter_msg_fn: Optional[Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]] = None
            if not policy.is_empty:
                def _filter_msg_privacy(m: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                    return policy.filter_message(
                        m,
                        session_meta_map=meta_index.meta_map,
                        _name_index=meta_index.name_index,
                    )
                filter_msg_fn = _filter_msg_privacy

            enrich_fn: Optional[Callable[[List[Dict[str, Any]]], Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]]] = None
            if norm_enrich != "none":
                model_p, cmd_str = _resolve_stt_config()

                def _run_enrich(msgs: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
                    return enrich_messages(
                        msgs,
                        multimodal_index=multimodal_index,
                        media_manager=active_media,
                        mode=norm_enrich,
                        max_enrich=eff_max_enrich,
                        default_session=session,
                        prefer_newest=(latest and order == "asc"),
                        whisper_model_path=model_p,
                        transcribe_cmd=cmd_str,
                    )
                enrich_fn = _run_enrich

            page = paginate_unified_messages(
                session=session,
                fetch_db_batch=_fetch_db_batch,
                recalls=recalls,
                db_recall_rows=db_recall_rows,
                order=order,
                latest=latest,
                limit=eff_limit,
                compact=compact,
                since_time=since_val,
                until_time=until,
                sender=sender,
                type_=type_,
                parsed_cursor=parsed_cur,
                filter_message_fn=filter_msg_fn,
                exclude_noise=exclude_noise,
                max_chars=max_chars,
                apply_budget_fn=lambda msgs, mc, keep_tail: _apply_max_chars_budget(
                    msgs, mc, keep_tail=keep_tail
                ),
                enrich_fn=enrich_fn,
                scan_cap=DEFAULT_MESSAGE_SCAN_CAP,
                count_unfiltered_fn=_count_unfiltered,
                compact_after_merge=compact_after_merge,
            )

            payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "session": session,
                **_session_status(session, page.messages),
                "messages": page.messages,
                "total": page.total,
                "count": len(page.messages),
                "offset": parsed_cur.display_offset,
                "limit": eff_limit,
                "has_more": page.has_more,
                "next_cursor": page.next_cursor,
                "freshness": int(time.time()),
            }
            if norm_enrich != "none":
                payload["media_enrichment"] = (
                    summarize_enrichment(
                        norm_enrich,
                        page.messages,
                        max_enrich=(eff_max_enrich if norm_enrich == "auto" else None),
                    )
                    if page.truncated
                    else page.enrichment_summary
                )
            if exclude_noise:
                payload["exclude_noise"] = True
                payload["filtered_count"] = page.filtered_noise_count
                payload["filtered_noise_count"] = page.filtered_noise_count
            if not page.total_is_exact:
                payload["total_is_exact"] = False
            if page.scan_limit_reached:
                payload["scan_limit_reached"] = True
                payload["scan_limit_note"] = (
                    "Scan limit reached before filling page; pass next_cursor to continue scanning."
                )
            if page.truncated:
                payload["truncated"] = True
                payload["omitted_count"] = page.omitted_count
            return payload
        return safe_untrusted(_impl, source_session=session, ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_threads(
        session: str,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 20,
        max_messages: int = 500,
        time_gap_seconds: int = 300,
        exclude_noise: bool = False,
        include_acks: bool = True,
        max_messages_per_thread: int = 20,
        max_snippet_chars: int = 240,
        min_messages: int = 1,
        sort_by: str = "recency",
        refresh: bool = False,
        include_recalls: bool = True,
    ) -> dict:
        """Reconstruct deterministic group reply threads (<refermsg> union-find + optional time-gap) with privacy filtering."""
        def _impl() -> dict:
            if sort_by not in ("recency", "activity"):
                raise ValueError(f"Invalid sort_by: {sort_by!r}; expected 'recency' or 'activity'")
            eff_limit = max(1, min(int(limit), 200))
            eff_max_msgs = max(1, min(int(max_messages), 5000))
            eff_time_gap = max(0, int(time_gap_seconds))
            eff_per_thread = max(1, min(int(max_messages_per_thread), 200))
            eff_snippet = max(40, min(int(max_snippet_chars), 2000))
            eff_min_messages = max(1, int(min_messages))

            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            meta_index = SessionMetaIndex.empty()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if is_session_excluded(policy, session, meta_index):
                    return {
                        "schema": "wechat.core.v1",
                        "session": session,
                        **unavailable_session,
                        "threads": [],
                        "thread_count": 0,
                        "total_threads": 0,
                        "has_more": False,
                        "scanned_messages": 0,
                        "kept_messages": 0,
                        "filtered_noise_count": 0,
                        "filtered_count": 0,
                        "exclude_noise": bool(exclude_noise),
                        "time_gap_seconds": eff_time_gap,
                        "sort_by": sort_by,
                        "window_truncated": False,
                        "excluded": True,
                        "freshness": int(time.time()),
                    }

            fetch_kwargs: Dict[str, Any] = {
                "since_time": since or None,
                "order": "desc",
                "compact": True,
            }
            if until is not None:
                fetch_kwargs["until_time"] = until

            visible_messages: List[Dict[str, Any]] = []
            window_truncated = False
            scan_offset = 0
            batch_size = min(1000, max(eff_max_msgs, 200))

            for _ in range(25):
                page_res = reader.get_messages(
                    session, limit=batch_size, offset=scan_offset, **fetch_kwargs
                )
                raw_batch = list(page_res.get("messages") or [])
                if not raw_batch:
                    break
                for m in raw_batch:
                    if not policy.is_empty:
                        fm = policy.filter_message(
                            m,
                            session_meta_map=meta_index.meta_map,
                            _name_index=meta_index.name_index,
                        )
                        if fm is None:
                            continue
                    else:
                        fm = dict(m)
                    visible_messages.append(fm)
                    if len(visible_messages) > eff_max_msgs:
                        window_truncated = True
                        break
                if window_truncated:
                    visible_messages = visible_messages[:eff_max_msgs]
                    break
                if len(raw_batch) < batch_size:
                    break
                scan_offset += len(raw_batch)

            visible_messages.reverse()

            if include_recalls:
                arch_path = _get_recall_archive_path()
                if arch_path is not None:
                    recalls = load_recalls_readonly(
                        arch_path,
                        session=session,
                        since_time=since or None,
                        until_time=until,
                    )
                    if recalls:
                        window_bounds = compute_page_window_bounds(
                            visible_messages,
                            order="asc",
                            offset=0,
                            has_more=window_truncated,
                            latest=True,
                        )
                        visible_messages = merge_recalls_inline(
                            visible_messages,
                            recalls,
                            session=session,
                            order="asc",
                            compact=True,
                            since_time=since or None,
                            until_time=until,
                            window_bounds=window_bounds,
                        )
                        if not policy.is_empty:
                            visible_messages = [
                                fm
                                for fm in (
                                    policy.filter_message(
                                        m,
                                        session_meta_map=meta_index.meta_map,
                                        _name_index=meta_index.name_index,
                                    )
                                    for m in visible_messages
                                )
                                if fm is not None
                            ]

            reconstructed = reconstruct_threads(
                visible_messages,
                session=session,
                exclude_noise=exclude_noise,
                include_acks=include_acks,
                time_gap_seconds=eff_time_gap,
                limit=eff_limit,
                max_messages_per_thread=eff_per_thread,
                max_snippet_chars=eff_snippet,
                min_messages=eff_min_messages,
                sort_by=sort_by,
            )
            reconstructed["window_truncated"] = window_truncated
            return {
                "schema": "wechat.core.v1",
                **reconstructed,
                **_session_status(session, visible_messages),
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, source_session=session, ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_context(
        session: str,
        server_id: Optional[int] = None,
        around_time: Optional[int] = None,
        before: int = 10,
        after: int = 10,
        compact: bool = True,
        refresh: bool = False,
        include_recalls: bool = True,
        enrich_media: EnrichMediaMode = "none",
        max_enrich: int = DEFAULT_MAX_ENRICH,
    ) -> dict:
        """Fetch chronological messages immediately before and after a server_id or timestamp anchor."""
        def _impl() -> dict:
            if server_id is None and around_time is None:
                raise ValueError("Provide either server_id or around_time")
            norm_enrich = _media_mode(enrich_media)
            eff_max_enrich = clamp_max_enrich(max_enrich)
            eff_before = max(0, min(int(before), 100))
            eff_after = max(0, min(int(after), 100))
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            meta_index = SessionMetaIndex.empty()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if is_session_excluded(policy, session, meta_index):
                    return {
                        "schema": "wechat.core.v1",
                        "session": session,
                        **unavailable_session,
                        "found": False,
                        "messages": [],
                        "count": 0,
                        "before_count": 0,
                        "after_count": 0,
                        "anchor_index": None,
                        "excluded": True,
                        "freshness": int(time.time()),
                    }
            res = dict(
                reader.get_context(
                    session,
                    server_id=server_id,
                    around_time=around_time,
                    before=eff_before,
                    after=eff_after,
                    compact=compact,
                )
            )
            messages = list(res.get("messages") or [])
            if include_recalls:
                arch_path = _get_recall_archive_path()
                if arch_path is not None:
                    ts_vals = [
                        _safe_int(m.get("create_time") or m.get("ts"), 0)
                        for m in messages
                        if _safe_int(m.get("create_time") or m.get("ts"), 0) > 0
                    ]
                    ctx_bounds: Optional[Tuple[Optional[int], Optional[int]]] = None
                    if ts_vals:
                        ctx_bounds = (min(ts_vals), max(ts_vals))
                    elif around_time is not None:
                        ctx_bounds = (int(around_time), int(around_time))
                    if ctx_bounds is not None:
                        recalls = load_recalls_readonly(
                            arch_path,
                            session=session,
                            since_time=ctx_bounds[0],
                            until_time=ctx_bounds[1],
                        )
                        if recalls:
                            messages = merge_recalls_inline(
                                messages,
                                recalls,
                                session=session,
                                order="asc",
                                compact=compact,
                                window_bounds=ctx_bounds,
                            )
                            if messages and not res.get("found") and around_time is not None:
                                res["found"] = True
            if not policy.is_empty and messages:
                messages = policy.filter_messages(messages, session_meta_map=meta_index.meta_map)
            if norm_enrich != "none":
                model_p, cmd_str = _resolve_stt_config()
                messages, enrichment_summary = enrich_messages(
                    messages,
                    multimodal_index=multimodal_index,
                    media_manager=active_media,
                    mode=norm_enrich,
                    max_enrich=eff_max_enrich,
                    default_session=session,
                    whisper_model_path=model_p,
                    transcribe_cmd=cmd_str,
                )
                res["media_enrichment"] = enrichment_summary
            anchor_index: Optional[int] = None
            for idx, msg in enumerate(messages):
                if isinstance(msg, Mapping) and msg.get("is_anchor") is True:
                    anchor_index = idx
                    break
            if anchor_index is None:
                anchor_sid = res.get("anchor_server_id")
                if isinstance(anchor_sid, int) and not isinstance(anchor_sid, bool) and anchor_sid > 0:
                    for idx, msg in enumerate(messages):
                        if isinstance(msg, Mapping) and msg.get("server_id") == anchor_sid:
                            anchor_index = idx
                            break
            res["messages"] = messages
            res["count"] = len(messages)
            res["anchor_index"] = anchor_index
            if anchor_index is not None:
                res["before_count"] = anchor_index
                res["after_count"] = len(messages) - anchor_index - 1
            elif not policy.is_empty:
                res["before_count"] = 0
                res["after_count"] = 0
                if server_id is not None:
                    res["found"] = False
            return {
                "schema": "wechat.core.v1",
                **res,
                **_session_status(session, messages),
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, source_session=session, ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_unread(
        limit: int = 20,
        preview_messages: int = 3,
        compact: bool = True,
        include_groups: bool = True,
        refresh: bool = False,
        enrich_media: EnrichMediaMode = "none",
        max_enrich: int = DEFAULT_MAX_ENRICH,
    ) -> dict:
        """Summarize unread sessions with optional compact previews of the latest messages in one call."""
        def _impl() -> dict:
            norm_enrich = _media_mode(enrich_media)
            eff_max_enrich = clamp_max_enrich(max_enrich)
            _ensure_fresh(refresh)
            eff_limit = max(1, min(int(limit), 100))
            eff_preview = max(0, min(int(preview_messages), 10))
            group_filter = None if include_groups else False
            policy = _get_privacy_policy()
            meta_index = SessionMetaIndex.empty()

            if policy.is_empty:
                raw_chats = reader.list_chats(
                    limit=eff_limit + 1,
                    offset=0,
                    unread_only=True,
                    is_group=group_filter,
                )
                has_more = len(raw_chats) > eff_limit
                chats = raw_chats[:eff_limit]
            else:
                meta_index = _build_session_meta_index(policy)
                paged = filter_transform_paged_items(
                    lambda lim, off: reader.list_chats(
                        limit=lim,
                        offset=off,
                        unread_only=True,
                        is_group=group_filter,
                    ),
                    lambda sess: (
                        policy.sanitize_session(
                            sess,
                            session_meta_map=meta_index.meta_map,
                            _name_index=meta_index.name_index,
                        )
                        if not is_session_excluded(
                            policy,
                            str(sess.get("username") or ""),
                            meta_index,
                            extra_display=str(sess.get("display_name") or ""),
                            extra_remark=str(sess.get("remark") or ""),
                            extra_nick=str(sess.get("nick_name") or ""),
                            extra_alias=str(sess.get("alias") or ""),
                            extra_tags=sess.get("tags"),
                            is_group=sess.get("is_group")
                            if isinstance(sess.get("is_group"), bool)
                            else None,
                        )
                        else None
                    ),
                    limit=eff_limit,
                    offset=0,
                )
                chats, has_more = paged.items, paged.has_more

            enriched: List[Dict[str, Any]] = []
            any_preview_capped = False
            unread_preview_scan_cap = 1000
            for sess in chats:
                item = dict(sess)
                uname = str(item.get("username") or "")
                if eff_preview > 0 and uname:
                    if policy.is_empty:
                        try:
                            mres = reader.get_messages(
                                uname, limit=eff_preview, latest=True, compact=compact
                            )
                        except TypeError:
                            mres = reader.get_messages(uname, limit=eff_preview)
                        recent = list(mres.get("messages") or []) if isinstance(mres, Mapping) else []
                        item["recent_messages"] = recent
                    else:
                        visible_desc: List[Dict[str, Any]] = []
                        scanned_preview = 0
                        preview_capped = False
                        if hasattr(reader, "fetch_message_keyset_batch"):
                            p_seek: Optional[StreamKey] = None
                            p_batch_sz = min(200, max(eff_preview * 4, 20))
                            while len(visible_desc) < eff_preview and scanned_preview < unread_preview_scan_cap:
                                take_n = min(p_batch_sz, unread_preview_scan_cap - scanned_preview)
                                pairs, more_rows = reader.fetch_message_keyset_batch(
                                    uname,
                                    limit=take_n,
                                    desc=True,
                                    after_key=p_seek,
                                    compact=compact,
                                )
                                if not pairs:
                                    break
                                scanned_preview += len(pairs)
                                p_seek = pairs[-1][0]
                                for _, raw_m in pairs:
                                    fm = policy.filter_message(
                                        raw_m,
                                        session_meta_map=meta_index.meta_map,
                                        _name_index=meta_index.name_index,
                                    )
                                    if fm is not None:
                                        visible_desc.append(fm)
                                        if len(visible_desc) >= eff_preview:
                                            break
                                if not more_rows:
                                    break
                                if len(visible_desc) < eff_preview and scanned_preview >= unread_preview_scan_cap:
                                    preview_capped = True
                                    break
                                p_batch_sz = min(200, p_batch_sz * 2)
                            recent = list(reversed(visible_desc))
                        else:
                            p_off = 0
                            p_batch_sz = min(200, max(eff_preview * 4, 20))
                            while len(visible_desc) < eff_preview and scanned_preview < unread_preview_scan_cap:
                                take_n = min(p_batch_sz, unread_preview_scan_cap - scanned_preview)
                                try:
                                    mres = reader.get_messages(
                                        uname,
                                        limit=take_n,
                                        offset=p_off,
                                        order="desc",
                                        compact=compact,
                                    )
                                    raw_batch = list(mres.get("messages") or []) if isinstance(mres, Mapping) else []
                                except TypeError:
                                    if p_off > 0:
                                        break
                                    mres = reader.get_messages(uname, limit=take_n)
                                    raw_batch = list(reversed(list(mres.get("messages") or []))) if isinstance(mres, Mapping) else []
                                if not raw_batch:
                                    break
                                scanned_preview += len(raw_batch)
                                p_off += len(raw_batch)
                                for raw_m in raw_batch:
                                    fm = policy.filter_message(
                                        raw_m,
                                        session_meta_map=meta_index.meta_map,
                                        _name_index=meta_index.name_index,
                                    )
                                    if fm is not None:
                                        visible_desc.append(fm)
                                        if len(visible_desc) >= eff_preview:
                                            break
                                if len(raw_batch) < take_n:
                                    break
                                if len(visible_desc) < eff_preview and scanned_preview >= unread_preview_scan_cap:
                                    preview_capped = True
                                    break
                                p_batch_sz = min(200, p_batch_sz * 2)
                            recent = list(reversed(visible_desc))
                        item["recent_messages"] = recent
                        if preview_capped:
                            any_preview_capped = True
                            item["preview_truncated"] = True
                            item["preview_scan_limit_reached"] = True
                enriched.append(item)

            enrichment_summary: Optional[Dict[str, Any]] = None
            if norm_enrich != "none":
                model_p, cmd_str = _resolve_stt_config()
                groups = [
                    (
                        str(item.get("username") or ""),
                        list(item.get("recent_messages") or []),
                    )
                    for item in enriched
                ]
                grouped_enriched, enrichment_summary = enrich_session_message_groups(
                    groups,
                    multimodal_index=multimodal_index,
                    media_manager=active_media,
                    mode=norm_enrich,
                    max_enrich=eff_max_enrich,
                    prefer_newest_within_group=True,
                    whisper_model_path=model_p,
                    transcribe_cmd=cmd_str,
                )
                for item, grp_msgs in zip(enriched, grouped_enriched):
                    if "recent_messages" in item:
                        item["recent_messages"] = grp_msgs

            payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "unread_sessions": enriched,
                "total_unread_sessions": len(enriched),
                "total_unread_messages": sum(int(s.get("unread_count") or 0) for s in enriched),
                "has_more": has_more,
                "freshness": int(time.time()),
            }
            if any_preview_capped:
                payload["preview_scan_limit_reached"] = True
            if norm_enrich != "none":
                payload["media_enrichment"] = enrichment_summary
            return payload
        return safe_untrusted(_impl, ingest_toxic_flow=True)

    def _sync_wechat_core_dossier(
        contact: str,
        days: int = 90,
        max_messages: int = 100,
        format: str = "markdown",
        refresh: bool = False,
    ) -> dict:
        def _impl() -> dict:
            check_cancelled()
            if format not in ("markdown", "json"):
                raise ValueError(f"Invalid format: {format!r}; expected 'markdown' or 'json'")
            eff_days = max(0, min(int(days), 3650))
            eff_max = max(1, min(int(max_messages), 500))
            _ensure_fresh(refresh)
            check_cancelled()
            policy = _get_privacy_policy()
            meta_index = SessionMetaIndex.empty()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if is_target_excluded(policy, contact, meta_index, is_group=False):
                    return {
                        "schema": "wechat.core.v1",
                        "found": False,
                        "excluded": True,
                        "format": format,
                        "freshness": int(time.time()),
                    }
            report_progress(1, total=3, message="Gathering messages, groups, Moments, and Favorites...")
            builder = _new_dossier_builder(policy)
            built = builder.build(contact, days=eff_days, max_messages=eff_max)
            check_cancelled()
            report_progress(2, total=3, message="Formatting contact dossier...")
            if not policy.is_empty and isinstance(built, dict):
                built = filter_dossier_payload(policy, built, meta_index)
                if built.get("excluded"):
                    return {
                        "schema": "wechat.core.v1",
                        "found": False,
                        "excluded": True,
                        "format": format,
                        "freshness": int(time.time()),
                    }
            if format == "markdown":
                return {
                    "schema": "wechat.core.v1",
                    "found": bool(built.get("found")),
                    "contact": built.get("contact"),
                    "candidates": built.get("candidates", []),
                    "format": "markdown",
                    "markdown": format_dossier_markdown(built),
                    "freshness": int(time.time()),
                }
            return {
                "schema": "wechat.core.v1",
                "format": "json",
                **built,
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, source_session=contact, ingest_toxic_flow=True)

    sync_handlers["wechat_core_dossier"] = _sync_wechat_core_dossier

    @_register_tool()
    async def wechat_core_dossier(
        contact: str,
        days: int = 90,
        max_messages: int = 100,
        format: str = "markdown",
        refresh: bool = False,
        ctx: Optional[Context] = None,
    ) -> dict:
        """Build an offline pre-meeting contact dossier across DMs, shared groups, Moments, recalls, and Favorites."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_dossier(
                contact=contact,
                days=days,
                max_messages=max_messages,
                format=format,
                refresh=refresh,
            ),
            start_message="Building contact dossier...",
            done_message="Contact dossier complete.",
        )

    @_register_tool()
    def wechat_core_relationships(
        tag: Optional[str] = None,
        dormant_days: Optional[int] = None,
        min_messages: int = 0,
        sort_by: str = "recency",
        limit: int = 50,
        between: Optional[List[str]] = None,
        redact: bool = False,
        refresh: bool = False,
    ) -> dict:
        """Analyze local contact relationship signals (cadence, dormancy, reciprocity, shared groups, and artifact rollups)."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            analyzer = RelationshipAnalyzer(
                reader,
                self_wxid=config.wxid if config else None,
                privacy_policy=policy,
            )
            return analyzer.analyze(
                tag=tag,
                dormant_days=dormant_days,
                min_messages=min_messages,
                sort_by=sort_by,
                limit=limit,
                between=between,
                redact=redact,
            )
        return safe_untrusted(_impl, ingest_toxic_flow=False)

    @_register_tool()
    def wechat_core_favorites(
        query: Optional[str] = None,
        fav_type: Optional[str] = None,
        tag: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
        refresh: bool = False,
    ) -> dict:
        """List or search parsed WeChat Favorites (links, files, notes, images, locations) with privacy filtering."""
        def _impl() -> dict:
            if refresh:
                _refresh_reader()
            eff_limit = max(1, min(int(limit), 200))
            eff_offset = max(0, int(offset))
            if not favorites_reader.available():
                return {
                    "schema": "wechat.core.v1",
                    "available": False,
                    "query": query,
                    "favorites": [],
                    "total": 0,
                    "limit": eff_limit,
                    "offset": eff_offset,
                    "has_more": False,
                    "freshness": int(time.time()),
                }

            raw_total_box: Dict[str, Optional[int]] = {"total": None}

            def _fetch(lim: int, off: int) -> List[Dict[str, Any]]:
                if query and query.strip():
                    raw = favorites_reader.search_favorites(
                        query, limit=lim, offset=off, type_filter=fav_type, tag=tag
                    )
                else:
                    raw = favorites_reader.list_favorites(
                        limit=lim, offset=off, type_filter=fav_type, tag=tag
                    )
                if isinstance(raw, Mapping):
                    if raw.get("total") is not None and raw_total_box["total"] is None:
                        raw_total_box["total"] = int(raw["total"])
                    return list(raw.get("favorites") or [])
                return []

            policy = _get_privacy_policy()
            if policy.is_empty:
                fetched = _fetch(eff_limit + 1, eff_offset)
                has_more = len(fetched) > eff_limit
                favs = [
                    strip_internal_favorite_fields(dict(item))
                    if isinstance(item, Mapping)
                    else item
                    for item in fetched[:eff_limit]
                ]
                total_out = (
                    raw_total_box["total"]
                    if raw_total_box["total"] is not None
                    else len(favs)
                )
            else:
                meta_index = _build_session_meta_index(policy)
                paged = filter_transform_paged_items(
                    _fetch,
                    lambda item: filter_favorite(policy, item, meta_index, query=query),
                    limit=eff_limit,
                    offset=eff_offset,
                    max_batch=500,
                )
                favs, has_more = paged.items, paged.has_more
                total_out = len(favs)
            return {
                "schema": "wechat.core.v1",
                "available": True,
                "query": query,
                "favorites": favs,
                "count": len(favs),
                "total": total_out,
                "limit": eff_limit,
                "offset": eff_offset,
                "has_more": has_more,
                "freshness": int(time.time()),
            }
        return safe_untrusted(_impl, source_session="__favorites__", ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_timeline(
        session_type: str = "all",
        since: Optional[int] = None,
        until: Optional[int] = None,
        query: Optional[str] = None,
        limit: int = 50,
        order: str = "desc",
        cursor: Optional[str] = None,
        redact: bool = False,
        refresh: bool = False,
        include_recalls: bool = True,
        enrich_media: EnrichMediaMode = "none",
        max_enrich: int = DEFAULT_MAX_ENRICH,
        exclude_noise: bool = False,
    ) -> dict:
        """Query unified chronological messages across decrypted sessions with privacy filtering."""
        def _impl() -> dict:
            norm_enrich = _media_mode(enrich_media)
            eff_max_enrich = clamp_max_enrich(max_enrich)
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            norm_stype = (session_type or "all").strip().lower()
            raw_recalls: List[RecalledRecord] = []
            if include_recalls:
                arch_path = _get_recall_archive_path()
                if arch_path is not None:
                    loaded = load_recalls_readonly(
                        arch_path,
                        since_time=since,
                        until_time=until,
                    )
                    for rec in loaded:
                        is_grp = bool(rec.chatroom_id) or rec.session.lower().endswith(
                            ("@chatroom", "@im.chatroom")
                        )
                        if norm_stype == "dm" and is_grp:
                            continue
                        if norm_stype == "group" and not is_grp:
                            continue
                        raw_recalls.append(rec)

            defer_redact = bool(redact and raw_recalls and not query)
            tl = TimelineReader(reader, privacy_policy=policy)
            res = dict(
                tl.query_timeline(
                    since=0 if since is None else since,
                    until=until,
                    limit=limit,
                    cursor=cursor,
                    order=order,
                    session_type=session_type,
                    query=query,
                    redact=(False if defer_redact else redact),
                    include_hidden=False,
                    exclude_noise=exclude_noise,
                )
            )
            if raw_recalls:
                tl_msgs = list(res.get("messages") or [])
                effective_recalls = raw_recalls
                if redact and query and not defer_redact:
                    effective_recalls = [
                        RecalledRecord(
                            server_id=r.server_id,
                            session=r.session,
                            sender=r.sender,
                            sender_wxid=r.sender_wxid,
                            content=redact_text(r.content)[0],
                            created_at=r.created_at,
                            recalled_at=r.recalled_at,
                            source=r.source,
                            seq=r.seq,
                            media_path=r.media_path,
                            chatroom_id=r.chatroom_id,
                        )
                        for r in raw_recalls
                    ]
                prev_tl_ts: Optional[int] = None
                if cursor:
                    from chatvault_mcp.db.timeline import _decode_cursor

                    prev_tl_ts = _decode_cursor(cursor, expected_order=order)[0]
                window_bounds = compute_page_window_bounds(
                    tl_msgs,
                    order=order,
                    offset=(1 if cursor else 0),
                    has_more=bool(res.get("has_more")),
                    prev_page_tail_ts=prev_tl_ts,
                )
                merged = merge_recalls_inline(
                    tl_msgs,
                    effective_recalls,
                    order=order,
                    compact=False,
                    since_time=since,
                    until_time=until,
                    window_bounds=window_bounds,
                    query=query,
                    timeline_sort=True,
                )
                meta_index = (
                    _build_session_meta_index(policy)
                    if not policy.is_empty
                    else SessionMetaIndex.empty()
                )
                for msg in merged:
                    if not msg.get("session_display_name") and msg.get("session"):
                        msg["session_display_name"] = _resolve_recall_display_name(
                            str(msg["session"]), meta_index.meta_map
                        )
                if not policy.is_empty:
                    merged = [
                        fm
                        for fm in (
                            policy.filter_message(
                                m,
                                session_meta_map=meta_index.meta_map,
                                _name_index=meta_index.name_index,
                                query=query,
                            )
                            for m in merged
                        )
                        if fm is not None
                    ]
                if defer_redact:
                    merged = [redact_message(m)[0] for m in merged]
                    meta_out = dict(res.get("meta") or {})
                    meta_out["redacted"] = True
                    res["meta"] = meta_out
                elif redact:
                    merged = [
                        redact_message(m)[0] if m.get("restored_from_recall") else m
                        for m in merged
                    ]
                res["messages"] = merged
                res["count"] = len(merged)
            if norm_enrich != "none":
                model_p, cmd_str = _resolve_stt_config()
                tl_messages = list(res.get("messages") or [])
                enriched_tl, enrichment_summary = enrich_messages(
                    tl_messages,
                    multimodal_index=multimodal_index,
                    media_manager=active_media,
                    mode=norm_enrich,
                    max_enrich=eff_max_enrich,
                    redact=redact,
                    prefer_newest=(order == "asc"),
                    whisper_model_path=model_p,
                    transcribe_cmd=cmd_str,
                )
                res["messages"] = enriched_tl
                res["media_enrichment"] = enrichment_summary
            return {
                "schema": "wechat.core.v1",
                **res,
            }
        return safe_untrusted(_impl, ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_recalls(
        session: Optional[str] = None,
        since: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        refresh: bool = True,
        compact: bool = True,
    ) -> dict:
        """List preserved withdrawn messages. With a session, refresh=True scans for recalls except in read-only demo."""
        def _impl() -> dict:
            recalls_list: List[Dict[str, Any]] = []
            policy = _get_privacy_policy()

            def _fetch_recalls(lim: int, off: int) -> List[Dict[str, Any]]:
                if compact:
                    try:
                        return recall_archive.list_recalls(
                            limit=lim, chatroom=session, since=since, offset=off, compact=True
                        )
                    except TypeError:
                        pass
                return recall_archive.list_recalls(
                    limit=lim, chatroom=session, since=since, offset=off
                )

            if recall_archive is not None:
                meta_index = _build_session_meta_index(policy) if not policy.is_empty else SessionMetaIndex.empty()
                if session and not policy.is_empty and is_session_excluded(policy, session, meta_index):
                    return {
                        "schema": "wechat.core.v1",
                        "recalls": [],
                        "total": 0,
                        "excluded": True,
                        "freshness": {"refreshed_at": int(time.time())},
                    }
                if refresh and session and not (demo_mode and resolved_read_only):
                    try:
                        recall_archive.scan(session)
                    except Exception as e:
                        logger.debug("Recall scan error: %s", e)
                if policy.is_empty:
                    recalls_list = _fetch_recalls(limit, offset)
                else:
                    paged = filter_transform_paged_items(
                        _fetch_recalls,
                        lambda rec: filter_recall(policy, rec, meta_index),
                        limit=limit,
                        offset=offset,
                    )
                    recalls_list = paged.items
            total = len(recalls_list)
            return {
                "schema": "wechat.core.v1",
                "recalls": recalls_list,
                "total": total,
                "freshness": {"refreshed_at": int(time.time())},
            }
        return safe_untrusted(_impl, source_session=session, ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_recall_stats() -> dict:
        """Report recall archive coverage: indexed messages, recall rows and their sources."""
        def _impl() -> dict:
            if recall_archive is not None:
                policy = _get_privacy_policy()
                if not policy.is_empty:
                    return {"schema": "wechat.core.v1", **scoped_recall_stats(
                        policy, recall_archive, _build_session_meta_index(policy)
                    )}
                stats = recall_archive.get_recall_stats()
                return {
                    "schema": "wechat.core.v1",
                    "total": stats.get("total", 0),
                    "indexed_messages": stats.get("indexed_messages", 0),
                    "total_recalls": stats.get("total_recalls", stats.get("total", 0)),
                    "tip": stats.get("tip", 0),
                    "diff": stats.get("diff", 0),
                    "signals": stats.get("signals", {"tip": stats.get("tip", 0), "diff": stats.get("diff", 0)}),
                }
            return {
                "schema": "wechat.core.v1",
                "total": 0,
                "indexed_messages": 0,
                "total_recalls": 0,
                "tip": 0,
                "diff": 0,
                "signals": {"tip": 0, "diff": 0},
            }
        return safe(_impl)

    @_register_tool()
    def wechat_core_search(
        query: str,
        session: str,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 20,
        refresh: bool = False,
        cursor: Optional[str] = None,
        offset: int = 0,
        type_: Optional[int] = None,
        sender: Optional[str] = None,
        compact: bool = False,
    ) -> dict:
        """Search decoded text/app-message content in a bounded session window."""
        def _impl() -> dict:
            parsed_offset = _parse_offset_cursor(cursor, offset)
            eff_limit = max(1, min(int(limit), 1000))
            # The reader interprets a blank session as cross-chat search.
            if not session.strip() or not query.strip():
                policy = _get_privacy_policy()
                visible = bool(session.strip()) and (
                    policy.is_empty or not is_session_excluded(policy, session, _build_session_meta_index(policy))
                )
                empty_payload: Dict[str, Any] = {
                    "schema": "wechat.core.v1",
                    "session": session,
                    **(_session_status(session, []) if visible else unavailable_session),
                    "query": query,
                    "results": [],
                    "matches": 0,
                    "offset": parsed_offset,
                    "has_more": False,
                    "next_cursor": None,
                }
                if not compact:
                    empty_payload["messages"] = []
                return empty_payload
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            since_val = since or None
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if is_session_excluded(policy, session, meta_index) or (
                    sender and is_target_excluded(policy, sender, meta_index, is_group=False)
                ):
                    excl_payload: Dict[str, Any] = {
                        "schema": "wechat.core.v1",
                        "session": session,
                        **unavailable_session,
                        "query": query,
                        "results": [],
                        "matches": 0,
                        "offset": parsed_offset,
                        "has_more": False,
                        "next_cursor": None,
                        "excluded": True,
                        "freshness": int(time.time()),
                    }
                    if not compact:
                        excl_payload["messages"] = []
                    return excl_payload

                res, has_more = _run_privacy_filtered_search(
                    query,
                    eff_limit=eff_limit,
                    parsed_offset=parsed_offset,
                    policy=policy,
                    meta_map=meta_index.meta_map,
                    name_index=meta_index.name_index,
                    session=session,
                    since_time=since_val,
                    until_time=until,
                    type_=type_,
                    sender=sender,
                    compact=compact,
                )
            else:
                fetch_lim = min(1000, eff_limit + 1)
                raw, supported = _search_reader(
                    query,
                    limit=fetch_lim,
                    offset=parsed_offset,
                    session=session,
                    since_time=since_val,
                    until_time=until,
                    type_=type_,
                    sender=sender,
                    compact=compact,
                )
                if not supported and parsed_offset > 0:
                    need_lim = min(1000, parsed_offset + eff_limit + 1)
                    if need_lim > fetch_lim:
                        raw, _ = _search_reader(
                            query,
                            limit=need_lim,
                            offset=0,
                            session=session,
                            since_time=since_val,
                            until_time=until,
                            type_=type_,
                            sender=sender,
                            compact=compact,
                        )
                    res = raw[parsed_offset : parsed_offset + eff_limit]
                    has_more = len(raw) > parsed_offset + eff_limit or (
                        need_lim == 1000 and len(raw) == 1000
                    )
                else:
                    has_more = len(raw) > eff_limit or (eff_limit == 1000 and len(raw) == 1000)
                    res = raw[:eff_limit]

            out_payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "session": session,
                **_session_status(session, res),
                "query": query,
                "results": res,
                "matches": len(res),
                "offset": parsed_offset,
                "has_more": has_more,
                "next_cursor": f"cursor_{parsed_offset + len(res)}" if has_more else None,
                "freshness": int(time.time()),
            }
            if not compact:
                out_payload["messages"] = res
            return out_payload
        return safe_untrusted(_impl, source_session=session, ingest_toxic_flow=True)

    def _sync_wechat_core_search_all(
        query: str,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 20,
        cursor: Optional[str] = None,
        refresh: bool = False,
        include_index: bool = False,
        offset: int = 0,
        type_: Optional[int] = None,
        sender: Optional[str] = None,
        compact: bool = False,
        semantic: bool = False,
    ) -> dict:
        def _impl() -> dict:
            check_cancelled()
            parsed_offset = _parse_offset_cursor(cursor, offset)
            eff_limit = max(1, min(int(limit), 1000))
            if not query or not query.strip():
                return {
                    "schema": "wechat.core.v1",
                    "query": query,
                    "results": [],
                    "scanned": 0,
                    "matches": 0,
                    "offset": parsed_offset,
                    "has_more": False,
                    "next_cursor": None,
                }
            _ensure_fresh(refresh)
            check_cancelled()
            policy = _get_privacy_policy()
            since_val = since or None
            meta_index = (
                SessionMetaIndex.empty()
                if policy.is_empty
                else _build_session_meta_index(policy)
            )
            check_cancelled()

            extra_steps = 2 if (include_index or semantic) else 0
            completed_steps = 0
            total_steps = 1 + extra_steps

            if not policy.is_empty and sender and is_target_excluded(
                policy, sender, meta_index, is_group=False
            ):
                res, has_more = [], False
                scanned = 0
            elif policy.is_empty:
                fetch_lim = min(1000, eff_limit + 1)
                raw, supported = _search_reader(
                    query,
                    limit=fetch_lim,
                    offset=parsed_offset,
                    since_time=since_val,
                    until_time=until,
                    type_=type_,
                    sender=sender,
                    compact=compact,
                )
                check_cancelled()
                if not supported and parsed_offset > 0:
                    need_lim = min(1000, parsed_offset + eff_limit + 1)
                    if need_lim > fetch_lim:
                        raw, _ = _search_reader(
                            query,
                            limit=need_lim,
                            offset=0,
                            since_time=since_val,
                            until_time=until,
                            type_=type_,
                            sender=sender,
                            compact=compact,
                        )
                    res = raw[parsed_offset : parsed_offset + eff_limit]
                    has_more = len(raw) > parsed_offset + eff_limit or (
                        need_lim == 1000 and len(raw) == 1000
                    )
                else:
                    has_more = len(raw) > eff_limit or (eff_limit == 1000 and len(raw) == 1000)
                    res = raw[:eff_limit]
                scanned = len(res)
                completed_steps = 1
                if completed_steps < total_steps:
                    report_progress(completed_steps, total=total_steps, message="Chat history search finished.")
            else:
                res, has_more = _run_privacy_filtered_search(
                    query,
                    eff_limit=eff_limit,
                    parsed_offset=parsed_offset,
                    policy=policy,
                    meta_map=meta_index.meta_map,
                    name_index=meta_index.name_index,
                    session=None,
                    since_time=since_val,
                    until_time=until,
                    type_=type_,
                    sender=sender,
                    compact=compact,
                )
                check_cancelled()
                scanned = len(res)
                completed_steps = 1
                if completed_steps < total_steps:
                    report_progress(completed_steps, total=total_steps, message="Chat history search finished.")

            payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "query": query,
                "results": res,
                "scanned": scanned,
                "matches": len(res),
                "offset": parsed_offset,
                "has_more": has_more,
                "next_cursor": f"cursor_{parsed_offset + len(res)}" if has_more else None,
                "freshness": int(time.time()),
            }
            if include_index or semantic:
                check_cancelled()
                embed_client = build_embedding_client(config) if semantic else None

                def _run_idx_query(lim: int, off: int) -> Dict[str, Any]:
                    if semantic:
                        return multimodal_index.search_hybrid(
                            query,
                            client=embed_client,
                            mode="hybrid",
                            limit=lim,
                            offset=off,
                        )
                    return multimodal_index.search(query, limit=lim, offset=off)

                if policy.is_empty:
                    idx_res = _run_idx_query(eff_limit, 0)
                    idx_hits = idx_res.get("results", [])
                    completed_steps += 1
                    check_cancelled()
                    report_progress(
                        completed_steps,
                        total=total_steps,
                        message="Searching Favorites...",
                    )
                    fav_hits = [
                        strip_internal_favorite_fields(dict(f)) if isinstance(f, Mapping) else f
                        for f in (
                            favorites_reader.search_favorites(query, limit=eff_limit).get("favorites", [])
                            if favorites_reader.available()
                            else []
                        )
                    ]
                else:
                    idx_mode_seen: List[str] = []

                    def _fetch_idx_page(lim: int, off: int) -> List[Dict[str, Any]]:
                        check_cancelled()
                        try:
                            res_page = _run_idx_query(lim, off)
                        except TypeError:
                            if off > 0:
                                return []
                            res_page = _run_idx_query(lim, 0)
                        if isinstance(res_page, dict) and res_page.get("mode"):
                            idx_mode_seen.append(str(res_page["mode"]))
                        return list(res_page.get("results", []))

                    def _fetch_fav_page(lim: int, off: int) -> List[Dict[str, Any]]:
                        check_cancelled()
                        if not favorites_reader.available():
                            return []
                        try:
                            return list(
                                favorites_reader.search_favorites(query, limit=lim, offset=off).get(
                                    "favorites", []
                                )
                            )
                        except TypeError:
                            if off > 0:
                                return []
                            return list(
                                favorites_reader.search_favorites(query, limit=lim).get(
                                    "favorites", []
                                )
                            )

                    idx_hits = filter_transform_paged_items(
                        _fetch_idx_page,
                        lambda hit: filter_index_hit(
                            policy, hit, meta_index, query, favorites_reader=favorites_reader
                        ),
                        limit=eff_limit,
                        offset=0,
                        max_batch=200,
                    ).items
                    idx_res = {"mode": idx_mode_seen[0] if idx_mode_seen else ("hybrid" if semantic else "lexical")}
                    completed_steps += 1
                    check_cancelled()
                    report_progress(
                        completed_steps,
                        total=total_steps,
                        message="Searching Favorites...",
                    )
                    fav_hits = (
                        filter_transform_paged_items(
                            _fetch_fav_page,
                            lambda f: filter_favorite(policy, f, meta_index, query=query),
                            limit=eff_limit,
                            offset=0,
                            max_batch=500,
                        ).items
                        if favorites_reader.available()
                        else []
                    )
                payload["index_results"] = idx_hits
                payload["index_matches"] = len(idx_hits)
                if semantic:
                    payload["index_mode"] = idx_res.get("mode", "lexical")
                payload["favorite_results"] = fav_hits
                payload["favorite_matches"] = len(fav_hits)
            return payload
        return safe_untrusted(_impl, ingest_toxic_flow=True)

    sync_handlers["wechat_core_search_all"] = _sync_wechat_core_search_all

    @_register_tool()
    async def wechat_core_search_all(
        query: str,
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 20,
        cursor: Optional[str] = None,
        refresh: bool = False,
        include_index: bool = False,
        offset: int = 0,
        type_: Optional[int] = None,
        sender: Optional[str] = None,
        compact: bool = False,
        semantic: bool = False,
        ctx: Optional[Context] = None,
    ) -> dict:
        """Search decoded text/XML across authorized history; optionally include Favorites & lexical/hybrid index."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_search_all(
                query=query,
                since=since,
                until=until,
                limit=limit,
                cursor=cursor,
                refresh=refresh,
                include_index=include_index,
                offset=offset,
                type_=type_,
                sender=sender,
                compact=compact,
                semantic=semantic,
            ),
            start_message="Searching WeChat history...",
            done_message="Search complete.",
        )

    def _resolve_imported_paths() -> tuple[Path, Path]:
        archive_db = resolve_imported_archive_path(config, ignore_env=demo_mode)
        return archive_db, archive_db.parent / "media"

    def _imported_hit_visible(
        policy: PrivacyPolicy,
        hit: Mapping[str, Any],
        meta_index: SessionMetaIndex,
    ) -> bool:
        sess_val = str(hit.get("session") or "").strip()
        if sess_val and is_target_excluded(policy, sess_val, meta_index):
            return False
        sender_val = str(hit.get("sender") or "").strip()
        if sender_val and is_target_excluded(
            policy, sender_val, meta_index, is_group=False
        ):
            return False
        return True

    def _sanitize_imported_hit_redacted(
        hit: Mapping[str, Any],
        query_tokens: List[str],
    ) -> Optional[Dict[str, Any]]:
        clean_hit, _ = redact_message(dict(hit))
        for fld in ("sender", "source_file"):
            if isinstance(clean_hit.get(fld), str) and clean_hit[fld]:
                clean_hit[fld] = redact_sensitive(redact_text(clean_hit[fld])[0])
        raw_atts = clean_hit.get("attachments")
        if isinstance(raw_atts, list):
            safe_atts: List[Dict[str, Any]] = []
            for att in raw_atts:
                if not isinstance(att, Mapping):
                    continue
                att_copy = {k: v for k, v in att.items() if k != "extracted_path"}
                for att_fld in ("name", "zip_entry", "ref"):
                    if isinstance(att_copy.get(att_fld), str) and att_copy[att_fld]:
                        att_copy[att_fld] = redact_sensitive(redact_text(att_copy[att_fld])[0])
                safe_atts.append(att_copy)
            clean_hit["attachments"] = safe_atts

        if query_tokens:
            haystack = f"{clean_hit.get('sender') or ''}\n{clean_hit.get('body') or ''}".casefold()
            if not all(tok in haystack for tok in query_tokens):
                return None
        return clean_hit

    def _sync_wechat_core_import_zip(
        zip_path: str,
        session_name: Optional[str] = None,
    ) -> dict:
        def _impl() -> dict:
            check_cancelled()
            if not isinstance(zip_path, str) or not zip_path.strip() or "\x00" in zip_path:
                raise ValueError("zip_path must be a non-empty file path")
            zp = Path(zip_path).expanduser()
            if zp.is_symlink():
                raise PermissionError("Refusing symlink ZIP path")
            if not zp.is_file():
                raise FileNotFoundError("ZIP archive file not found")
            archive_db, media_dir = _resolve_imported_paths()
            check_cancelled()
            report_progress(1, total=3, message="Validating and importing ZIP archive...")
            res = import_forward_zip(
                zp,
                archive_db,
                media_dir=media_dir,
                session_label=session_name,
            )
            check_cancelled()
            report_progress(2, total=3, message="ZIP archive imported.")
            return {
                "schema": "wechat.core.v1",
                **res,
            }
        return safe(_impl)

    sync_handlers["wechat_core_import_zip"] = _sync_wechat_core_import_zip

    @_register_tool()
    async def wechat_core_import_zip(
        zip_path: str,
        session_name: Optional[str] = None,
        ctx: Optional[Context] = None,
    ) -> dict:
        """Import a WeChat 4.1.13+ merge-forward ZIP safely into the configured private SQLite archive."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_import_zip(
                zip_path=zip_path,
                session_name=session_name,
            ),
            start_message="Importing merge-forward ZIP archive...",
            done_message="ZIP import complete.",
        )

    @_register_tool()
    def wechat_core_imported_search(
        query: str,
        session: Optional[str] = None,
        limit: int = 50,
        redact: bool = False,
    ) -> dict:
        """Search imported merge-forward ZIP chat archives with PrivacyPolicy filtering and optional redaction."""
        def _impl() -> dict:
            eff_limit = max(1, min(int(limit), 500))
            archive_db, _ = _resolve_imported_paths()
            if archive_db.is_symlink():
                raise PermissionError("Refusing symlink imported archive path")
            archive_reader = ImportedArchiveReader(archive_db)
            if not archive_reader.available():
                return {
                    "schema": "wechat.core.v1",
                    "query": query,
                    "session": session,
                    "results": [],
                    "count": 0,
                    "total": 0,
                    "limit": eff_limit,
                    "archive_present": False,
                    "redacted": bool(redact),
                    "freshness": int(time.time()),
                }

            policy = _get_privacy_policy()
            meta_index = SessionMetaIndex.empty()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if session and is_target_excluded(policy, session, meta_index):
                    return {
                        "schema": "wechat.core.v1",
                        "query": query,
                        "session": session,
                        "results": [],
                        "count": 0,
                        "total": 0,
                        "limit": eff_limit,
                        "archive_present": True,
                        "excluded": True,
                        "redacted": bool(redact),
                        "freshness": int(time.time()),
                    }

            if not query or not str(query).strip():
                return {
                    "schema": "wechat.core.v1",
                    "query": query,
                    "session": session,
                    "results": [],
                    "count": 0,
                    "total": 0,
                    "limit": eff_limit,
                    "archive_present": True,
                    "redacted": bool(redact),
                    "freshness": int(time.time()),
                }

            needs_post_filter = (not policy.is_empty) or bool(redact)
            fetch_limit = 500 if needs_post_filter else eff_limit
            raw = archive_reader.search(query, session=session, limit=fetch_limit)
            hits = list(raw.get("results") or [])
            tokenizer = raw.get("tokenizer")
            if not policy.is_empty:
                hits = policy.filter_messages(
                    [h for h in hits if _imported_hit_visible(policy, h, meta_index)],
                    session_meta_map=meta_index.meta_map,
                )
            if redact:
                q_tokens = [tok.casefold() for tok in str(query).split() if tok]
                redacted_hits: List[Dict[str, Any]] = []
                for h in hits:
                    sanitized = _sanitize_imported_hit_redacted(h, q_tokens)
                    if sanitized is not None:
                        redacted_hits.append(sanitized)
                hits = redacted_hits
            total = len(hits) if needs_post_filter else int(raw.get("total") or len(hits))
            hits = hits[:eff_limit]

            return {
                "schema": "wechat.core.v1",
                "query": query,
                "session": session,
                "results": hits,
                "count": len(hits),
                "total": total,
                "limit": eff_limit,
                "archive_present": True,
                "redacted": bool(redact),
                "tokenizer": tokenizer,
                "freshness": int(time.time()),
            }
        return safe_untrusted(
            _impl,
            source_session=session or "__imported__",
            ingest_toxic_flow=True,
        )

    def _find_moment_post_by_tid(tid: int) -> Optional[Mapping[str, Any]]:
        all_fn = getattr(moments_reader, "_all", None)
        if callable(all_fn):
            try:
                for post in all_fn() or []:
                    if isinstance(post, Mapping) and post.get("tid") == tid:
                        return post
                return None
            except Exception as exc:
                logger.debug("Moments _all lookup note during policy check: %s", exc)
        scan_offset = 0
        for _ in range(25):
            try:
                page = moments_reader.posts(limit=200, offset=scan_offset)
            except TypeError:
                page = moments_reader.posts(limit=200) if scan_offset == 0 else {}
            posts_list = page.get("posts", []) if isinstance(page, Mapping) else []
            if not posts_list:
                break
            for post in posts_list:
                if isinstance(post, Mapping) and post.get("tid") == tid:
                    return post
            if len(posts_list) < 200:
                break
            scan_offset += len(posts_list)
        return None

    def _redact_text_value(val: Any) -> Any:
        if isinstance(val, str) and val:
            return redact_sensitive(redact_text(val)[0])
        return val

    def _redact_moment_post(post: Mapping[str, Any]) -> Dict[str, Any]:
        out = dict(post)
        for fld in ("text", "title", "description", "nickname"):
            if fld in out:
                out[fld] = _redact_text_value(out[fld])
        if isinstance(out.get("location"), Mapping):
            loc_copy = dict(out["location"])
            for fld in ("name", "city", "address", "country"):
                if fld in loc_copy:
                    loc_copy[fld] = _redact_text_value(loc_copy[fld])
            out["location"] = loc_copy
        if isinstance(out.get("finder"), Mapping):
            finder_copy = dict(out["finder"])
            for fld in ("nickname", "description"):
                if fld in finder_copy:
                    finder_copy[fld] = _redact_text_value(finder_copy[fld])
            out["finder"] = finder_copy
        if isinstance(out.get("music"), Mapping):
            music_copy = dict(out["music"])
            for fld in ("singer", "album"):
                if fld in music_copy:
                    music_copy[fld] = _redact_text_value(music_copy[fld])
            out["music"] = music_copy
        if isinstance(out.get("comments"), list):
            redacted_comments: List[Any] = []
            for comment in out["comments"]:
                if isinstance(comment, Mapping):
                    c_copy = dict(comment)
                    for fld in ("text", "nickname"):
                        if fld in c_copy:
                            c_copy[fld] = _redact_text_value(c_copy[fld])
                    redacted_comments.append(c_copy)
                else:
                    redacted_comments.append(comment)
            out["comments"] = redacted_comments
        if isinstance(out.get("likes"), list):
            redacted_likes: List[Any] = []
            for like in out["likes"]:
                if isinstance(like, Mapping):
                    l_copy = dict(like)
                    if "nickname" in l_copy:
                        l_copy["nickname"] = _redact_text_value(l_copy["nickname"])
                    redacted_likes.append(l_copy)
                else:
                    redacted_likes.append(like)
            out["likes"] = redacted_likes
        return out

    @_register_tool()
    def wechat_core_moments(
        limit: int = 20,
        offset: int = 0,
        user: Optional[str] = None,
        since: int = 0,
        until: Optional[int] = None,
        refresh: bool = False,
        redact: bool = False,
    ) -> dict:
        """Read paged Moments (朋友圈) posts from the local decrypted snapshot."""
        def _impl() -> dict:
            if refresh:
                _refresh_reader()
            policy = _get_privacy_policy()
            if policy.is_empty:
                res = moments_reader.posts(
                    limit=limit, offset=offset, user=user, since=since, until=until
                )
                if redact and isinstance(res, Mapping) and isinstance(res.get("posts"), list):
                    out_open = dict(res)
                    out_open["posts"] = [
                        _redact_moment_post(p) if isinstance(p, Mapping) else p
                        for p in res["posts"]
                    ]
                    out_open["redacted"] = True
                    return out_open
                return res
            eff_limit = max(1, min(int(limit), 200))
            eff_offset = max(0, int(offset))
            meta_index = _build_session_meta_index(policy)
            if user and is_target_excluded(
                policy, user, meta_index, is_group=False
            ):
                return {
                    "schema": "wechat.core.v1",
                    "posts": [],
                    "total": 0,
                    "offset": eff_offset,
                    "limit": eff_limit,
                    "has_more": False,
                    "excluded": True,
                    "freshness": int(time.time()),
                }

            def _fetch_moments_page(lim: int, off: int) -> List[Dict[str, Any]]:
                try:
                    res = moments_reader.posts(
                        limit=lim,
                        offset=off,
                        user=user,
                        since=since,
                        until=until,
                        max_comments=None,
                        max_likes=None,
                        _preserve_privacy_hints=True,
                    )
                except TypeError:
                    try:
                        res = moments_reader.posts(
                            limit=lim, offset=off, user=user, since=since, until=until
                        )
                    except TypeError:
                        res = (
                            moments_reader.posts(limit=lim, user=user, since=since, until=until)
                            if off == 0
                            else {}
                        )
                return list(res.get("posts", [])) if isinstance(res, Mapping) else []

            def _transform_moment(post: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                cleaned = filter_moment_post(policy, post, meta_index)
                if cleaned is None:
                    return None
                return _redact_moment_post(cleaned) if redact else cleaned

            paged = filter_transform_paged_items(
                _fetch_moments_page,
                _transform_moment,
                limit=eff_limit,
                offset=eff_offset,
                max_batch=200,
            )
            posts_page, has_more = paged.items, paged.has_more
            payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "posts": posts_page,
                "total": len(posts_page),
                "offset": eff_offset,
                "limit": eff_limit,
                "has_more": has_more,
                "freshness": int(time.time()),
            }
            if redact:
                payload["redacted"] = True
            return payload
        return safe_untrusted(
            _impl,
            source_session=user or "__moments__",
            ingest_toxic_flow=True,
        )

    @_register_tool()
    def wechat_core_moments_search(
        query: str,
        limit: int = 20,
        offset: int = 0,
        user: Optional[str] = None,
        refresh: bool = False,
        redact: bool = False,
    ) -> dict:
        """Search Moments (朋友圈) posts by text, shared title/description, or author name."""
        def _impl() -> dict:
            if refresh:
                _refresh_reader()
            policy = _get_privacy_policy()
            eff_limit = max(1, min(int(limit), 200))
            eff_offset = max(0, int(offset))
            if policy.is_empty and not redact:
                return moments_reader.search(query, limit=limit, offset=offset, user=user)
            meta_index = SessionMetaIndex.empty()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if user and is_target_excluded(
                    policy, user, meta_index, is_group=False
                ):
                    return {
                        "schema": "wechat.core.v1",
                        "query": query,
                        "posts": [],
                        "matches": 0,
                        "offset": eff_offset,
                        "limit": eff_limit,
                        "has_more": False,
                        "excluded": True,
                    }

            def _fetch_moments_search(lim: int, off: int) -> List[Dict[str, Any]]:
                try:
                    res = moments_reader.search(
                        query,
                        limit=lim,
                        offset=off,
                        user=user,
                        max_comments=None,
                        max_likes=None,
                        _preserve_privacy_hints=True,
                    )
                except TypeError:
                    try:
                        res = moments_reader.search(query, limit=lim, offset=off, user=user)
                    except TypeError:
                        res = (
                            moments_reader.search(query, limit=lim, user=user)
                            if off == 0
                            else {}
                        )
                return list(res.get("posts", [])) if isinstance(res, Mapping) else []

            def _transform_search_hit(post: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                cleaned = filter_moment_post(policy, post, meta_index)
                if cleaned is None:
                    return None
                if redact:
                    cleaned = _redact_moment_post(cleaned)
                if query and not MomentsReader.matches_query(cleaned, query):
                    return None
                return cleaned

            paged = filter_transform_paged_items(
                _fetch_moments_search,
                _transform_search_hit,
                limit=eff_limit,
                offset=eff_offset,
                max_batch=200,
            )
            posts_page, has_more = paged.items, paged.has_more
            payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "query": query,
                "posts": posts_page,
                "matches": len(posts_page),
                "offset": eff_offset,
                "limit": eff_limit,
                "has_more": has_more,
            }
            if redact:
                payload["redacted"] = True
            return payload
        return safe_untrusted(
            _impl,
            source_session=user or "__moments__",
            ingest_toxic_flow=True,
        )

    def _sync_wechat_core_moments_image_export(
        tid: int,
        media_id: Optional[str] = None,
        quality: str = "full",
        refresh: bool = False,
    ) -> dict:
        def _impl() -> dict:
            check_cancelled()
            if refresh:
                reader.refresh()
                check_cancelled()
            policy = _get_privacy_policy()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                post = _find_moment_post_by_tid(tid)
                if post is not None:
                    filtered_post = filter_moment_post(policy, post, meta_index)
                    if filtered_post is None:
                        return {
                            "schema": "wechat.core.v1",
                            "status": "excluded",
                            "tid": tid,
                            "excluded": True,
                        }
                    raw_candidates = [
                        m for m in (post.get("media") or [])
                        if isinstance(m, Mapping) and m.get("type") in ("image", "video")
                    ]
                    if media_id:
                        raw_candidates = [
                            m for m in raw_candidates if m.get("id") == media_id
                        ] or raw_candidates
                    vis_candidates = [
                        m for m in (filtered_post.get("media") or [])
                        if isinstance(m, Mapping) and m.get("type") in ("image", "video")
                    ]
                    if media_id:
                        vis_candidates = [
                            m for m in vis_candidates if m.get("id") == media_id
                        ] or vis_candidates
                    if raw_candidates and not vis_candidates:
                        return {
                            "schema": "wechat.core.v1",
                            "status": "excluded",
                            "tid": tid,
                            "excluded": True,
                        }
            check_cancelled()
            report_progress(1, total=2, message="Decoding and exporting Moments image...")
            out_dir = (
                config.media_export_dir / "moments"
                if (config is not None and config.media_export_dir is not None)
                else None
            )
            res = moments_reader.export_image(
                tid,
                media_id=media_id,
                output_dir=out_dir,
                prefer_thumb=(quality != "full"),
            )
            check_cancelled()
            return res
        return safe(_impl)

    sync_handlers["wechat_core_moments_image_export"] = _sync_wechat_core_moments_image_export

    @_register_tool()
    async def wechat_core_moments_image_export(
        tid: int,
        media_id: Optional[str] = None,
        quality: str = "full",
        refresh: bool = False,
        ctx: Optional[Context] = None,
    ) -> dict:
        """Export or decode a Moments (朋友圈) photo to a local readable image file."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_moments_image_export(
                tid=tid,
                media_id=media_id,
                quality=quality,
                refresh=refresh,
            ),
            start_message="Exporting Moments image...",
            done_message="Moments image export complete.",
        )

    def _sync_wechat_core_moments_cache_export(
        limit: int = 10, refresh: bool = False
    ) -> dict:
        def _impl() -> dict:
            check_cancelled()
            if refresh:
                reader.refresh()
                check_cancelled()
            output = (
                config.media_export_dir / "moments"
                if (config is not None and config.media_export_dir is not None)
                else Path.home() / ".local/share/chatvault-mcp/moments_export"
            )
            policy = _get_privacy_policy()
            if policy.is_empty:
                report_progress(1, total=2, message="Exporting cached Moments media...")

                def _allow_uncancelled(_item: Any) -> bool:
                    check_cancelled()
                    return True

                try:
                    exported = moments_reader.export_cache(
                        output, limit=limit, item_filter=_allow_uncancelled
                    )
                except TypeError:
                    exported = moments_reader.export_cache(output, limit=limit)
                check_cancelled()
                return exported

            meta_index = _build_session_meta_index(policy)
            meta_map = meta_index.meta_map
            all_posts: List[Mapping[str, Any]] = []
            all_fn = getattr(moments_reader, "_all", None)
            if callable(all_fn):
                try:
                    all_posts = [p for p in (all_fn() or []) if isinstance(p, Mapping)]
                except Exception as exc:
                    logger.debug("Moments _all lookup note during cache export: %s", exc)
            else:
                scan_offset = 0
                for _ in range(25):
                    check_cancelled()
                    try:
                        page = moments_reader.posts(limit=200, offset=scan_offset)
                    except TypeError:
                        page = moments_reader.posts(limit=200) if scan_offset == 0 else {}
                    batch = page.get("posts", []) if isinstance(page, Mapping) else []
                    if not batch:
                        break
                    all_posts.extend(p for p in batch if isinstance(p, Mapping))
                    if len(batch) < 200:
                        break
                    scan_offset += len(batch)

            check_cancelled()
            report_progress(1, total=3, message="Filtering Moments cache by privacy policy...")

            token_to_posts: Dict[str, List[Mapping[str, Any]]] = {}

            def _add_token(tok: Any, post_obj: Mapping[str, Any]) -> None:
                s = str(tok or "").strip()
                if not s:
                    return
                token_to_posts.setdefault(s.lower(), []).append(post_obj)

            def _add_url_hashes(raw_url: Any, post_obj: Mapping[str, Any]) -> None:
                u = str(raw_url or "").strip()
                if not u:
                    return
                _add_token(hashlib.md5(u.encode("utf-8")).hexdigest(), post_obj)
                stripped = MomentsReader._strip_url_query(u)
                if stripped and stripped != u:
                    _add_token(hashlib.md5(stripped.encode("utf-8")).hexdigest(), post_obj)

            for post in all_posts:
                _add_token(post.get("id"), post)
                if post.get("tid") is not None:
                    _add_token(post.get("tid"), post)
                for media_item in post.get("media") or ():
                    if isinstance(media_item, Mapping):
                        _add_token(media_item.get("id"), post)
                        _add_token(media_item.get("md5"), post)
                        _add_token(media_item.get("videomd5"), post)
                        _add_url_hashes(media_item.get("url"), post)
                        _add_url_hashes(media_item.get("thumb"), post)
                        lp = media_item.get("live_photo")
                        if isinstance(lp, Mapping):
                            _add_token(lp.get("id"), post)
                            _add_token(lp.get("md5"), post)
                            _add_url_hashes(lp.get("url"), post)

            known_users_by_token: Dict[str, List[str]] = {}
            candidate_users = set(meta_map.keys()) | {
                str(p.get("user_name") or "").strip() for p in all_posts if p.get("user_name")
            }
            for uname in candidate_users:
                if not uname:
                    continue
                known_users_by_token.setdefault(uname.lower(), []).append(uname)
                uname_md5 = hashlib.md5(uname.encode("utf-8")).hexdigest().lower()
                known_users_by_token.setdefault(uname_md5, []).append(uname)

            skipped_excluded = 0
            skipped_unattributable = 0
            sibling_md5_cache: Dict[str, Optional[str]] = {}

            def _file_md5(path_obj: Path) -> Optional[str]:
                key = str(path_obj)
                if key in sibling_md5_cache:
                    return sibling_md5_cache[key]
                try:
                    if path_obj.is_symlink() or not path_obj.is_file():
                        sibling_md5_cache[key] = None
                        return None
                    digest = hashlib.md5()
                    with path_obj.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(65536), b""):
                            digest.update(chunk)
                    val = digest.hexdigest().lower()
                    sibling_md5_cache[key] = val
                    return val
                except OSError:
                    sibling_md5_cache[key] = None
                    return None

            def _filename_keys(path_obj: Path) -> set[str]:
                keys = {k for k in (path_obj.name.lower(), path_obj.stem.lower()) if k}
                if len(path_obj.parent.name) == 2 and len(path_obj.stem) == 30:
                    keys.add(f"{path_obj.parent.name.lower()}{path_obj.stem.lower()}")
                return keys

            def _posts_for_keys(keys: set[str]) -> List[Mapping[str, Any]]:
                out_posts: List[Mapping[str, Any]] = []
                for k in keys:
                    out_posts.extend(token_to_posts.get(k, ()))
                return out_posts

            def _post_identities(posts: List[Mapping[str, Any]]) -> set[str]:
                ids: set[str] = set()
                for post in posts:
                    ident = post.get("tid") if post.get("tid") is not None else post.get("id")
                    if ident is not None and str(ident).strip():
                        ids.add(str(ident).strip())
                return ids

            def _is_post_blocked(post: Mapping[str, Any]) -> bool:
                return is_moment_author_excluded(
                    policy, post, meta_index
                ) or is_moment_finder_excluded(policy, post.get("finder"), meta_index)

            def _evaluate_evidence_groups(
                groups: List[List[Mapping[str, Any]]],
            ) -> Optional[bool]:
                non_empty = [g for g in groups if g]
                if not non_empty:
                    return None
                all_matched = [post for g in non_empty for post in g]
                if any(_is_post_blocked(post) for post in all_matched):
                    return False
                if len(non_empty) >= 2:
                    id_sets = [_post_identities(g) for g in non_empty]
                    if any(not s for s in id_sets):
                        return None
                    common = set.intersection(*id_sets)
                    if not common:
                        # Conflicting post attribution across filename vs content evidence -> fail closed.
                        return None
                return True

            def _allow_cache_item(item: Mapping[str, Any]) -> bool:
                nonlocal skipped_excluded, skipped_unattributable
                check_cancelled()
                raw_path = item.get("path")
                if not raw_path:
                    skipped_unattributable += 1
                    return False
                p = Path(str(raw_path))
                keys = _filename_keys(p)
                kind = str(item.get("kind") or "")
                source = str(item.get("source") or "")
                posix_path = p.as_posix()
                is_bkg = source == "bkg" or (not source and "business/sns/bkg" in posix_path)

                filename_posts = _posts_for_keys(keys)
                if kind == "video":
                    fmd5 = _file_md5(p)
                    content_posts = list(token_to_posts.get(fmd5, ())) if fmd5 else []
                    verdict = _evaluate_evidence_groups([filename_posts, content_posts])
                    if verdict is True:
                        return True
                    if verdict is False:
                        skipped_excluded += 1
                        return False
                    skipped_unattributable += 1
                    return False

                if kind == "video_cover":
                    # Pair strictly with the sibling .mp4 in the exact same directory.
                    sibling_mp4 = p.with_suffix(".mp4")
                    sib_fn_posts: List[Mapping[str, Any]] = []
                    sib_md5_posts: List[Mapping[str, Any]] = []
                    if not sibling_mp4.is_symlink() and sibling_mp4.is_file():
                        sib_fn_posts = _posts_for_keys(_filename_keys(sibling_mp4))
                        sib_md5 = _file_md5(sibling_mp4)
                        if sib_md5:
                            sib_md5_posts = list(token_to_posts.get(sib_md5, ()))
                    verdict = _evaluate_evidence_groups(
                        [filename_posts, sib_fn_posts, sib_md5_posts]
                    )
                    if verdict is True:
                        return True
                    if verdict is False:
                        skipped_excluded += 1
                        return False
                    skipped_unattributable += 1
                    return False

                if not is_bkg:
                    fmd5 = _file_md5(p) if not item.get("encrypted") else None
                    content_posts = list(token_to_posts.get(fmd5, ())) if fmd5 else []
                    if filename_posts or content_posts:
                        verdict = _evaluate_evidence_groups([filename_posts, content_posts])
                        if verdict is True:
                            return True
                        if verdict is False:
                            skipped_excluded += 1
                            return False
                        skipped_unattributable += 1
                        return False
                elif filename_posts:
                    if any(_is_post_blocked(post) for post in filename_posts):
                        skipped_excluded += 1
                        return False
                    return True

                # Only profile background covers (business/sns/bkg) may be attributed by username.
                if is_bkg:
                    matched_users: List[str] = []
                    for k in keys:
                        matched_users.extend(known_users_by_token.get(k, ()))
                    if matched_users:
                        if any(
                            is_session_excluded(policy, uname, meta_index, is_group=False)
                            for uname in matched_users
                        ):
                            skipped_excluded += 1
                            return False
                        return True

                skipped_unattributable += 1
                return False

            def _post_has_video_media(post_obj: Mapping[str, Any]) -> bool:
                for m in post_obj.get("media") or ():
                    if isinstance(m, Mapping):
                        if str(m.get("type") or "").lower() == "video" or m.get("videomd5") or m.get("live_photo"):
                            return True
                return False

            def _allow_decoded_payload(
                item: Mapping[str, Any], decoded_bytes: bytes, actual_kind: str
            ) -> bool:
                nonlocal skipped_excluded, skipped_unattributable
                check_cancelled()
                raw_path = item.get("path")
                if not raw_path:
                    skipped_unattributable += 1
                    return False
                p = Path(str(raw_path))
                keys = _filename_keys(p)
                filename_posts = _posts_for_keys(keys)
                decoded_md5 = hashlib.md5(decoded_bytes).hexdigest().lower()
                content_posts = list(token_to_posts.get(decoded_md5, ()))
                if content_posts or actual_kind == "video":
                    verdict = _evaluate_evidence_groups([filename_posts, content_posts])
                    if verdict is False:
                        skipped_excluded += 1
                        return False
                    if verdict is None:
                        skipped_unattributable += 1
                        return False
                    if (
                        item.get("kind") != actual_kind
                        and actual_kind == "video"
                        and not content_posts
                        and filename_posts
                        and not any(_post_has_video_media(post) for post in filename_posts)
                    ):
                        skipped_unattributable += 1
                        return False
                    return True
                return True

            report_progress(2, total=3, message="Exporting visible cached Moments media...")
            try:
                res = moments_reader.export_cache(
                    output,
                    limit=limit,
                    item_filter=_allow_cache_item,
                    payload_filter=_allow_decoded_payload,
                )
            except TypeError:
                return {
                    "schema": "wechat.core.v1",
                    "exported": [],
                    "count": 0,
                    "privacy_filtered": True,
                    "skipped_unattributable": 0,
                }
            check_cancelled()
            if isinstance(res, Mapping):
                out_res = dict(res)
                out_res["privacy_filtered"] = True
                out_res["skipped_unattributable"] = skipped_unattributable
                return out_res
            return res
        return safe(_impl)

    sync_handlers["wechat_core_moments_cache_export"] = _sync_wechat_core_moments_cache_export

    @_register_tool()
    async def wechat_core_moments_cache_export(
        limit: int = 10, refresh: bool = False, ctx: Optional[Context] = None
    ) -> dict:
        """Export recently cached Moments photos/videos directly from the local cache to disk."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_moments_cache_export(limit=limit, refresh=refresh),
            start_message="Exporting cached Moments media...",
            done_message="Moments cache export complete.",
        )

    @_register_tool()
    def wechat_core_refresh() -> dict:
        """Refresh configured group history and durable discovery events; never sends."""
        def _impl() -> dict:
            res = reader.refresh()
            payload: Dict[str, Any] = {
                "schema": "wechat.core.v1",
                "refreshed": True,
                "new_events": 0,
                "timestamp": int(time.time()),
                "status": "synced",
            }
            if isinstance(res, Mapping) and isinstance(res.get("sync_summary"), Mapping):
                payload["sync_summary"] = dict(res["sync_summary"])
            return payload
        return safe(_impl)

    @_register_tool()
    def wechat_core_events(
        group: str,
        cursor: Optional[str] = None,
        limit: int = 100,
        refresh: bool = False,
    ) -> dict:
        """Poll journal events. Reuse decimal next_cursor with the same group and privacy policy only."""
        def _impl() -> dict:
            if cursor and (not cursor.isdecimal() or len(cursor) > 19 or int(cursor) > 2**63 - 1):
                raise InvalidCursor("Invalid event cursor; use the decimal next_cursor from the previous poll")
            _ensure_fresh(refresh)
            result = {
                "schema": "wechat.core.events.v1",
                "group": group,
                "events": [],
                "head_cursor": "0",
                "next_cursor": cursor or "0",
                "has_more": False,
                "available": journal is not None,
            }
            if journal is None:
                result.update(
                    reason="journal_not_configured",
                    hint="Use snapshot reads or connect to a server with an event journal.",
                )
            policy = _get_privacy_policy()
            if not policy.is_empty:
                return {**result, **visible_event_page(
                    policy, journal, group, _build_session_meta_index(policy),
                    cursor=cursor, limit=max(1, min(limit, 1000)),
                )}
            if journal is None:
                return result

            events = journal.drain(cursor=cursor, limit=limit, chatroom_id=group)
            result["events"] = events
            if hasattr(journal, "head"):
                result["head_cursor"] = str(journal.head(chatroom_id=group).get("head_cursor", "0"))
            if events:
                result["next_cursor"] = str(events[-1].get("seq", result["next_cursor"]))
                try:
                    result["has_more"] = int(result["head_cursor"]) > int(result["next_cursor"])
                except (ValueError, TypeError):
                    pass
            return result
        return safe_untrusted(_impl, source_session=group, ingest_toxic_flow=True)

    @_register_tool()
    def wechat_core_media_status(
        group: str,
        source_server_id: str,
        refresh: bool = False,
        verify_after_open: bool = False,
    ) -> dict:
        """Resolve source-bound local media; encrypted containers and remote availability stay explicit."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if not media_source_visible(policy, reader, group, source_server_id, meta_index):
                    return {
                        "schema": "wechat.core.v1",
                        "media_schema": "wechat.media.v1",
                        "recipient": group,
                        "found_message": False,
                        "media_type": None,
                        "media_bytes_available": False,
                        "encrypted_container": False,
                        "resources": [],
                        "acquisition_plan": {"type": "excluded", "verified": False},
                        "excluded": True,
                    }
            return active_media.media_status(
                group=group,
                source_server_id=source_server_id,
                verify_after_open=verify_after_open,
            )
        return safe_untrusted(_impl, source_session=group, ingest_toxic_flow=False)

    @_register_tool()
    def wechat_core_media_inbox(
        session: str = "",
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
        refresh: bool = False,
    ) -> dict:
        """List exact media messages whose original is not verified locally; read-only, no download."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            if policy.is_empty:
                return active_media.media_inbox(
                    session=session, since=since, until=until, limit=limit
                )
            eff_limit = max(1, min(int(limit), 1000))
            meta_index = _build_session_meta_index(policy)
            if session and is_target_excluded(policy, session, meta_index):
                return {
                    "schema": "wechat.core.v1",
                    "media_schema": "wechat.media.v1",
                    "items": [],
                    **media_list_counts([]),
                    "excluded": True,
                    "freshness": int(time.time()),
                }
            internal_limit = eff_limit if session else min(5000, max(eff_limit * 10, 500))
            raw = active_media.media_inbox(
                session=session, since=since, until=until, limit=internal_limit
            )
            items = [
                it
                for it in (raw.get("items") or [])
                if isinstance(it, Mapping) and media_source_visible(
                    policy, reader, str(it.get("session") or ""), str(it.get("server_id") or ""), meta_index, item=it
                )
            ][:eff_limit]
            out = dict(raw)
            out["items"] = items
            out.update(media_list_counts(items))
            return out
        return safe_untrusted(_impl, source_session=session or None, ingest_toxic_flow=False)

    @_register_tool()
    def wechat_core_download_original(
        session: str, source_server_id: str
    ) -> dict:
        """Not implemented in local-only chatvault-mcp; remote downloads require the WeChat client."""
        return safe_error(
            NotImplementedError(
                "Remote original media download is not implemented in local-only chatvault-mcp; "
                "open the media in WeChat to cache it locally, then use wechat_core_media_export "
                "or wechat_core_image_derive."
            ),
            error_type="NotImplementedError",
        )

    @_register_tool()
    def wechat_core_media_operation(
        operation_id: str, refresh: bool = False
    ) -> dict:
        """Not implemented in local-only chatvault-mcp."""
        return safe_error(
            NotImplementedError(
                "Remote media download operation tracking is not implemented in local-only chatvault-mcp."
            ),
            error_type="NotImplementedError",
        )

    def _enforce_session(
        policy: PrivacyPolicy, session: str, *, media_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        if policy.is_empty:
            return None
        meta_index = _build_session_meta_index(policy)
        excluded = (
            is_target_excluded(policy, session, meta_index) if media_id is None
            else not media_source_visible(policy, reader, session, media_id, meta_index)
        )
        if excluded:
            return safe_error(
                PermissionError("Session is excluded by privacy policy."),
                error_type="PrivacyPolicyExcluded",
                details={"excluded": True},
            )
        return None

    @_register_tool()
    def wechat_core_media_retention(
        session: str = "",
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
        refresh: bool = False,
        retention_seconds: int = 604800,
    ) -> dict:
        """List missing originals with arrival age and an age-based risk hint; read-only."""
        def _impl() -> dict:
            _ensure_fresh(refresh)
            policy = _get_privacy_policy()
            if policy.is_empty:
                return active_media.media_retention(
                    session=session,
                    since=since,
                    until=until,
                    limit=limit,
                    retention_seconds=retention_seconds,
                )
            eff_limit = max(1, min(int(limit), 1000))
            meta_index = _build_session_meta_index(policy)
            if session and is_target_excluded(policy, session, meta_index):
                return {
                    "schema": "wechat.core.v1",
                    "media_schema": "wechat.media.v1",
                    "items": [],
                    **media_list_counts([]),
                    "expired": 0,
                    "retention_seconds": retention_seconds,
                    "excluded": True,
                    "freshness": int(time.time()),
                }
            internal_limit = eff_limit if session else min(5000, max(eff_limit * 10, 500))
            raw = active_media.media_retention(
                session=session,
                since=since,
                until=until,
                limit=internal_limit,
                retention_seconds=retention_seconds,
            )
            items = [
                it
                for it in (raw.get("items") or [])
                if isinstance(it, Mapping) and media_source_visible(
                    policy, reader, str(it.get("session") or ""), str(it.get("server_id") or ""), meta_index, item=it
                )
            ][:eff_limit]
            out = dict(raw)
            out["items"] = items
            out.update(media_list_counts(items))
            out["expired"] = sum(
                1
                for it in items
                if it.get("verification_status") != "unverified"
                and (it.get("expired") or int(it.get("age_seconds") or 0) >= max(1, int(retention_seconds)))
            )
            return out
        return safe_untrusted(_impl, source_session=session or None, ingest_toxic_flow=False)

    def _sync_wechat_core_media_export(
        resource_id: str,
        session: str,
        source_server_id: str,
        refresh: bool = False,
        extract_text: bool = False,
        max_chars: int = 20000,
        page_start: int = 1,
        page_limit: int = 10,
    ) -> dict:
        def _impl() -> dict:
            total_steps = 3 if extract_text else 2
            check_cancelled()
            _ensure_fresh(refresh)
            check_cancelled()
            blocked = _enforce_session(_get_privacy_policy(), session, media_id=source_server_id)
            if blocked is not None:
                return blocked
            report_progress(1, total=total_steps, message="Exporting local media bytes...")
            res = active_media.export_media(
                resource_id=resource_id,
                session=session,
                source_server_id=source_server_id,
            )
            check_cancelled()
            if not extract_text:
                return res
            report_progress(2, total=total_steps, message="Extracting document text...")
            out_res = dict(res)
            if res.get("media_type") == "file" and res.get("exported_path"):
                eff_chars = max(100, min(int(max_chars), 100_000))
                eff_start = max(1, int(page_start))
                eff_pages = max(1, min(int(page_limit), 50))
                out_res["document_text"] = extract_document_text(
                    Path(res["exported_path"]),
                    max_chars=eff_chars,
                    page_start=eff_start,
                    page_limit=eff_pages,
                )
            else:
                out_res["document_text"] = {
                    "status": "unsupported",
                    "format": str(res.get("media_type") or "unknown"),
                    "error": "extract_text is only supported for file attachments",
                }
            check_cancelled()
            return out_res
        return safe_untrusted(
            _impl,
            source_session=session,
            ingest_toxic_flow=bool(extract_text),
        )

    sync_handlers["wechat_core_media_export"] = _sync_wechat_core_media_export

    @_register_tool()
    async def wechat_core_media_export(
        resource_id: str,
        session: str,
        source_server_id: str,
        refresh: bool = False,
        extract_text: bool = False,
        max_chars: int = 20000,
        page_start: int = 1,
        page_limit: int = 10,
        ctx: Optional[Context] = None,
    ) -> dict:
        """Export unchanged local bytes to a private configured directory; optionally extract document text when extract_text=True."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_media_export(
                resource_id=resource_id,
                session=session,
                source_server_id=source_server_id,
                refresh=refresh,
                extract_text=extract_text,
                max_chars=max_chars,
                page_start=page_start,
                page_limit=page_limit,
            ),
            start_message="Exporting local media...",
            done_message="Media export complete.",
        )

    def _sync_wechat_core_audio_derive(
        resource_id: str,
        session: str,
        source_server_id: str,
        refresh: bool = False,
        transcribe: bool = False,
    ) -> dict:
        def _impl() -> dict:
            total_steps = 3 if transcribe else 2
            check_cancelled()
            _ensure_fresh(refresh)
            check_cancelled()
            blocked = _enforce_session(_get_privacy_policy(), session, media_id=source_server_id)
            if blocked is not None:
                return blocked
            report_progress(1, total=total_steps, message="Decoding voice audio to WAV...")
            res = active_media.derive_audio(
                resource_id=resource_id,
                session=session,
                source_server_id=source_server_id,
            )
            check_cancelled()
            if not transcribe:
                return res
            report_progress(2, total=total_steps, message="Transcribing derived voice audio...")
            from chatvault_mcp.db.multimodal_index import select_transcriber

            model_p = (config.whisper_model_path if config else None) or get_env(
                "CHATVAULT_WHISPER_MODEL"
            )
            cmd_str = (config.transcribe_cmd if config else None) or get_env(
                "CHATVAULT_TRANSCRIBE_CMD"
            )
            backend = select_transcriber(model_path=model_p, transcribe_cmd=cmd_str)
            out_res = dict(res)
            out_res["transcriber"] = backend.name
            if backend.available():
                out_res["transcriber_available"] = True
                out_res["transcript"] = backend.transcribe(Path(res["wav_path"]))
            else:
                out_res["transcriber_available"] = False
                out_res["transcript"] = ""
                out_res["transcriber_reason"] = backend.reason()
            check_cancelled()
            return out_res
        return safe_untrusted(
            _impl,
            source_session=session,
            ingest_toxic_flow=bool(transcribe),
        )

    sync_handlers["wechat_core_audio_derive"] = _sync_wechat_core_audio_derive

    @_register_tool()
    async def wechat_core_audio_derive(
        resource_id: str,
        session: str,
        source_server_id: str,
        refresh: bool = False,
        transcribe: bool = False,
        ctx: Optional[Context] = None,
    ) -> dict:
        """Derive bounded WAV from exact local SILK or OPUS_RAW_V1 voice; optionally transcribe locally when transcribe=True."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_audio_derive(
                resource_id=resource_id,
                session=session,
                source_server_id=source_server_id,
                refresh=refresh,
                transcribe=transcribe,
            ),
            start_message="Deriving voice audio...",
            done_message="Audio derivation complete.",
        )

    _image_tool_kwargs: dict[str, Any] = (
        {"structured_output": False}
        if "structured_output" in inspect.signature(server.tool).parameters
        else {}
    )

    def _sync_wechat_core_image_derive(
        resource_id: str,
        session: str,
        source_server_id: str,
        refresh: bool = False,
        ocr: bool = False,
        ocr_backend: str = "auto",
        return_image: bool = False,
        max_dimension: int = 1280,
    ) -> Any:
        def _impl() -> Any:
            total_steps = 2 + int(bool(ocr)) + int(bool(return_image))
            step = 1
            check_cancelled()
            _ensure_fresh(refresh)
            check_cancelled()
            blocked = _enforce_session(_get_privacy_policy(), session, media_id=source_server_id)
            if blocked is not None:
                return blocked
            res = active_media.derive_image(
                resource_id=resource_id,
                session=session,
                source_server_id=source_server_id,
            )
            check_cancelled()
            out_res = dict(res)
            img_p = Path(res["image_path"])
            if ocr:
                report_progress(step, total=total_steps, message="Running local OCR...")
                from chatvault_mcp.db.multimodal_index import select_ocr_backend

                backend = select_ocr_backend(ocr_backend)
                out_res["ocr_backend"] = backend.name
                if backend.available():
                    out_res["ocr_available"] = True
                    extracted = backend.extract_batch([img_p])
                    out_res["ocr_text"] = extracted.get(str(img_p), "")
                else:
                    out_res["ocr_available"] = False
                    out_res["ocr_text"] = ""
                    out_res["ocr_reason"] = "No local OCR backend available (Apple Vision or Tesseract)"
                step += 1
                check_cancelled()
            if not return_image:
                if step < total_steps:
                    report_progress(step, total=total_steps, message="Image decoded.")
                return _wrap_untrusted(
                    out_res,
                    source_session=session,
                    ingest_toxic_flow=bool(ocr),
                )

            report_progress(step, total=total_steps, message="Preparing inline MCP image...")
            eff_dim = max(128, min(int(max_dimension), 2048))
            try:
                img_bytes, mime_type, out_w, out_h, resized = prepare_inline_image(
                    img_p,
                    max_dimension=eff_dim,
                )
            except MediaDecodeError as exc:
                out_res["inline_image"] = {
                    "included": False,
                    "reason": str(exc),
                }
                out_res = _wrap_untrusted(out_res, source_session=session, ingest_toxic_flow=bool(ocr))
                return [
                    mcp_types.TextContent(
                        type="text",
                        text=json.dumps(out_res, ensure_ascii=False),
                    )
                ]
            check_cancelled()
            b64_data = base64.b64encode(img_bytes).decode("ascii")
            out_res["inline_image"] = {
                "included": True,
                "mime_type": mime_type,
                "bytes": len(img_bytes),
                "width": out_w,
                "height": out_h,
                "resized": resized,
            }
            out_res = _wrap_untrusted(
                out_res,
                source_session=session,
                ingest_toxic_flow=bool(ocr),
            )
            return [
                mcp_types.TextContent(
                    type="text",
                    text=json.dumps(out_res, ensure_ascii=False),
                ),
                mcp_types.ImageContent(
                    type="image",
                    data=b64_data,
                    mimeType=mime_type,
                ),
            ]
        return safe(_impl)

    sync_handlers["wechat_core_image_derive"] = _sync_wechat_core_image_derive

    @_register_tool(**_image_tool_kwargs)
    async def wechat_core_image_derive(
        resource_id: str,
        session: str,
        source_server_id: str,
        refresh: bool = False,
        ocr: bool = False,
        ocr_backend: str = "auto",
        return_image: bool = False,
        max_dimension: int = 1280,
        ctx: Optional[Context] = None,
    ) -> Any:
        """Decode an exact local V1/V2/XOR DAT image; optionally extract OCR text (ocr=True) or return native MCP ImageContent (return_image=True)."""
        return await run_sync_with_progress(
            ctx,
            lambda: _sync_wechat_core_image_derive(
                resource_id=resource_id,
                session=session,
                source_server_id=source_server_id,
                refresh=refresh,
                ocr=ocr,
                ocr_backend=ocr_backend,
                return_image=return_image,
                max_dimension=max_dimension,
            ),
            start_message="Decoding local image...",
            done_message="Image derivation complete.",
        )

    def _evaluate_toxic_flow(
        target_str: str,
        body_str: str,
    ) -> tuple[Any, Optional[str], Optional[Dict[str, Any]]]:
        send_policy = SendSafetyPolicy.from_env_and_config(config)
        if not send_policy.toxic_flow_guard_enabled:
            return None, None, None
        verdict = active_toxic_guard.check_outbound(
            target_str,
            body_str,
            ttl_seconds=send_policy.toxic_flow_ttl_seconds,
            min_overlap_chars=send_policy.toxic_flow_min_overlap_chars,
        )
        if verdict.triggered:
            return (
                verdict,
                verdict.reason_code or TOXIC_FLOW_REVIEW_REASON,
                {
                    "toxic_flow_review_required": True,
                    "toxic_flow": verdict.to_summary_dict(),
                },
            )
        return verdict, None, None

    def _sync_wechat_core_send_text(
        body: str,
        idempotency_key: str,
        target: str,
        draft_only: bool = False,
        display_name: str = "",
        require_elicitation: bool = False,
    ) -> dict:
        if demo_mode:
            return safe_error(
                PermissionError("Outbound messaging is disabled in demo mode."),
                error_type="DemoModeSendDisabled",
            )
        def _impl() -> dict:
            if not idempotency_key.strip():
                raise ValueError("idempotency_key is required")
            existing_ledger = _get_outbound_ledger(create=False)
            ledger_path = None if existing_ledger is not None else _resolve_ledger_path()
            effective_draft = bool(draft_only or require_elicitation)
            toxic_verdict = None
            require_approval_reason: Optional[str] = None
            approval_metadata: Optional[Dict[str, Any]] = None
            if not draft_only:
                toxic_verdict, require_approval_reason, approval_metadata = (
                    _evaluate_toxic_flow(target, body)
                )
            if toxic_verdict is not None and toxic_verdict.triggered:
                effective_draft = False
            result = _send_text(
                target=target,
                body=body,
                idempotency_key=idempotency_key,
                config=config,
                ledger=existing_ledger,
                ledger_path=ledger_path,
                draft_only=effective_draft,
                display_name=display_name or None,
                require_approval_reason=require_approval_reason,
                approval_metadata=approval_metadata,
            )
            result = dict(result)
            if (
                toxic_verdict is not None
                and toxic_verdict.triggered
                and result.get("status") == "awaiting_approval"
            ):
                result["toxic_flow"] = toxic_verdict.to_summary_dict()
            elif require_elicitation and not draft_only:
                result["elicitation_fallback"] = "draft_only"
            return result
        return safe(_impl)

    sync_handlers["wechat_core_send_text"] = _sync_wechat_core_send_text

    @_register_tool()
    async def wechat_core_send_text(
        body: str,
        idempotency_key: str,
        target: str,
        draft_only: bool = False,
        display_name: str = "",
        require_elicitation: bool = False,
        ctx: Optional[Context] = None,
    ) -> dict:
        """Send or stage text with capability-checked MCP Elicitation confirmation. Inspect submitted or unknown outcomes by the original key. Do not resend."""
        if demo_mode:
            return safe_error(
                PermissionError("Outbound messaging is disabled in demo mode."),
                error_type="DemoModeSendDisabled",
            )
        if draft_only or not client_supports_elicitation(ctx):
            return await asyncio.to_thread(
                _sync_wechat_core_send_text,
                body=body,
                idempotency_key=idempotency_key,
                target=target,
                draft_only=draft_only,
                display_name=display_name,
                require_elicitation=require_elicitation,
            )

        try:
            existing_ledger = _get_outbound_ledger(create=False)
            ledger_path = None if existing_ledger is not None else _resolve_ledger_path()
            _, needs_policy_approval, skip_elicitation = await asyncio.to_thread(
                preflight_send_policy,
                target=target,
                body=body,
                idempotency_key=idempotency_key,
                config=config,
                ledger=existing_ledger,
            )
            if skip_elicitation:
                return await asyncio.to_thread(
                    _send_text,
                    target=target,
                    body=body,
                    idempotency_key=idempotency_key,
                    config=config,
                    ledger=existing_ledger,
                    ledger_path=ledger_path,
                    draft_only=False,
                    display_name=display_name or None,
                )

            toxic_verdict, toxic_reason, toxic_meta = await asyncio.to_thread(
                _evaluate_toxic_flow, target, body
            )
            if toxic_verdict is not None and toxic_verdict.triggered:
                res = await asyncio.to_thread(
                    _send_text,
                    target=target,
                    body=body,
                    idempotency_key=idempotency_key,
                    config=config,
                    ledger=existing_ledger,
                    ledger_path=ledger_path,
                    draft_only=False,
                    display_name=display_name or None,
                    require_approval_reason=toxic_reason,
                    approval_metadata=toxic_meta,
                )
                out = dict(res)
                if out.get("status") == "awaiting_approval":
                    out["toxic_flow"] = toxic_verdict.to_summary_dict()
                return out

            if len(body) > MAX_ELICITATION_BODY_CHARS:
                if needs_policy_approval:
                    res = await asyncio.to_thread(
                        _send_text,
                        target=target,
                        body=body,
                        idempotency_key=idempotency_key,
                        config=config,
                        ledger=existing_ledger,
                        ledger_path=ledger_path,
                        draft_only=False,
                        display_name=display_name or None,
                    )
                    out = dict(res)
                    out["elicitation_fallback"] = "awaiting_approval"
                    return out
                return await asyncio.to_thread(
                    _sync_wechat_core_send_text,
                    body=body,
                    idempotency_key=idempotency_key,
                    target=target,
                    draft_only=False,
                    display_name=display_name,
                    require_elicitation=True,
                )

            def _lookup_display_name(clean_target: str) -> str:
                privacy_policy = _get_privacy_policy()
                allow_lookup = privacy_policy.is_empty
                if not allow_lookup:
                    meta_index = _build_session_meta_index(privacy_policy)
                    allow_lookup = not is_target_excluded(
                        privacy_policy, clean_target, meta_index
                    )
                if not allow_lookup:
                    return ""
                name = _resolve_recall_display_name(clean_target, {})
                return "" if name == clean_target else name

            resolved_display = (display_name or "").strip()
            if not resolved_display:
                resolved_display = await asyncio.to_thread(
                    _lookup_display_name, target.strip()
                )

            sending_account = ((config.wxid if config else "") or "").strip() or "default"
            outcome = await elicit_send_confirmation(
                ctx,
                target=target,
                body=body,
                idempotency_key=idempotency_key,
                account=sending_account,
                display_name=resolved_display,
                approval_required=needs_policy_approval,
            )
            if outcome.status == "unsupported":
                return await asyncio.to_thread(
                    _sync_wechat_core_send_text,
                    body=body,
                    idempotency_key=idempotency_key,
                    target=target,
                    draft_only=False,
                    display_name=display_name,
                    require_elicitation=require_elicitation,
                )
            if outcome.status == "timeout":
                return {
                    "schema": "wechat.core.v1",
                    "status": "elicitation_timeout",
                    "target": target.strip(),
                    "idempotency_key": idempotency_key.strip(),
                    "deduplicated": False,
                    "elicitation_action": "timeout",
                    "result": "cancelled: MCP elicitation timed out with zero outbound dispatch",
                }
            if outcome.status != "confirmed":
                return {
                    "schema": "wechat.core.v1",
                    "status": "cancelled_by_user",
                    "target": target.strip(),
                    "idempotency_key": idempotency_key.strip(),
                    "deduplicated": False,
                    "elicitation_action": outcome.action,
                    "result": "cancelled by user via MCP elicitation",
                }

            post_toxic_verdict = None
            post_toxic_reason: Optional[str] = None
            post_toxic_meta: Optional[Dict[str, Any]] = None
            if outcome.edited:
                (
                    post_toxic_verdict,
                    post_toxic_reason,
                    post_toxic_meta,
                ) = await asyncio.to_thread(
                    _evaluate_toxic_flow, target, outcome.body
                )
            post_toxic_triggered = bool(
                post_toxic_verdict is not None and post_toxic_verdict.triggered
            )

            res = await asyncio.to_thread(
                _send_text,
                target=target,
                body=outcome.body,
                idempotency_key=idempotency_key,
                config=config,
                ledger=existing_ledger,
                ledger_path=ledger_path,
                draft_only=False,
                display_name=display_name or None,
                require_approval_reason=post_toxic_reason,
                approval_metadata=post_toxic_meta,
            )
            if (
                not post_toxic_triggered
                and res.get("status") == "awaiting_approval"
                and not res.get("deduplicated")
                and not str(res.get("result") or "").startswith("bridge_approval_required:")
                and not (res.get("receipt") or {}).get("approval_id")
            ):
                active_ledger = existing_ledger or _get_outbound_ledger(create=False)
                res = await asyncio.to_thread(
                    _approve_and_send,
                    idempotency_key.strip(),
                    config=config,
                    ledger=active_ledger,
                    ledger_path=None if active_ledger is not None else ledger_path,
                )
            out = dict(res)
            if post_toxic_triggered and out.get("status") == "awaiting_approval":
                out["toxic_flow"] = post_toxic_verdict.to_summary_dict()
            out["elicitation_confirmed"] = True
            if outcome.edited:
                out["body_edited"] = True
            return out
        except Exception as error:
            return safe_error(error)

    @_register_tool()
    def wechat_core_reply_quote(
        body: str, idempotency_key: str, source_server_id: str, target: str
    ) -> dict:
        """A native quote requires independent proof of the exact parent. Plain text cannot substitute."""
        return safe_error(
            NotImplementedError(
                "Native quote replies are unavailable. Do not downgrade a quote to a plain-text send."
            ),
            error_type="NotImplementedError",
        )

    def _operation_result(key: str, *, reconcile: bool = False, confirm: bool = False, refresh: bool = False) -> dict:
        key = key.strip()
        ledger = _get_outbound_ledger(create=False)
        rec = ledger.get(key) if ledger is not None else None
        actor = ((config.wxid if config else "") or "").strip()
        result: dict[str, Any] = {
            "schema": "wechat.core.v1", "status": "not_found", "idempotency_key": key,
            "retry_unknown": False, "state_confirmed_from_local_proof": False,
        }
        if reconcile:
            result["reconciliation"] = {}
        if not ledger or not rec or (rec.get("account_scope") and rec["account_scope"] != account_scope(actor)):
            return result
        if not rec.get("target"):
            raise LedgerUnavailable("This ledger lacks a target for the operation. Check the ledger version.")
        blocked = _enforce_session(_get_privacy_policy(), rec["target"])
        if blocked:
            return blocked
        observation = "not_requested"
        if reconcile and confirm and not rec.get("confirmed_at"):
            _ensure_fresh(refresh)
            blocked = _enforce_session(_get_privacy_policy(), rec["target"])
            if blocked:
                return blocked
            observation = check_history(ledger, rec, reader, actor)
            rec = ledger.get(key) or rec
        elif rec.get("confirmed_at"):
            observation = "already_confirmed"

        evidence = operation_view(rec)
        error = redact_sensitive(rec["last_error"]) if rec.get("last_error") else None
        # Preserve local diagnostics. Never publish helper output, rejection notes or body echoes.
        if error and (
            rec.get("attempt_id") or rec["state"] == "rejected"
            or not rec.get("body") or redact_sensitive(rec["body"]) in error
        ):
            error = evidence["receipt"].get("reason") or rec["state"]
        view = {
            **evidence,
            "idempotency_key": key, "status": rec["state"], "target": rec["target"],
            "last_error": error,
            "created_at": rec.get("created_at"), "updated_at": rec.get("updated_at"),
        }
        result.update(view)
        if rec.get("inference_reason"):
            result.update(inference_reason=rec["inference_reason"], inference_persisted=False)
        result["attempt_history"] = ledger.attempt_history(rec.get("operation_id"))
        if reconcile:
            result["reconciliation"] = {
                "idempotency_key": key, "status": rec["state"], "record": view,
                "observation": observation,
                "state_confirmed_from_local_proof": view["state_confirmed_from_local_proof"],
            }
        return result

    @_register_tool()
    def wechat_core_operation_get(idempotency_key: str) -> dict:
        """Inspect a local operation and its last ten dispatch receipts without sending."""
        return safe(_operation_result, idempotency_key)

    @_register_tool()
    def wechat_core_reconcile(
        idempotency_key: str, refresh: bool = False, confirm: bool = False
    ) -> dict:
        """Optionally corroborate an outbound server ID in local history. Never resend."""
        return safe(_operation_result, idempotency_key, reconcile=True, confirm=confirm, refresh=refresh)

    @_register_tool()
    def wechat_core_queue_control(paused: bool) -> dict:
        """Pause/resume unclaimed Core requests; resuming clears circuit-breaker state."""
        def _impl() -> dict:
            ledger = _get_outbound_ledger(create=True)
            if ledger is None:
                raise RuntimeError("Outbound ledger is unavailable")
            ledger.set_paused(paused)
            qstate = ledger.queue_state()
            return {
                "schema": "wechat.core.v1",
                "paused": qstate["paused"],
                "paused_reason": (
                    redact_sensitive(qstate["paused_reason"])
                    if qstate["paused_reason"]
                    else None
                ),
                "consecutive_failures": qstate["consecutive_failures"],
                "counts": ledger.counts(),
            }
        return safe(_impl)

    # -----------------------------------------------------------------------
    # 10 Legacy Alias Tools (omitted when excluded by core_only / toolsets)
    # -----------------------------------------------------------------------

    if allowed_tools & TOOLSETS["legacy"]:
        @_register_tool()
        def wechat_stats(refresh: bool = False) -> dict:
            """Compatibility alias for local history statistics; refresh is explicit."""
            return wechat_core_stats(refresh=refresh)

        @_register_tool()
        def wechat_chats(
            limit: int = 100, offset: int = 0, refresh: bool = False
        ) -> dict:
            """Compatibility alias for paged sessions, message counts and last activity."""
            return wechat_core_sessions(limit=limit, offset=offset, refresh=refresh)

        @_register_tool()
        def wechat_messages(
            username: str,
            limit: int = 50,
            offset: int = 0,
            since_id: int = 0,
            since: int = 0,
            until: Optional[int] = None,
            cursor: Optional[str] = None,
            refresh: bool = False,
        ) -> dict:
            """Read historical pages. Positive since_id is rejected; use durable events for live incremental reading."""
            if type(since_id) is not int or since_id != 0:
                return safe_error(
                    "Maximum server ID is not an incremental cursor. Use wechat_core_events for configured groups, or a snapshot cursor for historical pages.",
                    error_type="UnsafeLegacyCursor",
                )
            return wechat_core_messages(
                session=username,
                since=since,
                until=until,
                limit=limit,
                cursor=cursor,
                refresh=refresh,
                offset=offset,
            )

        @_register_tool()
        def wechat_search(
            q: str,
            limit: int = 20,
            since: int = 0,
            until: Optional[int] = None,
            cursor: Optional[str] = None,
            refresh: bool = False,
        ) -> dict:
            """Compatibility alias for global literal decoded search; follow next_cursor even on an empty page."""
            return _sync_wechat_core_search_all(
                query=q,
                since=since,
                until=until,
                limit=limit,
                cursor=cursor,
                refresh=refresh,
            )

        @_register_tool()
        def wechat_contacts(
            q: str = "", limit: int = 20, offset: int = 0, refresh: bool = False
        ) -> dict:
            """Compatibility alias for the existing authorized local contact directory."""
            return wechat_core_contacts(
                query=q, limit=limit, refresh=refresh, offset=offset
            )

        @_register_tool()
        def wechat_sync() -> dict:
            """Compatibility alias for explicit existing history synchronization; never sends."""
            return _sync_wechat_core_sync_history()

        @_register_tool()
        def wechat_moments(
            limit: int = 20,
            offset: int = 0,
            user: Optional[str] = None,
            since: int = 0,
            until: Optional[int] = None,
            refresh: bool = False,
            redact: bool = False,
        ) -> dict:
            """Compatibility alias for paged Moments (朋友圈) reading."""
            return wechat_core_moments(
                limit=limit,
                offset=offset,
                user=user,
                since=since,
                until=until,
                refresh=refresh,
                redact=redact,
            )

        @_register_tool()
        def wechat_moments_search(
            query: str,
            limit: int = 20,
            offset: int = 0,
            user: Optional[str] = None,
            refresh: bool = False,
            redact: bool = False,
        ) -> dict:
            """Compatibility alias for Moments (朋友圈) search."""
            return wechat_core_moments_search(
                query=query,
                limit=limit,
                offset=offset,
                user=user,
                refresh=refresh,
                redact=redact,
            )

        @_register_tool()
        def wechat_moments_image_export(
            tid: int,
            media_id: Optional[str] = None,
            quality: str = "full",
            refresh: bool = False,
        ) -> dict:
            """Compatibility alias for Moments photo export."""
            return _sync_wechat_core_moments_image_export(
                tid=tid, media_id=media_id, quality=quality, refresh=refresh
            )

        @_register_tool()
        def wechat_moments_cache_export(
            limit: int = 10, refresh: bool = False
        ) -> dict:
            """Compatibility alias for Moments cache export."""
            return _sync_wechat_core_moments_cache_export(limit=limit, refresh=refresh)

    # Attach event push resource subscription
    def _event_head(group: str) -> dict:
        policy = _get_privacy_policy()
        if policy.is_empty:
            if journal and hasattr(journal, "head"):
                return journal.head(group)
            return {"group": group, "change_token": "token_0", "head_cursor": "0"}
        page = visible_event_page(policy, journal, group, _build_session_meta_index(policy))
        if page.get("excluded"):
            return {"excluded": True}
        cursor = page["head_cursor"]
        return {"head_cursor": cursor, "change_token": f"token_{cursor}"}

    install_event_push(
        server, journal=journal, head_reader=_event_head,
        privacy_active=lambda: not _get_privacy_policy().is_empty,
    )

    # Native MCP Resources & Resource Templates (read-only JSON)
    @server.resource(
        "wechat-core://health",
        name="wechat_health",
        description="Local service health, database availability, capabilities, and queue status",
        mime_type="application/json",
    )
    def resource_health() -> str:
        return json.dumps(wechat_core_health(), ensure_ascii=False)

    @server.resource(
        "wechat-core://dossier/{contact}",
        name="wechat_person_dossier",
        description="Offline pre-meeting person dossier across DMs, groups, Moments, files, recalls, and open loops",
        mime_type="application/json",
    )
    def resource_dossier(contact: str) -> str:
        def _impl() -> dict:
            decoded = unquote(contact)
            policy = _get_privacy_policy()
            meta_index = SessionMetaIndex.empty()
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if is_target_excluded(policy, decoded, meta_index, is_group=False):
                    return {"schema": "wechat.core.v1", "found": False, "excluded": True}
            built = _new_dossier_builder(policy).build(decoded)
            if not policy.is_empty and isinstance(built, dict):
                return filter_dossier_payload(policy, built, meta_index)
            return built
        return json.dumps(
            safe_untrusted(_impl, source_session=unquote(contact), ingest_toxic_flow=True),
            ensure_ascii=False,
        )

    @server.resource(
        "wechat-core://favorites",
        name="wechat_favorites",
        description="Recent parsed WeChat Favorites (links, files, notes, images, locations) without raw keys",
        mime_type="application/json",
    )
    def resource_favorites() -> str:
        def _impl() -> dict:
            return _filter_favorites_response(favorites_reader.list_favorites(limit=50))
        return json.dumps(
            safe_untrusted(_impl, source_session="__favorites__", ingest_toxic_flow=True),
            ensure_ascii=False,
        )

    @server.resource(
        "wechat-core://favorites/search/{query}",
        name="wechat_favorites_search",
        description="Search parsed WeChat Favorites by keyword",
        mime_type="application/json",
    )
    def resource_favorites_search(query: str) -> str:
        def _impl() -> dict:
            return _filter_favorites_response(
                favorites_reader.search_favorites(unquote(query), limit=30)
            )
        return json.dumps(
            safe_untrusted(_impl, source_session="__favorites__", ingest_toxic_flow=True),
            ensure_ascii=False,
        )

    @server.resource(
        "wechat-core://index/stats",
        name="wechat_multimodal_index_stats",
        description="Counts and status of the private FTS5 multimodal index (Favorites, Chats, OCR, Voice)",
        mime_type="application/json",
    )
    def resource_index_stats() -> str:
        def _impl() -> dict:
            policy = _get_privacy_policy()
            return scoped_index_stats(policy, multimodal_index, _build_session_meta_index(policy))
        return json.dumps(safe(_impl), ensure_ascii=False)

    def _build_open_loops_digest(days: int = 14) -> str:
        def _impl() -> str:
            _ensure_fresh(False)
            policy = _get_privacy_policy()
            eff_days = max(1, min(int(days), 90))
            tracker = OpenLoopsTracker(
                reader,
                self_wxid=config.wxid if config else None,
            )
            scanned = tracker.scan(
                days=eff_days,
                limit=30,
                include_groups=True,
                privacy_policy=policy,
            )
            rendered = format_open_loops_markdown(scanned)
            return sanitize_untrusted_text(rendered) if resolved_spotlighting else rendered

        res = safe(_impl)
        if isinstance(res, dict):
            return json.dumps(res, ensure_ascii=False)
        return str(res)

    @server.resource(
        "wechat-core://open-loops",
        name="wechat_open_loops",
        description="Pending 14-day DM unanswered questions, unaddressed group @mentions, and open commitments",
        mime_type="text/markdown",
    )
    def resource_open_loops() -> str:
        return _build_open_loops_digest(14)

    @server.resource(
        "wechat-core://open-loops/{days}",
        name="wechat_open_loops_window",
        description="Open loops across authorized chats for a custom lookback window in days (1-90)",
        mime_type="text/markdown",
    )
    def resource_open_loops_window(days: str) -> str:
        try:
            parsed_days = int(str(days).strip())
        except ValueError:
            parsed_days = 14
        return _build_open_loops_digest(parsed_days)

    # Native MCP Prompts
    @server.prompt(
        name="open_loops_triage",
        description="Prioritize unanswered DMs, group @mentions, and open commitments without auto-sending",
    )
    def prompt_open_loops_triage(days: int = 14) -> str:
        eff_days = max(1, min(int(days), 90))
        digest = _build_open_loops_digest(eff_days)
        return (
            f"Review the {eff_days}-day open loops below. Cross-check urgent items with "
            "`wechat_core_unread` and `wechat_core_dossier` if additional context is needed, "
            "prioritize what needs a response first, and draft suggested replies ONLY for the user "
            "to approve (do NOT send anything automatically).\n\n"
            f"{digest}"
        )
    @server.prompt(
        name="pre_meeting_brief",
        description="Assemble a concise pre-meeting briefing from a contact's offline WeChat dossier",
    )
    def prompt_pre_meeting_brief(contact: str, days: int = 90) -> str:
        policy = _get_privacy_policy()
        meta_index = _build_session_meta_index(policy) if not policy.is_empty else SessionMetaIndex.empty()
        if not policy.is_empty and is_target_excluded(
            policy, contact, meta_index, is_group=False
        ):
            return "Contact is excluded by privacy policy."
        dossier = safe(_new_dossier_builder(policy).build, contact, days=days)
        if dossier.get("schema") == "wechat.core.error.v1":
            return f"Could not build dossier for '{contact}': {dossier.get('message', '')}"
        if not policy.is_empty and isinstance(dossier, dict):
            dossier = filter_dossier_payload(policy, dossier, meta_index)
            if dossier.get("excluded"):
                return "Contact is excluded by privacy policy."
        md = format_dossier_markdown(dossier)
        if resolved_spotlighting:
            md = sanitize_untrusted_text(md)
        return (
            "Summarize key context, open questions, commitments, shared files, and recent group interactions "
            "before a meeting with this contact. Cite timestamps/evidence strictly from the dossier below.\n\n"
            f"{md}"
        )

    @server.prompt(
        name="search_multimodal_recall",
        description="Answer a question using chat messages, Favorites, image OCR, and voice transcripts",
    )
    def prompt_search_multimodal_recall(query: str) -> str:
        bundle = _sync_wechat_core_search_all(query=query, limit=15, include_index=True)
        return (
            f"Answer the user's recall query '{query}' strictly from the local WeChat matches below "
            "(chat messages, multimodal FTS5 index hits, and saved Favorites).\n\n"
            f"```json\n{json.dumps(bundle, ensure_ascii=False, indent=2)}\n```"
        )

    @server.prompt(
        name="group_digest",
        description="Summarize recent messages, key topics, and recalls from a WeChat group chat",
    )
    def prompt_group_digest(group: str, limit: int = 50) -> str:
        def _build() -> str:
            target = group
            group_name = group
            matched_chat: Optional[Mapping[str, Any]] = None
            chats = _list_all_chats()
            group_low = group.strip().lower()

            # Prefer exact username match across ALL chats (group or DM), then group display match, then any display match.
            for chat in chats:
                uname = str(chat.get("username") or "").strip()
                if uname and uname == group:
                    matched_chat = chat
                    target = uname
                    group_name = str(chat.get("display_name") or "") or uname
                    break
            if matched_chat is None and group_low:
                for prefer_room in (True, False):
                    for chat in chats:
                        uname = str(chat.get("username") or "").strip()
                        dname = str(chat.get("display_name") or "").strip()
                        is_room = bool(chat.get("is_group")) or uname.lower().endswith(
                            ("@chatroom", "@im.chatroom")
                        )
                        if prefer_room and not is_room:
                            continue
                        if group_low in dname.lower():
                            matched_chat = chat
                            target = uname or group
                            group_name = dname or target
                            break
                    if matched_chat is not None:
                        break

            policy = _get_privacy_policy()
            meta_index: Optional[SessionMetaIndex] = None
            if not policy.is_empty:
                meta_index = _build_session_meta_index(policy)
                if matched_chat is None:
                    meta_matches = resolve_meta_matches_by_name(group, meta_index)
                    if meta_matches:
                        for m in meta_matches:
                            m_uname = str(m.get("username") or "")
                            m_is_group = bool(m.get("is_group")) or m_uname.lower().endswith(
                                ("@chatroom", "@im.chatroom")
                            )
                            if is_session_excluded(
                                policy,
                                m_uname,
                                meta_index,
                                extra_display=group_name,
                                is_group=m_is_group,
                            ):
                                return "Session is excluded by privacy policy."
                        chosen = meta_matches[0]
                        target = str(chosen.get("username") or group)
                        group_name = str(chosen.get("display_name") or "") or target
                        resolved_is_group: Optional[bool] = bool(chosen.get("is_group")) or target.lower().endswith(
                            ("@chatroom", "@im.chatroom")
                        )
                    else:
                        if is_session_excluded(
                            policy, target, meta_index, extra_display=group_name, is_group=False
                        ) or is_session_excluded(
                            policy, target, meta_index, extra_display=group_name, is_group=True
                        ):
                            return "Session is excluded by privacy policy."
                        resolved_is_group = target.lower().endswith(("@chatroom", "@im.chatroom"))
                else:
                    resolved_is_group = bool(matched_chat.get("is_group")) or target.lower().endswith(
                        ("@chatroom", "@im.chatroom")
                    )

                if is_session_excluded(
                    policy,
                    target,
                    meta_index,
                    extra_display=group_name,
                    is_group=resolved_is_group,
                ):
                    return (
                        "Group is excluded by privacy policy."
                        if resolved_is_group
                        else "Session is excluded by privacy policy."
                    )

            probe = reader.get_messages(target, limit=1, offset=0)
            total = int(probe.get("total") or 0)
            offset = max(0, total - max(1, min(int(limit), 200)))
            msgs = reader.get_messages(target, limit=limit, offset=offset).get("messages", [])
            if not policy.is_empty and meta_index is not None:
                msgs = policy.filter_messages(
                    msgs,
                    meta_index.meta_map,
                    name_index=meta_index.name_index,
                )
            lines = [f"# Group Digest Context: {sanitize_untrusted_text(group_name) if resolved_spotlighting else group_name} (`{target}`)", ""]
            for m in msgs:
                raw_sender = str(m.get('sender') or '')
                raw_content = str(m.get('content') or '')[:240]
                if resolved_spotlighting:
                    raw_sender = sanitize_untrusted_text(raw_sender)
                    raw_content = sanitize_untrusted_text(raw_content)
                lines.append(f"- [{m.get('time') or m.get('create_time')}] {raw_sender}: {raw_content}")
            return (
                "Produce a structured digest (topics, decisions, action items, open questions) "
                "strictly from the recent group messages below.\n\n" + "\n".join(lines)
            )
        try:
            return _build()
        except Exception as exc:
            err = safe_error(exc)
            return f"Could not gather group digest for '{group}': {err.get('message', '')}"

    # Attach TOOL_REQUIRED and sync execution helper
    active_tool_required = {
        k: v for k, v in TOOL_REQUIRED.items() if k in allowed_tools
    }
    for name in list(sync_handlers):
        if name not in active_tool_required:
            del sync_handlers[name]
    server.TOOL_REQUIRED = active_tool_required
    server.read_only = resolved_read_only
    server.allowed_tools = allowed_tools

    def call_tool_sync(
        name: str, arguments: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Synchronously execute tool with parameter validation and safe error envelopes."""
        arguments = arguments or {}
        if name not in active_tool_required:
            return safe_error(f"Unknown tool: {name}", error_type="ToolNotFound")

        # Validate required arguments
        required = active_tool_required[name]
        for req in required:
            if req not in arguments:
                return safe_error(
                    f"Missing required argument: {req}", error_type="ValidationError"
                )

        handler = sync_handlers.get(name)
        if handler is None:
            return safe_error(f"Tool not registered: {name}", error_type="ToolNotFound")

        try:
            return handler(**arguments)
        except Exception as e:
            return safe_error(e)

    server.call_tool_sync = call_tool_sync

    return server

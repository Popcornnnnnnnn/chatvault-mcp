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

"""FastAPI REST query service hosted on port 8300 for local background intake scripts."""
from __future__ import annotations

import contextlib
from ipaddress import ip_address
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.datastructures import Headers
from starlette.responses import Response

from chatvault_mcp import __version__
from chatvault_mcp.config import Config, get_user_home, load_config
from chatvault_mcp.env import get_env
from chatvault_mcp.crypto.sync import SyncManager
from chatvault_mcp.db.dossier import DossierBuilder
from chatvault_mcp.db.embeddings import build_embedding_client
from chatvault_mcp.db.favorites import FavoritesReader
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.multimodal_index import MultimodalIndex
from chatvault_mcp.db.open_loops import OpenLoopsTracker
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.relationships import RelationshipAnalyzer
from chatvault_mcp.db.shards import SnapshotUnstable
from chatvault_mcp.db.threads import is_noise_message, reconstruct_threads
from chatvault_mcp.privacy import PrivacyPolicy, redact_sensitive
from chatvault_mcp.privacy_scope import (
    excluded_search_sessions,
    PolicyProvider,
    PrivacyMetadataError,
    SessionMetaIndex,
    filter_dossier_payload,
    filter_favorite,
    filter_paged_items,
    filter_recall,
    filter_session,
    filter_transform_paged_items,
    filter_index_hit,
    scoped_history_stats,
    scoped_index_stats,
    is_session_excluded,
    is_target_excluded,
)
from chatvault_mcp.private_files import open_private_input, private_output
from chatvault_mcp.watcher.recall import RecallArchive, _safe_int
from chatvault_mcp.watcher.recall_merge import (
    collect_known_usernames,
    compute_page_window_bounds,
    filter_recall_dict,
    load_recalls_readonly,
    merge_recalls_inline,
)

logger = logging.getLogger("chatvault_mcp.api.server")
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


def _parse_loopback_authority(host: str) -> Optional[Tuple[str, int]]:
    """Parse a loopback HTTP Host authority into canonical (host_part, port), defaulting port to 80."""
    val = str(host or "").strip()
    if not val or any(ch in val for ch in ("/", "?", "#", "@", " ", "\t", "\r", "\n")):
        return None
    low = val.lower()
    if low.startswith("["):
        close = low.find("]")
        if close < 0:
            return None
        ip_text = low[1:close]
        rest = low[close + 1 :]
        try:
            ip_obj = ip_address(ip_text)
        except ValueError:
            return None
        if ip_obj.version != 6 or not ip_obj.is_loopback:
            return None
        host_part = f"[{ip_obj.compressed}]"
    else:
        if ":" in low:
            host_part, port_str = low.rsplit(":", 1)
            rest = f":{port_str}"
        else:
            host_part, rest = low, ""
        if host_part != "localhost":
            try:
                ip_obj = ip_address(host_part)
            except ValueError:
                return None
            if ip_obj.version != 4 or not ip_obj.is_loopback:
                return None
            host_part = ip_obj.compressed

    if not rest:
        return host_part, 80
    if not rest.startswith(":"):
        return None
    port_text = rest[1:]
    if not re.fullmatch(r"[1-9]\d{0,4}", port_text):
        return None
    port_num = int(port_text)
    if not (1 <= port_num <= 65535):
        return None
    return host_part, port_num


def expand_loopback_hosts(hosts: Sequence[str]) -> frozenset[str]:
    """Expand loopback authorities with default port (:80) and localhost aliases; ignore non-loopback."""
    expanded: set[str] = set()
    for raw in hosts:
        parsed = _parse_loopback_authority(raw)
        if parsed is None:
            continue
        host_part, port_num = parsed
        bases = [host_part]
        if host_part in ("127.0.0.1", "[::1]"):
            bases.append("localhost")
        for base in bases:
            expanded.add(f"{base}:{port_num}")
            if port_num == 80:
                expanded.add(base)
    return frozenset(expanded)


def loopback_allowed_hosts(bind_host: str, port: int) -> Tuple[str, ...]:
    """Return allowed Host header values for a bound loopback host and HTTP port."""
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"Invalid HTTP port: {port}")
    host_str = str(bind_host or "").strip()
    authority = f"[{host_str}]:{int(port)}" if ":" in host_str and not host_str.startswith("[") else f"{host_str}:{int(port)}"
    allowed = expand_loopback_hosts([authority])
    if not allowed:
        raise ValueError(f"Non-loopback HTTP host rejected: {bind_host!r}")
    return tuple(sorted(allowed))


def _is_loopback_authority(host: str) -> bool:
    return _parse_loopback_authority(host) is not None


def _is_loopback_origin(origin: str) -> bool:
    low = origin.lower()
    if not low.startswith("http://"):
        return False
    authority = origin[7:]
    return _is_loopback_authority(authority)


class _LoopbackGuardMiddleware:
    """Enforce Host/Origin DNS-rebinding guards and Cache-Control: no-store on all HTTP responses."""

    def __init__(self, app: Any, *, allowed_hosts: Optional[Sequence[str]] = None) -> None:
        self.app = app
        self._allowed_hosts: Optional[frozenset[str]] = (
            expand_loopback_hosts(allowed_hosts)
            if allowed_hosts is not None
            else None
        )
        self._allowed_origins: Optional[frozenset[str]] = (
            frozenset(f"http://{h}" for h in self._allowed_hosts)
            if self._allowed_hosts is not None
            else None
        )

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        client = scope.get("client")
        client_host = client[0] if isinstance(client, (tuple, list)) and client else None
        if len(hosts) != 1:
            await Response(status_code=421, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return
        host_val = hosts[0].strip()
        host_low = host_val.lower()
        if self._allowed_hosts is not None:
            host_ok = host_low in self._allowed_hosts
        else:
            host_ok = _is_loopback_authority(host_val) or (
                host_low == "testserver" and client_host == "testclient"
            )
        if not host_ok:
            await Response(status_code=421, headers={"Cache-Control": "no-store"})(scope, receive, send)
            return

        origins = headers.getlist("origin")
        if origins:
            if len(origins) != 1:
                await Response(status_code=403, headers={"Cache-Control": "no-store"})(scope, receive, send)
                return
            origin_val = origins[0].strip()
            if self._allowed_origins is not None:
                origin_ok = origin_val.lower() in self._allowed_origins
            else:
                origin_ok = _is_loopback_origin(origin_val)
            if not origin_ok:
                await Response(status_code=403, headers={"Cache-Control": "no-store"})(scope, receive, send)
                return

        async def _send_with_no_store(message: Any) -> None:
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                if not any(k.lower() == b"cache-control" for k, _ in hdrs):
                    hdrs.append((b"cache-control", b"no-store"))
                message = {**message, "headers": hdrs}
            await send(message)

        await self.app(scope, receive, _send_with_no_store)


def load_api_token(path: Path) -> str:
    """Create a stable local credential on first use and load it thereafter."""
    try:
        with open_private_input(path, require_owner=True) as file:
            token = file.read(128).strip()
    except FileNotFoundError:
        try:
            with private_output(path, "w", replace=False) as file:
                file.write(secrets.token_urlsafe(32) + "\n")
        except FileExistsError:
            pass  # Another process started the REST API first.
        with open_private_input(path, require_owner=True) as file:
            token = file.read(128).strip()

    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ValueError("Invalid REST API token file")
    return token


def create_api_app(
    config: Optional[Config] = None,
    reader: Optional[HistoryReader] = None,
    *,
    api_token: str | None = None,
    allowed_hosts: Optional[Sequence[str]] = None,
) -> FastAPI:
    """Create the authenticated REST query service."""

    if reader is None:
        if config is None:
            try:
                config = load_config()
                reader = HistoryReader(config.decrypted_dir)
            except Exception as e:
                logger.warning("Could not load config for HistoryReader: %s", redact_sensitive(str(e)))
                reader = HistoryReader(Path("decrypted"))
        else:
            reader = HistoryReader(config.decrypted_dir)

    if api_token is None:
        default_runtime = get_user_home() / ".local/share/chatvault-mcp/runtime"
        runtime_dir = config.runtime_dir if config else Path(
            get_env("CHATVAULT_RUNTIME_DIR") or default_runtime
        ).expanduser()
        api_token = load_api_token(runtime_dir / "api-token")
    if not isinstance(api_token, str) or not api_token.strip():
        raise ValueError("A non-empty REST API token is required")

    expected = api_token.encode("utf-8")
    bearer = HTTPBearer(auto_error=False)
    sync_lock = threading.Lock()
    sync_manager = SyncManager(config) if config is not None else None

    def require_token(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> None:
        if credentials is None or not secrets.compare_digest(
            credentials.credentials.encode("utf-8"), expected
        ):
            raise HTTPException(
                status_code=401,
                detail="A valid REST API bearer token is required",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            shards = getattr(reader, "shards", None)
            close_fn = getattr(shards, "close", None)
            if callable(close_fn):
                close_fn()

    app = FastAPI(
        title="WeChat MCP REST Service",
        version=__version__,
        dependencies=[Depends(require_token)],
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(_LoopbackGuardMiddleware, allowed_hosts=allowed_hosts)

    base_data_dir = Path(
        getattr(reader, "db_dir", None) or (config.decrypted_dir if config else "decrypted")
    )
    favorites_reader = FavoritesReader(base_data_dir, reader=reader)
    multimodal_index = MultimodalIndex(base_data_dir)
    try:
        moments_reader = MomentsReader(
            base_data_dir,
            container_dir=config.wechat_base_dir if config else None,
            account_id=config.wxid if config else None,
            image_aes_key=config.image_aes_key if config else None,
            image_xor_key=config.image_xor_key if config else None,
            keys_file=config.keys_file if config else None,
        )
    except Exception:
        moments_reader = None
    recall_path = (
        config.recall_archive_path
        if config is not None and config.recall_archive_path is not None
        else (base_data_dir / "recall-archive.sqlite")
    )
    def _get_recall_archive() -> Optional[RecallArchive]:
        if recall_path.is_file() and not recall_path.is_symlink():
            try:
                return RecallArchive(
                    base_data_dir,
                    archive_path=recall_path,
                    reader=reader,
                    create_if_missing=False,
                )
            except Exception:
                return None
        return None

    policy_provider = PolicyProvider(config)

    @app.exception_handler(PrivacyMetadataError)
    async def _handle_privacy_metadata_error(_request: Any, exc: PrivacyMetadataError) -> JSONResponse:
        logger.warning("Privacy metadata unavailable (fail-closed): %s", redact_sensitive(str(exc)))
        return JSONResponse(
            status_code=503,
            content={"detail": "Privacy metadata unavailable; request blocked fail-closed."},
        )

    @app.exception_handler(SnapshotUnstable)
    async def _handle_unstable_snapshot(_request: Request, exc: SnapshotUnstable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)}, headers={"Retry-After": "1"})

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.warning(
            "Unhandled REST API error (%s): %s",
            type(exc).__name__,
            redact_sensitive(str(exc)),
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )

    def _new_dossier_builder(policy: PrivacyPolicy) -> DossierBuilder:
        return DossierBuilder(
            reader,
            moments_reader=moments_reader,
            recall_archive=_get_recall_archive(),
            favorites_reader=favorites_reader,
            self_wxid=config.wxid if config else None,
            privacy_policy=policy,
        )

    @app.get("/api/stats")
    def get_stats() -> Dict[str, Any]:
        """Aggregate statistics across chats, messages, and contacts."""
        policy = policy_provider.get()
        if not policy.is_empty:
            return scoped_history_stats(policy, reader)
        try:
            return reader.get_stats()
        except SnapshotUnstable:
            raise
        except (FileNotFoundError, Exception) as e:
            logger.debug("Stats fallback on empty storage: %s", e)
            return {
                "chats": 0,
                "messages": 0,
                "contacts": 0,
                "from": 0,
                "to": int(time.time()),
                "shard_count": 0,
            }

    @app.get("/api/chats")
    def get_chats(
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0, le=_INT64_MAX),
        q: str = Query(""),
        is_group: Optional[bool] = Query(None),
        unread_only: bool = Query(False),
        since_time: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
    ) -> List[Dict[str, Any]]:
        """List active chat sessions sorted by last_timestamp descending."""
        policy = policy_provider.get()
        chat_kw: Dict[str, Any] = {}
        if q and policy.is_empty:
            chat_kw["query"] = q
        if is_group is not None:
            chat_kw["is_group"] = is_group
        if unread_only:
            chat_kw["unread_only"] = True
        if since_time is not None:
            chat_kw["since_time"] = since_time
        if policy.is_empty:
            return reader.list_chats(limit=limit, offset=offset, **chat_kw)

        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        paged = filter_transform_paged_items(
            lambda lim, off: reader.list_chats(limit=lim, offset=off, **chat_kw),
            lambda sess: filter_session(
                policy, sess, meta_index, q, require_visible_preview=unread_only or since_time is not None
            ),
            limit=limit,
            offset=offset,
            max_batch=1000,
        )
        return paged.items

    @app.get("/api/sessions/resolve")
    def resolve_session_endpoint(
        q: str = Query(..., min_length=1),
        limit: int = Query(10, ge=1, le=100),
    ) -> Dict[str, Any]:
        """Resolve a fuzzy name, remark, alias, or wxid into ranked session candidates."""
        policy = policy_provider.get()
        res = reader.resolve_session(q, limit=min(100, limit * 3 if not policy.is_empty else limit))
        if policy.is_empty or not isinstance(res, dict):
            return res
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        cands = [
            dict(c)
            for c in (res.get("candidates") or [])
            if isinstance(c, Mapping)
            and not is_session_excluded(
                policy,
                str(c.get("username") or c.get("session") or ""),
                meta_index,
                extra_display=str(c.get("display_name") or ""),
                extra_remark=str(c.get("remark") or ""),
                extra_nick=str(c.get("nick_name") or ""),
                extra_alias=str(c.get("alias") or ""),
                extra_tags=c.get("tags"),
                is_group=c.get("is_group") if isinstance(c.get("is_group"), bool) else None,
            )
        ][:limit]
        out = dict(res)
        out["candidates"] = cands
        out["found"] = bool(cands)
        out["ambiguous"] = len(cands) > 1
        out["session"] = cands[0].get("username") if cands else None
        out["display_name"] = cands[0].get("display_name") if cands else None
        out["is_group"] = bool(cands[0].get("is_group")) if cands else False
        return out

    @app.get("/api/chats/{username}/messages")
    def get_chat_messages(
        username: str,
        limit: int = Query(100, ge=_INT64_MIN, le=_INT64_MAX),
        offset: int = Query(0, ge=_INT64_MIN, le=_INT64_MAX),
        since_id: int = Query(0, ge=_INT64_MIN, le=_INT64_MAX),
        type_: Optional[int] = Query(None, alias="type", ge=_INT64_MIN, le=_INT64_MAX),
        since_time: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
        until_time: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
        order: str = Query("asc", pattern="^(asc|desc)$"),
        latest: bool = Query(False),
        compact: bool = Query(False),
        sender: Optional[str] = Query(None),
        include_recalls: bool = Query(True),
        exclude_noise: bool = Query(False),
    ) -> Dict[str, Any]:
        """Paged conversation message retrieval with optional since_id, type, and noise filters."""
        # Enforce memory bounds
        limit = max(1, min(limit, 1000))
        offset = max(0, offset)
        policy = policy_provider.get()
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        if not policy.is_empty and (
            is_target_excluded(policy, username, meta_index)
            or (sender and is_target_excluded(policy, sender, meta_index, is_group=False))
        ):
            excl_resp: Dict[str, Any] = {
                "session": username,
                "count": 0,
                "total": 0,
                "messages": [],
                "excluded": True,
            }
            if exclude_noise:
                excl_resp["exclude_noise"] = True
                excl_resp["filtered_count"] = 0
                excl_resp["filtered_noise_count"] = 0
            return excl_resp

        base_kw: Dict[str, Any] = {
            "username": username,
            "since_time": since_time,
            "since_id": since_id,
            "type_": type_,
        }
        if until_time is not None:
            base_kw["until_time"] = until_time
        if order != "asc":
            base_kw["order"] = order
        if latest:
            base_kw["latest"] = True
        if compact:
            base_kw["compact"] = True
        if sender is not None:
            base_kw["sender"] = sender

        filtered_noise_count = 0
        if not exclude_noise and policy.is_empty:
            msg_kw = dict(base_kw, limit=limit, offset=offset)
            res = reader.get_messages(**msg_kw)
            if not isinstance(res, dict) or not isinstance(res.get("messages"), list):
                return res
            messages = list(res["messages"])
            raw_total = int(res.get("total", len(messages)))
            has_more = (
                (raw_total > len(messages))
                if latest
                else ((offset + len(messages)) < raw_total)
            )
            changed = False
        else:
            def _fetch_rest_page(lim: int, off: int) -> List[Dict[str, Any]]:
                page_res = reader.get_messages(limit=lim, offset=off, **base_kw)
                return list(page_res.get("messages") or []) if isinstance(page_res, dict) else []

            def _transform_rest_no_count(m: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if not policy.is_empty:
                    fm = policy.filter_message(
                        m,
                        session_meta_map=meta_index.meta_map,
                        _name_index=meta_index.name_index,
                    )
                    if fm is None:
                        return None
                else:
                    fm = dict(m)
                if exclude_noise and is_noise_message(fm):
                    return None
                return fm

            visible_seen = 0
            trailing_noise_count = 0
            count_start = 0 if latest else offset
            count_end = count_start + limit

            def _transform_rest_counting(m: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                nonlocal visible_seen, filtered_noise_count, trailing_noise_count
                if not policy.is_empty:
                    fm = policy.filter_message(
                        m,
                        session_meta_map=meta_index.meta_map,
                        _name_index=meta_index.name_index,
                    )
                    if fm is None:
                        return None
                else:
                    fm = dict(m)
                if exclude_noise and is_noise_message(fm):
                    if count_start <= visible_seen < count_end:
                        filtered_noise_count += 1
                    elif visible_seen == count_end:
                        trailing_noise_count += 1
                    return None
                visible_seen += 1
                return fm

            if latest:
                desc_kw = {k: v for k, v in base_kw.items() if k not in ("latest", "order")}
                desc_kw["order"] = "desc"

                def _fetch_rest_desc(lim: int, off: int) -> List[Dict[str, Any]]:
                    page_res = reader.get_messages(limit=lim, offset=off, **desc_kw)
                    return (
                        list(page_res.get("messages") or [])
                        if isinstance(page_res, dict)
                        else []
                    )

                paged = filter_transform_paged_items(
                    _fetch_rest_desc,
                    _transform_rest_counting,
                    limit=limit,
                    offset=0,
                    max_batch=1000,
                )
                messages = list(reversed(paged.items)) if order == "asc" else paged.items
                has_more = paged.has_more
                if not has_more:
                    filtered_noise_count += trailing_noise_count
                visible_total = len(messages)
            else:
                paged = filter_transform_paged_items(
                    _fetch_rest_page,
                    _transform_rest_counting,
                    limit=limit,
                    offset=offset,
                    max_batch=1000,
                )
                messages = paged.items
                has_more = paged.has_more
                if not has_more:
                    filtered_noise_count += trailing_noise_count
                visible_total = offset + len(messages)

            max_sid = max(
                [since_id] + [_safe_int(m.get("server_id"), 0) for m in messages]
            )
            res = {
                "messages": messages,
                "count": len(messages),
                "total": visible_total,
                "offset": offset,
                "limit": limit,
                "has_more": has_more,
                "next_since_id": max_sid,
                "username": username,
            }
            if exclude_noise:
                res["exclude_noise"] = True
                res["filtered_count"] = filtered_noise_count
                res["filtered_noise_count"] = filtered_noise_count
            changed = True

        if include_recalls and recall_path.is_file() and not recall_path.is_symlink():
            recalls = load_recalls_readonly(
                recall_path,
                session=username,
                since_time=since_time,
                until_time=until_time,
            )
            if since_id > 0:
                recalls = [r for r in recalls if r.server_id > since_id]
            if recalls:
                prev_tail_ts: Optional[int] = None
                if not latest and offset > 0:
                    if not exclude_noise and policy.is_empty:
                        prev_res = reader.get_messages(limit=1, offset=offset - 1, **base_kw)
                        prev_msgs = (
                            list(prev_res.get("messages") or [])
                            if isinstance(prev_res, dict)
                            else []
                        )
                    else:
                        prev_paged = filter_transform_paged_items(
                            _fetch_rest_page,
                            _transform_rest_no_count,
                            limit=1,
                            offset=offset - 1,
                            max_batch=1000,
                        )
                        prev_msgs = prev_paged.items
                    if prev_msgs:
                        pts = _safe_int(
                            prev_msgs[0].get("create_time") or prev_msgs[0].get("ts"), 0
                        )
                        if pts > 0:
                            prev_tail_ts = pts
                window_bounds = compute_page_window_bounds(
                    messages,
                    order=order,
                    offset=offset,
                    has_more=has_more,
                    latest=latest,
                    prev_page_tail_ts=prev_tail_ts,
                )
                messages = merge_recalls_inline(
                    messages,
                    recalls,
                    session=username,
                    order=order,
                    compact=compact,
                    since_time=since_time,
                    until_time=until_time,
                    window_bounds=window_bounds,
                    sender=sender,
                    type_=type_,
                    filter_message_fn=(
                        None
                        if policy.is_empty
                        else lambda m: policy.filter_message(
                            m, session_meta_map=meta_index.meta_map, _name_index=meta_index.name_index
                        )
                    ),
                    reader=reader,
                    known_usernames=collect_known_usernames(reader, meta_index.meta_map),
                )
                if not policy.is_empty:
                    messages = policy.filter_messages(
                        messages, session_meta_map=meta_index.meta_map
                    )
                changed = True

        if changed:
            out = dict(res)
            out["messages"] = messages
            out["count"] = len(messages)
            if "total" in out and isinstance(out["total"], int) and len(messages) > out["total"]:
                out["total"] = len(messages)
            return out
        return res

    @app.get("/api/chats/{username}/threads")
    def get_chat_threads(
        username: str,
        since: int = Query(0, ge=0, le=_INT64_MAX),
        until: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
        limit: int = Query(20, ge=1, le=200),
        max_messages: int = Query(500, ge=1, le=5000),
        time_gap_seconds: int = Query(300, ge=0, le=86400),
        exclude_noise: bool = Query(False),
        include_acks: bool = Query(True),
        max_messages_per_thread: int = Query(20, ge=1, le=200),
        max_snippet_chars: int = Query(240, ge=40, le=2000),
        min_messages: int = Query(1, ge=1, le=100),
        sort_by: str = Query("recency", pattern="^(recency|activity)$"),
    ) -> Dict[str, Any]:
        """Reconstruct deterministic group reply threads (<refermsg> + time-gap) with privacy filtering."""
        policy = policy_provider.get()
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        if not policy.is_empty and is_target_excluded(policy, username, meta_index):
            return {
                "schema": "wechat.core.v1",
                "session": username,
                "threads": [],
                "thread_count": 0,
                "total_threads": 0,
                "has_more": False,
                "scanned_messages": 0,
                "kept_messages": 0,
                "filtered_noise_count": 0,
                "filtered_count": 0,
                "exclude_noise": bool(exclude_noise),
                "time_gap_seconds": time_gap_seconds,
                "sort_by": sort_by,
                "window_truncated": False,
                "excluded": True,
            }

        fetch_kw: Dict[str, Any] = {
            "since_time": since or None,
            "order": "desc",
            "compact": True,
        }
        if until is not None:
            fetch_kw["until_time"] = until

        visible_messages: List[Dict[str, Any]] = []
        window_truncated = False
        scan_offset = 0
        batch_size = min(1000, max(max_messages, 200))
        for _ in range(25):
            page_res = reader.get_messages(
                username, limit=batch_size, offset=scan_offset, **fetch_kw
            )
            raw_batch = list(page_res.get("messages") or []) if isinstance(page_res, dict) else []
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
                if len(visible_messages) > max_messages:
                    window_truncated = True
                    break
            if window_truncated:
                visible_messages = visible_messages[:max_messages]
                break
            if len(raw_batch) < batch_size:
                break
            scan_offset += len(raw_batch)

        visible_messages.reverse()
        built = reconstruct_threads(
            visible_messages,
            session=username,
            exclude_noise=exclude_noise,
            include_acks=include_acks,
            time_gap_seconds=time_gap_seconds,
            limit=limit,
            max_messages_per_thread=max_messages_per_thread,
            max_snippet_chars=max_snippet_chars,
            min_messages=min_messages,
            sort_by=sort_by,
        )
        built["window_truncated"] = window_truncated
        return {"schema": "wechat.core.v1", **built}

    @app.get("/api/chats/{username}/context")
    def get_chat_context(
        username: str,
        server_id: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
        around_time: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
        before: int = Query(10, ge=0, le=100),
        after: int = Query(10, ge=0, le=100),
        compact: bool = Query(True),
        include_recalls: bool = Query(True),
    ) -> Dict[str, Any]:
        """Fetch chronological messages around an anchor server_id or timestamp."""
        if server_id is None and around_time is None:
            raise HTTPException(
                status_code=422, detail="Provide either server_id or around_time"
            )
        policy = policy_provider.get()
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        if not policy.is_empty and is_target_excluded(policy, username, meta_index):
            return {"session": username, "messages": [], "excluded": True}
        res = reader.get_context(
            username,
            server_id=server_id,
            around_time=around_time,
            before=before,
            after=after,
            compact=compact,
        )
        if not isinstance(res, dict) or not isinstance(res.get("messages"), list):
            return res

        messages = list(res["messages"])
        changed = False
        if include_recalls and recall_path.is_file() and not recall_path.is_symlink():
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
                    recall_path,
                    session=username,
                    since_time=ctx_bounds[0],
                    until_time=ctx_bounds[1],
                )
                if recalls:
                    messages = merge_recalls_inline(
                        messages,
                        recalls,
                        session=username,
                        order="asc",
                        compact=compact,
                        window_bounds=ctx_bounds,
                        filter_message_fn=(
                            None
                            if policy.is_empty
                            else lambda m: policy.filter_message(
                                m, session_meta_map=meta_index.meta_map, _name_index=meta_index.name_index
                            )
                        ),
                        reader=reader,
                        known_usernames=collect_known_usernames(reader, meta_index.meta_map),
                    )
                    changed = True

        if not policy.is_empty:
            messages = policy.filter_messages(messages, session_meta_map=meta_index.meta_map)
            changed = True

        if changed:
            out = dict(res)
            if messages and not out.get("found") and around_time is not None:
                out["found"] = True
            anchor_index: Optional[int] = None
            for idx, msg in enumerate(messages):
                if isinstance(msg, Mapping) and (
                    msg.get("is_anchor") is True
                    or (
                        out.get("anchor_server_id") is not None
                        and msg.get("server_id") == out.get("anchor_server_id")
                    )
                ):
                    anchor_index = idx
                    break
            out["messages"] = messages
            out["count"] = len(messages)
            out["anchor_index"] = anchor_index
            if anchor_index is not None:
                out["before_count"] = anchor_index
                out["after_count"] = len(messages) - anchor_index - 1
            elif not policy.is_empty:
                out["before_count"] = 0
                out["after_count"] = 0
                if server_id is not None:
                    out["found"] = False
            return out
        return res

    @app.get("/api/contacts")
    def get_contacts(
        q: str = "",
        limit: int = Query(50, ge=1, le=1000),
        offset: int = Query(0, ge=0, le=_INT64_MAX),
    ) -> List[Dict[str, Any]]:
        """Search local contact directory filtered by nickname, remark, or alias."""
        policy = policy_provider.get()
        if policy.is_empty:
            return reader.list_contacts(query=q, limit=limit, offset=offset)
        meta_index = SessionMetaIndex.build(reader, include_chats=False, policy=policy)
        paged = filter_paged_items(
            lambda lim, off: reader.list_contacts(query=q, limit=lim, offset=off),
            lambda c: not is_session_excluded(
                policy,
                str(c.get("username") or "").strip(),
                meta_index,
                extra_display=str(c.get("remark") or c.get("nick_name") or c.get("username") or ""),
                extra_remark=str(c.get("remark") or ""),
                extra_nick=str(c.get("nick_name") or ""),
                extra_alias=str(c.get("alias") or ""),
                extra_tags=c.get("tags"),
            ),
            limit=limit,
            offset=offset,
            max_batch=1000,
        )
        return paged.items

    @app.get("/api/search")
    def search_endpoint(
        q: str = Query(..., min_length=1),
        limit: int = Query(50, ge=1, le=1000),
        session: Optional[str] = Query(None),
        since_time: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
        until_time: Optional[int] = Query(None, ge=_INT64_MIN, le=_INT64_MAX),
        offset: int = Query(0, ge=0, le=_INT64_MAX),
        type_: Optional[int] = Query(None, alias="type", ge=_INT64_MIN, le=_INT64_MAX),
        sender: Optional[str] = Query(None),
        compact: bool = Query(False),
    ) -> List[Dict[str, Any]]:
        """Global message content search across conversation tables."""
        policy = policy_provider.get()
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        if not policy.is_empty:
            if session and is_target_excluded(policy, session, meta_index):
                return []
            if sender and is_target_excluded(policy, sender, meta_index, is_group=False):
                return []

        base_kw: Dict[str, Any] = {"query": q}
        if session is not None:
            base_kw["session"] = session
        if since_time is not None:
            base_kw["since_time"] = since_time
        if until_time is not None:
            base_kw["until_time"] = until_time
        if type_ is not None:
            base_kw["type_"] = type_
        if sender is not None:
            base_kw["sender"] = sender
        if compact:
            base_kw["compact"] = True

        if policy.is_empty:
            call_kw = dict(base_kw, limit=limit)
            if offset > 0:
                call_kw["offset"] = offset
            return reader.search_messages(**call_kw)

        if session is None and isinstance(reader, HistoryReader):
            base_kw["excluded_sessions"] = excluded_search_sessions(policy, meta_index)

        def _fetch_search(lim: int, off: int) -> List[Dict[str, Any]]:
            try:
                return list(reader.search_messages(limit=lim, offset=off, **base_kw))
            except TypeError:
                if off > 0:
                    return []
                return list(reader.search_messages(limit=lim, **base_kw))

        paged = filter_transform_paged_items(
            _fetch_search,
            lambda msg: policy.filter_message(
                msg,
                session_meta_map=meta_index.meta_map,
                _name_index=meta_index.name_index,
                query=q,
            ),
            limit=limit,
            offset=offset,
            max_batch=1000,
        )
        return paged.items

    @app.get("/api/dossier/{contact}")
    def dossier_endpoint(
        contact: str,
        days: int = Query(90, ge=0, le=3650),
        max_messages: int = Query(100, ge=1, le=500),
    ) -> Dict[str, Any]:
        """Build an offline pre-meeting person dossier for a contact."""
        policy = policy_provider.get()
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        if not policy.is_empty and is_target_excluded(policy, contact, meta_index, is_group=False):
            return {"schema": "wechat.core.v1", "found": False, "excluded": True}
        built = _new_dossier_builder(policy).build(contact, days=days, max_messages=max_messages)
        if policy.is_empty or not isinstance(built, dict):
            return built
        return filter_dossier_payload(policy, built, meta_index)

    @app.get("/api/relationships")
    def relationships_endpoint(
        tag: Optional[str] = Query(None),
        dormant_days: Optional[int] = Query(None, ge=1, le=36500),
        min_messages: int = Query(0, ge=0, le=1000000),
        sort_by: str = Query("recency", pattern="^(recency|volume|dormant|shared_groups)$"),
        limit: int = Query(50, ge=1, le=500),
        between: Optional[List[str]] = Query(None),
        redact: bool = Query(False),
    ) -> Dict[str, Any]:
        """Compute local contact relationship graph and personal CRM signals."""
        parsed_between: Optional[List[str]] = None
        if between is not None:
            expanded: List[str] = []
            for item in between:
                for part in str(item).split(","):
                    cleaned = part.strip()
                    if cleaned:
                        expanded.append(cleaned)
            if len(expanded) != 2:
                raise HTTPException(
                    status_code=422,
                    detail="`between` must provide exactly two non-empty contact identifiers",
                )
            parsed_between = expanded

        policy = policy_provider.get()
        analyzer = RelationshipAnalyzer(
            reader,
            self_wxid=config.wxid if config else None,
            privacy_policy=policy,
        )
        try:
            return analyzer.analyze(
                tag=tag,
                dormant_days=dormant_days,
                min_messages=min_messages,
                sort_by=sort_by,
                limit=limit,
                between=parsed_between,
                redact=redact,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=redact_sensitive(str(exc))) from exc

    @app.get("/api/favorites")
    def favorites_endpoint(
        q: Optional[str] = Query(None),
        limit: int = Query(20, ge=1, le=500),
        offset: int = Query(0, ge=0, le=_INT64_MAX),
        fav_type: Optional[str] = Query(None, alias="type"),
        tag: Optional[str] = Query(None),
    ) -> Dict[str, Any]:
        """List or search parsed WeChat Favorites from decrypted favorite.db."""
        policy = policy_provider.get()
        if policy.is_empty:
            if q and q.strip():
                res = favorites_reader.search_favorites(
                    q, limit=limit, offset=offset, type_filter=fav_type, tag=tag
                )
            else:
                res = favorites_reader.list_favorites(
                    limit=limit, offset=offset, type_filter=fav_type, tag=tag
                )
            if isinstance(res, dict) and isinstance(res.get("favorites"), list):
                from chatvault_mcp.db.favorites import strip_internal_favorite_fields

                res = dict(res)
                res["favorites"] = [
                    strip_internal_favorite_fields(dict(fav))
                    if isinstance(fav, Mapping)
                    else fav
                    for fav in res["favorites"]
                ]
            return res

        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        available, all_items = favorites_reader.query_all(
            query=(q or ""), type_filter=fav_type, tag=tag
        )
        visible = [
            cleaned
            for fav in all_items
            if (cleaned := filter_favorite(policy, fav, meta_index, query=q)) is not None
        ]
        total_visible = len(visible)
        page = visible[offset : offset + limit]
        out: Dict[str, Any] = {
            "schema": "wechat.core.v1",
            "available": available,
            "favorites": page,
            "total": total_visible,
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(page)) < total_visible,
            "freshness": int(time.time()),
        }
        if q and q.strip():
            out["query"] = q
        return out

    @app.get("/api/index/stats")
    def index_stats_endpoint() -> Dict[str, Any]:
        """Return status and counts of the private FTS5 multimodal index."""
        policy = policy_provider.get()
        return scoped_index_stats(policy, multimodal_index, SessionMetaIndex.build(reader, policy=policy))

    @app.get("/api/index/search")
    def index_search_endpoint(
        q: str = Query(..., min_length=1),
        kind: Optional[str] = Query(None),
        session: Optional[str] = Query(None),
        mode: str = Query("lexical", pattern="^(lexical|semantic|hybrid)$"),
        limit: int = Query(20, ge=1, le=200),
        offset: int = Query(0, ge=0, le=_INT64_MAX),
    ) -> Dict[str, Any]:
        """Search Favorites, OCR images, voice transcripts, and files in lexical, semantic, or hybrid mode."""
        policy = policy_provider.get()
        embed_client = build_embedding_client(config) if mode != "lexical" else None
        if policy.is_empty:
            if mode == "lexical":
                return multimodal_index.search(
                    q, kind=kind, session=session, limit=limit, offset=offset
                )
            return multimodal_index.search_hybrid(
                q,
                client=embed_client,
                mode=mode,
                kind=kind,
                session=session,
                limit=limit,
                offset=offset,
            )

        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        if session and is_target_excluded(policy, session, meta_index):
            return {
                "schema": "wechat.core.v1",
                "available": multimodal_index.exists(),
                "mode": mode,
                "query": q,
                "results": [],
                "total": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
                "excluded": True,
            }

        envelope_box: Dict[str, Any] = {}

        def _fetch_idx(lim: int, off: int) -> List[Dict[str, Any]]:
            if mode == "lexical":
                raw = multimodal_index.search(
                    q, kind=kind, session=session, limit=lim, offset=off
                )
            else:
                raw = multimodal_index.search_hybrid(
                    q,
                    client=embed_client,
                    mode=mode,
                    kind=kind,
                    session=session,
                    limit=lim,
                    offset=off,
                )
            if isinstance(raw, Mapping):
                if not envelope_box:
                    envelope_box.update(raw)
                return list(raw.get("results") or [])
            return []

        paged = filter_transform_paged_items(
            _fetch_idx,
            lambda hit: filter_index_hit(
                policy, hit, meta_index, q, favorites_reader=favorites_reader
            ),
            limit=limit,
            offset=offset,
            max_batch=200,
            count_total=True,
        )
        out = dict(envelope_box) if envelope_box else {
            "schema": "wechat.core.v1",
            "available": multimodal_index.exists(),
            "mode": mode,
            "query": q,
        }
        out["results"] = paged.items
        out["total"] = paged.total
        out["offset"] = offset
        out["limit"] = limit
        out["has_more"] = paged.has_more
        return out

    @app.get("/api/open-loops")
    def open_loops_endpoint(
        days: int = Query(14, ge=1, le=90),
        limit: int = Query(20, ge=1, le=100),
        include_groups: bool = Query(True),
        session: Optional[str] = Query(None),
    ) -> Dict[str, Any]:
        """Return cross-session unanswered DM questions, group @mentions, and open commitments."""
        policy = policy_provider.get()
        tracker = OpenLoopsTracker(reader, self_wxid=config.wxid if config else None)
        return tracker.scan(
            days=days,
            limit=limit,
            include_groups=include_groups,
            privacy_policy=policy,
            session_filter=session,
        )

    @app.get("/api/unread")
    def unread_endpoint(
        limit: int = Query(20, ge=1, le=100),
        preview_messages: int = Query(2, ge=0, le=5),
        compact: bool = Query(True),
    ) -> Dict[str, Any]:
        """List unread authorized sessions with bounded recent message previews."""
        policy = policy_provider.get()
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        raw_unread = reader.list_chats(limit=500, unread_only=True)
        if policy.is_empty:
            visible_unread = list(raw_unread)
        else:
            visible_unread = [
                policy.sanitize_session(
                    sess,
                    session_meta_map=meta_index.meta_map,
                    _name_index=meta_index.name_index,
                )
                for sess in raw_unread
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
            ]
        sessions_out: List[Dict[str, Any]] = []
        for sess in visible_unread[:limit]:
            entry = dict(sess)
            uname = str(entry.get("username") or "").strip()
            recent: List[Dict[str, Any]] = []
            if preview_messages > 0 and uname:
                try:
                    msg_res = reader.get_messages(
                        uname,
                        limit=preview_messages,
                        latest=True,
                        compact=compact,
                    )
                    raw_msgs = list(msg_res.get("messages", []) or [])
                    recent = (
                        policy.filter_messages(raw_msgs, session_meta_map=meta_index.meta_map)
                        if not policy.is_empty
                        else raw_msgs
                    )
                except SnapshotUnstable:
                    raise
                except Exception:
                    recent = []
            entry["recent_messages"] = recent
            sessions_out.append(entry)
        return {
            "schema": "wechat.core.v1",
            "unread_session_count": len(visible_unread),
            "total_unread_messages": sum(
                int(s.get("unread_count") or 0) for s in visible_unread
            ),
            "sessions": sessions_out,
        }

    @app.get("/api/recalls")
    def recalls_endpoint(
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0, le=_INT64_MAX),
        chatroom: Optional[str] = Query(None),
        session: Optional[str] = Query(None),
        since: int = Query(0, ge=0, le=_INT64_MAX),
    ) -> Dict[str, Any]:
        """List archived recalled messages cleanly without auto-creating archive DB."""
        chat_filter = chatroom or session
        policy = policy_provider.get()
        meta_index = SessionMetaIndex.build(reader, include_chats=True, policy=policy)
        if chat_filter and not policy.is_empty and is_target_excluded(
            policy, chat_filter, meta_index
        ):
            return {
                "schema": "wechat.core.v1",
                "available": True,
                "recalls": [],
                "total": 0,
                "limit": limit,
                "offset": offset,
                "has_more": False,
                "excluded": True,
            }
        arch = _get_recall_archive()
        if arch is None:
            return {
                "schema": "wechat.core.v1",
                "available": False,
                "recalls": [],
                "total": 0,
                "limit": limit,
                "offset": offset,
                "has_more": False,
            }
        since_arg = since if since > 0 else None
        if policy.is_empty:
            raw_recalls = arch.list_recalls(
                limit=limit,
                chatroom=chat_filter,
                since=since_arg,
                offset=offset,
                compact=True,
            )
            return {
                "schema": "wechat.core.v1",
                "available": True,
                "recalls": raw_recalls,
                "total": len(raw_recalls),
                "limit": limit,
                "offset": offset,
            }

        known_u = collect_known_usernames(reader, meta_index.meta_map)
        db_cache: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
        paged = filter_transform_paged_items(
            lambda lim, off: arch.list_recalls(
                limit=lim,
                chatroom=chat_filter,
                since=since_arg,
                offset=off,
                compact=True,
            ),
            lambda rec: filter_recall_dict(
                rec,
                reader=reader,
                policy=policy,
                meta_index=meta_index,
                known_usernames=known_u,
                db_cache=db_cache,
            ),
            limit=limit,
            offset=offset,
            max_batch=1000,
            count_total=True,
        )
        return {
            "schema": "wechat.core.v1",
            "available": True,
            "recalls": paged.items,
            "total": paged.total,
            "limit": limit,
            "offset": offset,
            "has_more": paged.has_more,
        }

    @app.post("/api/sync")
    def post_sync() -> Dict[str, Any]:
        """Trigger database sync and return execution summary."""
        with sync_lock:
            logs = []
            summary = None
            if sync_manager is not None:
                try:
                    summary = sync_manager.sync_all()
                    logs = [f"Synced {summary.synced}/{summary.total} databases"]
                except Exception as e:
                    safe_err = redact_sensitive(str(e))
                    logger.error("Sync error: %s", safe_err)
                    logs.append(f"Sync error: {safe_err}")

            reader.refresh()
            return {
                "status": "sync_completed",
                "timestamp": int(time.time()),
                "log": logs,
                "source_busy": getattr(summary, "source_busy", 0),
                "using_previous_snapshot": getattr(summary, "using_previous_snapshot", 0),
            }

    return app

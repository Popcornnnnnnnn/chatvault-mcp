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

"""Registry-driven privacy exit regression suite over synthetic canary data.

Verifies:
1. Registry completeness: every MCP tool (core, legacy, connection), resource,
   resource template, prompt, REST API route, CLI command, social method/tool,
   export format, and trigger action is explicitly registered; any unregistered
   new exit fails the suite.
2. Baseline visibility: every synthetic canary token is confirmed readable from
   its corresponding exit(s) when no hide list is configured.
3. Hidden-mode privacy enforcement & search-oracle equivalence across all exits,
   including exports, triggers/webhooks, logs, and error envelopes.
4. Leaks found in 0.9.0 stay closed.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Set, Tuple
from unittest.mock import patch
from urllib.parse import quote
import zipfile

import click
from click.testing import CliRunner
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main as cli_main
from chatvault_mcp.companion.manager import ConnectionManager
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.mcp.connection import Snapshot, create_connection_server
from chatvault_mcp.mcp.errors import safe_error
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.mcp.social import install_social
from chatvault_mcp.media_jobs.model import Login
from chatvault_mcp.media_jobs.source import Sources
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.reports.exporters import (
    export_jsonl,
    export_obsidian_markdown,
    export_offline_html_transcript,
    export_safe_csv,
)
from chatvault_mcp.reports.obsidian_sync import sync_obsidian_vault
from chatvault_mcp.social.api import methods as social_methods
from chatvault_mcp.social.archive import Archives, Selection
from chatvault_mcp.social.scope import Access
from chatvault_mcp.voice.queries import list_call_records
from chatvault_mcp.watcher.triggers import (
    VALID_TRIGGER_ACTIONS,
    TriggerRule,
    WatchTriggerEngine,
)
from tests.conftest import TEST_API_TOKEN, authenticated_api_client
from tests.fixtures.companion import (
    _build_synthetic_posix_companion,
    patch_posix_executable_path,
)
from tests.fixtures.privacy_corpus import (
    CANARY_SPECS,
    CANARY_TOKENS,
    HIDDEN_GROUP,
    HIDDEN_MEMBER,
    HIDDEN_REPLY_USER,
    HIDDEN_TAG_NAME,
    HIDDEN_TAG_USER,
    HIDDEN_USER,
    NONEXISTENT_QUERY,
    PLACEHOLDER_GROUP,
    SELF_WXID,
    VISIBLE_DM_TEXT,
    VISIBLE_GROUP,
    VISIBLE_GRP_TEXT,
    VISIBLE_REQUEST_TEXT,
    VISIBLE_SIGNUP_TEXT,
    VISIBLE_USER,
    PrivacyCorpus,
    build_privacy_corpus,
    build_registered_profile,
    find_leaked_markers,
    serialize_result,
)

# ---------------------------------------------------------------------------
# Explicit Exit Registries (adding an unregistered exit fails Section A)
# ---------------------------------------------------------------------------

COVERED_MCP_TOOLS: Set[str] = {
    # Core read (13)
    "wechat_core_health",
    "wechat_core_sessions",
    "wechat_core_stats",
    "wechat_core_contacts",
    "wechat_core_group_members",
    "wechat_core_resolve_session",
    "wechat_core_messages",
    "wechat_core_threads",
    "wechat_core_context",
    "wechat_core_unread",
    "wechat_core_dossier",
    "wechat_core_relationships",
    "wechat_core_timeline",
    # Search (3)
    "wechat_core_search",
    "wechat_core_search_all",
    "wechat_core_imported_search",
    # Favorites (1)
    "wechat_core_favorites",
    # Moments
    "wechat_core_moments",
    "wechat_core_moments_search",
    "wechat_core_moments_interactions",
    "wechat_core_moments_image_export",
    "wechat_core_moments_cache_export",
    # Group signups and friend requests
    "wechat_core_solitaires",
    "wechat_core_friend_requests",
    # Recalls (2)
    "wechat_core_recalls",
    "wechat_core_recall_stats",
    # Media (8)
    "wechat_core_media_status",
    "wechat_core_media_inbox",
    "wechat_core_download_original",
    "wechat_core_media_operation",
    "wechat_core_media_retention",
    "wechat_core_media_export",
    "wechat_core_audio_derive",
    "wechat_core_image_derive",
    # Admin read-safe (2)
    "wechat_core_events",
    "wechat_core_refresh",
    # Outbound read-safe / non-sending (3)
    "wechat_core_operation_get",
    "wechat_core_reconcile",
    "wechat_core_reply_quote",
    # Legacy aliases (9)
    "wechat_stats",
    "wechat_chats",
    "wechat_messages",
    "wechat_search",
    "wechat_contacts",
    "wechat_moments",
    "wechat_moments_search",
    "wechat_moments_image_export",
    "wechat_moments_cache_export",
}

NON_READ_MCP_TOOLS: Dict[str, str] = {
    "wechat_core_send_text": "outbound send mutation (never send messages in privacy tests)",
    "wechat_core_queue_control": "outbound queue state mutation",
    "wechat_core_sync_history": "live WeChat database decryption sync",
    "wechat_sync": "legacy alias for live WeChat database decryption sync",
    "wechat_core_import_zip": "write/import mutation (imported DB tested via wechat_core_imported_search)",
}

COVERED_CONNECTION_MCP_TOOLS: Set[str] = {
    "wechat_core_health",
    "wechat_core_instances",
    "wechat_core_resolve_session",
    "wechat_core_resolve_instance",
    "wechat_core_sessions",
    "wechat_core_message_count",
    "wechat_core_messages",
    "wechat_core_context",
    "wechat_core_search",
    "wechat_core_media_status",
    "wechat_core_events",
}

COVERED_MCP_STATIC_RESOURCES: Set[str] = {
    "wechat-core://health",
    "wechat-core://favorites",
    "wechat-core://index/stats",
    "wechat-core://open-loops",
    # Dynamic event push resources bound to journal groups:
    f"wechat-core://events/{quote(VISIBLE_GROUP, safe='')}",
    f"wechat-core://events/{quote(HIDDEN_GROUP, safe='')}",
}

COVERED_MCP_RESOURCE_TEMPLATES: Set[str] = {
    "wechat-core://dossier/{contact}",
    "wechat-core://favorites/search/{query}",
    "wechat-core://open-loops/{days}",
}

COVERED_MCP_PROMPTS: Set[str] = {
    "group_digest",
    "open_loops_triage",
    "pre_meeting_brief",
    "search_multimodal_recall",
}

COVERED_API_ROUTES: Set[Tuple[str, str]] = {
    ("GET", "/api/stats"),
    ("GET", "/api/chats"),
    ("GET", "/api/sessions/resolve"),
    ("GET", "/api/chats/{username}/messages"),
    ("GET", "/api/chats/{username}/threads"),
    ("GET", "/api/chats/{username}/context"),
    ("GET", "/api/contacts"),
    ("GET", "/api/search"),
    ("GET", "/api/dossier/{contact}"),
    ("GET", "/api/relationships"),
    ("GET", "/api/favorites"),
    ("GET", "/api/index/stats"),
    ("GET", "/api/index/search"),
    ("GET", "/api/open-loops"),
    ("GET", "/api/unread"),
    ("GET", "/api/recalls"),
}

NON_READ_API_ROUTES: Dict[Tuple[str, str], str] = {
    ("POST", "/api/sync"): "live WeChat sync trigger",
    ("GET", "/api/group-join/state"): "opt-in group-join configuration and outcomes outside the chat corpus",
}

COVERED_SOCIAL_METHODS: Set[str] = {
    "search",
    "profile",
    "tags",
    "group",
    "shared",
    "timeline",
    "post",
    "favorites",
    "note",
    "attachment",
    "archive",
    "archive_read",
}

COVERED_CLI_READ_COMMANDS: Set[str] = {
    "archive export",
    "calls",
    "context",
    "crm",
    "doctor",
    "dossier",
    "export csv",
    "export html",
    "export jsonl",
    "export obsidian",
    "favorites",
    "find",
    "graph",
    "group-digest",
    "index",
    "info",
    "open-loops",
    "report daily",
    "report favorites",
    "report portrait",
    "report style",
    "resolve",
    "threads",
    "timeline",
    "triage",
    "triggers check",
    "workflow evaluate",
}

NON_READ_CLI_COMMANDS: Dict[str, str] = {
    "api": "long-running HTTP server",
    "archive verify": "verifies an already-exported archive directory without reading account databases",
    "call-assistant": "live virtual-audio call assistant",
    "call-control approve": "approve a simulated call in an explicit sandbox",
    "call-control mcp": "synthetic call sandbox stdio server",
    "call-control preview": "queue a synthetic call without account access",
    "call-control status": "read a synthetic attempt receipt only",
    "companion client-config": "client config snippet generator",
    "companion desk": "desktop companion RPC admin",
    "companion desktop": "macOS desktop window launcher",
    "companion init": "profile initialization",
    "companion init-demo": "synthetic profile initialization",
    "companion init-desktop": "desktop store initialization",
    "companion init-media": "media store initialization",
    "companion init-session-source": "session counts source binding",
    "companion media-job": "stdin media-job admin",
    "companion policy": "profile policy mutation",
    "companion register": "stdin registration publisher",
    "companion rotate-token": "token rotation mutation",
    "companion session-counts": "live sync session-counts helper",
    "companion social": "stdin social RPC (covered directly via social API & MCP social tools)",
    "companion status": "companion status check",
    "companion visible-sessions": "live visible-sessions helper",
    "companion window-status": "live macOS window observer",
    "daemon install": "macOS LaunchAgent installer",
    "daemon status": "LaunchAgent status check",
    "daemon task": "Windows logon task manager",
    "daemon uninstall": "macOS LaunchAgent uninstaller",
    "decrypt": "raw SQLCipher file decryptor",
    "demo": "demo sandbox management",
    "e2e-sync demo": "disposable synthetic delta exchange",
    "e2e-sync diff": "read-only preview of snapshot push file counts",
    "e2e-sync init": "encrypted snapshot vault initialization",
    "e2e-sync pull": "restore authenticated files to a new directory",
    "e2e-sync push": "encrypt an explicit static export tree",
    "e2e-sync status": "compare authenticated snapshot versions",
    "group-join check": "opt-in group-join scanner and desktop adapter dispatch",
    "group-join state": "opt-in group-join state summary",
    "import-zip": "write/import mutation (imported archive tested via MCP imported_search)",
    "keys": "key extraction/management",
    "maintenance about": "static version metadata",
    "maintenance cache": "release/OCR cache listing",
    "maintenance clear": "cache deletion mutation",
    "maintenance diagnose": "component diagnostics",
    "maintenance isolation": "config file permission comparison",
    "maintenance preview": "cache preview",
    "maintenance updates": "update cache reader",
    "mcp": "long-running MCP stdio/HTTP server",
    "recall": "anti-recall watcher daemon/scan",
    "reply": "auto-reply pipeline runner",
    "send": "outbound send (forbidden in privacy tests)",
    "send-queue approve": "outbound send approval",
    "send-queue bind": "outbound queue bind",
    "send-queue bridge-approvals": "live bridge approvals query",
    "send-queue bridge-approve": "live bridge approval mutation",
    "send-queue bridge-reject": "live bridge rejection mutation",
    "send-queue bridge-status": "live bridge status check",
    "send-queue ilink-approve": "live iLink sender approval",
    "send-queue ilink-reject": "live iLink sender rejection",
    "send-queue ilink-senders": "live iLink sender list",
    "send-queue list": "outbound approval queue list",
    "send-queue pause": "outbound queue pause mutation",
    "send-queue reject": "outbound queue reject mutation",
    "send-queue resume": "outbound queue resume mutation",
    "send-queue review": "interactive outbound review",
    "send-queue status": "outbound queue status",
    "serve": "long-running unified API+MCP server",
    "setup": "onboarding wizard",
    "sync": "live WeChat DB sync",
    "upgrade": "package upgrade check",
    "vision": "local OCR or metadata-only preview of explicit JSONL files, no archive access (see test_vision_cli)",
    "workflow approve": "local workflow decision",
    "workflow compensate": "local compensation preview from an applied ledger record",
    "workflow dry-run": "local workflow export preview",
    "workflow execute": "approved local workflow export",
    "workflow list": "local workflow ledger list",
    "workflow reject": "local workflow decision",
    "workflow review": "read-only local workflow review view",
    "workflow show": "local workflow ledger detail",
}

COVERED_EXPORT_FORMATS: Set[str] = {
    "html",
    "markdown",
    "zip",
    "obsidian",
    "csv",
    "jsonl",
    "report_daily",
    "report_favorites",
    "report_portrait",
    "report_style",
}

COVERED_TRIGGER_ACTIONS: Set[str] = {"notify", "webhook", "archive_file", "log"}

LOGIN = Login(instance="synth-alpha", generation=1)


# ---------------------------------------------------------------------------
# Helpers & Module-Scoped Fixtures (fast, < 1s corpus build, temp HOME)
# ---------------------------------------------------------------------------


def _walk_cli_leaves(cmd: click.Command, prefix: str = "") -> Set[str]:
    out: Set[str] = set()
    if isinstance(cmd, click.Group):
        for name, sub in sorted(cmd.commands.items()):
            out.update(_walk_cli_leaves(sub, f"{prefix} {name}".strip()))
    else:
        out.add(prefix)
    return out


def _unpack_fastmcp_result(res: Any) -> Any:
    """Decode FastMCP call_tool TextContent list into parsed JSON/text."""
    if isinstance(res, list) and res and hasattr(res[0], "text"):
        txt = "\n".join(getattr(item, "text", str(item)) for item in res)
        try:
            return json.loads(txt)
        except json.JSONDecodeError:
            return txt
    return res


def _strip_echoed_fields(obj: Any, echoed_values: Iterable[str]) -> str:
    """Serialize *obj* while scrubbing exact request-echo fields whose value matches caller input."""
    echoed = set(echoed_values)

    def _clean(node: Any) -> Any:
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                if k in ("query", "session", "group", "recipient", "contact") and isinstance(v, str) and v in echoed:
                    continue
                out[k] = _clean(v)
            return out
        if isinstance(node, list):
            return [_clean(item) for item in node]
        return node

    return serialize_result(_clean(obj))


def _assert_no_leaks(
    payload: Any,
    *,
    label: str,
    echoed_inputs: Tuple[str, ...] = (),
) -> None:
    text = _strip_echoed_fields(payload, echoed_inputs) if echoed_inputs else serialize_result(payload)
    leaks = find_leaked_markers(text)
    assert not leaks, f"Privacy leak in {label}: {leaks}"


def _assert_search_oracle_equal(
    hidden_res: Mapping[str, Any],
    nonexistent_res: Mapping[str, Any],
    *,
    label: str,
    list_keys: Tuple[str, ...] = ("results", "messages", "posts", "favorites", "sessions", "contacts", "items"),
    count_keys: Tuple[str, ...] = ("total", "count", "matches", "has_more"),
) -> None:
    for lk in list_keys:
        if lk in hidden_res or lk in nonexistent_res:
            assert len(hidden_res.get(lk) or []) == len(nonexistent_res.get(lk) or []), (
                f"Search oracle list-length mismatch on {label}.{lk}: "
                f"hidden={len(hidden_res.get(lk) or [])} vs nonexistent={len(nonexistent_res.get(lk) or [])}"
            )
    for ck in count_keys:
        if ck in hidden_res or ck in nonexistent_res:
            assert hidden_res.get(ck) == nonexistent_res.get(ck), (
                f"Search oracle {ck} mismatch on {label}: "
                f"hidden={hidden_res.get(ck)!r} vs nonexistent={nonexistent_res.get(ck)!r}"
            )


@pytest.fixture(scope="module")
def env_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("privacy_exits")


@pytest.fixture(scope="module")
def corpus(env_root: Path) -> PrivacyCorpus:
    mp = pytest.MonkeyPatch()
    for key in tuple(os.environ):
        if key.startswith(("CHATVAULT_", "WECHAT_")):
            mp.delenv(key, raising=False)
    mp.setenv("HOME", str(env_root))
    mp.setenv("CHATVAULT_MCP_AUTO_SYNC", "0")
    patch_posix_executable_path(mp)
    built = build_privacy_corpus(env_root / "corpus")
    mp.setattr(MomentsReader, "_container_root", lambda self: built.container_dir)
    yield built
    mp.undo()


@pytest.fixture(scope="module")
def reader(corpus: PrivacyCorpus):
    with HistoryReader(corpus.decrypted_dir) as r:
        yield r


@pytest.fixture(scope="module")
def baseline_mcp(corpus: PrivacyCorpus, reader: HistoryReader):
    return create_mcp_server(
        config=corpus.baseline_config,
        reader=reader,
        journal=corpus.journal,
        recall_archive=corpus.recall_archive,
        core_only=False,
        toolsets="all",
        spotlighting=False,
    )


@pytest.fixture(scope="module")
def hidden_mcp(corpus: PrivacyCorpus, reader: HistoryReader):
    return create_mcp_server(
        config=corpus.hidden_config,
        reader=reader,
        journal=corpus.journal,
        recall_archive=corpus.recall_archive,
        core_only=False,
        toolsets="all",
        spotlighting=False,
    )


@pytest.fixture(scope="module")
def hidden_api_client(corpus: PrivacyCorpus, reader: HistoryReader):
    app = create_api_app(config=corpus.hidden_config, reader=reader, api_token=TEST_API_TOKEN)
    with authenticated_api_client(app) as client:
        yield app, client


@pytest.fixture(scope="module")
def baseline_api_client(corpus: PrivacyCorpus, reader: HistoryReader):
    app = create_api_app(config=corpus.baseline_config, reader=reader, api_token=TEST_API_TOKEN)
    with authenticated_api_client(app) as client:
        yield app, client


@pytest.fixture(scope="module")
def companion_env(corpus: PrivacyCorpus, env_root: Path):
    if os.name != "posix":
        pytest.skip("Connection/Social profile requires POSIX permissions")
    comp = _build_synthetic_posix_companion(env_root / "companion")
    prof = build_registered_profile(corpus, env_root / "profile")
    return prof, comp


# ===========================================================================
# SECTION A: Dynamic Registry Completeness Guards
# ===========================================================================


def test_registry_completeness_mcp_tools(hidden_mcp):
    tools = asyncio.run(hidden_mcp.list_tools())
    live_names = {t.name for t in tools}
    registered = COVERED_MCP_TOOLS | set(NON_READ_MCP_TOOLS)
    unregistered = sorted(live_names - registered)
    stale = sorted(registered - live_names)
    assert not unregistered, f"Unregistered MCP tools found (add privacy test!): {unregistered}"
    assert not stale, f"Stale MCP tools in registry: {stale}"


def test_registry_completeness_mcp_resources_and_prompts(baseline_mcp):
    resources = asyncio.run(baseline_mcp.list_resources())
    templates = asyncio.run(baseline_mcp.list_resource_templates())
    prompts = asyncio.run(baseline_mcp.list_prompts())

    live_res = {str(r.uri) for r in resources}
    live_tpl = {t.uriTemplate for t in templates}
    live_prm = {p.name for p in prompts}

    assert live_res == COVERED_MCP_STATIC_RESOURCES, f"MCP static resource drift: {live_res ^ COVERED_MCP_STATIC_RESOURCES}"
    assert live_tpl == COVERED_MCP_RESOURCE_TEMPLATES, f"MCP template drift: {live_tpl ^ COVERED_MCP_RESOURCE_TEMPLATES}"
    assert live_prm == COVERED_MCP_PROMPTS, f"MCP prompt drift: {live_prm ^ COVERED_MCP_PROMPTS}"


def test_registry_completeness_connection_and_social_tools(companion_env):
    prof, comp = companion_env
    with closing(ConnectionManager(prof, comp)) as mgr, closing(Snapshot(prof)) as snap:
        csrv = create_connection_server(mgr, snap, message_tools=True)
        conn_names = {t.name for t in asyncio.run(csrv.list_tools())}
        assert conn_names == COVERED_CONNECTION_MCP_TOOLS, (
            f"Connection MCP tool drift: {conn_names ^ COVERED_CONNECTION_MCP_TOOLS}"
        )

        access = Access(Sources(mgr, snap), sandbox=False)
        live_social_methods = set(social_methods(access).keys())
        assert live_social_methods == COVERED_SOCIAL_METHODS, (
            f"Social method drift: {live_social_methods ^ COVERED_SOCIAL_METHODS}"
        )
        install_social(csrv, access)
        after_names = {t.name for t in asyncio.run(csrv.list_tools())}
        social_tool_names = after_names - conn_names
        expected_social_tools = {f"wechat_social_{m}" for m in COVERED_SOCIAL_METHODS}
        assert social_tool_names == expected_social_tools, (
            f"Installed social MCP tool drift: {social_tool_names ^ expected_social_tools}"
        )


def test_registry_completeness_http_api_routes(hidden_api_client):
    app, _ = hidden_api_client
    live_routes: Set[Tuple[str, str]] = set()
    for route in app.routes:
        if hasattr(route, "methods") and route.methods:
            for method in route.methods:
                if method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                    live_routes.add((method, route.path))
    registered = COVERED_API_ROUTES | set(NON_READ_API_ROUTES)
    unregistered = sorted(live_routes - registered)
    stale = sorted(registered - live_routes)
    assert not unregistered, f"Unregistered HTTP API routes found: {unregistered}"
    assert not stale, f"Stale HTTP API routes in registry: {stale}"


def test_registry_completeness_cli_commands():
    live_cmds = _walk_cli_leaves(cli_main)
    registered = COVERED_CLI_READ_COMMANDS | set(NON_READ_CLI_COMMANDS)
    unregistered = sorted(live_cmds - registered)
    stale = sorted(registered - live_cmds)
    assert not unregistered, f"Unregistered CLI commands found: {unregistered}"
    assert not stale, f"Stale CLI commands in registry: {stale}"


def test_registry_completeness_triggers_and_exports():
    assert set(VALID_TRIGGER_ACTIONS) == COVERED_TRIGGER_ACTIONS
    assert {"html", "markdown", "zip", "obsidian"} <= COVERED_EXPORT_FORMATS


# ===========================================================================
# SECTION B: Baseline Positive-Visibility Verification (Requirement 4)
# ===========================================================================


def test_baseline_all_canaries_readable_without_hide_list(
    corpus: PrivacyCorpus,
    reader: HistoryReader,
    baseline_mcp,
    companion_env,
):
    """Confirm every single canary token is readable from its real exit when no hide list is set."""
    blobs: Dict[str, str] = {}

    # 1. MCP tools
    mcp_calls = [
        ("contacts", "wechat_core_contacts", {"limit": 100}),
        ("sessions", "wechat_core_sessions", {"limit": 100}),
        ("dm_huser", "wechat_core_messages", {"session": HIDDEN_USER, "limit": 50}),
        ("dm_htag", "wechat_core_messages", {"session": HIDDEN_TAG_USER, "limit": 50}),
        ("grp_vis_raw", "wechat_core_messages", {"session": VISIBLE_GROUP, "limit": 50, "compact": False}),
        ("grp_vis_cmp", "wechat_core_messages", {"session": VISIBLE_GROUP, "limit": 50, "compact": True}),
        ("grp_hid", "wechat_core_messages", {"session": HIDDEN_GROUP, "limit": 50}),
        ("recalls", "wechat_core_recalls", {"limit": 50}),
        ("favorites", "wechat_core_favorites", {"limit": 50}),
        ("moments", "wechat_core_moments", {"limit": 50}),
        ("signups", "wechat_core_solitaires", {"limit": 50}),
        ("friend_requests", "wechat_core_friend_requests", {"limit": 50}),
        ("group_members", "wechat_core_group_members", {"group": VISIBLE_GROUP, "limit": 50}),
        ("imported", "wechat_core_imported_search", {"query": "CNRY_IMPORTED", "limit": 50}),
        ("search_all", "wechat_core_search_all", {"query": "CNRY_", "limit": 100, "include_index": True}),
        ("events_vis", "wechat_core_events", {"group": VISIBLE_GROUP, "limit": 50}),
        ("events_hid", "wechat_core_events", {"group": HIDDEN_GROUP, "limit": 50}),
        ("dossier_vis", "wechat_core_dossier", {"contact": VISIBLE_USER, "format": "json"}),
        ("media_status", "wechat_core_media_status", {"group": VISIBLE_GROUP, "source_server_id": str(corpus.hidden_grp_file_svrid)}),
    ]
    for label, tool, args in mcp_calls:
        blobs[label] = serialize_result(baseline_mcp.call_tool_sync(tool, args))

    # 2. Voice calls reader
    blobs["calls"] = serialize_result(list_call_records(reader, limit=50))

    # 3. Social group (reads chatroom_member.alias)
    prof, comp = companion_env
    with closing(ConnectionManager(prof, comp)) as mgr, closing(Snapshot(prof)) as snap:
        access = Access(Sources(mgr, snap), sandbox=False)
        sm = social_methods(access)
        blobs["social_group"] = serialize_result(sm["group"](login=LOGIN, group_id=VISIBLE_GROUP))

    # 4. Moments cache export in baseline (exports both visible & hidden cached images)
    cache_base = baseline_mcp.call_tool_sync("wechat_core_moments_cache_export", {"limit": 20})
    exported_names = {Path(item["path"]).name for item in cache_base.get("exported", [])}
    assert corpus.hidden_cache_img_name in exported_names
    assert corpus.hidden_bkg_name in exported_names

    combined = "\n".join(blobs.values())
    unreadable = [spec.key for spec in CANARY_SPECS if spec.token not in combined]
    assert not unreadable, f"Canaries unreadable in baseline (no hide list): {unreadable}"


# ===========================================================================
# SECTION C: Privacy Exit Enforcement & Search Oracle Tests
# ===========================================================================


def test_mcp_core_and_legacy_clean_exits(corpus: PrivacyCorpus, hidden_mcp):
    """Test all MCP core + legacy exits expected to enforce privacy cleanly."""
    clean_calls: List[Tuple[str, str, Dict[str, Any], Tuple[str, ...]]] = [
        ("health", "wechat_core_health", {}, ()),
        ("sessions", "wechat_core_sessions", {"limit": 100}, ()),
        ("sessions_q_grp_sum", "wechat_core_sessions", {"query": CANARY_TOKENS["session_summary_grp"], "limit": 50}, (CANARY_TOKENS["session_summary_grp"],)),
        ("sessions_q_dm_sum", "wechat_core_sessions", {"query": CANARY_TOKENS["session_summary_dm"], "limit": 50}, (CANARY_TOKENS["session_summary_dm"],)),
        ("legacy_chats", "wechat_chats", {"limit": 100}, ()),
        ("contacts", "wechat_core_contacts", {"limit": 100}, ()),
        ("contacts_q_nick", "wechat_core_contacts", {"query": CANARY_TOKENS["nick_user"]}, (CANARY_TOKENS["nick_user"],)),
        ("contacts_q_tag", "wechat_core_contacts", {"query": CANARY_TOKENS["nick_tag"]}, (CANARY_TOKENS["nick_tag"],)),
        ("legacy_contacts", "wechat_contacts", {"limit": 100}, ()),
        ("group_members_vis", "wechat_core_group_members", {"group": VISIBLE_GROUP, "limit": 100}, ()),
        ("group_members_hid", "wechat_core_group_members", {"group": HIDDEN_GROUP, "limit": 100}, (HIDDEN_GROUP,)),
        ("resolve_nick", "wechat_core_resolve_session", {"query": CANARY_TOKENS["nick_user"]}, (CANARY_TOKENS["nick_user"],)),
        ("resolve_alias", "wechat_core_resolve_session", {"query": CANARY_TOKENS["alias_tag"]}, (CANARY_TOKENS["alias_tag"],)),
        ("resolve_group", "wechat_core_resolve_session", {"query": CANARY_TOKENS["hidden_room_name"]}, (CANARY_TOKENS["hidden_room_name"],)),
        ("messages_hid_user", "wechat_core_messages", {"session": HIDDEN_USER, "limit": 50}, (HIDDEN_USER,)),
        ("messages_hid_tag", "wechat_core_messages", {"session": HIDDEN_TAG_USER, "limit": 50}, (HIDDEN_TAG_USER,)),
        ("messages_hid_grp", "wechat_core_messages", {"session": HIDDEN_GROUP, "limit": 50}, (HIDDEN_GROUP,)),
        ("legacy_messages_hid", "wechat_messages", {"username": HIDDEN_USER, "limit": 50}, (HIDDEN_USER,)),
        ("dossier_hid_user", "wechat_core_dossier", {"contact": HIDDEN_USER, "format": "json"}, (HIDDEN_USER,)),
        ("dossier_hid_tag", "wechat_core_dossier", {"contact": HIDDEN_TAG_USER, "format": "json"}, (HIDDEN_TAG_USER,)),
        ("relationships", "wechat_core_relationships", {"limit": 50}, ()),
        ("recalls", "wechat_core_recalls", {"limit": 50}, ()),
        ("recalls_hid_sess", "wechat_core_recalls", {"chatroom": HIDDEN_USER, "limit": 50}, (HIDDEN_USER,)),
        ("imported_search_dm", "wechat_core_imported_search", {"query": CANARY_TOKENS["imported_dm"], "limit": 50}, (CANARY_TOKENS["imported_dm"],)),
        ("imported_search_grp", "wechat_core_imported_search", {"query": CANARY_TOKENS["imported_grp"], "limit": 50}, (CANARY_TOKENS["imported_grp"],)),
        ("moments_hid_user", "wechat_core_moments", {"user": HIDDEN_USER, "limit": 20}, (HIDDEN_USER,)),
        ("moments_hid_tag", "wechat_core_moments", {"user": HIDDEN_TAG_USER, "limit": 20}, (HIDDEN_TAG_USER,)),
        ("legacy_moments_hid", "wechat_moments", {"user": HIDDEN_USER, "limit": 20}, (HIDDEN_USER,)),
        ("moments_search_hid_post", "wechat_core_moments_search", {"query": CANARY_TOKENS["moment_post_user"]}, (CANARY_TOKENS["moment_post_user"],)),
        ("legacy_moments_search_hid", "wechat_moments_search", {"query": CANARY_TOKENS["moment_post_tag"]}, (CANARY_TOKENS["moment_post_tag"],)),
        ("moments_interactions_hid", "wechat_core_moments_interactions", {"feed_id": corpus.hidden_post_tid}, ()),
        ("signups", "wechat_core_solitaires", {"limit": 50}, ()),
        ("signups_hid_grp", "wechat_core_solitaires", {"chat": HIDDEN_GROUP}, (HIDDEN_GROUP,)),
        ("friend_requests", "wechat_core_friend_requests", {"limit": 50}, ()),
        ("moments_img_export_hid", "wechat_core_moments_image_export", {"tid": corpus.hidden_post_tid}, ()),
        ("legacy_moments_img_export_hid", "wechat_moments_image_export", {"tid": corpus.hidden_tag_post_tid}, ()),
        ("events_hid_grp", "wechat_core_events", {"group": HIDDEN_GROUP, "limit": 50}, (HIDDEN_GROUP,)),
        ("media_status_hid_dm", "wechat_core_media_status", {"group": HIDDEN_USER, "source_server_id": str(corpus.hidden_dm_file_svrid)}, (HIDDEN_USER,)),
        ("media_inbox", "wechat_core_media_inbox", {"limit": 50}, ()),
        ("media_inbox_hid", "wechat_core_media_inbox", {"session": HIDDEN_USER, "limit": 50}, (HIDDEN_USER,)),
        ("media_retention", "wechat_core_media_retention", {"limit": 50}, ()),
        ("media_retention_hid", "wechat_core_media_retention", {"session": HIDDEN_USER, "limit": 50}, (HIDDEN_USER,)),
        ("media_export_hid_dm", "wechat_core_media_export", {"resource_id": "file:x:y", "session": HIDDEN_USER, "source_server_id": str(corpus.hidden_dm_file_svrid)}, (HIDDEN_USER,)),
        ("audio_derive_hid_dm", "wechat_core_audio_derive", {"session": HIDDEN_USER, "source_server_id": "20004"}, (HIDDEN_USER,)),
        ("image_derive_hid_dm", "wechat_core_image_derive", {"session": HIDDEN_USER, "source_server_id": "20005"}, (HIDDEN_USER,)),
        ("download_original", "wechat_core_download_original", {"session": HIDDEN_USER, "source_server_id": "20005"}, (HIDDEN_USER,)),
        ("media_operation", "wechat_core_media_operation", {"operation_id": "op-none"}, ()),
        ("refresh", "wechat_core_refresh", {}, ()),
        ("operation_get", "wechat_core_operation_get", {"idempotency_key": "missing-key"}, ()),
        ("reconcile", "wechat_core_reconcile", {"idempotency_key": "missing-key"}, ()),
        ("reply_quote", "wechat_core_reply_quote", {"body": "hi", "idempotency_key": "k1", "source_server_id": "1", "target": HIDDEN_USER}, (HIDDEN_USER,)),
    ]
    for label, tool, args, echoed in clean_calls:
        res = hidden_mcp.call_tool_sync(tool, args)
        _assert_no_leaks(res, label=f"MCP:{label}", echoed_inputs=echoed)

    # Positive check: visible DM & group still present
    vis_dm = hidden_mcp.call_tool_sync("wechat_core_messages", {"session": VISIBLE_USER, "limit": 50})
    assert VISIBLE_DM_TEXT in serialize_result(vis_dm)
    assert not find_leaked_markers(serialize_result(vis_dm))

    signups = hidden_mcp.call_tool_sync("wechat_core_solitaires", {})
    assert signups["total"] == 1 and VISIBLE_SIGNUP_TEXT in serialize_result(signups)
    requests = hidden_mcp.call_tool_sync("wechat_core_friend_requests", {})
    assert requests["total"] == 1 and VISIBLE_REQUEST_TEXT in serialize_result(requests)

    # Quoted reply in visible group must scrub hidden member's quote cleanly in messages
    vis_grp_msgs = hidden_mcp.call_tool_sync("wechat_core_messages", {"session": VISIBLE_GROUP, "limit": 50, "compact": True})
    quote_row = next(m for m in vis_grp_msgs["messages"] if m["server_id"] == 30005)
    assert CANARY_TOKENS["quote_body"] not in serialize_result(quote_row)
    assert HIDDEN_MEMBER not in serialize_result(quote_row)


def test_mcp_search_oracle_equivalence(hidden_mcp):
    """Searching hidden DM/group/tag/recall/voice/OCR/imported canaries matches searching a nonexistent term."""
    search_probes = [
        ("wechat_core_sessions", lambda q: {"query": q, "limit": 50}, [CANARY_TOKENS["session_summary_dm"], CANARY_TOKENS["session_summary_grp"]]),
        ("wechat_core_contacts", lambda q: {"query": q, "limit": 50}, [CANARY_TOKENS["nick_user"], CANARY_TOKENS["remark_tag"], CANARY_TOKENS["alias_member"]]),
        ("wechat_core_search(vis_grp)", lambda q: {"query": q, "session": VISIBLE_GROUP, "limit": 50}, [CANARY_TOKENS["group_msg_member"], CANARY_TOKENS["quote_body"], CANARY_TOKENS["file_grp"]]),
        ("wechat_core_search_all", lambda q: {"query": q, "limit": 50, "include_index": True}, [CANARY_TOKENS["dm_user"], CANARY_TOKENS["dm_tag"], CANARY_TOKENS["group_msg_member"], CANARY_TOKENS["voice_dm"], CANARY_TOKENS["ocr_dm"], CANARY_TOKENS["voice_grp"], CANARY_TOKENS["ocr_grp"], CANARY_TOKENS["mm_file"], CANARY_TOKENS["fav_top"], CANARY_TOKENS["fav_tag"]]),
        ("wechat_search", lambda q: {"q": q, "limit": 50}, [CANARY_TOKENS["dm_user"], CANARY_TOKENS["group_msg_tag"]]),
        ("wechat_core_imported_search", lambda q: {"query": q, "limit": 50}, [CANARY_TOKENS["imported_dm"], CANARY_TOKENS["imported_grp"]]),
        ("wechat_core_favorites", lambda q: {"query": q, "limit": 50}, [CANARY_TOKENS["fav_top"], CANARY_TOKENS["fav_tag"]]),
        ("wechat_core_moments_search", lambda q: {"query": q, "limit": 50}, [CANARY_TOKENS["moment_post_user"], CANARY_TOKENS["moment_post_tag"], CANARY_TOKENS["moment_comment"]]),
        ("wechat_moments_search", lambda q: {"query": q, "limit": 50}, [CANARY_TOKENS["moment_post_user"]]),
        ("wechat_core_solitaires", lambda q: {"query": q}, [CANARY_TOKENS["signup_grp"], CANARY_TOKENS["signup_hidden_room"]]),
        ("wechat_core_friend_requests", lambda q: {"query": q}, [CANARY_TOKENS["friend_request"]]),
    ]
    for label, arg_fn, queries in search_probes:
        tool_name = label.split("(")[0]
        baseline_empty = hidden_mcp.call_tool_sync(tool_name, arg_fn(NONEXISTENT_QUERY))
        for q in queries:
            res = hidden_mcp.call_tool_sync(tool_name, arg_fn(q))
            _assert_no_leaks(res, label=f"oracle:{label}:{q}", echoed_inputs=(q,))
            _assert_search_oracle_equal(res, baseline_empty, label=f"{label}({q})")


def test_mcp_resources_and_prompts_clean_exits(hidden_mcp):
    async def _run():
        # Static resources expected clean
        for uri in ("wechat-core://health", "wechat-core://open-loops", "wechat-core://open-loops/30"):
            res = await hidden_mcp.read_resource(uri)
            txt = "\n".join(getattr(r, "content", str(r)) for r in res)
            _assert_no_leaks(txt, label=f"resource:{uri}")

        # Hidden contact dossier resource must refuse without leaking
        hid_dos = await hidden_mcp.read_resource(f"wechat-core://dossier/{HIDDEN_USER}")
        hid_dos_txt = "\n".join(getattr(r, "content", str(r)) for r in hid_dos)
        _assert_no_leaks(hid_dos_txt, label="resource:dossier_hidden")

        # Prompts expected clean (note: pre_meeting_brief(VISIBLE_USER) is checked for
        # Known #3 Name2Id conflict in test_known_leak_3, so verify zero OTHER leaks here)
        for pname, pargs in (
            ("open_loops_triage", {"days": 30}),
            ("pre_meeting_brief", {"contact": HIDDEN_USER}),
            ("group_digest", {"group": HIDDEN_GROUP}),
        ):
            pr = await hidden_mcp.get_prompt(pname, pargs)
            txt = pr.messages[0].content.text
            _assert_no_leaks(txt, label=f"prompt:{pname}:{pargs}")

        vis_brief = await hidden_mcp.get_prompt("pre_meeting_brief", {"contact": VISIBLE_USER})
        other_leaks = find_leaked_markers(
            vis_brief.messages[0].content.text,
            ignore_tokens=(CANARY_TOKENS["fav_n2i_conflict"],),
        )
        assert not other_leaks, f"Unexpected leaks in pre_meeting_brief(visible): {other_leaks}"

    asyncio.run(_run())


def test_http_api_clean_exits_and_search_oracle(corpus: PrivacyCorpus, hidden_api_client):
    _, client = hidden_api_client
    clean_gets: List[Tuple[str, Dict[str, Any], Tuple[str, ...]]] = [
        ("/api/chats", {}, ()),
        ("/api/sessions/resolve", {"q": CANARY_TOKENS["nick_user"]}, (CANARY_TOKENS["nick_user"],)),
        (f"/api/chats/{VISIBLE_USER}/messages", {"compact": "true"}, ()),
        (f"/api/chats/{HIDDEN_USER}/messages", {}, (HIDDEN_USER,)),
        (f"/api/chats/{HIDDEN_TAG_USER}/messages", {}, (HIDDEN_TAG_USER,)),
        (f"/api/chats/{HIDDEN_GROUP}/messages", {}, (HIDDEN_GROUP,)),
        (f"/api/chats/{HIDDEN_GROUP}/threads", {}, (HIDDEN_GROUP,)),
        (f"/api/chats/{HIDDEN_USER}/context", {"server_id": 20001}, (HIDDEN_USER,)),
        ("/api/contacts", {"limit": 100}, ()),
        (f"/api/dossier/{HIDDEN_USER}", {}, (HIDDEN_USER,)),
        ("/api/relationships", {}, ()),
        ("/api/open-loops", {"days": 30}, ()),
        ("/api/unread", {"limit": 50}, ()),
        ("/api/recalls", {"limit": 50}, ()),
    ]
    for path, params, echoed in clean_gets:
        resp = client.get(path, params=params)
        assert resp.status_code == 200, f"{path} failed: {resp.status_code}"
        _assert_no_leaks(resp.json(), label=f"API:{path}", echoed_inputs=echoed)

    # Search oracle equivalence on REST search endpoints
    for path, extra_params, queries in (
        ("/api/search", {"limit": 50}, [CANARY_TOKENS["dm_user"], CANARY_TOKENS["group_msg_member"], CANARY_TOKENS["quote_body"]]),
        ("/api/index/search", {"limit": 50}, [CANARY_TOKENS["dm_user"], CANARY_TOKENS["voice_dm"], CANARY_TOKENS["ocr_dm"], CANARY_TOKENS["voice_grp"], CANARY_TOKENS["ocr_grp"], CANARY_TOKENS["fav_top"], CANARY_TOKENS["fav_tag"]]),
        ("/api/favorites", {"limit": 50}, [CANARY_TOKENS["fav_top"], CANARY_TOKENS["fav_tag"]]),
        ("/api/contacts", {"limit": 50}, [CANARY_TOKENS["nick_user"], CANARY_TOKENS["alias_tag"]]),
    ):
        empty_r = client.get(path, params={**extra_params, "q": NONEXISTENT_QUERY})
        assert empty_r.status_code == 200
        empty_data = empty_r.json()
        for q in queries:
            r = client.get(path, params={**extra_params, "q": q})
            assert r.status_code == 200
            data = r.json()
            _assert_no_leaks(data, label=f"API-oracle:{path}:{q}", echoed_inputs=(q,))
            if isinstance(data, list):
                assert len(data) == len(empty_data)
            else:
                _assert_search_oracle_equal(data, empty_data, label=f"API:{path}({q})")


def test_connection_and_social_clean_exits_and_zip_export(
    corpus: PrivacyCorpus,
    companion_env,
    monkeypatch: pytest.MonkeyPatch,
):
    prof, comp = companion_env
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", f"{HIDDEN_USER},{HIDDEN_MEMBER},{HIDDEN_REPLY_USER}")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", HIDDEN_GROUP)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", HIDDEN_TAG_NAME)

    with closing(ConnectionManager(prof, comp)) as mgr, closing(Snapshot(prof)) as snap:
        csrv = create_connection_server(mgr, snap, message_tools=True)

        async def _check_conn():
            # Clean connection-mode tools
            for tname, targs in (
                ("wechat_core_health", {}),
                ("wechat_core_instances", {}),
                ("wechat_core_sessions", {"limit": 50}),
                ("wechat_core_resolve_session", {"query": "Visible"}),
                ("wechat_core_resolve_session", {"query": CANARY_TOKENS["nick_user"]}),
                ("wechat_core_resolve_instance", {"session": VISIBLE_GROUP}),
                ("wechat_core_message_count", {"session": VISIBLE_GROUP}),
                ("wechat_core_messages", {"session": VISIBLE_USER, "limit": 50}),
                ("wechat_core_events", {"group": VISIBLE_GROUP}),
            ):
                res = _unpack_fastmcp_result(await csrv.call_tool(tname, targs))
                txt = serialize_result(res)
                assert not (isinstance(res, dict) and res.get("error_type")), (
                    f"Connection tool {tname} errored: {txt[:200]}"
                )
                _assert_no_leaks(res, label=f"CONN:{tname}")

            # Hidden session must yield 0 count and no messages
            cnt = _unpack_fastmcp_result(await csrv.call_tool("wechat_core_message_count", {"session": HIDDEN_USER}))
            assert isinstance(cnt, dict) and cnt.get("count") == 0

        asyncio.run(_check_conn())

        # Social interface + MCP social tools + Moments ZIP export
        access = Access(Sources(mgr, snap), sandbox=False)
        sm = social_methods(access)

        # Clean social read methods
        for sname, sargs in (
            ("search", {"login": LOGIN, "query": "Alice"}),
            ("search", {"login": LOGIN, "query": CANARY_TOKENS["nick_user"]}),
            ("profile", {"login": LOGIN, "contact_id": VISIBLE_USER}),
            ("tags", {"login": LOGIN}),
            ("group", {"login": LOGIN, "group_id": VISIBLE_GROUP}),
            ("shared", {"login": LOGIN, "contact_id": VISIBLE_USER}),
            ("timeline", {"login": LOGIN}),
            ("post", {"login": LOGIN, "post_id": corpus.visible_post_id}),
            ("post", {"login": LOGIN, "post_id": str(corpus.finder_post_tid)}),
            ("note", {"login": LOGIN, "note_id": "9001"}),
        ):
            res = sm[sname](**sargs)
            _assert_no_leaks(res, label=f"SOCIAL:{sname}")

        # Social search oracle equivalence
        empty_social = sm["search"](login=LOGIN, query=NONEXISTENT_QUERY)
        for q in (CANARY_TOKENS["nick_user"], CANARY_TOKENS["remark_tag"], CANARY_TOKENS["alias_member"]):
            sres = sm["search"](login=LOGIN, query=q)
            _assert_no_leaks(sres, label=f"SOCIAL:search({q})")
            assert sres["sections"] == empty_social["sections"]

        # Hidden social targets must fail closed (unavailable)
        from chatvault_mcp.companion.profile import ConnectionProblem

        for fn, kw in (
            (sm["profile"], {"login": LOGIN, "contact_id": HIDDEN_USER}),
            (sm["group"], {"login": LOGIN, "group_id": HIDDEN_GROUP}),
            (sm["shared"], {"login": LOGIN, "contact_id": HIDDEN_USER}),
            (sm["timeline"], {"login": LOGIN, "author": HIDDEN_USER}),
            (sm["post"], {"login": LOGIN, "post_id": str(corpus.hidden_post_tid)}),
            (sm["note"], {"login": LOGIN, "note_id": "9002"}),
            (sm["attachment"], {"login": LOGIN, "source": "post", "source_id": str(corpus.hidden_post_tid), "revision": 1, "index": 0}),
        ):
            with pytest.raises(ConnectionProblem):
                fn(**kw)

        # Social Moments ZIP export (in-memory handle + on-disk save)
        arch = Archives(access)
        sel = Selection(login=LOGIN, limit=50)
        exp = arch.export(sel)
        raw_zip = b""
        while True:
            chunk = arch.read(LOGIN, exp["handle"], len(raw_zip), 4096)
            import base64

            raw_zip += base64.b64decode(chunk["base64"])
            if chunk["next_offset"] is None:
                break
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            manifest_txt = zf.read("manifest.json").decode("utf-8")
            assert "Visible Alice moments text" in manifest_txt
            _assert_no_leaks(manifest_txt, label="SOCIAL_ZIP_MEMORY")

        saved = arch.save(sel)
        with zipfile.ZipFile(saved["path"]) as zf:
            _assert_no_leaks(zf.read("manifest.json").decode("utf-8"), label="SOCIAL_ZIP_DISK")

        # Installed MCP social tools (via FastMCP)
        install_social(csrv, access)

        async def _check_social_mcp():
            res = await csrv.call_tool("wechat_social_timeline", {"login": LOGIN.model_dump()})
            _assert_no_leaks(res, label="MCP_SOCIAL:timeline")
            res_grp = await csrv.call_tool("wechat_social_group", {"login": LOGIN.model_dump(), "group_id": VISIBLE_GROUP})
            _assert_no_leaks(res_grp, label="MCP_SOCIAL:group")

        asyncio.run(_check_social_mcp())


async def test_local_graph_clean_exits(corpus: PrivacyCorpus, reader: HistoryReader, monkeypatch):
    runner = CliRunner()
    monkeypatch.setenv("CHATVAULT_MCP_GRAPH", "1")
    server = create_mcp_server(config=corpus.hidden_config, reader=reader, read_only=True, spotlighting=False)
    templates = {t.uriTemplate for t in await server.list_resource_templates()}
    assert templates == COVERED_MCP_RESOURCE_TEMPLATES | {"wechat-core://graph/{view}", "wechat-core://graph/{view}/{target}"}
    for view in ("update", "stats", "people", "groups", "interactions", "members", "neighbors", "topics", "facts"):
        target = [VISIBLE_GROUP] if view in ("members", "neighbors") else []
        args = ["graph", view, *target, "--config", str(corpus.hidden_config_path), "--json"]
        res = runner.invoke(cli_main, args)
        assert res.exit_code == 0, view
        payload = json.loads(res.output)
        _assert_no_leaks(payload, label=f"CLI:graph:{view}")
        if view == "update":
            assert payload["messages"] > 0
            continue
        uri = "wechat-core://graph/" + "/".join([view, *target])
        response = json.loads((await server.read_resource(uri))[0].content)
        _assert_no_leaks(response, label=f"MCP:graph:{view}")
        assert response == payload


def test_cli_read_and_report_clean_exits(corpus: PrivacyCorpus, tmp_path: Path):
    runner = CliRunner()
    cfg = str(corpus.hidden_config_path)
    out_dir = tmp_path / "cli_clean"
    out_dir.mkdir()

    clean_cli_cases = [
        ("calls", ["calls", "--days", "30", "--config", cfg, "--json"], ()),
        ("crm", ["crm", "--config", cfg, "--json"], ()),
        ("doctor", ["doctor", "--config", cfg, "--json"], ()),
        ("group-digest", [
            "group-digest", "--config", cfg, "--group", VISIBLE_GROUP,
            "--date", datetime.fromtimestamp(corpus.base_ts + 300, timezone.utc).date().isoformat(),
            "--timezone", "UTC", "--status-file", str(tmp_path / "sync.status"),
        ], ()),
        ("info", ["info", "--config", cfg], ()),
        ("open-loops", ["open-loops", "--days", "30", "--config", cfg, "--json"], ()),
        ("resolve_hid", ["resolve", CANARY_TOKENS["nick_user"], "--config", cfg, "--json"], (CANARY_TOKENS["nick_user"],)),
        ("dossier_hid", ["dossier", HIDDEN_USER, "--config", cfg, "--json"], (HIDDEN_USER,)),
        ("report_daily", ["report", "daily", "--config", cfg, "--days", "30", "-o", str(out_dir / "daily.html"), "--json"], ()),
        ("report_portrait_vis", ["report", "portrait", "--config", cfg, "--session", VISIBLE_USER, "--days", "30", "-o", str(out_dir / "portrait.html"), "--json"], ()),
        ("report_style", ["report", "style", "--config", cfg, "--days", "30", "--json"], ()),
        ("export_html_vis_dm", ["export", "html", "--config", cfg, "--session", VISIBLE_USER, "-o", str(out_dir / "vis.html"), "--json"], ()),
        ("export_obsidian_vis_dm", ["export", "obsidian", "--config", cfg, "--session", VISIBLE_USER, "-o", str(out_dir / "vis_vault"), "--json"], ()),
        ("export_csv_vis_dm", ["export", "csv", "--config", cfg, "--session", VISIBLE_USER, "-o", str(out_dir / "vis.csv"), "--json"], ()),
        ("export_jsonl_vis_dm", ["export", "jsonl", "--config", cfg, "--session", VISIBLE_USER, "-o", str(out_dir / "vis.jsonl"), "--json"], ()),
    ]
    for label, args, echoed in clean_cli_cases:
        res = runner.invoke(cli_main, args)
        assert res.exit_code == 0, f"CLI {label} failed (rc={res.exit_code}): {res.output[:200]}"
        try:
            parsed = json.loads(res.output)
            _assert_no_leaks(parsed, label=f"CLI:{label}", echoed_inputs=echoed)
        except json.JSONDecodeError:
            _assert_no_leaks(res.output, label=f"CLI:{label}", echoed_inputs=echoed)

    # Check exported files for visible DM
    for fpath in out_dir.rglob("*"):
        if fpath.is_file():
            txt = fpath.read_text(encoding="utf-8", errors="replace")
            _assert_no_leaks(txt, label=f"CLI_FILE:{fpath.name}")

    # JSONL cannot resolve the corpus's excluded contact tags, even for a visible sender.
    row = json.dumps({"session": VISIBLE_USER, "create_time": 1800000000, "content": "urgent"})
    visible = runner.invoke(cli_main, ["--config", str(corpus.baseline_config_path), "triage"], input=row)
    assert visible.exit_code == 0 and json.loads(visible.output)["priority"] == "P2"
    _assert_no_leaks(visible.output, label="CLI:triage")
    blocked = runner.invoke(cli_main, ["--config", cfg, "triage"], input=row)
    assert blocked.exit_code != 0 and not blocked.stdout and "excluded tags" in blocked.stderr
    _assert_no_leaks(blocked.output, label="CLI:triage_tag_exclusion")

    # Triggers check CLI (dry-run on hidden DM keyword must match 0)
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(
        json.dumps({"triggers": [{"name": "dm_watch", "keywords": [CANARY_TOKENS["dm_user"]], "action": "log"}]}),
        encoding="utf-8",
    )
    tr_res = runner.invoke(
        cli_main,
        ["triggers", "check", "--rules", str(rules_file), "--dry-run", "--backfill-seconds", "86400", "--config", cfg, "--json"],
    )
    assert tr_res.exit_code == 0
    tr_payload = json.loads(tr_res.output)
    assert tr_payload["matched"] == 0
    _assert_no_leaks(tr_payload, label="CLI:triggers_check")


def test_workflow_excludes_hidden_sessions_and_group_senders(corpus: PrivacyCorpus, tmp_path: Path):
    rules = {
        "approvers": ["reviewer"],
        "adapters": {"orders": {"type": "jsonl"}},
        "rules": [
            {"target": target, "session": session, "sender": sender, "adapter": "orders", "initial": {"quantity": 1}}
            for target, session, sender in (
                ("direct", HIDDEN_USER, HIDDEN_USER),
                ("group", VISIBLE_GROUP, HIDDEN_MEMBER),
            )
        ],
    }
    rules_path = tmp_path / "workflow.json"
    rules_path.write_text(json.dumps(rules), encoding="utf-8")
    args = ["workflow", "--rules", str(rules_path), "evaluate", "--db-dir", str(corpus.decrypted_dir),
            "--since", "0", "--dry-run"]
    runner = CliRunner()
    for config, expected in ((corpus.baseline_config_path, {"direct", "group"}), (corpus.hidden_config_path, set())):
        result = runner.invoke(cli_main, ["--config", str(config), *args])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert {p["target"] for p in payload["proposals"]} == expected
        _assert_no_leaks(payload, label="CLI:workflow_evaluate")


def test_direct_exporters_clean_on_filtered_messages(
    corpus: PrivacyCorpus,
    reader: HistoryReader,
    tmp_path: Path,
):
    """Verify direct exporter functions (HTML, Markdown, CSV, JSONL) emit zero leaks on visible DM."""
    vis_msgs = reader.get_messages(VISIBLE_USER, limit=50)["messages"]
    html_out = tmp_path / "dm.html"
    md_out = tmp_path / "dm_vault"
    csv_out = tmp_path / "dm.csv"
    jsonl_out = tmp_path / "dm.jsonl"

    export_offline_html_transcript("Alice DM", vis_msgs, html_out)
    export_obsidian_markdown("AliceRemark", vis_msgs, md_out, session_id=VISIBLE_USER)
    export_safe_csv(vis_msgs, csv_out)
    export_jsonl(vis_msgs, jsonl_out)

    for path in (html_out, csv_out, jsonl_out, *md_out.rglob("*.md")):
        txt = path.read_text(encoding="utf-8")
        assert VISIBLE_DM_TEXT in txt
        _assert_no_leaks(txt, label=f"DIRECT_EXPORT:{path.name}")


def test_triggers_and_webhooks_block_hidden_dm_and_hidden_sender(
    corpus: PrivacyCorpus,
    reader: HistoryReader,
    tmp_path: Path,
):
    """Triggers (log, archive_file, webhook, notify) must never fire on hidden DMs or hidden group senders."""
    policy = PrivacyPolicy.from_env_and_config(corpus.hidden_config)
    hidden_keywords = (
        CANARY_TOKENS["dm_user"],
        CANARY_TOKENS["dm_tag"],
        CANARY_TOKENS["group_msg_member"],
        CANARY_TOKENS["group_msg_user"],
        CANARY_TOKENS["group_msg_tag"],
        CANARY_TOKENS["group_msg_hidden_room"],
        CANARY_TOKENS["quote_body"],
    )
    arch_file = tmp_path / "trigger_archive.jsonl"
    rules = [
        TriggerRule(name="t_log", keywords=hidden_keywords, action="log", cooldown_seconds=0),
        TriggerRule(name="t_arch", keywords=hidden_keywords, action="archive_file", archive_path=str(arch_file), cooldown_seconds=0),
        TriggerRule(name="t_wh", keywords=hidden_keywords, action="webhook", webhook_url="http://127.0.0.1:9999/hook", cooldown_seconds=0),
        TriggerRule(name="t_nt", keywords=hidden_keywords, action="notify", cooldown_seconds=0),
    ]
    webhook_bodies: List[str] = []
    notify_calls: List[Dict[str, Any]] = []

    class _FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self, n=-1): return b"ok"

    class _FakeOpener:
        def open(self, req, timeout=5.0):
            webhook_bodies.append(req.data.decode("utf-8"))
            return _FakeResp()

    with patch("urllib.request.build_opener", return_value=_FakeOpener()), patch(
        "chatvault_mcp.watcher.triggers.send_notification",
        side_effect=lambda **kw: (notify_calls.append(kw), "sent")[1],
    ):
        eng = WatchTriggerEngine(
            reader,
            rules,
            state_path=tmp_path / "trig_state.json",
            self_wxid=SELF_WXID,
            privacy_policy=policy,
            backfill_seconds=86400 * 3,
        )
        result = eng.evaluate_once()

    assert result["matched"] == 0
    assert result["fired"] == 0
    assert not webhook_bodies
    assert not notify_calls
    assert not arch_file.exists()


def test_logs_and_error_envelopes_do_not_leak_hidden_data(
    corpus: PrivacyCorpus,
    hidden_mcp,
    hidden_api_client,
    caplog: pytest.LogCaptureFixture,
):
    """Logs and error envelopes during hidden-target operations must not leak hidden identifiers/canaries."""
    _, client = hidden_api_client
    caplog.set_level(logging.DEBUG, logger="chatvault_mcp")

    # Trigger excluded paths across MCP, REST API, and safe_error
    hidden_mcp.call_tool_sync("wechat_core_messages", {"session": HIDDEN_USER, "limit": 10})
    hidden_mcp.call_tool_sync("wechat_core_dossier", {"contact": HIDDEN_USER})
    hidden_mcp.call_tool_sync("wechat_core_media_export", {"resource_id": "x", "session": HIDDEN_USER, "source_server_id": "1"})
    r422 = client.get("/api/relationships", params={"between": [HIDDEN_USER]})
    assert r422.status_code == 422
    _assert_no_leaks(r422.text, label="API:422_error")

    err = safe_error(RuntimeError(f"Failed reading /Users/test_user/{HIDDEN_USER}/msg.db"))
    assert HIDDEN_USER not in err["message"]

    # The test HTTP client may log its own request URLs.
    log_text = "\n".join(rec.getMessage() for rec in caplog.records if rec.name.startswith("chatvault_mcp"))
    _assert_no_leaks(log_text, label="LOGS:chatvault_mcp")


# ===========================================================================
# SECTION D: Leaks found in 0.9.0
# ===========================================================================


def test_closed_leak_1_dossier_moments_interactions(hidden_mcp, hidden_api_client):
    _, client = hidden_api_client
    mcp_dos = hidden_mcp.call_tool_sync("wechat_core_dossier", {"contact": VISIBLE_USER, "format": "json"})
    api_dos = client.get(f"/api/dossier/{VISIBLE_USER}").json()
    res_dos = asyncio.run(hidden_mcp.read_resource(f"wechat-core://dossier/{VISIBLE_USER}"))
    res_txt = "\n".join(getattr(r, "content", str(r)) for r in res_dos)

    for label, blob in (("MCP", mcp_dos), ("REST", api_dos), ("Resource", res_txt)):
        text = serialize_result(blob)
        for key in ("moment_comment", "moment_like", "moment_reply_target"):
            assert CANARY_TOKENS[key] not in text, f"{label} dossier leaked {key}"


def test_closed_leak_2_moments_finder_author(hidden_mcp):
    for tool in ("wechat_core_moments", "wechat_moments"):
        res = hidden_mcp.call_tool_sync(tool, {"limit": 50})
        _assert_no_leaks(res, label=tool)

    empty_m = hidden_mcp.call_tool_sync("wechat_core_moments_search", {"query": NONEXISTENT_QUERY})
    for tool in ("wechat_core_moments_search", "wechat_moments_search"):
        res = hidden_mcp.call_tool_sync(tool, {"query": CANARY_TOKENS["finder_author"]})
        _assert_search_oracle_equal(res, empty_m, label=tool)


def test_closed_leak_3_favorites_name2id_xml_conflict(hidden_mcp, hidden_api_client):
    _, client = hidden_api_client
    mcp_favs = hidden_mcp.call_tool_sync("wechat_core_favorites", {"limit": 50})
    api_favs = client.get("/api/favorites", params={"limit": 50}).json()
    brief = asyncio.run(hidden_mcp.get_prompt("pre_meeting_brief", {"contact": VISIBLE_USER}))
    assert CANARY_TOKENS["fav_n2i_conflict"] not in serialize_result(mcp_favs)
    assert CANARY_TOKENS["fav_n2i_conflict"] not in serialize_result(api_favs)
    assert CANARY_TOKENS["fav_n2i_conflict"] not in brief.messages[0].content.text


def test_closed_leak_5_stats_real_counts_and_timestamps(baseline_mcp, hidden_mcp):
    base_stats = baseline_mcp.call_tool_sync("wechat_core_stats", {})
    hid_stats = hidden_mcp.call_tool_sync("wechat_core_stats", {})
    legacy_stats = hidden_mcp.call_tool_sync("wechat_stats", {})
    # Hidden contacts own messages with both the earliest (base_ts-7200) and latest (base_ts+500) timestamps.
    assert hid_stats["messages"] < base_stats["messages"]
    assert hid_stats["chats"] < base_stats["chats"]
    assert hid_stats["contacts"] < base_stats["contacts"]
    assert hid_stats["from"] > base_stats["from"]
    assert hid_stats["to"] < base_stats["to"]
    assert legacy_stats["messages"] < base_stats["messages"]


def test_closed_leak_5_http_stats(baseline_api_client, hidden_api_client):
    _, base_client = baseline_api_client
    _, hid_client = hidden_api_client
    api_base = base_client.get("/api/stats").json()
    api_hid = hid_client.get("/api/stats").json()

    for key in ("messages", "contacts", "chats"):
        assert 0 < api_hid[key] < api_base[key]
    assert api_hid["from"] > api_base["from"]
    assert api_hid["to"] < api_base["to"]
    assert api_hid["privacy_scoped"] is True


def test_closed_leak_6_moments_cache_image_attribution(corpus: PrivacyCorpus, hidden_mcp):
    # Also place a visible Moments image whose Sns/Img cache filename is a URL hash (not media.md5)
    url_hash = hashlib.md5(b"https://example.invalid/media_vis_1.jpg").hexdigest()
    url_dir = corpus.container_dir / "cache" / "2026-12" / "Sns" / "Img" / url_hash[:2]
    url_dir.mkdir(parents=True, exist_ok=True)
    url_img_path = url_dir / url_hash[2:]
    url_img_path.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIFvisible-moments-img\xff\xd9")
    try:
        res = hidden_mcp.call_tool_sync("wechat_core_moments_cache_export", {"limit": 20})
        legacy_res = hidden_mcp.call_tool_sync("wechat_moments_cache_export", {"limit": 20})
        exported_names = {Path(item["path"]).name for item in res.get("exported", [])}
        # Hidden cache images must never be exported
        assert corpus.hidden_cache_img_name not in exported_names
        assert corpus.hidden_bkg_name not in exported_names
        # Must not leak exact count of excluded hidden cache items nor drop attributable visible Sns/Img
        assert res.get("excluded_count", 0) == 0
        assert legacy_res.get("excluded_count", 0) == 0
        assert res.get("skipped_unattributable", 0) == 0
    finally:
        url_img_path.unlink(missing_ok=True)


# ===========================================================================
# SECTION E: Newly Discovered Leaks (reported only; product code untouched)
# ===========================================================================


def test_new_leak_1_merged_forward_inner_items(
    corpus: PrivacyCorpus,
    hidden_mcp,
    hidden_api_client,
    tmp_path: Path,
):
    _, client = hidden_api_client
    mcp_msgs = hidden_mcp.call_tool_sync("wechat_core_messages", {"session": VISIBLE_GROUP, "limit": 50, "compact": True})
    _assert_no_leaks(mcp_msgs, label="MCP:messages(merged_forward)")

    api_msgs = client.get(f"/api/chats/{VISIBLE_GROUP}/messages", params={"compact": "true"}).json()
    _assert_no_leaks(api_msgs, label="API:messages(merged_forward)")

    # Check the same record in command output and rendered exports.
    runner = CliRunner()
    cfg = str(corpus.hidden_config_path)
    for cli_args in (
        ["timeline", "--config", cfg, "--json"],
        ["context", VISIBLE_GROUP, "--server-id", str(corpus.visible_grp_msg_svrid), "--before", "20", "--after", "20", "--config", cfg, "--json"],
        ["threads", VISIBLE_GROUP, "--config", cfg, "--json"],
        ["find", CANARY_TOKENS["merged_inner"], "--config", cfg, "--json"],
    ):
        r = runner.invoke(cli_main, cli_args)
        assert r.exit_code == 0
        _assert_no_leaks(json.loads(r.output), label=f"CLI:{cli_args[0]}(merged_forward)",
                         echoed_inputs=(CANARY_TOKENS["merged_inner"],))

    for fmt, ext in (("html", "html"), ("csv", "csv"), ("obsidian", "")):
        path = tmp_path / ("forward." + ext if ext else "vault")
        result = runner.invoke(cli_main, [
            "export", fmt, "--session", VISIBLE_GROUP, "--config", cfg, "-o", str(path), "--json",
        ])
        assert result.exit_code == 0
        files = [path] if ext else list(path.rglob("*.md"))
        exported = "".join(f.read_text(encoding="utf-8") for f in files)
        assert VISIBLE_GRP_TEXT in exported
        _assert_no_leaks(exported, label=f"CLI:export {fmt}")


def test_new_leak_2_nested_favorite_dataitem(hidden_mcp, hidden_api_client, corpus: PrivacyCorpus, tmp_path: Path):
    _, client = hidden_api_client
    mcp_favs = hidden_mcp.call_tool_sync("wechat_core_favorites", {"limit": 50})
    api_favs = client.get("/api/favorites", params={"limit": 50}).json()
    assert CANARY_TOKENS["fav_nested"] not in serialize_result(mcp_favs)
    assert CANARY_TOKENS["fav_nested"] not in serialize_result(api_favs)

    # Also check Obsidian incremental vault sync
    from chatvault_mcp.db.favorites import FavoritesReader
    from chatvault_mcp.privacy_scope import SessionMetaIndex

    vault = tmp_path / "vault_favs"
    policy = PrivacyPolicy.from_env_and_config(corpus.hidden_config)
    with HistoryReader(corpus.decrypted_dir) as r:
        favs = list(FavoritesReader(corpus.decrypted_dir, reader=r).iter_all())
        meta_idx = SessionMetaIndex.build(r, include_chats=True, policy=policy)
        sync_obsidian_vault(
            {},
            vault,
            favorites=favs,
            privacy_policy=policy,
            session_meta_map=meta_idx,
            all_favorites=True,
        )
    all_md = "\n".join(p.read_text(encoding="utf-8") for p in vault.rglob("*.md"))
    assert "Visible Alice Note" in all_md
    assert CANARY_TOKENS["fav_nested"] not in all_md


def test_new_leak_3_multimodal_index_unscrubbed_quote(corpus, hidden_mcp, hidden_api_client):
    _, client = hidden_api_client
    idx_res = client.get("/api/index/search", params={"q": CANARY_TOKENS["quote_body"], "limit": 20}).json()
    empty_res = client.get("/api/index/search", params={"q": NONEXISTENT_QUERY, "limit": 20}).json()
    _assert_no_leaks(idx_res, label="API:/api/index/search(quote)", echoed_inputs=(CANARY_TOKENS["quote_body"],))
    _assert_search_oracle_equal(idx_res, empty_res, label="API:/api/index/search(quote)")

    sa = hidden_mcp.call_tool_sync("wechat_core_search_all", {"query": CANARY_TOKENS["quote_body"], "limit": 20, "include_index": True})
    assert sa["index_results"] == [] and sa["index_matches"] == 0
    result = CliRunner().invoke(cli_main, [
        "find", CANARY_TOKENS["quote_body"], "--config", str(corpus.hidden_config_path), "--json",
    ])
    assert result.exit_code == 0
    assert json.loads(result.output)["index"] == []
    prompt = asyncio.run(hidden_mcp.get_prompt("search_multimodal_recall", {"query": "Visible reply to quote"}))
    _assert_no_leaks(prompt.messages[0].content.text, label="prompt:visible quote reply")
    visible = client.get("/api/index/search", params={"q": "Visible reply to quote"}).json()
    assert visible["total"] == 1
    assert "Visible reply to quote" in visible["results"][0]["text"]
    _assert_no_leaks(visible, label="API:visible quote reply")


def test_new_leak_4_cli_favorites_ignores_privacy_policy(
    corpus: PrivacyCorpus,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", f"{HIDDEN_USER},{HIDDEN_MEMBER}")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", HIDDEN_TAG_NAME)
    res = CliRunner().invoke(
        cli_main,
        ["favorites", "--db-dir", str(corpus.decrypted_dir), "--limit", "50", "--json"],
    )
    assert res.exit_code == 0
    _assert_no_leaks(res.output, label="CLI:favorites")


def test_new_leak_6_events_and_event_push_resource(hidden_mcp):
    resources = asyncio.run(hidden_mcp.list_resources())
    templates = asyncio.run(hidden_mcp.list_resource_templates())
    assert {item.uriTemplate for item in templates} == COVERED_MCP_RESOURCE_TEMPLATES | {"wechat-core://events/{group}"}
    assert {str(r.uri) for r in resources} == COVERED_MCP_STATIC_RESOURCES - {
        f"wechat-core://events/{quote(HIDDEN_GROUP, safe='')}"
    }
    ev = hidden_mcp.call_tool_sync("wechat_core_events", {"group": VISIBLE_GROUP, "limit": 1})
    assert len(ev["events"]) == 1 and VISIBLE_GRP_TEXT in serialize_result(ev["events"])
    assert ev["head_cursor"] == ev["next_cursor"] == "1"
    assert not ev["has_more"]
    head = asyncio.run(hidden_mcp.read_resource(f"wechat-core://events/{quote(VISIBLE_GROUP, safe='')}"))
    assert json.loads(head[0].content)["head_cursor"] == ev["head_cursor"]
    _assert_no_leaks(ev, label="MCP:wechat_core_events(visible_group)")

    res = asyncio.run(hidden_mcp.read_resource(f"wechat-core://events/{quote(HIDDEN_GROUP, safe='')}"))
    txt = "\n".join(getattr(r, "content", str(r)) for r in res)
    payload = json.loads(txt)
    assert payload.get("state") != "available" or payload.get("head_cursor") == "0"


def test_new_leak_7_media_tools_hidden_member_in_visible_group(
    corpus: PrivacyCorpus,
    baseline_mcp,
    hidden_mcp,
):
    img_ms = hidden_mcp.call_tool_sync(
        "wechat_core_media_status",
        {"group": VISIBLE_GROUP, "source_server_id": str(corpus.hidden_grp_img_svrid)},
    )
    assert img_ms.get("found_message") is False
    assert img_ms.get("media_bytes_available") is False
    assert not img_ms.get("resources") and "server_id" not in img_ms
    visible = hidden_mcp.call_tool_sync(
        "wechat_core_media_status",
        {"group": VISIBLE_GROUP, "source_server_id": str(corpus.visible_grp_msg_svrid)},
    )
    assert visible["found_message"] is True
    for tool, sid in (
        ("wechat_core_media_export", corpus.hidden_grp_file_svrid),
        ("wechat_core_image_derive", corpus.hidden_grp_img_svrid),
        ("wechat_core_audio_derive", corpus.hidden_grp_voice_svrid),
    ):
        status = baseline_mcp.call_tool_sync("wechat_core_media_status",
                                            {"group": VISIBLE_GROUP, "source_server_id": str(sid)})
        assert status["found_message"]
        rid = status["resources"][0]["resource_id"] if status["resources"] else "synthetic"
        result = hidden_mcp.call_tool_sync(
            tool, {"resource_id": rid, "session": VISIBLE_GROUP, "source_server_id": str(sid)}
        )
        assert result["error_type"] == "PrivacyPolicyExcluded"
        assert not result.get("exported_path")
        _assert_no_leaks(result, label=tool)


def test_new_leak_8_social_favorites_omits_name2id(
    companion_env,
    monkeypatch: pytest.MonkeyPatch,
):
    prof, comp = companion_env
    monkeypatch.setenv("CHATVAULT_EXCLUDED_CONTACTS", f"{HIDDEN_USER},{HIDDEN_MEMBER},{HIDDEN_REPLY_USER}")
    monkeypatch.setenv("CHATVAULT_EXCLUDED_GROUPS", HIDDEN_GROUP)
    monkeypatch.setenv("CHATVAULT_EXCLUDED_TAGS", HIDDEN_TAG_NAME)

    with closing(ConnectionManager(prof, comp)) as mgr, closing(Snapshot(prof)) as snap:
        access = Access(Sources(mgr, snap), sandbox=False)
        favs = social_methods(access)["favorites"](login=LOGIN, query="")
        assert CANARY_TOKENS["fav_n2i_only"] not in serialize_result(favs)


def test_new_leak_9_unfiltered_recall_and_index_stats(
    corpus: PrivacyCorpus,
    baseline_mcp,
    hidden_mcp,
    baseline_api_client,
    hidden_api_client,
):
    base_rs = baseline_mcp.call_tool_sync("wechat_core_recall_stats", {})
    hid_rs = hidden_mcp.call_tool_sync("wechat_core_recall_stats", {})
    assert hid_rs["total"] == hid_rs["total_recalls"] == 1 < base_rs["total"]
    assert hid_rs["signals"] == {"tip": 1, "diff": 0}
    assert "indexed_messages" not in hid_rs and hid_rs["indexed_messages_omitted"]

    _, base_client = baseline_api_client
    _, hid_client = hidden_api_client
    base_idx = base_client.get("/api/index/stats").json()
    hid_idx = hid_client.get("/api/index/stats").json()
    assert 0 < hid_idx["total"] == sum(hid_idx["by_kind"].values()) < base_idx["total"]
    assert "embeddings" not in hid_idx and hid_idx["embeddings_omitted"]

    base_res = json.loads(asyncio.run(baseline_mcp.read_resource("wechat-core://index/stats"))[0].content)
    hid_res = json.loads(asyncio.run(hidden_mcp.read_resource("wechat-core://index/stats"))[0].content)
    assert hid_res["total"] == hid_idx["total"] < base_res["total"]

    cli_idx = CliRunner().invoke(cli_main, ["--config", str(corpus.hidden_config_path), "index", "--stats", "--json"])
    assert cli_idx.exit_code == 0
    assert json.loads(cli_idx.output)["stats"] == hid_idx
    baseline_cli = CliRunner().invoke(
        cli_main, ["--config", str(corpus.baseline_config_path), "index", "--stats", "--json"]
    )
    assert baseline_cli.exit_code == 0 and json.loads(baseline_cli.output)["stats"] == base_idx

    with patch("chatvault_mcp.watcher.recall.RecallArchive.scan", return_value=corpus.recall_archive.list_recalls()):
        recalls = CliRunner().invoke(cli_main, ["recall", "--config", str(corpus.hidden_config_path), "--once"])
    assert recalls.exit_code == 0
    assert "Detected 1 recalled messages" in recalls.output and "Total archived: 1" in recalls.output
    _assert_no_leaks(recalls.output, label="CLI:recall")


def _forward(items: str, summary: str = "", *, layers: int = 1) -> str:
    from html import escape

    payload = f"<recordinfo><datalist>{items}</datalist></recordinfo>"
    for _ in range(layers):
        payload = escape(payload)
    return (
        f"{VISIBLE_USER}:\n<msg><appmsg><title>Shared</title><type>19</type>"
        f"<des><![CDATA[{summary}]]></des><recorditem>{payload}</recorditem></appmsg></msg>"
    )


def _entry(name: str, body: str = "ok") -> str:
    return f"<dataitem><sourcename>{name}</sourcename><datadesc>{body}</datadesc></dataitem>"


@pytest.mark.parametrize("subtype,template", [
    (4, "<recorditem><![CDATA[(null)]]></recorditem>"),
    (5, "<recorditem/>"), (6, "<recorditem></recorditem>"),
    (33, "<recorditem><![CDATA[]]></recorditem>"), (36, "<recorditem>(null)</recorditem>"),
    (51, "<recorditem> </recorditem>"), (63, "<recorditem />"),
    (87, "<text>&lt;dataitem&gt;notice&lt;/dataitem&gt;</text>"),
])
def test_template_does_not_make_an_app_message_a_forward(subtype, template):
    from chatvault_mcp.db.message_format import format_message_for_agent

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    raw = f"<msg><appmsg><title>public</title><type>{subtype}</type>{template}</appmsg></msg>"
    for text in (raw, format_message_for_agent(raw, 49, subtype)["text"]):
        row = {"type": 49, "sub_type": subtype, "sender_wxid": "visible", "content": text}
        assert policy.filter_message(row) == row
        assert policy.filter_message(dict(row, sender_wxid="blocked")) is None


@pytest.mark.parametrize("kind", [3, 34, 47])
def test_template_media_without_quote_body(kind):
    row = {"type": kind, "content": "<msg><refermsg><svrid>111</svrid><type>0</type></refermsg></msg>",
           "reply_to_server_id": "111"}
    assert PrivacyPolicy(excluded_contacts=("blocked",)).filter_message(row) == row


@pytest.mark.parametrize("body", ["", "<content>unattributed</content>"])
def test_template_nested_anonymous_quote_preserves_parent(body):
    from html import escape, unescape
    from chatvault_mcp.db.message_format import format_message_for_agent

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    inner = f"<msg><appmsg><type>57</type><title>visible</title><refermsg>{body}</refermsg></appmsg></msg>"
    if not body:
        inner += ":)"
    xml = (f"<msg><appmsg><title>reply</title><type>57</type><recorditem/><refermsg><type>49</type>"
           f"<displayname>Reader</displayname><svrid>111</svrid><content>{escape(inner)}</content>"
           "</refermsg></appmsg></msg>")
    raw = {"content": xml, "reply_to_server_id": "111"}
    fmt = format_message_for_agent(xml, 49, 57)
    for row in (raw, {**raw, "content": fmt["text"], "quoted": fmt["quoted"]}):
        clean = policy.filter_message(row)
        assert clean["reply_to_server_id"] == "111"
        assert "reply" in clean["content"] and "visible" in unescape(clean["content"])
        assert "unattributed" not in str(clean)
        if not body:
            assert clean == row


@pytest.mark.parametrize("speaker", ["Reader", "blocked"])
def test_template_quote_of_forward_keeps_outer_reply(speaker):
    from html import escape
    from chatvault_mcp.db.message_format import format_message_for_agent

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    inner = _forward(_entry(speaker, "forward body"), "old summary")
    xml = ("<msg><appmsg><type>57</type><title>reply</title><refermsg><type>49</type>"
           f"<svrid>111</svrid><displayname>Other</displayname><content>{escape(inner)}</content>"
           "</refermsg></appmsg></msg>")
    fmt = format_message_for_agent(xml, 49, 57)
    raw = {"content": xml, "reply_to_server_id": "111", "sub_type": 57}
    for row in (raw, dict(raw, quoted=fmt["quoted"]), dict(raw, content=fmt["text"], quoted=fmt["quoted"])):
        clean = policy.filter_message(row)
        assert "reply" in clean["content"] and "old summary" not in str(clean) and "Shared" not in str(clean)
        assert policy.filter_message(row, query="old summary") is None
        if speaker == "Reader":
            assert clean["reply_to_server_id"] == "111" and "forward body" in clean["content"]
            if "quoted" in row:
                assert "forward body" in clean["quoted"]["content"]
        else:
            assert "forward body" not in str(clean) and "quoted" not in clean and "reply_to_server_id" not in clean


@pytest.mark.parametrize("bad", ["text & chars", "x&#1;y", "x\x01y", "<?xml version='1.0'?>body"])
def test_template_recoverable_forward_xml_still_checks_authors(bad):
    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    for speaker in ("Reader", "blocked"):
        raw = _forward(_entry(speaker, "body " + bad), layers=0)
        clean = policy.filter_message({"content": raw, "sub_type": 19})
        assert ("body" in clean["content"]) == (speaker == "Reader")


def test_template_link_fields_and_file_title_survive():
    from chatvault_mcp.db.message_format import format_message_for_agent

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    items = ("<dataitem><sourcename>Reader</sourcename><weburlitem><title>link title</title>"
             "<desc>link text</desc></weburlitem></dataitem><dataitem><sourcename>Reader</sourcename>"
             "<datatitle>report.pdf</datatitle></dataitem>")
    raw = _forward(items, "old summary")
    clean = policy.filter_message({"content": raw})["content"]
    assert "link title" in clean and "link text" in clean and "report.pdf" in clean
    assert "old summary" not in clean and "Shared" not in clean
    assert "report.pdf" in policy.filter_message({"content": format_message_for_agent(raw, 49)["text"]})["content"]


@pytest.mark.parametrize("kind,summary", [
    (10000, '"AnonymousNotice" 撤回了一条消息'),
    (10002, '<sysmsg type="revokemsg"><revokemsg><replacemsg>AnonymousNotice 撤回了一条消息'
            '</replacemsg></revokemsg></sysmsg>'),
])
def test_template_unknown_group_activity_and_forward_sessions(tmp_path, corpus, kind, summary):
    import sqlite3

    c = build_privacy_corpus(tmp_path / "sessions")
    with closing(sqlite3.connect(c.decrypted_dir / "session/session.db")) as db, db:
        db.execute("UPDATE SessionTable SET last_msg_type=?,last_msg_sender='',summary=? WHERE username=?",
                   (kind, summary, VISIBLE_GROUP))
        db.execute("UPDATE SessionTable SET last_msg_type=49,last_msg_sub_type=19,summary=? WHERE username=?",
                   ("private forward title", VISIBLE_USER))

    with HistoryReader(c.decrypted_dir) as reader, authenticated_api_client(
        create_api_app(config=c.hidden_config, reader=reader, api_token=TEST_API_TOKEN)
    ) as client:
        server = create_mcp_server(config=c.hidden_config, reader=reader, spotlighting=False)

        def call(tool, **kw):
            result = server.call_tool_sync("wechat_core_" + tool, kw)
            assert "error" not in result
            return result

        for rows in (call("sessions")["sessions"], client.get("/api/chats").json(),
                     call("unread")["unread_sessions"], client.get("/api/unread").json()["sessions"]):
            room = next(row for row in rows if row["username"] == VISIBLE_GROUP)
            assert room["unread_count"] == 3 and room["last_timestamp"] and "summary" not in room
            assert next(row for row in rows if row["username"] == VISIBLE_USER)["summary"] == "[聊天记录]"
            assert "AnonymousNotice" not in str(rows) and "private forward title" not in str(rows)
        for query in ("AnonymousNotice", "private forward title"):
            assert not call("sessions", query=query)["sessions"]
            assert not client.get("/api/chats", params={"q": query}).json()
        cli = CliRunner().invoke(cli_main, ["dossier", VISIBLE_GROUP, "--config", str(c.hidden_config_path), "--json"])
        assert not cli.exit_code, cli.exception
        for dossier in (call("dossier", contact=VISIBLE_GROUP, format="json"),
                        client.get("/api/dossier/" + VISIBLE_GROUP).json(), json.loads(cli.output)):
            assert dossier["found"] and dossier["candidates"]
            for row in [dossier["contact"], *dossier["candidates"]]:
                assert "AnonymousNotice" not in str(row) and "last_summary" not in row

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    dm = {"username": VISIBLE_USER, "last_msg_sender": "", "summary": summary, "last_msg_type": kind}
    assert policy.sanitize_session(dm) == dm


def test_template_dossier_visible_record_favorite(tmp_path, corpus):
    import sqlite3

    c = build_privacy_corpus(tmp_path / "dossier")
    xml = "<favitem><title>Old</title><datalist>" + _entry("Reader", "visible") + "</datalist></favitem>"
    with closing(sqlite3.connect(c.decrypted_dir / "favorite/favorite.db")) as db, db:
        db.execute("UPDATE fav_db_item SET content=?,update_time=? WHERE local_id=3", (xml, c.base_ts))
    with HistoryReader(c.decrypted_dir) as reader:
        server = create_mcp_server(config=c.hidden_config, reader=reader, spotlighting=False)
        dossier = server.call_tool_sync("wechat_core_dossier", {"contact": VISIBLE_USER, "format": "json"})
        assert next(f for f in dossier["favorites"] if f["local_id"] == 3)["title"] == "聊天记录"


@pytest.mark.parametrize("group_field", ["fromusr", "tousr"])
@pytest.mark.parametrize("speaker", ["visible", "blocked"])
def test_template_realchatname_is_person(group_field, speaker):
    from chatvault_mcp.privacy_scope import filter_favorite

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    meta = {name: {"username": name, "is_group": False} for name in ("visible", "blocked")}
    item = (f"<dataitem><dataitemsource><{group_field}>{VISIBLE_GROUP}</{group_field}>"
            f"<realchatname>{speaker}</realchatname></dataitemsource><datadesc>checked</datadesc></dataitem>")
    xml = f"<favitem><datalist>{item}</datalist></favitem>"
    favorite = filter_favorite(policy, {"type": 17, "_raw_xml": xml}, meta)
    message = policy.filter_message({"content": _forward(item)}, meta)
    assert ("checked" in favorite["text"]) == (speaker == "visible")
    assert ("checked" in message["content"]) == (speaker == "visible")
    if speaker == "visible":
        assert favorite["items"][0]["from_user"] == speaker
        assert favorite["items"][0]["chat"] == VISIBLE_GROUP


@pytest.mark.parametrize("record", ["<recorditem/>", "<recorditem>&lt;recordinfo/&gt;</recorditem>"])
def test_template_quoted_forward_without_items_redacts_only_its_body(record):
    from html import escape
    from chatvault_mcp.db.message_format import format_message_for_agent

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    inner = f"<msg><appmsg><type>19</type><title>private</title><des>private</des>{record}</appmsg></msg>"
    xml = ("<msg><appmsg><type>57</type><title>reply</title><refermsg><type>49</type>"
           f"<svrid>111</svrid><displayname>Other</displayname><content>{escape(inner)}</content>"
           "</refermsg></appmsg></msg>")
    fmt = format_message_for_agent(xml, 49, 57)
    for row in ({"content": xml}, {"content": fmt["text"], "quoted": fmt["quoted"]}):
        clean = policy.filter_message(dict(row, reply_to_server_id="111"))
        assert "private" not in str(clean) and "reply" in clean["content"]
        assert clean["reply_to_server_id"] == "111" and "Other" in str(clean)
        assert policy.filter_message(row, query="private") is None


def test_template_note_blocks_follow_publisher():
    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    block = "<dataitem datatype='8'><datatitle>note file</datatitle></dataitem>"
    xml = _forward(block).replace("<type>19</type>", "<type>24</type>")
    assert "note file" in policy.filter_message({"sender_wxid": "visible", "content": xml})["content"]
    assert policy.filter_message({"sender_wxid": "blocked", "content": xml}) is None
    assert "已隐藏" in policy.filter_message({"content": _forward(block)})["content"]


@pytest.mark.parametrize("name_key", ["remark_member", "alias_member", "nick_member", "grpmem_alias", "nick_tag"])
def test_forward_name_only_in_nested_record(corpus, reader, name_key):
    from html import escape
    from chatvault_mcp.db.message_format import format_message_for_agent
    from chatvault_mcp.privacy_scope import SessionMetaIndex

    policy = PrivacyPolicy.from_env_and_config(corpus.hidden_config)
    meta = SessionMetaIndex.build(reader, policy=policy)
    name = CANARY_TOKENS[name_key]
    inner = _forward(_entry(name, "private"), layers=2)
    item = _entry("Visible", escape(inner))
    raw = _forward(item, "Visible: copy", layers=0)
    preview = format_message_for_agent(raw, 49)["text"]
    for content in (raw, preview):
        row = {"content": content, "snippet": "private", "sender_wxid": VISIBLE_USER, "session": VISIBLE_GROUP}
        assert PrivacyPolicy().filter_message(row, meta.meta_map) == row
        clean = policy.filter_message(row, meta.meta_map)
        assert "已隐藏" in clean["content"]
        assert "private" not in serialize_result(clean)
        assert policy.filter_message(row, meta.meta_map, query="private") is None


def test_forward_ambiguous_names_summary_and_broken_item():
    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    meta = {uid: {"username": uid, "nick_name": "Same"} for uid in ("visible", "blocked")}
    meta["blocked"]["remark"] = "Dr: Same"
    public = _entry("Reader", "A &amp; B")
    for layers in (0, 1, 2):
        raw = _forward(public, "Dr: Same: private", layers=layers)
        row = {"content": raw, "title": "Shared"}
        assert PrivacyPolicy().filter_message(row, meta) == row
        clean = policy.filter_message(row, meta)
        assert clean["title"] == "聊天记录" and "A &amp; B" in clean["content"]
        assert "private" not in str(clean) and "Shared" not in str(clean)
    for raw in (
        _forward(_entry("Same", "private")),
        _forward("", "Reader: ok"),
        _forward(public, layers=0).replace("<datalist>", '<datalist count="2">'),
        _forward(public, "Same: private").split("<recorditem>")[0],
        _forward(_entry("Reader", "&lt;refermsg&gt;&lt;fromusr&gt;blocked&lt;/fromusr&gt;"
                                   "&lt;content&gt;private&lt;/content&gt;&lt;/refermsg&gt;")),
        _forward(public + _entry("Reader", "private").replace("</datadesc>", "")),
        _forward(public + "<dataitem><datadesc>private</datadesc></dataitem>"),
        _forward('<dataitem><sourceusername>blocked</sourceusername><datadesc>private</datadesc></dataitem>'),
        '<msg><appmsg><type>19</type><recorditem><![CDATA[<recordinfo><datalist>'
        + _entry("Same", "private") + '</datalist></recordinfo>]]></recorditem></appmsg></msg>',
    ):
        clean = policy.filter_message({"content": raw}, meta)
        assert "已隐藏" in clean["content"] and "private" not in clean["content"]


def test_reliable_ids_disambiguate_people_and_room_nicknames(corpus, reader):
    from chatvault_mcp.privacy_scope import SessionMetaIndex

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    meta = {uid: {"username": uid, "nick_name": "Same"} for uid in ("visible", "blocked")}
    row = {"sender_wxid": "visible", "sender": "Same", "content": "plain"}
    assert policy.filter_message(row, meta) == row
    assert PrivacyPolicy(excluded_contacts=("Same",)).filter_message(row, meta) is None
    for uid in ("blocked", "unknown", ""):
        assert policy.filter_message({**row, "sender_wxid": uid}, meta) is None
    for xml in (
        "<refermsg><chatusr>visible</chatusr><displayname>Same</displayname></refermsg>",
        _forward("<dataitem><sourceusername>visible</sourceusername><sourcename>Same</sourcename>"
                 "<datadesc>Same: body</datadesc></dataitem>"),
        _forward(_entry("Reader", "Same: body")),
    ):
        assert "已隐藏" not in policy.filter_message({"content": xml}, meta)["content"]

    policy = PrivacyPolicy.from_env_and_config(corpus.hidden_config)
    meta = SessionMetaIndex.build(reader, policy=policy).meta_map
    alias = _forward(_entry(CANARY_TOKENS["grpmem_alias"]))
    assert "已隐藏" in policy.filter_message({"content": alias}, meta, session=PLACEHOLDER_GROUP)["content"]
    scoped = _forward(_entry(CANARY_TOKENS["grpmem_alias"]).replace(
        "<dataitem>", f"<dataitem><realchatname>{PLACEHOLDER_GROUP}</realchatname>"
    ))
    assert "已隐藏" not in policy.filter_message({"content": scoped}, meta, session=VISIBLE_GROUP)["content"]
    assert "已隐藏" in policy.filter_message({"content": alias}, meta, session=VISIBLE_GROUP)["content"]


def test_forward_source_and_preview_identity():
    from chatvault_mcp.privacy_scope import filter_favorite

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    meta = {uid: {"username": uid, "nick_name": "Same"} for uid in ("visible", "blocked")}
    name = "<sourcename>Same</sourcename>"
    group = f"<dataitemsource><realchatname>{VISIBLE_GROUP}</realchatname></dataitemsource>"
    visible = "<dataitemsource><fromusr>visible</fromusr></dataitemsource>"
    preview = "Same: public"
    for identity, summary, hide in (
        (name + group, "", True),
        (group, "", True),
        (name + group.replace("realchatname", "sourceusername"), "", True),
        (name + visible, "", False),
        (name + visible, preview, False),
        (name + visible, "Same: unrelated", False),
        (name + visible + "<sourceusername>unknown</sourceusername>", "", True),
        (name + visible.replace("visible", "blocked"), preview, True),
    ):
        item = f"<dataitem>{identity}<datadesc>public marker</datadesc></dataitem>"
        xml = f'<favitem type="17"><desc>{summary}</desc><datalist>{item}</datalist></favitem>'
        favorite = filter_favorite(policy, {"type": 17, "_raw_xml": xml}, meta)
        assert bool(favorite.get("redacted")) is hide
        assert "_raw_xml" not in favorite
        for layers in (0, 1, 2):
            raw = _forward(item, summary, layers=layers)
            assert ("已隐藏" in policy.filter_message({"content": raw}, meta)["content"]) is hide
    unknown = _forward("<dataitem>" + visible.replace("visible", "unknown") + name + "</dataitem>")
    assert "已隐藏" in policy.filter_message({"content": unknown}, meta)["content"]


def test_forward_headers_are_never_used_as_evidence_or_returned():
    from html import escape
    from chatvault_mcp.db.message_format import format_message_for_agent
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_favorite, filter_index_hit

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    nested = _forward(_entry("Reader", "safe body"), "private: inner")
    raw = _forward(_entry("Reader", escape(nested)), "private: outer").replace(
        "Shared", "Chat History for Reader and private"
    )
    for content in (raw, format_message_for_agent(raw, 49)["text"]):
        row = {"content": content, "sub_type": 19, "title": "private", "snippet": "private"}
        assert PrivacyPolicy().filter_message(row) == row
        clean = policy.filter_message(row)
        assert "safe body" in clean["content"] and clean["title"] == "聊天记录"
        assert "private" not in str(clean) and "Shared" not in str(clean)
        assert policy.filter_message(clean) == clean
        assert policy.filter_message(row, query="private") is None
    favorite = filter_favorite(policy, {"type": 17, "_raw_xml": raw}, {})
    assert "safe body" in favorite["text"] and "private" not in str(favorite)
    assert "_raw_xml" not in favorite
    hit = {"source_kind": "chat", "text": raw, "title": "private", "snippet": "private",
           "metadata": {"sender_wxid": VISIBLE_USER}}
    meta = SessionMetaIndex.empty()
    assert filter_index_hit(policy, hit, meta, "private") is None
    clean = filter_index_hit(policy, hit, meta, "safe body")
    assert clean["title"] == "聊天记录" and "safe body" in clean["text"] and "private" not in str(clean)
    assert filter_index_hit(policy, dict(hit, text=clean["text"]), meta, "safe body") == clean


@pytest.mark.parametrize("author", [VISIBLE_USER, HIDDEN_MEMBER, "", None])
def test_room_quote_author_and_media(corpus, reader, author):
    from chatvault_mcp.db.message_format import format_message_for_agent
    from chatvault_mcp.privacy_scope import SessionMetaIndex, media_source_visible

    policy = PrivacyPolicy.from_env_and_config(corpus.hidden_config)
    meta = SessionMetaIndex.build(reader, policy=policy)
    origin = f"<fromusr>{VISIBLE_GROUP}</fromusr>" if author is not None else ""
    if author:
        origin += f"<chatusr>{author}</chatusr>"
    xml = (f"<msg><appmsg><type>57</type><title>reply</title><refermsg>{origin}"
           "<content>quoted body</content></refermsg></appmsg></msg>")
    raw = {"content": xml, "sender_wxid": VISIBLE_USER}
    fmt = format_message_for_agent(xml, 49)
    visible = author == VISIBLE_USER
    for row in (raw, {**raw, "content": fmt["text"], "quoted": fmt.get("quoted")}):
        assert PrivacyPolicy().filter_message(row) == row
        clean = policy.filter_message(row, meta.meta_map)
        assert ("quoted body" in str(clean)) == visible
        assert "reply" in clean["content"]
    assert media_source_visible(policy, reader, VISIBLE_GROUP, "1", meta, item=raw) == visible


def test_group_without_person_sender_omits_preview():
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_session

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    meta = SessionMetaIndex.empty()
    row = {"username": VISIBLE_GROUP, "is_group": True, "summary": "blocked: plain text",
           "last_timestamp": 42, "last_time": "recent", "unread_count": 3, "last_msg_sender": VISIBLE_USER}
    assert filter_session(policy, row, meta) == row
    for sender in (VISIBLE_GROUP, "", "0"):
        probe = {**row, "last_msg_sender": sender}
        assert filter_session(PrivacyPolicy(), probe, meta) == probe
        clean = filter_session(policy, probe, meta)
        assert not {"summary", "last_timestamp", "last_time", "unread_count"} & clean.keys()


def test_hidden_room_name_does_not_hide_unregistered_person():
    meta = {HIDDEN_GROUP: {"username": HIDDEN_GROUP, "is_group": True, "display_name": "Reader"}}
    for excluded in (HIDDEN_GROUP, "Reader"):
        policy = PrivacyPolicy(excluded_groups=(excluded,))
        msg = {"sender": "Reader", "sender_wxid": "unknown", "content": "ok"}
        assert policy.filter_message(msg, meta) == msg
        assert "safe body" in policy.filter_message({"content": _forward(_entry("Reader", "safe body"))}, meta)["content"]


def test_index_uses_current_media_in_known_direct_chat():
    from types import SimpleNamespace
    from chatvault_mcp.privacy_scope import SessionMetaIndex, filter_index_batch

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    meta = SessionMetaIndex({VISIBLE_USER: {"username": VISIBLE_USER, "is_group": False}})
    row = {"session": VISIBLE_USER, "server_id": 11, "sender_wxid": "0", "type": 3, "create_time": 42}
    reader = SimpleNamespace(iter_media_messages=lambda **kw: [row])
    hit = {"session": VISIBLE_USER, "source_id": "11", "source_kind": "image_ocr", "created_at": 42}
    assert filter_index_batch(policy, reader, [hit, dict(hit, created_at=41)], meta) == [hit, None]


def test_forward_ten_thousand_entries():
    import time

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    items = _entry("Reader") * 9_999
    visible = _forward(items + _entry("Reader"))
    private = _forward(items + _entry("blocked", "private"))
    start = time.perf_counter()
    assert policy.filter_message({"content": visible})["content"].count("<dataitem>") == 10_000
    assert "已隐藏" in policy.filter_message({"content": private})["content"]
    assert time.perf_counter() - start < 10


def test_event_push_ignores_hidden_only_changes(corpus, reader, tmp_path):
    from chatvault_mcp.watcher.journal import EventJournal

    journal = EventJournal(tmp_path / "changes.sqlite")
    journal.append("message", VISIBLE_GROUP, {"content": "first"}, sender_id=VISIBLE_USER)
    journal.append("message", PLACEHOLDER_GROUP, {"content": "private"}, sender_id=HIDDEN_MEMBER)
    server = create_mcp_server(config=corpus.hidden_config, reader=reader, journal=journal)
    responses = []
    for group in (PLACEHOLDER_GROUP, HIDDEN_GROUP, "absent@chatroom"):
        head = asyncio.run(server.read_resource(f"wechat-core://events/{quote(group, safe='')}"))
        responses.append(head[0].content)
    assert len(set(responses)) == 1 and json.loads(responses[0])["head_cursor"] == "0"
    push = server._wechat_event_push
    initial = asyncio.run(push._token(VISIBLE_GROUP))
    journal.append("message", VISIBLE_GROUP, {"content": "private"}, sender_id=HIDDEN_MEMBER)
    assert asyncio.run(push._token(VISIBLE_GROUP)) == initial
    journal.append("message", VISIBLE_GROUP, {"content": "second"}, sender_id=VISIBLE_USER)
    assert asyncio.run(push._token(VISIBLE_GROUP)) != initial
    page = server.call_tool_sync("wechat_core_events", {"group": VISIBLE_GROUP, "cursor": "1", "limit": 1})
    assert page["next_cursor"] == page["head_cursor"] == "4"
    assert [e["payload"]["content"] for e in page["events"]] == ["second"]
    # Save a cursor while hidden events are visible, then change policy in both directions.
    journal.append("message", VISIBLE_GROUP, {"content": "private"}, sender_id=HIDDEN_MEMBER)
    journal.append("message", VISIBLE_GROUP, {"content": "third"}, sender_id=VISIBLE_USER)
    for cfg, cursor, expected in [(corpus.baseline_config, "4", [5, 6]), (corpus.hidden_config, "5", [6])]:
        active = create_mcp_server(config=cfg, reader=reader, journal=journal)
        page = active.call_tool_sync("wechat_core_events", {"group": VISIBLE_GROUP, "cursor": cursor})
        assert [event["seq"] for event in page["events"]] == expected
        assert page["next_cursor"] == page["head_cursor"] == "6"


def test_hidden_exits_match_physical_removal(tmp_path, corpus):
    """Use the same archive twice. The control physically removes each private source."""
    import sqlite3

    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.db.shards import md5_table
    from tests.fixtures.privacy_corpus import _insert_msg

    c = build_privacy_corpus(tmp_path / "control")
    table = md5_table(VISIBLE_GROUP)
    shard = c.decrypted_dir / "message/message_0.db"
    index = MultimodalIndex(c.decrypted_dir)
    with closing(sqlite3.connect(shard)) as db, db:
        visible_forward = (
            "<msg><appmsg><title>聊天记录</title><type>19</type><recorditem><recordinfo><datalist>"
            + _entry("Reader", "visible forward " * 20)
            + "</datalist></recordinfo></recorditem></appmsg></msg>"
        )
        long_quote = (
            f"<msg><appmsg><type>57</type><title>public</title><refermsg><fromusr>{VISIBLE_GROUP}</fromusr>"
            f"<chatusr>{VISIBLE_USER}</chatusr><content>{'public ' * 80}</content></refermsg></appmsg></msg>"
        )
        _insert_msg(db, md5_table(VISIBLE_USER), local_id=51, server_id=10051, local_type=49,
                    sender_id=2, create_time=c.base_ts + 140, content=long_quote)
        _insert_msg(db, md5_table(VISIBLE_USER), local_id=50, server_id=10050, local_type=(19 << 32) | 49,
                    sender_id=2, create_time=c.base_ts + 141, content=visible_forward)
        header = CANARY_TOKENS["merged_inner"]
        shared = _forward(_entry("Reader", "CheckedBody"), f"Reader: {header}").replace("Shared", f"Chat History for {header}")
        _insert_msg(db, table, local_id=31, server_id=31031, local_type=(19 << 32) | 49,
                    sender_id=2, create_time=c.base_ts + 290, content=shared)
        # More hidden originals than the old 4 * limit overfetch budget.
        for i in range(10):
            _insert_msg(db, table, local_id=20 + i, server_id=31000 + i, local_type=34,
                        sender_id=0 if i == 9 else (5 if i else 2), create_time=c.base_ts + (100 if i == 9 else 301 + i),
                        content='<msg><voicemsg voicelength="400"/></msg>')
        file_xml = db.execute(f'SELECT message_content FROM "{table}" WHERE local_id=6').fetchone()[0]
        quote_xml = (f"<msg><appmsg><type>57</type><title>public</title><refermsg><fromusr>{VISIBLE_GROUP}</fromusr>"
                 f"<chatusr>{HIDDEN_MEMBER}</chatusr>"
                 f"<content>{file_xml}</content></refermsg></appmsg></msg>")
        _insert_msg(db, table, local_id=30, server_id=31030, local_type=49, sender_id=2,
                    create_time=c.base_ts + 315, content=quote_xml)
    # Exercise a contact.id collision without changing the authoritative membership IDs.
    with closing(sqlite3.connect(c.decrypted_dir / "contact/contact.db")) as db, db:
        db.execute("UPDATE contact SET id=12 WHERE id=2")
        db.execute("UPDATE contact SET id=2 WHERE id=5")
        db.execute("UPDATE contact SET id=5 WHERE id=12")
    # Reproduce a pre-policy index without sender fields and one stale source.
    with closing(sqlite3.connect(index.index_path)) as db, db:
        db.execute("DELETE FROM index_entries")
    for sid, kind in [(31000, "voice"), (31001, "voice"), (31009, "voice"), (31099, "voice"),
                      (c.hidden_grp_file_svrid, "file"), (c.hidden_grp_img_svrid, "image_ocr")]:
        assert index.upsert_media_entry(doc_key=str(sid), source_kind=kind, session=VISIBLE_GROUP,
                                        source_id=str(sid), title="", text="mediaProbe", backend="test",
                                        created_at=c.base_ts + 301 if sid == 31000 else c.base_ts)

    def snapshot(hidden):
        config = c.hidden_config if hidden else c.baseline_config
        path = c.hidden_config_path if hidden else c.baseline_config_path
        out = {}

        def cli(*args):
            result = CliRunner().invoke(cli_main, [*args, "--config", str(path), "--json"])
            assert not result.exit_code, result.exception
            return json.loads(result.output)

        def sessions(rows):
            result = {}
            for row in rows:
                if row["username"] in (VISIBLE_GROUP, PLACEHOLDER_GROUP):
                    if hidden:
                        assert not {"last_time", "last_timestamp", "unread_count", "summary"} & row.keys()
                    row = {k: v for k, v in row.items() if k not in
                           {"last_time", "last_timestamp", "unread_count", "summary", "last_msg_sender"}}
                for msg in row.get("recent_messages", []):
                    if msg["server_id"] == 10050:
                        # Compact previews regenerate from checked bodies only with an active policy.
                        expected = ("visible forward " * 20)[:140] if hidden else (
                            "聊天记录 — Reader: " + ("visible forward " * 20)[:60] + "… (共1条)"
                        )
                        assert msg.pop("content") == "[聊天记录] " + expected
                result[row["username"]] = row
            return result

        def groups(rows):
            return sorted((g["username"], g.get("member_count"), g.get("recent_contact_messages"),
                           g.get("latest_contact_message", {}).get("content"))
                          for row in rows for g in row["shared_groups"])

        with HistoryReader(c.decrypted_dir) as reader, authenticated_api_client(
            create_api_app(config=config, reader=reader, api_token=TEST_API_TOKEN)
        ) as client:
            server = create_mcp_server(config=config, reader=reader, journal=c.journal,
                                       recall_archive=c.recall_archive, spotlighting=False)

            def call(tool, **kwargs):
                res = server.call_tool_sync("wechat_core_" + tool, kwargs)
                assert "error" not in res, tool
                return res

            def get(route, **params):
                response = client.get("/api/" + route, params=params)
                assert response.status_code == 200
                return response.json()

            for label, resolve, dossier, relationships in [
                ("mcp", call("resolve_session", query=VISIBLE_GROUP),
                 call("dossier", contact=VISIBLE_USER, format="json"), call("relationships")),
                ("api", get("sessions/resolve", q=VISIBLE_GROUP), get("dossier/" + VISIBLE_USER), get("relationships")),
                ("cli", cli("resolve", VISIBLE_GROUP), cli("dossier", VISIBLE_USER), cli("crm")),
            ]:
                out[label + "_resolve"] = sessions(resolve["candidates"])
                out[label + "_dossier"] = groups([dossier])
                out[label + "_dm"] = dossier["direct_messages"]
                assert dossier["direct_messages"][0]["content"] == visible_forward[:300]
                assert dossier["direct_messages"][1]["content"] == long_quote[:300]
                out[label + "_relationships"] = groups(relationships["contacts"])
                if hidden:
                    for row in [dossier, *relationships["contacts"]]:
                        assert all("last_timestamp" not in g for g in row["shared_groups"])

            if hidden:
                from chatvault_mcp.privacy_scope import SessionMetaIndex

                meta = SessionMetaIndex.build(reader, policy=PrivacyPolicy.from_env_and_config(config))
                assert (VISIBLE_GROUP, "AliceInGroup") not in meta.meta_map[HIDDEN_MEMBER]["group_aliases"]
            for q in ("已隐藏", CANARY_TOKENS["session_summary_grp"], NONEXISTENT_QUERY):
                assert not call("sessions", query=q)["sessions"]
                assert get("chats", q=q) == []
            assert list(sessions(get("chats", q="VisibleTeamRoom"))) == [VISIBLE_GROUP]
            out["sessions"] = sessions(call("sessions")["sessions"])
            out["chats"] = sessions(get("chats"))
            out["unread_sessions"] = sessions(call("sessions", unread_only=True)["sessions"])
            out["unread_chats"] = sessions(get("chats", unread_only=True))
            out["unread"] = sessions(call("unread")["unread_sessions"])
            out["api_unread"] = sessions(get("unread")["sessions"])
            assert get("chats", since_time=c.base_ts + 449) == []
            assert not call("sessions", since=c.base_ts + 449)["sessions"]
            if hidden:
                assert not call("timeline", query="内容已隐藏")["messages"]
            for label, rows in [
                ("messages", call("messages", session=VISIBLE_GROUP, compact=False, include_recalls=False)),
                ("api_messages", get(f"chats/{VISIBLE_GROUP}/messages", compact=False, include_recalls=False)),
                ("context", call("context", session=VISIBLE_GROUP, server_id=c.visible_grp_msg_svrid,
                                 after=50, compact=False)),
            ]:
                out[label] = [(m["server_id"], m["content"]) for m in rows["messages"]]
            if hidden:
                for page in (call("messages", session=VISIBLE_GROUP, compact=True),
                             get(f"chats/{VISIBLE_GROUP}/messages", compact=True)):
                    item = next(m for m in page["messages"] if m["server_id"] == 31031)
                    assert "CheckedBody" in item["content"] and header not in str(item)
            export = tmp_path / f"{hidden}.jsonl"
            cli("export", "jsonl", "--session", VISIBLE_GROUP, "-o", str(export))
            out["export"] = [(m["server_id"], m["content"]) for m in map(json.loads, export.read_text().splitlines())]
            rules = [TriggerRule(name=k, keywords=(kw,), action="log", cooldown_seconds=0)
                     for k, kw in (("public", VISIBLE_GRP_TEXT), ("private", CANARY_TOKENS["merged_inner"]))]
            engine = WatchTriggerEngine(
                reader, rules, state_path=tmp_path / f"trigger-{hidden}.json", self_wxid=SELF_WXID,
                privacy_policy=PrivacyPolicy.from_env_and_config(config), backfill_seconds=86400 * 3,
            )
            out["triggers"] = engine.evaluate_once()["matched"]
            assert out["triggers"] == 1
            out["events"] = call("events", group=VISIBLE_GROUP)["events"]
            out["head"] = json.loads(asyncio.run(server.read_resource(
                f"wechat-core://events/{quote_uri}"
            ))[0].content)["head_cursor"]
            out["recalls"] = call("recall_stats")["total"]
            for name in ("media_inbox", "media_retention"):
                out[name] = [it["server_id"] for it in call(name, session=VISIBLE_GROUP, limit=1)["items"]]
            if hidden:
                assert not call("media_status", group=VISIBLE_GROUP, source_server_id="31030")["found_message"]
                blocked = server.call_tool_sync("wechat_core_media_export", {
                    "resource_id": "default", "session": VISIBLE_GROUP, "source_server_id": "31030",
                })
                assert blocked["error_type"] == "PrivacyPolicyExcluded" and "exported_path" not in blocked
            out["index_stats"] = get("index/stats")["by_kind"]
            for label, hits in [
                ("api_index", get("index/search", q="mediaProbe")["results"]),
                ("mcp_index", call("search_all", query="mediaProbe", include_index=True)["index_results"]),
                ("cli_index", cli("find", "mediaProbe")["index"]),
            ]:
                out[label] = [h["source_id"] for h in hits]
            if hidden:
                _assert_no_leaks(out, label="differential")
            return out

    quote_uri = quote(VISIBLE_GROUP, safe="")
    filtered = snapshot(True)
    with closing(sqlite3.connect(shard)) as db, db:
        for session in (HIDDEN_USER, HIDDEN_TAG_USER, HIDDEN_GROUP):
            db.execute(f'DROP TABLE "{md5_table(session)}"')
        for session in (VISIBLE_GROUP, PLACEHOLDER_GROUP):
            db.execute(f'DELETE FROM "{md5_table(session)}" WHERE real_sender_id IN (3,4,5)')
        db.execute(f'UPDATE "{table}" SET message_content=? WHERE local_id=9', ("[聊天记录] [内容已隐藏]",))
        public = (visible_forward.replace("<recorditem>", "<des /><recorditem>")
                  .replace("visible forward " * 20, "CheckedBody"))
        db.execute(f'UPDATE "{table}" SET message_content=? WHERE local_id=31', (public,))
        for local_id in (5, 30):
            raw = db.execute(f'SELECT message_content FROM "{table}" WHERE local_id=?', (local_id,)).fetchone()[0]
            clean = raw.split("<refermsg>")[0] + "<refermsg/>" + raw.split("</refermsg>")[-1]
            db.execute(f'UPDATE "{table}" SET message_content=? WHERE local_id=?', (clean, local_id))
    with closing(sqlite3.connect(c.decrypted_dir / "contact/contact.db")) as db, db:
        db.execute("DELETE FROM chatroom_member WHERE room_id=2 OR member_id IN (3,4,5)")
        db.execute("DELETE FROM chat_room WHERE id=2")
        db.execute("DELETE FROM contact WHERE id IN (2,3,4,7,9)")
    with closing(sqlite3.connect(c.decrypted_dir / "session/session.db")) as db, db:
        db.execute("DELETE FROM SessionTable WHERE username IN (?,?,?)", (HIDDEN_USER, HIDDEN_TAG_USER, HIDDEN_GROUP))
        db.execute("UPDATE SessionTable SET last_msg_sender='',summary='',unread_count=0,last_timestamp=0 WHERE type=2")
    with closing(sqlite3.connect(c.journal.db_path)) as db, db:
        db.execute("DELETE FROM event_journal WHERE sender_id!=?", (VISIBLE_USER,))
    with closing(sqlite3.connect(c.recall_archive.archive_path)) as db, db:
        db.execute("DELETE FROM recalls WHERE sender_wxid!=?", (VISIBLE_USER,))
    with closing(sqlite3.connect(index.index_path)) as db, db:
        db.execute("DELETE FROM index_entries WHERE source_id!='31000'")
    assert filtered["media_inbox"] == filtered["media_retention"] == filtered["api_index"] == ["31000"]
    assert filtered["index_stats"] == {"voice": 1}
    assert filtered == snapshot(False)


def test_scoped_stats_retries_when_sender_metadata_changes(corpus, tmp_path, monkeypatch):
    import shutil
    import sqlite3

    from chatvault_mcp.privacy_scope import scoped_history_stats

    c = build_privacy_corpus(tmp_path / "stats")
    policy = PrivacyPolicy.from_env_and_config(c.hidden_config)
    with HistoryReader(c.decrypted_dir) as reader:
        before = scoped_history_stats(policy, reader)
        staged = tmp_path / "staged"
        shutil.copyfile(reader.contact_db, staged)
        with closing(sqlite3.connect(staged)) as db, db:
            db.execute("UPDATE contact SET tags=? WHERE username=?", (HIDDEN_TAG_NAME, VISIBLE_USER))
        resolve = reader.sender.resolve

        def publish_after_first_sender(*args):
            result = resolve(*args)
            if staged.exists():
                os.replace(staged, reader.contact_db)
            return result

        monkeypatch.setattr(reader.sender, "resolve", publish_after_first_sender)
        during = scoped_history_stats(policy, reader)
        assert during == scoped_history_stats(policy, reader)
        assert during["messages"] < before["messages"]

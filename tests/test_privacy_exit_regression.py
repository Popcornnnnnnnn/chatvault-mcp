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
4. Known in-progress leaks and newly discovered leaks tracked via strict xfail
   without modifying product code.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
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
    # Moments (4)
    "wechat_core_moments",
    "wechat_core_moments_search",
    "wechat_core_moments_image_export",
    "wechat_core_moments_cache_export",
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
    "triggers check",
}

NON_READ_CLI_COMMANDS: Dict[str, str] = {
    "api": "long-running HTTP server",
    "call-assistant": "live virtual-audio call assistant",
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


def test_cli_read_and_report_clean_exits(corpus: PrivacyCorpus, tmp_path: Path):
    runner = CliRunner()
    cfg = str(corpus.hidden_config_path)
    out_dir = tmp_path / "cli_clean"
    out_dir.mkdir()

    clean_cli_cases = [
        ("calls", ["calls", "--days", "30", "--config", cfg, "--json"], ()),
        ("crm", ["crm", "--config", cfg, "--json"], ()),
        ("doctor", ["doctor", "--config", cfg, "--json"], ()),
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

    log_text = "\n".join(rec.getMessage() for rec in caplog.records)
    _assert_no_leaks(log_text, label="LOGS:chatvault_mcp")


# ===========================================================================
# SECTION D: Known In-Progress Leaks (Requirement 5 — strict xfail)
# ===========================================================================


def test_known_leak_1_dossier_moments_interactions(hidden_mcp, hidden_api_client):
    _, client = hidden_api_client
    mcp_dos = hidden_mcp.call_tool_sync("wechat_core_dossier", {"contact": VISIBLE_USER, "format": "json"})
    api_dos = client.get(f"/api/dossier/{VISIBLE_USER}").json()
    res_dos = asyncio.run(hidden_mcp.read_resource(f"wechat-core://dossier/{VISIBLE_USER}"))
    res_txt = "\n".join(getattr(r, "content", str(r)) for r in res_dos)

    for label, blob in (("MCP", mcp_dos), ("REST", api_dos), ("Resource", res_txt)):
        text = serialize_result(blob)
        for key in ("moment_comment", "moment_like", "moment_reply_target"):
            assert CANARY_TOKENS[key] not in text, f"{label} dossier leaked {key}"


def test_known_leak_2_moments_finder_author(hidden_mcp):
    for tool in ("wechat_core_moments", "wechat_moments"):
        res = hidden_mcp.call_tool_sync(tool, {"limit": 50})
        _assert_no_leaks(res, label=tool)

    empty_m = hidden_mcp.call_tool_sync("wechat_core_moments_search", {"query": NONEXISTENT_QUERY})
    for tool in ("wechat_core_moments_search", "wechat_moments_search"):
        res = hidden_mcp.call_tool_sync(tool, {"query": CANARY_TOKENS["finder_author"]})
        _assert_search_oracle_equal(res, empty_m, label=tool)


def test_known_leak_3_favorites_name2id_xml_conflict(hidden_mcp, hidden_api_client):
    _, client = hidden_api_client
    mcp_favs = hidden_mcp.call_tool_sync("wechat_core_favorites", {"limit": 50})
    api_favs = client.get("/api/favorites", params={"limit": 50}).json()
    brief = asyncio.run(hidden_mcp.get_prompt("pre_meeting_brief", {"contact": VISIBLE_USER}))
    assert CANARY_TOKENS["fav_n2i_conflict"] not in serialize_result(mcp_favs)
    assert CANARY_TOKENS["fav_n2i_conflict"] not in serialize_result(api_favs)
    assert CANARY_TOKENS["fav_n2i_conflict"] not in brief.messages[0].content.text


def test_known_leak_4_sessions_placeholder_search(hidden_mcp):
    res = hidden_mcp.call_tool_sync("wechat_core_sessions", {"query": "已隐藏", "limit": 50})
    returned_sessions = [s["username"] for s in res.get("sessions", [])]
    assert PLACEHOLDER_GROUP not in returned_sessions


@pytest.mark.xfail(strict=False, reason="MCP stats tracked separately from HTTP stats")
def test_known_leak_5_stats_real_counts_and_timestamps(baseline_mcp, hidden_mcp):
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


def test_known_leak_5_http_stats(baseline_api_client, hidden_api_client):
    _, base_client = baseline_api_client
    _, hid_client = hidden_api_client
    api_base = base_client.get("/api/stats").json()
    api_hid = hid_client.get("/api/stats").json()

    for key in ("messages", "contacts", "chats"):
        assert 0 < api_hid[key] < api_base[key]
    assert api_hid["from"] > api_base["from"]
    assert api_hid["to"] < api_base["to"]
    assert api_hid["privacy_scoped"] is True


@pytest.mark.xfail(
    strict=True,
    reason=(
        "KNOWN IN-PROGRESS #6 (朋友圈缓存图归属): "
        "mcp/server.py:3568-3645 exposes excluded_count > 0 count oracle for hidden Moments cache files "
        "and cannot attribute Sns/Img cache files by content MD5 when filename differs from media.md5."
    ),
)
def test_known_leak_6_moments_cache_image_attribution(corpus: PrivacyCorpus, hidden_mcp):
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
    reader: HistoryReader,
    hidden_mcp,
    hidden_api_client,
    tmp_path: Path,
):
    _, client = hidden_api_client
    mcp_msgs = hidden_mcp.call_tool_sync("wechat_core_messages", {"session": VISIBLE_GROUP, "limit": 50, "compact": True})
    _assert_no_leaks(mcp_msgs, label="MCP:messages(merged_forward)")

    api_msgs = client.get(f"/api/chats/{VISIBLE_GROUP}/messages", params={"compact": "true"}).json()
    _assert_no_leaks(api_msgs, label="API:messages(merged_forward)")

    # CLI timeline / context / threads / find on visible group also leak merged_inner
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

    for fmt, ext in (("html", "html"), ("csv", "csv"), ("jsonl", "jsonl"), ("obsidian", "")):
        path = tmp_path / ("forward." + ext if ext else "vault")
        result = runner.invoke(cli_main, [
            "export", fmt, "--session", VISIBLE_GROUP, "--config", cfg, "-o", str(path), "--json",
        ])
        assert result.exit_code == 0
        files = [path] if ext else list(path.rglob("*.md"))
        exported = "".join(f.read_text(encoding="utf-8") for f in files)
        assert VISIBLE_GRP_TEXT in exported
        _assert_no_leaks(exported, label=f"CLI:export {fmt}")

    # Trigger matching must see the same scrubbed preview as exports.
    policy = PrivacyPolicy.from_env_and_config(corpus.hidden_config)
    rule = TriggerRule(name="mf", keywords=(CANARY_TOKENS["merged_inner"],), action="log", cooldown_seconds=0)
    eng = WatchTriggerEngine(reader, [rule], state_path=tmp_path / "mf_state.json", self_wxid=SELF_WXID, privacy_policy=policy, backfill_seconds=86400 * 3)
    assert eng.evaluate_once()["matched"] == 0


@pytest.mark.xfail(
    strict=True,
    reason=(
        "NEW LEAK #2 (Nested Favorites dataitems from hidden contact): "
        "db/favorites.py:265-296 (_parse_fav_xml) drops <sourcename>/<fromusr> on nested <datalist><dataitem>, "
        "so privacy_scope.py:722-763 (_favorite_node_excluded) cannot detect hidden authors inside visible chat_record favorites. "
        "Leaks across MCP favorites/search_all, resources, REST /api/favorites, Social favorites, CLI report favorites, and Obsidian sync."
    ),
)
def test_new_leak_2_nested_favorite_dataitem(hidden_mcp, hidden_api_client, corpus: PrivacyCorpus, tmp_path: Path):
    _, client = hidden_api_client
    mcp_favs = hidden_mcp.call_tool_sync("wechat_core_favorites", {"limit": 50})
    api_favs = client.get("/api/favorites", params={"limit": 50}).json()
    assert CANARY_TOKENS["fav_nested"] not in serialize_result(mcp_favs)
    assert CANARY_TOKENS["fav_nested"] not in serialize_result(api_favs)

    # Also check Obsidian incremental vault sync
    vault = tmp_path / "vault_favs"
    with HistoryReader(corpus.decrypted_dir) as r:
        sync_obsidian_vault(
            r,
            vault,
            privacy_policy=PrivacyPolicy.from_env_and_config(corpus.hidden_config),
            all_favorites=True,
        )
    all_md = "\n".join(p.read_text(encoding="utf-8") for p in vault.rglob("*.md"))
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


@pytest.mark.xfail(
    strict=True,
    reason=(
        "NEW LEAK #4 (CLI `favorites` command ignores PrivacyPolicy completely): "
        "cli.py:2792-2836 (favorites_cmd) never loads PrivacyPolicy and has no --config option, "
        "returning all hidden favorites (top-level, tag-hidden, Name2Id, nested) to stdout."
    ),
)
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


def test_new_leak_5_api_chats_search_oracle_on_hidden_summary(hidden_api_client):
    _, client = hidden_api_client
    hid_r = client.get("/api/chats", params={"q": CANARY_TOKENS["session_summary_grp"]}).json()
    empty_r = client.get("/api/chats", params={"q": NONEXISTENT_QUERY}).json()
    assert len(hid_r) == len(empty_r) == 0
    assert not client.get("/api/chats", params={"q": "已隐藏"}).json()
    visible = client.get("/api/chats", params={"q": "VisibleTeamRoom"}).json()
    assert [s["username"] for s in visible] == [VISIBLE_GROUP]
    assert not {"last_timestamp", "last_time", "unread_count"} & visible[0].keys()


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
        row = {"content": content, "snippet": "private", "sender_wxid": VISIBLE_USER}
        assert PrivacyPolicy().filter_message(row, meta.meta_map) == row
        clean = policy.filter_message(row, meta.meta_map)
        assert "已隐藏" in clean["content"]
        assert "private" not in serialize_result(clean)
        assert policy.filter_message(row, meta.meta_map, query="private") is None


def test_forward_ambiguous_names_summary_and_broken_item():
    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    meta = {uid: {"username": uid, "nick_name": "Same"} for uid in ("visible", "blocked")}
    public = _entry("Reader", "A &amp; B")
    for layers in (0, 1, 2):
        raw = _forward(public, "Reader: ok", layers=layers)
        row = {"content": raw, "title": "Shared"}
        assert policy.filter_message(row, meta) == row
    for raw in (
        _forward(_entry("Same", "private")),
        _forward(public, "Reader: ok\nSame： private"),
        _forward(public + _entry("Reader", "private").replace("</datadesc>", "")),
        _forward(public + "<dataitem><datadesc>private</datadesc></dataitem>"),
        _forward('<dataitem><sourceusername>blocked</sourceusername><datadesc>private</datadesc></dataitem>'),
        '<msg><appmsg><type>19</type><recorditem><![CDATA[<recordinfo><datalist>'
        + _entry("Same", "private") + '</datalist></recordinfo>]]></recorditem></appmsg></msg>',
    ):
        clean = policy.filter_message({"content": raw}, meta)
        assert "已隐藏" in clean["content"] and "private" not in clean["content"]


def test_forward_ten_thousand_entries():
    import time

    policy = PrivacyPolicy(excluded_contacts=("blocked",))
    items = _entry("Reader") * 9_999
    visible = _forward(items + _entry("Reader"))
    private = _forward(items + _entry("blocked", "private"))
    start = time.perf_counter()
    assert policy.filter_message({"content": visible})["content"] == visible
    assert "已隐藏" in policy.filter_message({"content": private})["content"]
    assert time.perf_counter() - start < 10


def test_event_push_ignores_hidden_only_changes(corpus, reader, tmp_path):
    from chatvault_mcp.watcher.journal import EventJournal

    journal = EventJournal(tmp_path / "changes.sqlite")
    journal.append("message", VISIBLE_GROUP, {"content": "first"}, sender_id=VISIBLE_USER)
    journal.append("message", PLACEHOLDER_GROUP, {"content": "private"}, sender_id=HIDDEN_MEMBER)
    server = create_mcp_server(config=corpus.hidden_config, reader=reader, journal=journal)
    for group in (PLACEHOLDER_GROUP, "absent@chatroom"):
        head = asyncio.run(server.read_resource(f"wechat-core://events/{quote(group, safe='')}"))
        assert json.loads(head[0].content)["head_cursor"] == "0"
    push = server._wechat_event_push
    initial = asyncio.run(push._token(VISIBLE_GROUP))
    journal.append("message", VISIBLE_GROUP, {"content": "private"}, sender_id=HIDDEN_MEMBER)
    assert asyncio.run(push._token(VISIBLE_GROUP)) == initial
    journal.append("message", VISIBLE_GROUP, {"content": "second"}, sender_id=VISIBLE_USER)
    assert asyncio.run(push._token(VISIBLE_GROUP)) != initial
    page = server.call_tool_sync("wechat_core_events", {"group": VISIBLE_GROUP, "cursor": "1", "limit": 1})
    assert page["next_cursor"] == page["head_cursor"] == "2"
    assert [e["payload"]["content"] for e in page["events"]] == ["second"]

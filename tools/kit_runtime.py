# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Run only in the temporary wheel environment created by tools.offline_kit."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from tools.kit_contents import InvalidBuild, check

PAGES = {
    "maintenance-about",
    "maintenance-checks",
    "maintenance-caches",
    "rules",
    "editor",
    "review",
    "inbox",
    "recalls",
    "payments",
    "groups",
    "moments",
    "notices",
    "log",
    "links",
    "settings",
}
FEATURES = ("--media-tools", "--action-sandbox", "--social-sandbox")
DESK = ("--desktop-tools",)


def cli(*args, payload=None, exit_code=0) -> dict:
    bin_dir = Path(sys.executable).parent
    command = bin_dir / "chatvault-mcp"
    if not command.exists():
        command = bin_dir / "wechat-mcp"
    result = subprocess.run(
        [command, *args],
        input=json.dumps(payload).encode() if payload is not None else b"",
        capture_output=True,
        timeout=120,
    )
    check(result.returncode == exit_code and not result.stderr, f"Unexpected CLI result for {args[0]} {args[1]}")
    return json.loads(result.stdout)


def registration(root: Path, helper: Path, desk: Path, *, denied=False) -> dict:
    report = cli(
        "maintenance",
        "diagnose",
        "--strict",
        "--profile",
        root,
        "--companion",
        helper,
        "--app",
        desk,
        exit_code=1 if denied else 0,
    )
    check(
        all(report[k] is False for k in ("native_verified", "network_used", "external_dispatch", "client_accessed")),
        "Wrong diagnostic scope",
    )
    codes = {row["id"]: row["code"] for row in report["checks"]}
    expected = dict.fromkeys(("python", "package", "search", "companion", "desktop", "workspace"), "ok")
    if denied:
        expected["workspace"] = "disabled"
    check(codes == expected and report["state"] == ("blocked" if denied else "ready"), "Unexpected startup checks")
    check(report["about"]["version"] == report["about"]["installed_version"], "Stale wheel installation")
    if not denied:
        workspace = next(row for row in report["checks"] if row["id"] == "workspace")
        check(workspace["bound"] and workspace["source"] == "synthetic", "Unexpected registration")
    return report["about"]


@asynccontextmanager
async def server(root: Path, helper: Path, flags: tuple[str, ...], count: int):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = cli("companion", "client-config", "--profile", root, "--companion", helper, *flags)
    (entry,) = params["mcpServers"].values()
    args = [
        "-m",
        "chatvault_mcp.cli",
        "mcp",
        "--connection-profile",
        str(root.resolve()),
        "--companion",
        str(helper.resolve()),
        *flags,
    ]
    check(entry == {"command": sys.executable, "args": args}, "Unexpected generated client configuration")
    process = StdioServerParameters(**entry, env=dict(os.environ))
    async with stdio_client(process) as streams, ClientSession(*streams) as client:
        await client.initialize()
        catalog = (await client.list_tools()).tools
        names = {tool.name for tool in catalog}
        check(
            len(catalog) == len(names) == count
            and not any("maintenance" in name for name in names)
            and not names.intersection(
                {"wechat_core_send_text", "wechat_core_reply_quote", "wechat_core_queue_control"}
            ),
            "Unexpected stdio catalog",
        )
        desktop = {name.removeprefix("wechat_desktop_") for name in names if name.startswith("wechat_desktop_")}
        expected = (
            {"status", "evaluate", "decisions", "recalls", "payments", "notices", "receipt", "route"}
            if DESK[0] in flags
            else set()
        )
        check(desktop == expected, "Unexpected desktop access")
        if FEATURES[0] in flags:
            check(
                {"wechat_social_timeline", "wechat_media_stickers", "wechat_sandbox_state"} <= names,
                "Missing scoped tools",
            )
        yield client, names


async def lookup(client, method: str, **args):
    response = await client.call_tool(method, args)
    check(not response.isError, "Unexpected SDK error")
    return json.loads(response.content[0].text)


async def sdk(roots: list[Path], helper: Path, profiles: list[dict]):
    a, b = roots
    first, second = profiles
    async with server(a, helper, (), 9) as (base, base_names):
        info = await lookup(base, "wechat_core_instances")
        check(
            set(info) == {"schema", "state", "instances", "protocol"}
            and info["protocol"] == 1
            and info["state"] == "ready",
            "Unexpected instance projection",
        )
    async with server(a, helper, FEATURES, 44) as (combined, sandbox_names):
        check((await lookup(combined, "wechat_core_instances"))["state"] == "ready", "Combined profile not ready")
    async with (
        server(a, helper, DESK, 17) as (left, desktop_names),
        server(b, helper, FEATURES + DESK, 52) as (right, combined_names),
    ):
        check(
            combined_names == desktop_names | sandbox_names and base_names == desktop_names & sandbox_names,
            "Tool catalogs differ across registrations",
        )
        for current, expected, other in ((left, first, second), (right, second, first)):
            login = expected["login"]
            info = await lookup(current, "wechat_core_instances")
            (item,) = info["instances"]
            check(
                item["id"] == login["instance"]
                and item["generation"] == login["generation"]
                and item["build"] == "demo-v1"
                and "write" not in item["grants"],
                "Crossed profile",
            )
            status = await lookup(current, "wechat_desktop_status", login=login)
            check(
                status["state"] == "ok"
                and status["account"] == expected["account"]
                and all(status[k] is False for k in ("network_used", "live", "external_dispatch", "native_verified")),
                "Unexpected desktop status",
            )
            for wrong in (other["login"], dict(login, generation=login["generation"] + 1)):
                rejected = await lookup(current, "wechat_desktop_status", login=wrong)
                check(
                    rejected["state"] == "unavailable" and rejected["code"] == "wrong_login", "Expected login isolation"
                )
        cli("companion", "policy", "--profile", a, "--disabled")
        denied = await lookup(left, "wechat_desktop_status", login=first["login"])
        still_ready = await lookup(right, "wechat_desktop_status", login=second["login"])
        check(
            denied["state"] == "unavailable" and denied["code"] == "disabled" and still_ready["state"] == "ok",
            "Revocation changed the wrong profile",
        )
        return {
            "base": len(base_names),
            "desktop": len(desktop_names),
            "sandboxes": len(sandbox_names),
            "combined": len(combined_names),
        }


def frames(folder: Path) -> dict:
    data = json.loads((folder / "check.json").read_bytes())
    names = {f"{lang}-{page}" for lang in ("zh", "en") for page in PAGES} | {"accounts", "locked"}
    check(
        set(data["views"]) == names
        and len(data["views"]) == len(names)
        and data["profiles"] == 2
        and data["startup"] == "ready"
        and data["offscreen"] is True
        and data["maintenance_views"] == 6
        and data["lock_accessibility_presses"] == 2
        and data["menu_checks"] == 20
        and data["players"] == ["moments"]
        and data["native_text_inputs"] > 0
        and data["native_actions"] > 0
        and all(data[k] is False for k in ("external_dispatch", "confirmed", "native_verified", "voiceover_tested")),
        "Incomplete offscreen checks",
    )
    for name in names:
        file = folder / f"{name}.png"
        check(file.stat().st_size > 6000 and file.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", "Missing offscreen image")
    return {
        "views": len(names),
        **{
            key: data[key]
            for key in (
                "lock_accessibility_presses",
                "menu_checks",
                "players",
                "native_text_inputs",
                "native_actions",
                "maintenance_views",
            )
        },
    }


def maintenance(folder: Path, version: str) -> dict:
    """Preserve a synthetic P1 receipt next to the checked cache across CLI restarts."""
    from importlib import import_module

    from chatvault_mcp import update
    from chatvault_mcp.reply import DeliveryState, OutboundLedger, OutboundRequest, SendResult

    home = folder / "home"
    check(Path.home() == home and not list(home.iterdir()), "Expected an empty temporary home")
    for name in ("dispatch", "engine", "ledger", "models", "receipts", "reconcile", "rules", "sources", "transport"):
        module = import_module("chatvault_mcp.reply." + name)
        check(Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), "Unpackaged receipt module")
    check(cli("maintenance", "about")["version"] == version, "Wrong installed version")
    check(cli("maintenance", "diagnose", "--strict")["state"] == "ready", "Default diagnostics failed")
    check(cli("maintenance", "updates")["state"] == "not_checked", "Unexpected ambient update result")
    check(all(row["state"] == "missing" for row in cli("maintenance", "cache")["items"]), "Unexpected cache")
    url = f"https://github.com/{update.REPO}/releases/tag/v{version}"
    supplied = {"tag_name": "v" + version, "draft": False, "prerelease": False, "html_url": url}
    comparison = cli("maintenance", "updates", "--from-stdin", payload=supplied)
    check(
        comparison["state"] == "current" and not comparison["network_used"] and not list(home.iterdir()),
        "Local checks changed the empty home",
    )
    path = update.default_cache_path()
    check(
        path in (home / ".config/chatvault-mcp/update-check.json", home / ".config/wechat-mcp/update-check.json")
        and not path.exists(),
        "Unexpected cache location",
    )
    release = update.ReleaseInfo("v" + version, version, url)
    update.refresh_cache(path, fetch_fn=lambda **_: release)
    target = path.with_name("outbound.sqlite")
    ledger = OutboundLedger(target)
    request = OutboundRequest("fixture", "synthetic-peer", "local evidence only", account_id="synthetic-actor")
    state, row = ledger.claim_for_send(request)
    check(state == "claimed", "Missing synthetic claim")
    ledger.record_result("fixture", SendResult(DeliveryState.UNKNOWN), attempt_id=row["attempt_id"])
    before = ledger.get("fixture")
    attempts = ledger.attempt_history(row["operation_id"])
    review = cli("maintenance", "preview", "release")
    check(review["state"] == "previewed" and review["plan"]["files"] == 1 and path.is_file(), "Unexpected review")
    clear = cli("maintenance", "clear", "--confirm", payload=review)
    check(clear["state"] == "cleared" and not path.exists() and target.is_file(), "Incorrect cache result")
    reopened = OutboundLedger(target)
    check(
        reopened.get("fixture") == before
        and reopened.claim_for_send(request)[0] == "unknown"
        and len(attempts) == 1
        and reopened.attempt_history(row["operation_id"]) == attempts,
        "Unknown receipt changed",
    )
    return {
        "blank_home": "unchanged",
        "comparison": "offline",
        "cleanup": "release_only",
        "receipt_after_restart": "unknown_held",
    }


def snapshot(root: Path, helper: Path, item: dict) -> dict:
    status = cli("companion", "status", "--profile", root, "--companion", helper)
    (selected,) = status["instances"]
    check(
        status["state"] == selected["state"] == "ready"
        and status["source"] == "synthetic"
        and status["native_send"] is False
        and status["read_only"] is True
        and status["account"] == item["account"]
        and selected["id"] == item["login"]["instance"]
        and selected["generation"] == item["login"]["generation"]
        and selected["build"] == "demo-v1"
        and {"read", "events"} <= set(selected["grants"]),
        "Unexpected instance scope",
    )
    return status


def probe(folder: Path, helper: Path, desk: Path, version: str) -> dict:
    import chatvault_mcp

    check(
        sys.prefix != sys.base_prefix
        and Path(chatvault_mcp.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
        and chatvault_mcp.__version__ == version,
        "The wheel must load from the private environment",
    )
    for tool in ("chatvault-mcp", "popcornnn-chatvault-mcp", "wechat-mcp", "popcornnn-wechat-mcp"):
        result = subprocess.run([Path(sys.executable).parent / tool, "--version"], capture_output=True, timeout=30)
        check(
            result.returncode == 0
            and not result.stderr
            and result.stdout.decode().strip() in (f"chatvault-mcp, version {version}", f"wechat-mcp, version {version}"),
            "Installed entry point version mismatch",
        )
    checks = maintenance(folder, version)
    roots = [folder / "alpha", folder / "bravo"]
    profiles = []
    observed = []
    for root in roots:
        item = cli(
            "companion",
            "init-demo",
            "--name",
            root.name,
            "--profile",
            root,
            "--with-desktop",
            "--with-actions",
            "--with-media",
        )
        check(item["source"] == "synthetic" and item["native_send"] is False, "Unsafe demo profile")
        profiles.append(item)
        observed.append(snapshot(root, helper, item))
        info = registration(root, helper, desk)
        examples = cli(
            "companion", "desk", "--profile", root, "--companion", helper, "examples", payload={"login": item["login"]}
        )
        check(examples["new"] > 0 and examples["external_dispatch"] is False, "Missing desktop examples")
    check(
        profiles[0]["account"] != profiles[1]["account"]
        and set(profiles[0]["conversations"]) & set(profiles[1]["conversations"]),
        "Expected overlapping registrations",
    )
    destination = folder / "frames"
    check(
        cli(
            "companion",
            "desktop",
            "--profile",
            roots[0],
            "--profile",
            roots[1],
            "--companion",
            helper,
            "--app",
            desk,
            "--verify-ui",
            destination,
        )
        == {"state": "closed", "profiles": 2, "external_dispatch": False},
        "Desktop still open",
    )
    views = frames(destination)
    for root, expected, prior in zip(roots, profiles, observed, strict=True):
        check(
            snapshot(root, helper, expected) == prior and registration(root, helper, desk) == info,
            "Inconsistent restart",
        )
    tools = asyncio.run(asyncio.wait_for(sdk(roots, helper, profiles), timeout=120))
    registration(roots[0], helper, desk, denied=True)
    registration(roots[1], helper, desk)
    check(snapshot(roots[1], helper, profiles[1]) == observed[1], "Unrelated registration changed")
    return {
        "runtime": {
            k: info[k]
            for k in (
                "version",
                "installed_version",
                "system",
                "system_version",
                "architecture",
                "python",
                "sqlite",
                "companion_protocol",
                "desktop_protocol",
            )
        },
        "maintenance": checks,
        "fixture_build": "demo-v1",
        "profiles": 2,
        "window": views,
        "stdio_tools": tools,
        "observations": [
            {"actor": actor, "capability": name, "result": result}
            for actor in ("synthetic_a", "synthetic_b")
            for name, result in (
                ("startup", "ready"),
                ("restart", "ready"),
                ("desktop_status", "ok"),
                ("cross_profile", "denied"),
                ("wrong_generation", "denied"),
                ("after_a_revoked", "denied" if actor == "synthetic_a" else "ready"),
            )
        ],
    }


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="profiles-") as work:
            base = Path(work).resolve()
            home = base / "home"
            home.mkdir(mode=0o700)
            os.environ.update(
                HOME=str(home),
                CHATVAULT_MCP_NO_UPDATE_CHECK="1",
                WECHAT_MCP_NO_UPDATE_CHECK="1",
            )
            print(json.dumps(probe(base, Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])))
    except InvalidBuild as error:
        raise SystemExit(str(error)) from None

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
"""Drift-guard tests comparing live CLI, MCP, REST, config, and env truth against docs and skills."""

from __future__ import annotations

import ast
from dataclasses import fields as dc_fields
import json
from pathlib import Path
import re
import shlex

import click
from click.testing import CliRunner
from fastapi.testclient import TestClient

from chatvault_mcp import cli, config
from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.demo import create_demo_workspace
from chatvault_mcp.env import env_names
from chatvault_mcp.mcp import metadata as mcp_meta
from chatvault_mcp.mcp.server import create_mcp_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DOC_FILES = sorted(
    [
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "README_EN.md",
        *(PROJECT_ROOT / "docs").glob("*.md"),
        *(PROJECT_ROOT / "skills").rglob("*.md"),
        *(PROJECT_ROOT / "plugins" / "chatvault-mcp").rglob("*.md"),
        *(PROJECT_ROOT / ".agents" / "skills").rglob("*.md"),
    ]
)

# Runtime-derived Config dataclass fields that are not JSON keys in config.json
_DERIVED_CONFIG_FIELDS = frozenset({"wechat_base_dir", "config_file", "source_grant_id"})

# Client-side placeholder env var printed by `companion client-config --transport streamable-http`
_ALLOWED_CLIENT_PLACEHOLDER_ENVS = frozenset({"CHATVAULT_MCP_HTTP_TOKEN"})


def _slugify_github(heading: str) -> str:
    h = heading.strip().lower()
    h = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", h)
    h = re.sub(r"[`*_~]", "", h)
    out = [
        ch
        for ch in h
        if ch.isalnum() or ch in {" ", "-"} or ("\u4e00" <= ch <= "\u9fff")
    ]
    return "".join(out).replace(" ", "-")


def _collect_headings(path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^#{1,6}\s+(.+?)\s*#*$", line)
        if m:
            base = _slugify_github(m.group(1))
            idx = counts.get(base, 0)
            counts[base] = idx + 1
            anchors.add(base if idx == 0 else f"{base}-{idx}")
    return anchors


def _collect_cli_options(
    cmd: click.BaseCommand, prefix: tuple[str, ...] = ()
) -> dict[str, set[str]]:
    opts = {"--help"}
    for param in cmd.params:
        if isinstance(param, click.Option):
            opts.update(param.opts)
            opts.update(param.secondary_opts)
    out = {" ".join(prefix): opts}
    if isinstance(cmd, click.Group):
        for name, sub in sorted(cmd.commands.items()):
            out.update(_collect_cli_options(sub, prefix + (name,)))
    return out


def _collect_code_env_vars() -> set[str]:
    env_funcs = {
        "get_env",
        "get_env_raw",
        "get_env_with_source",
        "has_env",
        "has_env_prefix",
        "click_envvars",
        "env_names",
        "env_prefixes",
    }
    found: set[str] = set()
    swift_scripts = PROJECT_ROOT / "scripts"
    if swift_scripts.is_dir():
        for swift in sorted(swift_scripts.rglob("*.swift")):
            text = swift.read_text(encoding="utf-8")
            for m in re.finditer(r'"((?:CHATVAULT|WECHAT|ONEBOT)_[A-Z0-9_]+)"', text):
                found.add(m.group(1))
    for py in sorted((PROJECT_ROOT / "src" / "chatvault_mcp").rglob("*.py")):
        text = py.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn_name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (node.func.attr if isinstance(node.func, ast.Attribute) else None)
                )
                if fn_name in env_funcs:
                    for arg in node.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            found.add(arg.value)
        for m in re.finditer(r'["\']((?:CHATVAULT|WECHAT|ONEBOT)_[A-Z0-9_]+)["\']', text):
            found.add(m.group(1))
    return found


def test_docs_relative_links_and_anchors_exist() -> None:
    """Assert every internal relative link and heading anchor in docs and skills resolves."""
    headings_cache: dict[Path, set[str]] = {}
    link_re = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
    broken: list[str] = []

    for path in DOC_FILES:
        rel = path.relative_to(PROJECT_ROOT)
        in_fence = False
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in link_re.finditer(line):
                target = m.group(1).strip()
                if target.startswith(("http://", "https://", "mailto:", "file://")):
                    continue
                if " " in target and not target.startswith("#"):
                    target = target.split(" ", 1)[0]
                if target.startswith("#"):
                    anchor = target[1:]
                    headings_cache.setdefault(path, _collect_headings(path))
                    if anchor not in headings_cache[path]:
                        broken.append(f"{rel}:{lineno} -> {target}")
                else:
                    file_part, _, anchor = target.partition("#")
                    resolved = (path.parent / file_part).resolve()
                    if not resolved.exists():
                        broken.append(f"{rel}:{lineno} -> {target}")
                    elif anchor and resolved.is_file() and resolved.suffix == ".md":
                        headings_cache.setdefault(resolved, _collect_headings(resolved))
                        if anchor not in headings_cache[resolved]:
                            broken.append(f"{rel}:{lineno} -> {target}")

    assert not broken, f"Broken doc links/anchors: {broken}"


async def test_docs_mcp_tools_and_params_match_server(monkeypatch) -> None:
    """Compare the reference with the input schemas advertised to clients, including opt-in reads."""
    for name in env_names("CHATVAULT_MCP_TOOLSETS"):
        monkeypatch.delenv(name, raising=False)
    full_srv = create_mcp_server(demo_mode=True, core_only=False, read_only=False)
    core_srv = create_mcp_server(demo_mode=True, core_only=True, read_only=False)
    all_srv = create_mcp_server(demo_mode=True, toolsets="all", core_only=False, read_only=False)
    full_tools = {tool.name for tool in await full_srv.list_tools()}
    core_tools = {tool.name for tool in await core_srv.list_tools()}
    all_tools = {tool.name: tool for tool in await all_srv.list_tools()}

    tools_md = (PROJECT_ROOT / "docs" / "TOOLS.md").read_text(encoding="utf-8")
    core_sec = tools_md.split("## Core FastMCP Tools")[1].split("## Legacy Alias Tools")[0]
    rows = dict(re.findall(r"^\| `(wechat_core_\w+)` \| ([^|]+)\|", core_sec, re.MULTILINE))
    assert rows.keys() == {name for name in all_tools if name.startswith("wechat_core_")}
    legacy_sec = tools_md.split("## Legacy Alias Tools")[1].split("## Resource Push Protocol")[0]
    assert set(re.findall(r"^\| `(wechat_\w+)` \|", legacy_sec, re.MULTILINE)) == full_tools - core_tools

    for name, row in rows.items():
        schema = all_tools[name].inputSchema
        params = re.findall(r"`(\w+): ([^`]+)`( \(req\))?", row)
        assert {key for key, _, _ in params} == schema["properties"].keys(), name
        assert {key for key, _, req in params if req} == set(schema.get("required", [])), name
        for key, spec, req in params:
            if not req:
                _, _, value = spec.partition(" = ")
                default = ast.literal_eval(value) if value else None
                assert default == schema["properties"][key]["default"], (name, key)

    # Verify tool counts in active front-door docs match live counts
    full_n = len(full_tools)
    core_n = len(core_tools)
    for label, options in (
        ("No flags", {}),
        ("`--core-only`", {"core_only": True}),
        ("`--toolsets default` (alias of `triage`)", {"toolsets": "default"}),
        ("`--toolsets core`", {"toolsets": "core"}),
        ("`--toolsets all`", {"toolsets": "all"}),
    ):
        count = len(mcp_meta.resolve_allowed_tools(**options))
        reads = len(mcp_meta.resolve_allowed_tools(**options, read_only=True))
        assert f"| {label} | {count} | {reads} |" in core_sec
    assert f"({core_n} Tools)" in tools_md
    assert f"{full_n}/{core_n}" in (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert f"{full_n}/{core_n}" in (PROJECT_ROOT / "README_EN.md").read_text(encoding="utf-8")

    # Verify no unknown wechat_* MCP tool names appear across docs and skills
    known_tools = set(mcp_meta.TOOL_ANNOTATIONS) | set(all_tools)
    tool_re = re.compile(
        r"\b(wechat_(?:core|media|sandbox|desktop|social)_[a-z0-9_]+|"
        r"wechat_(?:stats|chats|messages|search|contacts|sync|moments|"
        r"moments_search|moments_image_export|moments_cache_export))\b"
    )
    unknown: list[str] = []
    for path in DOC_FILES:
        rel = path.relative_to(PROJECT_ROOT)
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for m in tool_re.finditer(line):
                if m.group(1) not in known_tools:
                    unknown.append(f"{rel}:{lineno} -> {m.group(1)}")
    assert not unknown, f"Unknown MCP tool names in docs/skills: {unknown}"


def test_docs_rest_routes_match_api_server(tmp_path: Path) -> None:
    """Exercise documented GET examples in-process. Never invoke the sync endpoint."""
    ws = create_demo_workspace(tmp_path)
    app = create_api_app(config=ws.config, api_token="demo")
    tools_md = (PROJECT_ROOT / "docs" / "TOOLS.md").read_text(encoding="utf-8")
    examples = re.findall(r"`(GET|POST) (/api/[^`]+)`", tools_md)
    routes = {
        (method, route.path)
        for route in app.routes
        if route.path.startswith("/api/")
        for method in route.methods
    }
    assert {(method, url.partition("?")[0]) for method, url in examples} == routes
    with TestClient(app, headers={"Authorization": "Bearer demo"}) as client:
        for method, url in examples:
            if method == "GET":
                path = url.format(username=ws.sessions[0], contact=ws.sessions[0]).replace("<query>", "demo")
                assert client.get(path).status_code == 200, url


def test_docs_config_keys_and_env_vars_match_code() -> None:
    """Assert Config keys and primary CHATVAULT_* env vars are documented in docs/CONFIG.md."""
    cfg_md = (PROJECT_ROOT / "docs" / "CONFIG.md").read_text(encoding="utf-8")
    example_cfg = json.loads((PROJECT_ROOT / "config.example.json").read_text(encoding="utf-8"))

    missing_in_doc = [
        f.name
        for f in dc_fields(config.Config)
        if f.name not in _DERIVED_CONFIG_FIELDS and f.name not in cfg_md
    ]
    missing_in_example = [
        f.name
        for f in dc_fields(config.Config)
        if f.name not in _DERIVED_CONFIG_FIELDS and f.name not in example_cfg
    ]
    assert not missing_in_doc, f"Config fields missing from docs/CONFIG.md: {missing_in_doc}"
    assert not missing_in_example, f"Config fields missing from config.example.json: {missing_in_example}"

    code_envs = _collect_code_env_vars()
    undocumented_envs = sorted(
        var
        for var in code_envs
        if var.startswith("CHATVAULT_") and not var.endswith("_") and var not in cfg_md
    )
    assert not undocumented_envs, f"CHATVAULT_* env vars missing from docs/CONFIG.md: {undocumented_envs}"

    known_expanded: set[str] = set(_ALLOWED_CLIENT_PLACEHOLDER_ENVS)
    for var in code_envs:
        if not var.endswith("_"):
            known_expanded.update(env_names(var))

    env_re = re.compile(r"\b((?:CHATVAULT|WECHAT|ONEBOT)_[A-Z0-9_]+)\b")
    unknown_envs: list[str] = []
    for path in DOC_FILES:
        rel = path.relative_to(PROJECT_ROOT)
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for m in env_re.finditer(line):
                var = m.group(1)
                if var.endswith("_") or var in {"CHATVAULT_MCP", "WECHAT_MCP"}:
                    continue
                if var not in known_expanded:
                    unknown_envs.append(f"{rel}:{lineno} -> {var}")
    assert not unknown_envs, f"Unknown env vars in docs/skills: {unknown_envs}"


def test_documented_offline_sync_demo_is_reproducible(tmp_path, monkeypatch) -> None:
    doc = (PROJECT_ROOT / "docs/E2E_SYNC.md").read_text(encoding="utf-8")
    example = re.search(r"```sh\nchatvault-mcp e2e-sync demo\n```.*?```json\n(.*?)\n```", doc, re.S)
    assert example
    expected = json.loads(example.group(1))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    runner = CliRunner()
    snapshot_options = ["--state-dir", str(tmp_path / "client"), "--relay", str(tmp_path / "relay"), "--passphrase-stdin"]
    for options in ([], snapshot_options):
        result = runner.invoke(cli.main, ["e2e-sync", *options, "demo"], env=env)
        assert result.exit_code == 0, result.output
        assert result.output == json.dumps(expected, sort_keys=True) + "\n"
        assert not list(tmp_path.iterdir())


def test_docs_cli_invocations_match_click_commands() -> None:
    """Assert documented `chatvault-mcp` commands and flags exist on the Click CLI."""
    cmd_opts = _collect_cli_options(cli.main)
    root_opts = cmd_opts[""]
    issues: list[str] = []

    def check_line(rel: Path, lineno: int, cmd_line: str) -> None:
        if " # " in cmd_line:
            cmd_line = cmd_line.split(" # ", 1)[0]
        for sep in (" | ", " && ", " || ", " ; ", " > ", " 2>", " < "):
            if sep in cmd_line:
                cmd_line = cmd_line.split(sep, 1)[0]
        try:
            tokens = shlex.split(cmd_line)
        except ValueError:
            return
        idx = next((i for i, t in enumerate(tokens) if t in {"chatvault-mcp", "wechat-mcp"}), None)
        if idx is None:
            return
        rest = tokens[idx + 1 :]
        if not rest:
            return
        j = 0
        while j < len(rest) and rest[j].startswith("-"):
            opt = rest[j].split("=", 1)[0]
            if opt not in root_opts:
                issues.append(f"{rel}:{lineno}: unknown root opt `{opt}` in `{cmd_line}`")
            j += 2 if ("=" not in rest[j] and opt in {"--config", "-c"}) else 1
        path_parts: list[str] = []
        while j < len(rest) and not rest[j].startswith("-"):
            cand = " ".join([*path_parts, rest[j]])
            if cand in cmd_opts:
                path_parts.append(rest[j])
                j += 1
            else:
                break
        if not path_parts:
            if j < len(rest) and not rest[j].startswith(("-", "<", "[")):
                issues.append(f"{rel}:{lineno}: unknown subcommand `{rest[j]}` in `{cmd_line}`")
            return
        valid_opts = cmd_opts[" ".join(path_parts)]
        if rel == Path("docs/TOOLS.md") and len(path_parts) == 1:
            cmd = cli.main.commands[path_parts[0]]
            defaults = {opt: p.default for p in cmd.params if isinstance(p, click.Option) for opt in p.opts}
            for opt, value in re.findall(r"\[(--?[\w-]+) (\d+(?:\.\d+)?)\]", cmd_line):
                if defaults.get(opt) != float(value):
                    issues.append(f"{rel}:{lineno}: {cmd.name} {opt} default is {defaults.get(opt)}, not {value}")
        while j < len(rest):
            tok = rest[j].lstrip("[(")
            if tok == "--":
                break
            if tok.startswith("-") and tok != "-" and not re.match(r"^-\d", tok):
                for opt in re.split(r"[/|](?=-)", tok.rstrip(".,;)]}").split("=", 1)[0]):
                    if opt not in valid_opts and opt not in {"--...", "-..."}:
                        issues.append(f"{rel}:{lineno}: unknown opt `{opt}` on `{' '.join(path_parts)}`")
            else:
                cand = " ".join([*path_parts, tok])
                if cand in cmd_opts:
                    path_parts.append(tok)
                    valid_opts = cmd_opts[cand]
            j += 1

    inline_re = re.compile(r"`((?:uvx\s+[^`]*?)?(?:chatvault-mcp|wechat-mcp)\s+[^`]+)`")
    for path in DOC_FILES:
        rel = path.relative_to(PROJECT_ROOT)
        in_fence = False
        fence_lang = ""
        lines = enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        for lineno, line in lines:
            stripped = line.strip()
            if stripped.startswith("```"):
                if not in_fence:
                    in_fence = True
                    fence_lang = stripped[3:].strip().lower()
                else:
                    in_fence = False
                    fence_lang = ""
                continue
            if in_fence:
                if fence_lang in {"", "bash", "sh", "zsh", "shell", "console", "powershell", "cmd"}:
                    if re.match(r"^\s*(?:\$\s*)?(?:uvx\s+.*?)?(?:chatvault-mcp|wechat-mcp)\b", line):
                        while line.endswith("\\"):
                            line = line[:-1] + next(lines, (None, ""))[1]
                        check_line(rel, lineno, re.sub(r"^\s*\$\s*", "", line).strip())
            else:
                for m in inline_re.finditer(line):
                    check_line(rel, lineno, m.group(1))

    assert not issues, f"CLI command/option drift in docs/skills: {issues}"

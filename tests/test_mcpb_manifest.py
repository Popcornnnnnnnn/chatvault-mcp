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
"""Schema, pyproject parity, and brand-neutrality validation for mcpb/manifest.json."""

from __future__ import annotations

import json
from pathlib import Path
import re

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = PROJECT_ROOT / "pyproject.toml"
MCPB_MANIFEST_PATH = PROJECT_ROOT / "mcpb" / "manifest.json"

_VALID_USER_CONFIG_TYPES = {"string", "number", "boolean", "directory", "file"}
_VALID_SERVER_TYPES_0_3 = {"node", "python", "binary"}
_VALID_PLATFORMS = {"darwin", "win32", "linux"}
_USER_CONFIG_REF_RE = re.compile(r"\$\{user_config\.([A-Za-z0-9_]+)\}")
_STRICT_BRAND_RE = re.compile(r"(wechat|weixin|local-first|微信)", re.IGNORECASE)


def _load_pyproject_project() -> dict[str, str]:
    raw = PYPROJECT_PATH.read_text(encoding="utf-8")
    try:
        import tomllib

        data = tomllib.loads(raw)
        project = data["project"]
        return {
            "name": project["name"],
            "version": project["version"],
            "license": project["license"]["text"],
            "repository": project["urls"]["Repository"],
        }
    except ModuleNotFoundError:
        name = re.search(r'^name\s*=\s*"([^"]+)"', raw, re.MULTILINE)
        version = re.search(r'^version\s*=\s*"([^"]+)"', raw, re.MULTILINE)
        license_text = re.search(r'^license\s*=\s*\{\s*text\s*=\s*"([^"]+)"\s*\}', raw, re.MULTILINE)
        repository = re.search(r'^Repository\s*=\s*"([^"]+)"', raw, re.MULTILINE)
        assert name and version and license_text and repository
        return {
            "name": name.group(1),
            "version": version.group(1),
            "license": license_text.group(1),
            "repository": repository.group(1),
        }


def test_mcpb_manifest_schema_and_pyproject_parity() -> None:
    """Validate mcpb/manifest.json conforms to MCPB 0.3 schema and tracks pyproject.toml."""
    assert MCPB_MANIFEST_PATH.is_file(), "Missing mcpb/manifest.json"
    raw_text = MCPB_MANIFEST_PATH.read_text(encoding="utf-8")
    manifest = json.loads(raw_text)
    project = _load_pyproject_project()

    # Core MCPB 0.3 metadata
    assert manifest["manifest_version"] == "0.3"
    assert manifest["name"] == "chatvault-mcp"
    assert manifest["display_name"] == "ChatVault MCP"
    assert manifest["version"] == project["version"]
    assert isinstance(manifest["description"], str) and len(manifest["description"]) >= 20
    assert manifest["license"] == project["license"] == "GPL-3.0-or-later"

    author = manifest["author"]
    assert isinstance(author, dict)
    assert isinstance(author.get("name"), str) and author["name"].strip()
    assert author.get("url") == project["repository"]

    repo = manifest["repository"]
    assert isinstance(repo, dict)
    assert repo["type"] == "git"
    assert repo["url"] == project["repository"]
    assert manifest["homepage"] == project["repository"]

    # Compatibility metadata
    compat = manifest["compatibility"]
    assert isinstance(compat, dict)
    assert isinstance(compat.get("platforms"), list) and compat["platforms"]
    assert set(compat["platforms"]).issubset(_VALID_PLATFORMS)
    assert {"darwin", "win32"}.issubset(set(compat["platforms"]))
    assert isinstance(compat.get("runtimes", {}).get("python"), str)

    # Server definition & uvx launch command
    server = manifest["server"]
    assert isinstance(server, dict)
    assert server["type"] in _VALID_SERVER_TYPES_0_3
    assert isinstance(server.get("entry_point"), str) and server["entry_point"].strip()

    mcp_cfg = server["mcp_config"]
    assert mcp_cfg["command"] == "uvx"
    assert mcp_cfg["args"] == [
        "--from",
        project["name"],
        "chatvault-mcp",
        "mcp",
        "--transport",
        "stdio",
        "--core-only",
    ]
    assert isinstance(mcp_cfg.get("env"), dict)

    # GUI user_config schema & placeholder integrity
    user_config = manifest["user_config"]
    assert isinstance(user_config, dict)
    expected_fields = {
        "config_path": "file",
        "demo": "boolean",
        "excluded_contacts": "string",
    }
    assert set(user_config.keys()) == set(expected_fields.keys())
    for key, expected_type in expected_fields.items():
        assert key in user_config, f"Missing user_config field: {key}"
        spec = user_config[key]
        assert isinstance(spec, dict)
        assert spec["type"] == expected_type
        assert spec["type"] in _VALID_USER_CONFIG_TYPES
        assert isinstance(spec.get("title"), str) and spec["title"].strip()
        assert isinstance(spec.get("description"), str) and spec["description"].strip()
        assert isinstance(spec.get("required"), bool)

    assert user_config["excluded_contacts"].get("sensitive") is True
    assert mcp_cfg["env"]["CHATVAULT_MCP_DEMO"] == "${user_config.demo}"

    # Every ${user_config.<k>} placeholder in env must reference a declared user_config key
    referenced_keys = set()
    for env_key, env_val in mcp_cfg["env"].items():
        assert isinstance(env_key, str) and env_key.startswith("CHATVAULT_")
        assert isinstance(env_val, str)
        for match in _USER_CONFIG_REF_RE.finditer(env_val):
            referenced_keys.add(match.group(1))
    assert referenced_keys == set(expected_fields.keys())


def test_mcpb_manifest_env_keys_wired_in_src() -> None:
    """Assert every env var declared in mcpb/manifest.json is actually read in src/chatvault_mcp/."""
    manifest = json.loads(MCPB_MANIFEST_PATH.read_text(encoding="utf-8"))
    env_map = manifest["server"]["mcp_config"]["env"]
    assert env_map, "mcp_config.env must not be empty"

    src_root = PROJECT_ROOT / "src" / "chatvault_mcp"
    src_corpus = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(src_root.rglob("*.py"))
    )
    missing = [key for key in env_map if key not in src_corpus]
    assert not missing, f"Unwired env var(s) in mcpb/manifest.json not found in src/chatvault_mcp/: {missing}"


def test_mcpb_manifest_neutral_brand_wording() -> None:
    """Assert mcpb/manifest.json keeps neutral public wording with zero restricted terms."""
    raw_text = MCPB_MANIFEST_PATH.read_text(encoding="utf-8")
    hits = _STRICT_BRAND_RE.findall(raw_text)
    assert not hits, f"Unexpected brand wording in mcpb/manifest.json: {hits}"

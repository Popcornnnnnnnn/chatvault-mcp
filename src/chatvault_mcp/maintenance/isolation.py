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

"""Compare effective storage for two explicitly selected legacy MCP configurations."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys
import unicodedata

from chatvault_mcp.companion.profile import ConnectionProblem, private_bytes
from chatvault_mcp.config import WeChatConfigError, resolve_config, resolve_imported_archive_path
from chatvault_mcp.env import get_env
from chatvault_mcp.maintenance.common import MaintenanceError, document, require
from chatvault_mcp.send import resolve_outbound_ledger_path

_FIELDS = ("keys_file", "decrypted_dir", "runtime_dir", "decoded_image_dir", "media_export_dir", "audio_export_dir")
_OPTIONAL = ("recall_archive_path", "imported_archive_path")
_LIMIT = 256 * 1024


@dataclass(frozen=True)
class Location:
    parts: tuple[str, ...]
    identity: tuple[int, int] | None

    @classmethod
    def inspect(cls, path: Path) -> Location:
        absolute = path.resolve()
        # Catch APFS case and Unicode aliases even before either directory exists.
        parts = absolute.parts
        if sys.platform == "darwin":
            parts = tuple(unicodedata.normalize("NFD", part.casefold()) for part in parts)
        try:
            info = absolute.stat()
        except FileNotFoundError:
            return cls(parts, None)
        return cls(parts, (info.st_dev, info.st_ino))

    def overlaps(self, other: Location) -> bool:
        common = min(len(self.parts), len(other.parts))
        if self.identity is not None and self.identity == other.identity:
            return True
        return self.parts[:common] == other.parts[:common]


def _locations(path: Path, raw: bytes) -> dict[str, Location]:
    config = document(raw, _LIMIT)
    require(isinstance(config.get("db_dir"), str) and config["db_dir"].strip(), "explicit_db_dir_required")
    require(not get_env("CHATVAULT_WXID") or get_env("CHATVAULT_DB_DIR"), "implicit_discovery_disabled")
    keys = ("db_dir", "wxid", *_FIELDS, *_OPTIONAL)
    require(all(config.get(k) is None or isinstance(config[k], str) for k in keys), "invalid_config")
    # The explicit source keeps account discovery off even if the file changes.
    db = get_env("CHATVAULT_DB_DIR") or config["db_dir"]
    cfg = resolve_config(path, {k: config[k] for k in keys if k in config}, db_dir=db)
    http_token = get_env("CHATVAULT_MCP_HTTP_TOKEN_FILE")
    paths = {
        "mcp_http_token": Path(http_token).expanduser() if http_token else cfg.runtime_dir / "mcp-http-token",
        "api_token": cfg.runtime_dir / "api-token",
        "config_file": path,
        "wechat_base_dir": cfg.wechat_base_dir,
        **{name: getattr(cfg, name) for name in _FIELDS},
        "imported_archive_path": resolve_imported_archive_path(cfg),
        "recall_archive_path": cfg.recall_archive_path or cfg.decrypted_dir / "recall-archive.sqlite",
        "outbound_ledger": resolve_outbound_ledger_path(cfg),
    }
    return {name: Location.inspect(value) for name, value in paths.items()}


def compare_storage(left: Path, right: Path) -> dict:
    """Check only configured paths. No account discovery, data reads or directory creation."""
    require(os.name == "posix", "unsupported")
    try:
        inputs = [(p, private_bytes(p, _LIMIT)) for p in (left, right)]
        a, b = [_locations(path, data) for path, data in inputs]
        for (path, data), locations in zip(inputs, (a, b)):
            require(private_bytes(path, _LIMIT) == data, "config_changed")
            require(_locations(path, data) == locations, "storage_changed")
    except (ConnectionProblem, OSError, RuntimeError, WeChatConfigError):
        raise MaintenanceError("storage_check_unavailable") from None
    conflicts = [
        {"left": name, "right": other}
        for name, location in a.items()
        for other, destination in b.items()
        if location.overlaps(destination)
    ]
    return {
        "state": "blocked" if conflicts else "ready",
        "scope": "configured_paths_only",
        "checked": list(a),
        "conflicts": conflicts,
        "native_verified": False,
        "external_dispatch": False,
    }

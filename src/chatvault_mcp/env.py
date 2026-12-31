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

"""Centralized environment variable lookup with ``CHATVAULT_*`` -> ``WECHAT_*`` fallback."""
from __future__ import annotations

import os
from typing import Mapping

ENV_PREFIX = "CHATVAULT_"
LEGACY_ENV_PREFIX = "WECHAT_"


def _canonical_pair(name: str) -> tuple[str, str | None]:
    if name.startswith(ENV_PREFIX):
        return name, LEGACY_ENV_PREFIX + name[len(ENV_PREFIX) :]
    if name.startswith(LEGACY_ENV_PREFIX):
        return ENV_PREFIX + name[len(LEGACY_ENV_PREFIX) :], name
    return name, None


def env_names(*names: str) -> tuple[str, ...]:
    """Return all primary ``CHATVAULT_*`` names followed by legacy ``WECHAT_*`` aliases."""
    primary: list[str] = []
    legacy: list[str] = []
    for name in names:
        canon, old = _canonical_pair(name)
        if canon not in primary:
            primary.append(canon)
        if old and old not in legacy:
            legacy.append(old)
    return tuple(primary + legacy)


def env_prefixes(*prefixes: str) -> tuple[str, ...]:
    """Expand ``CHATVAULT_*`` prefixes to include their legacy ``WECHAT_*`` counterparts."""
    return env_names(*prefixes)


def click_envvars(*names: str) -> list[str]:
    """Return an ordered list of env var names suitable for Click ``envvar=``."""
    return list(env_names(*names))


def get_env_raw(
    *names: str,
    default: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Return the first present env value (even if empty), checking ``CHATVAULT_*`` before ``WECHAT_*``."""
    env_map = os.environ if env is None else env
    for key in env_names(*names):
        if key in env_map:
            return env_map[key]
    return default


def get_env(
    *names: str,
    default: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Return the first non-empty env value, checking ``CHATVAULT_*`` before ``WECHAT_*``."""
    env_map = os.environ if env is None else env
    for key in env_names(*names):
        val = env_map.get(key)
        if val:
            return val
    return default


def get_env_with_source(
    *names: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Return ``(value, matched_env_name)`` for the first non-empty match."""
    env_map = os.environ if env is None else env
    for key in env_names(*names):
        val = env_map.get(key)
        if val:
            return val, key
    return None, None


def has_env(*names: str, env: Mapping[str, str] | None = None) -> bool:
    """Return True if any primary or legacy env name is present in *env*."""
    env_map = os.environ if env is None else env
    return any(key in env_map for key in env_names(*names))


def has_env_prefix(
    *prefixes: str,
    env: Mapping[str, str] | None = None,
    require_truthy: bool = False,
) -> bool:
    """Return True if any env var starts with any primary or legacy prefix."""
    env_map = os.environ if env is None else env
    expanded = env_prefixes(*prefixes)
    for key, val in env_map.items():
        if key.startswith(expanded) and (not require_truthy or bool(val)):
            return True
    return False


_BIZ_MESSAGES_DISABLED = frozenset({"0", "false", "off", "no"})


def include_biz_messages(*, env: Mapping[str, str] | None = None) -> bool:
    """Include service-account shards by default; set 0/false/off to exclude them."""
    raw = get_env("CHATVAULT_INCLUDE_BIZ_MESSAGES", env=env)
    if raw is None:
        return True
    return str(raw).strip().lower() not in _BIZ_MESSAGES_DISABLED

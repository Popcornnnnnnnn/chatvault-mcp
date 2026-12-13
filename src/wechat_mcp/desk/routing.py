# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Only strict HTTP(S) site decisions. The router has no fetch, open or download path."""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator

from wechat_mcp.companion.profile import ConnectionProblem, StrictRecord
from wechat_mcp.desk.events import distinct
from wechat_mcp.social.scope import require

Destination = Literal["browser", "side", "window"]
PageKind = Literal["article", "website"]


def site(host: str) -> str:
    if not host or any(not c.isprintable() or c.isspace() for c in host):
        raise ValueError("Invalid site")
    host = host.removesuffix(".").encode("idna").decode().lower()
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or not re.fullmatch("[a-z][a-z0-9-]*", labels[-1]):
        raise ValueError("Use an exact domain")
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name) for name in labels):
        raise ValueError("Invalid domain")
    return host


def host_of(url: str) -> str:
    try:
        return _host(url)
    except ValueError:
        raise ConnectionProblem("invalid_link") from None


def _host(url: str) -> str:
    require(
        0 < len(url) <= 2048 and not any(c.isspace() or not c.isprintable() or c == "\\" for c in url), "invalid_link"
    )
    parsed = urlsplit(url)
    require(parsed.scheme in ("http", "https") and parsed.hostname and not "@" in parsed.netloc, "invalid_link")
    require(
        parsed.port in (None, 443 if parsed.scheme == "https" else 80) and not parsed.netloc.endswith(":"),
        "invalid_link",
    )
    return site(parsed.hostname)


class SiteRule(StrictRecord):
    host: str
    destination: Destination
    enabled: bool = True

    @field_validator("host")
    @classmethod
    def normalize(cls, name):
        return site(name)


class Routes(StrictRecord):
    article: Destination = "side"
    website: Destination = "browser"
    sites: list[SiteRule] = Field(default_factory=list, max_length=128)

    @model_validator(mode="after")
    def valid(self):
        distinct([r.host for r in self.sites])
        return self

    def choose(self, url: str, kind: PageKind) -> dict:
        host = host_of(url)
        match = next((rule for rule in self.sites if rule.host == host and rule.enabled), None)
        return {
            "host": host,
            "kind": kind,
            "destination": match.destination if match else getattr(self, kind),
            "site_override": match is not None,
            "opened": False,
        }

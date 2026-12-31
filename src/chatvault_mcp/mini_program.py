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

"""Shared parsing helpers for WeChat type=49 mini-program cards."""
from __future__ import annotations

from typing import Any, Dict, Optional
import xml.etree.ElementTree as ET

MINI_PROGRAM_APP_TYPES = frozenset({"33", "36", "40", "44"})


def sanitize_pagepath(path: Any) -> str:
    """Drop query strings and fragments from a mini-program page path."""
    raw = str(path).strip() if path is not None else ""
    return raw.partition("?")[0].partition("#")[0]


def _find_appmsg(root: ET.Element) -> Optional[ET.Element]:
    if root.tag == "appmsg":
        return root
    app = root.find("appmsg")
    if app is None:
        app = root.find(".//appmsg")
    return app


def _find_weappinfo(root: ET.Element, app: ET.Element) -> Optional[ET.Element]:
    weapp = app.find("weappinfo")
    if weapp is None:
        weapp = root.find(".//weappinfo")
    return weapp


def is_mini_program_appmsg(root: ET.Element, subtype: Any = 0) -> bool:
    """Classify a parsed appmsg envelope using XML type, DB subtype, or weappinfo."""
    app = _find_appmsg(root)
    if app is None:
        return False
    app_type = (app.findtext("type") or "").strip()
    if app_type in ("", "0"):
        app_type = str(subtype or "").strip()
    if app_type in MINI_PROGRAM_APP_TYPES:
        return True
    if app_type in ("", "0", "5") and app.find("mmreader") is not None:
        # Link envelopes may carry fallback articles. Ignore empty placeholders
        # and mini-program links nested inside individual articles.
        return bool(_text(app.find("weappinfo"), "appid", "username", "pagepath"))
    if app_type not in ("", "0"):
        return False
    return _find_weappinfo(root, app) is not None


def _text(el: Optional[ET.Element], *paths: str) -> str:
    if el is None:
        return ""
    for path in paths:
        val = el.findtext(path)
        if val and val.strip():
            return val.strip()
    return ""


def extract_mini_program_info(root: ET.Element) -> Dict[str, str]:
    """Return non-empty safe display and search fields for a mini-program appmsg."""
    app = _find_appmsg(root)
    if app is None:
        return {}
    weapp = _find_weappinfo(root, app)
    fields = {
        "title": _text(app, "title"),
        "description": _text(app, "des"),
        "app_name": (
            _text(weapp, "sourcedisplayname")
            or _text(app, "sourcedisplayname")
            or _text(app, "appname")
            or _text(app, "appinfo/appname")
        ),
        "appid": (
            _text(weapp, "appid")
            or _text(app, "appid")
            or (app.get("appid") or "").strip()
        ),
        "username": _text(weapp, "username"),
        "pagepath": sanitize_pagepath(_text(weapp, "pagepath") or _text(app, "pagepath")),
    }
    return {key: value for key, value in fields.items() if value}

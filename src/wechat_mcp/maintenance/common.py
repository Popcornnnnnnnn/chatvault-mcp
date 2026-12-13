# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Public maintenance results contain status codes, never exception text or local paths."""

from __future__ import annotations

import json
from typing import Any


class MaintenanceError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def require(condition: object, code: str) -> None:
    if not condition:
        raise MaintenanceError(code)


def encoded(value: object) -> bytes:
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf8")


def document(data: bytes, limit: int = 65536) -> dict[str, Any]:
    def unique(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise ValueError
        return result

    def invalid(_):
        raise ValueError

    require(0 < len(data) <= limit, "invalid_document")
    try:
        result = json.loads(data.decode("utf8"), object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, OverflowError, RecursionError):
        raise MaintenanceError("invalid_document") from None
    require(isinstance(result, dict), "invalid_document")
    return result

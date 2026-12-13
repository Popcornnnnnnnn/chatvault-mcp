# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""All instants are integer Unix seconds. Interpret civil schedules in an explicit time zone."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, model_validator

from wechat_mcp.companion.profile import StrictRecord
from wechat_mcp.social.scope import require


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise ValueError("Unknown time zone") from None


class Window(StrictRecord):
    start: int = Field(ge=0, lt=1440)
    end: int = Field(ge=0, lt=1440)
    days: list[int] = Field(default_factory=lambda: list(range(7)), min_length=1, max_length=7)

    @model_validator(mode="after")
    def valid(self):
        if self.start == self.end or len(set(self.days)) != len(self.days) or not set(self.days) <= set(range(7)):
            raise ValueError("Set distinct minutes and weekdays")
        return self

    def contains(self, instant: int, tz: str) -> bool:
        local = datetime.fromtimestamp(instant, zone(tz))
        minute = local.hour * 60 + local.minute
        day = local.weekday()
        if self.start < self.end:
            return day in self.days and self.start <= minute < self.end
        return (day in self.days and minute >= self.start) or ((day - 1) % 7 in self.days and minute < self.end)


class Delay(StrictRecord):
    mode: Literal["immediate", "fixed", "random"] = "immediate"
    seconds: int = Field(default=0, ge=0, le=86400)
    maximum: int | None = Field(default=None, ge=1, le=86400)

    @model_validator(mode="after")
    def valid(self):
        if self.mode == "random":
            if self.maximum is None or self.maximum <= self.seconds:
                raise ValueError("Set an increasing random range")
        elif self.maximum is not None or (self.mode == "immediate") != (self.seconds == 0):
            raise ValueError("Invalid delay")
        return self

    def sample(self, draw: int) -> int:
        if self.maximum is None:
            return self.seconds
        return self.seconds + draw % (self.maximum - self.seconds + 1)


def due_at(
    now: int, delay: Delay, draw: int, previous: int | None, interval: int, window: Window | None, tz: str
) -> int:
    due = now + delay.sample(draw)
    if previous is not None:
        require(now >= previous - 86400, "clock_regression")
        due = max(due, previous + interval)
    require(due <= now + 86400, "schedule_saturated")
    require(not window or window.contains(due, tz), "outside_window")
    return due

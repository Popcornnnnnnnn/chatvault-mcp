# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Bounded local matching. This module never imports a transport or the send queue."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unicodedata
import warnings
from string import Formatter
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator, model_validator

from wechat_mcp.companion.profile import ConnectionProblem, ConversationID, Identifier, StrictRecord
from wechat_mcp.desk.events import Message, Text, Title, Trigger, distinct, safe_text
from wechat_mcp.desk.timing import Delay, Window, zone

Word = Annotated[str, StringConstraints(min_length=1, max_length=160)]
People = Annotated[list[ConversationID], Field(max_length=128)]
DEFAULT_FIELDS = {"peer", "sender", "kind"}


def template(value: str, allowed: set[str] = DEFAULT_FIELDS) -> str:
    safe_text(value)
    if not value.strip() or len(value) > 1024:
        raise ValueError("Invalid template length")
    for _, key, spec, conversion in Formatter().parse(value):
        if key is not None and (key not in allowed or spec or conversion):
            raise ValueError("Unknown template field")
    return value


def _regex(patterns: list[str], text: str, case: bool) -> list[bool]:
    # Isolate the whole set in a disposable interpreter. The child's stdin carries
    # data only. Limit elapsed time even when an expression has extreme backtracking.
    script = """import json,re,sys,os
if os.name=="posix":
    import resource
    def cap(kind,limit):
        soft,hard=resource.getrlimit(kind)
        if soft==resource.RLIM_INFINITY or soft>limit:
            resource.setrlimit(kind,(limit,hard))
    cap(resource.RLIMIT_CPU,2)
    if sys.platform.startswith("linux"):
        cap(resource.RLIMIT_DATA,128*1024*1024)
patterns,text,case=json.load(sys.stdin)
print(json.dumps([bool(re.search(p,text,0 if case else re.IGNORECASE)) for p in patterns]))
"""
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-W", "error", "-c", script],
            input=json.dumps([patterns, text, case]).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=True,
            env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
        )
        values = json.loads(result.stdout)
        if not isinstance(values, list) or len(values) != len(patterns) or not all(type(v) is bool for v in values):
            raise ValueError
        return values
    except (subprocess.SubprocessError, OSError, ValueError):
        raise ConnectionProblem("expression_unavailable") from None


class Match(StrictRecord):
    mode: Literal["any", "exact", "contains", "prefix", "regex"] = "any"
    keywords: list[Word] = Field(default_factory=list, max_length=12)
    omit: list[Word] = Field(default_factory=list, max_length=12)
    combine: Literal["any", "all"] = "any"
    case_sensitive: bool = False
    whitespace: Literal["keep", "collapse", "remove"] = "collapse"
    triggers: list[Trigger] = Field(default_factory=lambda: ["text"], min_length=1, max_length=4)

    def normalized(self, text: str) -> str:
        text = unicodedata.normalize("NFKC", text)
        if self.whitespace != "keep":
            text = (" " if self.whitespace == "collapse" else "").join(text.split())
        return text if self.case_sensitive else text.casefold()

    @model_validator(mode="after")
    def valid(self):
        distinct(self.triggers)
        if bool(self.keywords) == (self.mode == "any"):
            raise ValueError("Keyword mode mismatch")
        for word in [*self.keywords, *self.omit]:
            if not self.normalized(safe_text(word)):
                raise ValueError("Empty keyword")
        if self.mode == "regex":
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error")
                    for pattern in self.keywords:
                        re.compile(pattern)
            except (re.error, Warning, OverflowError, RecursionError):
                raise ValueError("Invalid expression") from None
        return self

    def matches(self, event: Message) -> bool:
        if not event.signals.intersection(self.triggers):
            return False
        value = self.normalized(event.text)
        if any(self.normalized(exclusion) in value for exclusion in self.omit):
            return False
        if self.mode == "any":
            return True
        if self.mode == "regex":
            hits = _regex(
                self.keywords,
                self.model_copy(update={"case_sensitive": True}).normalized(event.text),
                self.case_sensitive,
            )
        else:
            compare = {
                "exact": lambda term: value == term,
                "contains": lambda term: term in value,
                "prefix": value.startswith,
            }[self.mode]
            hits = [compare(self.normalized(term)) for term in self.keywords]
        return (all if self.combine == "all" else any)(hits)


class Part(StrictRecord):
    kind: Literal["text", "image", "file", "video", "voice"]
    text: Text = ""
    asset: Identifier | None = None

    @model_validator(mode="after")
    def valid(self):
        if self.kind == "text":
            template(self.text, DEFAULT_FIELDS | {"text"})
            if self.asset:
                raise ValueError("Text cannot have an attachment")
        elif self.text or not self.asset:
            raise ValueError("Select one asset")
        return self


class Candidate(StrictRecord):
    id: Identifier
    enabled: bool = True
    parts: list[Part] = Field(min_length=1, max_length=8)


class Recipe(StrictRecord):
    id: Identifier
    title: Title
    match: Match = Field(default_factory=Match)
    order: Literal["sequential", "random"] = "sequential"
    candidates: list[Candidate] = Field(min_length=1, max_length=12)
    window: Window | None = None
    delay: Delay | None = None
    interval: int | None = Field(default=None, ge=0, le=86400)

    @model_validator(mode="after")
    def valid(self):
        safe_text(self.title)
        distinct([item.id for item in self.candidates])
        return self

    def choose(self, prior: str | None, draw: int) -> Candidate | None:
        enabled = [item for item in self.candidates if item.enabled]
        if not enabled:
            return None
        if self.order == "random":
            return enabled[draw % len(enabled)]
        next_at = next((n + 1 for n, c in enumerate(self.candidates) if c.id == prior), 0)
        return next(c for c in self.candidates[next_at:] + self.candidates[:next_at] if c.enabled)


class Binding(StrictRecord):
    id: Identifier
    recipe: Identifier
    scope: Literal["all", "dm", "group"] = "dm"
    peers: People = Field(default_factory=list)
    exclude: People = Field(default_factory=list)
    enabled: bool = False

    @model_validator(mode="after")
    def valid(self):
        distinct(self.peers)
        distinct(self.exclude)
        if set(self.peers) & set(self.exclude):
            raise ValueError("Conflicting targets")
        return self


class PeerOverride(StrictRecord):
    enabled: bool = True
    delay: Delay | None = None
    interval: int | None = Field(default=None, ge=0, le=86400)


class Schedule(StrictRecord):
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=96)
    delay: Delay = Field(default_factory=Delay)
    interval: int = Field(default=0, ge=0, le=86400)
    window: Window | None = None
    exclude: People = Field(default_factory=list)
    peers: dict[ConversationID, PeerOverride] = Field(default_factory=dict, max_length=128)

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        zone(value)
        return value

    @field_validator("exclude")
    @classmethod
    def unique(cls, values):
        return distinct(values)


class Removed(StrictRecord):
    position: int
    binding: Binding


class Book(StrictRecord):
    rows: list[Binding] = Field(default_factory=list, max_length=64)
    recipes: dict[Identifier, Recipe] = Field(default_factory=dict, max_length=65)
    removed: Removed | None = None

    @model_validator(mode="after")
    def validate_refs(self):
        bindings = self.rows + ([self.removed.binding] if self.removed else [])
        distinct([b.id for b in bindings])
        if {b.recipe for b in bindings} != set(self.recipes) or any(k != v.id for k, v in self.recipes.items()):
            raise ValueError("Invalid rule reference")
        return self

    def eligible(self, event: Message, kind: str):
        # The displayed order is the execution order. Peer policies apply before matching.
        for binding in self.rows:
            if not binding.enabled or binding.scope not in (kind, "all"):
                continue
            if (binding.peers and event.peer not in binding.peers) or {event.peer, event.sender}.intersection(
                binding.exclude
            ):
                continue
            recipe = self.recipes[binding.recipe]
            if recipe.match.matches(event):
                yield binding, recipe

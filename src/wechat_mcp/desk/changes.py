# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Owner commands. A plan is calculated twice and only an exact confirmation may commit it."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator

from wechat_mcp.companion.profile import ConversationID, Identifier, Positive, StrictRecord
from wechat_mcp.desk.routing import Routes
from wechat_mcp.desk.rules import Binding, Book, People, Recipe, Removed, Schedule
from wechat_mcp.desk.settings import Appearance, GroupPolicy, PaymentPolicy, RecallPolicy, Settings
from wechat_mcp.messaging.model import Confirmation, Key
from wechat_mcp.social.scope import require


class SettingsChange(StrictRecord):
    kind: Literal["settings"]
    appearance: Appearance | None = None
    schedule: Schedule | None = None
    departures: GroupPolicy | None = None
    recalls: RecallPolicy | None = None
    payments: PaymentPolicy | None = None
    routes: Routes | None = None

    def updates(self):
        return {k: getattr(self, k) for k in type(self).model_fields if k != "kind" and getattr(self, k) is not None}


class NewRule(StrictRecord):
    kind: Literal["create"]
    recipe: Recipe
    binding: Binding


class Edit(StrictRecord):
    kind: Literal["edit"]
    recipe: Recipe


class Assign(StrictRecord):
    kind: Literal["assign"]
    binding: Binding


class Copy(StrictRecord):
    kind: Literal["share", "clone", "split"]
    row: Identifier
    new_id: Identifier
    peers: People

    @model_validator(mode="after")
    def valid(self):
        if not self.peers or len(set(self.peers)) != len(self.peers):
            raise ValueError("Choose distinct targets")
        return self


class Enable(StrictRecord):
    kind: Literal["enable"]
    row: Identifier
    enabled: bool


class Remove(StrictRecord):
    kind: Literal["remove"]
    row: Identifier


class Order(StrictRecord):
    kind: Literal["reorder"]
    rows: list[Identifier] = Field(min_length=1, max_length=64)


class Simple(StrictRecord):
    kind: Literal["undo", "reset_appearance"]


class Cleanup(StrictRecord):
    kind: Literal["clear"]
    collection: Literal["decisions", "recalls", "payments", "departures"]
    peer: ConversationID | None = None
    record: Identifier | None = None
    all_epochs: bool = False

    @model_validator(mode="after")
    def valid(self):
        if self.all_epochs and (self.peer or self.record):
            raise ValueError("Whole-account cleanup cannot select a peer or item")
        if self.record and self.collection not in ("payments", "recalls"):
            raise ValueError("Select the correct collection")
        return self


class Hide(StrictRecord):
    kind: Literal["hide", "unhide"]
    record: Identifier
    seconds: int = Field(default=300, ge=1, le=86400)


class Relay(StrictRecord):
    kind: Literal["repeat", "forward_voice", "forward_recall", "forward_payment"]
    source: ConversationID
    record: Identifier
    destination: ConversationID
    representation: Identifier


Change = Annotated[
    SettingsChange | NewRule | Edit | Assign | Copy | Enable | Remove | Order | Simple | Cleanup | Hide | Relay,
    Field(discriminator="kind"),
]


class Intent(StrictRecord):
    key: Key
    revision: Positive
    change: Change


class Approval(StrictRecord):
    approved: bool
    confirmation: Confirmation


def edit_settings(current: Settings, change: Change) -> Settings:
    if isinstance(change, SettingsChange):
        require(change.updates(), "empty_change")
        return current.model_copy(update=change.updates())
    if change.kind == "reset_appearance":
        return current.model_copy(update={"appearance": Appearance()})

    book = current.book
    rows = book.rows.copy()
    recipes = book.recipes.copy()
    removed = book.removed
    by_id = {row.id: row for row in rows}
    used = set(by_id) | ({removed.binding.id} if removed else set())
    if isinstance(change, NewRule):
        require(change.binding.id not in used and change.recipe.id not in recipes, "duplicate_rule")
        require(change.binding.recipe == change.recipe.id, "invalid_reference")
        recipes[change.recipe.id] = change.recipe
        rows.append(change.binding)
    elif isinstance(change, Edit):
        require(any(b.recipe == change.recipe.id for b in rows), "recipe_unavailable")
        recipes[change.recipe.id] = change.recipe
    elif isinstance(change, Order):
        require(len(rows) == len(change.rows) and set(by_id) == set(change.rows), "incomplete_order")
        rows = [by_id[key] for key in change.rows]
    elif change.kind == "undo":
        require(removed, "nothing_removed")
        rows.insert(removed.position, removed.binding)
        removed = None
    elif isinstance(change, Assign):
        prior = require(by_id.get(change.binding.id), "rule_unavailable")
        require(change.binding.recipe == prior.recipe, "invalid_reference")
        rows[rows.index(prior)] = change.binding
    else:
        require(isinstance(change, (Copy, Enable, Remove)), "invalid_change")
        prior = require(by_id.get(change.row), "rule_unavailable")
        index = rows.index(prior)
        if isinstance(change, Enable):
            rows[index] = prior.model_copy(update={"enabled": change.enabled})
        elif isinstance(change, Remove):
            removed = Removed(position=index, binding=rows.pop(index))
        else:
            require(change.new_id not in used and change.new_id not in recipes, "duplicate_rule")
            recipe = prior.recipe
            if change.kind == "share":
                assigned = {p for b in rows if b.recipe == recipe for p in b.peers}
                require(not assigned.intersection(change.peers), "duplicate_assignment")
            else:
                recipe = change.new_id
                recipes[recipe] = recipes[prior.recipe].model_copy(update={"id": recipe}, deep=True)
            if change.kind == "split":
                require(set(change.peers) < set(prior.peers), "invalid_split")
                rows[index] = prior.model_copy(update={"peers": [p for p in prior.peers if p not in change.peers]})
            rows.insert(
                index + 1,
                Binding(
                    id=change.new_id,
                    recipe=recipe,
                    scope=prior.scope,
                    peers=change.peers,
                    exclude=prior.exclude,
                    enabled=prior.enabled if change.kind == "split" else False,
                ),
            )
    refs = {b.recipe for b in rows}
    if removed:
        refs.add(removed.binding.recipe)
    updated = Book(rows=rows, recipes={k: v for k, v in recipes.items() if k in refs}, removed=removed)
    return current.model_copy(update={"book": updated})

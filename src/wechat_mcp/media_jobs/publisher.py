# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Synthetic, local-only acquisition. No client, URL, callback or network fallback."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from wechat_mcp.companion.profile import ConnectionProblem
from wechat_mcp.media_jobs.catalog import Blob, Catalog, Note, Offer, fingerprint
from wechat_mcp.media_jobs.model import Output, Reference, Rule
from wechat_mcp.media_jobs.source import View
from wechat_mcp.media_jobs.store import Plan, Store
from wechat_mcp.messaging.model import Target, digest


@dataclass(frozen=True)
class Item:
    ref: Reference
    blob: Blob
    key: str
    message_md5: str | None
    variant: str

    @classmethod
    def select(cls, view: View, target: Target, catalog: Catalog, ref: Reference) -> Item:
        msg = view.exact(target.session, ref.source_id)
        source = catalog.find(target.session, ref.source_id)
        if not isinstance(source, (Note, Offer)):
            raise ConnectionProblem("offer_unavailable")
        source.check(msg)
        expected = None
        if isinstance(source, Note):
            asset = source.item(ref)
        else:
            if ref.revision is not None:
                raise ConnectionProblem("not_a_note")
            asset = source.asset
            hint = view.media.parse_media_reference(msg)
            expected_size = hint.get("hd_size") if asset.kind == "image" else hint["expected_size"]
            if hint["media_type"] != asset.kind or expected_size != asset.size or len(hint["md5_candidates"]) != 1:
                raise ConnectionProblem("source_mismatch")
            expected = hint["md5_candidates"][0]
        key = digest(
            catalog.owner,
            target.model_dump(),
            view.scope,
            fingerprint(msg),
            ref.revision,
            ref.index,
            asset.model_dump(),
        )
        return cls(ref, asset, key, expected, "original" if asset.kind == "image" else asset.kind)

    def local(self, view: View, target: Target, store: Store) -> bool:
        if self.ref.index is not None:
            return self.blob.identity(store.root / "library") is not None
        status = view.media.media_status(target.session, self.ref.source_id)
        if not status["found_message"]:
            raise ConnectionProblem("source_unavailable")
        return any(
            resource["exists_locally"] and (self.blob.kind != "image" or resource["variant"] == "hd")
            for resource in status["resources"]
        )

    def cached(self, store: Store) -> Output | None:
        output = store.cached(self.key)
        if output and (output.sha256 != self.blob.sha256 or output.info.get("variant") != self.variant):
            raise ConnectionProblem("cache_mismatch")
        return output

    def plan(self, view: View, target: Target, store: Store) -> Plan:
        if self.cached(store) or self.local(view, target, store):
            raise ConnectionProblem("already_cached")
        pin = digest(view.revision, self.key, self.blob.identity(store.root / "inbox"))
        return Plan(view.scope, pin, 1, self.key, self.blob.size)

    def acquire(self, view: View, target: Target, store: Store, plan: Plan, rule: Rule | None) -> Output:
        if rule and not rule.admits(self.blob.kind, self.blob.size, note=self.ref.index is not None):
            raise ConnectionProblem("rule_denied")
        current = self.plan(view, target, store)
        # An explicitly missing publisher file may arrive. An existing one must retain its identity.
        pending = digest(view.revision, self.key, None)
        if current.cache_key != plan.cache_key or plan.pin not in (pending, current.pin):
            raise ConnectionProblem("source_changed")
        if current.pin == pending:
            raise ConnectionProblem("awaiting_source")
        view.watch(store.root / "inbox" / self.blob.sha256)
        data = self.blob.read(store.root / "inbox")
        if self.message_md5 and hashlib.md5(data).hexdigest() != self.message_md5:
            raise ConnectionProblem("source_mismatch")
        if current != self.plan(view, target, store):
            raise ConnectionProblem("source_changed")
        info = {
            "source": "synthetic_cache",
            "kind": self.blob.kind,
            "variant": self.variant,
            "source_id": self.ref.source_id,
            "revision": self.ref.revision,
            "index": self.ref.index,
            "fixture_verified": True,
            "original_verified": False,
            "source_sha256": self.blob.sha256,
        }
        return Output("acquired" + suffix(self.blob), info, data)


def suffix(blob: Blob) -> str:
    if blob.kind == "file":
        return ".bin"
    return "." + blob.name.rsplit(".", 1)[-1].lower()

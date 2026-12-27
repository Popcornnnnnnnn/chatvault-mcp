# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Explicit cooperative workers for private exports. No worker is installed or auto-started."""

from __future__ import annotations

import base64
import errno
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.media_jobs import materialize
from chatvault_mcp.media_jobs.library import Library
from chatvault_mcp.media_jobs.model import MAX_READ, Inventory, Reference, Request, Rule
from chatvault_mcp.media_jobs.source import Sources
from chatvault_mcp.media_jobs.store import ACTIVE, PUBLISHED, Job, Store
from chatvault_mcp.messaging.model import Target, digest
from chatvault_mcp.privacy_scope import PrivacyMetadataError

_OFFLINE = {"disconnected", "no_eligible_instance", "not_configured", "timeout", "executable_unavailable"}


class Jobs:
    def __init__(self, sources: Sources):
        self.sources = sources
        self.store = Store(sources.profile)
        self.synthetic = sources.profile.policy().source == "synthetic"

    @contextmanager
    def library(self, target: Target, scope: str | None = None) -> Iterator[Library]:
        with self.sources.open(target) as view:
            if scope and view.scope != scope:
                raise ConnectionProblem("scope_changed")
            library = Library(view, target, self.store)
            yield library
            library.check()

    def inspect(self, target: Target, reference: Reference) -> dict:
        with self.library(target) as lib:
            return lib.inspect(reference)

    def stickers(self, target: Target, offset: int = 0, limit: int = 50, inventory: Inventory = "saved") -> dict:
        with self.library(target) as lib:
            return lib.list_stickers(offset, limit, inventory)

    def preview(self, target: Target, sticker_id: str, inventory: Inventory = "saved") -> dict:
        with self.library(target) as lib:
            return lib.preview(sticker_id, inventory)

    def authorize(self, request: Request) -> dict:
        """Bind a one-use local approval to the complete request. No bearer secret leaves the process."""
        if request.method != "acquire" or self.store.find(request):
            raise ConnectionProblem("invalid_authorization")
        with self.library(request.target) as lib:
            item = lib.item(request.reference)
            plan = item.plan(lib.view, request.target, self.store)
        self.store.authorize(request, plan)
        return {"state": "authorized", "expires_in": 120, "size": plan.expected, "sha256": item.blob.sha256}

    def configure(self, rule: Rule) -> dict:
        """Local owner command only. Zeroed limits revoke all automatic acquisition."""
        with self.library(rule.target) as lib:
            if not lib.synthetic:
                raise ConnectionProblem("synthetic_profile_required")
            scope = lib.view.scope
        self.store.configure(rule, scope)
        return {"rule": rule.model_dump()}

    def scan(self, target: Target, advance: bool = False, offset: int = 0, limit: int = 50) -> dict:
        """One bounded, owner-authorized scan. Optionally advance each eligible item once."""
        if offset < 0 or not 1 <= limit <= 100:
            raise ConnectionProblem("invalid_page")
        with self.library(target) as lib:
            version, rule = self.store.rule(target, lib.view.scope)
            candidates = []
            visible = {}
            for ref, asset in lib.catalog.candidates(target.session):
                if ref.source_id not in visible:
                    try:
                        message = lib.view.exact(target.session, ref.source_id)
                    except ConnectionProblem as exc:
                        if exc.code != "source_unavailable":
                            raise
                        visible[ref.source_id] = False
                    else:
                        lib.catalog.find(target.session, ref.source_id).check(message)
                        visible[ref.source_id] = True
                if visible[ref.source_id]:
                    candidates.append((ref, asset))
                    if len(candidates) > offset + limit:
                        break
        items = []
        for ref, asset in candidates[offset : offset + limit]:
            result = {"reference": ref.model_dump(exclude_none=True)}
            if not rule.admits(asset.kind, asset.size, note=ref.index is not None):
                result["state"] = "ineligible"
            else:
                req = Request(
                    target=target,
                    method="acquire",
                    reference=ref,
                    idempotency_key=digest("automatic", version, ref.model_dump(), asset.sha256),
                )
                try:
                    job = self._start(req, rule_id=version)
                    if job.rule_id != version:
                        raise ConnectionProblem("rule_changed")
                    if advance:
                        outcome = self.run(job.id)
                        if outcome.get("progress_only"):
                            raise ConnectionProblem("disconnected")
                        result.update(job_id=job.id, state=outcome["state"], reason=outcome["reason"])
                    else:
                        result.update(job_id=job.id, state=job.state)
                except ConnectionProblem as exc:
                    result["state"] = exc.code
            items.append(result)
        with self.library(target, lib.view.scope) as current:
            if lib.catalog != current.catalog or current.view.revision != lib.view.revision:
                raise ConnectionProblem("source_changed")
            if self.store.rule(target, lib.view.scope)[0] != version:
                raise ConnectionProblem("rule_changed")
            return {"items": items, "offset": offset, "has_more": len(candidates) > offset + limit}

    def _start(self, request: Request, *, rule_id: str | None = None) -> Job:
        existing = self.store.find(request)
        if existing:
            with self.library(request.target, existing.plan.scope):
                return existing
        with self.library(request.target) as lib:
            revision = self.sources.profile.policy().revision
            plan = lib.plan(request)
        return self.store.create(request, plan, rule_id=rule_id, revision=revision)

    def start(self, request: Request) -> dict:
        return self.get(self._start(request).id)

    def _receipt(self, job_id: str, offset: int, limit: int, *, cancel: bool) -> dict:
        if offset < 0 or not 1 <= limit <= 100:
            raise ConnectionProblem("invalid_page")
        job = self.store.get(job_id)
        try:
            with self.library(job.request.target, job.plan.scope):
                if cancel:
                    self.store.stop(job, "caller", cancel=True)
                return self.store.describe(job.id, offset, limit)
        except ConnectionProblem as exc:
            if exc.code not in _OFFLINE:
                raise
        with self.sources.progress(job.request.target, job.plan.scope):
            current = self.store.stop(job, "caller", cancel=True) if cancel else self.store.get(job.id)
            return {
                "job_id": current.id,
                "state": current.state,
                "progress_only": True,
                "processed": current.done,
                "total": current.plan.total,
                "deadline": current.deadline,
                "items": [],
            }

    def get(self, job_id: str, offset: int = 0, limit: int = 50) -> dict:
        return self._receipt(job_id, offset, limit, cancel=False)

    def cancel(self, job_id: str) -> dict:
        return self._receipt(job_id, 0, 50, cancel=True)

    def _advance(self, job: Job) -> Job:
        try:
            with self.library(job.request.target, job.plan.scope) as lib:
                policy = self.sources.profile.policy()
                reason = self.store.check_capacity(job)
                if reason:
                    return self.store.hold(job, reason)
                batch = lib.batch(job)
            return self.store.commit(job, batch, revision=policy.revision, validate=lib.view.validate)
        except ConnectionProblem as exc:
            if exc.code in _OFFLINE or exc.code == "awaiting_source":
                return self.store.hold(job, exc.code)
            return self.store.stop(job, exc.code)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                return self.store.hold(job, "low_disk")
            return self.store.stop(job, "read_failed")
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_FULL", 13):
                return self.store.hold(job, "low_disk")
            return self.store.stop(job, "database_unavailable")
        except (ValueError, TypeError, LookupError, PrivacyMetadataError):
            return self.store.stop(job, "invalid_source")

    def run(self, job_id: str, steps: int = 1) -> dict:
        if not 1 <= steps <= 100:
            raise ConnectionProblem("invalid_steps")
        job = self.store.get(job_id)
        for _ in range(steps):
            if job.state not in ACTIVE:
                break
            job = self._advance(job)
            if job.state in ("paused", "waiting"):
                break
        return self.get(job.id)

    def read(self, job_id: str, name: str, offset: int = 0, limit: int = MAX_READ) -> dict:
        if offset < 0 or not 1 <= limit <= MAX_READ:
            raise ConnectionProblem("invalid_range")
        job = self.store.get(job_id)
        with self.library(job.request.target, job.plan.scope):
            block, size, checksum = self.store.read_range(job_id, name, offset, limit)
            end = offset + len(block)
            return {
                "job_id": job_id,
                "name": name,
                "size": size,
                "sha256": checksum,
                "offset": offset,
                "next_offset": end if end < size else None,
                "base64": base64.b64encode(block).decode("ascii"),
            }

    def save(self, job_id: str) -> dict:
        """Materialize a verified export only on a local owner request, into a fresh private directory."""
        job = self.store.get(job_id)
        if job.state not in PUBLISHED:
            raise ConnectionProblem("not_published")
        # Require a full route before reclaiming a prior stage and check it
        # again around the copy, before the directory can become visible.
        with self.library(job.request.target, job.plan.scope):
            pass
        with materialize.destination(self.store, job) as (stage, dest):
            with self.library(job.request.target, job.plan.scope):
                count = materialize.copy(self.store, job, stage)
        return {"directory": str(dest), "files": count, "state": job.state}


def envelope(jobs: Jobs, result: dict) -> dict:
    return {
        "schema": "wechat.media.jobs.v1",
        "state": "ok",
        **result,
        "synthetic": jobs.synthetic,
        "native_verified": False,
        "network_used": False,
    }

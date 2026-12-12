# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Atomic progress and publication. Only completed jobs expose bytes, even after a crash."""

from __future__ import annotations

import json
import secrets
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from wechat_mcp.companion.database import file_id, transaction
from wechat_mcp.companion.profile import ConnectionProblem, Profile, checked_directory
from wechat_mcp.media_jobs import artifacts
from wechat_mcp.media_jobs.model import MAX_JOB_BYTES, MAX_READ, RESERVE, Output, Request, Rule
from wechat_mcp.messaging.model import Target, digest
from wechat_mcp.private_files import private_output

ACTIVE = ("queued", "running", "paused", "waiting")
PUBLISHED = ("completed", "partial")
_SCHEMA = (
    artifacts.SCHEMA
    + """
CREATE TABLE owner (scope TEXT PRIMARY KEY, version INTEGER);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE, request TEXT NOT NULL,
    scope TEXT NOT NULL, pin TEXT NOT NULL, total INTEGER NOT NULL, cache_key TEXT, expected INTEGER NOT NULL,
    rule_id TEXT, revision INTEGER NOT NULL, created REAL NOT NULL, deadline REAL NOT NULL, finished REAL,
    state TEXT NOT NULL DEFAULT 'queued', reason TEXT NOT NULL DEFAULT '',
    step INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0, cursor TEXT, size INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE chunks (job TEXT NOT NULL, step INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(job, step));
CREATE TABLE cache (cache_key TEXT PRIMARY KEY, job TEXT NOT NULL UNIQUE, installed REAL NOT NULL);
CREATE TABLE permits (request_hash TEXT PRIMARY KEY, binding TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE rules (target TEXT PRIMARY KEY, id TEXT NOT NULL UNIQUE, scope TEXT NOT NULL, spec TEXT NOT NULL);
CREATE INDEX jobs_rule ON jobs(rule_id,state);
"""
)


def initialize(profile: Profile) -> None:
    """Owner action only. The synthetic publisher is absent from registered profiles."""
    root = profile.root / "media-jobs"
    policy = profile.policy()
    root.mkdir(mode=0o700)
    if policy.source == "synthetic":
        from wechat_mcp.media_jobs.demo import publish_demo

        publish_demo(profile, root)
    path = root / "jobs.sqlite"
    with private_output(path, replace=False):
        pass
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.executescript(_SCHEMA)
        db.execute("INSERT INTO owner VALUES (?, 1)", (profile.scope_id,))


@dataclass(frozen=True)
class Plan:
    scope: str
    pin: str
    total: int
    cache_key: str | None = None
    expected: int = 0

    @property
    def binding(self) -> str:
        return digest(self.scope, self.pin, self.cache_key, self.expected)


@dataclass(frozen=True)
class Batch:
    count: int
    last: bool
    files: tuple[Output, ...] = ()
    cursor: tuple | None = None
    text: bytes = b""


@dataclass(frozen=True)
class Job:
    id: str
    request: Request
    plan: Plan
    rule_id: str | None
    state: str
    step: int
    done: int
    cursor: tuple | None
    reason: str
    deadline: float
    size: int

    @classmethod
    def load(cls, row: sqlite3.Row) -> Job:
        plan = Plan(row["scope"], row["pin"], row["total"], row["cache_key"], row["expected"])
        return cls(
            row["id"],
            Request.model_validate_json(row["request"]),
            plan,
            row["rule_id"],
            row["state"],
            row["step"],
            row["done"],
            tuple(json.loads(row["cursor"])) if row["cursor"] else None,
            row["reason"],
            row["deadline"],
            row["size"],
        )


def _spec(request: Request) -> str:
    # Persist only a one-way hash of the caller's key.
    return request.model_copy(update={"idempotency_key": digest(request.idempotency_key)}).model_dump_json()


def _discard(db: sqlite3.Connection, job_id: str, state: str, reason: str) -> None:
    db.execute("DELETE FROM blocks WHERE job=?", (job_id,))
    db.execute("DELETE FROM files WHERE job=?", (job_id,))
    db.execute("DELETE FROM chunks WHERE job=?", (job_id,))
    db.execute(
        "UPDATE jobs SET state=?,reason=?,finished=?,size=0,cursor=NULL WHERE id=?",
        (state, reason, time.time(), job_id),
    )


def _row(db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise ConnectionProblem("job_unavailable")
    return row


def _invalid(row: sqlite3.Row, revision: int | None) -> tuple[str, str] | None:
    if row["state"] in ACTIVE:
        if not row["created"] <= time.time() < row["deadline"]:
            return "timed_out", "deadline_exceeded"
        if revision is not None and row["revision"] != revision:
            return "failed", "scope_changed"
    return None


def _load(db: sqlite3.Connection, job_id: str, revision: int | None = None) -> Job:
    row = _row(db, job_id)
    if ended := _invalid(row, revision):
        _discard(db, job_id, *ended)
        row = _row(db, job_id)
    return Job.load(row)


def _rule(db: sqlite3.Connection, job: Job) -> Rule | None:
    if not job.rule_id:
        return None
    row = db.execute("SELECT * FROM rules WHERE id=? AND scope=?", (job.rule_id, job.plan.scope)).fetchone()
    if row is None:
        raise ConnectionProblem("rule_changed")
    rule = Rule.model_validate_json(row["spec"])
    if rule.target != job.request.target:
        raise ConnectionProblem("rule_changed")
    return rule


def _bytes_free(root: Path) -> int:
    return shutil.disk_usage(root).free


class Store:
    def __init__(self, profile: Profile):
        self.profile = profile
        self.root = checked_directory(profile.root / "media-jobs")
        self.path = self.root / "jobs.sqlite"
        try:
            self.identity = file_id(self.path)
        except FileNotFoundError:
            raise ConnectionProblem("missing_media_store") from None
        with self.open():
            pass

    @contextmanager
    def open(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.profile.policy()
        with transaction(self.path, self.identity, write=write) as db:
            rows = db.execute("SELECT scope,version FROM owner").fetchall()
            if len(rows) != 1 or tuple(rows[0]) != (self.profile.scope_id, 1):
                raise ConnectionProblem("media_owner_mismatch")
            yield db

    def authorize(self, request: Request, plan: Plan) -> None:
        if request.method != "acquire" or not plan.cache_key or self.profile.policy().source != "synthetic":
            raise ConnectionProblem("invalid_authorization")
        with self.open(write=True) as db:
            now = time.time()
            db.execute("DELETE FROM permits WHERE expires<=?", (now,))
            db.execute(
                "INSERT OR REPLACE INTO permits VALUES(?,?,?)", (digest(_spec(request)), plan.binding, now + 120)
            )

    def configure(self, rule: Rule, scope: str) -> str:
        if self.profile.policy().source != "synthetic":
            raise ConnectionProblem("synthetic_profile_required")
        fingerprint, rule_id = digest(rule.target.model_dump()), secrets.token_hex(16)
        with self.open(write=True) as db:
            old = db.execute("SELECT * FROM rules WHERE target=?", (fingerprint,)).fetchone()
            if old and old["spec"] == rule.model_dump_json() and old["scope"] == scope:
                return old["id"]
            if old:
                for row in db.execute("SELECT id FROM jobs WHERE rule_id=?", (old["id"],)).fetchall():
                    if _load(db, row["id"]).state in ACTIVE:
                        _discard(db, row["id"], "cancelled", "rule_changed")
            db.execute(
                "INSERT OR REPLACE INTO rules VALUES(?,?,?,?)",
                (fingerprint, rule_id, scope, rule.model_dump_json()),
            )
        return rule_id

    def rule(self, target: Target, scope: str) -> tuple[str, Rule]:
        with self.open() as db:
            row = db.execute(
                "SELECT * FROM rules WHERE target=? AND scope=?", (digest(target.model_dump()), scope)
            ).fetchone()
            if not row:
                raise ConnectionProblem("rule_unavailable")
            return row["id"], Rule.model_validate_json(row["spec"])

    def find(self, request: Request) -> Job | None:
        with self.open(write=True) as db:
            return self._find(db, request)

    @staticmethod
    def _find(db: sqlite3.Connection, request: Request) -> Job | None:
        row = db.execute("SELECT id,request FROM jobs WHERE key_hash=?", (digest(request.idempotency_key),)).fetchone()
        if not row:
            return None
        if row["request"] != _spec(request):
            raise ConnectionProblem("idempotency_conflict")
        return _load(db, row["id"])

    def create(self, request: Request, plan: Plan, *, rule_id: str | None = None, revision: int | None = None) -> Job:
        with self.open(write=True) as db:
            current = self.profile.policy()
            if revision is not None and current.revision != revision:
                raise ConnectionProblem("policy_changed")
            existing = self._find(db, request)
            if existing:
                return existing
            now = time.time()
            if request.method == "acquire":
                if self.profile.policy().source != "synthetic":
                    raise ConnectionProblem("synthetic_profile_required")
                if not plan.cache_key or not plan.expected:
                    raise ConnectionProblem("authorization_required")
                if db.execute("SELECT 1 FROM cache WHERE cache_key=?", (plan.cache_key,)).fetchone():
                    raise ConnectionProblem("already_cached")
                if (
                    not rule_id
                    and db.execute(
                        "DELETE FROM permits WHERE request_hash=? AND binding=? AND expires>? AND expires<=?",
                        (digest(_spec(request)), plan.binding, now, now + 120),
                    ).rowcount
                    != 1
                ):
                    raise ConnectionProblem("authorization_required")
            elif rule_id or plan.cache_key:
                raise ConnectionProblem("unexpected_authorization")
            job_id = "media-" + secrets.token_hex(16)
            db.execute(
                """INSERT INTO jobs(id,key_hash,request,scope,pin,total,cache_key,expected,rule_id,revision,created,deadline)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id,
                    digest(request.idempotency_key),
                    _spec(request),
                    plan.scope,
                    plan.pin,
                    plan.total,
                    plan.cache_key,
                    plan.expected,
                    rule_id,
                    current.revision,
                    now,
                    now + request.timeout_seconds,
                ),
            )
            result = _load(db, job_id)
            _rule(db, result)
            return result

    def discard_stale(self) -> None:
        """After an owner policy update, remove all stale work even if no worker reconnects."""
        with self.open(write=True) as db:
            revision = self.profile.policy().revision
            rows = db.execute(
                "SELECT id,state,created,deadline,revision FROM jobs WHERE state IN (?,?,?,?)", ACTIVE
            ).fetchall()
            for row in rows:
                if reason := _invalid(row, revision):
                    _discard(db, row["id"], *reason)

    @contextmanager
    def _inspect(self, job_id: str) -> Iterator[tuple[sqlite3.Connection, Job]]:
        with self.open() as db:
            row = _row(db, job_id)
            if not _invalid(row, self.profile.policy().revision):
                yield db, Job.load(row)
                return
        # Recheck after acquiring a write transaction. A competing worker may have finished.
        with self.open(write=True) as db:
            yield db, _load(db, job_id, self.profile.policy().revision)

    def get(self, job_id: str) -> Job:
        with self._inspect(job_id) as (_, job):
            return job

    def stop(self, job: Job, reason: str, *, cancel: bool = False) -> Job:
        with self.open(write=True) as db:
            current = _load(db, job.id)
            if current.state in ACTIVE and (cancel or current.step == job.step):
                _discard(db, job.id, "cancelled" if cancel else "failed", reason)
            return _load(db, job.id)

    def hold(self, job: Job, reason: str) -> Job:
        with self.open(write=True) as db:
            current = _load(db, job.id)
            if current.state in ACTIVE and current.step == job.step:
                state = "waiting" if reason == "awaiting_source" else "paused"
                db.execute("UPDATE jobs SET state=?,reason=? WHERE id=?", (state, reason, job.id))
            return _load(db, job.id)

    def capacity(self, db: sqlite3.Connection, job: Job, increment: int, *, publishing: bool = False) -> str:
        """Re-evaluate the owner's rule and total budget inside the final serialized commit."""
        rule = _rule(db, job)
        if job.size + increment > MAX_JOB_BYTES:
            return "job_too_large"
        if rule:
            used = db.execute(
                "SELECT coalesce(sum(size),0) FROM jobs WHERE rule_id=? AND state='completed'", (job.rule_id,)
            ).fetchone()[0]
            if used + increment > rule.budget:
                return "budget_exhausted"
        reserve = rule.reserve if rule else RESERVE
        # Finalizing a transcript temporarily needs both the old staged pages
        # and the published blocks, including rollback journal space.
        staging = 0
        if publishing and job.request.method == "chat":
            staging = db.execute("SELECT coalesce(sum(length(data)),0) FROM chunks WHERE job=?", (job.id,)).fetchone()[
                0
            ]
        if _bytes_free(self.root) < reserve + 3 * (increment + staging):
            return "low_disk"
        return ""

    def check_capacity(self, job: Job) -> str:
        with self.open() as db:
            return self.capacity(db, job, job.plan.expected)

    def commit(self, job: Job, batch: Batch, *, revision: int, validate: Callable[[], None] | None = None) -> Job:
        """Speculative reads have no effects. Only one worker can advance a given step."""
        with self.open(write=True) as db:
            current = _load(db, job.id)
            if current.state not in ACTIVE or current.step != job.step:
                return current
            done = job.done + batch.count
            if batch.count < 0 or done > job.plan.total or (batch.last and done != job.plan.total):
                raise ConnectionProblem("inconsistent_progress")
            increment = sum(len(f.data or b"") for f in batch.files) + len(batch.text)
            if job.plan.cache_key and (
                not batch.last or len(batch.files) != 1 or increment != job.plan.expected or batch.text
            ):
                raise ConnectionProblem("inconsistent_acquisition")
            free = self.capacity(db, job, increment, publishing=batch.last)
            if free == "job_too_large":
                _discard(db, job.id, "failed", free)
                return _load(db, job.id)
            if free:
                db.execute("UPDATE jobs SET state='paused',reason=? WHERE id=?", (free, job.id))
                return _load(db, job.id)
            for output in batch.files:
                artifacts.insert(db, job.id, output)
            if batch.text:
                db.execute("INSERT INTO chunks VALUES(?,?,?)", (job.id, job.step, batch.text))
            db.execute(
                """UPDATE jobs SET state='running',step=step+1,done=?,cursor=?,size=size+?,reason='' WHERE id=?""",
                (done, json.dumps(batch.cursor) if batch.cursor is not None else None, increment, job.id),
            )
            if batch.last:
                self._publish(db, job)
            if validate is not None:
                validate()
            if self.profile.policy().revision != revision:
                raise ConnectionProblem("policy_changed")
            if time.time() >= job.deadline:
                db.execute("DELETE FROM cache WHERE job=?", (job.id,))
                _discard(db, job.id, "timed_out", "deadline_exceeded")
            return _load(db, job.id)

    def _publish(self, db: sqlite3.Connection, job: Job) -> None:
        if job.request.method == "chat":
            body = (row[0] for row in db.execute("SELECT data FROM chunks WHERE job=? ORDER BY step", (job.id,)))
            fmt = job.request.format or "jsonl"
            artifacts.insert(db, job.id, Output("chat." + fmt, {"source": "local_snapshot", "format": fmt}), body)
            db.execute("DELETE FROM chunks WHERE job=?", (job.id,))
        total, success = db.execute("SELECT count(*), count(sha256) FROM files WHERE job=?", (job.id,)).fetchone()
        state = "completed" if success == total else "partial" if success else "failed"
        if job.plan.cache_key:
            if success != 1:
                raise ConnectionProblem("inconsistent_acquisition")
            if (
                db.execute(
                    "INSERT OR IGNORE INTO cache VALUES(?,?,?)", (job.plan.cache_key, job.id, time.time())
                ).rowcount
                != 1
            ):
                _discard(db, job.id, "failed", "already_cached")
                return
        finished = time.time()
        if finished >= job.deadline:
            db.execute("DELETE FROM cache WHERE job=?", (job.id,))
            _discard(db, job.id, "timed_out", "deadline_exceeded")
            return
        db.execute(
            "UPDATE jobs SET state=?,reason=?,finished=? WHERE id=?",
            (state, "" if state == "completed" else "item_failures", finished, job.id),
        )

    def describe(self, job_id: str, offset: int = 0, limit: int = 50) -> dict:
        if not 0 <= offset or not 1 <= limit <= 100:
            raise ConnectionProblem("invalid_page")
        with self._inspect(job_id) as (db, job):
            verified = False
            if job.plan.cache_key and job.state == "completed":
                # Reopen the committed cache from a fresh transaction before reporting success.
                cached = self._cache_row(db, job.plan.cache_key)
                if not cached or cached["job"] != job_id:
                    raise ConnectionProblem("cache_unavailable")
                for _ in artifacts.stream(db, cached):
                    pass
                verified = True
            files = []
            count = 0
            if job.state in PUBLISHED or job.reason == "item_failures":
                count = db.execute("SELECT count(*) FROM files WHERE job=?", (job_id,)).fetchone()[0]
                for row in db.execute(
                    "SELECT name,info,size,sha256 FROM files WHERE job=? ORDER BY rowid LIMIT ? OFFSET ?",
                    (job_id, limit, offset),
                ):
                    files.append(
                        {
                            **json.loads(row["info"]),
                            "name": row["name"],
                            "size": row["size"],
                            "sha256": row["sha256"],
                            "available": row["sha256"] is not None,
                        }
                    )
            return {
                "job_id": job.id,
                "state": job.state,
                "reason": job.reason,
                "method": job.request.method,
                "processed": job.done,
                "total": job.plan.total,
                "deadline": job.deadline,
                "synthetic_cache_verified": verified,
                "published_bytes": job.size if job.state in PUBLISHED else 0,
                "items": files,
                "item_count": count,
                "offset": offset,
                "has_more": offset + len(files) < count,
            }

    def read_range(self, job_id: str, name: str, offset: int, limit: int) -> tuple[bytes, int, str]:
        if not 0 < limit <= MAX_READ:
            raise ConnectionProblem("invalid_range")
        with self.open() as db:
            row = artifacts.published(db, job_id, name)
            block = b"".join(artifacts.stream(db, row, offset, offset + limit))
            return block, row["size"], row["sha256"]

    def file(self, job_id: str, name: str) -> Output:
        with self.open() as db:
            return artifacts.verified(db, artifacts.published(db, job_id, name))

    @staticmethod
    def _cache_row(db: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        row = db.execute(
            """SELECT f.*, c.installed, j.created, j.finished, j.deadline, j.expected
               FROM cache c JOIN files f ON f.job=c.job JOIN jobs j ON j.id=c.job
               WHERE c.cache_key=? AND j.cache_key=c.cache_key AND j.state='completed'""",
            (key,),
        ).fetchone()
        if row and not row["created"] <= row["installed"] <= row["finished"] < row["deadline"]:
            raise ConnectionProblem("stale_cache")
        if row and (row["size"] != row["expected"] or json.loads(row["info"]).get("source_sha256") != row["sha256"]):
            raise ConnectionProblem("cache_mismatch")
        return row

    def cached(self, cache_key: str) -> Output | None:
        with self.open() as db:
            row = self._cache_row(db, cache_key)
            return artifacts.verified(db, row) if row else None

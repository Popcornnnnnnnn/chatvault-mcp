# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License, version 3 or later.

"""Durable, idempotent outbound ledger for replies awaiting delivery."""

from __future__ import annotations

import contextlib
from itertools import islice
import json
import logging
import os
import secrets
from pathlib import Path
import sqlite3
import stat
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar, Union, TYPE_CHECKING

from chatvault_mcp.private_files import prepare_private_database, reject_path_symlinks
from chatvault_mcp.privacy import redact_sensitive
from chatvault_mcp.reply.models import DeliveryState, OutboundRequest, SendResult
from chatvault_mcp.reply.receipts import (
    account_scope,
    external_id,
    make_receipt,
    parse_receipt,
    request_digest,
    server_id,
)
from chatvault_mcp.send_policy import (
    TOXIC_FLOW_REVIEW_REASON,
    SendSafetyPolicy,
    is_group_target,
    is_in_quiet_hours,
    is_xml_payload,
    normalize_body_hash,
)

logger = logging.getLogger("chatvault_mcp.reply.ledger")

if TYPE_CHECKING:
    from chatvault_mcp.companion.profile import Profile

_DELIVERABLE = (DeliveryState.PENDING.value, DeliveryState.UNWIRED.value)
_INIT_LOCK = threading.Lock()


def _local_midnight_ts(now_ts: float, local_tm: Optional[time.struct_time] = None) -> float:
    """Return epoch seconds for local midnight corresponding to ``now_ts``."""
    if local_tm is not None:
        elapsed = local_tm.tm_hour * 3600 + local_tm.tm_min * 60 + local_tm.tm_sec
        return float(now_ts) - float(elapsed)
    tm = time.localtime(now_ts)
    return float(time.mktime((tm.tm_year, tm.tm_mon, tm.tm_mday, 0, 0, 0, 0, 0, -1)))


def _parse_metadata_dict(raw_meta: Any) -> Dict[str, Any]:
    if isinstance(raw_meta, dict):
        return dict(raw_meta)
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}


def _approval_id(detail: str | None, meta: dict[str, Any]) -> str | None:
    if not meta.get("bridge_approval_required"):
        return None
    marker = "bridge_approval_required:"
    value = meta.get("bridge_approval_id")
    if not value and (detail or "").startswith(marker):
        value = detail[len(marker) :]
    return external_id(value)


def _check_existing_claim(
    existing: Dict[str, Any],
    *,
    target: str,
    body: str,
    is_draft: bool,
    req: OutboundRequest,
    bypass_approval: bool = False,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Validate an existing ledger row before claiming or re-claiming a key."""
    if existing["target"] != target or existing["body"] != body:
        return "conflict", existing
    existing_meta = _parse_metadata_dict(existing.get("metadata"))
    mode_mismatch = bool(existing_meta.get("draft_only")) != is_draft

    if mode_mismatch:
        return "staged_conflict", existing
    if existing.get("request_hash") and existing["request_hash"] != request_digest(req, is_draft):
        return "conflict", existing
    if (
        existing.get("reply_to") != req.reply_to
        or existing.get("source_msg_id") != req.source_msg_id
        or existing.get("source_server_id") != req.source_server_id
        or (existing.get("account_scope") or "") != account_scope(req.account_id)
    ):
        return "conflict", existing

    state = existing["state"]
    if state in ("sent", "staged", "submitted", "unknown", "rejected"):
        return state, existing
    if state == "sending":
        return "in_flight", existing
    if state not in (*_DELIVERABLE, "failed", "awaiting_approval"):
        return "unknown", existing
    if existing["state"] == DeliveryState.AWAITING_APPROVAL.value:
        if existing_meta.get("bridge_approval_required"):
            if bypass_approval:
                return "bridge_approval_required", existing
            existing["deduplicated"] = True
            return "awaiting_approval", existing
        if not bypass_approval:
            existing["deduplicated"] = True
            return "awaiting_approval", existing
    # A UI bridge can route by display name. Only a read-only replay may omit or change it.
    if existing_meta.get("display_name") != req.metadata.get("display_name"):
        return "conflict", existing
    return None


_T = TypeVar("_T")


class LedgerUnavailable(RuntimeError):
    """The ledger could not be inspected without risking stale delivery information."""


class OutboundLedger:
    """SQLite-backed outbound queue keyed by an idempotency key.

    Each claim commits a unique attempt before dispatch. Submitted and unknown
    operations are held for reconciliation, including expired in-flight leases.
    ``unwired`` means the reply was validated and queued but no real transport exists
    yet; a later ``flush`` with a configured transport will deliver it.
    """

    def __init__(self, db_path: Union[str, Path], busy_timeout_ms: int = 5000, *, read_only: bool = False):
        self.db_path = Path(db_path)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.read_only = read_only
        if not read_only:
            self._init_db()

    @classmethod
    def open_read_only(cls, path: Path) -> Optional[OutboundLedger]:
        """Inspect an existing ledger without creating, migrating or recovering it."""
        if not path.is_file() or path.stat().st_size == 0:
            return None
        ledger = cls(path, read_only=True)

        def has_ledger(conn: sqlite3.Connection) -> bool:
            return conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outbound_ledger'"
            ).fetchone() is not None

        return ledger if ledger._read(has_ledger) else None

    def _standalone_stamp(self) -> tuple[int, ...] | None:
        """Only a stable main file without sidecars can be read without SQLite locks."""
        path = reject_path_symlinks(self.db_path)
        info = path.lstat()
        standalone = True
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                item = path.with_name(path.name + suffix).lstat() if suffix else info
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(item.st_mode) or (hasattr(os, "geteuid") and item.st_uid != os.geteuid()):
                raise PermissionError("Expected a private outbound ledger")
            if suffix:
                standalone = False
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) if standalone else None

    def _read(self, query: Callable[[sqlite3.Connection], _T]) -> _T:
        if not self.read_only:
            with self._open_conn() as conn:
                return query(conn)
        try:
            stamp = self._standalone_stamp()
            if stamp is not None:
                try:
                    with contextlib.closing(self._conn(immutable=True)) as conn:
                        result = query(conn)
                    if stamp == self._standalone_stamp():
                        return result
                except sqlite3.DatabaseError:
                    # Recheck sidecars before retrying a read invalidated by a writer.
                    self._standalone_stamp()
            with contextlib.closing(self._conn(immutable=False)) as conn:
                conn.execute("BEGIN")  # Keep schema checks and dependent reads on the same snapshot.
                return query(conn)
        except (OSError, sqlite3.DatabaseError) as exc:
            raise LedgerUnavailable(
                "Cannot read the delivery ledger safely. Check database and WAL permissions, "
                "or retry after the writer closes and checkpoints the WAL."
            ) from exc

    def _conn(self, *, immutable: bool | None = None) -> sqlite3.Connection:
        if self.read_only:
            if immutable is None:
                immutable = self._standalone_stamp() is not None
            uri = self.db_path.absolute().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
            conn = sqlite3.connect(uri, uri=True, timeout=self.busy_timeout_ms / 1000.0)
        else:
            conn = sqlite3.connect(self.db_path, timeout=self.busy_timeout_ms / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        if not self.read_only:
            conn.execute("PRAGMA synchronous = FULL;")
        return conn

    @contextlib.contextmanager
    def _open_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        try:
            yield conn
        finally:
            conn.close()

    def _immediate_conn(self) -> sqlite3.Connection:
        if self.read_only:
            raise PermissionError("Read-only outbound ledger")
        conn = sqlite3.connect(
            self.db_path,
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        conn.execute("PRAGMA synchronous = FULL;")
        return conn

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table});").fetchall()
        return {str(r["name"]) for r in rows}

    def _init_db(self) -> None:
        with _INIT_LOCK:
            prepare_private_database(self.db_path)
            deadline = time.monotonic() + max(1.0, self.busy_timeout_ms / 1000.0)
            while True:
                try:
                    with contextlib.closing(self._immediate_conn()) as conn:
                        mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
                        if not mode_row or str(mode_row[0]).lower() != "wal":
                            conn.execute("PRAGMA journal_mode = WAL;")
                        conn.execute("BEGIN IMMEDIATE;")
                        try:
                            conn.execute(
                                """
                                CREATE TABLE IF NOT EXISTS outbound_ledger (
                                    idempotency_key TEXT PRIMARY KEY,
                                    target TEXT NOT NULL,
                                    body TEXT NOT NULL,
                                    source_msg_id INTEGER,
                                    reply_to TEXT,
                                    state TEXT NOT NULL,
                                    attempts INTEGER NOT NULL DEFAULT 0,
                                    last_error TEXT,
                                    metadata TEXT,
                                    created_at REAL NOT NULL,
                                    updated_at REAL NOT NULL,
                                    body_hash TEXT,
                                    sent_at REAL
                                );
                                """
                            )
                            ledger_cols = self._table_columns(conn, "outbound_ledger")
                            for name, kind in (
                                ("body_hash", "TEXT"),
                                ("sent_at", "REAL"),
                                ("operation_id", "TEXT"),
                                ("request_hash", "TEXT"),
                                ("account_scope", "TEXT"),
                                ("source_server_id", "TEXT"),
                                ("attempt_id", "TEXT"),
                                ("dispatch_at", "REAL"),
                                ("lease_until", "REAL"),
                                ("receipt", "TEXT"),
                                ("confirmed_at", "REAL"),
                                ("proof_server_id", "TEXT"),
                                ("bridge_approval_id", "TEXT"),
                            ):
                                if name not in ledger_cols:
                                    conn.execute(f"ALTER TABLE outbound_ledger ADD COLUMN {name} {kind};")
                            if "bridge_approval_id" not in ledger_cols:
                                # Import old holds without creating evidence of a completed send.
                                holds = conn.execute(
                                    "SELECT idempotency_key, last_error, metadata FROM outbound_ledger "
                                    "WHERE state='awaiting_approval'"
                                ).fetchall()
                                for hold in holds:
                                    meta = _parse_metadata_dict(hold["metadata"])
                                    approval = _approval_id(hold["last_error"], meta)
                                    if approval:
                                        conn.execute(
                                            "UPDATE outbound_ledger SET bridge_approval_id=? WHERE idempotency_key=?",
                                            (approval, hold["idempotency_key"]),
                                        )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_bridge_hold ON outbound_ledger(bridge_approval_id) "
                                "WHERE bridge_approval_id IS NOT NULL"
                            )
                            conn.execute(
                                "CREATE UNIQUE INDEX IF NOT EXISTS idx_operation ON outbound_ledger(operation_id)"
                            )
                            conn.execute(
                                "UPDATE outbound_ledger SET operation_id = lower(hex(randomblob(16))) "
                                "WHERE operation_id IS NULL"
                            )
                            conn.execute(
                                "CREATE UNIQUE INDEX IF NOT EXISTS idx_local_proof "
                                "ON outbound_ledger(account_scope, target, proof_server_id) "
                                "WHERE proof_server_id IS NOT NULL"
                            )
                            conn.execute(
                                """CREATE TABLE IF NOT EXISTS outbound_attempts (
                                    attempt_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL,
                                    started_at REAL NOT NULL, dispatch_started_at REAL, finished_at REAL,
                                    breaker_threshold INTEGER NOT NULL DEFAULT 0, receipt TEXT
                                )"""
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_attempt_history "
                                "ON outbound_attempts(operation_id, started_at)"
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_ledger_state ON outbound_ledger(state, created_at);"
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_ledger_state_sent ON outbound_ledger(state, sent_at);"
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_ledger_activity ON outbound_ledger"
                                "(state, COALESCE(sent_at, dispatch_at, updated_at, created_at))"
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_ledger_target_sent ON outbound_ledger(target, sent_at);"
                            )
                            conn.execute(
                                "CREATE INDEX IF NOT EXISTS idx_ledger_body_sent ON outbound_ledger(body_hash, sent_at);"
                            )

                            conn.execute(
                                """
                                CREATE TABLE IF NOT EXISTS queue_state (
                                    id INTEGER PRIMARY KEY CHECK (id = 1),
                                    paused INTEGER NOT NULL DEFAULT 0,
                                    paused_reason TEXT,
                                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                                    last_failure_at REAL,
                                    last_sent_at REAL
                                );
                                """
                            )
                            qs_cols = self._table_columns(conn, "queue_state")
                            if "paused_reason" not in qs_cols:
                                conn.execute("ALTER TABLE queue_state ADD COLUMN paused_reason TEXT;")
                            if "consecutive_failures" not in qs_cols:
                                conn.execute(
                                    "ALTER TABLE queue_state ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0;"
                                )
                            if "last_failure_at" not in qs_cols:
                                conn.execute("ALTER TABLE queue_state ADD COLUMN last_failure_at REAL;")
                            if "last_sent_at" not in qs_cols:
                                conn.execute("ALTER TABLE queue_state ADD COLUMN last_sent_at REAL;")

                            conn.execute("INSERT OR IGNORE INTO queue_state (id, paused) VALUES (1, 0);")
                            self._expire(conn, time.time())
                            conn.execute("COMMIT;")
                        except Exception:
                            try:
                                conn.execute("ROLLBACK;")
                            except sqlite3.Error:
                                pass
                            raise
                    return
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                        time.sleep(0.01)
                        continue
                    raise

    @staticmethod
    def _insert(
        conn: sqlite3.Connection,
        req: OutboundRequest,
        state: str,
        meta: dict[str, Any],
        now: float,
    ) -> bool:
        cur = conn.execute(
            """INSERT INTO outbound_ledger
               (idempotency_key, target, body, source_msg_id, source_server_id, reply_to,
                state, metadata, created_at, updated_at, body_hash, operation_id, request_hash, account_scope)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(idempotency_key) DO NOTHING""",
            (
                req.idempotency_key,
                req.target.strip(),
                req.body,
                req.source_msg_id,
                req.source_server_id,
                req.reply_to,
                state,
                json.dumps(meta, ensure_ascii=False) if meta else None,
                now,
                now,
                normalize_body_hash(req.body),
                secrets.token_hex(16),
                request_digest(req, bool(meta.get("draft_only"))),
                account_scope(req.account_id),
            ),
        )
        return cur.rowcount == 1

    @staticmethod
    def _start_attempt(
        conn: sqlite3.Connection,
        key: str,
        now: float,
        lease: float,
        breaker_threshold: int = 0,
    ) -> dict[str, Any]:
        attempt = secrets.token_hex(16)
        conn.execute(
            "UPDATE outbound_ledger SET state='sending', attempt_id=?, dispatch_at=?, lease_until=?, "
            "receipt=NULL, last_error=NULL, updated_at=? WHERE idempotency_key=?",
            (attempt, now, now + lease, now, key),
        )
        row = dict(conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key=?", (key,)).fetchone())
        conn.execute(
            "INSERT INTO outbound_attempts(attempt_id, operation_id, started_at, breaker_threshold) VALUES (?, ?, ?, ?)",
            (attempt, row["operation_id"], now, breaker_threshold),
        )
        return row

    def begin_dispatch(self, claimed: dict[str, Any], req: OutboundRequest) -> bool:
        """Consume a claim once. No external call may precede this commit."""
        if (
            claimed["target"] != req.target
            or _parse_metadata_dict(claimed["metadata"]).get("display_name") != req.metadata.get("display_name")
        ):
            raise ValueError("Dispatch claim target changed")
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            changed = conn.execute(
                """UPDATE outbound_attempts SET dispatch_started_at=?
                   WHERE attempt_id=? AND operation_id=? AND dispatch_started_at IS NULL AND finished_at IS NULL
                   AND EXISTS (
                       SELECT 1 FROM outbound_ledger WHERE idempotency_key=? AND state='sending'
                       AND attempt_id=? AND operation_id=? AND lease_until>? AND request_hash=?
                   )""",
                (
                    now,
                    claimed["attempt_id"],
                    claimed["operation_id"],
                    req.idempotency_key,
                    claimed["attempt_id"],
                    claimed["operation_id"],
                    now,
                    request_digest(req, bool(req.metadata.get("draft_only"))),
                ),
            )
            if changed.rowcount != 1:
                raise ValueError("Dispatch claim expired, changed or already used")
            return not conn.execute("SELECT paused FROM queue_state WHERE id=1").fetchone()["paused"]

    def _defer_queued_before_dispatch(self, claimed: dict[str, Any], reason: str) -> dict[str, Any]:
        """Close a worker's preflight without a transport call. Never accept an adapter outcome here."""
        if reason not in ("queue_paused", "profile_unavailable"):
            raise ValueError("Expected a temporary local preflight failure")
        key = claimed["idempotency_key"]
        receipt = json.dumps(make_receipt(SendResult(DeliveryState.PENDING, reason, reason, "before_dispatch")))
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            self._expire(conn, now)
            changed = conn.execute(
                """UPDATE outbound_ledger SET state='pending', attempt_id=NULL, dispatch_at=NULL,
                   lease_until=NULL, receipt=?, last_error=?, updated_at=?
                   WHERE idempotency_key=? AND operation_id=? AND attempt_id=? AND state='sending'
                   AND lease_until>?""",
                (receipt, reason, now, key, claimed["operation_id"], claimed["attempt_id"], now),
            )
            if changed.rowcount:
                finished = conn.execute(
                    """UPDATE outbound_attempts SET finished_at=?, receipt=?
                       WHERE attempt_id=? AND operation_id=? AND dispatch_started_at IS NOT NULL
                       AND finished_at IS NULL""",
                    (now, receipt, claimed["attempt_id"], claimed["operation_id"]),
                )
                if finished.rowcount != 1:
                    raise ValueError("Expected a consumed preflight claim")
            return dict(conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key=?", (key,)).fetchone())

    @staticmethod
    def _record_failure(conn: sqlite3.Connection, ts: float, threshold: int, reason: str) -> None:
        conn.execute(
            "UPDATE queue_state SET consecutive_failures=consecutive_failures+1, last_failure_at=? WHERE id=1",
            (ts,),
        )
        if threshold > 0:
            conn.execute(
                "UPDATE queue_state SET paused=1, paused_reason=? WHERE id=1 AND paused=0 AND consecutive_failures>=?",
                (f"circuit_breaker: {reason[:200]}", threshold),
            )

    @staticmethod
    def _expire(conn: sqlite3.Connection, now: float) -> None:
        expired = conn.execute(
            """SELECT COALESCE(a.breaker_threshold,0) FROM outbound_ledger l
               LEFT JOIN outbound_attempts a ON l.attempt_id=a.attempt_id
               WHERE l.state='sending' AND COALESCE(l.lease_until, l.updated_at + 300) <= ?
               ORDER BY l.updated_at""",
            (now,),
        ).fetchall()
        if not expired:
            return
        for (threshold,) in expired:
            OutboundLedger._record_failure(conn, now, threshold, "lease_expired")
        # An old 'sending' row may represent a completed external action. Never requeue it.
        receipt = json.dumps(
            make_receipt(
                SendResult(
                    DeliveryState.UNKNOWN,
                    reason="lease_expired",
                    phase="recovery",
                )
            )
        )
        conn.execute(
            """UPDATE outbound_attempts SET finished_at=?, receipt=?
               WHERE attempt_id IN (
                   SELECT attempt_id FROM outbound_ledger WHERE state='sending'
                   AND COALESCE(lease_until, updated_at + 300) <= ?
               ) AND finished_at IS NULL""",
            (now, receipt, now),
        )
        conn.execute(
            """UPDATE outbound_ledger SET state='unknown', attempts=attempts+1,
               dispatch_at=COALESCE(dispatch_at, updated_at), last_error='lease_expired',
               receipt=?, updated_at=?, lease_until=NULL
               WHERE state='sending' AND COALESCE(lease_until, updated_at + 300) <= ?""",
            (receipt, now, now),
        )

    def recover_expired(self) -> None:
        # Keep ordinary inspection and idle queue polling off the writer lock.
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            now = time.time()
            if not conn.execute(
                "SELECT 1 FROM outbound_ledger WHERE state='sending' AND COALESCE(lease_until, updated_at+300)<=? LIMIT 1",
                (now,),
            ).fetchone():
                return
            conn.execute("BEGIN IMMEDIATE")
            self._expire(conn, now)

    def enqueue(self, req: OutboundRequest) -> bool:
        """Insert a reply once. Never replace an existing payload or receipt."""
        with self._open_conn() as conn, conn:
            return self._insert(conn, req, "pending", _parse_metadata_dict(req.metadata), time.time())

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        def lookup(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
            row = conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key=?", (key,)).fetchone()
            if not row:
                return None
            record = dict(row)
            if self.read_only:
                record.setdefault("attempts", None)
            lease = record.get("lease_until")
            if lease is None and record.get("updated_at") is not None:
                lease = record["updated_at"] + 300
            if record["state"] == "sending" and lease is not None and lease <= time.time():
                if self.read_only:
                    return {**record, "state": "unknown", "inference_reason": "lease_expired"}
                self.recover_expired()
                row = conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key=?", (key,)).fetchone()
                return dict(row) if row else None
            return record

        return self._read(lookup)

    def attempt_history(self, operation_id: str | None, limit: int = 10) -> list[dict[str, Any]]:
        if not operation_id:
            return []

        def history(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if self.read_only:
                fields = {"operation_id", "attempt_id", "started_at", "dispatch_started_at", "finished_at", "receipt"}
                if not fields.issubset(self._table_columns(conn, "outbound_attempts")):
                    return []
            rows = conn.execute(
                "SELECT attempt_id, started_at, dispatch_started_at, finished_at, receipt FROM outbound_attempts "
                "WHERE operation_id=? ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (operation_id, max(1, min(100, limit))),
            ).fetchall()
            return [{**dict(row), "receipt": parse_receipt(row["receipt"])} for row in rows]

        return self._read(history)

    def deliverable(self, limit: int = 100, *, account_id: str | None = None) -> List[Dict[str, Any]]:
        size = max(1, int(limit))
        return list(islice(self.iter_deliverable(size, account_id=account_id), size))

    def iter_deliverable(self, page_size: int = 100, *, account_id: str | None = None) -> Iterator[Dict[str, Any]]:
        """Walk the initial queue in stable order without holding a reader during authorization."""
        self.recover_expired()
        scope = account_scope(account_id) if account_id is not None else None
        size = max(1, min(500, int(page_size)))
        with self._open_conn() as conn:
            last = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM outbound_ledger").fetchone()[0]
        after = (float("-inf"), 0)
        while last:
            with self._open_conn() as conn:
                rows = conn.execute(
                    "SELECT rowid AS queue_row, * FROM outbound_ledger WHERE state IN (?, ?) "
                    "AND (? IS NULL OR COALESCE(account_scope, '') = ?) "
                    "AND rowid <= ? AND (created_at, rowid) > (?, ?) ORDER BY created_at, rowid LIMIT ?",
                    (*_DELIVERABLE, scope, scope, last, *after, size),
                ).fetchall()
            for item in rows:
                row = dict(item)
                after = row["created_at"], row.pop("queue_row")
                yield row
            if len(rows) < size:
                break

    def claim_deliverable(
        self, limit: int = 100, lease_seconds: float = 300.0, *, account_id: str = ""
    ) -> List[Dict[str, Any]]:
        """Claim queued rows once. An expired dispatch is never a queue candidate."""
        now = time.time()
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire(conn, now)
            if conn.execute("SELECT paused FROM queue_state WHERE id=1").fetchone()["paused"]:
                return []
            keys = conn.execute(
                "SELECT idempotency_key FROM outbound_ledger WHERE state IN (?, ?) "
                "AND COALESCE(account_scope, '')=? ORDER BY created_at LIMIT ?",
                (*_DELIVERABLE, account_scope(account_id), max(1, int(limit))),
            ).fetchall()
            return [self._start_attempt(conn, r[0], now, max(1.0, float(lease_seconds))) for r in keys]

    def claim_for_send(
        self,
        req: OutboundRequest,
        lease_seconds: float = 300.0,
        *,
        draft_only: Optional[bool] = None,
        queued_only: bool = False,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Claim one operation while preserving the policy-free test/helper API."""
        now = time.time()
        meta = _parse_metadata_dict(req.metadata)
        draft = bool(meta.get("draft_only")) if draft_only is None else bool(draft_only)
        meta["draft_only"] = draft
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire(conn, now)
            row = conn.execute(
                "SELECT * FROM outbound_ledger WHERE idempotency_key=?", (req.idempotency_key,)
            ).fetchone()
            if queued_only and (row is None or row["state"] not in _DELIVERABLE):
                return "unavailable", None
            if row is not None:
                outcome = _check_existing_claim(
                    dict(row),
                    target=req.target.strip(),
                    body=req.body,
                    req=req,
                    is_draft=draft,
                )
                if outcome is not None:
                    return outcome
            if conn.execute("SELECT paused FROM queue_state WHERE id=1").fetchone()["paused"]:
                return "paused", None
            if row is None:
                self._insert(conn, req, "pending", meta, now)
            else:
                merged = {**_parse_metadata_dict(row["metadata"]), **meta}
                conn.execute(
                    "UPDATE outbound_ledger SET metadata=?, request_hash=? WHERE idempotency_key=?",
                    (json.dumps(merged, ensure_ascii=False), request_digest(req, draft), req.idempotency_key),
                )
            return "claimed", self._start_attempt(conn, req.idempotency_key, now, max(1.0, float(lease_seconds)))

    @staticmethod
    def _check_delivery_rate_and_dedupe(
        conn: sqlite3.Connection,
        *,
        target: str,
        body: str,
        body_hash: str,
        policy: SendSafetyPolicy,
        now_ts: float,
        tm: time.struct_time,
        local_tm: Optional[time.struct_time],
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """Evaluate quiet hours, rate limits, quotas, and dedupe for actual outbound sends."""
        if policy.quiet_hours and not (policy.quiet_hours_exempt_self and target == "filehelper"):
            if is_in_quiet_hours(policy.quiet_hours, tm):
                return "quiet_hours", {
                    "code": "quiet_hours",
                    "reason": (f"Outbound sending paused during quiet hours ({policy.quiet_hours})"),
                    "quiet_hours": policy.quiet_hours,
                }

        midnight_ts = _local_midnight_ts(now_ts, local_tm)
        # Restrict the scan inside the write transaction, including long custom windows.
        earliest = now_ts - max(
            3600.0,
            policy.min_target_interval_seconds,
            policy.min_global_interval_seconds,
            policy.dedupe_window_seconds,
        )
        if policy.max_per_day > 0:
            earliest = min(earliest, midnight_ts)
        active_rows = conn.execute(
            """
            SELECT target, CASE WHEN body_hash IS NULL OR body_hash='' THEN body END AS body, body_hash,
                   COALESCE(sent_at, dispatch_at, updated_at, created_at) AS effective_ts
            FROM outbound_ledger
            WHERE state IN ('sent', 'sending', 'submitted', 'unknown')
              AND COALESCE(sent_at, dispatch_at, updated_at, created_at) >= ?;
            """,
            (earliest,),
        ).fetchall()

        if policy.min_target_interval_seconds > 0:
            target_times = [float(r["effective_ts"]) for r in active_rows if r["target"] == target]
            if target_times:
                elapsed = now_ts - max(target_times)
                if elapsed < policy.min_target_interval_seconds:
                    retry_after = max(0.0, policy.min_target_interval_seconds - elapsed)
                    return "rate_limited", {
                        "code": "min_target_interval",
                        "reason": (
                            f"Target send interval ({policy.min_target_interval_seconds}s) not elapsed for '{target}'"
                        ),
                        "retry_after": round(retry_after, 3),
                        "target": target,
                    }

        if policy.min_global_interval_seconds > 0 and active_rows:
            last_global = max(float(r["effective_ts"]) for r in active_rows)
            elapsed = now_ts - last_global
            if elapsed < policy.min_global_interval_seconds:
                retry_after = max(0.0, policy.min_global_interval_seconds - elapsed)
                return "rate_limited", {
                    "code": "min_global_interval",
                    "reason": (f"Global send interval ({policy.min_global_interval_seconds}s) not elapsed"),
                    "retry_after": round(retry_after, 3),
                }

        if policy.max_per_minute > 0:
            minute_cutoff = now_ts - 60.0
            minute_times = [float(r["effective_ts"]) for r in active_rows if float(r["effective_ts"]) > minute_cutoff]
            if len(minute_times) >= policy.max_per_minute:
                retry_after = max(0.0, sorted(minute_times)[-policy.max_per_minute] + 60.0 - now_ts)
                return "rate_limited", {
                    "code": "max_per_minute",
                    "reason": (f"Per-minute rate limit ({policy.max_per_minute}/min) exceeded"),
                    "limit": policy.max_per_minute,
                    "used": len(minute_times),
                    "retry_after": round(retry_after, 3),
                }

        if policy.max_per_hour > 0:
            hour_cutoff = now_ts - 3600.0
            hour_times = [float(r["effective_ts"]) for r in active_rows if float(r["effective_ts"]) > hour_cutoff]
            if len(hour_times) >= policy.max_per_hour:
                retry_after = max(0.0, sorted(hour_times)[-policy.max_per_hour] + 3600.0 - now_ts)
                return "quota_exceeded", {
                    "code": "max_per_hour",
                    "reason": (f"Hourly send quota ({policy.max_per_hour}/hr) exceeded"),
                    "limit": policy.max_per_hour,
                    "used": len(hour_times),
                    "retry_after": round(retry_after, 3),
                }

        if policy.max_per_day > 0:
            day_times = [float(r["effective_ts"]) for r in active_rows if float(r["effective_ts"]) >= midnight_ts]
            if len(day_times) >= policy.max_per_day:
                # Resolve the next calendar midnight independently on DST transitions.
                next_midnight = time.mktime((tm.tm_year, tm.tm_mon, tm.tm_mday + 1, 0, 0, 0, 0, 0, -1))
                retry_after = max(0.0, (next_midnight if local_tm is None else midnight_ts + 86400.0) - now_ts)
                return "quota_exceeded", {
                    "code": "max_per_day",
                    "reason": f"Daily send quota ({policy.max_per_day}/day) exceeded",
                    "limit": policy.max_per_day,
                    "used": len(day_times),
                    "retry_after": round(retry_after, 3),
                }

        if policy.dedupe_window_seconds > 0:
            dedupe_cutoff = now_ts - policy.dedupe_window_seconds
            matching_body = (
                r
                for r in active_rows
                if float(r["effective_ts"]) > dedupe_cutoff
                and (r["body_hash"] or normalize_body_hash(r["body"] or "")) == body_hash
            )
            # A stricter policy can see multiple earlier attempts per target.
            latest: dict[str, float] = {}
            for row in matching_body:
                peer = row["target"]
                latest[peer] = max(latest.get(peer, dedupe_cutoff), float(row["effective_ts"]))
            if target in latest:
                retry_after = latest[target] - dedupe_cutoff
                return "content_blocked", {
                    "code": "duplicate_body",
                    "reason": (
                        f"Identical message already attempted for '{target}' within "
                        f"{policy.dedupe_window_seconds}s dedupe window"
                    ),
                    "target": target,
                    "retry_after": round(retry_after, 3),
                }
            if policy.max_identical_targets_in_window > 0:
                if len(latest) >= policy.max_identical_targets_in_window:
                    retry_after = sorted(latest.values())[-policy.max_identical_targets_in_window] - dedupe_cutoff
                    return "content_blocked", {
                        "code": "broadcast_dedupe",
                        "reason": (
                            f"Identical message already attempted for {len(latest)} "
                            f"other target(s) within {policy.dedupe_window_seconds}s window"
                        ),
                        "distinct_targets": len(latest),
                        "retry_after": round(retry_after, 3),
                    }
        return None

    def claim_for_send_guarded(
        self,
        req: OutboundRequest,
        policy: SendSafetyPolicy,
        *,
        now: Optional[float] = None,
        local_tm: Optional[time.struct_time] = None,
        bypass_approval: bool = False,
        lease_seconds: float = 300.0,
        draft_only: Optional[bool] = None,
        queued_only: bool = False,
        require_approval_reason: Optional[str] = None,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Atomically evaluate ``SendSafetyPolicy`` and claim ``req`` inside ``BEGIN IMMEDIATE``."""
        target = (req.target or "").strip() if isinstance(req.target, str) else ""
        if not target:
            raise ValueError("target is required")
        if now is not None:
            now_ts = float(now)
        elif local_tm is not None:
            now_ts = float(time.mktime(local_tm))
        else:
            now_ts = time.time()
        tm = local_tm if local_tm is not None else time.localtime(now_ts)
        lease = max(1.0, float(lease_seconds))
        body_hash = normalize_body_hash(req.body)
        req_meta = _parse_metadata_dict(req.metadata)
        is_draft = bool(req_meta.get("draft_only")) if draft_only is None else bool(draft_only)
        req_meta["draft_only"] = is_draft

        with contextlib.closing(self._immediate_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._expire(conn, now_ts)
                # 1. Existing idempotency record checks
                row = conn.execute(
                    "SELECT * FROM outbound_ledger WHERE idempotency_key = ?;",
                    (req.idempotency_key,),
                ).fetchone()
                existing: Optional[Dict[str, Any]] = dict(row) if row is not None else None
                if queued_only and (existing is None or existing["state"] not in _DELIVERABLE):
                    conn.execute("COMMIT")
                    return "unavailable", None
                if existing is not None:
                    existing_outcome = _check_existing_claim(
                        existing,
                        target=target,
                        body=req.body,
                        is_draft=is_draft,
                        req=req,
                        bypass_approval=bypass_approval,
                    )
                    if existing_outcome is not None:
                        conn.execute("COMMIT;")
                        return existing_outcome

                # Preserve expiry recovery on all policy returns. No claim is written on denial.
                # 2. Check queue_state.paused
                q_row = conn.execute(
                    "SELECT paused, paused_reason, consecutive_failures FROM queue_state WHERE id = 1;"
                ).fetchone()
                if q_row and q_row["paused"]:
                    conn.execute("COMMIT;")
                    return "paused", {
                        "reason": q_row["paused_reason"] or "Outbound send queue is paused",
                        "paused_reason": q_row["paused_reason"],
                        "consecutive_failures": int(q_row["consecutive_failures"] or 0),
                    }

                # 3. Check target blocklist and group target restriction
                blocked = set(policy.blocked_targets)
                if target in blocked:
                    conn.execute("COMMIT;")
                    return "target_blocked", {
                        "code": "target_blocked",
                        "reason": f"Outbound target '{target}' is in blocked_targets",
                        "target": target,
                    }
                if not policy.allow_groups and is_group_target(target):
                    conn.execute("COMMIT;")
                    return "group_disabled", {
                        "code": "group_disabled",
                        "reason": f"Group target '{target}' is disabled when allow_groups=False",
                        "target": target,
                    }

                # 4. Check body content length & XML payloads
                if policy.max_body_length > 0 and len(req.body) > policy.max_body_length:
                    conn.execute("COMMIT;")
                    return "content_blocked", {
                        "code": "body_too_long",
                        "reason": (f"Message length {len(req.body)} exceeds max_body_length={policy.max_body_length}"),
                        "length": len(req.body),
                        "max_body_length": policy.max_body_length,
                    }
                if policy.block_xml_payloads and is_xml_payload(req.body):
                    conn.execute("COMMIT;")
                    return "content_blocked", {
                        "code": "xml_blocked",
                        "reason": "XML/appmsg outbound payloads are blocked by policy",
                    }

                # 5. Check approval / allowlist
                effective_allowlist = policy.effective_allowlist()
                existing_meta = _parse_metadata_dict(existing.get("metadata")) if existing is not None else {}
                existing_was_awaiting = existing is not None and (
                    existing["state"] == DeliveryState.AWAITING_APPROVAL.value or bool(existing_meta.get("approved"))
                )

                # A caller-provided bypass flag cannot create the grant it purports to use.
                bypass_approval = bypass_approval and existing_was_awaiting

                def _store_awaiting_approval(
                    reason: Optional[str] = None,
                ) -> Tuple[str, Dict[str, Any]]:
                    await_meta = dict(req_meta)
                    clean_reason = str(reason).strip() if reason else None
                    if clean_reason:
                        await_meta["approval_reason"] = clean_reason
                        if clean_reason == TOXIC_FLOW_REVIEW_REASON:
                            await_meta["toxic_flow_review_required"] = True
                    if existing is None:
                        self._insert(conn, req, "awaiting_approval", await_meta, now_ts)
                        if clean_reason:
                            conn.execute(
                                "UPDATE outbound_ledger SET last_error = ? WHERE idempotency_key = ?;",
                                (clean_reason, req.idempotency_key),
                            )
                    else:
                        merged_await_meta = {**existing_meta, **await_meta}
                        conn.execute(
                            "UPDATE outbound_ledger SET state = ?, body_hash = ?, metadata = ?, "
                            "last_error = COALESCE(?, last_error), updated_at = ? "
                            "WHERE idempotency_key = ?;",
                            (
                                DeliveryState.AWAITING_APPROVAL.value,
                                body_hash,
                                json.dumps(merged_await_meta, ensure_ascii=False),
                                clean_reason,
                                now_ts,
                                req.idempotency_key,
                            ),
                        )
                    stored = dict(
                        conn.execute(
                            "SELECT * FROM outbound_ledger WHERE idempotency_key = ?;",
                            (req.idempotency_key,),
                        ).fetchone()
                    )
                    conn.execute("COMMIT;")
                    stored["deduplicated"] = False
                    return "awaiting_approval", stored

                if (
                    policy.approval_mode == "all"
                    and not is_draft
                    and not bypass_approval
                    and not bool(existing_meta.get("approved"))
                ):
                    return _store_awaiting_approval(require_approval_reason)

                if target not in effective_allowlist:
                    if (
                        policy.approval_mode == "non_allowlist"
                        and not is_draft
                        and not bypass_approval
                        and not bool(existing_meta.get("approved"))
                    ):
                        return _store_awaiting_approval(require_approval_reason)
                    if policy.require_allowlist and not bypass_approval:
                        conn.execute("COMMIT;")
                        return "not_allowlisted", {
                            "code": "not_allowlisted",
                            "reason": f"Outbound target '{target}' is not in allowed_targets",
                            "target": target,
                        }

                if (
                    require_approval_reason
                    and not is_draft
                    and not bypass_approval
                    and not bool(existing_meta.get("approved"))
                ):
                    return _store_awaiting_approval(require_approval_reason)

                # 6-7. Quiet hours, rate limits, quotas & dedupe (real sends only)
                if not is_draft:
                    gate = self._check_delivery_rate_and_dedupe(
                        conn,
                        target=target,
                        body=req.body,
                        body_hash=body_hash,
                        policy=policy,
                        now_ts=now_ts,
                        tm=tm,
                        local_tm=local_tm,
                    )
                    if gate is not None:
                        conn.execute("COMMIT;")
                        return gate

                # 8. Claim as sending (persist approved=True in metadata if bypassing from approval)
                merged_meta = {**existing_meta, **req_meta}
                if bypass_approval:
                    merged_meta["approved"] = True
                    merged_meta.setdefault("approved_at", now_ts)
                if existing is None:
                    self._insert(conn, req, "pending", merged_meta, now_ts)
                else:
                    conn.execute(
                        "UPDATE outbound_ledger SET body_hash=?, metadata=?, request_hash=? WHERE idempotency_key=?",
                        (
                            body_hash,
                            json.dumps(merged_meta, ensure_ascii=False),
                            request_digest(req, is_draft),
                            req.idempotency_key,
                        ),
                    )
                claimed = self._start_attempt(
                    conn,
                    req.idempotency_key,
                    now_ts,
                    lease,
                    policy.circuit_breaker_threshold,
                )
                conn.execute("COMMIT;")
                return "claimed", claimed
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    @staticmethod
    def _save_late_receipt(
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        result: SendResult,
        ts: float,
    ) -> bool:
        """Keep evidence for the original expired attempt without lifting quarantine."""
        receipt = parse_receipt(row["receipt"])
        if row["state"] != "unknown" or receipt.get("reason") != "lease_expired" or "late" in receipt:
            return False
        late = make_receipt(result)
        receipt.update(late=late, late_at=ts)
        if late.get("server_id") and result.state in (DeliveryState.SENT, DeliveryState.SUBMITTED):
            receipt["server_id"] = late["server_id"]
        payload = json.dumps(receipt)
        conn.execute(
            "UPDATE outbound_attempts SET receipt=? WHERE attempt_id=?",
            (payload, row["attempt_id"]),
        )
        conn.execute(
            "UPDATE outbound_ledger SET receipt=?, updated_at=? WHERE operation_id=?",
            (payload, ts, row["operation_id"]),
        )
        return True

    def record_result(
        self,
        key: str,
        result: SendResult,
        *,
        attempt_id: str | None = None,
        circuit_breaker_threshold: int = 0,
        now: float | None = None,
        count_failure: bool = True,
        metadata_update: dict[str, Any] | None = None,
        queued_only: bool = False,
    ) -> dict[str, Any]:
        """Commit the outcome, attempt and queue counters together. Never reopen a held effect."""
        ts = time.time() if now is None else float(now)
        state = result.state.value
        if state in ("pending", "sending"):
            raise ValueError("An in-flight state is not a transport outcome")
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key=?", (key,)).fetchone()
            if row is None:
                raise KeyError("Outbound operation does not exist")
            if attempt_id is not None:
                if row["attempt_id"] != attempt_id:
                    return dict(row)
                if row["state"] != "sending":
                    self._save_late_receipt(conn, row, result, ts)
                    return dict(
                        conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key=?", (key,)).fetchone()
                    )
            elif row["state"] not in _DELIVERABLE:
                if queued_only or row["state"] != "sending":
                    return dict(row)
                # The compatibility mark_* methods have no token. They cannot
                # overrule an active dispatch that has consumed its claim.
                if conn.execute(
                    "SELECT 1 FROM outbound_attempts WHERE attempt_id=? AND dispatch_started_at IS NOT NULL",
                    (row["attempt_id"],),
                ).fetchone():
                    return dict(row)

            receipt = json.dumps(make_receipt(result))
            detail = redact_sensitive(result.detail)[:500] or None
            error = None if state in ("sent", "staged", "submitted") else detail
            meta = _parse_metadata_dict(row["metadata"])
            if metadata_update:
                meta.update(metadata_update)
            if result.approval_id and state == "awaiting_approval":
                meta["bridge_approval_id"] = result.approval_id
            if row["state"] == "sending" and row["attempt_id"]:
                conn.execute(
                    "UPDATE outbound_attempts SET finished_at=?, receipt=? WHERE attempt_id=? AND finished_at IS NULL",
                    (ts, receipt, row["attempt_id"]),
                )
            conn.execute(
                """UPDATE outbound_ledger SET state=?, attempts=attempts+?, last_error=?, receipt=?,
                   metadata=?, sent_at=?, updated_at=?, lease_until=NULL,
                   bridge_approval_id=COALESCE(?, bridge_approval_id) WHERE idempotency_key=?""",
                (
                    state,
                    int(not queued_only),
                    error,
                    receipt,
                    json.dumps(meta, ensure_ascii=False) if meta else None,
                    ts if state == "sent" else None,
                    ts,
                    _approval_id(detail, meta),
                    key,
                ),
            )
            if state == "sent":
                conn.execute("UPDATE queue_state SET consecutive_failures=0, last_sent_at=? WHERE id=1", (ts,))
            elif state in ("staged", "submitted", "awaiting_approval"):
                conn.execute("UPDATE queue_state SET consecutive_failures=0 WHERE id=1")
            elif state in ("failed", "unknown") and count_failure:
                self._record_failure(conn, ts, circuit_breaker_threshold, error or state)
            return dict(conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key=?", (key,)).fetchone())

    def mark_sent(self, key: str, *, now: Optional[float] = None) -> None:
        self.record_result(key, SendResult(DeliveryState.SENT), now=now)

    def mark_staged(self, key: str, *, now: Optional[float] = None) -> None:
        self.record_result(key, SendResult(DeliveryState.STAGED), now=now)

    def mark_awaiting_approval(
        self,
        key: str,
        detail: Optional[str] = None,
        *,
        metadata_update: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> None:
        self.record_result(
            key,
            SendResult(DeliveryState.AWAITING_APPROVAL, detail or ""),
            metadata_update=metadata_update,
            now=now,
        )

    def mark_failed(
        self,
        key: str,
        error: str = "",
        *,
        circuit_breaker_threshold: int = 0,
        now: Optional[float] = None,
        count_failure: bool = True,
    ) -> None:
        self.record_result(
            key,
            SendResult(DeliveryState.FAILED, error),
            now=now,
            circuit_breaker_threshold=circuit_breaker_threshold,
            count_failure=count_failure,
        )

    def mark_unwired(self, key: str, detail: str = "") -> None:
        self.record_result(key, SendResult(DeliveryState.UNWIRED, detail))

    def counts(self) -> Dict[str, int]:
        if not self.read_only:
            self.recover_expired()

        def aggregate(conn: sqlite3.Connection) -> Dict[str, int]:
            counts = {state.value: 0 for state in DeliveryState}
            columns = self._table_columns(conn, "outbound_ledger") if self.read_only else None
            if columns is not None:
                lease = "lease_until" if "lease_until" in columns else "NULL"
                fallback = "updated_at + 300" if "updated_at" in columns else "NULL"
                rows = conn.execute(
                    f"SELECT state, COUNT(*) AS n, SUM(COALESCE({lease}, {fallback}) <= ?) AS expired "
                    "FROM outbound_ledger GROUP BY state", (time.time(),)
                )
            else:
                rows = conn.execute("SELECT state, COUNT(*) AS n FROM outbound_ledger GROUP BY state;")
            for row in rows:
                counts[row["state"]] = row["n"]
                if self.read_only and row["state"] == "sending":
                    counts["inferred_unknown"] = row["expired"] or 0
            if expired := counts.get("inferred_unknown"):
                counts["sending"] -= expired
                counts["unknown"] += expired
            scope = "account_scope" if columns is None or "account_scope" in columns else "NULL"
            counts["unbound"] = conn.execute(
                "SELECT count(*) FROM outbound_ledger WHERE state IN ('pending','unwired','awaiting_approval') "
                f"AND COALESCE({scope}, '')=''"
            ).fetchone()[0]
            counts["processed"] = counts["sent"] + counts["failed"]
            return counts

        return self._read(aggregate)

    def set_paused(self, paused: bool, reason: Optional[str] = None) -> None:
        with self._open_conn() as conn:
            if paused:
                conn.execute(
                    "UPDATE queue_state SET paused = 1, paused_reason = ? WHERE id = 1;",
                    (redact_sensitive(reason)[:500] if reason else None,),
                )
            else:
                conn.execute(
                    "UPDATE queue_state SET paused = 0, paused_reason = NULL, consecutive_failures = 0 WHERE id = 1;"
                )
            conn.commit()

    def is_paused(self) -> bool:
        with self._open_conn() as conn:
            row = conn.execute("SELECT paused FROM queue_state WHERE id = 1;").fetchone()
            return bool(row and row["paused"])

    def queue_state(self) -> Dict[str, Any]:
        def read_state(conn: sqlite3.Connection) -> Dict[str, Any]:
            state = {}
            if not self.read_only or "id" in self._table_columns(conn, "queue_state"):
                row = conn.execute("SELECT * FROM queue_state WHERE id = 1;").fetchone()
                if row:
                    state = dict(row)
            return {
                "paused": bool(state.get("paused")),
                "paused_reason": state.get("paused_reason"),
                "consecutive_failures": int(state.get("consecutive_failures") or 0),
                "last_failure_at": state.get("last_failure_at"),
                "last_sent_at": state.get("last_sent_at"),
            }

        return self._read(read_state)

    def quota_usage(
        self,
        now: Optional[float] = None,
        local_tm: Optional[time.struct_time] = None,
    ) -> Dict[str, Any]:
        if now is not None:
            now_ts = float(now)
        elif local_tm is not None:
            now_ts = float(time.mktime(local_tm))
        else:
            now_ts = time.time()
        midnight_ts = _local_midnight_ts(now_ts, local_tm)
        with self._open_conn() as conn:
            rows = conn.execute(
                """
                SELECT COALESCE(sent_at, dispatch_at, updated_at, created_at) AS effective_ts
                FROM outbound_ledger
                WHERE state IN ('sent', 'sending', 'submitted', 'unknown')
                  AND COALESCE(sent_at, dispatch_at, updated_at, created_at) >= ?;
                """,
                (min(midnight_ts, now_ts - 3600.0),),
            ).fetchall()
            qs = conn.execute("SELECT last_sent_at FROM queue_state WHERE id = 1;").fetchone()
        times = [float(r["effective_ts"]) for r in rows]
        minute_count = sum(1 for ts in times if ts > now_ts - 60.0)
        hour_count = sum(1 for ts in times if ts > now_ts - 3600.0)
        day_count = sum(1 for ts in times if ts >= midnight_ts)
        return {
            "minute": minute_count,
            "hour": hour_count,
            "day": day_count,
            "last_sent_at": qs["last_sent_at"] if qs else None,
            "day_start": midnight_ts,
        }

    def list_unbound(self, limit: int = 100) -> list[dict[str, Any]]:
        """Inspect migration candidates locally without printing message bodies."""
        with self._open_conn() as conn:
            rows = conn.execute(
                """SELECT idempotency_key, operation_id, target, state, created_at, attempts
                   FROM outbound_ledger WHERE COALESCE(account_scope, '')=''
                   AND state IN ('pending','unwired','awaiting_approval')
                   ORDER BY created_at LIMIT ?""",
                (max(1, int(limit)),),
            )
            return [dict(row) for row in rows]

    def bind_unbound(self, key: str, *, account_id: str, target: str) -> dict[str, Any]:
        """Bind one unclaimed local item. Always revoke any earlier grant and require a new approval."""
        scope = account_scope(account_id)
        if not scope or not target.strip():
            raise ValueError("An account and target are required")
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT * FROM outbound_ledger WHERE idempotency_key=? AND target=?
                   AND COALESCE(account_scope,'')='' AND state IN ('pending','unwired','awaiting_approval')""",
                (key, target),
            ).fetchone()
            if row is None:
                raise ValueError("No matching unbound queue item")
            meta = json.loads(row["metadata"] or "{}")
            if not isinstance(meta, dict) or meta.get("bridge_approval_required") or row["bridge_approval_id"]:
                raise ValueError("External or invalid approvals cannot be rebound locally")
            if (row["attempts"] and row["state"] != "unwired") or meta.get("draft_only"):
                raise ValueError("Only unattempted local work or explicitly unwired replies may be bound")
            meta.pop("approved", None)
            meta.pop("approved_at", None)
            meta["bound_at"] = time.time()
            req = OutboundRequest(
                key,
                target,
                row["body"],
                source_msg_id=row["source_msg_id"],
                reply_to=row["reply_to"],
                source_server_id=row["source_server_id"],
                account_id=account_id,
                metadata=meta,
            )
            conn.execute(
                """UPDATE outbound_ledger SET state='awaiting_approval', account_scope=?, request_hash=?,
                   metadata=?, last_error=NULL, receipt=NULL, updated_at=? WHERE idempotency_key=?""",
                (scope, request_digest(req, False), json.dumps(meta, ensure_ascii=False), meta["bound_at"], key),
            )
            return {"operation_id": row["operation_id"], "idempotency_key": key, "status": "awaiting_approval"}

    def list_approvals(self, limit: int = 100, *, account_id: str | None = None) -> List[Dict[str, Any]]:
        limit = max(1, int(limit))
        scope = account_scope(account_id) if account_id is not None else None
        with self._open_conn() as conn:
            cur = conn.execute(
                "SELECT * FROM outbound_ledger WHERE state = ? "
                "AND (? IS NULL OR COALESCE(account_scope, '')=?) ORDER BY created_at ASC LIMIT ?;",
                (DeliveryState.AWAITING_APPROVAL.value, scope, scope, limit),
            )
            return [dict(r) for r in cur.fetchall()]

    def approve(self, key: str, *, account_id: str | None = None) -> Dict[str, Any]:
        now_ts = time.time()
        with contextlib.closing(self._immediate_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key = ?;", (key,)).fetchone()
                if row is None or (
                    account_id is not None and (row["account_scope"] or "") != account_scope(account_id)
                ):
                    conn.execute("ROLLBACK;")
                    return {
                        "status": "not_found",
                        "idempotency_key": key,
                        "updated": False,
                    }
                existing = dict(row)
                if existing["state"] != DeliveryState.AWAITING_APPROVAL.value:
                    conn.execute("ROLLBACK;")
                    return {
                        "status": existing["state"],
                        "idempotency_key": key,
                        "updated": False,
                        "record": existing,
                    }
                meta = _parse_metadata_dict(existing.get("metadata"))
                if meta.get("bridge_approval_required"):
                    conn.execute("ROLLBACK;")
                    return {
                        "status": "bridge_approval_required",
                        "idempotency_key": key,
                        "updated": False,
                        "record": existing,
                    }
                meta["approved"] = True
                meta["approved_at"] = now_ts
                conn.execute(
                    "UPDATE outbound_ledger SET state = ?, metadata = ?, last_error = NULL, updated_at = ? "
                    "WHERE idempotency_key = ?;",
                    (
                        DeliveryState.PENDING.value,
                        json.dumps(meta, ensure_ascii=False),
                        now_ts,
                        key,
                    ),
                )
                updated = dict(
                    conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key = ?;", (key,)).fetchone()
                )
                conn.execute("COMMIT;")
                return {
                    "status": DeliveryState.PENDING.value,
                    "idempotency_key": key,
                    "updated": True,
                    "record": updated,
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def reject(self, key: str, reason: str = "", *, account_id: str | None = None) -> Dict[str, Any]:
        now_ts = time.time()
        with contextlib.closing(self._immediate_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key = ?;", (key,)).fetchone()
                if row is None or (
                    account_id is not None and (row["account_scope"] or "") != account_scope(account_id)
                ):
                    conn.execute("ROLLBACK;")
                    return {
                        "status": "not_found",
                        "idempotency_key": key,
                        "updated": False,
                    }
                existing = dict(row)
                if existing["state"] in (
                    DeliveryState.SENT.value,
                    DeliveryState.SENDING.value,
                    DeliveryState.SUBMITTED.value,
                    DeliveryState.UNKNOWN.value,
                    DeliveryState.STAGED.value,
                ) or _parse_metadata_dict(existing["metadata"]).get("bridge_approval_required"):
                    conn.execute("ROLLBACK;")
                    return {
                        "status": existing["state"],
                        "idempotency_key": key,
                        "updated": False,
                        "record": existing,
                    }
                if existing["state"] == DeliveryState.REJECTED.value:
                    conn.execute("ROLLBACK;")
                    return {
                        "status": DeliveryState.REJECTED.value,
                        "idempotency_key": key,
                        "updated": False,
                        "record": existing,
                    }
                err_msg = redact_sensitive((reason or "").strip())[:500] or "rejected by operator"
                conn.execute(
                    "UPDATE outbound_ledger SET state = ?, last_error = ?, updated_at = ? WHERE idempotency_key = ?;",
                    (DeliveryState.REJECTED.value, err_msg, now_ts, key),
                )
                updated = dict(
                    conn.execute("SELECT * FROM outbound_ledger WHERE idempotency_key = ?;", (key,)).fetchone()
                )
                conn.execute("COMMIT;")
                return {
                    "status": DeliveryState.REJECTED.value,
                    "idempotency_key": key,
                    "updated": True,
                    "record": updated,
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise

    def reconcile(self, key: str, confirm: bool = False) -> Dict[str, Any]:
        """Read persisted evidence. An adapter acknowledgement cannot confirm local history."""
        rec = self.get(key)
        return {
            "idempotency_key": key,
            "record": rec,
            "status": rec["state"] if rec else "not_found",
            "state_confirmed_from_local_proof": bool(rec and rec.get("confirmed_at")),
        }

    def confirm_local(self, record: dict[str, Any], observed_id: str) -> bool:
        """Bind one independently observed outbound ID to one dispatch, without a new attempt."""
        observed_id = server_id(observed_id)
        if not observed_id or not record.get("account_scope"):
            return False
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM outbound_ledger WHERE operation_id=? AND attempt_id=?",
                (record["operation_id"], record["attempt_id"]),
            ).fetchone()
            if not current or not current["dispatch_at"] or current["state"] not in ("sent", "submitted", "unknown"):
                return False
            if parse_receipt(current["receipt"]).get("server_id") != observed_id:
                return False
            if current["confirmed_at"]:
                return current["proof_server_id"] == observed_id
            ts = time.time()
            try:
                conn.execute(
                    """UPDATE outbound_ledger SET state='sent', confirmed_at=?, proof_server_id=?,
                       sent_at=COALESCE(sent_at, dispatch_at), updated_at=?, last_error=NULL
                       WHERE operation_id=?""",
                    (ts, observed_id, ts, current["operation_id"]),
                )
            except sqlite3.IntegrityError:
                # A receipt cannot be counted as proof of two different local operations.
                return False
            conn.execute(
                "UPDATE queue_state SET last_sent_at=MAX(COALESCE(last_sent_at, 0), ?) WHERE id=1",
                (current["dispatch_at"],),
            )
            return True

    def claim_bridge_approval(
        self,
        approval_id: str,
        *,
        account_id: str = "",
        approve: bool = True,
        endpoint_scope: str = "",
        allowed_modes: set[str] | None = None,
        profile: Profile | None = None,
    ) -> dict[str, Any] | None:
        """Fence a linked approval before the bridge may act. Remote-only approvals have no local row."""
        clean_id = external_id(approval_id)
        if not clean_id:
            raise ValueError("Invalid bridge approval ID")
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM outbound_ledger WHERE bridge_approval_id=?",
                (clean_id,),
            ).fetchall()
            if not rows:
                if profile is not None:
                    raise ValueError("Profile decisions require a linked local hold")
                return None
            if len(rows) != 1:
                raise ValueError("Ambiguous bridge approval ID")
            row = rows[0]
            metadata = _parse_metadata_dict(row["metadata"])
            saved_endpoint = metadata.get("bridge_scope")
            if saved_endpoint and saved_endpoint != endpoint_scope:
                raise ValueError("Bridge approval belongs to another endpoint")
            if (row["account_scope"] or "") != account_scope(account_id):
                raise ValueError("Bridge approval belongs to another account")
            if row["state"] != "awaiting_approval":
                raise ValueError("Approval has already been attempted. Inspect its receipt before taking action.")
            mode = "stage" if metadata.get("draft_only") else "send"
            if approve and allowed_modes is not None and mode not in allowed_modes:
                raise ValueError(f"Bridge approval requires verified {mode} capability")
            if approve and (profile is not None or "connection_stamp" in metadata):
                if profile is None:
                    raise ValueError("The original connection profile is required")
                profile.check_approval(account_id, row["target"], metadata.get("connection_stamp"))
            if approve and conn.execute("SELECT paused FROM queue_state WHERE id=1").fetchone()["paused"]:
                raise ValueError("Outbound send queue is paused")
            now = time.time()
            previous = conn.execute(
                "SELECT breaker_threshold FROM outbound_attempts WHERE attempt_id=?",
                (row["attempt_id"],),
            ).fetchone()
            claimed = self._start_attempt(conn, row["idempotency_key"], now, 300.0, previous[0] if previous else 0)
            conn.execute(
                "UPDATE outbound_attempts SET dispatch_started_at=? WHERE attempt_id=?",
                (now, claimed["attempt_id"]),
            )
            return claimed

    def reconcile_bridge_approval(
        self,
        approval_id: str,
        *,
        delivery_state: str,
        reason: str = "",
        server_message_id: str | None = None,
        adapter_operation_id: str | None = None,
        account_id: str | None = None,
        attempt_id: str | None = None,
    ) -> Dict[str, Any]:
        """Apply a bridge receipt once. The direct API can also resolve an existing external hold."""
        clean_id = external_id(approval_id)
        if not clean_id:
            raise ValueError("Invalid bridge approval ID")
        if delivery_state not in ("sent", "staged", "rejected", "submitted", "unknown"):
            raise ValueError(f"Unsupported delivery_state {delivery_state!r}")

        updated_keys = []
        with contextlib.closing(self._immediate_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM outbound_ledger WHERE bridge_approval_id=?",
                (clean_id,),
            ).fetchall()
            if len(rows) > 1:
                raise ValueError("Ambiguous bridge approval ID")
            for row in rows:
                if (row["account_scope"] or "") != account_scope(account_id or ""):
                    raise ValueError("Bridge approval belongs to another account")
                if attempt_id is None:
                    if row["state"] != "awaiting_approval":
                        continue
                elif not attempt_id or row["attempt_id"] != attempt_id:
                    continue
                ts = time.time()
                meta = _parse_metadata_dict(row["metadata"])
                if meta.get("draft_only") and delivery_state in ("sent", "submitted"):
                    delivery_state = "unknown"
                meta.update(bridge_reconciled=True, bridge_approval_id=clean_id, bridge_reconciled_at=ts)
                result = SendResult(
                    DeliveryState(delivery_state),
                    reason="bridge_" + delivery_state,
                    phase="bridge_approval",
                    adapter_operation_id=adapter_operation_id,
                    server_id=server_message_id,
                    approval_id=clean_id,
                )
                if attempt_id and row["state"] != "sending":
                    if self._save_late_receipt(conn, row, result, ts):
                        updated_keys.append(str(row["idempotency_key"]))
                        delivery_state = "unknown"
                    continue
                receipt = json.dumps(make_receipt(result))
                error = None
                if delivery_state == "rejected":
                    error = redact_sensitive(reason.strip())[:500] or "rejected on bridge"
                elif delivery_state == "unknown":
                    error = "bridge_result_unknown"
                if attempt_id:
                    conn.execute(
                        "UPDATE outbound_attempts SET finished_at=?, receipt=? WHERE attempt_id=?",
                        (ts, receipt, attempt_id),
                    )
                conn.execute(
                    """UPDATE outbound_ledger SET state=?, last_error=?, metadata=?, receipt=?,
                       attempts=attempts+?, dispatch_at=?, sent_at=?, updated_at=?, lease_until=NULL
                       WHERE idempotency_key=?""",
                    (
                        delivery_state,
                        error,
                        json.dumps(meta, ensure_ascii=False),
                        receipt,
                        int(bool(attempt_id)),
                        row["dispatch_at"] if attempt_id else ts,
                        ts if delivery_state == "sent" else None,
                        ts,
                        row["idempotency_key"],
                    ),
                )
                updated_keys.append(str(row["idempotency_key"]))
                if delivery_state == "sent":
                    conn.execute("UPDATE queue_state SET consecutive_failures=0, last_sent_at=? WHERE id=1", (ts,))
                elif delivery_state == "unknown" and attempt_id:
                    threshold = conn.execute(
                        "SELECT breaker_threshold FROM outbound_attempts WHERE attempt_id=?",
                        (attempt_id,),
                    ).fetchone()
                    self._record_failure(conn, ts, threshold[0] if threshold else 0, "bridge_result_unknown")
        return {
            "matched_count": len(updated_keys),
            "updated_keys": updated_keys,
            "state": delivery_state,
            "approval_id": clean_id,
        }

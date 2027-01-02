# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Passphrase-shared snapshots. The transport only sees opaque bytes and CAS tokens."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import struct
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from chatvault_mcp.private_files import cross_process_file_lock, private_output
from chatvault_mcp.sync_e2e.crypto import (
    NONCE_LEN,
    SALT_LEN,
    SyncError,
    aead_decrypt,
    aead_encrypt,
    canonical_json,
    derive_kek,
    derive_subkey,
)
from chatvault_mcp.sync_e2e.snapshot_files import MAX_DATA, FileTree, checked_path, disjoint, read_regular

_MAGIC = b"CVSNAP01"
_HEADER_LEN = len(_MAGIC) + SALT_LEN
_MAX_MANIFEST = 4 * 1024 * 1024
_MAX_BLOB = _HEADER_LEN + NONCE_LEN + 16 + 4 + _MAX_MANIFEST + MAX_DATA
_CHECKPOINT = struct.Struct(">Q32s?")


class SnapshotConflict(SyncError):
    """The client and relay no longer agree on the base revision."""


class SnapshotTransport(Protocol):
    """One opaque object per vault. Implementations must provide atomic conditional writes."""

    local_root: Path | None

    def read(self) -> bytes | None: ...

    def compare_and_swap(self, expected: bytes | None, blob: bytes) -> None:
        """Replace only at this SHA-256 digest (None means absent), else raise SnapshotConflict."""
        ...


class DirectoryTransport:
    def __init__(self, root: Path):
        self.local_root = checked_path(root)
        self.path = self.local_root / "chatvault-snapshots" / "head.bin"

    def read(self) -> bytes | None:
        try:
            return read_regular(checked_path(self.path), _MAX_BLOB)
        except FileNotFoundError:
            return None

    def compare_and_swap(self, expected: bytes | None, blob: bytes) -> None:
        with cross_process_file_lock(self.path):
            current = self.read()
            if (sha256(current).digest() if current is not None else None) != expected:
                raise SnapshotConflict("Relay changed during publication. Check status and pull first.")
            with private_output(self.path, replace=expected is not None) as stream:
                stream.write(blob)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpSnapshotTransport:
    """Opaque HTTP object relay using conditional ETag writes for compare-and-swap.

    The server must return bytes on GET (404 when absent) and accept PUT with
    either ``If-None-Match: *`` (absent expected head) or a strong ``If-Match``
    matching the SHA-256 hex of the previous blob. It must atomically compare
    and replace before responding and return 200, 201 or 204 on success, or
    404/409/412 on a missing or mismatched base. Redirects are not followed.
    """

    local_root = None

    def __init__(self, url: str, *, token: str | None = None, timeout: float = 15.0):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("Relay URL must use http or https.")
        self.url = url
        self._token = token or None
        self.timeout = timeout
        self._opener = build_opener(_NoRedirect())

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/octet-stream"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def read(self) -> bytes | None:
        request = Request(self.url, method="GET", headers=self._headers())
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                data = response.read(_MAX_BLOB + 1)
        except HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code in (401, 403):
                raise SyncError("Relay authentication failed.") from None
            raise SyncError("Relay request failed.") from None
        except (URLError, TimeoutError, OSError, HTTPException, ValueError):
            raise SyncError("Relay request failed.") from None
        if len(data) > _MAX_BLOB:
            raise SyncError("Relay snapshot size limit exceeded.")
        return data

    def compare_and_swap(self, expected: bytes | None, blob: bytes) -> None:
        if len(blob) > _MAX_BLOB:
            raise SyncError("Relay snapshot size limit exceeded.")
        headers = self._headers()
        headers["Content-Type"] = "application/octet-stream"
        if expected is None:
            headers["If-None-Match"] = "*"
        else:
            headers["If-Match"] = f'"{expected.hex()}"'
        request = Request(self.url, data=blob, method="PUT", headers=headers)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                if response.status not in (200, 201, 204):
                    raise SyncError("Relay request failed.")
        except HTTPError as exc:
            if exc.code in (404, 409, 412):
                raise SnapshotConflict("Relay changed during publication. Check status and pull first.") from None
            if exc.code in (401, 403):
                raise SyncError("Relay authentication failed.") from None
            raise SyncError("Relay request failed.") from None
        except (URLError, TimeoutError, OSError, HTTPException, ValueError):
            raise SyncError("Relay request failed.") from None


@dataclass(frozen=True)
class SnapshotStatus:
    vault_id: str
    local_version: int | None
    relay_version: int
    needs_pull: bool


@dataclass(frozen=True)
class SnapshotDiff:
    direction: str
    added: int
    changed: int
    removed: int
    unchanged: int
    needs_pull: bool


@dataclass(frozen=True, repr=False)
class _Head:
    header: bytes
    key: bytes
    history: list[str]
    tree: FileTree
    digest: bytes

    @classmethod
    def open(cls, blob: bytes, passphrase: str) -> _Head:
        if not blob.startswith(_MAGIC) or not _HEADER_LEN + NONCE_LEN + 16 + 4 <= len(blob) <= _MAX_BLOB:
            raise SyncError("Invalid or unsupported snapshot header.")
        header = blob[:_HEADER_LEN]
        key = _snapshot_key(passphrase, header)
        plain = _open(key, blob[_HEADER_LEN:], header)
        length = int.from_bytes(plain[:4], "big")
        if length > _MAX_MANIFEST or length > len(plain) - 4:
            raise SyncError("Invalid manifest length.")
        try:
            manifest = json.loads(plain[4 : 4 + length].decode("utf-8"))
            history = manifest["history"]
            if not isinstance(history, list) or not all(
                isinstance(item, str) and re.fullmatch("[0-9a-f]{64}", item) for item in history
            ):
                raise SyncError("Invalid snapshot history.")
            tree = FileTree(manifest["entries"], plain[4 + length :])
            tree.validate()
            if not history and tree.entries:
                raise SyncError("Invalid initial revision.")
        except (ValueError, KeyError, TypeError, RecursionError):
            raise SyncError("Invalid snapshot manifest.") from None
        return cls(header, key, history, tree, sha256(blob).digest())

    def status(self, local: int | None) -> SnapshotStatus:
        version = len(self.history)
        vault_id = sha256(b"chatvault.snapshot.id.v1" + self.key).hexdigest()[:32]
        return SnapshotStatus(vault_id, local, version, local != version)


def _regular_files(tree: FileTree) -> dict[str, memoryview]:
    files: dict[str, memoryview] = {}
    offset = 0
    data = memoryview(tree.data)
    for name, size in tree.entries:
        if size is not None:
            files[name] = data[offset : offset + size]
            offset += size
    return files


def _compare_trees(source: FileTree, relay: FileTree) -> tuple[int, int, int, int]:
    left = _regular_files(source)
    right = _regular_files(relay)
    shared = left.keys() & right.keys()
    changed = sum(left[name] != right[name] for name in shared)
    return (
        sum(name not in right for name in left),
        changed,
        sum(name not in left for name in right),
        len(shared) - changed,
    )


def _snapshot_key(passphrase: str, header: bytes) -> bytes:
    if not passphrase:
        raise SyncError("A non-empty passphrase is required.")
    salt = header[len(_MAGIC) :]
    return derive_subkey(derive_kek(passphrase, salt), salt=salt, info=b"chatvault.snapshot.v1")


def _seal(key: bytes, plain: bytes, aad: bytes) -> bytes:
    nonce, ciphertext = aead_encrypt(key, plain, aad=aad)
    return nonce + ciphertext


def _open(key: bytes, sealed: bytes, aad: bytes) -> bytes:
    return aead_decrypt(key, sealed[:NONCE_LEN], sealed[NONCE_LEN:], aad=aad)


def _encode(header: bytes, key: bytes, history: list[str], tree: FileTree) -> bytes:
    manifest = canonical_json({"history": history, "entries": tree.entries})
    if len(manifest) > _MAX_MANIFEST:
        raise SyncError("Manifest size limit exceeded.")
    plain = len(manifest).to_bytes(4, "big") + manifest + tree.data
    return header + _seal(key, plain, header)


class SnapshotClient:
    """Pin a relay lineage locally. Only a successful push or restore advances the write base."""

    def __init__(self, state_dir: Path, transport: SnapshotTransport):
        self.root = checked_path(state_dir)
        self.transport = transport
        self.state = self.root / "chatvault-client" / "checkpoint.bin"
        if transport.local_root is not None:
            disjoint(self.root, transport.local_root)

    def _tree_path(self, path: Path) -> Path:
        path = checked_path(path)
        disjoint(path, self.root)
        if self.transport.local_root is not None:
            disjoint(path, self.transport.local_root)
        return path

    def _save(self, head: _Head, *, joined: bool = False) -> SnapshotStatus:
        version = len(head.history)
        data = _CHECKPOINT.pack(version, head.digest, joined)
        with private_output(self.state) as stream:
            stream.write(_seal(head.key, data, b"checkpoint:" + head.header))
        return head.status(None if joined else version)

    def init(self, passphrase: str) -> SnapshotStatus:
        """Create a new vault or join an authenticated head without granting a stale write base."""
        with cross_process_file_lock(self.state):
            if self.state.exists() or self.state.is_symlink():
                raise SyncError("Client already initialized. Use status.")
            blob = self.transport.read()
            if blob is None:
                header = _MAGIC + os.urandom(SALT_LEN)
                key = _snapshot_key(passphrase, header)
                tree = FileTree([], b"")
                blob = _encode(header, key, [], tree)
                self.transport.compare_and_swap(None, blob)
                return self._save(_Head(header, key, [], tree, sha256(blob).digest()))
            head = _Head.open(blob, passphrase)
            return self._save(head, joined=bool(head.history))

    def _load(self, passphrase: str) -> tuple[_Head, SnapshotStatus]:
        try:
            state = read_regular(checked_path(self.state), 256)
        except FileNotFoundError:
            raise SyncError("Client not initialized. Run init first.") from None
        blob = self.transport.read()
        if blob is None:
            raise SnapshotConflict("Relay head is missing. Check the relay directory.")
        head = _Head.open(blob, passphrase)
        raw = _open(head.key, state, b"checkpoint:" + head.header)
        if len(raw) != _CHECKPOINT.size:
            raise SyncError("Invalid client checkpoint.")
        version, digest, joined = _CHECKPOINT.unpack(raw)
        if version > len(head.history):
            raise SnapshotConflict("Relay is older than the client checkpoint.")
        pinned = head.digest.hex() if version == len(head.history) else head.history[version]
        if pinned != digest.hex():
            raise SnapshotConflict("Relay history diverges from the client checkpoint.")
        return head, head.status(None if joined else version)

    def status(self, passphrase: str) -> SnapshotStatus:
        with cross_process_file_lock(self.state):
            return self._load(passphrase)[1]

    def diff(self, passphrase: str, source: Path) -> SnapshotDiff:
        """Compare SOURCE with the authenticated relay head without writing any state."""
        source = self._tree_path(source)
        # Read atomic snapshots as observed. Taking the writer lock would
        # create state directories and a persistent lock even before init.
        head, status = self._load(passphrase)
        tree = FileTree.capture(source)
        added, changed, removed, unchanged = _compare_trees(tree, head.tree)
        return SnapshotDiff(
            direction="source_to_relay",
            added=added,
            changed=changed,
            removed=removed,
            unchanged=unchanged,
            needs_pull=status.needs_pull,
        )

    def push(self, passphrase: str, source: Path) -> SnapshotStatus:
        source = self._tree_path(source)
        with cross_process_file_lock(self.state):
            head, status = self._load(passphrase)
            if status.needs_pull:
                raise SnapshotConflict("Stale client. Pull to a new directory and reconcile before pushing.")
            tree = FileTree.capture(source)
            if not tree.entries:
                raise SyncError("Refusing to publish an empty directory.")
            if head.tree == tree:
                return status
            history = [*head.history, head.digest.hex()]
            blob = _encode(head.header, head.key, history, tree)
            self.transport.compare_and_swap(head.digest, blob)
            return self._save(_Head(head.header, head.key, history, tree, sha256(blob).digest()))

    def pull(self, passphrase: str, output: Path) -> SnapshotStatus:
        output = self._tree_path(output)
        with cross_process_file_lock(self.state):
            head, _ = self._load(passphrase)
            if not head.history:
                raise SyncError("No snapshot published yet.")
            with head.tree.restoring(output):
                return self._save(head)

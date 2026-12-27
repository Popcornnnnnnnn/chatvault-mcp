# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Exercise the public CLI, conditional transport, and restore boundaries offline."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.sync_e2e import (
    DecryptionError,
    DirectoryTransport,
    SnapshotClient,
    SnapshotConflict,
    SyncError,
)
from chatvault_mcp.sync_e2e.snapshot_files import FileTree
from chatvault_mcp.update import SKIP_SUBCOMMANDS

PASSPHRASE = "synthetic snapshot phrase"
PAYLOAD = b"synthetic-export-bytes\0\xff"
FILENAME = "private-synthetic-export.bin"


@pytest.fixture
def source(tmp_path: Path) -> Path:
    folder = tmp_path / "export"
    (folder / "资料").mkdir(parents=True)
    (folder / "资料" / FILENAME).write_bytes(PAYLOAD)
    (folder / "empty").mkdir()
    (folder / ".zero").touch()
    return folder


def test_cli_two_homes_converge_and_new_joiner_cannot_publish_blind(tmp_path, source):
    runner = CliRunner()
    relay = tmp_path / "relay"

    def run(home, command, *paths, error=None, password=PASSPHRASE):
        args = ["e2e-sync", "--relay", str(relay), "--passphrase-stdin", command, *map(str, paths)]
        result = runner.invoke(
            main, args, input=password + "\n", env={"HOME": str(tmp_path / home), "USERPROFILE": str(tmp_path / home)}
        )
        assert all(secret not in result.output for secret in (password, FILENAME, str(tmp_path)))
        if error:
            assert result.exit_code == 1 and error in result.output, result.output
            return
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    assert "e2e-sync" in SKIP_SUBCOMMANDS
    run("a", "status", error="not initialized")
    first = run("a", "init")
    assert first["local_version"] == first["relay_version"] == 0
    run("a", "init", error="already initialized")
    run("a", "pull", tmp_path / "nothing", error="No snapshot")
    before = (source / "资料" / FILENAME).stat().st_mode
    pushed = run("a", "push", source)
    assert pushed["local_version"] == 1
    assert (source / "资料" / FILENAME).stat().st_mode == before
    assert run("a", "push", source) == pushed
    run("b", "init", password="incorrect", error="Authentication failed")
    joined = run("b", "init")
    assert joined["vault_id"] == first["vault_id"]
    assert joined["needs_pull"] and joined["local_version"] is None
    run("b", "push", source, error="Stale client")
    run("b", "pull", source, error="already exists")
    assert run("b", "status") == joined
    copy = tmp_path / "copy"
    assert run("b", "pull", copy) == pushed
    assert (copy / "资料" / FILENAME).read_bytes() == PAYLOAD
    assert (copy / "empty").is_dir() and (copy / ".zero").read_bytes() == b""
    if os.name != "nt":
        assert stat.S_IMODE(copy.stat().st_mode) == 0o700
        assert stat.S_IMODE((copy / "资料" / FILENAME).stat().st_mode) == 0o600
    (copy / ".zero").write_text("reply", encoding="utf-8")
    second = run("b", "push", copy)
    assert second["relay_version"] == 2
    assert run("a", "status")["needs_pull"]
    run("a", "push", source, error="Stale client")
    output = tmp_path / "restored"
    assert run("a", "pull", output) == second == run("b", "status")
    assert (output / ".zero").read_text() == "reply"
    assert (source / ".zero").read_bytes() == b""
    for root in (relay, tmp_path / "a", tmp_path / "b"):
        for path in root.rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                assert all(marker not in raw for marker in (PASSPHRASE.encode(), FILENAME.encode(), PAYLOAD))
                if os.name != "nt":
                    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_tampering_replay_and_divergent_histories_fail_closed(tmp_path, source):
    relay = DirectoryTransport(tmp_path / "relay")
    a = SnapshotClient(tmp_path / "a", relay)
    b = SnapshotClient(tmp_path / "b", relay)
    a.init(PASSPHRASE)
    b.init(PASSPHRASE)
    genesis = relay.read()
    a.push(PASSPHRASE, source)
    original = relay.read()
    checkpoint = b.state.read_bytes()
    output = tmp_path / "output"
    for index in (0, 10, 44, len(original) - 1):
        damaged = bytearray(original)
        damaged[index] ^= 1
        relay.path.write_bytes(damaged)
        with pytest.raises(SyncError):
            b.pull(PASSPHRASE, output)
        assert not output.exists() and b.state.read_bytes() == checkpoint
    relay.path.write_bytes(original)
    with pytest.raises(DecryptionError):
        b.pull("wrong", output)
    assert not output.exists()
    relay.path.write_bytes(genesis)
    with pytest.raises(SnapshotConflict):
        a.push(PASSPHRASE, source)
    b.push(PASSPHRASE, source)
    with pytest.raises(SnapshotConflict):
        a.status(PASSPHRASE)
    (source / "second").touch()
    b.push(PASSPHRASE, source)
    with pytest.raises(SnapshotConflict):
        a.pull(PASSPHRASE, output)
    assert not output.exists()
    relay.path.unlink()
    with pytest.raises(SnapshotConflict):
        b.push(PASSPHRASE, source)
    assert not relay.path.exists()


def test_conditional_publication_rechecks_after_capture(tmp_path, source):
    relay = DirectoryTransport(tmp_path / "relay")
    client = SnapshotClient(tmp_path / "a", relay)
    client.init(PASSPHRASE)
    old = relay.read()
    checkpoint = client.state.read_bytes()

    class RacingTransport:
        local_root = None

        def read(self):
            return old

        def compare_and_swap(self, expected, blob):
            assert expected == sha256(old).digest()
            client.push(PASSPHRASE, source)
            relay.compare_and_swap(expected, blob)

    other = SnapshotClient(tmp_path / "b", relay)
    other.init(PASSPHRASE)
    before = other.state.read_bytes()
    with pytest.raises(SnapshotConflict):
        SnapshotClient(tmp_path / "b", RacingTransport()).push(PASSPHRASE, source)
    assert before == other.state.read_bytes() and checkpoint != client.state.read_bytes()
    assert other.pull(PASSPHRASE, tmp_path / "restored") == client.status(PASSPHRASE)


@pytest.mark.parametrize(
    "entries",
    [
        [["../escape", 0]],
        [["/absolute", 0]],
        [["D:relative", 0]],
        [["x\\..\\file", 0]],
        [["x:stream", 0]],
        [["CON.txt", 0]],
        [[".", 0]],
        [["a", 0], ["A", 0]],
        [["a", 0], ["a/b", 0]],
        [["a", None], ["a/../outside", 0]],
        [["x", 10]],
        [["x", -1]],
    ],
)
def test_unsafe_manifest_never_creates_output(tmp_path, entries):
    output = tmp_path / "output"
    with pytest.raises(SyncError):
        FileTree(entries, b"").restore(output)
    assert not output.exists() and not (tmp_path / "escape").exists()


def test_refuse_links_overlaps_and_cleanup_partial_restore(tmp_path, source, monkeypatch):
    relay = DirectoryTransport(tmp_path / "relay")
    client = SnapshotClient(tmp_path / "client", relay)
    client.init(PASSPHRASE)
    with pytest.raises(SyncError):
        client.push(PASSPHRASE, tmp_path)
    with pytest.raises(SyncError):
        client.pull(PASSPHRASE, relay.local_root / "output")
    if os.name != "nt":
        link = source / "link"
        link.symlink_to(tmp_path / "client", target_is_directory=True)
        with pytest.raises(SyncError):
            client.push(PASSPHRASE, source)
        with pytest.raises(OSError):
            client.pull(PASSPHRASE, link / "out")
        link.unlink()
    client.push(PASSPHRASE, source)
    target = tmp_path / "new"
    original = os.fsync

    def fail_on_output(fd):
        if target.exists():
            raise OSError("synthetic write failure")
        original(fd)

    monkeypatch.setattr(os, "fsync", fail_on_output)
    with pytest.raises(OSError):
        client.pull(PASSPHRASE, target)
    assert not target.exists()


def test_checkpoint_authentication_binds_vault_even_with_reused_passphrase(tmp_path, source):
    relay = DirectoryTransport(tmp_path / "relay")
    other = DirectoryTransport(tmp_path / "other")
    client = SnapshotClient(tmp_path / "client", relay)
    original = client.init(PASSPHRASE)
    alternate = SnapshotClient(tmp_path / "alternate", other).init(PASSPHRASE)
    assert original.vault_id != alternate.vault_id
    with pytest.raises(DecryptionError):
        SnapshotClient(client.root, other).push(PASSPHRASE, source)
    head = relay.read()
    client.state.write_bytes(client.state.read_bytes()[:-1])
    with pytest.raises(DecryptionError):
        client.push(PASSPHRASE, source)
    assert relay.read() == head


def test_size_limit_prevents_publication(tmp_path, source, monkeypatch):
    client = SnapshotClient(tmp_path / "client", DirectoryTransport(tmp_path / "relay"))
    initial = client.init(PASSPHRASE)
    monkeypatch.setattr("chatvault_mcp.sync_e2e.snapshot_files.MAX_DATA", len(PAYLOAD) - 1)
    with pytest.raises(SyncError, match="size limit"):
        client.push(PASSPHRASE, source)
    assert client.status(PASSPHRASE) == initial


def test_restore_cleanup_leaves_unrelated_files_alone(tmp_path, monkeypatch):
    output = tmp_path / "copy"
    other = output / "other"

    def fail(fd):
        other.write_bytes(b"keep")
        raise OSError("synthetic write failure")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(SyncError, match="remaining plaintext"):
        FileTree([["file", 1]], b"x").restore(output)
    assert other.read_bytes() == b"keep"
    assert not (output / "file").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlink privilege")
def test_tree_checks_linked_root_even_when_used_directly(tmp_path, source):
    link = tmp_path / "link"
    link.symlink_to(source, target_is_directory=True)
    with pytest.raises(OSError):
        FileTree.capture(link)
    with pytest.raises(OSError):
        FileTree([], b"").restore(link / "new")
    assert not (source / "new").exists()


def test_checkpoint_write_failure_rolls_back_and_allows_retry(tmp_path, source, monkeypatch):
    relay = DirectoryTransport(tmp_path / "relay")
    writer = SnapshotClient(tmp_path / "writer", relay)
    writer.init(PASSPHRASE)
    pushed = writer.push(PASSPHRASE, source)
    reader = SnapshotClient(tmp_path / "reader", relay)
    joined = reader.init(PASSPHRASE)
    output = tmp_path / "copy"

    def fail(head):
        assert (output / "资料" / FILENAME).read_bytes() == PAYLOAD
        raise OSError("synthetic checkpoint failure")

    with monkeypatch.context() as patch:
        patch.setattr(reader, "_save", fail)
        with pytest.raises(OSError, match="checkpoint failure"):
            reader.pull(PASSPHRASE, output)
    assert not output.exists()
    assert reader.status(PASSPHRASE) == joined
    assert reader.pull(PASSPHRASE, output) == pushed

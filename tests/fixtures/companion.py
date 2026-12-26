# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import chatvault_mcp
from chatvault_mcp.companion.profile import ConnectionProblem, initialize_demo

_SYNTHETIC_COMPANION_BODY = r'''# Copyright (C) 2026 chatvault-mcp contributors
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import stat
import sys
import uuid

VERSION = 1
MAX_REQUEST = 4096
MAX_RESPONSE = 512 * 1024
MAX_REGISTRY = 256 * 1024
BOOT = str(uuid.uuid4()).lower()
PRODUCT_VERSION = __VERSION_JSON__


class Failure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _is_int(value):
    return type(value) is int


def _validate_change(raw):
    if not isinstance(raw, dict):
        raise Failure("malformed")
    seq = raw.get("seq")
    kind = raw.get("kind")
    if not _is_int(seq) or not isinstance(kind, str):
        raise Failure("malformed")
    return {"seq": seq, "kind": kind}


def _validate_conversation(raw):
    if not isinstance(raw, dict):
        raise Failure("malformed")
    cid = raw.get("id")
    head = raw.get("head")
    events = raw.get("events")
    if not isinstance(cid, str) or not _is_int(head) or not isinstance(events, list):
        raise Failure("malformed")
    return {"id": cid, "head": head, "events": [_validate_change(item) for item in events]}


def _validate_instance(raw):
    if not isinstance(raw, dict):
        raise Failure("malformed")
    account = raw.get("account")
    iid = raw.get("id")
    build = raw.get("build")
    generation = raw.get("generation")
    observed_at = raw.get("observed_at")
    connected = raw.get("connected")
    logged_in = raw.get("logged_in")
    enabled = raw.get("enabled")
    grants = raw.get("grants")
    conversations = raw.get("conversations")
    if (
        not isinstance(account, str)
        or not isinstance(iid, str)
        or not isinstance(build, str)
        or not _is_int(generation)
        or not _is_int(observed_at)
        or type(connected) is not bool
        or type(logged_in) is not bool
        or type(enabled) is not bool
        or not isinstance(grants, list)
        or not all(isinstance(g, str) for g in grants)
        or not isinstance(conversations, list)
    ):
        raise Failure("malformed")
    return {
        "account": account,
        "id": iid,
        "build": build,
        "generation": generation,
        "observed_at": observed_at,
        "connected": connected,
        "logged_in": logged_in,
        "enabled": enabled,
        "grants": list(grants),
        "conversations": [_validate_conversation(room) for room in conversations],
    }


def _read_registry(directory, account):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open("instances.json", flags, dir_fd=directory)
    except OSError:
        raise Failure("unavailable") from None
    try:
        info = os.fstat(fd)
        if (
            info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or not stat.S_ISREG(info.st_mode)
            or (info.st_mode & 0o077) != 0
        ):
            raise Failure("permission")
        if info.st_size > MAX_REGISTRY:
            raise Failure("tooLarge")
        chunks = []
        total = 0
        while True:
            block = os.read(fd, 8192)
            if not block:
                break
            total += len(block)
            if total > MAX_REGISTRY:
                raise Failure("tooLarge")
            chunks.append(block)
    finally:
        os.close(fd)
    try:
        registry = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Failure("malformed") from None
    if not isinstance(registry, dict) or not _is_int(registry.get("version")):
        raise Failure("malformed")
    if registry["version"] != VERSION:
        raise Failure("unsupported")
    instances = registry.get("instances")
    if not isinstance(instances, list):
        raise Failure("malformed")
    if len(instances) > 32:
        raise Failure("tooLarge")
    parsed = [_validate_instance(item) for item in instances]
    return [item for item in parsed if item["account"] == account]


def _send(response):
    data = json.dumps(response, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_RESPONSE:
        raise Failure("tooLarge")
    payload = data + b"\n"
    view = memoryview(payload)
    written = 0
    while written < len(payload):
        written += os.write(1, view[written:])


def _serve(directory):
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode) or (info.st_mode & 0o077) != 0:
        raise Failure("permission")
    account = None
    frame = bytearray()
    while True:
        chunk = os.read(0, 4096)
        if not chunk:
            return
        for byte in chunk:
            if byte != 10:
                if len(frame) >= MAX_REQUEST:
                    raise Failure("tooLarge")
                frame.append(byte)
                continue
            raw_line = bytes(frame)
            frame.clear()
            try:
                request = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise Failure("malformed") from None
            if not isinstance(request, dict):
                raise Failure("malformed")
            req_id = request.get("id")
            op = request.get("op")
            if not isinstance(req_id, str) or len(req_id.encode("utf-8")) != 32 or not isinstance(op, str):
                raise Failure("malformed")
            reply = {"id": req_id, "boot": BOOT, "version": VERSION}
            try:
                if op == "hello":
                    key = request.get("account")
                    if (
                        account is not None
                        or not isinstance(key, str)
                        or len(key) != 64
                        or not all(c in "0123456789abcdef" for c in key)
                    ):
                        raise Failure("handshake")
                    versions = request.get("versions")
                    if not isinstance(versions, list) or not any(type(v) is int and v == VERSION for v in versions):
                        raise Failure("unsupported")
                    account = key
                    reply["platform"] = "macos"
                    reply["capabilities"] = ["discover", "events"]
                    reply["max_frame"] = MAX_RESPONSE
                elif op == "discover":
                    if account is None or request.get("boot") != BOOT:
                        raise Failure("handshake")
                    reply["instances"] = _read_registry(directory, account)
                else:
                    raise Failure("unsupported")
            except Failure as exc:
                reply["error"] = exc.code
            except Exception:
                reply["error"] = "malformed"
            _send(reply)


def main():
    args = sys.argv[1:]
    if args == ["--build-info"]:
        info = {"product": "wechat-companion", "version": PRODUCT_VERSION, "protocol": str(VERSION)}
        sys.stdout.write(json.dumps(info, separators=(",", ":")))
        sys.stdout.flush()
        sys.exit(0)
    if len(args) != 2 or args[0] != "--directory-fd":
        sys.stderr.write("Use chatvault-mcp companion status with an explicit profile.\n")
        sys.exit(64)
    try:
        directory = int(args[1])
    except ValueError:
        sys.stderr.write("Use chatvault-mcp companion status with an explicit profile.\n")
        sys.exit(64)
    if directory <= 2:
        sys.stderr.write("Use chatvault-mcp companion status with an explicit profile.\n")
        sys.exit(64)
    try:
        _serve(directory)
    except Exception:
        sys.exit(65)


if __name__ == "__main__":
    main()
'''


def _build_companion(root: Path, scratch: Path) -> None:
    subprocess.run(
        [
            "/usr/bin/swift",
            "build",
            "--disable-sandbox",
            "--package-path",
            str(root / "companion"),
            "--scratch-path",
            str(scratch),
        ],
        check=True,
        timeout=180,
        env={
            **os.environ,
            "SWIFT_MODULECACHE_PATH": str(scratch / "modules"),
            "CLANG_MODULE_CACHE_PATH": str(scratch / "clang"),
        },
    )


def _build_synthetic_posix_companion(scratch: Path) -> Path:
    """Create a pure-Python synthetic companion speaking the exact WeChatCompanion pipe protocol."""
    import json

    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(scratch, 0o700)
    script = scratch / "synthetic_companion.py"
    body = _SYNTHETIC_COMPANION_BODY.replace("__VERSION_JSON__", json.dumps(chatvault_mcp.__version__))
    script.write_text(body, encoding="utf-8")
    os.chmod(script, 0o700)
    wrapper = scratch / "wechat-companion"
    wrapper.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n",
        encoding="utf-8",
    )
    os.chmod(wrapper, 0o700)
    return wrapper.resolve(strict=True)


def posix_executable_path(path: Path) -> Path:
    """POSIX-equivalent owner/permission check mirroring client.executable_path for non-macOS POSIX tests."""
    try:
        if os.name != "posix":
            raise ConnectionProblem("unsupported_platform")
        source = path.expanduser()
        if not source.is_absolute() or source.is_symlink():
            raise ConnectionProblem("untrusted_executable")
        binary = source.resolve(strict=True)
        info = binary.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not os.access(binary, os.X_OK)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o6022
        ):
            raise ConnectionProblem("untrusted_executable")
        for parent in binary.parents:
            st = parent.stat()
            if st.st_uid not in (os.geteuid(), 0) or st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
                raise ConnectionProblem("untrusted_executable")
        return binary
    except (OSError, RuntimeError):
        raise ConnectionProblem("executable_unavailable") from None


def patch_posix_executable_path(monkeypatch: pytest.MonkeyPatch | None = None) -> None:
    """Allow in-process POSIX companion/desktop tests to validate executables on Linux."""
    targets = (
        "chatvault_mcp.companion.client",
        "chatvault_mcp.companion.cli",
        "chatvault_mcp.companion.window_status",
        "chatvault_mcp.desk.window",
        "chatvault_mcp.desk.api",
        "chatvault_mcp.maintenance.diagnostics",
    )
    for mod_name in targets:
        mod = __import__(mod_name, fromlist=["executable_path"])
        if monkeypatch is not None:
            monkeypatch.setattr(mod, "executable_path", posix_executable_path)
        else:
            mod.executable_path = posix_executable_path


@pytest.fixture(autouse=True)
def _enable_posix_companion_executable_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """On non-macOS POSIX hosts (Linux), allow in-process tests to run with the synthetic companion."""
    if os.name == "posix" and sys.platform != "darwin":
        patch_posix_executable_path(monkeypatch)


@pytest.fixture(scope="session")
def binary(tmp_path_factory):
    if os.name != "posix":
        pytest.skip("Companion pipe requires POSIX file descriptors and permissions")
    if sys.platform != "darwin":
        scratch = tmp_path_factory.mktemp("synthetic-companion")
        return _build_synthetic_posix_companion(scratch)
    root = Path(__file__).resolve().parents[2]
    if os.environ.get("PYTEST_XDIST_WORKER"):
        import fcntl

        shared_root = tmp_path_factory.getbasetemp().parent
        scratch = shared_root / "swift-companion"
        scratch.mkdir(mode=0o700, exist_ok=True)
        marker = scratch / ".built"
        with (shared_root / "swift-companion.lock").open("w") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            if not marker.exists():
                _build_companion(root, scratch)
                marker.write_text("ok", encoding="utf-8")
    else:
        scratch = tmp_path_factory.mktemp("swift")
        _build_companion(root, scratch)
    return (scratch / "debug/wechat-companion").resolve(strict=True)


@pytest.fixture()
def profile(tmp_path):
    if os.name != "posix":
        pytest.skip("Private connection profile requires POSIX file permissions")
    return initialize_demo(tmp_path / "alpha", "alpha")

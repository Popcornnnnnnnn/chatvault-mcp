# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from chatvault_mcp.companion.profile import initialize_demo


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


@pytest.fixture(scope="session")
def binary(tmp_path_factory):
    if sys.platform != "darwin":
        pytest.skip("Native Companion requires the macOS Swift toolchain")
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

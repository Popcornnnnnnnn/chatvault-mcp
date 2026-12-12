# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from wechat_mcp.companion.profile import initialize_demo


@pytest.fixture(scope="session")
def binary(tmp_path_factory):
    if sys.platform != "darwin":
        pytest.skip("Native Companion requires the macOS Swift toolchain")
    scratch = tmp_path_factory.mktemp("swift")
    root = Path(__file__).resolve().parents[2]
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
    return (scratch / "debug/wechat-companion").resolve(strict=True)


@pytest.fixture()
def profile(tmp_path):
    if os.name != "posix":
        pytest.skip("Private connection profile requires POSIX file permissions")
    return initialize_demo(tmp_path / "alpha", "alpha")

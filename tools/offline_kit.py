# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Build and test the current commit in disposable storage. No system install or deployment."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

from tools.kit_contents import (
    GATES,
    NATIVE,
    REPORT,
    ROOT_DIRS,
    ROOT_FILES,
    SCHEMA,
    STEM,
    InvalidBuild,
    artifacts,
    check,
    check_output,
    check_scope,
    digest,
    extract,
    inventory,
    verify_wheel,
    version_of,
)

ROOT = Path(__file__).resolve().parents[1]
GIT = ("/usr/bin/git", "-c", "core.fsmonitor=false")
SWIFT = "/usr/bin/swift"


def git(*args: str) -> bytes:
    return subprocess.check_output([*GIT, "-C", ROOT, *args], timeout=30)


def revision() -> str:
    check(git("rev-parse", "--show-toplevel").decode().strip() == str(ROOT), "Run from the project checkout")
    check(not git("status", "--porcelain", "--untracked-files=normal"), "A clean checkout is required")
    return git("rev-parse", "HEAD").decode().strip()


def checkout(work: Path, commit: str) -> tuple[Path, set[str]]:
    # Build from Git objects. A clean status alone says nothing about ignored files.
    tracked = {name for name in git("ls-tree", "-rz", "--name-only", commit).decode().split("\0") if name}
    members = {name for name in tracked if name in ROOT_FILES or name.startswith(ROOT_DIRS)}
    check(members >= ROOT_FILES, "Missing project inputs")
    outside = tracked - members - {
        "AGENTS.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        # Only the legacy project's metadata is a test input. Its module is a symlink.
        "legacy/popcornnn-wechat-mcp/README.md",
        "legacy/popcornnn-wechat-mcp/src/wechat_mcp.py",
    }
    check(all(name.startswith((".agents/", ".github/")) for name in outside), "Unclassified source files")
    data = work / "commit.tar"
    git("archive", "--format=tar", "-o", str(data), commit, "--", *sorted(members))
    source = work / "checkout"
    extract(data, source, members)
    return source, members


def environment(work: Path, uv: str) -> dict[str, str]:
    home = work / "home"
    tmp = work / "tmp"
    home.mkdir(mode=0o700)
    tmp.mkdir(mode=0o700)
    cache = subprocess.check_output([uv, "--offline", "cache", "dir"], cwd=ROOT, timeout=10, text=True).strip()
    return {
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "LANG": "en_US.UTF-8",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "CHATVAULT_MCP_NO_UPDATE_CHECK": "1",
        "WECHAT_MCP_NO_UPDATE_CHECK": "1",
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": cache,
        "UV_LINK_MODE": "copy",
        "UV_PROJECT_ENVIRONMENT": str(work / "venv"),
        "SWIFT_MODULECACHE_PATH": str(work / "swift-cache"),
        "CLANG_MODULE_CACHE_PATH": str(work / "clang-cache"),
    }


class MissingBuildParser(InvalidBuild):
    """The 3.10 cache may have the locked tomli wheel without a registry index."""


def run(label: str, command: list, root: Path, env: dict, timeout: int = 240) -> bytes:
    print(label, file=sys.stderr, flush=True)
    result = subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if (
        result.returncode
        and sys.version_info[:2] == (3, 10)
        and command[1:3] == ["--offline", "build"]
        and b"tomli" in result.stderr
        and b"network was disabled" in result.stderr
        and "--no-build-isolation" not in command
    ):
        raise MissingBuildParser("Offline Hatchling resolution needs tomli")
    # Only synthetic workspaces exist in this process. Keep raw diagnostics out of the kit.
    if result.returncode or re.search(rb"(?im)^(?:.*?: )?(?:warning|error|fatal):", result.stderr):
        print((result.stderr or result.stdout)[-2500:].decode(errors="replace"), file=sys.stderr)
        raise InvalidBuild(f"Failed check in {label}")
    return result.stdout


def verify_distributions(outputs: Path, unpacked: Path, source: Path, members: set[str], version: str) -> None:
    source_name, wheel_name, *_ = artifacts(version)
    names = {p.name for p in outputs.iterdir() if p.name != ".gitignore"}
    check(names == {source_name, wheel_name}, "Unexpected Python artifacts")
    extract(outputs / source_name, unpacked, members | {"PKG-INFO"}, prefix=f"{STEM}-{version}/", reference=source)
    verify_wheel(outputs / wheel_name, unpacked, members, version)


def package(work: Path, uv: str, env: dict, source: Path, members: set[str], version: str) -> Path:
    outputs = work / "kit"
    outputs.mkdir(mode=0o700)
    _, wheel_name, *_ = artifacts(version)
    run("Check the dependency lock", [uv, "--offline", "lock", "--check", "--python", sys.executable], source, env)
    bundle = [uv, "--offline", "build", "--out-dir", outputs, "--python"]
    try:
        run("Build the source package and wheel", [*bundle, sys.executable], source, env)
    except MissingBuildParser:
        # Restore the pinned parser in its own environment. No dev dependency
        # is visible to the wheel installation or any runtime probe.
        check(not any(p.name != ".gitignore" for p in outputs.iterdir()), "Partial backend build")
        backend = work / "backend"
        python = backend / "bin/python"
        private = {**env, "UV_PROJECT_ENVIRONMENT": str(backend)}
        run(
            "Load the locked Python 3.10 parser into a separate build environment",
            [uv, "--offline", "sync", "--frozen", "--no-install-project", "--extra", "dev", "--python", sys.executable],
            source,
            private,
        )
        run(
            "Prepare the local build backend",
            [uv, "--offline", "pip", "install", "--python", python, "hatchling"],
            source,
            private,
        )
        run("Check the build dependencies", [uv, "--offline", "pip", "check", "--python", python], source, private)
        run("Build with the isolated backend", [*bundle, python, "--no-build-isolation"], source, private)
    # uv may leave its output-directory .gitignore alongside the distributions.
    ignored = outputs / ".gitignore"
    if ignored.exists():
        check(ignored.read_text().strip() == "*", "Unexpected build metadata")
        ignored.unlink()
    unpacked = work / "sdist"
    verify_distributions(outputs, unpacked, source, members, version)
    python = work / "venv/bin/python"
    run(
        "Create a temporary environment from the packaged lock",
        [uv, "--offline", "sync", "--frozen", "--no-dev", "--no-install-project", "--python", sys.executable],
        unpacked,
        env,
    )
    run(
        "Load only the checked wheel",
        [uv, "--offline", "pip", "install", "--no-deps", "--python", python, outputs / wheel_name],
        unpacked,
        env,
    )
    run("Verify the wheel dependency set", [uv, "--offline", "pip", "check", "--python", python], unpacked, env)
    return unpacked


def native(work: Path, source: Path, env: dict, isolated: bool) -> str:
    tools = run("Identify Swift", [SWIFT, "--version"], source, env).decode()
    compiler = re.search(r"Swift version ([0-9.]+)", tools)
    check(compiler is not None, "Missing Swift version")
    for component, name in zip(("companion", "desktop"), NATIVE, strict=True):
        package = source / component
        check(
            b".package(" not in (package / "Package.swift").read_bytes(), "Only dependency-free Swift packages qualify"
        )
        scratch = work / component
        command = [
            SWIFT,
            "test" if component == "desktop" else "build",
            "-c",
            "release",
            "--disable-automatic-resolution",
            "--package-path",
            package,
            "--scratch-path",
            scratch,
            "-Xswiftc",
            "-warnings-as-errors",
        ]
        if isolated:
            command.extend(["--disable-sandbox", "-Xswiftc", "-Xfrontend", "-Xswiftc", "-disable-sandbox"])
        result = run(f"Compile and check {name}", command, source, env)
        if component == "desktop":
            check(re.search(rb"Executed [1-9][0-9]* tests?, with 0 failures", result), "No desktop test evidence")
        target = work / "kit" / name
        shutil.copyfile(scratch / "release" / name, target)
        target.chmod(0o700)
    return compiler.group(1)


def store(folder: Path, output: Path, report: dict) -> str:
    check_scope(report)
    raw = (json.dumps(report, sort_keys=True, indent=2) + "\n").encode()
    sha = digest(raw)
    # Claim the directory once. Never merge with, overwrite or recursively remove
    # an owner directory. Write the completion record last.
    output.mkdir(mode=0o700)
    fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in (*artifacts(report["version"]), REPORT):
            payload = raw if name == REPORT else (folder / name).read_bytes()
            if name != REPORT:
                check(digest(payload) == report["files"][name]["sha256"], "Artifact changed before copying")
            file = os.open(
                name,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o700 if name in NATIVE else 0o600,
                dir_fd=fd,
            )
            with os.fdopen(file, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        check(os.path.samestat(os.fstat(fd), output.lstat()), "Output directory changed")
    finally:
        os.close(fd)
    check_output(output, sha)
    return sha


def build(output: Path | None, isolated: bool = False) -> dict:
    check(sys.platform == "darwin", "A local macOS build host is required")
    uv = shutil.which("uv")
    check(uv is not None, "Install uv separately and prefill the offline cache")
    commit = revision()
    if output is not None:
        check(not os.path.lexists(output) and output.parent.is_dir(), "Choose a new directory under an existing parent")
        output = output.parent.resolve(strict=True) / output.name
        check(
            not output.is_relative_to(ROOT) or output.is_relative_to(ROOT / "dist"),
            "Keep kit output outside the source tree or under dist/",
        )
    with tempfile.TemporaryDirectory(prefix="chatvault-kit-") as temp:
        work = Path(temp).resolve()
        source, members = checkout(work, commit)
        version = version_of(source)
        env = environment(work, uv)
        unpacked = package(work, uv, env, source, members, version)
        swift = native(work, unpacked, env, isolated)
        kit = work / "kit"
        files = inventory(kit, version)
        result = run(
            "Exercise the wheel with two synthetic registrations and the packaged native programs",
            [
                work / "venv/bin/python",
                "-W",
                "error",
                "-m",
                "tools.kit_runtime",
                kit / NATIVE[0],
                kit / NATIVE[1],
                version,
            ],
            unpacked,
            env,
            timeout=360,
        )
        checks = json.loads(result)
        check(files == inventory(kit, version) and revision() == commit, "Build inputs changed during verification")
        report = {
            "schema": SCHEMA,
            "state": "offline_passed",
            "commit": commit,
            "version": version,
            "distribution": "local_development_kit",
            "configuration": "release",
            "swift": swift,
            "files": files,
            "client_build": None,
            "external_dispatch": False,
            "gates": GATES,
            "checks": checks,
        }
        sha = store(kit, output or work / "verified", report)
        return {"state": report["state"], "commit": commit, "sha256": sha, "saved": output is not None, "gates": GATES}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="operation")
    create = commands.add_parser("build", help="Check an isolated kit. By default discard all products.")
    create.add_argument("--output", type=Path, help="Keep a new private local development kit.")
    create.add_argument(
        "--already-isolated",
        action="store_true",
        help="Use only in an existing outer macOS sandbox that prevents nested Swift sandboxing.",
    )
    dist = commands.add_parser("check-dist", help="Compare a built sdist and wheel with the current Git commit.")
    dist.add_argument("folder", type=Path)
    verify = commands.add_parser("check", help="Read back files against an independently retained report digest.")
    verify.add_argument("folder", type=Path)
    verify.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        if args.operation == "build":
            result = build(args.output, args.already_isolated)
        elif args.operation == "check-dist":
            with tempfile.TemporaryDirectory() as temp:
                work = Path(temp)
                commit = git("rev-parse", "HEAD").decode().strip()
                source, members = checkout(work, commit)
                verify_distributions(args.folder, work / "sdist", source, members, version_of(source))
                result = {"state": "distributions_checked", "commit": commit}
        else:
            report = check_output(args.folder, args.sha256)
            result = {"state": "integrity_checked", "commit": report["commit"], "gates": report["gates"]}
    except InvalidBuild as exc:
        parser.exit(1, f"{exc}\n")
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        tarfile.TarError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, f"Offline check failed ({type(exc).__name__})\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

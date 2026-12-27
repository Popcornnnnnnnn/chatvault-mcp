# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Security and transport tests for hardened legacy SSE (:8301) and single-account Streamable HTTP (/mcp)."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.demo import create_demo_workspace
from chatvault_mcp.mcp.http import (
    LocalHTTP,
    LocalSSE,
    ensure_http_token_file,
    http_app,
    read_token,
    sse_app,
)
from chatvault_mcp.private_files import private_output


def _isolated_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TMPDIR": str(home),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "CHATVAULT_MCP_NO_UPDATE_CHECK": "1",
        "CHATVAULT_MCP_AUTO_SYNC": "0",
        "NO_PROXY": "*",
    }
    if extra:
        env.update(extra)
    return env


_PORT_LOCK = threading.Lock()
_PORT_CURSOR = 0


def _free_port() -> int:
    global _PORT_CURSOR
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    worker_index = int(worker[2:]) if worker.startswith("gw") and worker[2:].isdigit() else 0
    # Stay below the kernel's ephemeral range so concurrent bind(0) servers in
    # other xdist workers cannot steal the port between selection and bind.
    base = 20000 + (worker_index % 64) * 100
    with _PORT_LOCK:
        for _ in range(100):
            port = base + _PORT_CURSOR
            _PORT_CURSOR = (_PORT_CURSOR + 1) % 100
            with socket.socket() as listener:
                try:
                    listener.bind(("127.0.0.1", port))
                except OSError:
                    continue
                return port
    raise RuntimeError("No free test port available")


@contextmanager
def _running_cli(
    tmp_path: Path,
    cli_args: list[str],
    *,
    port: int,
    extra_env: dict[str, str] | None = None,
):
    log = tmp_path / f"cli-{port}.log"
    with log.open("wb") as output:
        proc = subprocess.Popen(
            [sys.executable, "-m", "chatvault_mcp.cli", *cli_args],
            env=_isolated_env(tmp_path, extra_env),
            cwd=tmp_path,
            stdout=output,
            stderr=output,
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                if proc.poll() is not None:
                    pytest.fail(f"CLI exited early ({proc.returncode}): {log.read_text(errors='replace')}")
                if time.monotonic() >= deadline:
                    pytest.fail(f"CLI did not listen on 127.0.0.1:{port}: {log.read_text(errors='replace')}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.05)
            yield f"http://127.0.0.1:{port}", log
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
                    pytest.fail("CLI fixture did not shut down cleanly")
    diagnostics = log.read_text(errors="replace")
    assert "Traceback" not in diagnostics
    assert "session_id=" not in diagnostics


def _make_single_account_config(tmp_path: Path) -> tuple[Path, Path]:
    """Create a synthetic single-account config.json backed by a demo decrypted snapshot."""
    ws = create_demo_workspace(tmp_path / "synthetic-account")
    runtime_dir = tmp_path / "single-runtime"
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "wxid": "wxid_test_single",
                "db_dir": str(ws.decrypted_dir),
                "decrypted_dir": str(ws.decrypted_dir),
                "keys_file": str(tmp_path / "keys.json"),
                "runtime_dir": str(runtime_dir),
            }
        ),
        encoding="utf-8",
    )
    return cfg_file, runtime_dir


def test_sse_app_fails_closed_without_token_or_with_conflicting_flags(tmp_path: Path) -> None:
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("fixture")
    token_file = ensure_http_token_file(tmp_path / "runtime" / "mcp-http-token")

    with pytest.raises(ConnectionProblem, match="http_token_required"):
        sse_app(server, "127.0.0.1", 8301)

    with pytest.raises(ConnectionProblem, match="conflicting_auth_options"):
        sse_app(server, "127.0.0.1", 8301, token_file, insecure_no_auth=True)

    with pytest.raises(ConnectionProblem, match="loopback_address_required"):
        sse_app(server, "0.0.0.0", 8301, token_file)

    with pytest.raises(ConnectionProblem, match="loopback_address_required"):
        sse_app(server, "0.0.0.0", 8301, insecure_no_auth=True)


def test_ensure_http_token_file_creates_0600_and_never_overwrites_unsafe_file(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file mode test")

    token_path = tmp_path / "runtime" / "mcp-http-token"
    created = ensure_http_token_file(token_path)
    assert created == token_path
    assert token_path.stat().st_mode & 0o777 == 0o600
    first_value = token_path.read_text(encoding="utf-8").strip()
    assert len(first_value) >= 32
    assert ensure_http_token_file(token_path) == token_path
    assert token_path.read_text(encoding="utf-8").strip() == first_value

    # Weak permissions must be rejected without mutating the file
    token_path.chmod(0o644)
    with pytest.raises(ConnectionProblem, match="private_file_required"):
        ensure_http_token_file(token_path)
    assert token_path.stat().st_mode & 0o077 != 0

    # Invalid token contents must be rejected without overwriting
    bad_file = tmp_path / "runtime" / "bad-token"
    with private_output(bad_file, "w") as f:
        f.write("short\n")
    with pytest.raises(ConnectionProblem, match="invalid_http_token"):
        ensure_http_token_file(bad_file)
    assert bad_file.read_text(encoding="utf-8") == "short\n"


@pytest.mark.asyncio
async def test_legacy_sse_enforces_host_origin_routes_and_bearer_auth(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX process fixture")

    cfg_file, runtime_dir = _make_single_account_config(tmp_path)
    port = _free_port()
    with _running_cli(
        tmp_path,
        ["mcp", "--config", str(cfg_file), "--transport", "sse", "--host", "127.0.0.1", "--port", str(port)],
        port=port,
    ) as (base_url, log):
        token_file = runtime_dir / "mcp-http-token"
        assert token_file.is_file()
        assert token_file.stat().st_mode & 0o777 == 0o600
        token = token_file.read_text(encoding="utf-8").strip()
        auth = {"Authorization": f"Bearer {token}"}
        fake_sid = "0123456789abcdef0123456789abcdef"

        async with httpx.AsyncClient(trust_env=False, timeout=8.0) as client:
            # Missing / wrong / duplicate Bearer token -> 401 with WWW-Authenticate: Bearer
            for method, path in (("GET", "/sse"), ("POST", f"/messages/?session_id={fake_sid}")):
                unauth = await client.request(method, base_url + path)
                assert unauth.status_code == 401
                assert unauth.headers.get("www-authenticate") == "Bearer"
                assert unauth.headers.get("cache-control") == "no-store"

                wrong = await client.request(
                    method,
                    base_url + path,
                    headers={"Authorization": "Bearer " + "x" * 43},
                )
                assert wrong.status_code == 401

                duplicate = await client.request(
                    method,
                    base_url + path,
                    headers=[("Authorization", auth["Authorization"]), ("Authorization", auth["Authorization"])],
                )
                assert duplicate.status_code == 401

            # Bad Host header (DNS rebinding) -> 421 on both /sse and /messages/
            for method, path in (("GET", "/sse"), ("POST", f"/messages/?session_id={fake_sid}")):
                bad_host = await client.request(
                    method,
                    base_url + path,
                    headers={**auth, "Host": "attacker.example"},
                )
                assert bad_host.status_code == 421

            # Cross-origin / untrusted Origin -> 403 on both /sse and /messages/
            for method, path in (("GET", "/sse"), ("POST", f"/messages/?session_id={fake_sid}")):
                for bad_origin in ("null", "https://attacker.example", base_url + ".attacker"):
                    res = await client.request(
                        method,
                        base_url + path,
                        headers={**auth, "Origin": bad_origin},
                    )
                    assert res.status_code == 403

            # Disallowed routes and unexpected query params -> 404
            for method, path in (
                ("GET", "/"),
                ("POST", "/mcp"),
                ("GET", "/sse?extra=1"),
                ("POST", "/messages/?foo=bar"),
                ("POST", f"/messages/?session_id={fake_sid}&extra=1"),
            ):
                res = await client.request(method, base_url + path, headers=auth)
                assert res.status_code == 404

            # Valid auth + matching Origin + /messages/?session_id=<unknown> passes security layer -> 404 unknown session
            unknown_session = await client.post(
                f"{base_url}/messages/?session_id={fake_sid}",
                headers={**auth, "Origin": base_url, "Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            assert unknown_session.status_code == 404

        # Full MCP handshake and tool call over authenticated SSE (/sse + /messages/?session_id=...)
        async with sse_client(base_url + "/sse", headers={**auth, "Origin": base_url}) as streams:
            async with ClientSession(*streams) as sdk:
                await sdk.initialize()
                tools = await sdk.list_tools()
                assert len(tools.tools) == 50
                res = await sdk.call_tool("wechat_core_health", {})
                assert not res.isError
                payload = json.loads(res.content[0].text)
                assert payload["status"] in ("ok", "degraded", "ready") or "schema" in payload

        # Token rotation terminates open SSE stream and invalidates old token
        async with httpx.AsyncClient(trust_env=False, timeout=8.0) as client:
            async with client.stream("GET", base_url + "/sse", headers=auth) as stream:
                assert stream.status_code == 200
                new_token = secrets.token_urlsafe(32)
                with private_output(token_file, "w", replace=True) as f:
                    f.write(new_token + "\n")
                chunk = await asyncio.wait_for(stream.aread(), timeout=5.0)
                assert isinstance(chunk, bytes)
            assert (await client.get(base_url + "/sse", headers=auth)).status_code == 401

    log_text = log.read_text(errors="replace")
    assert "deprecated" in log_text.lower()
    assert "streamable-http" in log_text
    assert token not in log_text


@pytest.mark.asyncio
async def test_legacy_sse_insecure_no_auth_warns_and_keeps_host_origin_checks(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX process fixture")

    cfg_file, runtime_dir = _make_single_account_config(tmp_path)
    port = _free_port()
    with _running_cli(
        tmp_path,
        [
            "mcp",
            "--config",
            str(cfg_file),
            "--transport",
            "sse",
            "--insecure-no-auth",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        port=port,
    ) as (base_url, log):
        assert not (runtime_dir / "mcp-http-token").exists()

        async with httpx.AsyncClient(trust_env=False, timeout=8.0) as client:
            # DNS-rebinding Host/Origin protections remain enforced even with --insecure-no-auth
            assert (await client.get(base_url + "/sse", headers={"Host": "rebind.example"})).status_code == 421
            assert (await client.get(base_url + "/sse", headers={"Origin": "https://evil.example"})).status_code == 403
            assert (
                await client.post(
                    base_url + "/messages/?session_id=0123456789abcdef0123456789abcdef",
                    headers={"Host": "rebind.example"},
                )
            ).status_code == 421
            assert (
                await client.post(
                    base_url + "/messages/?session_id=0123456789abcdef0123456789abcdef",
                    headers={"Origin": "null"},
                )
            ).status_code == 403
            assert (await client.get(base_url + "/mcp")).status_code == 404

        # Unauthenticated SSE client succeeds
        async with sse_client(base_url + "/sse") as streams, ClientSession(*streams) as sdk:
            await sdk.initialize()
            assert len((await sdk.list_tools()).tools) == 50
            res = await sdk.call_tool("wechat_core_health", {})
            assert not res.isError

    log_text = log.read_text(errors="replace")
    assert "SECURITY WARNING" in log_text
    assert "--insecure-no-auth" in log_text
    assert "deprecated" in log_text.lower()


@pytest.mark.asyncio
async def test_single_account_streamable_http_end_to_end_and_security(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX process fixture")

    cfg_file, runtime_dir = _make_single_account_config(tmp_path)
    port = _free_port()
    with _running_cli(
        tmp_path,
        [
            "mcp",
            "--config",
            str(cfg_file),
            "--transport",
            "streamable-http",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        port=port,
    ) as (base_url, log):
        token_file = runtime_dir / "mcp-http-token"
        assert token_file.is_file()
        assert token_file.stat().st_mode & 0o777 == 0o600
        token = token_file.read_text(encoding="utf-8").strip()
        auth = {"Authorization": f"Bearer {token}"}
        mcp_url = base_url + "/mcp"

        async with httpx.AsyncClient(trust_env=False, timeout=8.0) as client:
            # Auth, Host, Origin, and strict /mcp path checks
            assert (await client.post(mcp_url)).status_code == 401
            assert (await client.post(mcp_url, headers={"Authorization": "Bearer " + "z" * 43})).status_code == 401
            assert (await client.post(mcp_url, headers={**auth, "Host": "evil.example"})).status_code == 421
            assert (await client.post(mcp_url, headers={**auth, "Origin": "https://evil.example"})).status_code == 403
            assert (await client.post(mcp_url + "?session_id=123", headers=auth)).status_code == 404
            assert (await client.get(base_url + "/sse", headers=auth)).status_code == 404
            assert (await client.post(base_url + "/messages/", headers=auth)).status_code == 404

        # Full single-account initialize + list_tools + tool call over /mcp
        async with httpx.AsyncClient(headers={**auth, "Origin": base_url}, trust_env=False, timeout=15.0) as client:
            async with streamable_http_client(mcp_url, http_client=client) as (read, write, get_sid):
                async with ClientSession(read, write) as sdk:
                    await sdk.initialize()
                    assert get_sid()
                    tools = await sdk.list_tools()
                    assert len(tools.tools) == 50
                    res = await sdk.call_tool("wechat_core_stats", {})
                    assert not res.isError
                    stats = json.loads(res.content[0].text)
                    assert stats["chats"] > 0

    log_text = log.read_text(errors="replace")
    assert token not in log_text


def test_http_token_file_env_var_precedence_and_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file mode test")

    legacy_tok = ensure_http_token_file(tmp_path / "legacy-token")
    new_tok = ensure_http_token_file(tmp_path / "chatvault-token")
    explicit_tok = ensure_http_token_file(tmp_path / "explicit-token")

    runner = CliRunner()

    # Legacy WECHAT_MCP_HTTP_TOKEN_FILE fallback
    monkeypatch.delenv("CHATVAULT_MCP_HTTP_TOKEN_FILE", raising=False)
    monkeypatch.setenv("WECHAT_MCP_HTTP_TOKEN_FILE", str(legacy_tok))
    with (
        patch("chatvault_mcp.cli._load_cli_config_strict", return_value=(None, None)),
        patch("chatvault_mcp.mcp.create_mcp_server", return_value=MagicMock()),
        patch("uvicorn.run") as run,
    ):
        res = runner.invoke(main, ["mcp", "--transport", "streamable-http", "--port", "8361"])
        assert res.exit_code == 0, res.output
        assert isinstance(run.call_args.args[0], LocalHTTP)
        assert run.call_args.args[0].token_file == legacy_tok

    # CHATVAULT_MCP_HTTP_TOKEN_FILE overrides WECHAT_MCP_HTTP_TOKEN_FILE
    monkeypatch.setenv("CHATVAULT_MCP_HTTP_TOKEN_FILE", str(new_tok))
    with (
        patch("chatvault_mcp.cli._load_cli_config_strict", return_value=(None, None)),
        patch("chatvault_mcp.mcp.create_mcp_server", return_value=MagicMock()),
        patch("uvicorn.run") as run,
    ):
        res = runner.invoke(main, ["mcp", "--transport", "sse", "--port", "8362"])
        assert res.exit_code == 0, res.output
        assert isinstance(run.call_args.args[0], LocalSSE)
        assert run.call_args.args[0].token_file == new_tok

    # Explicit CLI --http-token-file overrides env vars
    with (
        patch("chatvault_mcp.cli._load_cli_config_strict", return_value=(None, None)),
        patch("chatvault_mcp.mcp.create_mcp_server", return_value=MagicMock()),
        patch("uvicorn.run") as run,
    ):
        res = runner.invoke(
            main,
            ["mcp", "--transport", "streamable-http", "--http-token-file", str(explicit_tok), "--port", "8363"],
        )
        assert res.exit_code == 0, res.output
        assert run.call_args.args[0].token_file == explicit_tok


def test_serve_all_validates_flags_and_wires_secured_transports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file mode test")

    runner = CliRunner()
    runtime_dir = tmp_path / "runtime"
    monkeypatch.setenv("CHATVAULT_RUNTIME_DIR", str(runtime_dir))
    monkeypatch.delenv("CHATVAULT_MCP_HTTP_TOKEN_FILE", raising=False)
    monkeypatch.delenv("WECHAT_MCP_HTTP_TOKEN_FILE", raising=False)

    # Conflicting flags fail cleanly before starting REST thread
    with patch("threading.Thread") as thread_cls:
        r1 = runner.invoke(main, ["serve", "--mode", "all", "--mcp-transport", "streamable-http", "--insecure-no-auth"])
        assert r1.exit_code == 2
        r2 = runner.invoke(main, ["serve", "--mode", "api", "--insecure-no-auth"])
        assert r2.exit_code == 2
        r3 = runner.invoke(
            main,
            ["serve", "--mode", "all", "--insecure-no-auth", "--http-token-file", str(tmp_path / "tok")],
        )
        assert r3.exit_code == 2
        r4 = runner.invoke(main, ["serve", "--mode", "all", "--http-token-file", str(tmp_path / "missing-tok")])
        assert r4.exit_code == 1
        thread_cls.assert_not_called()

    # serve --mode all --insecure-no-auth wires LocalSSE with token_file=None and loud warning
    with (
        patch("chatvault_mcp.cli.load_config", side_effect=RuntimeError("no local account")),
        patch("chatvault_mcp.api.create_api_app", return_value=MagicMock()),
        patch("chatvault_mcp.mcp.create_mcp_server", return_value=MagicMock()),
        patch("threading.Thread"),
        patch("uvicorn.run") as run,
    ):
        res = runner.invoke(main, ["serve", "--mode", "all", "--insecure-no-auth", "--mcp-port", "8371"])
        assert res.exit_code == 0, res.output
        assert "SECURITY WARNING" in res.output
        assert "deprecated" in res.output.lower()
        app = run.call_args.args[0]
        assert isinstance(app, LocalSSE)
        assert app.token_file is None
        assert app.authority == "127.0.0.1:8371"


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
async def test_serve_all_live_wires_rest_and_secured_sse(tmp_path: Path, read_only: bool) -> None:
    if os.name != "posix":
        pytest.skip("POSIX process fixture")

    cfg_file, runtime_dir = _make_single_account_config(tmp_path)
    api_port = _free_port()
    mcp_port = _free_port()
    with _running_cli(
        tmp_path,
        [
            "serve",
            "--mode",
            "all",
            *(["--read-only"] if read_only else []),
            "--config",
            str(cfg_file),
            "--host",
            "127.0.0.1",
            "--port",
            str(api_port),
            "--mcp-port",
            str(mcp_port),
        ],
        port=mcp_port,
    ) as (sse_base, log):
        mcp_token = (runtime_dir / "mcp-http-token").read_text(encoding="utf-8").strip()
        async with httpx.AsyncClient(trust_env=False, timeout=8.0) as client:
            assert (await client.get(sse_base + "/sse")).status_code == 401
            assert (
                await client.get(
                    sse_base + "/sse",
                    headers={"Authorization": f"Bearer {mcp_token}", "Host": "evil.example"},
                )
            ).status_code == 421
            assert (
                await client.get(
                    sse_base + "/sse",
                    headers={"Authorization": f"Bearer {mcp_token}", "Origin": "https://evil.example"},
                )
            ).status_code == 403

        async with sse_client(
            sse_base + "/sse",
            headers={"Authorization": f"Bearer {mcp_token}"},
        ) as streams, ClientSession(*streams) as sdk:
            await sdk.initialize()
            tools = (await sdk.list_tools()).tools
            assert len(tools) == (34 if read_only else 50)
            if read_only:
                assert all(tool.annotations.readOnlyHint for tool in tools)
                assert not (await sdk.call_tool("wechat_core_sessions", {})).isError
                api_token = (runtime_dir / "api-token").read_text().strip()
                async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
                    stats = await client.get(
                        f"http://127.0.0.1:{api_port}/api/stats", headers={"Authorization": f"Bearer {api_token}"}
                    )
                    assert stats.status_code == 200 and stats.json()["chats"] > 0
                error = await sdk.call_tool("wechat_search", {"q": "test", "cursor": "bad"})
                assert error.isError and json.loads(error.content[0].text)["code"] == "invalid_cursor"

    log_text = log.read_text(errors="replace")
    assert "deprecated" in log_text.lower()
    assert mcp_token not in log_text


def test_http_app_rejects_non_loopback_host(tmp_path: Path) -> None:
    from mcp.server.fastmcp import FastMCP

    token_file = ensure_http_token_file(tmp_path / "runtime" / "mcp-http-token")
    with pytest.raises(ConnectionProblem, match="loopback_address_required"):
        http_app(FastMCP("fixture"), "0.0.0.0", 8302, token_file)


def test_token_file_works_on_simulated_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.server.fastmcp import FastMCP

    root = tmp_path.resolve()
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    monkeypatch.delattr(os, "O_NONBLOCK", raising=False)
    monkeypatch.delattr(os, "O_DIRECTORY", raising=False)
    monkeypatch.delattr(os, "geteuid", raising=False)
    monkeypatch.delattr(os, "fchmod", raising=False)
    monkeypatch.delattr(os, "fchown", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")

    token_path = root / "runtime" / "mcp-http-token"
    assert ensure_http_token_file(token_path) == token_path
    token = read_token(token_path)
    assert len(token) >= 32
    assert ensure_http_token_file(token_path) == token_path
    assert read_token(token_path) == token

    # Windows CRT stat synthesizes 0o666/0o644 modes and Windows editors may write CRLF.
    crlf_path = root / "runtime" / "crlf-token"
    crlf_token = secrets.token_urlsafe(32)
    crlf_path.write_bytes((crlf_token + "\r\n").encode("ascii"))
    crlf_path.chmod(0o644)
    assert read_token(crlf_path) == crlf_token.encode("ascii")

    # Both ASGI apps initialize cleanly with the token on Windows.
    assert isinstance(sse_app(FastMCP("sse-win"), "127.0.0.1", 8301, token_path), LocalSSE)
    assert isinstance(http_app(FastMCP("http-win"), "127.0.0.1", 8302, token_path), LocalHTTP)

    # Symlinks, invalid tokens, and oversized files remain rejected on Windows.
    link_path = root / "runtime" / "link-token"
    link_path.symlink_to(token_path)
    with pytest.raises(ConnectionProblem, match="input_unavailable"):
        read_token(link_path)

    bad_path = root / "runtime" / "bad-win-token"
    bad_path.write_bytes(b"short\r\n")
    with pytest.raises(ConnectionProblem, match="invalid_http_token"):
        read_token(bad_path)

    big_path = root / "runtime" / "big-win-token"
    big_path.write_bytes(b"a" * 513)
    with pytest.raises(ConnectionProblem, match="input_too_large"):
        read_token(big_path)


def test_ensure_http_token_file_retries_transient_race_after_file_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_path = tmp_path / "runtime" / "raced-token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    valid_token = secrets.token_urlsafe(32).encode("ascii")

    @contextmanager
    def racing_private_output(*_args, **_kwargs):
        raise FileExistsError(str(token_path))
        yield  # pragma: no cover

    monkeypatch.setattr("chatvault_mcp.mcp.http.private_output", racing_private_output)
    monkeypatch.setattr("chatvault_mcp.mcp.http.time.sleep", lambda _secs: None)

    outcomes: list[bytes | ConnectionProblem] = [
        ConnectionProblem("input_unavailable"),
        ConnectionProblem("private_file_required"),
        ConnectionProblem("private_file_required"),
        valid_token,
    ]
    calls = 0

    def flaky_read(_path: Path) -> bytes:
        nonlocal calls
        result = outcomes[calls]
        calls += 1
        if isinstance(result, ConnectionProblem):
            raise result
        return result

    monkeypatch.setattr("chatvault_mcp.mcp.http.read_token", flaky_read)
    assert ensure_http_token_file(token_path) == token_path
    assert calls == 4

    # Persistent private_file_required after FileExistsError still fails closed.
    persistent_outcomes: list[ConnectionProblem] = [
        ConnectionProblem("input_unavailable"),
        ConnectionProblem("private_file_required"),
        ConnectionProblem("private_file_required"),
        ConnectionProblem("private_file_required"),
    ]
    persistent_calls = 0

    def always_unprivate(_path: Path) -> bytes:
        nonlocal persistent_calls
        err = persistent_outcomes[persistent_calls]
        persistent_calls += 1
        raise err

    monkeypatch.setattr("chatvault_mcp.mcp.http.read_token", always_unprivate)
    with pytest.raises(ConnectionProblem, match="private_file_required"):
        ensure_http_token_file(token_path)
    assert persistent_calls == 4

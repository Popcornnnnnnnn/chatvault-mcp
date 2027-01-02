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

"""Exercise the HTTP conditional object transport against a loopback relay."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
from http.client import BadStatusLine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

from click.testing import CliRunner
import pytest

from chatvault_mcp.cli import main
from chatvault_mcp.sync_e2e import (
    HttpSnapshotTransport,
    SnapshotClient,
    SnapshotConflict,
    SyncError,
)

PASSPHRASE = "synthetic http snapshot phrase"
FILENAME = "private-http-export.bin"
PAYLOAD = b"synthetic-http-export\0\xff"


@contextmanager
def relay_server(
    *, token: str | None = None, failure_status: int | None = None, put_status: int | None = None,
    redirect_url: str | None = None,
):
    state = {
        "blob": None, "requests": [], "token": token, "failure_status": failure_status,
        "put_status": put_status, "redirect_url": redirect_url,
    }
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _authorized(self):
            expected = state["token"]
            return not expected or self.headers.get("Authorization") == f"Bearer {expected}"

        def do_GET(self):
            with lock:
                state["requests"].append(("GET", dict(self.headers)))
                if not self._authorized():
                    self.send_response(401)
                    self.end_headers()
                    return
                if state["failure_status"]:
                    self.send_response(state["failure_status"])
                    self.end_headers()
                    return
                if state["redirect_url"]:
                    self.send_response(302)
                    self.send_header("Location", state["redirect_url"])
                    self.end_headers()
                    return
                if state["blob"] is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = state["blob"]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            with lock:
                state["requests"].append(("PUT", dict(self.headers), body))
                if not self._authorized():
                    self.send_response(401)
                    self.end_headers()
                    return
                if state["failure_status"]:
                    self.send_response(state["failure_status"])
                    self.end_headers()
                    return
                if state["put_status"]:
                    self.send_response(state["put_status"])
                    self.end_headers()
                    return
                current = state["blob"]
                if_none = self.headers.get("If-None-Match")
                if_match = self.headers.get("If-Match")
                if if_none == "*":
                    if current is not None:
                        self.send_response(412)
                        self.end_headers()
                        return
                elif if_match:
                    expected = if_match.strip('"')
                    if current is None or sha256(current).hexdigest() != expected:
                        self.send_response(412)
                        self.end_headers()
                        return
                else:
                    self.send_response(400)
                    self.end_headers()
                    return
                state["blob"] = body
            self.send_response(204)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/vault/head.bin", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def make_source(root: Path) -> Path:
    source = root / "export"
    source.mkdir()
    (source / FILENAME).write_bytes(PAYLOAD)
    return source


def test_http_transport_converges_and_uses_conditional_etags(tmp_path):
    source = make_source(tmp_path)
    with relay_server(token="relay-secret") as (url, state):
        transport_a = HttpSnapshotTransport(url, token="relay-secret")
        transport_b = HttpSnapshotTransport(url, token="relay-secret")
        assert transport_a.local_root is None
        a = SnapshotClient(tmp_path / "a", transport_a)
        b = SnapshotClient(tmp_path / "b", transport_b)
        assert transport_a.read() is None
        init = a.init(PASSPHRASE)
        assert init.relay_version == 0
        assert transport_a.read() is not None
        b.init(PASSPHRASE)
        pushed = a.push(PASSPHRASE, source)
        restored = tmp_path / "restored"
        assert b.pull(PASSPHRASE, restored) == pushed
        assert (restored / FILENAME).read_bytes() == PAYLOAD
        (restored / FILENAME).write_bytes(PAYLOAD + b"-reply")
        b.push(PASSPHRASE, restored)
        final = a.pull(PASSPHRASE, tmp_path / "final")
        assert final.relay_version == 2
        assert (tmp_path / "final" / FILENAME).read_bytes() == PAYLOAD + b"-reply"
        puts = [(entry[1], entry[2]) for entry in state["requests"] if entry[0] == "PUT"]
        assert puts[0][0]["If-None-Match"] == "*"
        assert puts[-1][0]["If-Match"].startswith('"')
        for headers, body in puts:
            assert headers["Authorization"] == "Bearer relay-secret"
            for secret in (PASSPHRASE.encode(), FILENAME.encode(), PAYLOAD):
                assert secret not in body


def test_http_transport_conflicts_and_errors(tmp_path):
    source = make_source(tmp_path)
    with relay_server() as (url, state):
        transport = HttpSnapshotTransport(url)
        a = SnapshotClient(tmp_path / "a", transport)
        b = SnapshotClient(tmp_path / "b", HttpSnapshotTransport(url))
        a.init(PASSPHRASE)
        b.init(PASSPHRASE)
        a.push(PASSPHRASE, source)
        with pytest.raises(SnapshotConflict):
            b.push(PASSPHRASE, source)
        state["failure_status"] = 500
        with pytest.raises(SyncError):
            transport.read()
        state["failure_status"] = 401
        with pytest.raises(SyncError, match="authentication"):
            transport.read()
    with relay_server(token="required") as (url, state):
        wrong = HttpSnapshotTransport(url, token="wrong")
        with pytest.raises(SyncError, match="authentication"):
            wrong.read()
    with pytest.raises(ValueError):
        HttpSnapshotTransport("ftp://example.invalid/vault")


def test_cli_http_relay_url(tmp_path):
    source = make_source(tmp_path)
    with relay_server(token="cli-secret") as (url, state):
        runner = CliRunner()
        base = ["e2e-sync", "--state-dir", str(tmp_path / "a"), "--relay-url", url, "--passphrase-stdin"]

        def run(command, *paths, password=PASSPHRASE):
            result = runner.invoke(
                main, [*base, command, *map(str, paths)], input=password + "\n",
                env={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CHATVAULT_E2E_RELAY_TOKEN": "cli-secret"},
            )
            assert result.exit_code == 0, result.output
            for secret in (PASSPHRASE, FILENAME, url, "cli-secret"):
                assert secret not in result.output
            return json.loads(result.output)

        assert run("init")["relay_version"] == 0
        assert run("push", source)["relay_version"] == 1
        assert run("status")["local_version"] == 1
        output = tmp_path / "out"
        assert run("pull", output)["relay_version"] == 1
        assert (output / FILENAME).read_bytes() == PAYLOAD
        assert all(request[0] in ("GET", "PUT") for request in state["requests"])


def test_http_transport_does_not_follow_redirects_or_leak_token(tmp_path):
    with relay_server() as (target_url, target_state):
        with relay_server(redirect_url=target_url, token="redirect-secret") as (url, _state):
            transport = HttpSnapshotTransport(url, token="redirect-secret")
            with pytest.raises(SyncError):
                transport.read()
            assert target_state["requests"] == []


def test_http_transport_cas_status_mapping_and_checkpoint_unchanged(tmp_path):
    source = make_source(tmp_path)
    with relay_server() as (url, state):
        transport = HttpSnapshotTransport(url)
        a = SnapshotClient(tmp_path / "a", transport)
        a.init(PASSPHRASE)
        current = transport.read()
        checkpoint = a.state.read_bytes()
        with pytest.raises(SnapshotConflict):
            transport.compare_and_swap(b"\x00" * 32, b"replacement")
        assert transport.read() == current
        state["put_status"] = 409
        with pytest.raises(SnapshotConflict):
            a.push(PASSPHRASE, source)
        assert a.state.read_bytes() == checkpoint
        state["put_status"] = 202
        with pytest.raises(SyncError):
            a.push(PASSPHRASE, source)
        assert a.state.read_bytes() == checkpoint
        state["put_status"] = None
        assert a.push(PASSPHRASE, source).relay_version == 1


def test_http_transport_maps_bad_status_line_and_cli_rejects_empty_url(tmp_path, monkeypatch):
    transport = HttpSnapshotTransport("http://127.0.0.1:9/head")
    monkeypatch.setattr(transport._opener, "open", lambda *args, **kwargs: (_ for _ in ()).throw(BadStatusLine("bad")))
    with pytest.raises(SyncError):
        transport.read()

    runner = CliRunner()
    result = runner.invoke(
        main, ["e2e-sync", "--state-dir", str(tmp_path / "a"), "--relay-url", "", "status"],
        input=PASSPHRASE + "\n",
    )
    assert result.exit_code == 1
    assert "Invalid relay URL" in result.output and "Traceback" not in result.output


def test_cli_local_relay_init_errors_stay_bounded(tmp_path, monkeypatch):
    def broken(_path):
        raise OSError("synthetic local relay failure")

    monkeypatch.setattr("chatvault_mcp.sync_e2e.cli.DirectoryTransport", broken)
    result = CliRunner().invoke(
        main, ["e2e-sync", "--state-dir", str(tmp_path / "a"), "--relay", str(tmp_path / "relay"),
               "--passphrase-stdin", "status"],
        input=PASSPHRASE + "\n",
    )
    assert result.exit_code == 1
    assert "Snapshot I/O failed" in result.output and "Traceback" not in result.output

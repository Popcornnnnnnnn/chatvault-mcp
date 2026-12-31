# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Exercise the public stdio API across restarts with an isolated loopback fixture."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
import threading

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from tests.test_operation_receipts import ACTOR, PEER, history, profile


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["submitted", "unknown", "dropped", "staged", "conflict"])
async def test_restart_preserves_receipt_and_reconciliation_is_read_only(tmp_path, reply):
    cfg = profile(tmp_path)
    requests = []
    probes = []
    stage = reply == "staged"

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            probes.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"send_mode":"send","supports_stage":true}')

        def do_POST(self):
            requests.append(
                (self.path, self.headers.get("Idempotency-Key"), self.rfile.read(int(self.headers["Content-Length"])))
            )
            if reply == "dropped":
                # We consumed the complete request. Close without acknowledging any outcome.
                self.close_connection = True
                return
            body = {"status": "ok", "state": reply, "operation_id": "fixture-1"}
            if reply == "conflict":
                body.update(state="sent", body="synthetic", text="mismatch", server_id="701")
            if reply == "submitted":
                body["server_id"] = "701"
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    async def call(session, name, **params):
        result = await session.call_tool("wechat_core_" + name, {"idempotency_key": "fixture-op", **params})
        assert not result.isError
        return json.loads(result.content[0].text)

    async def run(params, restart):
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            sent = await call(session, "send_text", target=PEER, body="synthetic")
            expected = reply if reply in ("staged", "submitted") else "unknown"
            assert sent["status"] == expected
            assert sent["deduplicated"] is restart
            receipt = await call(session, "operation_get")
            assert receipt["status"] == expected
            assert receipt["operation_id"] == sent["operation_id"]
            if reply not in ("dropped", "conflict"):
                assert receipt["receipt"]["adapter_operation_id"] == "fixture-1"
            assert receipt["attempts"] == 1 and not receipt["state_confirmed_from_local_proof"]
            assert isinstance(receipt["dispatch_at"], (int, float))
            if restart and not stage:
                observed = await call(session, "reconcile", confirm=True)
                assert observed["delivery"] == "unknown"
                assert observed["state_confirmed_from_local_proof"] is (reply == "submitted")
                if reply != "submitted":
                    assert observed["reconciliation"]["observation"] == "candidate_only"
                final = await call(session, "operation_get")
                assert final["status"] == ("sent" if reply == "submitted" else "unknown")
                assert final["attempt_history"] == receipt["attempt_history"]
            return receipt["operation_id"], receipt["dispatch_at"]

    with HTTPServer(("127.0.0.1", 0), Fixture) as adapter:
        thread = threading.Thread(target=adapter.serve_forever, daemon=True)
        thread.start()
        try:
            config = tmp_path / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "wxid": ACTOR,
                        "db_dir": str(cfg.db_dir),
                        "decrypted_dir": str(cfg.db_dir),
                        "runtime_dir": str(cfg.runtime_dir),
                        "keys_file": str(cfg.keys_file),
                        "send_allowed_targets": [PEER],
                        "send_outbound_mode": "stage" if stage else "send",
                        "send_api_url": f"http://127.0.0.1:{adapter.server_port}/send",
                    }
                )
            )
            env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "LANG") if k in os.environ}
            env.update(
                {
                    "HOME": str(tmp_path),
                    "USERPROFILE": str(tmp_path),
                    "WECHAT_MCP_AUTO_SYNC": "0",
                    "WECHAT_MCP_NO_UPDATE_CHECK": "1",
                    "WECHAT_SEND_LEDGER": str(tmp_path / "q.sqlite"),
                    "NO_PROXY": "*",
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                }
            )
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "chatvault_mcp.cli", "mcp", "--config", str(config), "--core-only"],
                env=env,
            )
            first, dispatch_at = await asyncio.wait_for(run(params, False), timeout=30)
            # Populate local history after the first process dispatches and exits so slow
            # subprocess startup cannot place create_time outside [dispatch_at - 5, dispatch_at + 300].
            reader = history(cfg, [(701, 1, int(dispatch_at), "synthetic")])
            reader.shards.close()
            second, second_dispatch_at = await asyncio.wait_for(run(params, True), timeout=30)
            assert first == second and second_dispatch_at == dispatch_at and len(requests) == 1
            assert probes == ["/status"]
            path, operation, data = requests[0]
            assert (path, operation) == ("/send", first)
            assert json.loads(data) == {"target": PEER, "text": "synthetic", "draft_only": stage, "is_group": False}
        finally:
            adapter.shutdown()
            thread.join(timeout=5)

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

"""Positive controls for visible conversations under an unrelated contact exclusion."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from click.testing import CliRunner
import pytest

from chatvault_mcp.api.server import create_api_app
from chatvault_mcp.cli import main
from chatvault_mcp.config import load_config
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.demo import create_demo_workspace
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.privacy import PrivacyPolicy
from chatvault_mcp.privacy_scope import SessionMetaIndex, is_session_excluded
from tests.conftest import TEST_API_TOKEN, authenticated_api_client

# Both excerpts are incoming messages by the same demo contact, also in a mixed group.
DM = "我发你最新设计稿"
GROUP = "下周三前完成发布验收"


@pytest.fixture(
    params=[{}, {"excluded_contacts": ["wxid_bob"]}, {"excluded_tags": ["muted"]}],
    ids=["baseline", "other-member", "tag"],
)
def visible_config(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in tuple(os.environ):
        if key.startswith(("CHATVAULT_", "WECHAT_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHATVAULT_MCP_AUTO_SYNC", "0")
    demo = create_demo_workspace(tmp_path / "demo")
    with closing(sqlite3.connect(demo.decrypted_dir / "contact" / "contact.db")) as db:
        db.execute("ALTER TABLE contact ADD COLUMN tags TEXT DEFAULT ''")
        assert db.execute("UPDATE contact SET tags='muted' WHERE username='wxid_bob'").rowcount == 1
        db.commit()

    path = tmp_path / "config.json"
    path.write_text(json.dumps({**demo.config.to_dict(), **request.param}), encoding="utf-8")
    cfg = load_config(path)
    assert cfg.decrypted_dir == demo.decrypted_dir
    policy = PrivacyPolicy.from_env_and_config(cfg)
    with HistoryReader(cfg.decrypted_dir) as reader:
        meta = SessionMetaIndex.build(reader, policy=policy)
        assert is_session_excluded(policy, "wxid_bob", meta) == bool(request.param)
        assert not is_session_excluded(policy, "wxid_alice", meta)
    return path


def test_visible_messages_and_context(visible_config: Path):
    cfg = load_config(visible_config)
    with HistoryReader(cfg.decrypted_dir) as reader:
        server = create_mcp_server(config=cfg, reader=reader, demo_mode=True)
        app = create_api_app(config=cfg, reader=reader, api_token=TEST_API_TOKEN)
        with authenticated_api_client(app) as client:
            for session, excerpt in (("wxid_alice", DM), ("demo_team@chatroom", GROUP)):
                response = client.get(f"/api/chats/{session}/messages")
                assert response.status_code == 200
                results = {
                    "REST": response.json(),
                    "core": server.call_tool_sync("wechat_core_messages", {"session": session}),
                    "legacy": server.call_tool_sync("wechat_messages", {"username": session}),
                }
                for source, result in results.items():
                    assert any(excerpt in row["content"] for row in result["messages"]), source

        async def check_context():
            dossier = await server.read_resource("wechat-core://dossier/wxid_alice")
            profile = json.loads(dossier[0].content)
            assert profile["contact"]["username"] == "wxid_alice"
            assert any(DM in row["content"] for row in profile["direct_messages"])
            digest = await server.get_prompt("group_digest", {"group": "demo_team@chatroom"})
            assert GROUP in digest.messages[0].content.text

        asyncio.run(check_context())


def test_visible_timeline(visible_config: Path):
    runner = CliRunner()
    args = ["timeline", "--config", str(visible_config)]
    plain = runner.invoke(main, args)
    assert plain.exit_code == 0
    structured = runner.invoke(main, [*args, "--json"])
    assert structured.exit_code == 0
    messages = json.loads(structured.output)["messages"]
    for excerpt in (DM, GROUP):
        assert excerpt in plain.output
        assert any(excerpt in row["content"] for row in messages)


@pytest.mark.parametrize("fmt", ["html", "obsidian"])
def test_visible_export(visible_config: Path, tmp_path: Path, fmt: str):
    target = tmp_path / ("vault" if fmt == "obsidian" else "transcript.html")
    result = CliRunner().invoke(main, ["export", fmt, "--config", str(visible_config), "-o", str(target), "--json"])
    assert result.exit_code == 0
    files = target.rglob("*.md") if fmt == "obsidian" else [target]
    text = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert DM in text
    assert GROUP in text

# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3 or later.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Unit and wire-level ClientSession tests for MCP Elicitation and remaining progress tools."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from typing import Any
import zipfile

import anyio
from mcp import ClientSession
from mcp.server.elicitation import _validate_elicitation_schema
from mcp.shared.message import SessionMessage
import mcp.types as mcp_types
import pytest

from chatvault_mcp.config import Config
from chatvault_mcp.db.moments import MomentsReader
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
import chatvault_mcp.mcp.elicitation as elicitation_mod
from chatvault_mcp.mcp.elicitation import (
    MAX_ELICITATION_BODY_CHARS,
    SendConfirmationSchema,
    build_send_confirmation_message,
    client_supports_elicitation,
    elicit_send_confirmation,
)
from chatvault_mcp.mcp.server import create_mcp_server
from chatvault_mcp.reply.ledger import OutboundLedger


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, size=None) -> bytes:
        return self._raw


def _extract_tool_json(call_res: Any) -> dict[str, Any]:
    payload = call_res.structuredContent or json.loads(call_res.content[0].text)
    assert call_res.isError == (payload.get("schema") == "wechat.core.error.v1")
    return payload


def _build_fixture(
    tmp_path: Path,
    *,
    send_api_url: str | None = "http://127.0.0.1:19999/send",
    send_allowed_targets: list[str] | None = None,
    send_blocked_targets: list[str] | None = None,
    send_approval_mode: str = "off",
    send_allow_groups: bool = False,
    send_require_allowlist: bool = True,
    send_max_body_length: int = 500,
    wxid: str = "wxid_me",
) -> tuple[Config, HistoryReader, Path]:
    """Create a synthetic account DB with one attachable file, one Moments post, and a forward ZIP."""
    base_dir = tmp_path / "acct"
    db_dir = base_dir / "db_storage"
    msg_dir = db_dir / "message"
    contact_dir = db_dir / "contact"
    session_dir = db_dir / "session"
    hl_dir = db_dir / "hardlink"
    sns_dir = db_dir / "sns"
    for d in (msg_dir, contact_dir, session_dir, hl_dir, sns_dir):
        d.mkdir(parents=True, exist_ok=True)

    with contextlib.closing(sqlite3.connect(contact_dir / "contact.db")) as cdb, cdb:
        cdb.execute(
            "CREATE TABLE contact(id INT, username TEXT, alias TEXT, remark TEXT, nick_name TEXT);"
        )
        cdb.execute("INSERT INTO contact VALUES(1, 'wxid_alice', '', 'Alice', 'Alice');")
        cdb.execute("INSERT INTO contact VALUES(2, 'filehelper', '', 'File Transfer', 'File Transfer');")
        cdb.commit()

    with contextlib.closing(sqlite3.connect(session_dir / "session.db")) as sdb, sdb:
        sdb.execute(
            "CREATE TABLE SessionTable(username TEXT, type INT, unread_count INT, "
            "summary TEXT, last_timestamp INT, last_msg_sender TEXT);"
        )
        sdb.execute(
            "INSERT INTO SessionTable VALUES('wxid_alice', 1, 0, 'Report attached', 1700000300, 'wxid_alice');"
        )
        sdb.commit()

    # Synthetic text file attachment for wechat_core_media_export (server_id=601)
    chat_md5 = hashlib.md5(b"wxid_alice").hexdigest()
    file_dir = base_dir / "msg" / "file" / "2026-12"
    file_dir.mkdir(parents=True, exist_ok=True)
    doc_bytes = b"Quarterly checklist item 1\nQuarterly checklist item 2\n"
    doc_md5 = hashlib.md5(doc_bytes).hexdigest()
    (file_dir / "checklist.txt").write_bytes(doc_bytes)

    with contextlib.closing(sqlite3.connect(hl_dir / "hardlink.db")) as hdb, hdb:
        hdb.execute("CREATE TABLE dir2id(username TEXT PRIMARY KEY);")
        hdb.execute("INSERT INTO dir2id(rowid, username) VALUES (1, '2026-12');")
        hdb.execute(
            "CREATE TABLE file_hardlink_info_v4("
            "md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT);"
        )
        hdb.execute(
            "INSERT INTO file_hardlink_info_v4 VALUES (?, 'checklist.txt', ?, 1, 0, 1);",
            (doc_md5, len(doc_bytes)),
        )
        hdb.commit()

    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE TimeStamp(timestamp INT);")
        mdb.execute("INSERT INTO TimeStamp VALUES(1700000300);")
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, 'wxid_alice', 0);")
        tname = md5_table("wxid_alice")
        mdb.execute(
            f"""
            CREATE TABLE "{tname}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
            """
        )
        file_xml = (
            f"<msg><appmsg><title>checklist.txt</title><type>6</type>"
            f"<appattach><totallen>{len(doc_bytes)}</totallen><fileext>txt</fileext>"
            f"<md5>{doc_md5}</md5></appattach></appmsg></msg>"
        )
        mdb.execute(
            f'INSERT INTO "{tname}" VALUES(1, 601, 49, 10, 1, 1700000300, 2, "", ?, NULL, 0, 0);',
            (file_xml,),
        )
        mdb.commit()

    # Synthetic Moments DB (tid=42)
    sns_row = (
        "<SnsDataItem><TimelineObject>"
        "<id>42</id><username>wxid_alice</username><createTime>1700000000</createTime>"
        "<contentDesc>synthetic photo</contentDesc>"
        "<ContentObject><type>7</type><mediaList><media>"
        "<id>m1</id><type>2</type>"
        '<thumb type="1" token="TT">http://127.0.0.1/thumb</thumb>'
        '<url type="1" md5="84b3348d5b91c55145be1733fec7a00c" token="UT">http://127.0.0.1/full</url>'
        "</media></mediaList></ContentObject>"
        "</TimelineObject><LocalExtraInfo><tid>42</tid><nickname>Alice</nickname></LocalExtraInfo></SnsDataItem>"
    )
    with contextlib.closing(sqlite3.connect(sns_dir / "sns.db")) as sns_db, sns_db:
        sns_db.execute(
            "CREATE TABLE SnsTimeLine(tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT);"
        )
        sns_db.execute(
            "INSERT INTO SnsTimeLine VALUES(42, 'wxid_alice', ?, '');",
            (sns_row,),
        )
        sns_db.commit()

    # Synthetic merge-forward ZIP
    sample_zip = tmp_path / "forward_sample.zip"
    transcript = (
        "与 Alice 的聊天记录\n\n"
        "2026-12-01 10:00:00 Alice: Let's ship the release notes\n"
        "2026-12-01 10:01:00 Bob: Confirmed, ready to go!\n"
    ).encode("utf-8")
    with zipfile.ZipFile(sample_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("chat.txt", transcript)

    cfg = Config(
        db_dir=db_dir,
        wechat_base_dir=base_dir,
        keys_file=tmp_path / "keys.json",
        decrypted_dir=db_dir,
        decoded_image_dir=tmp_path / "decoded_images",
        runtime_dir=tmp_path / "runtime",
        wxid=wxid,
        media_export_dir=tmp_path / "media_export",
        audio_export_dir=tmp_path / "decoded_audio",
        send_api_url=send_api_url,
        send_allowed_targets=send_allowed_targets if send_allowed_targets is not None else ["filehelper", "wxid_alice"],
        send_blocked_targets=send_blocked_targets or [],
        send_approval_mode=send_approval_mode,
        send_allow_groups=send_allow_groups,
        send_require_allowlist=send_require_allowlist,
        send_max_body_length=send_max_body_length,
        send_min_target_interval_seconds=0.0,
        send_min_global_interval_seconds=0.0,
    )
    return cfg, HistoryReader(db_dir), sample_zip


@contextlib.asynccontextmanager
async def _open_client_session(server: Any, *, elicitation_callback: Any = None):
    """Spin up an in-memory JSON-RPC ClientSession connected to a FastMCP server."""
    c2s_send, c2s_recv = anyio.create_memory_object_stream[SessionMessage | Exception](32)
    s2c_send, s2c_recv = anyio.create_memory_object_stream[SessionMessage | Exception](32)
    init_opts = server._mcp_server.create_initialization_options()

    async def _run_server() -> None:
        await server._mcp_server.run(c2s_recv, s2c_send, init_opts)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_server)
        try:
            async with ClientSession(
                s2c_recv, c2s_send, elicitation_callback=elicitation_callback
            ) as client:
                await client.initialize()
                yield client
        finally:
            await c2s_send.aclose()
            await s2c_send.aclose()
            tg.cancel_scope.cancel()


async def test_only_top_level_error_envelope_changes_the_wire_flag(tmp_path: Path) -> None:
    from mcp.server.fastmcp import FastMCP

    from chatvault_mcp.mcp.errors import safe_error

    error = safe_error("Invalid cursor", error_type="ValueError", hint="Use next_cursor")
    fixtures = [error, {"status": "draft"}, {"status": "awaiting_approval"}, {"quoted": error}]

    def fixture(index: int) -> dict:
        return fixtures[index]

    baseline = FastMCP("baseline")
    baseline.add_tool(fixture)
    with contextlib.closing(HistoryReader(tmp_path)) as reader:
        server = create_mcp_server(reader=reader)
        server.add_tool(fixture)
        async with _open_client_session(server) as client:
            for i, expected in enumerate(fixtures):
                reply = await client.call_tool("fixture", {"index": i})
                original = await baseline.call_tool("fixture", {"index": i})
                assert reply.isError == (i == 0)
                assert reply.content[0].text == original[0].text
                assert json.loads(reply.content[0].text) == expected


def test_elicitation_schema_capability_and_prompt_helpers() -> None:
    """Validate flat primitive schema, fail-closed capability checks, and exact unredacted prompt."""
    _validate_elicitation_schema(SendConfirmationSchema)
    schema = SendConfirmationSchema.model_json_schema()
    assert schema["properties"]["confirm"]["type"] == "boolean"
    assert schema["properties"]["edited_body"]["type"] == "string"
    assert "anyOf" not in json.dumps(schema)

    assert client_supports_elicitation(None) is False
    assert client_supports_elicitation(SimpleNamespace()) is False

    # Mock ctx without request_context.session MUST fail closed unless supports_elicitation=True
    assert client_supports_elicitation(SimpleNamespace(elicit=lambda *a, **k: None)) is False
    assert (
        client_supports_elicitation(
            SimpleNamespace(
                request_context=SimpleNamespace(session=None),
                elicit=lambda *a, **k: None,
            )
        )
        is False
    )

    class _FakeCtx:
        def __init__(self, supports: bool = True) -> None:
            self.supports_elicitation = supports

        async def elicit(self, message: str, schema: Any) -> Any:
            raise NotImplementedError

    assert client_supports_elicitation(_FakeCtx(True)) is True
    assert client_supports_elicitation(_FakeCtx(False)) is False

    # Session with URL-only elicitation must NOT be treated as form-capable
    url_only_session = SimpleNamespace(
        check_client_capability=lambda cap: cap.elicitation is not None,
        _client_params=SimpleNamespace(
            capabilities=mcp_types.ClientCapabilities(
                elicitation=mcp_types.ElicitationCapability(
                    url=mcp_types.UrlElicitationCapability()
                )
            )
        ),
    )
    url_only_ctx = SimpleNamespace(
        _request_context=SimpleNamespace(session=url_only_session),
        request_context=SimpleNamespace(session=url_only_session),
        elicit=lambda *a, **k: None,
    )
    assert client_supports_elicitation(url_only_ctx) is False

    # Legacy 2025-06-18 empty elicitation: {} implies form mode
    legacy_form_session = SimpleNamespace(
        check_client_capability=lambda cap: cap.elicitation is not None,
        _client_params=SimpleNamespace(
            capabilities=mcp_types.ClientCapabilities(
                elicitation=mcp_types.ElicitationCapability()
            )
        ),
    )
    legacy_ctx = SimpleNamespace(
        _request_context=SimpleNamespace(session=legacy_form_session),
        request_context=SimpleNamespace(session=legacy_form_session),
        elicit=lambda *a, **k: None,
    )
    assert client_supports_elicitation(legacy_ctx) is True

    # Exact, complete, unredacted body + sending account in confirmation prompt
    raw_body = "See /Users/test_user/secret.txt with Bearer secret-token-value"
    msg = build_send_confirmation_message(
        target="wxid_test_1234567890",
        body=raw_body,
        idempotency_key="key-1",
        account="wxid_me",
        display_name="Alice",
        approval_required=True,
    )
    assert "- Account: wxid_me" in msg
    assert "wxid_test_1234567890" in msg
    assert raw_body in msg
    assert "Alice" in msg
    assert "approval required" in msg

    default_acct_msg = build_send_confirmation_message(
        target="12345@chatroom",
        body="hello team",
        idempotency_key="key-grp",
    )
    assert "- Account: default" in default_acct_msg
    assert "[group]" in default_acct_msg

    with pytest.raises(ValueError, match="MAX_ELICITATION_BODY_CHARS"):
        build_send_confirmation_message(
            target="filehelper",
            body="x" * (MAX_ELICITATION_BODY_CHARS + 1),
            idempotency_key="key-too-long",
        )


@pytest.mark.asyncio
async def test_remaining_three_tools_emit_wire_progress_and_keep_sync_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wechat_core_import_zip, wechat_core_media_export, and wechat_core_moments_image_export emit wire progress."""
    monkeypatch.setenv("CHATVAULT_IMPORTED_ARCHIVE", str(tmp_path / "imported" / "archive.sqlite"))
    monkeypatch.setattr(
        MomentsReader,
        "_fetch",
        staticmethod(lambda url, token=None, timeout=30: b"\xff\xd8\xff\xe0" + b"0" * 64),
    )

    cfg, reader, sample_zip = _build_fixture(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader)

        # Verify call_tool_sync still works synchronously inside an active event loop
        sync_zip = server.call_tool_sync("wechat_core_import_zip", {"zip_path": str(sample_zip)})
        assert not inspect.iscoroutine(sync_zip)
        assert sync_zip["status"] == "ok" and sync_zip["imported"] == 2

        sync_media = server.call_tool_sync(
            "wechat_core_media_export",
            {"resource_id": "default", "session": "wxid_alice", "source_server_id": "601"},
        )
        assert not inspect.iscoroutine(sync_media)
        assert sync_media["media_type"] == "file"

        sync_moment = server.call_tool_sync("wechat_core_moments_image_export", {"tid": 42})
        assert not inspect.iscoroutine(sync_moment)
        assert sync_moment["status"] == "exported"

        sync_legacy_moment = server.call_tool_sync("wechat_moments_image_export", {"tid": 42})
        assert not inspect.iscoroutine(sync_legacy_moment)
        assert sync_legacy_moment["status"] == "exported"

        # Wire-level ClientSession progress verification for all 3 tools
        async with _open_client_session(server) as client:
            # 1. wechat_core_import_zip
            zip_progress: list[tuple[float, float | None, str | None]] = []

            async def on_zip_progress(p: float, total: float | None, message: str | None) -> None:
                zip_progress.append((p, total, message))

            zip_res = await client.call_tool(
                "wechat_core_import_zip",
                {"zip_path": str(sample_zip)},
                progress_callback=on_zip_progress,
            )
            zip_data = _extract_tool_json(zip_res)
            assert zip_data["status"] == "ok"
            assert len(zip_progress) >= 2
            assert zip_progress[0][2] == "Importing merge-forward ZIP archive..."
            assert zip_progress[-1][2] == "ZIP import complete."
            zip_vals = [p for p, _, _ in zip_progress]
            assert all(a < b for a, b in zip(zip_vals, zip_vals[1:])), zip_progress

            # 2. wechat_core_media_export (with extract_text=True)
            media_progress: list[tuple[float, float | None, str | None]] = []

            async def on_media_progress(p: float, total: float | None, message: str | None) -> None:
                media_progress.append((p, total, message))

            media_res = await client.call_tool(
                "wechat_core_media_export",
                {
                    "resource_id": "default",
                    "session": "wxid_alice",
                    "source_server_id": "601",
                    "extract_text": True,
                },
                progress_callback=on_media_progress,
            )
            media_data = _extract_tool_json(media_res)
            assert media_data["media_type"] == "file"
            assert "Quarterly checklist" in media_data["document_text"]["text"]
            assert len(media_progress) >= 2
            assert media_progress[0][2] == "Exporting local media..."
            assert media_progress[-1][2] == "Media export complete."
            media_vals = [p for p, _, _ in media_progress]
            assert all(a < b for a, b in zip(media_vals, media_vals[1:])), media_progress

            # 3. wechat_core_moments_image_export
            moments_progress: list[tuple[float, float | None, str | None]] = []

            async def on_moments_progress(
                p: float, total: float | None, message: str | None
            ) -> None:
                moments_progress.append((p, total, message))

            moments_res = await client.call_tool(
                "wechat_core_moments_image_export",
                {"tid": 42},
                progress_callback=on_moments_progress,
            )
            moments_data = _extract_tool_json(moments_res)
            assert moments_data["status"] == "exported"
            assert len(moments_progress) >= 2
            assert moments_progress[0][2] == "Exporting Moments image..."
            assert moments_progress[-1][2] == "Moments image export complete."
            moments_vals = [p for p, _, _ in moments_progress]
            assert all(a < b for a, b in zip(moments_vals, moments_vals[1:])), moments_progress
    finally:
        reader.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("bridge_status")
async def test_send_text_elicitation_accept_edit_decline_cancel_over_client_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wire-level ClientSession tests for accept, edited_body, unconfirmed, decline, and cancel."""
    ledger_path = tmp_path / "runtime" / "outbound.sqlite"
    monkeypatch.setenv("WECHAT_SEND_LEDGER", str(ledger_path))

    http_calls: list[dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: float) -> _FakeHttpResponse:
        http_calls.append(json.loads(request.data.decode("utf-8")))
        return _FakeHttpResponse({"status": "ok", "state": "sent", "draft_only": False})

    monkeypatch.setattr("chatvault_mcp.reply.transport._open_send", fake_urlopen)

    cfg, reader, _ = _build_fixture(tmp_path)
    try:
        server = create_mcp_server(config=cfg, reader=reader, core_only=True)
        prompts: list[str] = []
        scripted_replies: list[mcp_types.ElicitResult] = [
            mcp_types.ElicitResult(action="decline"),
            mcp_types.ElicitResult(action="cancel"),
            mcp_types.ElicitResult(action="accept", content={"confirm": False, "edited_body": ""}),
            mcp_types.ElicitResult(action="accept", content={"confirm": True, "edited_body": ""}),
            mcp_types.ElicitResult(
                action="accept",
                content={"confirm": True, "edited_body": "Edited safe text"},
            ),
            mcp_types.ElicitResult(
                action="accept",
                content={"confirm": True, "edited_body": "<msg><appmsg/></msg>"},
            ),
        ]

        async def handle_elicitation(
            _ctx: Any, params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ElicitResult:
            prompts.append(params.message)
            return scripted_replies.pop(0)

        async with _open_client_session(server, elicitation_callback=handle_elicitation) as client:
            # 1. Decline -> cancelled_by_user, zero dispatch, zero ledger file written
            res_decline = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "do not send", "idempotency_key": "k_decline"},
                )
            )
            assert res_decline["status"] == "cancelled_by_user"
            assert res_decline["elicitation_action"] == "decline"
            assert len(http_calls) == 0
            assert not ledger_path.exists()
            assert "filehelper" in prompts[-1]
            assert "do not send" in prompts[-1]
            assert "live send" in prompts[-1]

            # 2. Cancel -> cancelled_by_user, zero dispatch, zero ledger file written
            res_cancel = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "cancel me", "idempotency_key": "k_cancel"},
                )
            )
            assert res_cancel["status"] == "cancelled_by_user"
            assert res_cancel["elicitation_action"] == "cancel"
            assert len(http_calls) == 0
            assert not ledger_path.exists()

            # 3. Accept with confirm=False -> cancelled_by_user, zero dispatch
            res_unconfirmed = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "unconfirmed", "idempotency_key": "k_unconf"},
                )
            )
            assert res_unconfirmed["status"] == "cancelled_by_user"
            assert res_unconfirmed["elicitation_action"] == "accept_unconfirmed"
            assert len(http_calls) == 0
            assert not ledger_path.exists()

            # 4. Accept with confirm=True -> sends original body
            res_accept = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "confirmed hello", "idempotency_key": "k_ok"},
                )
            )
            assert res_accept["status"] == "ok"
            assert res_accept["elicitation_confirmed"] is True
            assert "body_edited" not in res_accept
            assert len(http_calls) == 1
            assert http_calls[-1]["text"] == "confirmed hello"

            # Re-calling with same already-sent idempotency_key deduplicates WITHOUT re-prompting
            prior_prompt_count = len(prompts)
            res_dup = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "confirmed hello", "idempotency_key": "k_ok"},
                )
            )
            assert res_dup["status"] == "ok"
            assert res_dup["deduplicated"] is True
            assert len(prompts) == prior_prompt_count
            assert len(http_calls) == 1

            # 5. Accept with edited_body -> sends edited body
            res_edited = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "draft body", "idempotency_key": "k_edit"},
                )
            )
            assert res_edited["status"] == "ok"
            assert res_edited["elicitation_confirmed"] is True
            assert res_edited["body_edited"] is True
            assert len(http_calls) == 2
            assert http_calls[-1]["text"] == "Edited safe text"

            # 6. Accept with XML edited_body -> STILL blocked by SendSafetyPolicy!
            res_xml_edit = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "plain text", "idempotency_key": "k_xml_edit"},
                )
            )
            assert res_xml_edit["error_type"] == "SendContentBlockedError"
            assert len(http_calls) == 2

            # 7. draft_only=True does NOT trigger elicitation
            monkeypatch.setattr(
                "chatvault_mcp.reply.transport._open_send",
                lambda req, timeout: (
                    http_calls.append(json.loads(req.data.decode("utf-8")))
                    or _FakeHttpResponse({"status": "ok", "state": "staged", "draft_only": True})
                ),
            )
            prior_prompt_count = len(prompts)
            res_draft = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "just staging",
                        "idempotency_key": "k_draft",
                        "draft_only": True,
                    },
                )
            )
            assert res_draft["status"] == "staged"
            assert len(prompts) == prior_prompt_count
    finally:
        reader.close()


@pytest.mark.asyncio
async def test_send_text_hard_policy_invariants_block_before_elicitation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Group-block, XML-block, disabled/unconfigured, blocked target, and paused queue block BEFORE elicitation."""
    elicit_calls: list[str] = []

    async def fail_if_prompted(
        _ctx: Any, params: mcp_types.ElicitRequestParams
    ) -> mcp_types.ElicitResult:
        elicit_calls.append(params.message)
        return mcp_types.ElicitResult(action="accept", content={"confirm": True, "edited_body": ""})

    # 1. Demo mode blocks before elicitation
    cfg_demo, reader_demo, _ = _build_fixture(tmp_path / "demo")
    try:
        demo_server = create_mcp_server(config=cfg_demo, reader=reader_demo, demo_mode=True)
        async with _open_client_session(demo_server, elicitation_callback=fail_if_prompted) as client:
            res = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "hi", "idempotency_key": "k_demo"},
                )
            )
            assert res["error_type"] == "DemoModeSendDisabled"
    finally:
        reader_demo.close()

    # 2. Unconfigured adapter blocks before elicitation without creating outbound.sqlite
    monkeypatch.delenv("WECHAT_SEND_API", raising=False)
    monkeypatch.delenv("CHATVAULT_SEND_API", raising=False)
    monkeypatch.delenv("ONEBOT_SEND_API", raising=False)
    monkeypatch.delenv("WECHAT_SEND_LEDGER", raising=False)
    monkeypatch.delenv("CHATVAULT_SEND_LEDGER", raising=False)
    cfg_unconf, reader_unconf, _ = _build_fixture(tmp_path / "unconf", send_api_url=None)
    try:
        unconf_server = create_mcp_server(config=cfg_unconf, reader=reader_unconf)
        async with _open_client_session(
            unconf_server, elicitation_callback=fail_if_prompted
        ) as client:
            res = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "hi", "idempotency_key": "k_unconf"},
                )
            )
            assert res["error_type"] == "SendAdapterNotConfiguredError"
            assert not (cfg_unconf.runtime_dir / "outbound.sqlite").exists()
    finally:
        reader_unconf.close()

    # 3. Group-block, XML-block, blocked_targets, unlisted target, and paused queue
    cfg_pol, reader_pol, _ = _build_fixture(
        tmp_path / "pol",
        send_blocked_targets=["wxid_blocked"],
        send_allow_groups=False,
        send_require_allowlist=True,
    )
    ledger = OutboundLedger(tmp_path / "pol" / "outbound.sqlite")
    try:
        pol_server = create_mcp_server(
            config=cfg_pol, reader=reader_pol, outbound_ledger=ledger
        )
        async with _open_client_session(
            pol_server, elicitation_callback=fail_if_prompted
        ) as client:
            res_grp = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "12345@chatroom", "body": "hi group", "idempotency_key": "k_grp"},
                )
            )
            assert res_grp["error_type"] == "SendTargetBlockedError"

            res_xml = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "<msg><appmsg><title>x</title></appmsg></msg>",
                        "idempotency_key": "k_xml",
                    },
                )
            )
            assert res_xml["error_type"] == "SendContentBlockedError"

            res_blk = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "wxid_blocked", "body": "nope", "idempotency_key": "k_blk"},
                )
            )
            assert res_blk["error_type"] == "SendTargetBlockedError"

            res_unlisted = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "wxid_stranger", "body": "nope", "idempotency_key": "k_stranger"},
                )
            )
            assert res_unlisted["error_type"] == "SendTargetBlockedError"

            ledger.set_paused(True)
            res_paused = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "paused", "idempotency_key": "k_paused"},
                )
            )
            assert res_paused["error_type"] == "QueuePausedError"
    finally:
        reader_pol.close()

    assert elicit_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("bridge_status")
async def test_send_text_elicitation_approval_mode_and_no_capability_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify approval_mode HITL completion, bridge 202 preservation, and no-capability graceful fallback."""
    http_calls: list[dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: float) -> _FakeHttpResponse:
        payload = json.loads(request.data.decode("utf-8"))
        http_calls.append(payload)
        if payload.get("draft_only"):
            return _FakeHttpResponse({"status": "ok", "state": "staged", "draft_only": True})
        return _FakeHttpResponse({"status": "ok", "state": "sent", "draft_only": False})

    monkeypatch.setattr("chatvault_mcp.reply.transport._open_send", fake_urlopen)

    # Part A: approval_mode='all' with elicitation-capable client completes send on accept
    cfg_all, reader_all, _ = _build_fixture(
        tmp_path / "approval_all",
        send_approval_mode="all",
    )
    ledger_all = OutboundLedger(tmp_path / "approval_all" / "outbound.sqlite")
    try:
        server_all = create_mcp_server(
            config=cfg_all, reader=reader_all, outbound_ledger=ledger_all
        )
        seen_prompts: list[str] = []

        async def approve_cb(
            _ctx: Any, params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ElicitResult:
            seen_prompts.append(params.message)
            return mcp_types.ElicitResult(
                action="accept", content={"confirm": True, "edited_body": ""}
            )

        async with _open_client_session(server_all, elicitation_callback=approve_cb) as client:
            res = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "wxid_alice", "body": "approved live", "idempotency_key": "k_ap1"},
                )
            )
            assert res["status"] == "ok"
            assert res["elicitation_confirmed"] is True
            assert len(http_calls) == 1
            assert "approval required" in seen_prompts[-1]
            row = ledger_all.get("k_ap1")
            assert row is not None and row["state"] == "sent"
            assert json.loads(row["metadata"])["approved"] is True

        # External bridge HTTP 202 approval_required must NEVER be bypassed
        monkeypatch.setattr(
            "chatvault_mcp.reply.transport._open_send",
            lambda req, timeout: _FakeHttpResponse(
                {"status": "approval_required", "code": "approval_required", "approval_id": "apr_99"},
                status=202,
            ),
        )
        cfg_bridge, reader_bridge, _ = _build_fixture(tmp_path / "bridge_202")
        try:
            server_bridge = create_mcp_server(
                config=cfg_bridge,
                reader=reader_bridge,
                outbound_ledger=OutboundLedger(tmp_path / "bridge_202" / "outbound.sqlite"),
            )
            async with _open_client_session(
                server_bridge, elicitation_callback=approve_cb
            ) as client:
                res_202 = _extract_tool_json(
                    await client.call_tool(
                        "wechat_core_send_text",
                        {"target": "filehelper", "body": "bridge hold", "idempotency_key": "k_202"},
                    )
                )
                assert res_202["status"] == "awaiting_approval"
                assert res_202["result"] == "bridge_approval_required:apr_99"
        finally:
            reader_bridge.close()
    finally:
        reader_all.close()

    # Part B: Client WITHOUT elicitation capability falls back cleanly
    monkeypatch.setattr("chatvault_mcp.reply.transport._open_send", fake_urlopen)
    http_calls.clear()
    cfg_fb, reader_fb, _ = _build_fixture(tmp_path / "fallback")
    ledger_fb = OutboundLedger(tmp_path / "fallback" / "outbound.sqlite")
    try:
        server_fb = create_mcp_server(
            config=cfg_fb, reader=reader_fb, outbound_ledger=ledger_fb
        )
        async with _open_client_session(server_fb, elicitation_callback=None) as client:
            # Default require_elicitation=False -> preserves existing live send behavior
            res_live = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {"target": "filehelper", "body": "legacy client", "idempotency_key": "k_fb_live"},
                )
            )
            assert res_live["status"] == "ok"
            assert "elicitation_fallback" not in res_live
            assert http_calls[-1]["draft_only"] is False

            # Explicit require_elicitation=True -> safe fallback to draft_only=True staging
            res_staged = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "must confirm",
                        "idempotency_key": "k_fb_stage",
                        "require_elicitation": True,
                    },
                )
            )
            assert res_staged["status"] == "staged"
            assert res_staged["draft_only"] is True
            assert res_staged["elicitation_fallback"] == "draft_only"
            assert http_calls[-1]["draft_only"] is True

        # Client that advertises elicitation but returns JSON-RPC METHOD_NOT_FOUND falls back cleanly
        async def method_not_found_cb(
            _ctx: Any, _params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ErrorData:
            return mcp_types.ErrorData(
                code=mcp_types.METHOD_NOT_FOUND, message="not supported"
            )

        async with _open_client_session(
            server_fb, elicitation_callback=method_not_found_cb
        ) as client:
            res_mnf = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "fallback on -32601",
                        "idempotency_key": "k_mnf",
                        "require_elicitation": True,
                    },
                )
            )
            assert res_mnf["status"] == "staged"
            assert res_mnf["elicitation_fallback"] == "draft_only"

        # Unexpected client error (-32603) MUST fail closed with zero outbound dispatch
        prior_calls = len(http_calls)

        async def internal_error_cb(
            _ctx: Any, _params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ErrorData:
            return mcp_types.ErrorData(
                code=mcp_types.INTERNAL_ERROR, message="unexpected client failure"
            )

        async with _open_client_session(
            server_fb, elicitation_callback=internal_error_cb
        ) as client:
            res_err = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "must fail closed",
                        "idempotency_key": "k_fail_closed",
                    },
                )
            )
            assert res_err["schema"] == "wechat.core.error.v1"
            assert len(http_calls) == prior_calls

        # call_tool_sync works synchronously inside an active event loop too
        sync_res = server_fb.call_tool_sync(
            "wechat_core_send_text",
            {
                "target": "filehelper",
                "body": "sync call",
                "idempotency_key": "k_sync_live",
            },
        )
        assert not inspect.iscoroutine(sync_res)
        assert sync_res["status"] == "ok"

        sync_req_elicit = server_fb.call_tool_sync(
            "wechat_core_send_text",
            {
                "target": "filehelper",
                "body": "sync require elicit",
                "idempotency_key": "k_sync_stage",
                "require_elicitation": True,
            },
        )
        assert not inspect.iscoroutine(sync_req_elicit)
        assert sync_req_elicit["status"] == "staged"
        assert sync_req_elicit["elicitation_fallback"] == "draft_only"
    finally:
        reader_fb.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("bridge_status")
async def test_send_text_elicitation_full_body_account_oversize_and_security_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full unredacted >240-char approval, oversize fallback, -32600 fail-closed, timeout, and off-loop lookup."""
    http_calls: list[dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: float) -> _FakeHttpResponse:
        payload = json.loads(request.data.decode("utf-8"))
        http_calls.append(payload)
        if payload.get("draft_only"):
            return _FakeHttpResponse({"status": "ok", "state": "staged", "draft_only": True})
        return _FakeHttpResponse({"status": "ok", "state": "sent", "draft_only": False})

    monkeypatch.setattr("chatvault_mcp.reply.transport._open_send", fake_urlopen)

    # 1. Body > 240 chars (300 chars) under approval_mode="all" shows exact unredacted body + account
    cfg_all, reader_all, _ = _build_fixture(
        tmp_path / "full_300",
        send_approval_mode="all",
        send_max_body_length=4000,
        wxid="wxid_me",
    )
    ledger_all = OutboundLedger(tmp_path / "full_300" / "outbound.sqlite")
    try:
        server_all = create_mcp_server(
            config=cfg_all, reader=reader_all, outbound_ledger=ledger_all
        )
        seen_prompts: list[str] = []

        async def approve_cb(
            _ctx: Any, params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ElicitResult:
            seen_prompts.append(params.message)
            return mcp_types.ElicitResult(
                action="accept", content={"confirm": True, "edited_body": ""}
            )

        body_300 = ("A" * 250) + " TAIL_PAYLOAD_AFTER_240 Bearer secret-token-val "
        assert len(body_300) == 298
        body_300 += "!!"
        assert len(body_300) == 300

        async with _open_client_session(server_all, elicitation_callback=approve_cb) as client:
            res_300 = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "wxid_alice",
                        "body": body_300,
                        "idempotency_key": "k_full_300",
                    },
                )
            )
            assert res_300["status"] == "ok"
            assert res_300["elicitation_confirmed"] is True
            assert len(seen_prompts) == 1
            assert "- Account: wxid_me" in seen_prompts[0]
            assert body_300 in seen_prompts[0]
            assert "TAIL_PAYLOAD_AFTER_240" in seen_prompts[0]
            assert "Bearer secret-token-val" in seen_prompts[0]
            assert http_calls[-1]["text"] == body_300

            # 2. Body > MAX_ELICITATION_BODY_CHARS under approval_mode="all" MUST NOT elicit or auto-approve
            oversize_body = "B" * (MAX_ELICITATION_BODY_CHARS + 50)
            prior_prompts = len(seen_prompts)
            prior_http = len(http_calls)
            res_over = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "wxid_alice",
                        "body": oversize_body,
                        "idempotency_key": "k_oversize_approval",
                    },
                )
            )
            assert res_over["status"] == "awaiting_approval"
            assert res_over["elicitation_fallback"] == "awaiting_approval"
            assert len(seen_prompts) == prior_prompts
            assert len(http_calls) == prior_http
            row = ledger_all.get("k_oversize_approval")
            assert row is not None and row["state"] == "awaiting_approval"
    finally:
        reader_all.close()

    # 3. Body > MAX_ELICITATION_BODY_CHARS under approval_mode="off" stages safely (zero unconfirmed live send)
    cfg_off, reader_off, _ = _build_fixture(
        tmp_path / "over_off",
        send_approval_mode="off",
        send_max_body_length=4000,
        wxid="",
    )
    ledger_off = OutboundLedger(tmp_path / "over_off" / "outbound.sqlite")
    try:
        server_off = create_mcp_server(
            config=cfg_off, reader=reader_off, outbound_ledger=ledger_off
        )
        elicit_invocations: list[str] = []

        async def record_cb(
            _ctx: Any, params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ElicitResult:
            elicit_invocations.append(params.message)
            return mcp_types.ElicitResult(
                action="accept", content={"confirm": True, "edited_body": ""}
            )

        async with _open_client_session(server_off, elicitation_callback=record_cb) as client:
            res_over_off = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "C" * (MAX_ELICITATION_BODY_CHARS + 10),
                        "idempotency_key": "k_oversize_off",
                    },
                )
            )
            assert res_over_off["status"] == "staged"
            assert res_over_off["draft_only"] is True
            assert res_over_off["elicitation_fallback"] == "draft_only"
            assert elicit_invocations == []
            assert http_calls[-1]["draft_only"] is True

        # 4. JSON-RPC -32600 (INVALID_REQUEST) MUST fail closed (never fall back to live send)
        prior_http = len(http_calls)

        async def invalid_request_cb(
            _ctx: Any, _params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ErrorData:
            return mcp_types.ErrorData(
                code=mcp_types.INVALID_REQUEST, message="malformed elicitation request"
            )

        async with _open_client_session(
            server_off, elicitation_callback=invalid_request_cb
        ) as client:
            res_inv = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "must not send on -32600",
                        "idempotency_key": "k_invalid_req",
                    },
                )
            )
            assert res_inv["schema"] == "wechat.core.error.v1"
            assert len(http_calls) == prior_http

        # 5. Timeout around ctx.elicit fails closed with zero send
        assert elicitation_mod.DEFAULT_ELICITATION_TIMEOUT_SECONDS == 120.0
        monkeypatch.setattr(elicitation_mod, "DEFAULT_ELICITATION_TIMEOUT_SECONDS", 0.05)
        prior_http = len(http_calls)

        async def slow_cb(
            _ctx: Any, _params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ElicitResult:
            await asyncio.sleep(0.15)
            return mcp_types.ElicitResult(
                action="accept", content={"confirm": True, "edited_body": ""}
            )

        async with _open_client_session(server_off, elicitation_callback=slow_cb) as client:
            res_to = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "filehelper",
                        "body": "timeout test",
                        "idempotency_key": "k_timeout",
                    },
                )
            )
            assert res_to["status"] == "elicitation_timeout"
            assert res_to["elicitation_action"] == "timeout"
            assert len(http_calls) == prior_http

        # Direct helper timeout test with explicit timeout kwarg
        class _SlowCtx:
            async def elicit(self, message: str, schema: Any) -> Any:
                await asyncio.Event().wait()
                return SimpleNamespace(action="accept", data={"confirm": True})

        direct_to = await elicit_send_confirmation(
            _SlowCtx(),
            target="filehelper",
            body="direct timeout",
            idempotency_key="k_direct_to",
            timeout=0.05,
        )
        assert direct_to.status == "timeout"
        assert direct_to.action == "timeout"
    finally:
        reader_off.close()

    # 6. Synchronous privacy/display-name lookup runs off the event loop via asyncio.to_thread
    cfg_thr, reader_thr, _ = _build_fixture(tmp_path / "thread_check")
    main_tid = threading.get_ident()
    lookup_tids: list[int] = []
    orig_resolve = reader_thr.sender.resolve_display_name

    def spy_resolve(*args: Any, **kwargs: Any) -> Any:
        lookup_tids.append(threading.get_ident())
        return orig_resolve(*args, **kwargs)

    monkeypatch.setattr(reader_thr.sender, "resolve_display_name", spy_resolve)
    try:
        server_thr = create_mcp_server(config=cfg_thr, reader=reader_thr)

        async def decline_cb(
            _ctx: Any, _params: mcp_types.ElicitRequestParams
        ) -> mcp_types.ElicitResult:
            return mcp_types.ElicitResult(action="decline")

        async with _open_client_session(server_thr, elicitation_callback=decline_cb) as client:
            res_thr = _extract_tool_json(
                await client.call_tool(
                    "wechat_core_send_text",
                    {
                        "target": "wxid_alice",
                        "body": "check off-loop lookup",
                        "idempotency_key": "k_offloop",
                    },
                )
            )
            assert res_thr["status"] == "cancelled_by_user"
            assert lookup_tids and all(tid != main_tid for tid in lookup_tids)
    finally:
        reader_thr.close()

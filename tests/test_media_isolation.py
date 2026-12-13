# Copyright (C) 2026 wechat-mcp contributors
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

"""Local exports must remain attached to the selected source across worker restarts."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from wechat_mcp.db.moments import MomentsReader


def cover(base: Path, value: bytes) -> Path:
    source = base / "business/sns/bkg/cover.jpg"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"\xff\xd8\xff" + value)
    return source


def test_unbound_reader_never_searches_another_account(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    from wechat_mcp.platform.paths import get_wechat_search_roots

    root = get_wechat_search_roots(home=tmp_path, platform="darwin", existing_only=False)[0]
    cover(root / "alpha", b"a")
    reader = MomentsReader(tmp_path / "bravo")
    assert reader.cache_media() == []
    result = reader.export_cache(tmp_path / "out")
    assert result["count"] == 0 and result["reason"] == "cache_source_unavailable"
    assert not (tmp_path / "out").exists()


def test_same_names_do_not_alias_or_replace_older_content(tmp_path):
    out = tmp_path / "shared"
    out.mkdir()
    legacy = out / "cover.jpg"
    legacy.write_bytes(b"keep this file")
    readers = []
    results = []
    for label in ("alpha", "bravo"):
        base = tmp_path / label
        source = cover(base, b"same")
        reader = MomentsReader(tmp_path / "snapshot", container_dir=base)
        readers.append(reader)
        item = reader.export_cache(out)["exported"][0]
        dest = Path(item["path"])
        assert dest.name == source.name and dest.read_bytes() == source.read_bytes()
        assert dest.is_relative_to(out.resolve())
        assert Path(reader.export_cache(out)["exported"][0]["path"]) == dest
        results.append(dest)
    assert results[0] != results[1]
    source = cover(tmp_path / "alpha", b"edit")
    changed = Path(readers[0].export_cache(out)["exported"][0]["path"])
    assert changed not in results and changed.read_bytes() == source.read_bytes()
    assert all(p.read_bytes() == b"\xff\xd8\xffsame" for p in results)
    assert legacy.read_bytes() == b"keep this file"


def test_replaced_output_is_never_acknowledged_or_overwritten(tmp_path):
    container = tmp_path / "alpha"
    cover(container, b"real")
    reader = MomentsReader(tmp_path, container_dir=container)
    first = reader.export_cache(tmp_path / "out")
    dest = Path(first["exported"][0]["path"])
    substituted = b"\xff\xd8\xfffake"
    dest.write_bytes(substituted)
    result = reader.export_cache(tmp_path / "out")
    assert result["count"] == 0 and result["failed_count"] == 1 and result["status"] == "unavailable"
    assert dest.read_bytes() == substituted


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [False, True])
async def test_two_stdio_workers_cannot_exchange_identically_named_exports(tmp_path, override):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "WECHAT_MCP_AUTO_SYNC": "0",
        "WECHAT_MCP_NO_UPDATE_CHECK": "1",
    }
    shared = tmp_path / "shared" if override else tmp_path / ".local/share/wechat-mcp/media_export"
    if override:
        env["WECHAT_MEDIA_EXPORT_DIR"] = str(shared)
    workers, expected = {}, {}
    for name in ("alpha", "bravo"):
        base = tmp_path / name
        db = base / "db_storage"
        db.mkdir(parents=True)
        expected[name] = cover(base, name.encode()).read_bytes()
        config = base / "config.json"
        options = {"db_dir": str(db)}
        if override:
            options["media_export_dir"] = str(base / "exports")
        config.write_text(json.dumps(options))
        workers[name] = StdioServerParameters(
            command=sys.executable,
            args=["-m", "wechat_mcp.cli", "mcp", "--config", str(config), "--core-only"],
            env=env,
            cwd=str(tmp_path),
        )

    async def export(client):
        res = await client.call_tool("wechat_core_moments_cache_export", {"limit": 1})
        assert not res.isError
        data = res.structuredContent or json.loads(res.content[0].text)
        assert data["count"] == 1
        return Path(data["exported"][0]["path"])

    async def round_trip(names):
        async with AsyncExitStack() as stack:
            clients = {}
            for name in names:
                read, write = await stack.enter_async_context(stdio_client(workers[name]))
                client = await stack.enter_async_context(ClientSession(read, write))
                await client.initialize()
                clients[name] = client
            paths = await asyncio.gather(*(export(clients[name]) for name in names))
            assert paths[0] != paths[1]
            for path, name in zip(paths, names):
                assert path.is_relative_to(shared.resolve())
                assert path.read_bytes() == expected[name]
            return dict(zip(names, paths))

    before = await asyncio.wait_for(round_trip(list(workers)), timeout=30)
    after = await asyncio.wait_for(round_trip(list(reversed(workers))), timeout=30)
    assert before == after


def test_chat_media_keep_distinct_outputs_for_the_same_conversation_and_id(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from wechat_mcp.db import media
    from wechat_mcp.demo import _make_demo_png

    def fake_decoder(data, dest, *, sample_rate):
        import hashlib

        from wechat_mcp.private_files import private_output

        with private_output(dest, "wb") as output:
            output.write(data)
        return {"wav_path": str(dest), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(media, "decode_audio_to_wav", fake_decoder)
    paths = {}
    root = tmp_path / "shared"
    for name in ("alpha", "bravo"):
        mgr = media.MediaManager(
            SimpleNamespace(db_dir=tmp_path / "snapshot"),
            wechat_base_dir=tmp_path / name,
            media_export_dir=root,
            decoded_image_dir=root,
            audio_export_dir=root,
        )
        image = _make_demo_png(16, 16)
        picked = {"file_name": "pic.png", "resource_id": "r1", "variant": "standard"}
        monkeypatch.setattr(mgr, "_pick_resource", lambda *args: picked)
        for kind, export, field in [
            ("file", mgr.export_media, "exported_path"),
            ("image", mgr.derive_image, "image_path"),
            ("audio", mgr.derive_audio, "wav_path"),
        ]:
            ref = {"is_media": True, "media_type": kind}
            monkeypatch.setattr(mgr, "_resolve_message_and_resources", lambda *args: ({}, ref, []))
            monkeypatch.setattr(mgr, "_read_resource_bytes", lambda *args, **kwargs: image)
            path = Path(export("r1", "wxid_alice", "123")[field])
            assert path.is_relative_to(root.resolve())
            assert path.read_bytes() == image
            paths[(name, kind)] = path
    assert len(set(paths.values())) == 6


@pytest.mark.parametrize("replace", ["file", "directory"])
def test_changed_source_cannot_pass_an_earlier_filter(tmp_path, replace):
    base = tmp_path / "base"
    source = cover(base, b"before")
    reader = MomentsReader(tmp_path / "snapshot", container_dir=base)

    def approve_then_swap(item):
        assert Path(item["path"]) == source
        (source if replace == "file" else base).rename(tmp_path / "old")
        cover(base, b"after!")
        return True

    result = reader.export_cache(tmp_path / "export", item_filter=approve_then_swap)
    assert result["count"] == 0
    assert not (tmp_path / "export").exists()


def test_concurrent_publication_and_link_conflicts(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "account"
    original = cover(root, b"test")
    reader = MomentsReader(root / "snapshot", container_dir=root)
    out = tmp_path / "out"

    def export(_):
        return Path(reader.export_cache(out)["exported"][0]["path"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        files = set(pool.map(export, range(12)))
    assert len(files) == 1
    (dest,) = files
    assert dest.read_bytes() == original.read_bytes()
    if os.name != "posix":
        return
    external = tmp_path / "outside"
    external.write_bytes(original.read_bytes())
    external.chmod(0o600)
    dest.unlink()
    for link in (os.link, os.symlink):
        link(external, dest)
        assert reader.export_cache(out)["count"] == 0
        assert external.read_bytes() == original.read_bytes()
        dest.unlink()


def test_actor_change_keeps_byte_identical_content_separate(tmp_path):
    source = tmp_path / "source"
    cover(source, b"unchanged")
    paths = set()
    for actor in ("alpha", "bravo"):
        reader = MomentsReader(tmp_path, container_dir=source, account_id=actor)
        path = Path(reader.export_cache(tmp_path / "out")["exported"][0]["path"])
        assert actor not in str(path.relative_to(tmp_path))
        paths.add(path)
    assert len(paths) == 2


def test_cache_partial_failure_is_distinct_from_an_empty_cache(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    reader = MomentsReader(tmp_path, container_dir=base)
    out = tmp_path / "out"
    assert reader.export_cache(out) == {"schema": "wechat.core.v1", "count": 0, "exported": []}
    first = cover(base, b"one")
    dest = Path(reader.export_cache(out)["exported"][0]["path"])
    dest.write_bytes(b"unexpected content")
    first.with_name("two.jpg").write_bytes(b"\xff\xd8\xfftwo")
    result = reader.export_cache(out)
    assert result["count"] == result["failed_count"] == 1
    assert result["status"] == "partial" and result["reason"] == "cache_export_failed"
    assert dest.read_bytes() == b"unexpected content"
    assert Path(result["exported"][0]["path"]).name == "two.jpg"


def test_standalone_image_export_keeps_an_existing_different_file(tmp_path, monkeypatch):
    from tests.test_moments import _make_db

    reader = MomentsReader(_make_db(tmp_path))
    monkeypatch.setattr(reader, "_fetch", lambda *args, **kwargs: b"\xff\xd8\xff\xe0" + b"0" * 64)
    out = tmp_path / "out"
    out.mkdir()
    existing = out / "moment_42_m1.jpg"
    existing.write_bytes(b"never replace")
    result = reader.export_image(42, output_dir=out)
    assert result["status"] == "conflict" and "path" not in result
    assert existing.read_bytes() == b"never replace"


def test_explicit_reader_cannot_borrow_a_different_snapshots_media(tmp_path):
    from contextlib import closing

    from wechat_mcp.config import Config, WeChatConfigError
    from wechat_mcp.db.reader import HistoryReader
    from wechat_mcp.mcp.server import create_mcp_server

    root = tmp_path / "alpha"
    cover(root, b"alpha")
    cfg = Config(
        db_dir=root / "db_storage",
        wechat_base_dir=root,
        keys_file=root / "unused",
        decrypted_dir=root / "snapshot",
        decoded_image_dir=root / "images",
        runtime_dir=root / "runtime",
        wxid="alpha",
    )
    with closing(HistoryReader(tmp_path / "bravo")) as reader:
        with pytest.raises(WeChatConfigError, match="snapshot does not match"):
            create_mcp_server(config=cfg, reader=reader)
    assert not cfg.runtime_dir.exists()

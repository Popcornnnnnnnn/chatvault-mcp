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

"""Synthetic WXGF stills. No local chat data or encoder is needed."""

import contextlib
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import zlib

import pytest

from chatvault_mcp.db.media import MediaManager
from chatvault_mcp.db.media_crypto import ImageKeyRequiredError, UnsupportedWXGFError

# Single 64x64 libx265 frames (info=0, qp=0): constant YUV and constant gray.
COLOR = bytes.fromhex(
    "0000000140010c01ffff01600000030090000003000003001e9598090000000142010101600000030090000003"
    "000003001ea020810596566924cae68080000003008000000c84000000014401c171a1120000012801af06b863"
    "ef19ff5c88ffffbc16f21fbd2b105e7c14f9fc"
)
ALPHA = bytes.fromhex(
    "0000000140010c01ffff0408000003009fc800000300001e959809000000014201010408000003009fc8000003"
    "00001ec08204165959a4932b9b020000030002000003003210000000014401c171a1120000012801ae0d707db5"
    "27fb591e4f82f8"
)


def still(color=COLOR, *, alpha=None, width=63, height=64, wide=False):
    flags = b"\x82\x10" if alpha else b"\x40\x01\xa2"
    header = struct.pack(">4sBHHH5x", b"wxgf", 16 + len(flags), 2, width, height) + flags
    metadata = b"\x03\x02\x02\x00\x01\x06\x02\x02\x00\x50\x08\x02\x00\x00\x04test"
    body = len(color).to_bytes(4, "big") + color
    if alpha:
        body = bytes(3) + len(alpha).to_bytes(4, "big") + alpha + body
    n = 8 if wide else 4
    return header + metadata + b"\0" + (1 + n + len(body)).to_bytes(n, "big") + body + (b"" if alpha else bytes(24))


def manager(tmp_path, monkeypatch, *images):
    mgr = MediaManager(None, tmp_path, decoded_image_dir=tmp_path / "out")
    resources = []
    for variant, data in zip(("standard", "thumb"), images):
        path = tmp_path / (variant + ".dat")
        path.write_bytes(data)
        resources.append(dict(kind="image", exists_locally=True, variant=variant, _path=path,
                              file_name=path.name, resource_id=variant, size=len(data)))
    monkeypatch.setattr(mgr, "_resolve_message_and_resources", lambda *_: ({}, {"media_type": "image"}, resources))
    return mgr


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg unavailable")
@pytest.mark.parametrize("alpha", [None, ALPHA], ids=["color", "alpha"])
def test_decode_still(tmp_path, monkeypatch, alpha):
    mgr = manager(tmp_path, monkeypatch, still(alpha=alpha, wide=not alpha))
    result = mgr.derive_image("standard", "sample", "1")
    assert (result["format"], result["width"], result["height"]) == ("PNG", 63, 64)
    assert result["variant"] == "standard" and "fallback_from" not in result
    png = Path(result["image_path"]).read_bytes()
    assert png[25] == (6 if alpha else 2)
    # First pixel is unfiltered even with adaptive PNG filtering.
    offset = png.index(b"IDAT")
    pixel = zlib.decompress(png[offset + 4:][:int.from_bytes(png[offset - 4:offset], "big")])[1:5]
    assert pixel[0] > pixel[1] and pixel[0] > pixel[2]
    if alpha:
        assert pixel[3] == 96


def test_missing_key_in_alternate(tmp_path, monkeypatch):
    mgr = manager(tmp_path, monkeypatch, b"wxgf", b"\x07\x08V2\x08\x07" + bytes(9))
    monkeypatch.setattr(mgr, "_resolve_aes_key", lambda: None)
    monkeypatch.setattr(mgr, "_resolve_xor_key", lambda: None)
    with pytest.raises(ImageKeyRequiredError):
        mgr.derive_image("default", "sample", "1")


def test_missing_decoder_keeps_thumbnail(tmp_path, monkeypatch):
    mgr = manager(tmp_path, monkeypatch, still(), b"GIF89a" + struct.pack("<HH", 8, 8))
    monkeypatch.setattr(shutil, "which", lambda *_: None)
    result = mgr.derive_image("default", "sample", "1")
    assert result["variant"] == "thumb" and "ffmpeg" in result["warning"]
    with pytest.raises(UnsupportedWXGFError, match="ffmpeg.*export_media"):
        mgr.derive_image("standard", "sample", "1")


def test_invalid_layouts_never_launch_decoder(monkeypatch):
    from chatvault_mcp.db import wxgf

    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("invalid input reached ffmpeg"))
    good = still()
    for length in range(len(good)):
        with pytest.raises(UnsupportedWXGFError):
            wxgf.decode_wxgf(good[:length])
    for bad in (still(width=65535, height=65535), still(height=0), still(COLOR * 2),
                still(COLOR + b"\0\0\1\x02\1\x80"), still(b"unrecognized"),
                good + b"x", good[:4] + b"\xff" + good[5:],
                good.replace(b"\x00\x04test", b"\xff\xfftest"),
                good.replace(len(COLOR).to_bytes(4, "big"), b"\xff" * 4)):
        with pytest.raises(UnsupportedWXGFError):
            wxgf.decode_wxgf(bad)
    monkeypatch.setattr(wxgf, "MAX_MEDIA_BYTES", len(good) - 1)
    with pytest.raises(UnsupportedWXGFError):
        wxgf.decode_wxgf(good)


def test_decoder_limits_and_cleanup(monkeypatch):
    from chatvault_mcp.db import wxgf

    paths = []

    def timeout(cmd, **opts):
        assert opts["input"] == COLOR and opts["timeout"] <= 5 and not opts.get("shell")
        assert cmd.count("-max_pixels") == 2 and "-fs" in cmd and "-frames:v" in cmd
        path = Path(cmd[cmd.index("-filter_complex") - 1])
        paths.append(path)
        assert path.read_bytes() == ALPHA
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == 0o600
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(shutil, "which", lambda *_: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(UnsupportedWXGFError, match="timed out"):
        wxgf.decode_wxgf(still(alpha=ALPHA))
    assert paths and not paths[0].parent.exists()
    monkeypatch.setattr(wxgf, "MAX_MEDIA_BYTES", 1024)

    def oversized(cmd, **opts):
        opts["stdout"].write(b"\x89PNG\r\n\x1a\n" + bytes(8) + struct.pack(">II", 63, 64) + bytes(993) + b"IEND\xaeB\x60\x82")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", oversized)
    with pytest.raises(UnsupportedWXGFError):
        wxgf.decode_wxgf(still())


@pytest.mark.parametrize("auto_first", [True, False])
def test_empty_ocr_legacy_then_better_image(tmp_path, monkeypatch, auto_first):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.mcp.media_enrichment import enrich_messages

    msg = dict(session="sample", server_id=1, type=3, create_time=1)

    class Reader:
        def iter_media_messages(self, **kwargs):
            return [msg]

    class OCR:
        name = "test"
        calls = 0

        def available(self):
            return True

        def extract_batch(self, paths):
            self.calls += len(paths)
            return {str(p): "legible" if p.suffix == ".png" else "" for p in paths}

    idx = MultimodalIndex(tmp_path)
    key = "image_ocr:sample:1"
    with contextlib.closing(sqlite3.connect(idx.index_path)) as db, db:
        db.execute("CREATE TABLE processed_assets(doc_key TEXT PRIMARY KEY, source_kind TEXT, processed_at INT, status TEXT)")
        db.execute("INSERT INTO processed_assets VALUES(?, 'image_ocr', 1, 'empty_ocr')", (key,))
        db.execute("INSERT INTO processed_assets VALUES('voice:sample:2', 'voice', 2, 'empty_transcript')")

    mgr = manager(tmp_path, monkeypatch, still(), b"GIF89a" + struct.pack("<HH", 8, 8))
    ocr = OCR()

    def run(auto):
        if auto:
            enrich_messages([msg], multimodal_index=idx, media_manager=mgr, mode="auto", ocr_backend=ocr)
        else:
            idx.index_images(Reader(), mgr, ocr_backend=ocr)

    monkeypatch.setattr(shutil, "which", lambda *_: None)
    run(auto_first)
    assert ocr.calls == 1
    run(not auto_first)
    run(auto_first)
    assert ocr.calls == 1
    monkeypatch.setattr(shutil, "which", lambda *_: "ffmpeg")
    monkeypatch.setattr("chatvault_mcp.db.media.decode_wxgf", lambda _: b"\x89PNG\r\n\x1a\n" + bytes(16))
    run(not auto_first)
    run(auto_first)
    assert ocr.calls == 2
    assert idx.get_processed_statuses([key, "voice:sample:2"]) == {key: "indexed", "voice:sample:2": "empty_transcript"}


def test_new_local_variant_invalidates_empty_ocr_once(tmp_path, monkeypatch):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.mcp.media_enrichment import enrich_messages

    mgr = manager(tmp_path, monkeypatch, b"GIF89a" + struct.pack("<HH", 64, 64),
                  b"GIF89a" + struct.pack("<HH", 8, 8))
    resources = mgr._resolve_message_and_resources("sample", "1")[2]
    resources[0]["exists_locally"] = False

    class OCR:
        name = "empty"
        seen = []

        def available(self):
            return True

        def extract_batch(self, paths):
            self.seen.extend(p.name.split("_")[-1] for p in paths)
            return {str(p): "" for p in paths}

    opts = dict(multimodal_index=MultimodalIndex(tmp_path), media_manager=mgr, mode="auto", ocr_backend=OCR())
    for available in (False, False, True, True, False):
        resources[0]["exists_locally"] = available
        enrich_messages([dict(session="sample", server_id=1, type=3)], **opts)
    assert OCR.seen == ["thumb.gif", "standard.gif"]


def test_other_block_length_convention_and_failed_decoder(tmp_path, monkeypatch):
    from chatvault_mcp.db import wxgf

    body = len(COLOR).to_bytes(4, "big") + COLOR
    data = still()[:16] + b"\x40\x00\x20" + bytes(5) + (len(body) + 4).to_bytes(4, "big") + body + bytes(24)
    assert wxgf._parse(data) == (63, 64, COLOR, None)
    mgr = manager(tmp_path, monkeypatch, data, b"GIF89a" + struct.pack("<HH", 8, 8))
    monkeypatch.setattr(shutil, "which", lambda *_: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, b""))
    result = mgr.derive_image("default", "sample", "1")
    assert result["variant"] == "thumb" and result["fallback_from"] == "WXGF"

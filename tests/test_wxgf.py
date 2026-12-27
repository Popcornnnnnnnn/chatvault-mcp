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

from chatvault_mcp.db import wxgf
from chatvault_mcp.db.media import MediaManager, prepare_inline_image
from chatvault_mcp.db.media_crypto import ImageKeyRequiredError, UnsupportedWXGFError

# Single 64x64 libx265 frames (info=0, qp=0): constant YUV and constant gray.
COLOR = bytes.fromhex(
    "0000000140010c01ffff01600000030090000003000003001e9598090000000142010101600000030090000003"
    "000003001ea020810596566924cae68080000003008000000c84000000014401c171a1120000012801af06b863"
    "ef19ff5c88ffffbc16f21fbd2b105e7c14f9fc"
)
ALPHA = bytes.fromhex(
    "0000000140010c01ffff0408000003009fc800000300001e959809000000014201010408000003009fc8000003"
    "00001ec08204165959a4932b9b020000030002000003000a10000000014401c171a1120000012801ae0d707db5"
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


@pytest.mark.skipif(not wxgf.find_ffmpeg_binary(), reason="ffmpeg unavailable")
@pytest.mark.parametrize("alpha", [None, ALPHA], ids=["color", "alpha"])
def test_decode_still(tmp_path, monkeypatch, alpha):
    mgr = manager(tmp_path, monkeypatch, still(alpha=alpha, wide=not alpha))
    result = mgr.derive_image("standard", "sample", "1")
    assert (result["format"], result["width"], result["height"]) == ("PNG" if alpha else "JPEG", 63, 64)
    path = Path(result["image_path"])
    assert path.suffix == (".png" if alpha else ".jpg")
    assert prepare_inline_image(path)[1] == ("image/png" if alpha else "image/jpeg")
    assert result["variant"] == "standard" and "fallback_from" not in result
    if not alpha:
        # Simulate an existing PNG derivation of the same message.
        legacy = wxgf.decode_wxgf(still(alpha=ALPHA))
        monkeypatch.setattr("chatvault_mcp.db.media.decode_wxgf", lambda _: legacy)
        old = Path(mgr.derive_image("standard", "sample", "1")["image_path"])
        assert old.parent != path.parent and prepare_inline_image(old)[1] == "image/png"
        assert prepare_inline_image(path)[1] == "image/jpeg"
        return
    png = path.read_bytes()
    assert png[25] == 6
    # First pixel is unfiltered even with adaptive PNG filtering.
    offset = png.index(b"IDAT")
    pixel = zlib.decompress(png[offset + 4:][:int.from_bytes(png[offset - 4:offset], "big")])[1:5]
    assert pixel[0] > pixel[1] and pixel[0] > pixel[2]
    assert pixel[3] == 96


def test_missing_key_in_alternate(tmp_path, monkeypatch):
    mgr = manager(tmp_path, monkeypatch, b"wxgf", b"\x07\x08V2\x08\x07" + bytes(9))
    monkeypatch.setattr(mgr, "_resolve_aes_key", lambda: None)
    monkeypatch.setattr(mgr, "_resolve_xor_key", lambda: None)
    with pytest.raises(ImageKeyRequiredError):
        mgr.derive_image("default", "sample", "1")


def test_missing_decoder_keeps_thumbnail(tmp_path, monkeypatch):
    mgr = manager(tmp_path, monkeypatch, still(), b"GIF89a" + struct.pack("<HH", 8, 8))
    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: None)
    result = mgr.derive_image("default", "sample", "1")
    assert result["variant"] == "thumb" and "ffmpeg" in result["warning"]
    with pytest.raises(UnsupportedWXGFError, match="ffmpeg.*export_media"):
        mgr.derive_image("standard", "sample", "1")


def test_invalid_layouts_never_launch_decoder(monkeypatch):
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
    paths = []
    assert b"\n" in ALPHA
    binary = 1 << 28
    orig = os.open

    def binary_open(name, flags, *args, **kwargs):
        if str(name).endswith(".hevc"):
            assert flags & binary
            flags &= ~binary
        return orig(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "O_BINARY", binary | getattr(os, "O_BINARY", 0), raising=False)
    monkeypatch.setattr(os, "open", binary_open)

    def timeout(cmd, **opts):
        assert opts["input"] == COLOR and opts["timeout"] <= 5 and not opts.get("shell")
        assert cmd.count("-max_pixels") == 2 and "-fs" in cmd and "-frames:v" in cmd
        path = Path(cmd[cmd.index("-filter_complex") - 1])
        paths.append(path)
        assert path.read_bytes() == ALPHA
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == 0o600
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: Path("ffmpeg"))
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
        wxgf.decode_wxgf(still(alpha=ALPHA))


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
            enrich_messages(
                [msg], multimodal_index=idx, media_manager=mgr, mode="auto", ocr_backend=ocr,
                wall_clock_budget_seconds=60, per_item_timeout_seconds=30,
            )
        else:
            idx.index_images(Reader(), mgr, ocr_backend=ocr)

    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: None)
    run(auto_first)
    assert ocr.calls == 1
    run(not auto_first)
    run(auto_first)
    assert ocr.calls == 1
    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: Path("ffmpeg"))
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

    opts = dict(
        multimodal_index=MultimodalIndex(tmp_path), media_manager=mgr, mode="auto", ocr_backend=OCR(),
        wall_clock_budget_seconds=60, per_item_timeout_seconds=30,
    )
    for available in (False, False, True, True, False):
        resources[0]["exists_locally"] = available
        enrich_messages([dict(session="sample", server_id=1, type=3)], **opts)
    assert OCR.seen == ["thumb.gif", "standard.gif"]


def test_other_block_length_convention_and_failed_decoder(tmp_path, monkeypatch):
    body = len(COLOR).to_bytes(4, "big") + COLOR
    data = still()[:16] + b"\x40\x00\x20" + bytes(5) + (len(body) + 4).to_bytes(4, "big") + body + bytes(24)
    assert wxgf._parse(data) == (63, 64, COLOR, None)
    mgr = manager(tmp_path, monkeypatch, data, b"GIF89a" + struct.pack("<HH", 8, 8))
    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: Path("ffmpeg"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, b""))
    result = mgr.derive_image("default", "sample", "1")
    assert result["variant"] == "thumb" and result["fallback_from"] == "WXGF"


@pytest.mark.skipif(not wxgf.find_ffmpeg_binary(), reason="ffmpeg unavailable")
def test_unpadded_odd_canvas_and_wrong_size():
    # 63x63 YUV444 frame encoded using the same libx265 settings.
    odd = bytes.fromhex(
        "0000000140010c01ffff0408000003009e0800000300001e959809000000014201010408000003009e08000003"
        "00001e90041020eab2cacd7265734040000003004000000642000000014401c170306211200000012801af06b8"
        "91d1faff0f537fffece96ffff4d71e0af4c1c23be0"
    )
    assert wxgf.decode_wxgf(still(odd, height=63)).startswith(b"\xff\xd8")
    with pytest.raises(UnsupportedWXGFError):
        wxgf.decode_wxgf(still(width=61))


@pytest.mark.skipif(not wxgf.find_ffmpeg_binary(), reason="ffmpeg unavailable")
def test_opaque_jpeg_keeps_bt709_colors():
    # 64x64 libx265 frame of RGB (240, 120, 40), tagged as limited-range BT.709.
    frame = bytes.fromhex(
        "0000000140010c01ffff01600000030090000003000003001e959809000000014201010160000003009000000300"
        "0003001ea020810596566924caf016a020202080000003008000000c84000000014401c171a1120000012801af06"
        "b863eef4fcb88fffff523c3c87e9bc94179f053e7f"
    )
    image = wxgf.decode_wxgf(still(frame, width=64))
    raw = subprocess.run(
        [str(wxgf.find_ffmpeg_binary()), "-v", "error", "-f", "mjpeg", "-i", "pipe:0",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        input=image, capture_output=True, check=True, timeout=10,
    ).stdout
    assert len(raw) == 64 * 64 * 3
    assert all(abs(got - want) <= 3 for got, want in zip(raw[:3], (240, 120, 40)))


def test_ffmpeg_discovery(tmp_path, monkeypatch):
    candidates = [tmp_path / name for name in ("override", "shell", "brew")]
    for p in candidates:
        p.touch(mode=0o700)
    monkeypatch.setattr(wxgf, "_FFMPEG_PATHS", [candidates[2]])
    monkeypatch.setattr(shutil, "which", lambda _: str(candidates[1]))
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.setenv("CHATVAULT_FFMPEG_PATH", str(candidates[0]))
    assert wxgf.find_ffmpeg_binary() == candidates[0]
    monkeypatch.setenv("FFMPEG_PATH", str(candidates[2]))
    assert wxgf.find_ffmpeg_binary() == candidates[0]
    monkeypatch.setenv("CHATVAULT_FFMPEG_PATH", str(tmp_path / "missing"))
    assert wxgf.find_ffmpeg_binary() is None
    monkeypatch.delenv("CHATVAULT_FFMPEG_PATH")
    assert wxgf.find_ffmpeg_binary() == candidates[2]
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "missing"))
    assert wxgf.find_ffmpeg_binary() == candidates[1]
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert wxgf.find_ffmpeg_binary() == candidates[2]


@pytest.mark.parametrize("err,expected", [
    (b"Unrecognized option 'max_pixels'.", "upgrade"),
    (b"Decoder (codec hevc) not found for input stream", "upgrade"),
    (b"Invalid data found when processing input", "damaged"),
])
def test_decoder_diagnostics(monkeypatch, err, expected):
    def run(cmd, **opts):
        opts["stderr"].write(err + b" private marker")
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: Path("ffmpeg"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(UnsupportedWXGFError) as exc:
        wxgf.decode_wxgf(still())
    assert expected in str(exc.value).lower() and "private marker" not in str(exc.value)
    assert ("damaged" in str(exc.value)) == (expected == "damaged")


def test_decoder_concurrency_limit(monkeypatch):
    import concurrent.futures
    import threading

    active = peak = attempts = acquired = 0
    lock = threading.Lock()
    condition = threading.Condition(lock)
    start = threading.Barrier(6)
    release = threading.Event()

    class ObservedSlots:
        def __init__(self, inner):
            self._inner = inner

        def acquire(self, *args, **kwargs):
            nonlocal attempts, acquired
            with condition:
                attempts += 1
                condition.notify_all()
            result = self._inner.acquire(*args, **kwargs)
            if result:
                with condition:
                    acquired += 1
                    condition.notify_all()
            return result

        def release(self, *args, **kwargs):
            return self._inner.release(*args, **kwargs)

    def run(cmd, **opts):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(active, peak)
            condition.notify_all()
        release.wait(5)
        with lock:
            active -= 1
            condition.notify_all()
        return subprocess.CompletedProcess(cmd, 1)

    def decode(_):
        start.wait(3)
        with pytest.raises(UnsupportedWXGFError):
            wxgf.decode_wxgf(still())

    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: Path("ffmpeg"))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(wxgf, "_SLOTS", ObservedSlots(wxgf._SLOTS))
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(decode, i) for i in range(6)]
        try:
            with condition:
                assert condition.wait_for(
                    lambda: attempts == 6 and active == acquired, timeout=5
                ), "expected all six decoders to reach the concurrency limit"
                assert active == 3 and peak == 3
        finally:
            release.set()
        for future in futures:
            future.result(timeout=5)
    assert peak == 3


def test_indexed_result_survives_late_empty(tmp_path):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex

    idx = MultimodalIndex(tmp_path)
    key = "image_ocr:sample:1"
    assert idx.upsert_media_entry(doc_key=key, source_kind="image_ocr", session="sample", source_id="1",
                                  title="", text="visible", created_at=1, backend="test")
    MultimodalIndex(tmp_path).mark_media_processed(key, "image_ocr", "empty_ocr", ocr_source="thumb")
    assert idx.get_processed_assets([key])[key] == ("indexed", "")


def test_hd_cache_skips_probe_thread(tmp_path, monkeypatch):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.mcp import media_enrichment as enrichment

    idx = MultimodalIndex(tmp_path)
    idx.mark_media_processed("image_ocr:sample:1", "image_ocr", "empty_ocr", ocr_source="hd")
    monkeypatch.setattr(enrichment, "_run_with_timeout", lambda *a, **k: pytest.fail("redundant probe"))
    enrichment.enrich_messages([dict(session="sample", server_id=1, type=3)], mode="auto",
                               media_manager=object(), multimodal_index=idx)


@pytest.mark.parametrize("failure", ["file", "key", "broken", "alternating"])
def test_retry_unchanged_failure_once(tmp_path, monkeypatch, failure):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.mcp.media_enrichment import enrich_messages

    msg = dict(session="sample", server_id=1, type=3)

    class Reader:
        def iter_media_messages(self, **kwargs):
            return [msg]

    class Empty:
        name = "empty"

        def available(self):
            return True

        def extract_batch(self, paths):
            return {str(p): "" for p in paths}

    mgr = manager(tmp_path, monkeypatch, still(), b"GIF89a" + struct.pack("<HH", 8, 8))
    resources = mgr._resolve_message_and_resources("sample", "1")[2]
    for r in resources:
        r["exists_locally"] = failure != "file"
    calls = 0
    derive = mgr.derive_image

    def attempt(*args):
        nonlocal calls
        calls += 1
        if failure == "key" and not mgr.image_aes_key:
            raise ImageKeyRequiredError("missing")
        if failure == "broken" and calls == 1:
            raise UnsupportedWXGFError("broken")
        return derive(*args)

    monkeypatch.setattr(mgr, "derive_image", attempt)
    monkeypatch.setattr("chatvault_mcp.db.media.decode_wxgf", lambda _: b"GIF89a" + struct.pack("<HH", 64, 64))
    idx = MultimodalIndex(tmp_path)
    key = "image_ocr:sample:1"
    idx.mark_media_processed(key, "image_ocr", "empty_ocr", ocr_source="thumb" if failure == "broken" else "")

    def run(auto):
        if auto:
            enrich_messages([msg], mode="auto", media_manager=mgr, multimodal_index=idx, ocr_backend=Empty())
        else:
            idx.index_images(Reader(), mgr, ocr_backend=Empty())

    if failure == "alternating":
        def unavailable(_):
            raise UnsupportedWXGFError("no HEVC")
        monkeypatch.setattr("chatvault_mcp.db.media.decode_wxgf", unavailable)
        for i in range(6):
            monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda n=i: Path("binary") if n % 2 else None)
            run(i % 2)
        assert calls == 2
        return
    for auto in [failure == "key", False, True]:
        run(auto)
    assert calls == 1
    if failure == "file":
        resources[0]["exists_locally"] = True
    elif failure == "key":
        mgr.image_aes_key = "synthetic"
    else:
        p = resources[0]["_path"]
        os.utime(p, ns=(1, 1))
    run(True)
    run(False)
    assert calls == 2
    resources[0]["variant"] = "unexpected"
    mgr.image_ocr_source("sample", "1", "thumb")


def test_large_photo_keeps_allocation_limit(monkeypatch):
    def run(cmd, **opts):
        assert cmd[cmd.index("-max_alloc") + 1] == str(128 << 20)
        assert cmd[cmd.index("-huffman") + 1] == "default"
        assert cmd[cmd.index("-pix_fmt") + 1] == "yuvj420p"
        assert cmd[cmd.index("-q:v") + 1] == "2"
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(wxgf, "find_ffmpeg_binary", lambda: Path("ffmpeg"))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(UnsupportedWXGFError):
        wxgf.decode_wxgf(still(width=4000, height=3000))


def test_one_retry_per_generation_across_index_instances(tmp_path):
    from chatvault_mcp.db.multimodal_index import MultimodalIndex

    idx = MultimodalIndex(tmp_path)
    key = "image_ocr:sample:1"
    idx.mark_media_processed(key, "image_ocr", "empty_ocr")
    assert idx.claim_ocr_retry(key, "", "unavailable")
    assert not MultimodalIndex(tmp_path).claim_ocr_retry(key, "", "unavailable")


def test_corrupt_selected_dat_falls_back_to_readable_variant(tmp_path, monkeypatch):
    mgr = manager(tmp_path, monkeypatch, b"not-an-image", b"GIF89a" + struct.pack("<HH", 8, 8))
    result = mgr.derive_image("default", "sample", "1")
    assert result["variant"] == "thumb"
    assert "fallback_from" not in result
    assert "lower resolution" in result["warning"]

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

"""Tests for local chat media crypto (V1/V2/XOR DAT + SILK->WAV) and MediaManager."""
from __future__ import annotations

import contextlib
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import wave
import zipfile

from Crypto.Cipher import AES
try:
    import pilk
except ImportError:  # pragma: no cover - optional [media] extra
    pilk = None  # type: ignore[assignment]
import pytest

from chatvault_mcp.db import media_crypto
from chatvault_mcp.db.media import MediaManager, prepare_inline_image
from chatvault_mcp.db.media_crypto import MediaDecodeError
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table


def _make_png(width: int = 320, height: int = 240, body_size: int = 2048) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"
    payload = b"IDAT" + (b"\x42" * body_size)
    idat_chunk = struct.pack(">I", len(payload) - 4) + payload + b"\x00\x00\x00\x00"
    iend = b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"
    return b"\x89PNG\r\n\x1a\n" + ihdr_chunk + idat_chunk + iend


def _make_jpeg(width: int = 640, height: int = 480, body_size: int = 2048) -> bytes:
    # SOI + APP0 (16 bytes) + SOF0 (width x height) + body + EOI
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0\x00\x0b\x08" + struct.pack(">HH", height, width) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof0 + (b"\x55" * body_size) + b"\xff\xd9"


def _encode_v_dat(
    plain: bytes,
    magic: bytes,
    aes_key: bytes,
    aes_size: int = 1024,
    xor_size: int = 512,
    xor_key: int = 0xE5,
) -> bytes:
    head = plain[:aes_size]
    pad_len = 16 - (len(head) % 16)
    padded_head = head + bytes([pad_len]) * pad_len
    enc_head = AES.new(aes_key, AES.MODE_ECB).encrypt(padded_head)

    if xor_size > 0:
        mid = plain[aes_size : len(plain) - xor_size]
        tail = plain[len(plain) - xor_size :]
        enc_tail = bytes(b ^ xor_key for b in tail)
    else:
        mid = plain[aes_size:]
        enc_tail = b""

    header = magic + struct.pack("<II", aes_size, xor_size) + b"\x01"
    return header + enc_head + mid + enc_tail


def test_parse_image_dimensions_for_supported_formats():
    png = _make_png(800, 600, body_size=64)
    assert media_crypto.parse_image_format_and_dimensions(png) == ("PNG", 800, 600)

    jpg = _make_jpeg(1280, 720, body_size=64)
    assert media_crypto.parse_image_format_and_dimensions(jpg) == ("JPEG", 1280, 720)

    gif = b"GIF89a" + struct.pack("<HH", 120, 90) + b"\x00\x00\x00\x3b"
    assert media_crypto.parse_image_format_and_dimensions(gif) == ("GIF", 120, 90)

    bmp = b"BM" + b"\x00" * 16 + struct.pack("<ii", 64, -32) + b"\x00" * 16
    assert media_crypto.parse_image_format_and_dimensions(bmp) == ("BMP", 64, 32)


def test_decode_dat_plain_legacy_xor_v1_and_v2():
    jpg = _make_jpeg(640, 480, body_size=2048)
    decoded_plain, kind = media_crypto.decode_dat_bytes(jpg)
    assert kind == "plain"
    assert decoded_plain == jpg

    legacy_xor = bytes(b ^ 0x3A for b in jpg)
    decoded_xor, kind = media_crypto.decode_dat_bytes(legacy_xor)
    assert kind == "dat_xor"
    assert decoded_xor == jpg

    v1 = _encode_v_dat(jpg, media_crypto.V1_MAGIC, media_crypto.V1_AES_KEY, xor_key=0x4B)
    decoded_v1, kind = media_crypto.decode_dat_bytes(v1)
    assert kind == "dat_v1"
    assert decoded_v1 == jpg

    aes_key = bytes.fromhex("00112233445566778899aabbccddeeff")
    png = _make_png(400, 300, body_size=2048)
    v2 = _encode_v_dat(png, media_crypto.V2_MAGIC, aes_key, xor_key=0xE5)
    decoded_v2, kind = media_crypto.decode_dat_bytes(v2, aes_key=aes_key.hex())
    assert kind == "dat_v2"
    assert decoded_v2 == png


def test_decode_dat_v2_missing_or_wrong_key_never_leaks_secret():
    aes_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    wrong_hex = "ffffffffffffffffffffffffffffffff"
    jpg = _make_jpeg(320, 240, body_size=2048)
    v2 = _encode_v_dat(jpg, media_crypto.V2_MAGIC, bytes.fromhex(aes_hex), xor_key=0xE5)

    with pytest.raises(media_crypto.ImageKeyRequiredError) as missing_exc:
        media_crypto.decode_dat_bytes(v2)
    assert aes_hex not in str(missing_exc.value)

    with pytest.raises(media_crypto.MediaDecodeError) as wrong_exc:
        media_crypto.decode_dat_bytes(v2, aes_key=wrong_hex)
    assert wrong_hex not in str(wrong_exc.value)
    assert aes_hex not in str(wrong_exc.value)

    with pytest.raises(media_crypto.MediaDecodeError):
        media_crypto.decode_dat_bytes(media_crypto.V2_MAGIC + b"\x00\x01")


def test_parse_webp_vp8l_minimal_header_and_dat_edge_variants():
    vp8l = (
        b"RIFF"
        + struct.pack("<I", 17)
        + b"WEBPVP8L"
        + struct.pack("<I", 5)
        + b"\x2f"
        + struct.pack("<I", 15 | (9 << 14))
    )
    assert len(vp8l) == 25
    assert media_crypto.parse_image_format_and_dimensions(vp8l) == ("WEBP", 16, 10)

    # V2 with aes_size=0 needs no AES key: only the XOR tail is protected.
    png = _make_png(32, 24, body_size=64)
    xor_key = 0x33
    enc_tail = bytes(b ^ xor_key for b in png)
    header = media_crypto.V2_MAGIC + struct.pack("<II", 0, len(png)) + b"\x01"
    decoded, container = media_crypto.decode_dat_bytes(header + enc_tail)
    assert container == "dat_v2"
    assert decoded == png

    # V2 JPEG with the 8-byte metadata + MD5 trailer decodes without a configured XOR key.
    body = _make_jpeg(320, 240, body_size=2048)
    image = body + b"metadata" + hashlib.md5(body).digest()
    aes_key = b"0123456789abcdef"
    v2 = _encode_v_dat(image, media_crypto.V2_MAGIC, aes_key, aes_size=64, xor_size=512, xor_key=0x17)
    decoded, container = media_crypto.decode_dat_bytes(v2, aes_key=aes_key)
    assert container == "dat_v2"
    assert decoded == image


def test_decode_silk_to_wav_real_roundtrip_and_unavailable_error(tmp_path: Path, monkeypatch):
    with pytest.raises(media_crypto.MediaDecodeError):
        media_crypto.decode_silk_to_wav(b"not-silk", tmp_path / "bad.wav")

    if pilk is None:
        with pytest.raises(media_crypto.AudioDecoderUnavailableError):
            media_crypto.decode_silk_to_wav(b"\x02#!SILK_V3" + (b"\x00" * 64), tmp_path / "missing_pilk.wav")
        pytest.skip("pilk optional dependency not installed for SILK roundtrip")

    # Generate real Tencent SILK_V3 stream from a short 440 Hz tone
    with tempfile.TemporaryDirectory() as td:
        pcm = Path(td) / "tone.pcm"
        silk = Path(td) / "tone.silk"
        samples = [int(10000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(3200)]
        pcm.write_bytes(struct.pack("<" + "h" * len(samples), *samples))
        pilk.encode(str(pcm), str(silk), pcm_rate=16000, tencent=True)
        silk_bytes = silk.read_bytes()

    wav_out = tmp_path / "decoded" / "voice.wav"
    res = media_crypto.decode_silk_to_wav(silk_bytes, wav_out, sample_rate=16000)
    assert Path(res["wav_path"]) == wav_out
    assert wav_out.is_file()
    if sys.platform != "win32":
        assert (wav_out.stat().st_mode & 0o777) == 0o600
    assert res["sample_rate"] == 16000
    assert res["duration_ms"] >= 150
    with wave.open(str(wav_out), "rb") as w:
        assert w.getframerate() == 16000
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2

    monkeypatch.setattr(media_crypto, "pilk", None)
    with pytest.raises(media_crypto.AudioDecoderUnavailableError):
        media_crypto.decode_silk_to_wav(silk_bytes, tmp_path / "missing_pilk.wav")


def test_media_manager_end_to_end(tmp_path: Path):
    base_dir = tmp_path / "wxid_testaccount"
    db_dir = base_dir / "db_storage"
    msg_dir = db_dir / "message"
    hl_dir = db_dir / "hardlink"
    msg_dir.mkdir(parents=True)
    hl_dir.mkdir(parents=True)

    session = "wxid_alice"
    chat_md5 = hashlib.md5(session.encode("utf-8")).hexdigest()
    ym = "2026-12"
    img_dir = base_dir / "msg" / "attach" / chat_md5 / ym / "Img"
    img_dir.mkdir(parents=True)
    file_dir = base_dir / "msg" / "file" / ym
    file_dir.mkdir(parents=True)

    aes_hex = "0123456789abcdef0123456789abcdef"
    png_plain = _make_png(512, 384, body_size=2048)
    v2_bytes = _encode_v_dat(png_plain, media_crypto.V2_MAGIC, bytes.fromhex(aes_hex), xor_key=0x77)
    img_md5 = hashlib.md5(v2_bytes).hexdigest()
    dat_path = img_dir / f"{img_md5}_h.dat"
    dat_path.write_bytes(v2_bytes)

    pdf_bytes = b"%PDF-1.7\nhello world\n"
    pdf_md5 = hashlib.md5(pdf_bytes).hexdigest()
    pdf_path = file_dir / "quarterly_report.pdf"
    pdf_path.write_bytes(pdf_bytes)

    missing_md5 = "11111111111111111111111111111111"

    # Real SILK bytes for VoiceInfo (or valid header stub when optional pilk is absent)
    if pilk is not None:
        with tempfile.TemporaryDirectory() as td:
            pcm = Path(td) / "v.pcm"
            silk = Path(td) / "v.silk"
            samples = [int(8000 * math.sin(2 * math.pi * 330 * i / 16000)) for i in range(3200)]
            pcm.write_bytes(struct.pack("<" + "h" * len(samples), *samples))
            pilk.encode(str(pcm), str(silk), pcm_rate=16000, tencent=True)
            silk_bytes = silk.read_bytes()
    else:
        silk_bytes = b"\x02#!SILK_V3" + (b"\x00" * 64)

    # hardlink.db
    with contextlib.closing(sqlite3.connect(hl_dir / "hardlink.db")) as hdb, hdb:
        hdb.execute("CREATE TABLE dir2id(username TEXT PRIMARY KEY);")
        hdb.execute("INSERT INTO dir2id(rowid, username) VALUES (1, ?), (2, ?);", (chat_md5, ym))
        hdb.execute(
            "CREATE TABLE image_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT);"
        )
        hdb.execute(
            "INSERT INTO image_hardlink_info_v4 VALUES (?, ?, ?, 1, 2, 2);",
            (img_md5, dat_path.name, len(v2_bytes)),
        )
        hdb.execute(
            "CREATE TABLE file_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT);"
        )
        hdb.execute(
            "INSERT INTO file_hardlink_info_v4 VALUES (?, ?, ?, 2, 0, 1);",
            (pdf_md5, pdf_path.name, len(pdf_bytes)),
        )
        hdb.execute(
            "CREATE TABLE video_hardlink_info_v4(md5 TEXT, file_name TEXT, file_size INT, dir1 INT, dir2 INT, type INT);"
        )
        hdb.commit()

    # media_0.db
    with contextlib.closing(sqlite3.connect(msg_dir / "media_0.db")) as mdb, mdb:
        mdb.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY);")
        mdb.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?);", (session,))
        mdb.execute(
            "CREATE TABLE VoiceInfo(chat_name_id INT, create_time INT, local_id INT, svr_id INT, voice_data BLOB, data_index TEXT DEFAULT '0');"
        )
        mdb.execute(
            "INSERT INTO VoiceInfo VALUES (1, 1700000100, 2, 2002, ?, '0');",
            (silk_bytes,),
        )
        mdb.commit()

    # message_0.db
    tname = md5_table(session)
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute("CREATE TABLE TimeStamp(timestamp INT);")
        db.execute("INSERT INTO TimeStamp VALUES(1700000200);")
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);")
        db.execute("INSERT INTO Name2Id(rowid, user_name, is_session) VALUES(1, ?, 0);", (session,))
        db.execute(
            f"""
            CREATE TABLE "{tname}"(
                local_id INT, server_id INT, local_type INT, sort_seq INT,
                real_sender_id INT, create_time INT, status INT, source TEXT,
                message_content TEXT, compress_content TEXT,
                WCDB_CT_message_content INT, WCDB_CT_source INT
            );
            """
        )
        db.execute(
            f'INSERT INTO "{tname}" VALUES(1, 2001, 3, 1, 1, 1700000050, 2, "", ?, NULL, 0, 0);',
            (f'<msg><img md5="{img_md5}" length="{len(v2_bytes)}" /></msg>',),
        )
        db.execute(
            f'INSERT INTO "{tname}" VALUES(2, 2002, 34, 2, 1, 1700000100, 2, "", ?, NULL, 0, 0);',
            ('<msg><voicemsg voicelength="200" length="348" /></msg>',),
        )
        db.execute(
            f'INSERT INTO "{tname}" VALUES(3, 2003, 49, 3, 1, 1700000150, 2, "", ?, NULL, 0, 0);',
            (
                f'<msg><appmsg><title>quarterly_report.pdf</title><type>6</type>'
                f'<appattach><totallen>{len(pdf_bytes)}</totallen><fileext>pdf</fileext></appattach>'
                f'<md5>{pdf_md5}</md5></appmsg></msg>',
            ),
        )
        # Missing original image (old timestamp -> expired risk hint)
        db.execute(
            f'INSERT INTO "{tname}" VALUES(4, 2004, 3, 4, 1, 1600000000, 2, "", ?, NULL, 0, 0);',
            (f'<msg><img md5="{missing_md5}" length="12345" /></msg>',),
        )
        # Non-file link share (type 5) should NOT appear in media_inbox
        db.execute(
            f'INSERT INTO "{tname}" VALUES(5, 2005, 49, 5, 1, 1700000180, 2, "", ?, NULL, 0, 0);',
            ('<msg><appmsg><title>Article</title><type>5</type><url>https://example.com</url></appmsg></msg>',),
        )
        db.commit()

    reader = HistoryReader(db_dir)
    mgr = MediaManager(
        reader=reader,
        wechat_base_dir=base_dir,
        media_export_dir=tmp_path / "exports",
        decoded_image_dir=tmp_path / "decoded_imgs",
        audio_export_dir=tmp_path / "decoded_wavs",
        image_aes_key=aes_hex,
    )

    # 1. media_status
    st_img = mgr.media_status(session, "2001")
    assert st_img["media_bytes_available"] is True
    assert st_img["encrypted_container"] == "dat_v2"
    assert st_img["acquisition_plan"] == {"type": "local_cache", "verified": True}

    st_voice = mgr.media_status(session, "2002")
    assert st_voice["media_bytes_available"] is True
    assert st_voice["encrypted_container"] == "silk_v3"
    assert st_voice["acquisition_plan"] == {"type": "local_db", "verified": True}

    st_missing = mgr.media_status(session, "2004")
    assert st_missing["media_bytes_available"] is False
    assert st_missing["acquisition_plan"] == {"type": "remote_download_required", "verified": False}

    # 2. media_inbox & media_retention
    inbox = mgr.media_inbox(session=session)
    assert inbox["total"] == 1
    assert inbox["items"][0]["server_id"] == "2004"

    ret = mgr.media_retention(session=session, retention_seconds=604800)
    assert ret["total"] == 1
    assert ret["expired"] == 1
    assert ret["items"][0]["risk_hint"] == "expired"

    # 3. export_media (preserves exact bytes & extension, 0600 perms)
    exported = mgr.export_media("default", session, "2003")
    exp_path = Path(exported["exported_path"])
    assert exp_path.is_file()
    assert exp_path.suffix == ".pdf"
    assert exp_path.read_bytes() == pdf_bytes
    if sys.platform != "win32":
        assert (exp_path.stat().st_mode & 0o777) == 0o600
    assert exported["sha256"] == hashlib.sha256(pdf_bytes).hexdigest()

    # 4. derive_image (decodes V2 DAT -> PNG, leaves source DAT untouched)
    derived_img = mgr.derive_image("default", session, "2001")
    img_out = Path(derived_img["image_path"])
    assert derived_img["format"] == "PNG"
    assert derived_img["width"] == 512
    assert derived_img["height"] == 384
    assert derived_img["source_container"] == "dat_v2"
    assert img_out.read_bytes() == png_plain
    if sys.platform != "win32":
        assert (img_out.stat().st_mode & 0o777) == 0o600
    assert dat_path.read_bytes() == v2_bytes  # untouched

    # A simulated cache change is observable without a download or client session.
    # Availability and variant are separate signals. Neither proves remote origin.
    hidden = tmp_path / "held-image"
    dat_path.rename(hidden)
    unavailable = mgr.media_status(session, "2001")
    assert not unavailable["media_bytes_available"]
    assert not mgr.media_status("wxid_bob", "2001")["found_message"]
    hidden.rename(dat_path)
    restored = mgr.media_status(session, "2001")
    assert restored["media_bytes_available"]
    assert restored["resources"][0]["variant"] == "hd"
    assert restored["resources"][0]["size"] == len(v2_bytes)

    # 5. derive_audio (decodes SILK -> WAV, 0600 perms; or cleanly reports unavailable without pilk)
    if pilk is not None:
        derived_wav = mgr.derive_audio("default", session, "2002")
        wav_out = Path(derived_wav["wav_path"])
        assert wav_out.is_file()
        if sys.platform != "win32":
            assert (wav_out.stat().st_mode & 0o777) == 0o600
        assert derived_wav["sample_rate"] == 16000
        assert derived_wav["duration_ms"] >= 150
    else:
        with pytest.raises(media_crypto.AudioDecoderUnavailableError):
            mgr.derive_audio("default", session, "2002")


def test_mcp_image_and_audio_derive_on_demand_ocr_and_transcribe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wechat_core_image_derive(ocr=True) and wechat_core_audio_derive(transcribe=True) inspect on demand while respecting PrivacyPolicy."""
    from chatvault_mcp.db.multimodal_index import NullOCRBackend, NullTranscriber
    from chatvault_mcp.mcp.server import create_mcp_server

    img_file = tmp_path / "decoded.png"
    img_file.write_bytes(_make_png(200, 100))
    wav_file = tmp_path / "decoded.wav"
    with wave.open(str(wav_file), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)

    class _FakeMediaMgr:
        def derive_image(self, resource_id: str, session: str, source_server_id: str):
            return {
                "schema": "wechat.core.media.image-derivation.v1",
                "image_path": str(img_file),
                "format": "PNG",
                "width": 200,
                "height": 100,
                "source_container": "dat_v2",
                "resource_id": resource_id,
            }

        def derive_audio(self, resource_id: str, session: str, source_server_id: str):
            return {
                "schema": "wechat.core.media.audio-derivation.v1",
                "wav_path": str(wav_file),
                "codec": "silk_v3",
                "sample_rate": 16000,
                "duration_ms": 100,
                "resource_id": resource_id,
            }

    class _MinReader:
        shards = None
        contact_db = None
        session_db = None
        db_dir = None

        def list_chats(self, limit=100, offset=0):
            return [{"username": "wxid_alice01", "display_name": "Alice"}]

    monkeypatch.delenv("WECHAT_EXCLUDED_CONTACTS", raising=False)
    server = create_mcp_server(reader=_MinReader(), media_manager=_FakeMediaMgr(), core_only=True)

    # Default behavior unchanged (no OCR/STT invoked)
    base_img = server.call_tool_sync(
        "wechat_core_image_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "1"},
    )
    assert "ocr_text" not in base_img
    base_aud = server.call_tool_sync(
        "wechat_core_audio_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "2"},
    )
    assert "transcript" not in base_aud

    class _FakeOCR:
        name = "vision"

        def available(self) -> bool:
            return True

        def extract_batch(self, image_paths):
            return {str(Path(p)): "Invoice #42 Total $100" for p in image_paths}

    class _FakeTranscriber:
        name = "whisper_cli"

        def available(self) -> bool:
            return True

        def transcribe(self, wav_path: Path) -> str:
            assert wav_path == wav_file
            return "Meet at 3pm tomorrow"

    monkeypatch.setattr("chatvault_mcp.db.multimodal_index.select_ocr_backend", lambda *_a, **_k: _FakeOCR())
    monkeypatch.setattr(
        "chatvault_mcp.db.multimodal_index.select_transcriber", lambda **_k: _FakeTranscriber()
    )

    ocr_res = server.call_tool_sync(
        "wechat_core_image_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "1", "ocr": True},
    )
    assert ocr_res["ocr_backend"] == "vision"
    assert ocr_res["ocr_available"] is True
    assert ocr_res["ocr_text"] == "Invoice #42 Total $100"

    stt_res = server.call_tool_sync(
        "wechat_core_audio_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "2", "transcribe": True},
    )
    assert stt_res["transcriber"] == "whisper_cli"
    assert stt_res["transcriber_available"] is True
    assert stt_res["transcript"] == "Meet at 3pm tomorrow"

    # Unavailable backends report cleanly without crashing
    monkeypatch.setattr(
        "chatvault_mcp.db.multimodal_index.select_ocr_backend", lambda *_a, **_k: NullOCRBackend()
    )
    monkeypatch.setattr(
        "chatvault_mcp.db.multimodal_index.select_transcriber",
        lambda **_k: NullTranscriber("missing model"),
    )
    ocr_unavail = server.call_tool_sync(
        "wechat_core_image_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "1", "ocr": True},
    )
    assert ocr_unavail["ocr_available"] is False and ocr_unavail["ocr_text"] == ""
    assert "No local OCR backend" in ocr_unavail["ocr_reason"]
    stt_unavail = server.call_tool_sync(
        "wechat_core_audio_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "2", "transcribe": True},
    )
    assert stt_unavail["transcriber_available"] is False
    assert stt_unavail["transcriber_reason"] == "missing model"

    # PrivacyPolicy blocks excluded sessions before invoking OCR or transcriber
    monkeypatch.setenv("WECHAT_EXCLUDED_CONTACTS", "wxid_alice01")
    blocked_img = server.call_tool_sync(
        "wechat_core_image_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "1", "ocr": True},
    )
    assert blocked_img["error_type"] == "PrivacyPolicyExcluded"
    assert blocked_img["details"]["excluded"] is True
    blocked_aud = server.call_tool_sync(
        "wechat_core_audio_derive",
        {"resource_id": "default", "session": "wxid_alice01", "source_server_id": "2", "transcribe": True},
    )
    assert blocked_aud["error_type"] == "PrivacyPolicyExcluded"
    assert blocked_aud["details"]["excluded"] is True


def test_media_manager_file_fallback_and_prepare_inline_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MediaManager resolves msg/file/ attachments safely, extracts text, and prepares inline MCP images."""
    account_dir = tmp_path / "xwechat_files" / "wxid_file_user"
    db_dir = account_dir / "db_storage"
    msg_dir = db_dir / "message"
    msg_dir.mkdir(parents=True)

    file_dir = account_dir / "msg" / "file" / "2026-12"
    file_dir.mkdir(parents=True)
    docx_path = file_dir / "ArchitectureSpec.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/word/2006/main">'
            "<w:body><w:p><w:r><w:t>Hybrid search design doc</w:t></w:r></w:p></w:body></w:document>",
        )

    session = "wxid_colleague01"
    table = md5_table(session)
    with contextlib.closing(sqlite3.connect(msg_dir / "message_0.db")) as db, db:
        db.execute(
            "CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT);"
        )
        db.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (session,))
        db.execute(
            f"""
            CREATE TABLE "{table}" (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                sort_seq INTEGER,
                real_sender_id INTEGER,
                create_time INTEGER,
                status INTEGER,
                upload_status INTEGER,
                download_status INTEGER,
                server_seq INTEGER,
                origin_source INTEGER,
                source TEXT,
                message_content TEXT,
                compress_content BLOB,
                WCDB_CT_message_content INTEGER DEFAULT 0
            );
            """
        )
        xml_msg = (
            "<msg><appmsg><title>ArchitectureSpec.docx</title><type>6</type>"
            f"<appattach><totallen>{docx_path.stat().st_size}</totallen><fileext>docx</fileext>"
            f"<md5>{hashlib.md5(docx_path.read_bytes()).hexdigest()}</md5></appattach></appmsg></msg>"
        )
        db.execute(
            f'INSERT INTO "{table}" (local_id, server_id, local_type, sort_seq, real_sender_id, create_time, message_content) '
            "VALUES (1, 3003, 49, 1, 1, 1796700000, ?)",
            (xml_msg,),
        )
        db.commit()

    reader = HistoryReader(db_dir)
    mgr = MediaManager(
        reader=reader,
        wechat_base_dir=account_dir,
        media_export_dir=tmp_path / "export",
        decoded_image_dir=tmp_path / "decoded_img",
    )
    try:
        st = mgr.media_status(session, "3003")
        assert st["found_message"] is True
        assert st["media_type"] == "file"
        assert st["media_bytes_available"] is True
        assert st["resources"][0]["file_name"] == "ArchitectureSpec.docx"

        extracted = mgr.extract_file_text("default", session, "3003")
        assert extracted["status"] == "ok"
        assert "Hybrid search design doc" in extracted["text"]
    finally:
        reader.shards.close()

    # prepare_inline_image returns small PNG directly and rejects WXGF / oversized non-resizable
    small_png = tmp_path / "small.png"
    small_png.write_bytes(_make_png(320, 240))
    payload, mime, w, h, resized = prepare_inline_image(small_png, max_dimension=1280)
    assert mime == "image/png"
    assert (w, h) == (320, 240)
    assert resized is False

    wxgf_file = tmp_path / "bad.wxgf"
    wxgf_file.write_bytes(b"wxgf" + b"\x00" * 64)
    with pytest.raises(MediaDecodeError):
        prepare_inline_image(wxgf_file)

    if sys.platform == "darwin" and Path("/usr/bin/sips").is_file():
        large_png = tmp_path / "large.png"
        large_png.write_bytes(_make_png(2400, 1600))
        out_jpg_bytes = _make_jpeg(640, 427)

        def _fake_sips(cmd, **_kw):
            Path(cmd[-1]).write_bytes(out_jpg_bytes)
            return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr("chatvault_mcp.db.media.subprocess.run", _fake_sips)
        r_bytes, r_mime, r_w, r_h, r_resized = prepare_inline_image(large_png, max_dimension=640)
        assert r_mime == "image/jpeg"
        assert (r_w, r_h) == (640, 427)
        assert r_resized is True
        assert r_bytes == out_jpg_bytes


def test_prepare_inline_image_non_macos_pillow_fallback_and_degradation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On non-macOS, prepare_inline_image uses optional Pillow fallback and degrades safely without it."""
    import asyncio
    import builtins
    import json
    import types

    from mcp.types import ImageContent, TextContent

    from chatvault_mcp.mcp.server import create_mcp_server

    monkeypatch.setattr(sys, "platform", "win32")

    # 1. Oversized image on Windows with Pillow available -> resized JPEG returned
    oversized_png = tmp_path / "oversized.png"
    oversized_png.write_bytes(_make_png(2400, 1600, body_size=600_000))
    resized_jpg = _make_jpeg(640, 427, body_size=4096)

    class _FakePILImageObj:
        mode = "RGBA"
        info: dict = {}

        def __init__(self, size=(2400, 1600)):
            self.size = size

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def convert(self, mode):
            img = _FakePILImageObj(self.size)
            img.mode = mode
            return img

        def split(self):
            return (self, self, self, self)

        def paste(self, _im, mask=None):
            return None

        def copy(self):
            img = _FakePILImageObj(self.size)
            img.mode = self.mode
            return img

        def thumbnail(self, max_size, _resample=None):
            tw, th = max_size
            self.size = (min(self.size[0], tw), min(self.size[1], int(th * 427 / 640)))

        def save(self, buf, format="JPEG", quality=82, optimize=True):
            buf.write(resized_jpg)

    fake_image_mod = types.ModuleType("PIL.Image")
    fake_image_mod.open = lambda _bio: _FakePILImageObj()
    fake_image_mod.new = lambda mode, size, _color: _FakePILImageObj(size)
    fake_image_mod.Resampling = types.SimpleNamespace(LANCZOS=1)

    fake_imageops_mod = types.ModuleType("PIL.ImageOps")
    fake_imageops_mod.exif_transpose = lambda img: img

    fake_pil_pkg = types.ModuleType("PIL")
    fake_pil_pkg.Image = fake_image_mod
    fake_pil_pkg.ImageOps = fake_imageops_mod

    monkeypatch.setitem(sys.modules, "PIL", fake_pil_pkg)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_mod)
    monkeypatch.setitem(sys.modules, "PIL.ImageOps", fake_imageops_mod)

    out_bytes, out_mime, out_w, out_h, resized = prepare_inline_image(
        oversized_png, max_dimension=640, max_bytes=100_000
    )
    assert out_bytes == resized_jpg
    assert out_mime == "image/jpeg"
    assert (out_w, out_h) == (640, 427)
    assert resized is True

    # 2. Simulate neither sips nor Pillow available on Windows
    real_import = builtins.__import__

    def _no_pil_import(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("No module named 'PIL'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "PIL", raising=False)
    monkeypatch.delitem(sys.modules, "PIL.Image", raising=False)
    monkeypatch.delitem(sys.modules, "PIL.ImageOps", raising=False)
    monkeypatch.setattr(builtins, "__import__", _no_pil_import)

    # Small-byte PNG with large declared dimensions falls back to raw unresized payload
    small_byte_large_dim = tmp_path / "small_bytes_large_dim.png"
    small_byte_large_dim.write_bytes(_make_png(2400, 1600, body_size=1024))
    raw_b, raw_m, raw_w, raw_h, raw_resized = prepare_inline_image(
        small_byte_large_dim, max_dimension=640, max_bytes=100_000
    )
    assert raw_m == "image/png"
    assert (raw_w, raw_h) == (2400, 1600)
    assert raw_resized is False
    assert raw_b == small_byte_large_dim.read_bytes()

    # Oversized bytes without Pillow raises MediaDecodeError in prepare_inline_image
    with pytest.raises(MediaDecodeError, match="Pillow"):
        prepare_inline_image(oversized_png, max_dimension=640, max_bytes=100_000)

    # 3. MCP wechat_core_image_derive(return_image=True) degrades cleanly to TextContent metadata without crashing
    huge_png = tmp_path / "huge_unresizable.png"
    huge_png.write_bytes(_make_png(2400, 1600, body_size=1_200_000))

    class _FakeMediaMgr:
        def derive_image(self, resource_id: str, session: str, source_server_id: str):
            return {
                "schema": "wechat.core.media.image-derivation.v1",
                "image_path": str(huge_png),
                "format": "PNG",
                "width": 2400,
                "height": 1600,
                "source_container": "dat_v2",
                "resource_id": resource_id,
            }

    class _MinReader:
        shards = None
        contact_db = None
        session_db = None
        db_dir = None

        def list_chats(self, limit=100, offset=0):
            return [{"username": "wxid_alice01", "display_name": "Alice"}]

    monkeypatch.delenv("WECHAT_EXCLUDED_CONTACTS", raising=False)
    server = create_mcp_server(reader=_MinReader(), media_manager=_FakeMediaMgr(), core_only=True)

    async def _call_degraded() -> None:
        res_list = await server.call_tool(
            "wechat_core_image_derive",
            {
                "resource_id": "default",
                "session": "wxid_alice01",
                "source_server_id": "99",
                "return_image": True,
                "max_dimension": 640,
            },
        )
        assert len(res_list) == 1
        assert isinstance(res_list[0], TextContent)
        assert not any(isinstance(item, ImageContent) for item in res_list)
        meta = json.loads(res_list[0].text)
        assert meta["image_path"] == str(huge_png)
        assert meta["width"] == 2400
        assert meta["inline_image"]["included"] is False
        assert "Pillow" in meta["inline_image"]["reason"]

    asyncio.run(_call_degraded())



def test_packed_media_wire_format():
    from chatvault_mcp.db.media import _packed_media_id

    token = b"A" * 32
    image = b'\x1a\x22\x22\x20' + token
    video = b'\x22\x22\x42\x20' + token
    assert _packed_media_id(b"\x08\x81\x01" + image + b"\x58\x00", "image") == "a" * 32
    assert _packed_media_id(video, "video") == "a" * 32
    for bad in (
        None, b"", token, video, image[:-1], image + b"\x80", image + image, image + b"\x09",
        b"\x1a\x21\x22\x1f" + token[:-1], image[:-1] + b"g", b"\x1a\x22\x12\x20" + token,
        b"\x80" * 12 + image, image + b"\x00\x00", b"\x1a\x44" + image[2:] * 2,
    ):
        assert _packed_media_id(bad, "image") == ""


@pytest.mark.parametrize("xml,packed", [
    ("a", "b"), ("", "b"), ("b", "b"), ("b", None), ("b", ""),
])
def test_packed_image_selection(tmp_path, xml, packed):
    import datetime

    session = "sample-chat"
    ts = 1700000050
    month = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m")
    stem = "b" * 32
    table = md5_table(session)
    folder = tmp_path / "message"
    folder.mkdir()
    schema = f"""CREATE TABLE "{table}"(
        local_id INTEGER PRIMARY KEY, server_id INT, local_type INT, sort_seq INT, real_sender_id INT,
        create_time INT, status INT, source TEXT, message_content TEXT, compress_content TEXT,
        WCDB_CT_message_content INT, WCDB_CT_source INT)"""
    # A legacy shard for the same chat must not hide the new shard's optional column.
    if xml == "a":
        with contextlib.closing(sqlite3.connect(folder / "message_0.db")) as legacy, legacy:
            legacy.execute(schema)
    with contextlib.closing(sqlite3.connect(folder / "message_3.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)")
        db.execute(schema)
        db.execute(f'INSERT INTO "{table}" VALUES(1, 21, 3, 1, 1, ?, 2, NULL, ?, NULL, 0, 0)',
                   (ts, f'<msg><img md5="{xml * 32}" hdlength="{len(_make_png())}"/></msg>'))
        if packed is not None:
            db.execute(f'ALTER TABLE "{table}" ADD COLUMN packed_info_data BLOB')
            blob = b"\x1a\x22\x22\x20" + stem.encode() if packed else b"\x1a\xff"
            db.execute(f'UPDATE "{table}" SET packed_info_data=?', (blob,))

    root = tmp_path / "msg" / "attach"
    other = root / hashlib.md5(b"other").hexdigest() / month / "Img"
    other.mkdir(parents=True)
    outside = other / (stem + "_t.dat")
    outside.write_bytes(_make_jpeg())
    if xml == "a":
        # A global checksum match must not supply another chat's image.
        (tmp_path / "hardlink").mkdir()
        with contextlib.closing(sqlite3.connect(tmp_path / "hardlink" / "hardlink.db")) as db, db:
            db.execute("CREATE TABLE dir2id(username TEXT)")
            db.executemany("INSERT INTO dir2id VALUES(?)", [(other.parents[1].name,), (month,)])
            db.execute("CREATE TABLE image_hardlink_info_v4(md5, file_name, file_size, dir1, dir2, type)")
            db.execute("INSERT INTO image_hardlink_info_v4 VALUES(?, ?, ?, 1, 2, 2)",
                       ("c" * 32, outside.name, outside.stat().st_size))
            db.execute("INSERT INTO image_hardlink_info_v4 VALUES(?, ?, ?, 1, 2, 2)",
                       (xml * 32, outside.name, outside.stat().st_size))
    img = root / hashlib.md5(session.encode()).hexdigest() / month / "Img"
    img.mkdir(parents=True)
    thumb = img / outside.name
    with HistoryReader(tmp_path) as reader:
        mgr = MediaManager(reader, tmp_path, tmp_path / "exports", tmp_path / "decoded")
        thumb.symlink_to(outside)
        if xml == "a":
            assert mgr.local_blob(session, "21")[0] == _make_jpeg()
            other_msg = reader.get_message_by_server_id(session, "21")
            assert not mgr._attachment_candidates(session, other_msg, mgr.parse_media_reference(
                {"type": 3, "content": '<msg><img md5="' + "e" * 32 + '"/></msg>'}
            ))
        else:
            assert not mgr.media_status(session, "21")["media_bytes_available"]
        assert reader.media_packed_info(session, {"shard": "shard_3"}) is None
        thumb.unlink()
        thumb.write_bytes(_make_png(64, 64))
        if xml == "a":
            (img / ("a" * 32 + "_t.dat")).write_bytes(_make_jpeg())
        assert mgr.local_blob(session, "21")[0] == _make_png(64, 64)
        assert mgr.media_inbox(session)["total"] == 1
        (img / (stem + "_h.dat")).write_bytes(_make_png())
        assert mgr.media_inbox(session)["total"] == 0
        assert mgr.local_blob(session, "21", "original")[0] == _make_png()
        status = mgr.media_status(session, "21")
        assert [r["variant"] for r in status["resources"]] == ["hd", "thumb"]
        exported = mgr.export_media(status["resources"][0]["resource_id"], session, "21")
        derived = mgr.derive_image("default", session, "21")
        assert Path(exported["exported_path"]).read_bytes() == _make_png()
        assert derived["format"] == "PNG"
        if packed:
            assert stem not in repr((status, exported, derived))
        assert "packed_info_data" not in reader.get_message_by_server_id(session, "21")
        assert "packed_info_data" not in reader.iter_media_messages(session)[0]


def test_packed_video_requires_checksum_and_length(tmp_path):
    import datetime

    stem = "d" * 32
    ts = 1700000050
    data = b"synthetic video"
    digest = hashlib.md5(data).hexdigest()
    path = tmp_path / "msg" / "video" / datetime.datetime.fromtimestamp(ts).strftime("%Y-%m") / (stem + ".mp4")
    path.parent.mkdir(parents=True)

    class Reader:
        length = len(data)
        raw_length = len(data) + 1

        def get_message_by_server_id(self, session, sid):
            xml = (f'<msg><videomsg md5="{digest.upper()}" length="{self.length}" '
                   f'rawmd5="{"f" * 32}" rawlength="{self.raw_length}"/></msg>')
            return {"type": 43, "content": xml, "create_time": ts}

        def media_packed_info(self, session, msg):
            return b"\x22\x22\x42\x20" + stem.encode()

    mgr = MediaManager(Reader(), tmp_path)
    for wrong in (data[:-1], data[::-1]):
        path.write_bytes(wrong)
        assert not mgr.media_status("sample", "1")["media_bytes_available"]
    path.write_bytes(data)
    assert mgr.local_blob("sample", "1")[0] == data
    assert stem not in repr(mgr.media_status("sample", "1"))
    mgr.reader.length = len(data) + 1
    mgr.reader.raw_length = len(data)
    assert not mgr.media_status("sample", "1")["media_bytes_available"]
    path.write_bytes(data + b"x")
    assert not mgr.media_status("sample", "1")["media_bytes_available"]


def test_packed_info_qualified_main_shard(tmp_path):
    table = md5_table("sample")
    folder = tmp_path / "message"
    folder.mkdir()
    for i in (0, 1):
        with contextlib.closing(sqlite3.connect(folder / f"message_{i}.db")) as db, db:
            db.execute(f'CREATE TABLE "{table}"(local_id, server_id, create_time, local_type)')
            db.execute(f'INSERT INTO "{table}" VALUES(1, 10, 20, 3)')
            if not i:
                db.execute(f'ALTER TABLE "{table}" ADD COLUMN packed_info_data BLOB')
                db.execute(f'UPDATE "{table}" SET packed_info_data=?', (b"sample",))
    with HistoryReader(tmp_path) as reader:
        assert reader.shards.table_exists(table)
        msg = dict(local_id=1, server_id=10, create_time=20, type=3, shard="main")
        assert reader.media_packed_info("sample", msg) == b"sample"
        assert reader.media_packed_info("sample", dict(msg, shard="shard_1")) is None


@pytest.mark.parametrize("day,adjacent", [(1, "2026-05"), (30, "2026-07")])
def test_wxgf_retry_and_month_boundary(tmp_path, day, adjacent):
    import datetime
    from chatvault_mcp.db.multimodal_index import MultimodalIndex
    from chatvault_mcp.mcp.media_enrichment import enrich_messages
    from chatvault_mcp.reports.obsidian_sync import sync_obsidian_vault

    ts = int(datetime.datetime(2026, 6, day, 12).timestamp())
    msg = dict(session="sample", server_id=22, type=3, create_time=ts, content="<msg><img/></msg>")
    stem = "a" * 32

    class Reader:
        def get_message_by_server_id(self, *args):
            return msg

        def media_packed_info(self, *args):
            return b"\x1a\x22\x22\x20" + stem.encode()

        def iter_media_messages(self, **kwargs):
            return [msg]

    class OCR:
        name = "test"

        def available(self):
            return True

        def extract_batch(self, paths):
            return {str(p): "readable" for p in paths}

    reader = Reader()
    mgr = MediaManager(reader, tmp_path, tmp_path / "export", tmp_path / "derived")
    root = tmp_path / "msg" / "attach" / hashlib.md5(b"sample").hexdigest()
    alt = root / adjacent / "Img"
    alt.mkdir(parents=True)
    (alt / (stem + ".dat")).write_bytes(_make_png())
    assert mgr.derive_image("default", "sample", "22")["format"] == "PNG"
    assert mgr._query_hardlink_candidates("image", [stem], "sample", ts)[0]["variant"] == "standard"
    exact = root / "2026-06" / "Img"
    exact.mkdir(parents=True)
    wxgf = b"wxgf" + bytes(100)
    (exact / (stem + ".dat")).write_bytes(wxgf)
    with pytest.raises(MediaDecodeError, match="WXGF.*export_media"):
        mgr.derive_image("default", "sample", "22")
    assert Path(mgr.export_media("default", "sample", "22")["exported_path"]).read_bytes() == wxgf
    idx = MultimodalIndex(tmp_path)
    assert idx.index_images(reader, mgr, ocr_backend=OCR())["skipped_unavailable"] == 1
    opts = dict(multimodal_index=idx, media_manager=mgr, mode="auto", ocr_backend=OCR())
    assert enrich_messages([msg], **opts)[0][0]["media_enrichment"]["status"] == "unavailable_local"

    def sync():
        return sync_obsidian_vault({"sample": [msg]}, tmp_path / "vault", with_media=True, media_manager=mgr)

    note = Path(sync()["files"][0]["path"])
    assert "attachments/" not in note.read_text()
    assert not sync()["changed"]
    (exact / (stem + "_h.dat")).write_bytes(wxgf)
    (exact / (stem + ".dat")).write_bytes(b"invalid")
    (alt / (stem + "_t.dat")).write_bytes(_make_jpeg())
    for rid in ("", "default", "primary"):
        derived = mgr.derive_image(rid, "sample", "22")
        assert derived["variant"] == "thumb" and derived["fallback_from"] == "WXGF"
        assert "lower resolution" in derived["warning"]
    with pytest.raises(MediaDecodeError, match="WXGF"):
        mgr.derive_image("hd", "sample", "22")
    assert sync()["new_message_count"] == 0
    assert note.read_text().count("attachments/") == 1
    assert not sync()["changed"]
    assert enrich_messages([msg], **opts)[0][0]["media_text"]["text"] == "readable"


def test_padded_file_recovers_renamed_copy_only_by_digest(tmp_path):
    payload = b"verified"
    digest = hashlib.md5(payload).hexdigest()
    folder = tmp_path / "msg/file/2024-02"
    folder.mkdir(parents=True)
    (folder / "report.txt").write_bytes(payload[::-1])

    class Reader:
        def get_message_by_server_id(self, session, sid):
            xml = (f"<msg><appmsg><type>6</type><title>report.txt</title><appattach>"
                   f"<totallen>8</totallen><md5>{digest}</md5></appattach>"
                   "<note>&#x01;</note></appmsg></msg>\x00\x00")
            return {"type": 49, "content": xml}

    mgr = MediaManager(Reader(), tmp_path)
    assert mgr.media_status("sample", "1")["media_type"] == "file"
    assert not mgr.media_status("sample", "1")["media_bytes_available"]
    other = folder / "another.txt"
    other.write_bytes(payload)
    assert mgr.local_blob("sample", "1")[0] == payload
    selected = mgr._resolve_message_and_resources("sample", "1")[2][0]
    other.write_bytes(payload[::-1])
    with pytest.raises(MediaDecodeError, match="checksum"):
        mgr._read_resource_bytes(selected)


def test_video_without_checksum_needs_unique_resource_record(tmp_path, monkeypatch):
    import datetime

    monkeypatch.setattr(hashlib, "md5", lambda *args: pytest.fail("Unexpected indexed video hash"))
    stem = "d" * 32
    ts = 1700000050
    path = tmp_path / "msg/video" / datetime.datetime.fromtimestamp(ts).strftime("%Y-%m") / (stem + ".mp4")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"video")

    class Reader:
        db_dir = tmp_path

        def get_message_by_server_id(self, session, sid):
            return {"type": 43, "content": '<msg><videomsg rawlength="8" length="5"/></msg>',
                    "server_id": sid, "local_id": 2, "create_time": str(ts)}

        def media_packed_info(self, session, msg):
            return b"\x22\x22\x42\x20" + stem.encode()

    mgr = MediaManager(Reader(), tmp_path)
    (tmp_path / "message").mkdir()
    with contextlib.closing(sqlite3.connect(tmp_path / "message/message_resource.db")) as db:
        db.execute("CREATE TABLE ChatName2Id(user_name)")
        db.execute("INSERT INTO ChatName2Id VALUES('sample')")
        db.execute("CREATE TABLE MessageResourceInfo(message_id, chat_id, message_svr_id, message_local_id, "
                   "message_create_time, message_local_type, packed_info)")
        db.execute("CREATE TABLE MessageResourceDetail(message_id, type, size, status)")
        db.execute("INSERT INTO MessageResourceInfo VALUES(3,1,1,2,?,43,?)",
                   (ts, b"\x12\x22\x0a\x20" + stem.encode()))
        db.execute("INSERT INTO MessageResourceDetail VALUES(3,131074,5,1)")
        db.commit()
        assert not mgr.media_status("other", "1")["media_bytes_available"]
        assert mgr.local_blob("sample", "1")[0] == b"video"
        db.execute("UPDATE MessageResourceDetail SET status=0")
        db.commit()
        assert not mgr.media_status("sample", "1")["media_bytes_available"]
        db.execute("UPDATE MessageResourceDetail SET status=1")
        db.execute("INSERT INTO MessageResourceDetail VALUES(3,131074,5,1)")
        db.commit()
        assert not mgr.media_status("sample", "1")["media_bytes_available"]


def test_wrapped_opus_derivation_preserves_source(tmp_path, monkeypatch):
    raw = b"#!OPUS_RAW_V1\x02\x01\x00\x03\x00\xf8\xff\xfe"
    (tmp_path / "message").mkdir()
    with contextlib.closing(sqlite3.connect(tmp_path / "message/media_2.db")) as db, db:
        db.execute("CREATE TABLE Name2Id(user_name)")
        db.execute("INSERT INTO Name2Id VALUES('sample')")
        db.execute("CREATE TABLE VoiceInfo(chat_name_id, svr_id, local_id, create_time, data_index TEXT, voice_data)")
        db.execute("INSERT INTO VoiceInfo VALUES(1,1,2,3,'0',?)", (raw,))

    class Reader:
        db_dir = tmp_path

        def get_message_by_server_id(self, session, sid):
            return {"type": 34, "server_id": sid, "local_id": 2, "create_time": 3}

    mgr = MediaManager(Reader(), audio_export_dir=tmp_path / "output")
    assert mgr.media_status("sample", "1")["primary_variant"] == "opus"
    assert mgr.local_blob("sample", "1")[0] == raw

    def decode(data, path, sample_rate):
        assert data == raw
        path.write_bytes(b"wav")
        return {"sha256": hashlib.sha256(b"wav").hexdigest()}

    monkeypatch.setattr("chatvault_mcp.db.media.decode_audio_to_wav", decode)
    mgr.derive_audio("default", "sample", "1")


@pytest.mark.parametrize("case", ["unique", "wrong_size", "duplicate", "no_size", "bad_digest", "old_month"])
def test_file_without_md5_requires_unique_name_and_exact_size(tmp_path, case):
    import datetime

    ts = int(datetime.datetime(2025, 1, 31, 12).timestamp())
    folder = tmp_path / ("msg/file/2024-01" if case == "old_month" else "msg/file/2025-01")
    folder.mkdir(parents=True)
    (folder / "report.txt").write_bytes(b"hello")
    if case == "duplicate":
        other = folder.parent / "2025-02"
        other.mkdir()
        (other / "report.txt").write_bytes(b"other size")
    length = 6 if case == "wrong_size" else 5
    size = "" if case == "no_size" else f"<totallen>{length}</totallen>"
    digest = "<md5>invalid</md5>" if case == "bad_digest" else ""

    class Reader:
        def get_message_by_server_id(self, session, sid):
            xml = (f"<msg><appmsg><type>6</type><title>report.txt</title><appattach>"
                   f"{size}{digest}</appattach></appmsg></msg>")
            return {"type": 49, "content": xml, "create_time": ts}

    mgr = MediaManager(Reader(), tmp_path)
    status = mgr.media_status("sample", "1")
    if case != "unique":
        assert not status["media_bytes_available"]
        assert not status["resources"]
        return
    assert not status["media_bytes_available"]
    assert status["acquisition_plan"]["type"] == "possible_local_file"
    assert status["resources"][0]["content_verified"] is False
    assert status["acquisition_plan"]["verified"] is False
    for call in (mgr.local_blob, mgr.export_media, mgr.extract_file_text):
        with pytest.raises((FileNotFoundError, MediaDecodeError)):
            call("sample", "1") if call == mgr.local_blob else call("default", "sample", "1")


def test_attachment_budget_and_large_file_status(tmp_path, monkeypatch):
    from chatvault_mcp.db import media

    folder = tmp_path / "msg/file/2025-01"
    folder.mkdir(parents=True)
    data = b"abc" * 64
    (folder / "renamed").write_bytes(data)
    digest = hashlib.md5(data).hexdigest()

    class Reader:
        def get_message_by_server_id(self, session, sid):
            xml = (f"<msg><appmsg><type>6</type><title>..</title><appattach>"
                   f"<totallen>{len(data)}</totallen><md5>{digest}</md5></appattach></appmsg></msg>")
            return dict(type=49, content=xml, server_id=sid, local_id=1, session=session, create_time=1)

        def iter_media_messages(self, **kwargs):
            return [self.get_message_by_server_id("sample", i) for i in range(20)]

    mgr = MediaManager(Reader(), tmp_path)
    monkeypatch.setattr(media, "MAX_MEDIA_BYTES", 100)
    status = mgr.media_status("sample", "1")
    assert status["media_bytes_available"]
    assert status["resources"][0]["file_name"] == "attachment"
    with pytest.raises(MediaDecodeError, match="maximum"):
        mgr.local_blob("sample", "1")
    monkeypatch.setattr(media, "_LIST_HASH_BYTES", len(data))
    for method in (mgr.media_inbox, mgr.media_retention):
        assert not method()["items"]
    (folder / "renamed").write_bytes(data[::-1])
    assert mgr.media_inbox()["total"] == 20
    monkeypatch.setattr(media, "_LIST_HASH_BYTES", 1)
    for method in (mgr.media_inbox, mgr.media_retention):
        result = method()
        assert result["total"] == 20
        assert result["missing"] == 0 and result["unverified"] == 20
        assert result["hash_budget_exhausted"] is True
        assert all(item["verification_status"] == "unverified" for item in result["items"])
        assert result.get("expired", 0) == 0


def test_bad_raw_digest_and_unreadable_directory(tmp_path, monkeypatch):
    from chatvault_mcp.db import media

    data = b"video"
    digest = hashlib.md5(data).hexdigest()
    xml = f'<msg><videomsg rawmd5="bad" md5="{digest}" length="5"/></msg>'
    ref = MediaManager.parse_media_reference({"type": 43, "content": xml})
    assert ref["md5_candidates"] == [digest]
    root = tmp_path / "msg/file"
    for month in ("2025-01", "2025-02"):
        (root / month).mkdir(parents=True)
    (root / "2025-02" / "valid").write_bytes(data)
    original = media.os.scandir

    def scan(path):
        if path == root / "2025-01":
            raise PermissionError
        return original(path)

    monkeypatch.setattr(media.os, "scandir", scan)
    mgr = media.MediaManager(object(), tmp_path)
    file_ref = dict(media_type="file", expected_size=5, md5_candidates=[digest], title=".")
    assert mgr._attachment_candidates("sample", {}, file_ref)[0]["file_name"] == "attachment"


def test_v2_verified_jpeg_trailer_overrides_false_tail_detection(monkeypatch):
    body = _make_jpeg(body_size=3000)
    image = body + b"metadata" + hashlib.md5(body).digest()
    key = b"0123456789abcdef"
    data = _encode_v_dat(image, media_crypto.V2_MAGIC, key, xor_key=0x17)
    monkeypatch.setattr(media_crypto, "detect_tail_xor_key", lambda *_: 0x20)
    assert media_crypto.decode_dat_bytes(data, aes_key=key, xor_key=0x17)[0] == image
    # A malformed checksum cannot override a correct detection.
    damaged = data[:-1] + bytes([data[-1] ^ 1])
    monkeypatch.setattr(media_crypto, "detect_tail_xor_key", lambda *_: 0x17)
    assert media_crypto.decode_dat_bytes(damaged, aes_key=key, xor_key=0x20)[0][:-1] == image[:-1]


def test_video_prefers_readable_variant_and_reports_oversized(tmp_path, monkeypatch):
    from chatvault_mcp.db import media

    raw, normal = b"raw video", b"movie"
    raw_md5, md5 = (hashlib.md5(data).hexdigest() for data in (raw, normal))
    xml = f'<msg><videomsg rawmd5="{raw_md5}" rawlength="9" md5="{md5}" length="5"/></msg>'

    class Reader:
        def get_message_by_server_id(self, session, sid):
            return {"type": 43, "content": xml}

    mgr = MediaManager(Reader(), tmp_path)
    paths = [tmp_path / "raw", tmp_path / "normal"]
    for path, data in zip(paths, (raw, normal)):
        path.write_bytes(data)

    def candidates(*args):
        return [dict(_path=p, size=p.stat().st_size, exists_locally=True, variant="video",
                     kind="video", file_name="video.mp4", resource_id="video", encrypted_container=None)
                for p in paths if p.exists()]

    monkeypatch.setattr(mgr, "_query_hardlink_candidates", candidates)
    monkeypatch.setattr(media, "MAX_MEDIA_BYTES", 6)
    assert mgr.local_blob("sample", "1")[0] == normal
    paths[1].unlink()
    assert mgr.media_status("sample", "1")["media_bytes_available"]
    with pytest.raises(MediaDecodeError, match="maximum"):
        mgr.local_blob("sample", "1")


@pytest.mark.parametrize("platform, same", [("win32", True), ("darwin", False), ("linux", False)])
def test_stamp_ignores_windows_ctime(monkeypatch, platform, same):
    """Python 3.12 on Windows reports creation time by path but change time by descriptor."""
    from chatvault_mcp.db import media

    by_path = os.stat_result((0o100600, 7, 3, 1, 0, 0, 10, 0, 0, 0), {"st_mtime_ns": 5, "st_ctime_ns": 1})
    by_fd = os.stat_result((0o100600, 7, 3, 1, 0, 0, 10, 0, 0, 0), {"st_mtime_ns": 5, "st_ctime_ns": 2})
    monkeypatch.setattr(media.sys, "platform", platform)
    assert (media._stamp(by_path) == media._stamp(by_fd)) is same


def test_repeated_missing_files_share_one_directory_and_hash_pass(tmp_path, monkeypatch):
    folder = tmp_path / "msg/file/2025-01"
    folder.mkdir(parents=True)
    for i in range(16):
        (folder / str(i)).write_bytes(bytes([i]) * 256)
    digest = hashlib.md5(b"z" * 256).hexdigest()
    xml = (f"<msg><appmsg><type>6</type><appattach><totallen>256</totallen>"
           f"<md5>{digest}</md5></appattach></appmsg></msg>")

    class Reader:
        def iter_media_messages(self, **kwargs):
            return [dict(type=49, content=xml, server_id=i, local_id=i, session="sample", create_time=1)
                    for i in range(20)]

    scans, hashes = [], []
    iterdir, md5 = Path.iterdir, hashlib.md5

    def count_scan(path):
        if path == folder:
            scans.append(1)
        return iterdir(path)

    def count_hash(*args):
        hashes.append(1)
        return md5(*args)

    monkeypatch.setattr(Path, "iterdir", count_scan)
    monkeypatch.setattr(hashlib, "md5", count_hash)
    mgr = MediaManager(Reader(), tmp_path)
    for method in (mgr.media_inbox, mgr.media_retention):
        scans.clear()
        hashes.clear()
        assert method()["total"] == 20
        assert len(scans) == 1 and len(hashes) == 16


@pytest.mark.parametrize("title", [".", "..", "a\x00b"])
def test_renamed_file_prefers_current_month_and_sanitizes_title(tmp_path, monkeypatch, title):
    import datetime
    from chatvault_mcp.db import media

    data = b"same contents"
    for month in ("2024-01", "2025-02"):
        folder = tmp_path / "msg/file" / month
        folder.mkdir(parents=True)
        (folder / "renamed").write_bytes(data)
    ref = dict(media_type="file", title=title, expected_size=len(data),
               md5_candidates=[hashlib.md5(data).hexdigest()])
    ts = int(datetime.datetime(2025, 2, 12).timestamp())
    mgr = media.MediaManager(object(), tmp_path)
    result = mgr._attachment_candidates("sample", {"create_time": ts}, ref)[0]
    assert result["_path"].parent.name == "2025-02"
    assert result["file_name"] == "attachment"
    assert mgr._read_resource_bytes(result) == data
    result["_path"].write_bytes(data[::-1])
    monkeypatch.setattr(media, "_stamp", lambda _: result["_stamp"])
    with pytest.raises(MediaDecodeError, match="checksum"):
        mgr._read_resource_bytes(result)


@pytest.mark.parametrize("bound", ["entries", "hashes"])
def test_single_file_scan_defers_only_fallback(tmp_path, monkeypatch, bound):
    import datetime
    from chatvault_mcp.db import media

    folder = tmp_path / "msg/file/2025-01"
    folder.mkdir(parents=True)
    if bound == "entries":
        monkeypatch.setattr(media, "_SCAN_ENTRIES", 3, raising=False)
    for i in range(17):
        (folder / str(i)).write_bytes(b"wrong" if bound == "hashes" else b"longer")
    digest = hashlib.md5(b"right").hexdigest()

    class Reader:
        def get_message_by_server_id(self, session, sid):
            xml = (f"<msg><appmsg><type>6</type><title>direct</title><appattach>"
                   f"<totallen>5</totallen><md5>{digest}</md5></appattach></appmsg></msg>")
            return dict(type=49, content=xml, create_time=int(datetime.datetime(2025, 1, 10).timestamp()))

    mgr = MediaManager(Reader(), tmp_path)
    status = mgr.media_status("sample", "1")
    assert status["acquisition_plan"]["type"] == "unverified"
    assert status["verification_status"] == "unverified"
    assert not status["media_bytes_available"]
    with pytest.raises(MediaDecodeError, match="budget"):
        mgr.local_blob("sample", "1")
    (folder / "direct").write_bytes(b"right")
    assert mgr.local_blob("sample", "1")[0] == b"right"


def test_subpath_rejects_drive_relative_components(tmp_path, monkeypatch):
    from chatvault_mcp.db.media import _safe_subpath

    # Simulate an existing entry without creating a drive-relative Windows path.
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    assert _safe_subpath(tmp_path, "C:relative") is None
    assert _safe_subpath(tmp_path, "month/d:relative") is None

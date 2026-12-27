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

import struct

from chatvault_mcp.db import sns_crypto


def test_isaac64_reference_vector():
    rng = sns_crypto.Isaac64(0, rounds=1)
    assert rng.next64() == 0xF67DFBA498E4937C
    assert rng.next64() == 0x84A5066A9204F380
    assert rng.next64() == 0xFEE34BD5F5514DBB


def test_keystream_is_big_endian():
    rng = sns_crypto.Isaac64(123456)
    first = rng.next64()
    assert sns_crypto.keystream(123456, 8) == struct.pack(">Q", first)


def test_decrypt_roundtrip():
    plain = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 3
    encrypted = sns_crypto.decrypt(plain, 9582828648172248965)
    assert encrypted != plain
    assert sns_crypto.decrypt(encrypted, 9582828648172248965) == plain


def test_video_only_encrypts_prefix():
    plain = bytes(range(256)) * 2000  # 512000 bytes
    encrypted = sns_crypto.decrypt(plain, 42, video=True)
    assert encrypted[: sns_crypto.VIDEO_ENCRYPTED_BYTES] != plain[: sns_crypto.VIDEO_ENCRYPTED_BYTES]
    assert encrypted[sns_crypto.VIDEO_ENCRYPTED_BYTES :] == plain[sns_crypto.VIDEO_ENCRYPTED_BYTES :]


def test_sniff_image():
    assert sns_crypto.sniff_image(b"\xff\xd8\xff\xe0") == "jpg"
    assert sns_crypto.sniff_image(b"\x89PNG\r\n\x1a\n") == "png"
    assert sns_crypto.sniff_image(b"RIFF\x00\x00\x00\x00WEBP") == "webp"
    assert sns_crypto.sniff_image(b"not-an-image") is None


def _build_v2_dat(plain: bytes, aes_key: bytes, xor_key: int, aes_size: int = 32) -> bytes:
    from Crypto.Cipher import AES

    from chatvault_mcp.db.media_crypto import V2_MAGIC

    head = plain[:aes_size]
    pad = 16 - (len(head) % 16)
    enc_head = AES.new(aes_key, AES.MODE_ECB).encrypt(head + bytes([pad]) * pad)
    tail = plain[aes_size:]
    enc_tail = bytes(b ^ xor_key for b in tail)
    header = V2_MAGIC + struct.pack("<II", len(head), len(tail)) + b"\x00"
    return header + enc_head + enc_tail


def test_decode_sns_cache_image_handles_24b_trailer_and_eoi_collision():
    import hashlib

    import pytest

    from chatvault_mcp.db.media_crypto import ImageKeyRequiredError

    aes_key = b"0123456789abcdef"
    xor_key = 0x5A

    # Find a synthetic JPEG body whose MD5 ends in two bytes that satisfy
    # (b0 ^ 0xFF) == (b1 ^ 0xD9) with a DIFFERENT byte than xor_key (reproducing
    # the 1-in-256 tail XOR false-positive bug on WeChat's 24-byte JPEG trailer).
    jpeg_body = b""
    digest = b""
    for nonce in range(10000):
        cand = b"\xff\xd8\xff\xe0" + f"synthetic-jpeg-body-{nonce:05d}".encode() + b"\xff\xd9"
        md5_bytes = hashlib.md5(cand).digest()
        # After XORing with xor_key, tail[-2] ^ 0xFF == tail[-1] ^ 0xD9 iff md5[-2]^0xFF == md5[-1]^0xD9
        if (md5_bytes[-2] ^ 0xFF) == (md5_bytes[-1] ^ 0xD9) and (md5_bytes[-2] ^ 0xFF) != 0:
            jpeg_body = cand
            digest = md5_bytes
            break
    assert jpeg_body, "Failed to construct colliding synthetic MD5 fixture"

    plain_with_trailer = jpeg_body + b"\x5c\x8a\xa9\xc0\x00\x00\x00\x00" + digest
    v2_blob = _build_v2_dat(plain_with_trailer, aes_key=aes_key, xor_key=xor_key, aes_size=16)

    # Must decode bit-exactly both with and without explicit xor_key
    dec_auto, ext_auto = sns_crypto.decode_sns_cache_image(v2_blob, aes_key=aes_key, xor_key=None)
    assert ext_auto == "jpg"
    assert dec_auto == plain_with_trailer

    dec_explicit, ext_explicit = sns_crypto.decode_sns_cache_image(
        v2_blob, aes_key=aes_key, xor_key=xor_key
    )
    assert ext_explicit == "jpg"
    assert dec_explicit == plain_with_trailer

    with pytest.raises(ImageKeyRequiredError):
        sns_crypto.decode_sns_cache_image(v2_blob, aes_key=None, xor_key=xor_key)


def test_decode_sns_cache_image_rejects_header_only_jpeg_and_returns_mp4_for_dat_video():
    import pytest

    from chatvault_mcp.db.media_crypto import MediaDecodeError

    aes_key = b"0123456789abcdef"
    xor_key = 0x42

    # Header-only truncated JPEG (missing FF D9 EOI) must be rejected
    truncated_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00" + b"A" * 40
    trunc_v2 = _build_v2_dat(truncated_jpg, aes_key=aes_key, xor_key=xor_key, aes_size=16)
    with pytest.raises(MediaDecodeError, match="truncated|corrupted"):
        sns_crypto.decode_sns_cache_image(trunc_v2, aes_key=aes_key, xor_key=xor_key)

    # Valid MP4 wrapped in V2 DAT must decode and report extension "mp4"
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00\x00\x00\x08free" + b"X" * 32
    mp4_v2 = _build_v2_dat(mp4_bytes, aes_key=aes_key, xor_key=xor_key, aes_size=16)
    dec_mp4, ext_mp4 = sns_crypto.decode_sns_cache_image(mp4_v2, aes_key=aes_key, xor_key=xor_key)
    assert ext_mp4 == "mp4"
    assert dec_mp4 == mp4_bytes


def test_decode_sns_cache_image_v2_zero_aes_size_needs_no_aes_key():
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32 + b"IEND\xaeB`\x82"
    xor_key = 0x33
    enc_tail = bytes(b ^ xor_key for b in png)
    header = sns_crypto.media_crypto.V2_MAGIC + struct.pack("<II", 0, len(png)) + b"\x01"
    decoded, ext = sns_crypto.decode_sns_cache_image(header + enc_tail, aes_key=None)
    assert ext == "png"
    assert decoded == png

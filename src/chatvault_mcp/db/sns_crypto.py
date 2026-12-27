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

"""WeChat Moments (朋友圈) media decryption.

Moments CDN responses with ``X-Enc: 1`` are XOR-encrypted with an ISAAC-64
keystream seeded by the post's ``key`` value. Images encrypt the whole payload;
videos encrypt only the first 128 KiB.

ISAAC-64 is Bob Jenkins' public-domain CSPRNG. WeChat initialises it with the
seed as a single 64-bit word and performs the reference implementation's two
mixing passes, then consumes the 256-word pool in reverse order, emitting each
word big-endian.
"""

from __future__ import annotations

import hashlib
import struct
from typing import Optional, Tuple, Union

from Crypto.Cipher import AES

from . import media_crypto

_MASK = (1 << 64) - 1
_WECHAT_JPEG_TRAILER = b"\xff\xd9\x5c\x8a\xa9\xc0\x00\x00\x00\x00"

# a..h pre-mixed with the golden-ratio constant, from the reference ISAAC-64.
_PREMIX = (
    0x647C4677A2884B7C,
    0xB9F8B322C73AC862,
    0x8C0EA5053D4712A0,
    0xB29B2E824A595524,
    0x82F053DB8355E0CE,
    0x48FE4A0FA5A09315,
    0xAE985BF2CBFC89ED,
    0x98F5704F6C44C0AB,
)

VIDEO_ENCRYPTED_BYTES = 128 * 1024

_IMAGE_MAGIC = (
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"wxgf", "wxgf"),
)


def _mix(a: int, b: int, c: int, d: int, e: int, f: int, g: int, h: int):
    a = (a - e) & _MASK; f ^= h >> 9;   h = (h + a) & _MASK
    b = (b - f) & _MASK; g ^= (a << 9) & _MASK;  a = (a + b) & _MASK
    c = (c - g) & _MASK; h ^= b >> 23;  b = (b + c) & _MASK
    d = (d - h) & _MASK; a ^= (c << 15) & _MASK; c = (c + d) & _MASK
    e = (e - a) & _MASK; b ^= d >> 14;  d = (d + e) & _MASK
    f = (f - b) & _MASK; c ^= (e << 20) & _MASK; e = (e + f) & _MASK
    g = (g - c) & _MASK; d ^= f >> 17;  f = (f + g) & _MASK
    h = (h - d) & _MASK; e ^= (g << 14) & _MASK; g = (g + h) & _MASK
    return a, b, c, d, e, f, g, h


class Isaac64:
    def __init__(self, seed: int, rounds: int = 2) -> None:
        mem = [0] * 256
        mem[0] = int(seed) & _MASK
        a, b, c, d, e, f, g, h = _PREMIX
        for _ in range(rounds):
            for i in range(0, 256, 8):
                a = (a + mem[i]) & _MASK
                b = (b + mem[i + 1]) & _MASK
                c = (c + mem[i + 2]) & _MASK
                d = (d + mem[i + 3]) & _MASK
                e = (e + mem[i + 4]) & _MASK
                f = (f + mem[i + 5]) & _MASK
                g = (g + mem[i + 6]) & _MASK
                h = (h + mem[i + 7]) & _MASK
                a, b, c, d, e, f, g, h = _mix(a, b, c, d, e, f, g, h)
                mem[i], mem[i + 1], mem[i + 2], mem[i + 3] = a, b, c, d
                mem[i + 4], mem[i + 5], mem[i + 6], mem[i + 7] = e, f, g, h
        self.mem = mem
        self.a = 0
        self.b = 0
        self.c = 0
        self._words: list[int] = []
        self._pos = 256

    def _generate(self) -> None:
        mem = self.mem
        c = (self.c + 1) & _MASK
        a = self.a
        b = (self.b + c) & _MASK
        words = [0] * 256
        mixes = (
            lambda x: (~(x ^ ((x << 21) & _MASK))) & _MASK,
            lambda x: x ^ (x >> 5),
            lambda x: x ^ ((x << 12) & _MASK),
            lambda x: x ^ (x >> 33),
        )
        for phase in range(2):
            m = 0 if phase == 0 else 128
            m2 = 128 if phase == 0 else 0
            for i in range(0, 128, 4):
                for j in range(4):
                    base = i + j
                    x = mem[base + m]
                    a = (mixes[j](a) + mem[base + m2]) & _MASK
                    y = (a + b + mem[(x >> 3) & 255]) & _MASK
                    mem[base + m] = y
                    b = (x + mem[(y >> 11) & 255]) & _MASK
                    words[base + (0 if phase == 0 else 128)] = b
        self.a = a
        self.b = b
        self.c = c
        self._words = words
        self._pos = 0

    def next64(self) -> int:
        if self._pos >= 256:
            self._generate()
        value = self._words[255 - self._pos]
        self._pos += 1
        return value


def keystream(seed: int, length: int) -> bytes:
    rng = Isaac64(seed)
    out = bytearray(length)
    filled = 0
    while filled < length:
        word = struct.pack(">Q", rng.next64())
        chunk = min(8, length - filled)
        out[filled : filled + chunk] = word[:chunk]
        filled += chunk
    return bytes(out)


def decrypt(data: bytes, key: int | str, *, video: bool = False) -> bytes:
    """XOR ``data`` with WeChat's ISAAC-64 keystream."""
    if isinstance(key, bool) or key is None:
        raise ValueError("Invalid ISAAC-64 seed key")
    try:
        seed = int(key)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid ISAAC-64 seed key") from exc
    if not data:
        return b""
    limit = min(len(data), VIDEO_ENCRYPTED_BYTES) if video else len(data)
    stream = keystream(seed, limit)
    xored = (
        int.from_bytes(data[:limit], "little") ^ int.from_bytes(stream, "little")
    ).to_bytes(limit, "little")
    if limit == len(data):
        return xored
    return xored + data[limit:]


def sniff_image(data: bytes) -> str | None:
    for magic, ext in _IMAGE_MAGIC:
        if data.startswith(magic):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"mif1"):
            return "heic"
        return "mp4"
    return None


def _detect_wechat_jpeg_trailer_xor(
    encrypted_tail: bytes,
    plain_head: bytes,
    raw_middle: bytes,
) -> Optional[int]:
    """Detect the 1-byte XOR key from WeChat's 24-byte JPEG MD5 trailer.

    WeChat 4.x frequently appends ``5c 8a a9 c0 00 00 00 00 <16-byte MD5>``
    immediately after JPEG EOI (``ff d9``) inside ``cache/<YYYY-MM>/Sns/Img``
    V2 DAT payloads. Verifying both the 10-byte prefix and the MD5 eliminates
    the 1-in-256 false positive from 2-byte EOI tail matching.
    """
    if len(encrypted_tail) < 26:
        return None
    xors = {
        encrypted_tail[-26 + i] ^ _WECHAT_JPEG_TRAILER[i]
        for i in range(len(_WECHAT_JPEG_TRAILER))
    }
    if len(xors) != 1:
        return None
    cand = next(iter(xors))
    plain_tail = media_crypto._xor_bytes(encrypted_tail, cand)
    body = plain_head + raw_middle + plain_tail[:-24]
    if hashlib.md5(body).digest() == plain_tail[-16:]:
        return cand
    return None


def _plain_ext(data: bytes) -> Optional[str]:
    fmt = sniff_image(data)
    if fmt is not None:
        return fmt
    if data.startswith(b"BM"):
        return "bmp"
    return None


def _has_complete_jpeg_structure(data: bytes) -> bool:
    """Walk JPEG marker segments from SOI through SOS to EOI, ignoring trailing padding."""
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return False
    pos = 2
    saw_sos = False
    while pos < n:
        if data[pos] != 0xFF:
            return False
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            return False
        marker = data[pos]
        pos += 1
        if marker == 0xD9:  # EOI
            return saw_sos
        if marker == 0x00 or marker == 0x01 or (0xD0 <= marker <= 0xD7):
            continue
        if pos + 2 > n:
            return False
        seg_len = (data[pos] << 8) | data[pos + 1]
        if seg_len < 2 or pos + seg_len > n:
            return False
        pos += seg_len
        if marker == 0xDA:  # SOS: scan entropy-coded data for next marker
            saw_sos = True
            while pos < n:
                idx = data.find(b"\xff", pos)
                if idx < 0 or idx + 1 >= n:
                    return False
                nxt = data[idx + 1]
                if nxt == 0x00:  # byte-stuffed 0xFF
                    pos = idx + 2
                    continue
                if nxt == 0xFF:  # fill byte
                    pos = idx + 1
                    continue
                if 0xD0 <= nxt <= 0xD7:  # RST0..RST7
                    pos = idx + 2
                    continue
                if nxt == 0xD9:  # EOI
                    return True
                # Another marker (e.g. progressive JPEG subsequent SOS/DHT/DQT)
                pos = idx
                break
    return False


def _is_complete_media(data: bytes, ext: str) -> bool:
    """Verify structural completeness of decoded media bytes (reject header-only payloads)."""
    if not data:
        return False
    if ext == "jpg":
        if len(data) < 4 or not data.startswith(b"\xff\xd8\xff"):
            return False
        if _has_complete_jpeg_structure(data):
            return True
        if data.endswith(b"\xff\xd9"):
            return True
        if (
            len(data) >= 26
            and data[-26:-16] == _WECHAT_JPEG_TRAILER
            and hashlib.md5(data[:-24]).digest() == data[-16:]
        ):
            return True
        return False
    if ext == "png":
        return (
            len(data) >= 33
            and data.startswith(b"\x89PNG\r\n\x1a\n")
            and media_crypto._PNG_IEND in data[-32:]
        )
    if ext == "gif":
        return len(data) >= 14 and data.endswith(b"\x3b")
    if ext == "webp":
        if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
            return False
        riff_size = struct.unpack("<I", data[4:8])[0]
        return riff_size >= 4 and riff_size + 8 <= len(data)
    if ext == "bmp":
        if len(data) < 26 or not data.startswith(b"BM"):
            return False
        bmp_size = struct.unpack("<I", data[2:6])[0]
        return bmp_size >= 26 and bmp_size <= len(data)
    if ext == "mp4":
        if len(data) < 12 or data[4:8] != b"ftyp":
            return False
        box_size = struct.unpack(">I", data[0:4])[0]
        return 8 <= box_size <= len(data)
    if ext in ("heic", "wxgf"):
        return len(data) >= 16
    return False


def decode_sns_cache_image(
    data: bytes,
    *,
    aes_key: Optional[Union[str, bytes]] = None,
    xor_key: Optional[int] = None,
) -> Tuple[bytes, str]:
    """Decode a locally cached Moments media payload (plain, V1 DAT, or V2 DAT).

    Returns ``(decoded_bytes, extension)`` where ``extension`` is lowercase
    (e.g. ``"jpg"``, ``"png"``, ``"mp4"``). Raises ``MediaDecodeError`` /
    ``ImageKeyRequiredError`` if the payload cannot be decoded safely or is
    structurally truncated/corrupted.
    """
    if not data:
        raise media_crypto.MediaDecodeError("Empty Moments cache image payload")
    if len(data) > media_crypto.MAX_MEDIA_BYTES:
        raise media_crypto.MediaDecodeError("Moments cache image exceeds maximum decode size")

    container = media_crypto.detect_dat_container(data)
    if container == "plain":
        ext = _plain_ext(data)
        if ext is None:
            raise media_crypto.MediaDecodeError("Unrecognized plain Moments cache media format")
        if not _is_complete_media(data, ext):
            raise media_crypto.MediaDecodeError(
                f"Plain Moments cache {ext} payload is truncated or incomplete"
            )
        return data, ext

    if container in ("dat_v1", "dat_v2"):
        if len(data) < 15:
            raise media_crypto.MediaDecodeError("Truncated V1/V2 DAT header")
        aes_size, xor_size = struct.unpack("<II", data[6:14])
        aes_enc_len = aes_size + (16 - (aes_size % 16)) if aes_size > 0 else 0
        if 15 + aes_enc_len + xor_size > len(data):
            raise media_crypto.MediaDecodeError("Invalid V1/V2 DAT section bounds")

        if aes_enc_len > 0:
            if container == "dat_v1":
                key_bytes = media_crypto.V1_AES_KEY
            else:
                key_bytes = media_crypto.parse_aes_key(aes_key)
                if key_bytes is None:
                    raise media_crypto.ImageKeyRequiredError(
                        "V2 DAT Moments media requires a configured AES key"
                    )
            cipher = AES.new(key_bytes, AES.MODE_ECB)
            decrypted_block = cipher.decrypt(data[15 : 15 + aes_enc_len])
            plain_head = media_crypto._unpad_pkcs7(decrypted_block, aes_size)
        else:
            plain_head = b""

        mid_start = 15 + aes_enc_len
        mid_end = len(data) - xor_size if xor_size > 0 else len(data)
        raw_middle = data[mid_start:mid_end]

        if xor_size > 0:
            encrypted_tail = data[mid_end:]
            # Prefer MD5-verified WeChat 24-byte JPEG trailer detection first so
            # coincidental 2-byte EOI collisions cannot pick the wrong XOR key.
            xk = _detect_wechat_jpeg_trailer_xor(encrypted_tail, plain_head, raw_middle)
            if xk is None and xor_key is not None:
                cand_tail = media_crypto._xor_bytes(encrypted_tail, xor_key)
                if (
                    cand_tail.endswith(b"\xff\xd9")
                    or cand_tail.endswith(b"\x00\x3b")
                    or media_crypto._PNG_IEND in cand_tail[-16:]
                ):
                    xk = xor_key
            if xk is None:
                xk = media_crypto.detect_tail_xor_key(encrypted_tail, plain_head)
            if xk is None:
                xk = xor_key
            if xk is None:
                raise media_crypto.ImageKeyRequiredError(
                    "Unable to auto-detect DAT XOR tail key for Moments cache media"
                )
            plain_tail = media_crypto._xor_bytes(encrypted_tail, xk)
        else:
            plain_tail = b""

        decoded = plain_head + raw_middle + plain_tail
        ext = _plain_ext(decoded)
        if ext is None:
            raise media_crypto.MediaDecodeError("Decoded Moments cache DAT output is not a recognized format")
        if not _is_complete_media(decoded, ext):
            raise media_crypto.MediaDecodeError(
                f"Decoded Moments cache {ext} payload is truncated or corrupted"
            )
        return decoded, ext

    decoded, _ = media_crypto.decode_dat_bytes(data, aes_key=aes_key, xor_key=xor_key)
    ext = _plain_ext(decoded)
    if ext is None or not _is_complete_media(decoded, ext):
        raise media_crypto.MediaDecodeError("Decoded Moments cache media is not a complete recognized format")
    return decoded, ext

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

"""Bounded decoder for the observed WXGF v2 still-image layouts."""

from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

from chatvault_mcp.db.media_crypto import (
    MAX_MEDIA_BYTES,
    UnsupportedWXGFError,
    parse_image_format_and_dimensions,
)

# Allow 48 MiB of raw pixels plus PNG scanlines and compression overhead.
_MAX_RGB_PIXELS = 16 * 1024 * 1024
_MAX_RGBA_PIXELS = 12 * 1024 * 1024
_INVALID = "Unsupported or damaged WXGF still image."
_INSTALL = "Install ffmpeg with HEVC decoding and PNG encoding on PATH."


def _parse(data: bytes) -> tuple[int, int, bytes, bytes | None]:
    if not 19 <= len(data) <= MAX_MEDIA_BYTES or not data.startswith(b"wxgf"):
        raise UnsupportedWXGFError(_INVALID)
    pos, version, width, height = struct.unpack_from(">BHHH", data, 4)
    flags = data[16:pos]
    alpha = flags == b"\x82\x10"
    if (version != 2 or not 0 < width * height <= (_MAX_RGBA_PIXELS if alpha else _MAX_RGB_PIXELS)
            or data[11:16] != bytes(5)
            or not (alpha or flags in (b"\x40\x01\xa2", b"\x40\x00\x20"))):
        raise UnsupportedWXGFError(_INVALID)

    def take(size: int) -> bytes:
        nonlocal pos
        end = pos + size
        if end > len(data):
            raise UnsupportedWXGFError(_INVALID)
        chunk = data[pos:end]
        pos = end
        return chunk

    def number(size: int) -> int:
        return int.from_bytes(take(size), "big")

    # Optional metadata fields precede the image block. Never scan their
    # contents for start codes: embedded profiles may contain arbitrary bytes.
    for tag in (3, 6, 8):
        if data[pos:pos + 1] == bytes([tag]):
            if take(3) != bytes([tag, 2, 0 if tag == 8 else 2]):
                raise UnsupportedWXGFError(_INVALID)
            take(number(2) if tag == 8 else 2)

    end = len(data) - (0 if alpha else 24)
    # One layout counts from the length field. The other blocks include
    # the tag in their length, with either a 32-bit or 64-bit size.
    if flags == b"\x40\x00\x20":
        if take(5) != bytes(5):
            raise UnsupportedWXGFError(_INVALID)
        expected = end - pos
        declared = number(4)
    else:
        expected = end - pos
        if number(1) != 0:
            raise UnsupportedWXGFError(_INVALID)
        declared = number(4) or number(4)
    if declared != expected:
        raise UnsupportedWXGFError(_INVALID)

    def stream() -> bytes:
        size = number(4)
        if pos + size > end:
            raise UnsupportedWXGFError(_INVALID)
        payload = take(size)
        # Only accept the observed single-picture Annex B sequence. Reject
        # more planes, repeated parameter sets and inter-frame animations.
        if not payload.startswith(b"\x00\x00\x00\x01\x40\x01"):
            raise UnsupportedWXGFError(_INVALID)
        offset = 0
        kinds = []
        units = 0
        while (start := payload.find(b"\x00\x00\x01", offset)) >= 0:
            offset = start + 3
            units += 1
            if units > 16 or offset + 2 >= size or payload[offset + 1] != 1:
                raise UnsupportedWXGFError(_INVALID)
            kind = payload[offset] >> 1
            if kind not in (39, 40):  # supplemental information
                kinds.append(kind)
        if len(kinds) != 4 or kinds[:3] != [32, 33, 34] or kinds[3] not in (19, 20, 21):
            raise UnsupportedWXGFError(_INVALID)
        return payload

    if alpha and take(3) != bytes(3):
        raise UnsupportedWXGFError(_INVALID)
    mask = stream() if alpha else None
    color = stream()
    if pos != end:
        raise UnsupportedWXGFError(_INVALID)
    return width, height, color, mask


def decode_wxgf(data: bytes) -> bytes:
    width, height, color, mask = _parse(data)
    binary = shutil.which("ffmpeg")
    if not binary:
        raise UnsupportedWXGFError(_INSTALL)
    # Bound the HEVC decoder independently of the untrusted container dimensions.
    limit = _MAX_RGBA_PIXELS if mask else _MAX_RGB_PIXELS
    options = ["-threads", "1", "-max_pixels", str(limit), "-f", "hevc", "-noautorotate"]
    cmd = [binary, "-nostdin", "-loglevel", "error", "-xerror", "-max_alloc", str(128 << 20),
           "-filter_threads", "1", "-filter_complex_threads", "1",
           *options, "-protocol_whitelist", "pipe", "-i", "pipe:0"]
    # 4:2:0 planes round odd canvas dimensions up to even.
    crop = f"crop=iw-{width % 2}:ih-{height % 2}:0:0:exact=1"
    try:
        with ExitStack() as stack:
            if mask:
                directory = stack.enter_context(tempfile.TemporaryDirectory())
                path = Path(directory) / "alpha.hevc"
                with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as fh:
                    fh.write(mask)
                cmd += [*options, "-protocol_whitelist", "file", "-i", str(path),
                        "-filter_complex", f"[0:v]format=rgb24[c];[c][1:v]alphamerge,{crop}", "-pix_fmt", "rgba"]
            else:
                cmd += ["-vf", f"format=rgb24,{crop}", "-pix_fmt", "rgb24"]
            cmd += ["-map_metadata", "-1", "-frames:v", "1", "-threads", "1", "-c:v", "png",
                    "-compression_level", "2", "-fs", str(MAX_MEDIA_BYTES), "-f", "image2pipe", "pipe:1"]
            # -fs can overshoot by a complete packet. Never buffer arbitrary
            # child output in memory, even when the decoder fails.
            out = stack.enter_context(tempfile.TemporaryFile())
            env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR") if k in os.environ}
            result = subprocess.run(
                cmd, input=color, stdout=out, stderr=subprocess.DEVNULL, timeout=5, env=env,
            )
            out.seek(0)
            png = out.read(MAX_MEDIA_BYTES + 1) if not result.returncode else b""
    except OSError:
        raise UnsupportedWXGFError("WXGF decoder unavailable. " + _INSTALL) from None
    except subprocess.TimeoutExpired:
        raise UnsupportedWXGFError("WXGF decoder timed out.") from None
    if (not 33 <= len(png) <= MAX_MEDIA_BYTES
            or not png.startswith(b"\x89PNG\r\n\x1a\n") or not png.endswith(b"IEND\xaeB\x60\x82")
            or parse_image_format_and_dimensions(png) != ("PNG", width, height)):
        raise UnsupportedWXGFError(_INVALID + " " + _INSTALL)
    return png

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
import threading

from chatvault_mcp.db.media_crypto import (
    MAX_MEDIA_BYTES,
    UnsupportedWXGFError,
    parse_image_format_and_dimensions,
)
from chatvault_mcp.env import get_env

# Allow 48 MiB of raw pixels plus PNG scanlines and compression overhead.
_MAX_RGB_PIXELS = 16 * 1024 * 1024
_MAX_RGBA_PIXELS = 12 * 1024 * 1024
_INVALID = "Unsupported or damaged WXGF still image."
_INSTALL = "Install or upgrade ffmpeg with HEVC decoding and JPEG/PNG encoding, or set CHATVAULT_FFMPEG_PATH."
_SLOTS = threading.BoundedSemaphore(3)
_FFMPEG_PATHS = (
    Path("/opt/homebrew/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg"), Path("/usr/bin/ffmpeg"),
    Path("/opt/homebrew/opt/ffmpeg/bin/ffmpeg"), Path("/usr/local/opt/ffmpeg/bin/ffmpeg"),
) if os.name != "nt" else (Path("C:/ffmpeg/bin/ffmpeg.exe"), Path("C:/Program Files/ffmpeg/bin/ffmpeg.exe"))


def find_ffmpeg_binary() -> Path | None:
    """Also find Homebrew installations when launched outside a shell."""
    # An explicit ChatVault path never falls back to a different binary.
    explicit = (get_env("CHATVAULT_FFMPEG_PATH") or "").strip()
    override = explicit or os.environ.get("FFMPEG_PATH", "").strip()
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return Path(override).resolve()
    if explicit:
        return None
    found = shutil.which("ffmpeg")
    if found:
        return Path(found).resolve()
    for path in _FFMPEG_PATHS:
        if path.is_file() and os.access(path, os.X_OK):
            return path.resolve()
    return None


def _decoder_error(diagnostic: bytes) -> UnsupportedWXGFError:
    # Never surface arbitrary ffmpeg output to the caller or logs.
    missing = (b"unrecognized option", b"option not found", b"unknown decoder", b"unknown encoder",
               b"unknown input format", b"unknown output format", b"no such filter", b"not available",
               b"decoder not found", b"encoder not found", b"decoder (codec hevc) not found",
               b"no decoder", b"not supported", b"error parsing options", b"was not found")
    lower = diagnostic.lower()
    if any(marker in lower for marker in missing):
        return UnsupportedWXGFError("Incompatible ffmpeg. " + _INSTALL)
    return UnsupportedWXGFError(_INVALID)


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
    if not _SLOTS.acquire(timeout=5):
        raise UnsupportedWXGFError("WXGF decoder busy.")
    try:
        return _decode(data)
    finally:
        _SLOTS.release()


def _decode(data: bytes) -> bytes:
    width, height, color, mask = _parse(data)
    binary = find_ffmpeg_binary()
    if not binary:
        raise UnsupportedWXGFError(_INSTALL)
    # Bound the HEVC decoder independently of the untrusted container dimensions.
    limit = _MAX_RGBA_PIXELS if mask else _MAX_RGB_PIXELS
    options = ["-threads", "1", "-max_pixels", str(limit), "-f", "hevc", "-noautorotate"]
    cmd = [str(binary), "-nostdin", "-loglevel", "error", "-xerror", "-max_alloc", str(128 << 20),
           "-filter_threads", "1", "-filter_complex_threads", "1",
           *options, "-protocol_whitelist", "pipe", "-i", "pipe:0"]
    # 4:2:0 may pad an odd dimension. A 4:4:4 stream can be exact already.
    w = f"iw-eq(iw,{width + 1})" if width % 2 else "iw"
    h = f"ih-eq(ih,{height + 1})" if height % 2 else "ih"
    crop = f"crop='{w}':'{h}':0:0:exact=1"
    try:
        with ExitStack() as stack:
            if mask:
                directory = stack.enter_context(tempfile.TemporaryDirectory())
                path = Path(directory) / "alpha.hevc"
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(path, flags, 0o600), "wb") as fh:
                    fh.write(mask)
                cmd += [*options, "-protocol_whitelist", "file", "-i", str(path),
                        "-filter_complex", f"[0:v]format=rgb24[c];[c][1:v]alphamerge,{crop}", "-pix_fmt", "rgba",
                        "-c:v", "png", "-compression_level", "2"]
            else:
                # Keep large even 4:2:0 photos compact. Use 4:4:4 for exact odd crops.
                large = width * height > 8 * 1024 * 1024
                pixels = "yuvj420p" if large and width % 2 == height % 2 == 0 else "yuvj444p"
                # JFIF readers assume full-range BT.601, whatever matrix the HEVC stream declares.
                convert = "scale=out_color_matrix=bt601:out_range=pc"
                cmd += ["-vf", f"{convert},format={pixels},{crop}", "-c:v", "mjpeg", "-q:v", "2", "-pix_fmt", pixels]
                # The optimized Huffman table can require a single allocation above 128 MiB.
                if large:
                    cmd += ["-huffman", "default"]
            cmd += ["-map_metadata", "-1", "-frames:v", "1", "-threads", "1",
                    "-fs", str(MAX_MEDIA_BYTES), "-f", "image2pipe", "pipe:1"]
            # -fs can overshoot by a complete packet. Never buffer arbitrary
            # child output in memory, even when the decoder fails.
            out = stack.enter_context(tempfile.TemporaryFile())
            errors = stack.enter_context(tempfile.TemporaryFile())
            env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR", "TMP", "TEMP", "TMPDIR") if k in os.environ}
            result = subprocess.run(
                cmd, input=color, stdout=out, stderr=errors, timeout=5, env=env,
            )
            if result.returncode:
                errors.seek(0)
                raise _decoder_error(errors.read(4096))
            out.seek(0)
            image = out.read(MAX_MEDIA_BYTES + 1)
    except OSError:
        raise UnsupportedWXGFError("WXGF decoder unavailable. " + _INSTALL) from None
    except subprocess.TimeoutExpired:
        raise UnsupportedWXGFError("WXGF decoder timed out.") from None
    fmt, start, end = (("PNG", b"\x89PNG\r\n\x1a\n", b"IEND\xaeB\x60\x82") if mask
                       else ("JPEG", b"\xff\xd8\xff", b"\xff\xd9"))
    if (not 33 <= len(image) <= MAX_MEDIA_BYTES or not image.startswith(start) or not image.endswith(end)
            or parse_image_format_and_dimensions(image) != (fmt, width, height)):
        raise UnsupportedWXGFError(_INVALID)
    return image

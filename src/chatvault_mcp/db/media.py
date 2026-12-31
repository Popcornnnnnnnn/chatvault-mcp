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

"""Local-first media resolver, exporter, and container decoder for WeChat 4.x.

Resolves local images, videos, files, and SILK voice notes from decrypted
``hardlink.db`` + ``message/media_*.db`` and local WeChat attachment folders
without modifying source bytes or exposing encryption keys.
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import io
from itertools import islice
import json
import logging
import os
from chatvault_mcp.db.decompress import clean_content
from chatvault_mcp.env import get_env, get_env_with_source
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from chatvault_mcp.crypto.image_keys import derive_v2_image_keys
from chatvault_mcp.db import wxgf
from chatvault_mcp.db.doc_parser import (
    MAX_MESSAGE_XML_BYTES,
    extract_document_text,
    safe_xml_fromstring,
)
from chatvault_mcp.db.media_crypto import (
    MAX_AUDIO_BYTES,
    MAX_MEDIA_BYTES,
    ImageKeyRequiredError,
    MediaDecodeError,
    UnsupportedWXGFError,
    decode_audio_to_wav,
    decode_dat_bytes,
    detect_dat_container,
    parse_image_format_and_dimensions,
)
from chatvault_mcp.db.media_output import MediaScope, publish_media
from chatvault_mcp.db.opus_audio import OPUS_HEADER_BYTES, is_opus_raw_v1
from chatvault_mcp.db.packed import _protobuf_bytes
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.db.shards import md5_table
from chatvault_mcp.db.wxgf import decode_wxgf

logger = logging.getLogger("chatvault_mcp.db.media")

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


class IndexedMediaMissing(FileNotFoundError):
    """The snapshot names a resource and its indexed cache paths are absent."""


def _absent_cache_path(root: Path, parts: tuple[str, ...]) -> bool:
    # An unmounted cache, unsafe name, symlink or permission error proves nothing.
    if any(not p or p in (".", "..") or re.search(r"[/\\:\x00]", p) for p in parts):
        return False
    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            return False
        path = root
        for part in parts:
            path /= part
            try:
                if not stat.S_ISDIR(path.lstat().st_mode):
                    return False
            except FileNotFoundError:
                return True
    except OSError:
        pass
    return False


def _safe_subpath(allowed_root: Path, *parts: str) -> Optional[Path]:
    """Resolve relative segments strictly within *allowed_root* without following symlinks."""
    if allowed_root.is_symlink() or not allowed_root.is_dir():
        return None
    try:
        root_resolved = allowed_root.resolve()
    except OSError:
        return None

    curr = allowed_root
    for part in parts:
        if not isinstance(part, str) or not part or "\x00" in part:
            return None
        try:
            if part.startswith(("/", "\\")) or "\\" in part or Path(part).is_absolute():
                return None
            rel = Path(part)
        except (ValueError, OSError):
            return None
        if ".." in rel.parts or any(re.match(r"^[A-Za-z]:", seg) for seg in rel.parts):
            return None
        for seg in rel.parts:
            if seg in ("", "."):
                continue
            curr = curr / seg
            try:
                if curr.is_symlink():
                    return None
            except (ValueError, OSError):
                return None

    try:
        resolved = curr.resolve()
        if not resolved.is_relative_to(root_resolved):
            return None
        if curr.is_symlink() or not curr.is_file():
            return None
    except (ValueError, OSError):
        return None
    return curr


@contextlib.contextmanager
def _safe_media_file(path: Path, max_bytes: int | None):
    if path.is_symlink():
        raise MediaDecodeError("Symlinked media file is not permitted")
    fd = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    try:
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise MediaDecodeError("Media path is not a regular file")
        if max_bytes is not None and info.st_size > max_bytes:
            raise MediaDecodeError("Media file exceeds maximum allowed size")
        yield fh, info.st_size
        after = os.fstat(fh.fileno())
        if (
            (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            != (fh.tell(), after.st_mtime_ns, after.st_ctime_ns)
            or not os.path.samestat(info, path.lstat())
        ):
            raise MediaDecodeError("Media changed during read")


def _read_file_safe(path: Path, max_bytes: int) -> bytes:
    with _safe_media_file(path, max_bytes) as (fh, size):
        return fh.read(size + 1)


def _peek_dat_header(path: Path) -> Tuple[int, str]:
    if path.is_symlink():
        raise OSError("Symlink not permitted")
    fd = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    try:
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Not a regular file")
        head = fh.read(16)
        return info.st_size, detect_dat_container(head)


def _safe_token(value: str, fallback: str = "item") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(value or "")).strip("._")
    return cleaned[:96] if cleaned else fallback


def _int_attr(el: Optional[ET.Element], name: str) -> int:
    if el is None:
        return 0
    try:
        return int(el.get(name) or 0)
    except (TypeError, ValueError):
        return 0


def _int_text(root: ET.Element, xpath: str) -> int:
    try:
        return int((root.findtext(xpath) or "").strip() or 0)
    except (TypeError, ValueError):
        return 0


def _packed_media_id(blob: bytes | None, kind: str) -> str:
    # Weixin image field 3.4 and video field 4.8 contain cache stems, not checksums.
    if not isinstance(blob, bytes) or len(blob) > 65536 or kind not in ("image", "video"):
        return ""
    outer, inner = (3, 4) if kind == "image" else (4, 8)
    try:
        value = _protobuf_bytes(_protobuf_bytes(blob, outer), inner)
    except (IndexError, ValueError):
        return ""
    return value.decode("ascii").lower() if re.fullmatch(rb"[a-fA-F0-9]{32}", value) else ""


def _cache_months(created: int) -> list[str]:
    if created <= 0:
        return []
    try:
        day = datetime.datetime.fromtimestamp(created).date()
        return list(dict.fromkeys((day + datetime.timedelta(days=n)).strftime("%Y-%m") for n in (0, -1, 1)))
    except (OverflowError, OSError, ValueError):
        return []


def _image_variant(filename: str) -> Tuple[int, str]:
    lower = filename.lower()
    if lower.endswith("_h.dat"):
        return (0, "hd")
    if lower.endswith("_t.dat"):
        return (2, "thumb")
    return (1, "standard")


def _format_extension(fmt: str) -> str:
    mapping = {
        "JPEG": ".jpg",
        "PNG": ".png",
        "GIF": ".gif",
        "WEBP": ".webp",
        "BMP": ".bmp",
        "WXGF": ".wxgf",
    }
    return mapping.get(fmt.upper(), ".bin")


_LIST_HASH_BYTES = 64 * 1024 * 1024
_SCAN_ENTRIES = 10_000
_SCAN_HASHES = 16


def media_list_counts(items: list[dict]) -> dict:
    """Count only the caller-visible items, including after privacy filtering."""
    unverified = sum(item.get("verification_status") == "unverified" for item in items)
    return {
        "total": len(items),
        "missing": len(items) - unverified,
        "unverified": unverified,
        "hash_budget_exhausted": any(item.get("hash_budget_exhausted") for item in items),
    }


def _stamp(st: os.stat_result) -> tuple:
    # On Windows, st_ctime is the creation time from lstat() but the change time from fstat().
    ctime = 0 if sys.platform == "win32" else st.st_ctime_ns
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, ctime


class _AttachmentScan:
    """One request only. Never share cached identities between accounts or calls."""

    def __init__(self, budget: int | None = None):
        self.remaining = budget
        self.entries = _SCAN_ENTRIES
        self.hashes = _SCAN_HASHES
        self.digests: dict[tuple, str] = {}
        self.files: dict[int, list[Path]] | None = None
        self.deferred = False

    def _entries(self, folder: Path) -> list[Path]:
        if self.remaining is not None:
            return sorted(folder.iterdir())
        # Path.iterdir can materialize the whole directory before yielding.
        with os.scandir(folder) as entries:
            paths = [Path(entry.path) for entry in islice(entries, self.entries + 1)]
        if len(paths) > self.entries:
            self.deferred = True
            paths.pop()
        self.entries -= len(paths)
        return sorted(paths)

    def candidates(self, root: Path, size: int, month: str) -> list[Path]:
        if self.files is None:
            self.files = {}
            try:
                folders = self._entries(root)
            except OSError:
                return []
            for folder in sorted(folders, key=lambda p: p.name != month):
                if not self.entries:
                    self.deferred = True
                    break
                if not re.fullmatch(r"\d{4}-\d{2}", folder.name):
                    continue
                try:
                    if not stat.S_ISDIR(folder.lstat().st_mode):
                        continue
                    for path in self._entries(folder):
                        try:
                            info = path.lstat()
                        except OSError:
                            continue
                        if stat.S_ISREG(info.st_mode):
                            self.files.setdefault(info.st_size, []).append(path)
                except OSError:
                    continue
        return sorted(self.files.get(size, []), key=lambda p: p.parent.name != month)

    def digest(self, path: Path, info: os.stat_result) -> str | None:
        key = _stamp(info)
        if key in self.digests:
            return self.digests[key]
        if self.remaining is not None:
            if info.st_size > self.remaining:
                self.deferred = True
                return None
            self.remaining -= info.st_size
        with _safe_media_file(path, None) as (fh, remaining):
            if _stamp(os.fstat(fh.fileno())) != key:
                return None
            checksum = hashlib.md5()
            while remaining:
                chunk = fh.read(min(remaining, 1024 * 1024))
                if not chunk:
                    return None
                checksum.update(chunk)
                remaining -= len(chunk)
        self.digests[key] = checksum.hexdigest()
        return self.digests[key]


class MediaManager:
    """Resolve, inspect, export, and decode locally stored WeChat chat media."""

    def __init__(
        self,
        reader: HistoryReader,
        wechat_base_dir: Optional[Path | str] = None,
        media_export_dir: Optional[Path | str] = None,
        decoded_image_dir: Optional[Path | str] = None,
        audio_export_dir: Optional[Path | str] = None,
        image_aes_key: Optional[str] = None,
        image_xor_key: Optional[int] = None,
        keys_file: Optional[Path | str] = None,
        *,
        account_id: str | None = None,
    ) -> None:
        self.reader = reader
        raw_db_dir = getattr(reader, "db_dir", None)
        self._db_dir: Optional[Path] = Path(raw_db_dir) if raw_db_dir is not None else None
        if wechat_base_dir is not None:
            self.wechat_base_dir: Optional[Path] = Path(wechat_base_dir).expanduser()
        elif self._db_dir is not None and self._db_dir.name == "db_storage":
            self.wechat_base_dir = self._db_dir.parent
        else:
            self.wechat_base_dir = None

        self._output_scope = MediaScope(self.wechat_base_dir, self._db_dir, account_id)
        base_share = Path.home() / ".local/share/chatvault-mcp"
        self.media_export_dir = Path(media_export_dir).expanduser() if media_export_dir else base_share / "media_export"
        self.decoded_image_dir = Path(decoded_image_dir).expanduser() if decoded_image_dir else base_share / "decoded_images"
        self.audio_export_dir = Path(audio_export_dir).expanduser() if audio_export_dir else base_share / "decoded_audio"
        self.image_aes_key = image_aes_key
        self.image_xor_key = image_xor_key
        self.keys_file = Path(keys_file).expanduser() if keys_file else None
        self._derived_image_keys_loaded = False
        self._derived_image_keys: Optional[Dict[str, Any]] = None

    def _get_derived_image_keys(self) -> Optional[Dict[str, Any]]:
        if not self._derived_image_keys_loaded:
            self._derived_image_keys_loaded = True
            self._derived_image_keys = derive_v2_image_keys(self.wechat_base_dir)
        return self._derived_image_keys

    def _read_keys_json(self) -> Dict[str, Any]:
        if self.keys_file and not self.keys_file.is_symlink() and self.keys_file.is_file():
            try:
                raw = _read_file_safe(self.keys_file, 1024 * 1024).decode("utf-8")
                data = json.loads(raw)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError, UnicodeDecodeError, MediaDecodeError):
                pass
        return {}

    def _hardlink_db_path(self) -> Optional[Path]:
        if self._db_dir is None:
            return None
        return self._db_dir / "hardlink" / "hardlink.db"

    def _media_db_paths(self) -> List[Path]:
        if self._db_dir is None:
            return []
        msg_dir = self._db_dir / "message"
        if msg_dir.is_symlink() or not msg_dir.is_dir():
            return []
        return sorted(p for p in msg_dir.glob("media_*.db") if p.is_file() and not p.is_symlink())

    def _resolve_aes_key(self) -> Optional[str]:
        if self.image_aes_key:
            return self.image_aes_key
        env_key = get_env("CHATVAULT_IMAGE_AES_KEY")
        if env_key:
            return env_key
        data = self._read_keys_json()
        val = data.get("_image_aes_key") or data.get("image_aes_key")
        if isinstance(val, str) and val.strip():
            return val.strip()
        derived = self._get_derived_image_keys()
        if derived and isinstance(derived.get("image_aes_key"), str):
            return derived["image_aes_key"]
        return None

    def _resolve_explicit_xor_key(self) -> Optional[int]:
        if self.image_xor_key is not None:
            return self.image_xor_key & 0xFF
        raw, source = get_env_with_source("CHATVAULT_IMAGE_XOR_KEY")
        if raw and raw.strip():
            try:
                return int(raw.strip(), 0) & 0xFF
            except ValueError as exc:
                raise MediaDecodeError(
                    f"Invalid {source or 'CHATVAULT_IMAGE_XOR_KEY'} environment value"
                ) from exc
        return None

    def _resolve_xor_key(self) -> Optional[int]:
        explicit = self._resolve_explicit_xor_key()
        if explicit is not None:
            return explicit
        data = self._read_keys_json()
        raw_json_xor = data.get("_image_xor_key")
        if raw_json_xor is None:
            raw_json_xor = data.get("image_xor_key")
        if raw_json_xor is not None and raw_json_xor != "":
            try:
                return int(str(raw_json_xor).strip(), 0) & 0xFF
            except ValueError as exc:
                raise MediaDecodeError("Invalid keys.json image_xor_key value") from exc
        derived = self._get_derived_image_keys()
        if derived and derived.get("image_xor_key") is not None:
            return int(derived["image_xor_key"]) & 0xFF
        return None

    @staticmethod
    def parse_media_reference(msg: Dict[str, Any]) -> Dict[str, Any]:
        """Extract media kind, MD5 candidates, and expected byte size from a message row."""
        base_type = _safe_int(msg.get("type"), 0)
        content = clean_content(msg.get("content"))
        if base_type == 49:
            # Migrated app messages can contain a control reference that XML parsers reject.
            content = content.replace("&#x01;", "\ufffd")
        idx = content.find("<")
        root: Optional[ET.Element] = None
        if idx >= 0:
            try:
                root = safe_xml_fromstring(content[idx:], max_bytes=MAX_MESSAGE_XML_BYTES)
            except (ET.ParseError, expat.ExpatError, RecursionError, ValueError):
                root = None

        if base_type == 3:
            img = root.find(".//img") if root is not None else None
            md5 = (img.get("md5") if img is not None else "") or ""
            if not md5 and root is not None:
                md5 = root.findtext(".//md5") or ""
            md5 = md5.strip()
            expected = (
                _int_attr(img, "hdlength")
                or _int_attr(img, "length")
                or _int_attr(img, "cdnthumblength")
            )
            return {
                "is_media": True,
                "media_type": "image",
                "md5_candidates": [md5] if md5 else [],
                "expected_size": expected,
                "hd_size": _int_attr(img, "hdlength"),
                "title": "",
            }

        if base_type == 34:
            voice = root.find(".//voicemsg") if root is not None else None
            md5 = ((voice.get("voicemd5") if voice is not None else "") or "").strip()
            expected = _int_attr(voice, "length") or _int_attr(voice, "silklength")
            duration_ms = _int_attr(voice, "voicelength")
            return {
                "is_media": True,
                "media_type": "audio",
                "md5_candidates": [md5] if md5 else [],
                "expected_size": expected,
                "duration_ms": duration_ms,
                "title": "",
            }

        if base_type == 43:
            vid = root.find(".//videomsg") if root is not None else None
            rawmd5 = ((vid.get("rawmd5") if vid is not None else "") or "").strip()
            md5 = ((vid.get("md5") if vid is not None else "") or "").strip()
            cands = []
            for m in (rawmd5, md5):
                if re.fullmatch(r"[a-fA-F0-9]{32}", m) and m not in cands:
                    cands.append(m)
            expected = _int_attr(vid, "rawlength") or _int_attr(vid, "length")
            return {
                "is_media": True,
                "media_type": "video",
                "md5_candidates": cands,
                "has_video_digest": bool(rawmd5 or md5),
                "video_pairs": [(rawmd5.lower(), _int_attr(vid, "rawlength")),
                                (md5.lower(), _int_attr(vid, "length"))],
                "expected_size": expected,
                "title": "",
            }

        if base_type == 49 and root is not None:
            app_type = (root.findtext(".//appmsg/type") or "").strip()
            appattach = root.find(".//appattach")
            totallen = _int_text(root, ".//appattach/totallen") or _int_text(root, ".//totallen")
            fileext = (root.findtext(".//appattach/fileext") or root.findtext(".//fileext") or "").strip()
            md5 = (root.findtext(".//appattach/md5") or root.findtext(".//md5") or "").strip()
            if app_type == "6" or (appattach is not None and (totallen > 0 or fileext or md5)):
                title = (root.findtext(".//appmsg/title") or "").strip()
                return {
                    "is_media": True,
                    "media_type": "file",
                    "md5_candidates": [md5] if md5 else [],
                    "expected_size": totallen,
                    "title": title,
                }

        return {"is_media": False, "media_type": "other", "md5_candidates": [], "expected_size": 0, "title": ""}

    def _attachment_candidates(
        self, session: str, msg: dict, ref: dict, scan: _AttachmentScan | None = None,
    ) -> List[Dict[str, Any]]:
        scan = scan or _AttachmentScan()
        kind = ref["media_type"]
        created = _safe_int(msg.get("create_time"))
        resources = self._query_hardlink_candidates(
            kind, ref["md5_candidates"], session, created, str(ref.get("title") or ""),
        )
        if kind in ("file", "video"):
            resources = self._verified_attachments(resources, ref, scan, created)
        read_info = getattr(self.reader, "media_packed_info", None)
        base = self.wechat_base_dir
        if (kind not in ("image", "video") or not read_info or not base or not session or created <= 0
                or base.is_symlink() or (base / "msg").is_symlink()):
            return resources
        packed = _packed_media_id(read_info(session, msg), kind)
        if not packed:
            return resources
        months = _cache_months(created)
        if not months:
            return resources

        # Cache stems are private. An XML hardlink can already point at the same file.
        for item in resources:
            if packed in item["resource_id"].lower():
                variant = item["variant"]
                item["resource_id"] = f"{kind}:{variant}"
                item["file_name"] = f"image-{variant}.dat" if kind == "image" else "video.mp4"
                if kind == "image":
                    item["md5"] = ""

        if kind == "video":
            if not any(r["exists_locally"] for r in resources):
                for month in months:
                    path = _safe_subpath(base / "msg" / "video", month, packed + ".mp4")
                    if not path:
                        continue
                    pairs = ref["video_pairs"]
                    indexed_only = not ref["has_video_digest"]
                    if indexed_only:
                        # Resource type 131074 stores the standard video, not the raw original.
                        length = pairs[1][1]
                        if month != months[0] or not self._indexed_video(session, msg, packed, length):
                            continue
                        pairs = [("", length)]
                    video = self._checked_attachment(path, "video", pairs, scan, indexed_only=indexed_only)
                    if video:
                        resources.insert(0, video)
                        break
            return resources

        # Never use a packed stem for a global hardlink lookup. Prefer the exact
        # session/month file within each variant, retaining XML for other variants.
        chat = hashlib.md5(session.encode()).hexdigest()
        root = base / "msg" / "attach"
        # Retain checksum-matched forwarded copies only if this chat has no local file.
        forwarded = resources
        resources = [r for r in resources if r["_path"] and r["size"] and r["_path"].is_relative_to(root / chat)]
        for suffix in ("_h.dat", ".dat", "_t.dat"):
            for month in months:
                path = _safe_subpath(root, chat, month, "Img", packed + suffix)
                if path:
                    break
            if not path:
                continue
            try:
                size, container = _peek_dat_header(path)
            except OSError:
                continue
            if not size:
                continue
            rank, variant = _image_variant(path.name)
            existing = next((r for r in resources if r["_path"] == path), None)
            resources = [r for r in resources if r["variant"] != variant]
            if existing:
                resources.append(existing)
                continue
            resources.append({
                "resource_id": f"image:{variant}", "kind": "image", "variant": variant,
                "file_name": f"image-{variant}.dat", "md5": "", "exists_locally": True,
                "size": size, "encrypted_container": container, "_rank": rank,
                "_session_path": True, "_path": path,
            })
        resources.sort(key=lambda r: (not r["exists_locally"], r["_rank"], -r["size"]))
        return resources or forwarded

    def _indexed_video(self, session: str, msg: dict, packed: str, size: int) -> bool:
        """Bind checksum-less video to one downloaded resource in the same account."""
        sid, lid = _safe_int(msg.get("server_id")), _safe_int(msg.get("local_id"))
        created = _safe_int(msg.get("create_time"))
        if not self._db_dir or min(sid, lid, size, created) <= 0:
            return False
        path = _safe_subpath(self._db_dir, "message", "message_resource.db")
        if not path:
            return False
        try:
            with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
                rows = db.execute(
                    """SELECT i.packed_info, d.size, d.status
                       FROM MessageResourceInfo i JOIN ChatName2Id c ON c.rowid=i.chat_id
                       JOIN MessageResourceDetail d ON d.message_id=i.message_id
                       WHERE c.user_name=? AND i.message_svr_id=? AND i.message_local_id=?
                         AND i.message_create_time=? AND i.message_local_type=43
                         AND d.type=131074 AND length(i.packed_info)<=65536 LIMIT 2""",
                    (session, sid, lid, created),
                ).fetchall()
            if len(rows) != 1 or rows[0][1:] != (size, 1) or not isinstance(rows[0][0], bytes):
                return False
            return _protobuf_bytes(_protobuf_bytes(rows[0][0], 2), 1) == packed.encode()
        except (sqlite3.Error, ValueError, IndexError, OSError, OverflowError):
            return False

    @staticmethod
    def _checked_attachment(
        path: Path, kind: str, pairs: list[tuple[str, int]], scan: _AttachmentScan, *,
        indexed_only: bool = False,
    ) -> dict | None:
        try:
            info = path.lstat()
            size = info.st_size
            if not stat.S_ISREG(info.st_mode) or not size or not any(length == size for _, length in pairs):
                return None
            digest = "" if indexed_only else scan.digest(path, info)
            if not indexed_only and (not digest or (digest, size) not in pairs):
                return None
        except (OSError, MediaDecodeError):
            return None
        return {
            "resource_id": f"{kind}:local", "kind": kind, "variant": kind,
            "file_name": "video.mp4" if kind == "video" else path.name,
            "md5": digest, "exists_locally": True, "size": size,
            "encrypted_container": None, "_rank": 1,
            "_indexed_size": size, "_path": path, "_stamp": _stamp(info), "_verify_md5": not indexed_only,
        }

    def _verified_attachments(
        self, resources: list[dict], ref: dict, scan: _AttachmentScan, created: int,
    ) -> list[dict]:
        kind = ref["media_type"]
        size = ref["expected_size"]
        missing = [r for r in resources if not r["exists_locally"]]
        if len(missing) != len(resources):
            # A rejected candidate makes an otherwise empty lookup inconclusive.
            for item in missing:
                item.pop("_missing_paths", None)
        if kind == "file" and not ref["md5_candidates"]:
            # Count all name matches before filtering by size. A different-sized
            # duplicate still makes the filename ambiguous.
            if len(resources) != 1 or missing or size <= 0:
                return missing
            item = resources[0]
            if item["file_name"] != ref["title"] or item["size"] != size:
                return missing
            item.pop("_path", None)
            item["possible_local_file"] = True
            item["exists_locally"] = False
            return resources
        digest = next(iter(ref["md5_candidates"]), "").lower()
        if not re.fullmatch("[a-f0-9]{32}", digest):
            return missing
        pairs = ref.get("video_pairs", [(digest, size)])
        # Prefer a readable rendition when both raw and standard videos exist.
        for item in sorted(resources, key=lambda r: r["size"] > MAX_MEDIA_BYTES):
            if not item["exists_locally"]:
                continue
            indexed_pairs = [(md5, length or item["size"]) for md5, length in pairs if md5]
            checked = self._checked_attachment(item["_path"], kind, indexed_pairs, scan)
            if checked:
                item.update(_verify_md5=True, _stamp=checked["_stamp"], _indexed_size=checked["size"], md5=checked["md5"])
                return [item, *missing]

        # Renamed downloads may have no hardlink entry.
        base = self.wechat_base_dir
        if (kind != "file" or not base or size <= 0
                or base.is_symlink() or (base / "msg").is_symlink()):
            return missing
        root = base / "msg" / "file"
        if root.is_symlink() or not root.is_dir():
            return missing
        months = _cache_months(created)
        for path in scan.candidates(root, size, months[0] if months else ""):
            candidate = _safe_subpath(root, path.parent.name, path.name)
            if candidate:
                if scan.remaining is None:
                    if not scan.hashes:
                        scan.deferred = True
                        break
                    scan.hashes -= 1
                checked = self._checked_attachment(candidate, kind, pairs, scan)
                if checked:
                    title = ref["title"]
                    if not title or title in (".", "..") or re.search(r"[/\\\x00]", title):
                        title = "attachment"
                    checked["file_name"] = title
                    return [checked, *missing]
        return missing

    def _query_hardlink_candidates(
        self,
        media_type: str,
        md5_list: List[str],
        session: str,
        create_time: int,
        file_title: str = "",
    ) -> List[Dict[str, Any]]:
        """Resolve local file candidates via hardlink.db and fallback disk conventions."""
        if not md5_list and media_type not in ("image", "video", "file"):
            return []

        table_map = {
            "image": ("image_hardlink_info_v4", "Img"),
            "video": ("video_hardlink_info_v4", "Video"),
            "file": ("file_hardlink_info_v4", "File"),
        }
        if media_type not in table_map:
            return []

        hl_table, attach_sub = table_map[media_type]
        hl_path = self._hardlink_db_path()
        resources: List[Dict[str, Any]] = []
        seen_paths: set[str] = set()

        if (
            hl_path is not None
            and not hl_path.is_symlink()
            and not hl_path.parent.is_symlink()
            and hl_path.is_file()
            and md5_list
        ):
            try:
                with contextlib.closing(
                    sqlite3.connect(f"{hl_path.resolve().as_uri()}?mode=ro", uri=True)
                ) as db:
                    db.row_factory = sqlite3.Row
                    tables = {
                        r[0]
                        for r in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table';"
                        ).fetchall()
                    }
                    dir2id: Dict[int, str] = {}
                    if "dir2id" in tables:
                        for r in db.execute("SELECT rowid, username FROM dir2id;").fetchall():
                            if r[0] is not None and r[1] is not None:
                                try:
                                    dir2id[int(r[0])] = str(r[1])
                                except (TypeError, ValueError):
                                    continue
                    if hl_table in tables:
                        placeholders = ",".join("?" for _ in md5_list)
                        rows = db.execute(
                            f"SELECT _rowid_, md5, file_name, file_size, dir1, dir2, type "
                            f"FROM {hl_table} WHERE md5 IN ({placeholders});",
                            md5_list,
                        ).fetchall()
                        base_ok = (
                            self.wechat_base_dir is not None
                            and not self.wechat_base_dir.is_symlink()
                            and not (self.wechat_base_dir / "msg").is_symlink()
                        )
                        for r in rows:
                            fname = r["file_name"] or ""
                            if isinstance(fname, bytes):
                                fname = fname.decode("utf-8", errors="replace")
                            if not fname or fname in (".", "..") or "\x00" in fname:
                                continue
                            d1 = dir2id.get(r["dir1"], "")
                            d2 = dir2id.get(r["dir2"], "")
                            disk_path: Optional[Path] = None
                            cand_specs: List[Tuple[Path, Tuple[str, ...]]] = []
                            if base_ok and self.wechat_base_dir is not None:
                                msg_root = self.wechat_base_dir / "msg"
                                if media_type == "image" and d1 and d2:
                                    attach_root = msg_root / "attach"
                                    cand_specs.append((attach_root, (d1, d2, "Img", fname)))
                                    cand_specs.append((attach_root, (d1, d2, fname)))
                                elif media_type == "video":
                                    if d1:
                                        cand_specs.append((msg_root / "video", (d1, fname)))
                                    if d1 and d2:
                                        cand_specs.append((msg_root / "attach", (d1, d2, "Video", fname)))
                                elif media_type == "file":
                                    if d1:
                                        cand_specs.append((msg_root / "file", (d1, fname)))
                                    if d1 and d2:
                                        cand_specs.append((msg_root / "attach", (d1, d2, "File", fname)))
                                for allowed_root, segs in cand_specs:
                                    cand = _safe_subpath(allowed_root, *segs)
                                    if cand is not None:
                                        disk_path = cand
                                        break
                            rank, variant = (
                                _image_variant(fname)
                                if media_type == "image"
                                else (1, media_type)
                            )
                            container: Optional[str] = None
                            actual_size = _safe_int(r["file_size"], 0)
                            if disk_path is not None:
                                try:
                                    if media_type == "image":
                                        actual_size, container = _peek_dat_header(disk_path)
                                    else:
                                        actual_size, _ = _peek_dat_header(disk_path)
                                    seen_paths.add(str(disk_path))
                                except OSError:
                                    disk_path = None
                                    container = None
                            res_id = f"{media_type}:{r['md5']}:{fname}"
                            resources.append(
                                {
                                    "resource_id": res_id,
                                    "kind": media_type,
                                    "variant": variant,
                                    "file_name": fname,
                                    "md5": r["md5"],
                                    "exists_locally": disk_path is not None,
                                    "size": actual_size,
                                    "encrypted_container": container,
                                    "_rank": rank,
                                    "_indexed_size": _safe_int(r["file_size"]),
                                    "_missing_paths": cand_specs if disk_path is None else None,
                                    "_path": disk_path,
                                }
                            )
            except sqlite3.Error as exc:
                logger.debug("Error querying hardlink.db: %s", exc)

        # Fallback: direct disk probe under msg/attach/<chat_md5>/<YYYY-MM>/Img/
        if (
            media_type == "image"
            and self.wechat_base_dir is not None
            and not self.wechat_base_dir.is_symlink()
            and not (self.wechat_base_dir / "msg").is_symlink()
            and md5_list
            and session
        ):
            chat_md5 = hashlib.md5(session.encode("utf-8")).hexdigest()
            ym_candidates = _cache_months(create_time)
            attach_root = self.wechat_base_dir / "msg" / "attach"
            attach_chat_dir = attach_root / chat_md5
            if (
                not attach_root.is_symlink()
                and not attach_chat_dir.is_symlink()
                and attach_chat_dir.is_dir()
            ):
                attach_resolved = attach_root.resolve()
                matched_names: set[str] = set()
                for ym in ym_candidates:
                    img_dir = attach_chat_dir / ym / attach_sub
                    if (
                        (attach_chat_dir / ym).is_symlink()
                        or img_dir.is_symlink()
                        or not img_dir.is_dir()
                    ):
                        continue
                    for md5 in md5_list:
                        if not re.fullmatch(r"[0-9a-fA-F]{16,64}", md5):
                            continue
                        for cand in sorted(img_dir.glob(f"{md5}*")):
                            if (
                                not re.fullmatch(re.escape(md5) + r"(?:_[ht])?\.dat", cand.name, re.IGNORECASE)
                                or cand.is_symlink()
                                or not cand.is_file()
                                or cand.name in matched_names
                                or str(cand) in seen_paths
                            ):
                                continue
                            try:
                                if not cand.resolve().is_relative_to(attach_resolved):
                                    continue
                                cand_size, container = _peek_dat_header(cand)
                            except OSError:
                                continue
                            seen_paths.add(str(cand))
                            matched_names.add(cand.name)
                            rank, variant = _image_variant(cand.name)
                            resources.append(
                                {
                                    "resource_id": f"image:{md5}:{cand.name}",
                                    "kind": "image",
                                    "variant": variant,
                                    "file_name": cand.name,
                                    "md5": md5,
                                    "exists_locally": True,
                                    "size": cand_size,
                                    "encrypted_container": container,
                                    "_rank": rank,
                                    "_session_path": True,
                                    "_path": cand,
                                }
                            )

        # Fallback for file attachments cached directly under msg/file/ or msg/attach/<chat_md5>/<YYYY-MM>/File/
        if (
            media_type == "file"
            and not any(r["exists_locally"] for r in resources)
            and self.wechat_base_dir is not None
            and not self.wechat_base_dir.is_symlink()
            and not (self.wechat_base_dir / "msg").is_symlink()
        ):
            cand_names: List[str] = []
            for raw_name in [file_title] + [str(r.get("file_name") or "") for r in resources]:
                clean_name = raw_name.strip()
                if (
                    clean_name
                    and "\x00" not in clean_name
                    and "/" not in clean_name
                    and "\\" not in clean_name
                    and clean_name not in (".", "..")
                    and clean_name not in cand_names
                ):
                    cand_names.append(clean_name)

            if cand_names:
                ym_val = ""
                if create_time > 0:
                    try:
                        ym_val = datetime.datetime.fromtimestamp(create_time).strftime("%Y-%m")
                    except (OverflowError, OSError, ValueError):
                        ym_val = ""

                msg_root = self.wechat_base_dir / "msg"
                file_root = msg_root / "file"
                probe_specs: List[Tuple[Path, Tuple[str, ...]]] = []

                if not file_root.is_symlink() and file_root.is_dir():
                    for cname in cand_names:
                        for month in _cache_months(create_time):
                            probe_specs.append((file_root, (month, cname)))
                        if md5_list:
                            probe_specs.append((file_root, (cname,)))

                if session and ym_val:
                    attach_root = msg_root / "attach"
                    chat_md5 = hashlib.md5(session.encode("utf-8")).hexdigest()
                    if not attach_root.is_symlink() and attach_root.is_dir():
                        for cname in cand_names:
                            probe_specs.append((attach_root, (chat_md5, ym_val, "File", cname)))

                for allowed_root, segs in probe_specs:
                    cand = _safe_subpath(allowed_root, *segs)
                    if cand is None or str(cand) in seen_paths:
                        continue
                    try:
                        if not md5_list and cand.name not in os.listdir(cand.parent):
                            continue
                        cand_size, _ = _peek_dat_header(cand)
                    except OSError:
                        if not md5_list:
                            return []
                        continue
                    seen_paths.add(str(cand))
                    md5_tag = md5_list[0] if md5_list else _safe_token(cand.name, "file")
                    resources.append(
                        {
                            "resource_id": f"file:{md5_tag}:{cand.name}",
                            "kind": "file",
                            "variant": "file",
                            "file_name": cand.name,
                            "md5": md5_list[0] if md5_list else "",
                            "exists_locally": True,
                            "size": cand_size,
                            "encrypted_container": None,
                            "_rank": 1,
                            "_path": cand,
                        }
                    )

        resources.sort(key=lambda r: (not r["exists_locally"], r["_rank"], -r["size"]))
        return resources

    def _query_voice_candidates(
        self,
        session: str,
        server_id: int,
        local_id: int,
        create_time: int,
    ) -> List[Dict[str, Any]]:
        resources: List[Dict[str, Any]] = []
        for db_path in self._media_db_paths():
            if db_path.is_symlink() or db_path.parent.is_symlink():
                continue
            try:
                with contextlib.closing(
                    sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
                ) as db:
                    db.row_factory = sqlite3.Row
                    tables = {
                        r[0]
                        for r in db.execute(
                            "SELECT name FROM sqlite_master WHERE type='table';"
                        ).fetchall()
                    }
                    if not session or not {"VoiceInfo", "Name2Id"} <= tables:
                        continue
                    rows = db.execute(
                        """
                        SELECT v.chat_name_id AS chat_id, v.svr_id, v.local_id, v.create_time, v.data_index,
                               length(v.voice_data) AS vlen,
                               substr(v.voice_data, 1, ?) AS vhead
                        FROM VoiceInfo v
                        JOIN Name2Id n ON n.rowid = v.chat_name_id
                        WHERE n.user_name = ?
                          AND (v.svr_id = ? OR (COALESCE(v.svr_id,0) = 0
                                AND v.local_id = ? AND v.create_time = ?));
                        """,
                        (OPUS_HEADER_BYTES, session, server_id, local_id, create_time),
                    ).fetchall()
                    for r in rows:
                        vlen = _safe_int(r["vlen"], 0)
                        vhead = r["vhead"]
                        is_opus = is_opus_raw_v1(vhead)
                        idx = str(r["data_index"] or "0")
                        svr = _safe_int(r["svr_id"], 0)
                        variant = "opus" if is_opus else "silk"
                        ext = "opus" if is_opus else "silk"
                        container = ("opus_raw_v1" if is_opus else "silk_v3") if vlen > 0 else None
                        resources.append(
                            {
                                "resource_id": f"voice:{svr}:{idx}",
                                "kind": "audio",
                                "variant": variant,
                                "file_name": f"voice_{svr}_{idx}.{ext}",
                                "md5": "",
                                "exists_locally": vlen > 0,
                                "size": vlen,
                                "encrypted_container": container,
                                "_rank": 0,
                                "_db_path": db_path,
                                "_chat_id": r["chat_id"],
                                "_session": session,
                                "_svr_id": svr,
                                "_local_id": _safe_int(r["local_id"], local_id),
                                "_create_time": _safe_int(r["create_time"], create_time),
                                "_data_index": idx,
                            }
                        )
            except sqlite3.Error as exc:
                logger.debug("Error querying VoiceInfo in %s: %s", db_path, exc)
        exact = [item for item in resources if item["_svr_id"] == server_id]
        return exact or resources

    visible: Optional[Callable[[dict], bool]] = None

    def scoped(self, visible: Callable[[dict], bool], sessions: Callable[[], list[str]]) -> "MediaManager":
        """Scope every source read to the request without mutating the shared manager."""
        from copy import copy

        manager = copy(self)
        manager.visible = visible
        manager.sessions = sessions
        return manager

    def _resolve_message_and_resources(
        self, session: str, source_server_id: str, *, status_only: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
        msg = self.reader.get_message_by_server_id(session, source_server_id)
        if msg is None or (self.visible and not self.visible(msg)):
            return None, {"is_media": False, "media_type": "unknown", "md5_candidates": [], "expected_size": 0}, []

        ref = self.parse_media_reference(msg)
        if not ref["is_media"]:
            return msg, ref, []

        if ref["media_type"] == "audio":
            resources = self._query_voice_candidates(
                session=session,
                server_id=_safe_int(msg.get("server_id"), 0),
                local_id=_safe_int(msg.get("local_id"), 0),
                create_time=_safe_int(msg.get("create_time"), 0),
            )
        else:
            scan = _AttachmentScan()
            resources = self._attachment_candidates(session, msg, ref, scan)
            if scan.deferred and not any(r["exists_locally"] for r in resources):
                if not status_only:
                    raise MediaDecodeError("Attachment verification budget exhausted")
                ref["verification_status"] = "unverified"
        for item in resources:
            if item["variant"] == "hd":
                item["_hd_size"] = ref.get("hd_size", 0)
        return msg, ref, resources

    @staticmethod
    def _file_verification(res: dict) -> dict:
        return {"content_verified": bool(res.get("_verify_md5"))} if res.get("kind") == "file" else {}

    @staticmethod
    def _public_resource_view(res: Dict[str, Any]) -> Dict[str, Any]:
        return {
            **MediaManager._file_verification(res),
            "resource_id": res["resource_id"],
            "kind": res["kind"],
            "variant": res["variant"],
            "file_name": res["file_name"],
            "md5": res["md5"],
            "exists_locally": res["exists_locally"],
            "size": res["size"],
            "encrypted_container": res["encrypted_container"],
        }

    def _pick_resource(
        self,
        resources: List[Dict[str, Any]],
        resource_id: str,
        session: str,
        source_server_id: str,
    ) -> Dict[str, Any]:
        available = [r for r in resources if r.get("exists_locally")]
        if not available:
            raise FileNotFoundError(
                f"No local media bytes available for session={session} server_id={source_server_id}"
            )
        rid = (resource_id or "").strip()
        if rid in ("", "default", "primary"):
            return available[0]
        if rid == "original" and available[0]["kind"] != "image":
            return available[0]
        if available[0]["kind"] == "image":
            if rid == "preview":
                return max(available, key=lambda r: r["_rank"])
            variant = {"normal": "standard", "thumbnail": "thumb", "original": "hd"}.get(rid, rid)
            if variant in ("thumb", "standard", "hd"):
                matches = [r for r in available if r["variant"] == variant]
                if not matches:
                    raise FileNotFoundError("Requested local image variant is unavailable")
                if len(matches) != 1:
                    raise MediaDecodeError("Ambiguous local image variant")
                result = matches[0]
                if rid == "original" and (
                    not result.get("_hd_size") or result["size"] != result["_hd_size"]
                ):
                    raise MediaDecodeError("HD length cannot be confirmed from message metadata")
                return result
        for res in available:
            if rid in (res["resource_id"], res["file_name"], res.get("md5", "")):
                return res
        raise FileNotFoundError(
            f"Requested resource_id={rid!r} not found locally for session={session} server_id={source_server_id}"
        )

    def _read_resource_bytes(
        self, res: Dict[str, Any], max_bytes: int = MAX_MEDIA_BYTES
    ) -> bytes:
        disk_path = res.get("_path")
        if disk_path is not None:
            path = Path(disk_path)
            if self.wechat_base_dir is not None:
                base_resolved = self.wechat_base_dir.resolve()
                if not path.resolve().is_relative_to(base_resolved):
                    raise MediaDecodeError("Media file path escapes WeChat base directory")
            try:
                with _safe_media_file(path, max_bytes) as (fh, size):
                    if "_stamp" in res and _stamp(os.fstat(fh.fileno())) != res["_stamp"]:
                        raise MediaDecodeError("Attachment checksum invalidated by file change")
                    data = fh.read(size + 1)
            except OSError:
                raise MediaDecodeError("Local media could not be read") from None
            if res.get("_verify_md5") and hashlib.md5(data).hexdigest() != res["md5"]:
                raise MediaDecodeError("Attachment checksum mismatch")
            if len(data) != res["size"]:
                raise MediaDecodeError("Media changed after selection")
            return data
        db_path = res.get("_db_path")
        if db_path is not None:
            db_p = Path(db_path)
            if db_p.is_symlink() or db_p.parent.is_symlink():
                raise MediaDecodeError("Symlinked media database is not permitted")
            with contextlib.closing(
                sqlite3.connect(f"{db_p.resolve().as_uri()}?mode=ro", uri=True)
            ) as db:
                where = "COALESCE(svr_id,0) = ? AND local_id = ? AND create_time = ? AND data_index = ?"
                params = [res["_svr_id"], res["_local_id"], res["_create_time"], res["_data_index"]]
                if res.get("_chat_id") is None or not res.get("_session"):
                    raise MediaDecodeError("Unbound voice message")
                where += " AND chat_name_id = ? AND chat_name_id IN (SELECT rowid FROM Name2Id WHERE user_name = ?)"
                params.extend([res["_chat_id"], res["_session"]])
                # Bound the blob in the same read that checks identity and size.
                rows = db.execute(
                    f"SELECT length(voice_data), substr(voice_data, 1, ?) FROM VoiceInfo WHERE {where} LIMIT 2",
                    [max_bytes, *params],
                ).fetchall()
                if len(rows) > 1:
                    raise MediaDecodeError("Ambiguous voice resource")
                if rows and rows[0][0]:
                    size, audio = rows[0]
                    if size > max_bytes or size != res["size"]:
                        raise MediaDecodeError("Audio payload changed or exceeds maximum allowed size")
                    return bytes(audio)
        raise FileNotFoundError(f"Local media bytes disappeared for {res['resource_id']}")

    def _embedded_candidate(
        self, message: dict, kind: str, checksum: str, size: int | None, limit: int,
    ) -> dict | None:
        """Resolve a filtered record block by full digest. Never search by its display name."""
        if not re.fullmatch(r"[0-9a-f]{32}", checksum) or (size is not None and not 0 < size <= limit):
            raise MediaDecodeError("Invalid embedded reference")
        if not self.wechat_base_dir:
            return None
        room = message["session"]
        candidates = self._query_hardlink_candidates(kind, [checksum], room, message["create_time"])
        attach = self.wechat_base_dir / "msg" / "attach"
        scoped = attach / hashlib.md5(room.encode()).hexdigest()
        matches = {
            row["_path"]: row for row in candidates
            if row["exists_locally"] and 0 < row["size"] <= limit
            and (size is None or size == row["size"])
            and row.get("_indexed_size", row["size"]) == row["size"]
            and (not row["_path"].is_relative_to(attach) or row["_path"].is_relative_to(scoped))
        }
        if len(matches) > 1:
            raise MediaDecodeError("Ambiguous embedded asset")
        if not matches:
            return None
        return dict(next(iter(matches.values())), _verify_md5=True, md5=checksum)

    def local_blob(
        self,
        session: str,
        source_server_id: str,
        variant: str = "default",
        *,
        observe: Callable[[Path], None] | None = None,
    ) -> tuple[bytes, Dict[str, Any]]:
        """Read a source-bound snapshot asset without creating files or resolving decoder keys."""
        msg, ref, resources = self._resolve_message_and_resources(session, source_server_id)
        if msg is None or not ref["is_media"]:
            raise FileNotFoundError("Media reference unavailable")
        kind = ref["media_type"]
        if variant != "default" and kind != "image":
            raise MediaDecodeError("An image variant requires an image")
        if resources and all(
            item.get("_missing_paths") and all(_absent_cache_path(*path) for path in item["_missing_paths"])
            for item in resources
        ):
            raise IndexedMediaMissing("Indexed local cache entry missing")
        chosen = self._pick_resource(resources, variant, session, source_server_id)
        if sum(r["exists_locally"] and r["variant"] == chosen["variant"] for r in resources) != 1:
            raise MediaDecodeError("Ambiguous local media")
        if kind == "audio":
            if chosen.get("_chat_id") is None or chosen["_svr_id"] != int(source_server_id):
                raise MediaDecodeError("Unbound voice message")
        elif "_indexed_size" not in chosen and not chosen.get("_session_path"):
            raise MediaDecodeError("A filename alone does not identify a file")
        if chosen.get("_indexed_size") and chosen["_indexed_size"] != chosen["size"]:
            raise MediaDecodeError("Inconsistent local size")
        expected_size = ref["expected_size"]
        if kind == "video":
            matching_sizes = {size for digest, size in ref["video_pairs"] if digest == chosen["md5"].lower() and size}
            if not ref["md5_candidates"] and chosen.get("_indexed_size"):
                expected_size = ref["video_pairs"][1][1]
            if matching_sizes:
                if chosen["size"] not in matching_sizes:
                    raise MediaDecodeError("Inconsistent attachment size")
                expected_size = chosen["size"]
        if kind in ("file", "video") and expected_size and expected_size != chosen["size"]:
            raise MediaDecodeError("Inconsistent attachment size")
        if observe is not None and chosen.get("_path") is not None:
            observe(chosen["_path"])
        data = self._read_resource_bytes(chosen, MAX_AUDIO_BYTES if kind == "audio" else MAX_MEDIA_BYTES)
        if not data:
            raise MediaDecodeError("Empty local asset")
        if kind in ("file", "video") and ref["md5_candidates"] and not chosen.get("_verify_md5"):
            expected = chosen["md5"].lower()
            if not re.fullmatch("[a-f0-9]{32}", expected) or hashlib.md5(data).hexdigest() != expected:
                raise MediaDecodeError("Attachment checksum mismatch")
        return data, {
            "kind": kind,
            "variant": chosen["variant"],
            "container": chosen["encrypted_container"],
            "source": "voice_database" if kind == "audio" else "local_cache",
            "source_id": str(source_server_id),
            "original_verified": False,
            "source_sha256": hashlib.sha256(data).hexdigest(),
            **self._file_verification(chosen),
        }

    def media_status(
        self,
        group: str,
        source_server_id: str,
        verify_after_open: bool = False,
    ) -> Dict[str, Any]:
        """Inspect local availability and container format for one media message."""
        msg, ref, resources = self._resolve_message_and_resources(group, source_server_id, status_only=True)
        if msg is None:
            return {
                "schema": "wechat.core.v1",
                "media_schema": "wechat.core.media.v1",
                "recipient": group,
                "server_id": str(source_server_id),
                "found_message": False,
                "media_type": "unknown",
                "media_bytes_available": False,
                "encrypted_container": None,
                "resources": [],
                "acquisition_plan": {"type": "not_found", "verified": False},
            }

        available = [r for r in resources if r["exists_locally"]]
        available_flag = bool(available)
        primary_container = available[0]["encrypted_container"] if available else None
        possible = any(r.get("possible_local_file") for r in resources)
        verification = self._file_verification(resources[0]) if resources else {}
        if not ref["is_media"]:
            plan_type = "not_media"
        elif ref.get("verification_status") == "unverified":
            plan_type = "unverified"
            verification.update(verification_status="unverified", content_verified=False)
        elif possible:
            plan_type = "possible_local_file"
        elif available_flag:
            plan_type = "local_db" if ref["media_type"] == "audio" else "local_cache"
        else:
            plan_type = "remote_download_required"

        return {
            "schema": "wechat.core.v1",
            "media_schema": "wechat.core.media.v1",
            "recipient": group,
            "server_id": str(source_server_id),
            "found_message": True,
            "media_type": ref["media_type"],
            "media_bytes_available": available_flag,
            "primary_variant": available[0]["variant"] if available else None,
            "original_verified": False,
            "encrypted_container": primary_container,
            "resources": [self._public_resource_view(r) for r in resources],
            **verification,
            "acquisition_plan": {
                "type": plan_type,
                "verified": available_flag and verification.get("content_verified", True),
            },
        }

    def _collect_missing_originals(
        self,
        session: str = "",
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
    ) -> list[dict]:
        limit = max(1, min(_safe_int(limit, 50), 200))
        candidates = self.reader.iter_media_messages(
            session=session, since=since, until=until, limit=limit,
            **({"visible": self.visible, "allowed_sessions": None if session else self.sessions()}
               if self.visible else {}),
        )
        items: list[dict] = []
        scan = _AttachmentScan(_LIST_HASH_BYTES)
        for msg in candidates:
            scan.deferred = False
            ref = self.parse_media_reference(msg)
            if not ref["is_media"]:
                continue
            sid = str(msg["server_id"] or "")
            if ref["media_type"] == "audio":
                resources = self._query_voice_candidates(
                    session=msg["session"],
                    server_id=_safe_int(msg.get("server_id"), 0),
                    local_id=_safe_int(msg.get("local_id"), 0),
                    create_time=_safe_int(msg.get("create_time"), 0),
                )
            else:
                resources = self._attachment_candidates(msg["session"], msg, ref, scan)
            present = [r for r in resources if r["exists_locally"] and r["size"] > 0]
            if ref["media_type"] == "image":
                # A thumbnail is always a fallback. An explicit HD size cannot
                # be satisfied by a different variant with the same byte count.
                present = [r for r in present if r["variant"] != "thumb"]
                if ref.get("hd_size"):
                    present = [r for r in present if r["variant"] == "hd" and r["size"] == ref["hd_size"]]
            if present:
                continue
            deferred = scan.deferred or any(r.get("possible_local_file") for r in resources)
            items.append(
                {
                    "verification_status": "unverified" if deferred else "missing",
                    "hash_budget_exhausted": scan.deferred,
                    "session": msg["session"],
                    "server_id": sid,
                    "local_id": msg["local_id"],
                    "media_type": ref["media_type"],
                    "create_time": msg["create_time"],
                    "expected_size": ref.get("expected_size", 0),
                    "md5": ref["md5_candidates"][0] if ref["md5_candidates"] else "",
                }
            )
            if len(items) >= limit:
                break
        return items

    def media_inbox(
        self,
        session: str = "",
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """List missing originals and flag candidates awaiting verification."""
        items = self._collect_missing_originals(
            session=session, since=since, until=until, limit=limit
        )
        return {
            "schema": "wechat.core.v1",
            "media_schema": "wechat.core.media.need-original.v1",
            "items": items,
            **media_list_counts(items),
            "freshness": int(time.time()),
        }

    def media_retention(
        self,
        session: str = "",
        since: int = 0,
        until: Optional[int] = None,
        limit: int = 50,
        retention_seconds: int = 604800,
    ) -> Dict[str, Any]:
        """Only assign retention risk to confirmed missing originals."""
        now = int(time.time())
        window = max(1, _safe_int(retention_seconds, 604800))
        items = self._collect_missing_originals(
            session=session, since=since, until=until, limit=limit
        )
        expired_count = 0
        for item in items:
            if item["verification_status"] == "unverified":
                item["risk_hint"] = "unverified"
                continue
            ctime = _safe_int(item.get("create_time"), 0)
            age = max(0, now - ctime) if ctime > 0 else 0
            if ctime > 0 and age >= window:
                hint = "expired"
                expired_count += 1
            elif ctime > 0 and age >= int(window * 0.75):
                hint = "expiring_soon"
            else:
                hint = "within_window"
            item["age_seconds"] = age
            item["risk_hint"] = hint

        return {
            "schema": "wechat.core.v1",
            "media_schema": "wechat.core.media.retention.v1",
            "items": items,
            **media_list_counts(items),
            "expired": expired_count,
            "retention_seconds": window,
            "freshness": now,
        }

    def export_media(
        self,
        resource_id: str,
        session: str,
        source_server_id: str,
    ) -> Dict[str, Any]:
        """Export unchanged local bytes to private ``media_export_dir``."""
        msg, ref, resources = self._resolve_message_and_resources(session, source_server_id)
        if msg is None or not ref["is_media"]:
            raise FileNotFoundError(
                f"Media message not found for session={session} server_id={source_server_id}"
            )
        chosen = self._pick_resource(resources, resource_id, session, source_server_id)
        raw_bytes = self._read_resource_bytes(chosen)
        digest = hashlib.sha256(raw_bytes).hexdigest()

        raw_fname = chosen.get("file_name") or chosen["resource_id"]
        fname_path = Path(raw_fname)
        stem_safe = _safe_token(fname_path.stem, "media")
        ext_chars = _SAFE_NAME_RE.sub("", fname_path.suffix.lstrip("."))[:16]
        ext_safe = f".{ext_chars}" if ext_chars else ""
        orig_name = f"{stem_safe}{ext_safe}"
        out_name = f"{_safe_token(session, 'chat')}_{_safe_token(source_server_id, '0')}_{orig_name}"
        dest = self._output_scope.destination(
            self.media_export_dir, out_name,
            version="attachment-" + digest,
        )
        publish_media(dest, raw_bytes)

        return {
            "schema": "wechat.core.media.export.v1",
            "exported_path": str(dest),
            "sha256": digest,
            "size": len(raw_bytes),
            "resource_id": chosen["resource_id"],
            "variant": chosen["variant"],
            "original_verified": False,
            "media_type": ref["media_type"],
            **self._file_verification(chosen),
        }

    def _decode_image(self, chosen: dict) -> tuple[bytes, str, str, int, int]:
        raw_bytes = self._read_resource_bytes(chosen)

        container_hint = detect_dat_container(raw_bytes)
        if container_hint == "dat_v2":
            aes_key = self._resolve_aes_key()
            xor_key = self._resolve_xor_key()
        elif container_hint in ("dat_v1", "dat_xor"):
            aes_key = None
            xor_key = self._resolve_explicit_xor_key()
        else:
            aes_key = None
            xor_key = None

        decoded_bytes, container = decode_dat_bytes(
            raw_bytes,
            aes_key=aes_key,
            xor_key=xor_key,
        )
        if decoded_bytes.startswith(b"wxgf"):
            decoded_bytes = decode_wxgf(decoded_bytes)
        fmt, width, height = parse_image_format_and_dimensions(decoded_bytes)
        return decoded_bytes, container, fmt, width, height

    def image_ocr_source(self, session: str, source_server_id: str, variant: str) -> str:
        """Fingerprint higher-ranked local candidates without decoding or publishing them."""
        ranks = {"hd": 0, "standard": 1, "thumb": 2, "unavailable": 3}
        if not ranks.get(variant):
            return variant
        _, _, resources = self._resolve_message_and_resources(session, source_server_id)
        better = []
        for item in resources:
            if not item["exists_locally"] or ranks.get(item.get("variant"), 3) >= ranks[variant]:
                continue
            try:
                info = item["_path"].lstat()
            except FileNotFoundError:
                continue
            better.append((item["variant"], info.st_size, info.st_mtime_ns, info.st_ino))
        if not better:
            return variant

        def stamp(path: Path | None) -> tuple[int, int] | None:
            if path:
                try:
                    info = path.stat()
                    return info.st_ino, info.st_mtime_ns
                except OSError:
                    pass
            return None

        # Keep file generation separate from process capabilities. Never read,
        # derive or fingerprint actual key material during a cache probe.
        binary = wxgf.find_ffmpeg_binary()
        capability = (
            binary, stamp(binary), stamp(self.keys_file),
            bool(self.image_aes_key or get_env("CHATVAULT_IMAGE_AES_KEY")),
            self.image_xor_key is not None or bool(get_env("CHATVAULT_IMAGE_XOR_KEY")),
        )
        files = hashlib.sha256(repr(sorted(better)).encode()).hexdigest()
        decoder = hashlib.sha256(repr(capability).encode()).hexdigest()
        return f"{variant}:{files}:{decoder}"

    def derive_image(
        self,
        resource_id: str,
        session: str,
        source_server_id: str,
    ) -> Dict[str, Any]:
        """Decode a local plain or V1/V2/XOR DAT image without mutating the source."""
        msg, ref, resources = self._resolve_message_and_resources(session, source_server_id)
        if msg is None or ref["media_type"] != "image":
            raise FileNotFoundError(
                f"Image message not found for session={session} server_id={source_server_id}"
            )
        chosen = self._pick_resource(resources, resource_id, session, source_server_id)
        warning = ""
        fallback_from = ""
        try:
            decoded_bytes, container, fmt, width, height = self._decode_image(chosen)
        except MediaDecodeError as exc:
            if isinstance(exc, ImageKeyRequiredError):
                raise
            missing_key = None
            if (resource_id or "").strip() in ("", "default", "primary"):
                for other in resources:
                    if other is chosen or not other["exists_locally"]:
                        continue
                    try:
                        decoded_bytes, container, fmt, width, height = self._decode_image(other)
                    except ImageKeyRequiredError as err:
                        missing_key = err
                        continue
                    except (MediaDecodeError, OSError):
                        continue
                    chosen = other
                    if isinstance(exc, UnsupportedWXGFError):
                        fallback_from = "WXGF"
                    warning = f"Fallback image may have lower resolution. {exc}"
                    break
            if not warning:
                if isinstance(exc, UnsupportedWXGFError):
                    if missing_key:
                        raise missing_key from None
                    raise UnsupportedWXGFError(f"WXGF unavailable. {exc} Use export_media to save the original bytes.") from None
                raise
        ext = _format_extension(fmt)

        stem = _safe_token(Path(chosen["file_name"]).stem or chosen["md5"] or "image", "image")
        out_name = f"{_safe_token(session, 'chat')}_{_safe_token(source_server_id, '0')}_{stem}{ext}"
        digest = hashlib.sha256(decoded_bytes).hexdigest()
        dest = self._output_scope.destination(
            self.decoded_image_dir, out_name,
            version="decoded-" + digest,
        )
        publish_media(dest, decoded_bytes)

        fallback_meta = {}
        if warning:
            if fallback_from:
                fallback_meta["fallback_from"] = fallback_from
            fallback_meta["warning"] = warning
        return {
            "schema": "wechat.core.media.image-derivation.v1",
            **fallback_meta,
            "image_path": str(dest),
            "format": fmt,
            "width": width,
            "height": height,
            "size": len(decoded_bytes),
            "sha256": digest,
            "source_container": container,
            "resource_id": chosen["resource_id"],
            "variant": chosen["variant"],
            "original_verified": False,
        }

    def derive_audio(
        self,
        resource_id: str,
        session: str,
        source_server_id: str,
        sample_rate: int = 16000,
    ) -> Dict[str, Any]:
        """Decode a local SILK v3 or OPUS_RAW_V1 voice message into PCM WAV without mutating source DBs."""
        msg, ref, resources = self._resolve_message_and_resources(session, source_server_id)
        if msg is None or ref["media_type"] != "audio":
            raise FileNotFoundError(
                f"Voice message not found for session={session} server_id={source_server_id}"
            )
        chosen = self._pick_resource(resources, resource_id, session, source_server_id)
        audio_bytes = self._read_resource_bytes(chosen, max_bytes=MAX_AUDIO_BYTES)

        out_name = f"{_safe_token(session, 'chat')}_{_safe_token(source_server_id, '0')}_{_safe_token(chosen.get('_data_index', '0'), '0')}.wav"
        # The decoder computes the digest of the completed WAV, including its sample rate.
        with tempfile.TemporaryDirectory(prefix="wechat-audio-") as tmp:
            wav = Path(tmp) / "clip.wav"
            result = decode_audio_to_wav(audio_bytes, wav, sample_rate=sample_rate)
            dest = self._output_scope.destination(
                self.audio_export_dir, out_name,
                version="audio-" + result["sha256"],
            )
            with wav.open("rb") as source:
                publish_media(dest, source)
        return {
            "schema": "wechat.core.media.audio-derivation.v1",
            **result,
            "wav_path": str(dest),
            "resource_id": chosen["resource_id"],
            "variant": chosen["variant"],
            "original_verified": False,
        }

    def extract_file_text(
        self,
        resource_id: str,
        session: str,
        source_server_id: str,
        *,
        max_chars: int = 50000,
        page_start: int = 1,
        page_limit: int = 20,
    ) -> Dict[str, Any]:
        """Extract bounded text from a locally cached file attachment without mutating source."""
        msg, ref, resources = self._resolve_message_and_resources(session, source_server_id)
        if msg is None or ref["media_type"] != "file":
            raise FileNotFoundError(
                f"File message not found for session={session} server_id={source_server_id}"
            )
        chosen = self._pick_resource(resources, resource_id, session, source_server_id)
        disk_path = chosen.get("_path")
        if disk_path is None:
            raise FileNotFoundError(
                f"Local file path unavailable for session={session} server_id={source_server_id}"
            )
        file_p = Path(disk_path)
        if file_p.is_symlink():
            raise MediaDecodeError("Symlinked attachment file is not permitted")
        if self.wechat_base_dir is not None:
            base_resolved = self.wechat_base_dir.resolve()
            if not file_p.resolve().is_relative_to(base_resolved):
                raise MediaDecodeError("Attachment file path escapes WeChat base directory")
        doc_res = extract_document_text(
            file_p,
            max_chars=max_chars,
            page_start=page_start,
            page_limit=page_limit,
        )
        return {
            "schema": "wechat.core.media.document-text.v1",
            "resource_id": chosen["resource_id"],
            "variant": chosen["variant"],
            "original_verified": False,
            "file_name": chosen["file_name"],
            **doc_res,
            **self._file_verification(chosen),
        }


_INLINE_MIME_BY_FORMAT = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
}


def _resize_inline_image_with_pillow(
    raw: bytes,
    attempts: Sequence[Tuple[int, int]],
    max_bytes: int,
) -> Tuple[bool, Optional[Tuple[bytes, str, int, int]]]:
    """Optional Pillow resize fallback for non-macOS (or when sips is unavailable).

    Returns ``(pillow_available, resized_tuple_or_none)``.
    """
    try:
        from PIL import Image, ImageOps  # type: ignore[import-not-found]
    except ImportError:
        return False, None

    try:
        with Image.open(io.BytesIO(raw)) as opened:
            try:
                base = ImageOps.exif_transpose(opened)
            except Exception:
                base = opened
            if base.mode in ("RGBA", "LA") or (base.mode == "P" and "transparency" in base.info):
                rgba = base.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb_img = bg
            elif base.mode != "RGB":
                rgb_img = base.convert("RGB")
            else:
                rgb_img = base.copy()
    except Exception:
        return True, None

    resampling = getattr(Image, "Resampling", Image)
    lanczos = getattr(resampling, "LANCZOS", getattr(Image, "ANTIALIAS", 1))

    for target_dim, quality in attempts:
        candidate = rgb_img.copy()
        candidate.thumbnail((target_dim, target_dim), lanczos)
        buf = io.BytesIO()
        try:
            candidate.save(buf, format="JPEG", quality=quality, optimize=True)
        except Exception:
            continue
        resized_bytes = buf.getvalue()
        if len(resized_bytes) <= max_bytes:
            out_fmt, out_w, out_h = parse_image_format_and_dimensions(resized_bytes)
            if out_w <= 0 or out_h <= 0:
                out_w, out_h = candidate.size
            out_mime = _INLINE_MIME_BY_FORMAT.get(out_fmt, "image/jpeg")
            return True, (resized_bytes, out_mime, out_w, out_h)

    return True, None


def prepare_inline_image(
    image_path: Path | str,
    *,
    max_dimension: int = 1280,
    max_bytes: int = 1_048_576,
) -> Tuple[bytes, str, int, int, bool]:
    """Read and optionally resize a local decoded image for bounded MCP ImageContent return."""
    p = Path(image_path)
    raw = _read_file_safe(p, MAX_MEDIA_BYTES)
    fmt, width, height = parse_image_format_and_dimensions(raw)
    eff_dim = max(128, min(int(max_dimension), 2048))
    eff_max_bytes = max(4096, int(max_bytes))

    mime = _INLINE_MIME_BY_FORMAT.get(fmt)
    if fmt in ("WXGF", "UNKNOWN") or (mime is None and fmt != "BMP"):
        raise MediaDecodeError(f"Image format {fmt!r} cannot be returned as inline MCP ImageContent")

    needs_resize = (
        mime is None
        or (width > 0 and height > 0 and max(width, height) > eff_dim)
        or len(raw) > eff_max_bytes
    )
    if not needs_resize and mime is not None:
        return raw, mime, width, height, False

    attempts = [
        (eff_dim, 82),
        (min(eff_dim, 800), 60),
        (min(eff_dim, 512), 45),
    ]
    resizer_available = False

    if sys.platform == "darwin":
        sips_bin = "/usr/bin/sips" if Path("/usr/bin/sips").is_file() else (shutil.which("sips") or "")
        if sips_bin:
            resizer_available = True
            with tempfile.TemporaryDirectory(prefix="wechat-sips-") as tmp_dir:
                os.chmod(tmp_dir, 0o700)
                # Resize the already-validated snapshot so a swapped/special source path is never followed.
                sips_input = Path(tmp_dir) / f"input{_format_extension(fmt)}"
                sips_input.write_bytes(raw)
                try:
                    os.chmod(sips_input, 0o600)
                except OSError:
                    pass
                for idx, (target_dim, quality) in enumerate(attempts):
                    out_path = Path(tmp_dir) / f"inline_{idx}.jpg"
                    proc = subprocess.run(
                        [
                            sips_bin,
                            "-Z",
                            str(target_dim),
                            "-s",
                            "format",
                            "jpeg",
                            "-s",
                            "formatOptions",
                            str(quality),
                            str(sips_input),
                            "--out",
                            str(out_path),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    if proc.returncode != 0 or out_path.is_symlink() or not out_path.is_file():
                        continue
                    resized_bytes = _read_file_safe(out_path, MAX_MEDIA_BYTES)
                    if len(resized_bytes) <= eff_max_bytes:
                        out_fmt, out_w, out_h = parse_image_format_and_dimensions(resized_bytes)
                        out_mime = _INLINE_MIME_BY_FORMAT.get(out_fmt, "image/jpeg")
                        return resized_bytes, out_mime, out_w, out_h, True

    pillow_available, pillow_result = _resize_inline_image_with_pillow(raw, attempts, eff_max_bytes)
    if pillow_result is not None:
        resized_bytes, out_mime, out_w, out_h = pillow_result
        return resized_bytes, out_mime, out_w, out_h, True
    resizer_available = resizer_available or pillow_available

    if not resizer_available:
        if mime is not None and len(raw) <= eff_max_bytes:
            return raw, mime, width, height, False
        raise MediaDecodeError(
            "Decoded image exceeds inline MCP limit and no image resizer (macOS sips or Pillow) is available"
        )

    raise MediaDecodeError("Decoded image exceeds inline MCP byte cap even after resizing")

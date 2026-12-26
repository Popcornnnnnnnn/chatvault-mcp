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

"""Read Moments (朋友圈) from the decrypted ``sns/sns.db`` snapshot."""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import stat
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

from chatvault_mcp.db.doc_parser import safe_xml_fromstring
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import media_crypto, sns_crypto
from .media_output import ExportConflict, MediaScope, publish_media
from .shards import sqlite_file_fingerprint
from ..private_files import reject_path_symlinks

_MAX_CACHED_MOMENTS_POSTS = 20_000
_MAX_CACHED_MOMENTS_XML_BYTES = 32 * 1024 * 1024

_MEDIA_TYPES = {
    "0": "link_thumb",
    "1": "image",
    "2": "image",
    "3": "audio",
    "4": "video_link",
    "5": "audio",
    "6": "video",
}
_FINDER_MEDIA_TYPES = {"2": "image", "4": "video"}
_CONTENT_TYPES: Dict[int, str] = {
    1: "image",
    2: "text",
    3: "link",
    4: "music",
    5: "video_link",
    7: "media",
    15: "video",
    28: "finder_feed",
    34: "finder_live",
    42: "music",
    54: "live_photo",
}
_SENSITIVE_URL_KEY_SUBSTRINGS = ("key", "token", "secret", "ticket", "auth", "sig", "chksm")
_HEX2_RE = re.compile(r"^[0-9a-fA-F]{2}$")
_HEX30_RE = re.compile(r"^[0-9a-fA-F]{30}$")
MAX_MOMENTS_BYTES = 100 * 1024 * 1024  # 100 MiB safety limit for Moments media fetch


def _coerce_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _check_global_ip(addr_str: str) -> None:
    ip = ipaddress.ip_address(addr_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        (not ip.is_global)
        or ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        raise ValueError("Blocked non-global Moments media IP address")


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlsplit((url or "").strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported Moments media URL scheme: {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL userinfo is not permitted in Moments media URL")
    host = (parsed.hostname or "").strip().rstrip(".")
    if not host:
        raise ValueError("Missing hostname in Moments media URL")
    port = parsed.port

    low_host = host.lower()
    if low_host in ("localhost", "localhost.localdomain") or low_host.endswith(".localhost"):
        raise ValueError("Blocked local Moments media hostname")

    try:
        _check_global_ip(host)
    except ValueError as exc:
        if "Blocked non-global" in str(exc):
            raise
        # Host is a DNS name rather than a literal IP; resolve if available
        try:
            infos = socket.getaddrinfo(
                host,
                port or (443 if scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror:
            infos = []
        for _fam, _stype, _proto, _canon, sockaddr in infos:
            ip_part = str(sockaddr[0]).split("%", 1)[0]
            _check_global_ip(ip_part)

    return urllib.parse.urlunsplit(
        (scheme, parsed.netloc, parsed.path, parsed.query, parsed.fragment)
    )


def _same_version(expected: os.stat_result, current: os.stat_result) -> bool:
    same = (
        os.path.samestat(expected, current)
        and expected.st_size == current.st_size
        and expected.st_mtime_ns == current.st_mtime_ns
    )
    if os.name == "posix":
        return same and expected.st_ctime_ns == current.st_ctime_ns
    return same


def _read_regular_bounded(path: Path, max_bytes: int, expected: os.stat_result) -> bytes:
    reject_path_symlinks(path)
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
        if not stat.S_ISREG(info.st_mode) or not _same_version(expected, info):
            raise OSError("Expected a regular file in Moments media cache")
        if info.st_size > max_bytes:
            raise ValueError("Moments cached media exceeds maximum size limit")
        data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Moments cached media exceeds maximum size limit")
        after_fd = os.fstat(fh.fileno())
        if (
            len(data) != info.st_size
            or (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            != (after_fd.st_size, after_fd.st_mtime_ns, after_fd.st_ctime_ns)
            or not _same_version(info, path.lstat())
        ):
            raise OSError("Moments cached media changed during read")
        return data


def _text(element: Optional[ET.Element], tag: str) -> str:
    if element is None:
        return ""
    child = element.find(tag)
    return child.text if child is not None and child.text is not None else ""


def _format_time(ts: int) -> str:
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return ""


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return default


def _sanitize_content_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
        if not parts.query:
            return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        safe_q = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not any(sub in k.strip().lower() for sub in _SENSITIVE_URL_KEY_SUBSTRINGS)
        ]
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(safe_q), "")
        )
    except Exception:
        return raw.split("?", 1)[0].split("#", 1)[0]


def _parse_local_comments(local: Optional[ET.Element]) -> List[Dict[str, Any]]:
    if local is None:
        return []
    cl = local.find("comment_user_list")
    if cl is None:
        return []
    comments: List[Dict[str, Any]] = []
    for item in cl.findall("user_comment"):
        if (_text(item, "b_deleted").strip() or "0") != "0":
            continue
        cid64 = _text(item, "comment_64id").strip()
        cid = cid64 if cid64 and cid64 != "0" else _text(item, "comment_id").strip()
        ref64 = _text(item, "ref_comment_64id").strip()
        ref_id = ref64 if ref64 and ref64 != "0" else _text(item, "ref_comment_id").strip()
        if ref_id == "0":
            ref_id = ""
        ct = _safe_int(_text(item, "create_time"), 0)
        img_list = item.find("imagelist")
        emoji_list = item.find("emojilist")
        has_img = (
            (img_list is not None and len(img_list) > 0)
            or _safe_int(_text(item, "comment_imageinfo_count"), 0) > 0
        )
        has_emoji = (
            (emoji_list is not None and len(emoji_list) > 0)
            or _safe_int(_text(item, "comment_emojiinfo_count"), 0) > 0
        )
        comments.append(
            {
                "id": cid,
                "user_name": _text(item, "username").strip(),
                "nickname": _text(item, "nickname").strip(),
                "text": _text(item, "content"),
                "create_time": ct,
                "time": _format_time(ct),
                "reply_to": _text(item, "ref_username").strip(),
                "reply_comment_id": ref_id,
                "content_type": _safe_int(_text(item, "comment_content_type"), 0),
                "has_image": has_img,
                "has_emoji": has_emoji,
            }
        )
    return comments


def _parse_local_likes(local: Optional[ET.Element]) -> List[Dict[str, Any]]:
    if local is None:
        return []
    ll = local.find("like_user_list")
    if ll is None:
        return []
    likes: List[Dict[str, Any]] = []
    for item in ll.findall("user_comment"):
        if (_text(item, "b_deleted").strip() or "0") != "0":
            continue
        ct = _safe_int(_text(item, "create_time"), 0)
        likes.append(
            {
                "user_name": _text(item, "username").strip(),
                "nickname": _text(item, "nickname").strip(),
                "create_time": ct,
                "time": _format_time(ct),
            }
        )
    return likes


class MomentsReader:
    """Query the decrypted SnsTimeLine table."""

    def __init__(
        self,
        decrypted_dir: Optional[Path | str],
        container_dir: Optional[Path | str] = None,
        *,
        account_id: str | None = None,
        image_aes_key: Optional[str] = None,
        image_xor_key: Optional[int] = None,
        keys_file: Optional[Path | str] = None,
    ) -> None:
        base = Path(decrypted_dir) if decrypted_dir else Path("decrypted")
        self.db_path = base / "sns" / "sns.db"
        self.container_dir = Path(container_dir) if container_dir is not None else None
        self._account_id = account_id
        self.image_aes_key = image_aes_key
        self.image_xor_key = image_xor_key
        self.keys_file = Path(keys_file) if keys_file is not None else None
        self._derived_image_keys: Optional[Dict[str, Any]] = None
        self._derived_image_keys_checked = False
        self._output_scope = MediaScope(self.container_dir, base, account_id)
        self._lock = threading.RLock()
        self._cache_fp: Optional[tuple] = None
        self._cached_posts: Optional[List[Dict[str, Any]]] = None

    def _db_fingerprint(self) -> Optional[tuple]:
        if self.db_path.is_symlink() or self.db_path.parent.is_symlink() or not self.db_path.is_file():
            return None
        fp = sqlite_file_fingerprint(self.db_path)
        if fp[0][5] < 0:
            return None
        return fp

    def _resolve_image_keys(self) -> Tuple[Optional[str], Optional[int]]:
        aes_key = self.image_aes_key
        xor_key = self.image_xor_key
        if (aes_key is None or xor_key is None) and self.keys_file is not None:
            try:
                kf = self.keys_file
                if not kf.is_symlink() and kf.is_file():
                    data = json.loads(kf.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        if aes_key is None:
                            raw_aes = data.get("_image_aes_key") or data.get("image_aes_key")
                            if isinstance(raw_aes, str) and raw_aes.strip():
                                aes_key = raw_aes.strip()
                        if xor_key is None:
                            raw_xor = (
                                data.get("_image_xor_key")
                                if data.get("_image_xor_key") is not None
                                else data.get("image_xor_key")
                            )
                            if isinstance(raw_xor, int) and not isinstance(raw_xor, bool):
                                xor_key = raw_xor
            except (OSError, ValueError):
                pass
        if (aes_key is None or xor_key is None) and not self._derived_image_keys_checked:
            self._derived_image_keys_checked = True
            root = self._container_root()
            if root is not None:
                try:
                    from ..crypto.image_keys import derive_v2_image_keys

                    self._derived_image_keys = derive_v2_image_keys(
                        root, wxid=self._account_id
                    )
                except Exception:
                    self._derived_image_keys = None
        if self._derived_image_keys:
            if aes_key is None and isinstance(self._derived_image_keys.get("image_aes_key"), str):
                aes_key = self._derived_image_keys["image_aes_key"]
            if xor_key is None and isinstance(self._derived_image_keys.get("image_xor_key"), int):
                xor_key = self._derived_image_keys["image_xor_key"]
        return aes_key, xor_key

    def _connect(self) -> Optional[sqlite3.Connection]:
        if self.db_path.is_symlink() or self.db_path.parent.is_symlink() or not self.db_path.is_file():
            return None
        try:
            return sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
        except sqlite3.Error:
            return None

    @staticmethod
    def _parse(tid: int, user_name: Any, content: Any) -> Optional[Dict[str, Any]]:
        user_str = _coerce_text(user_name)
        content_str = _coerce_text(content)
        try:
            root = safe_xml_fromstring(content_str, max_bytes=512 * 1024)
        except (ET.ParseError, expat.ExpatError, TypeError, ValueError, RecursionError):
            return None
        obj = root.find("TimelineObject")
        if obj is None:
            return None
        local = root.find("LocalExtraInfo")
        try:
            create_time = int(_text(obj, "createTime") or 0)
        except ValueError:
            return None

        cobj = obj.find("ContentObject")
        content_type_raw = _text(cobj, "type").strip() if cobj is not None else ""
        content_type = _safe_int(content_type_raw, 0) if content_type_raw else None
        content_type_name = (
            _CONTENT_TYPES.get(content_type, f"type_{content_type}")
            if content_type is not None
            else ""
        )
        title = _text(cobj, "title").strip() if cobj is not None else ""
        description = _text(cobj, "description").strip() if cobj is not None else ""
        content_url = (
            _sanitize_content_url(_text(cobj, "contentUrl"))
            if cobj is not None
            else ""
        )

        finder: Optional[Dict[str, Any]] = None
        if cobj is not None:
            ff = cobj.find("finderFeed")
            fl = cobj.find("finderLive")
            if ff is not None:
                ff_desc = _text(ff, "desc").strip()
                ff_nick = _text(ff, "nickname").strip()
                finder = {
                    "kind": "feed",
                    "nickname": ff_nick,
                    "description": ff_desc,
                    "username": _text(ff, "username").strip(),
                }
                if not description and ff_desc:
                    description = ff_desc
            elif fl is not None:
                fl_desc = _text(fl, "desc").strip()
                fl_nick = _text(fl, "nickname").strip()
                fl_media = fl.find("media")
                finder = {
                    "kind": "live",
                    "nickname": fl_nick,
                    "description": fl_desc,
                    "username": _text(fl, "finderUsername").strip(),
                }
                cover = _text(fl_media, "coverUrl").strip() if fl_media is not None else ""
                if cover:
                    finder["cover_url"] = _sanitize_content_url(cover)
                if not description and fl_desc:
                    description = fl_desc

        music: Optional[Dict[str, Any]] = None
        if cobj is not None:
            ms = cobj.find("musicShareItem")
            if ms is not None:
                singer = _text(ms, "mvSingerName").strip()
                album = _text(ms, "mvAlbumName").strip()
                dur = _safe_int(_text(ms, "musicDuration"), 0)
                if singer or album or dur:
                    music = {
                        "singer": singer,
                        "album": album,
                        "duration": dur or None,
                    }

        media: List[Dict[str, Any]] = []
        # 1. Direct ContentObject/mediaList/media
        direct_media_nodes = (
            cobj.findall("mediaList/media") if cobj is not None else obj.findall(".//mediaList/media")
        )
        for item in direct_media_nodes:
            url_el = item.find("url")
            thumb_el = item.find("thumb")
            url = url_el.text if url_el is not None and url_el.text else ""
            thumb = thumb_el.text if thumb_el is not None and thumb_el.text else ""
            if not url and not thumb:
                continue
            media_type = _text(item, "type").strip()
            entry: Dict[str, Any] = {
                "id": _text(item, "id"),
                "type": _MEDIA_TYPES.get(media_type, media_type or "unknown"),
                "url": url,
                "thumb": thumb,
                "token": url_el.get("token") if url_el is not None else None,
                "thumb_token": thumb_el.get("token") if thumb_el is not None else None,
                "key": url_el.get("key") if url_el is not None else None,
                "thumb_key": thumb_el.get("key") if thumb_el is not None else None,
                "enc_idx": url_el.get("enc_idx") if url_el is not None else None,
                "md5": url_el.get("md5") if url_el is not None else None,
            }
            video_md5 = url_el.get("videomd5") if url_el is not None else None
            if video_md5:
                entry["videomd5"] = video_md5
            lp = item.find("LivePhoto/liveMedia")
            if lp is not None:
                lp_url_el = lp.find("url")
                lp_thumb_el = lp.find("thumb")
                lp_url = lp_url_el.text if lp_url_el is not None and lp_url_el.text else ""
                lp_thumb = lp_thumb_el.text if lp_thumb_el is not None and lp_thumb_el.text else ""
                if lp_url or lp_thumb:
                    entry["live_photo"] = {
                        "id": _text(lp, "id"),
                        "url": lp_url,
                        "thumb": lp_thumb,
                        "md5": lp_url_el.get("md5") if lp_url_el is not None else None,
                        "video_size": _safe_int(_text(lp, "videoSize"), 0) or None,
                        "duration": _text(lp, "videoDuration").strip() or None,
                        "key": lp_url_el.get("key") if lp_url_el is not None else None,
                        "token": lp_url_el.get("token") if lp_url_el is not None else None,
                        "thumb_token": lp_thumb_el.get("token") if lp_thumb_el is not None else None,
                    }
            media.append(entry)

        # 2. FinderFeed mediaList/media (uses mediaType / thumbUrl / coverUrl)
        if cobj is not None:
            for item in cobj.findall("finderFeed/mediaList/media"):
                url = _text(item, "url").strip()
                thumb = (
                    _text(item, "thumbUrl").strip()
                    or _text(item, "coverUrl").strip()
                    or _text(item, "fullCoverUrl").strip()
                )
                if not url and not thumb:
                    continue
                fm_type = _text(item, "mediaType").strip()
                media.append(
                    {
                        "id": _text(item, "id"),
                        "type": _FINDER_MEDIA_TYPES.get(fm_type, fm_type or "unknown"),
                        "url": url,
                        "thumb": thumb,
                        "token": None,
                        "thumb_token": None,
                        "key": None,
                        "thumb_key": None,
                        "enc_idx": None,
                        "md5": None,
                    }
                )

        location = None
        loc = obj.find("location")
        if loc is not None:
            lat, lon = loc.get("latitude"), loc.get("longitude")
            poi_name = (loc.get("poiName") or "").strip()
            city = (loc.get("city") or "").strip()
            address = (loc.get("poiAddress") or loc.get("poiAddressName") or "").strip()
            country = (loc.get("country") or "").strip()
            has_coords = lat not in (None, "", "0", "0.0") or lon not in (None, "", "0", "0.0")
            if has_coords or poi_name or city or address or country:
                location = {"latitude": lat, "longitude": lon}
                if poi_name:
                    location["name"] = poi_name
                if city:
                    location["city"] = city
                if address:
                    location["address"] = address
                if country:
                    location["country"] = country

        enc_el = obj.find(".//enc")
        enc_key = enc_el.get("key") if enc_el is not None else None
        comments = _parse_local_comments(local)
        likes = _parse_local_likes(local)
        result: Dict[str, Any] = {
            "tid": tid,
            "id": _text(obj, "id"),
            "user_name": _text(obj, "username") or user_str or "",
            "nickname": _text(local, "nickname") if local is not None else "",
            "text": _text(obj, "contentDesc"),
            "title": title,
            "description": description,
            "url": content_url,
            "content_type": content_type,
            "content_type_name": content_type_name,
            "create_time": create_time,
            "time": _format_time(create_time),
            "media": media,
            "location": location,
            "comments": comments,
            "comment_count": len(comments),
            "likes": likes,
            "like_count": len(likes),
            "enc_key": enc_key,
        }
        if finder is not None:
            result["finder"] = finder
        if music is not None:
            result["music"] = music
        return result

    def _all(self) -> List[Dict[str, Any]]:
        fp = self._db_fingerprint()
        if fp is None:
            return []
        with self._lock:
            if self._cached_posts is not None and self._cache_fp == fp:
                return self._cached_posts

        connection = self._connect()
        if connection is None:
            return []
        posts: List[Dict[str, Any]] = []
        raw_bytes = 0
        try:
            cursor = connection.execute("SELECT tid, user_name, content FROM SnsTimeLine")
            for tid, user_name, content in cursor:
                if isinstance(content, (str, bytes)):
                    raw_bytes += len(content)
                try:
                    parsed = self._parse(int(tid), user_name or "", content or "")
                except (TypeError, ValueError):
                    continue
                if parsed is not None:
                    posts.append(parsed)
        except sqlite3.Error:
            return []
        finally:
            connection.close()
        posts.sort(key=lambda post: (post["create_time"], post["tid"]), reverse=True)
        if (
            len(posts) <= _MAX_CACHED_MOMENTS_POSTS
            and raw_bytes <= _MAX_CACHED_MOMENTS_XML_BYTES
        ):
            with self._lock:
                if fp == self._db_fingerprint():
                    self._cache_fp = fp
                    self._cached_posts = posts
        return posts

    @staticmethod
    def _public_post(post: Dict[str, Any]) -> Dict[str, Any]:
        """Strip internal decryption seeds and signed CDN tokens from read responses.

        Returns an independent deep copy so callers cannot mutate cached posts
        (including nested comments, likes, location, finder, music, and media).
        """
        clean: Dict[str, Any] = {}
        for k, v in post.items():
            if k in ("enc_key", "media"):
                continue
            clean[k] = copy.deepcopy(v) if isinstance(v, (dict, list)) else v
        clean_media: List[Dict[str, Any]] = []
        for item in post.get("media", []):
            m: Dict[str, Any] = {}
            for k, v in item.items():
                if k in ("key", "thumb_key", "token", "thumb_token"):
                    continue
                if k == "live_photo" and isinstance(v, dict):
                    m[k] = {
                        lk: copy.deepcopy(lv) if isinstance(lv, (dict, list)) else lv
                        for lk, lv in v.items()
                        if lk not in ("key", "token", "thumb_token")
                    }
                else:
                    m[k] = copy.deepcopy(v) if isinstance(v, (dict, list)) else v
            clean_media.append(m)
        clean["media"] = clean_media
        return clean

    def posts(
        self,
        limit: int = 20,
        offset: int = 0,
        user: Optional[str] = None,
        since: int = 0,
        until: Optional[int] = None,
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        filtered = []
        for post in self._all():
            if user and user not in (post["user_name"], post["nickname"]):
                continue
            if post["create_time"] < since:
                continue
            if until is not None and post["create_time"] > until:
                continue
            filtered.append(self._public_post(post))
        page = filtered[offset : offset + limit]
        return {
            "schema": "wechat.core.v1",
            "posts": page,
            "total": len(filtered),
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < len(filtered),
            "freshness": int(time.time()),
        }

    def search(self, query: str, limit: int = 20, offset: int = 0, user: Optional[str] = None) -> Dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        needle = (query or "").lower()
        matches = []
        if needle:
            for post in self._all():
                if user and user not in (post["user_name"], post["nickname"]):
                    continue
                finder = post.get("finder") or {}
                music = post.get("music") or {}
                loc = post.get("location") or {}
                haystack = " ".join(
                    [
                        post.get("text", ""),
                        post.get("title", ""),
                        post.get("description", ""),
                        post.get("nickname", ""),
                        post.get("user_name", ""),
                        finder.get("nickname", "") if isinstance(finder, dict) else "",
                        finder.get("description", "") if isinstance(finder, dict) else "",
                        music.get("singer", "") if isinstance(music, dict) else "",
                        music.get("album", "") if isinstance(music, dict) else "",
                        loc.get("name", "") if isinstance(loc, dict) else "",
                        loc.get("city", "") if isinstance(loc, dict) else "",
                    ]
                ).lower()
                if needle in haystack:
                    matches.append(self._public_post(post))
        page = matches[offset : offset + limit]
        return {
            "schema": "wechat.core.v1",
            "query": query,
            "posts": page,
            "matches": len(matches),
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < len(matches),
        }

    # ------------------------------------------------------------------
    # Media export
    # ------------------------------------------------------------------
    def _container_root(self) -> Optional[Path]:
        # A snapshot by itself gives no authority to pick a local account.
        if self.container_dir is None:
            return None
        try:
            root = reject_path_symlinks(self.container_dir)
            return root if root.is_dir() else None
        except OSError:
            return None

    def cache_media(self) -> List[Dict[str, Any]]:
        """Locally cached Moments media (profile covers, cached images, and videos)."""
        root = self._container_root()
        items: List[Dict[str, Any]] = []
        if root is None or root.is_symlink() or not root.is_dir():
            return items
        root_resolved = root.resolve()

        bus_dir = root / "business"
        sns_dir = bus_dir / "sns"
        bkg = sns_dir / "bkg"
        if (
            not bus_dir.is_symlink()
            and not sns_dir.is_symlink()
            and not bkg.is_symlink()
            and bkg.is_dir()
        ):
            for dirpath, dirs, files in os.walk(bkg, followlinks=False):
                dirs[:] = sorted(d for d in dirs if not (Path(dirpath) / d).is_symlink())
                for name in sorted(files):
                    path = Path(dirpath) / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    try:
                        if not path.resolve().is_relative_to(root_resolved):
                            continue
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
                            continue
                        with fh:
                            st = os.fstat(fh.fileno())
                            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MOMENTS_BYTES:
                                continue
                            if fh.read(3) != b"\xff\xd8\xff":
                                continue
                        items.append(
                            {
                                "kind": "image",
                                "path": str(path),
                                "bytes": st.st_size,
                                "container": "plain",
                                "encrypted": False,
                            }
                        )
                    except OSError:
                        continue

        cache_dir = root / "cache"
        if not cache_dir.is_symlink() and cache_dir.is_dir():
            for dirpath, dirs, files in os.walk(cache_dir, followlinks=False):
                # Walk month subdirectories in reverse chronological order so recent cache appears first.
                reverse_dirs = Path(dirpath) == cache_dir
                dirs[:] = sorted(
                    (d for d in dirs if not (Path(dirpath) / d).is_symlink()),
                    reverse=reverse_dirs,
                )
                posix_dir = Path(dirpath).as_posix()
                is_sns_video = "Sns/Video" in posix_dir
                is_sns_img = "Sns/Img" in posix_dir
                if not (is_sns_video or is_sns_img):
                    continue
                for name in sorted(files):
                    path = Path(dirpath) / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    if is_sns_video:
                        if not (name.endswith(".mp4") or name.endswith(".jpg")):
                            continue
                        try:
                            if not path.resolve().is_relative_to(root_resolved):
                                continue
                            st = os.lstat(path)
                            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MOMENTS_BYTES:
                                continue
                            kind = "video" if name.endswith(".mp4") else "video_cover"
                            items.append(
                                {
                                    "kind": kind,
                                    "path": str(path),
                                    "bytes": st.st_size,
                                    "container": "plain",
                                    "encrypted": False,
                                }
                            )
                        except OSError:
                            continue
                    elif is_sns_img:
                        try:
                            if not path.resolve().is_relative_to(root_resolved):
                                continue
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
                                continue
                            with fh:
                                st = os.fstat(fh.fileno())
                                if (
                                    not stat.S_ISREG(st.st_mode)
                                    or st.st_size == 0
                                    or st.st_size > MAX_MOMENTS_BYTES
                                ):
                                    continue
                                head = fh.read(16)
                            if head.startswith(media_crypto.V2_MAGIC):
                                container = "dat_v2"
                                encrypted = True
                            elif head.startswith(media_crypto.V1_MAGIC):
                                container = "dat_v1"
                                encrypted = True
                            elif media_crypto.sniff_plain_image_format(head) is not None:
                                container = "plain"
                                encrypted = False
                            else:
                                continue
                            items.append(
                                {
                                    "kind": "image",
                                    "path": str(path),
                                    "bytes": st.st_size,
                                    "container": container,
                                    "encrypted": encrypted,
                                }
                            )
                        except OSError:
                            continue
        return items

    def export_cache(
        self,
        output_dir: Path | str,
        limit: int = 20,
        *,
        item_filter: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> Dict[str, Any]:
        out_raw = Path(output_dir)
        if out_raw.is_symlink():
            raise ValueError("Symlink output directory not permitted")
        out = reject_path_symlinks(out_raw)
        eff_limit = max(1, int(limit))
        exported: List[Dict[str, Any]] = []
        failures = 0
        root = self._container_root()
        if root is None:
            return {
                "schema": "wechat.core.v1", "exported": [], "count": 0,
                "status": "unavailable", "reason": "cache_source_unavailable",
            }
        origin = root.lstat()
        resolved_keys: Optional[Tuple[Optional[str], Optional[int]]] = None
        for item in self.cache_media():
            if len(exported) >= eff_limit:
                break
            source = Path(item["path"])
            if not source.is_relative_to(root):
                continue
            try:
                selected = reject_path_symlinks(source).lstat()
            except OSError:
                continue
            if not stat.S_ISREG(selected.st_mode) or selected.st_size != item["bytes"]:
                continue
            if item_filter is not None and not item_filter(item):
                continue
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", source.name).lstrip(".")
            if not safe_name:
                failures += 1
                continue
            try:
                if not os.path.samestat(origin, root.lstat()):
                    failures += 1
                    break
                payload = _read_regular_bounded(source, MAX_MOMENTS_BYTES, selected)
                if not os.path.samestat(origin, reject_path_symlinks(root).lstat()):
                    failures += 1
                    break
                decrypted = False
                if item.get("encrypted"):
                    if resolved_keys is None:
                        resolved_keys = self._resolve_image_keys()
                    aes_key, xor_key = resolved_keys
                    payload, ext = sns_crypto.decode_sns_cache_image(
                        payload, aes_key=aes_key, xor_key=xor_key
                    )
                    decrypted = True
                    if not Path(safe_name).suffix:
                        if _HEX2_RE.match(source.parent.name) and _HEX30_RE.match(safe_name):
                            safe_name = f"{source.parent.name.lower()}{safe_name.lower()}.{ext}"
                        else:
                            safe_name = f"{safe_name}.{ext}"
                elif (
                    "Sns/Img" in source.as_posix()
                    and not Path(safe_name).suffix
                ):
                    ext = sns_crypto.sniff_image(payload) or "jpg"
                    if _HEX2_RE.match(source.parent.name) and _HEX30_RE.match(safe_name):
                        safe_name = f"{source.parent.name.lower()}{safe_name.lower()}.{ext}"
                    else:
                        safe_name = f"{safe_name}.{ext}"
                destination = self._output_scope.destination(
                    out, safe_name,
                    version="cache-" + hashlib.sha256(payload).hexdigest(),
                )
                publish_media(destination, payload)
                entry: Dict[str, Any] = {
                    "kind": item["kind"],
                    "path": str(destination),
                    "bytes": len(payload),
                }
                if decrypted:
                    entry["decrypted"] = True
                exported.append(entry)
            except (OSError, ValueError):
                failures += 1
        result = {"schema": "wechat.core.v1", "exported": exported, "count": len(exported)}
        if failures:
            result.update(
                status="partial" if exported else "unavailable",
                reason="cache_export_failed",
                failed_count=failures,
            )
        return result

    @staticmethod
    def _strip_url_query(url: str) -> str:
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

    @staticmethod
    def _fetch(url: str, token: Optional[str] = None, timeout: float = 30) -> bytes:
        import urllib.request

        normalized_url = _validate_http_url(url)

        class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                joined = urllib.parse.urljoin(req.full_url, newurl)
                validated = _validate_http_url(joined)
                old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").lower()
                new_parts = urllib.parse.urlsplit(validated)
                new_host = (new_parts.hostname or "").lower()
                if new_host != old_host and new_parts.query:
                    safe_q = [
                        (k, v)
                        for k, v in urllib.parse.parse_qsl(new_parts.query, keep_blank_values=True)
                        if k.lower() != "token"
                    ]
                    validated = urllib.parse.urlunsplit((
                        new_parts.scheme,
                        new_parts.netloc,
                        new_parts.path,
                        urllib.parse.urlencode(safe_q),
                        new_parts.fragment,
                    ))
                new_req = super().redirect_request(req, fp, code, msg, headers, validated)
                if new_req is not None and new_host != old_host:
                    for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                        for hkey in list(hdr_dict.keys()):
                            if hkey.lower() in ("authorization", "cookie", "proxy-authorization"):
                                hdr_dict.pop(hkey, None)
                return new_req

        opener = urllib.request.build_opener(_SafeRedirectHandler())
        candidates = [normalized_url]
        if normalized_url.startswith("http://"):
            candidates.insert(0, "https://" + normalized_url[len("http://"):])
        last_error: Optional[Exception] = None
        for base in candidates:
            target = base
            if token:
                b_parts = urllib.parse.urlsplit(base)
                tok_q = f"token={urllib.parse.quote(str(token), safe='')}&idx=1"
                new_q = f"{b_parts.query}&{tok_q}" if b_parts.query else tok_q
                target = urllib.parse.urlunsplit(
                    (b_parts.scheme, b_parts.netloc, b_parts.path, new_q, b_parts.fragment)
                )
            request = urllib.request.Request(
                target,
                headers={
                    "User-Agent": "MicroMessenger Client",
                    "Accept": "*/*",
                    "Accept-Encoding": "gzip",
                },
            )
            try:
                with opener.open(request, timeout=timeout) as response:
                    data = response.read(MAX_MOMENTS_BYTES + 1)
                if len(data) > MAX_MOMENTS_BYTES:
                    raise ValueError("Moments media payload exceeds maximum size limit")
            except ValueError:
                raise
            except Exception as error:
                last_error = error
                continue
            if data[:2] == b"\x1f\x8b":
                dobj = zlib.decompressobj(16 + zlib.MAX_WBITS)
                decomp = dobj.decompress(data, MAX_MOMENTS_BYTES + 1)
                if len(decomp) <= MAX_MOMENTS_BYTES:
                    decomp += dobj.flush(MAX_MOMENTS_BYTES + 1 - len(decomp))
                if len(decomp) > MAX_MOMENTS_BYTES:
                    raise ValueError("Moments media payload exceeds maximum size limit")
                if not dobj.eof:
                    raise ValueError("Corrupted or truncated gzip Moments media payload")
                data = decomp
            return data
        raise last_error or RuntimeError("fetch failed")

    def export_image(
        self,
        tid: int,
        media_id: Optional[str] = None,
        output_dir: Optional[Path | str] = None,
        prefer_thumb: bool = False,
    ) -> Dict[str, Any]:
        post = next((item for item in self._all() if item["tid"] == tid), None)
        if post is None:
            return {"schema": "wechat.core.v1", "status": "not_found", "tid": tid}
        candidates = [m for m in post["media"] if m["type"] in ("image", "video")]
        if media_id:
            candidates = [m for m in candidates if m.get("id") == media_id] or candidates
        if not candidates:
            return {"schema": "wechat.core.v1", "status": "no_media", "tid": tid}
        media = candidates[0]
        if prefer_thumb and media.get("thumb"):
            base = media["thumb"]
            token = media.get("thumb_token") or media.get("token")
            key = media.get("thumb_key") or media.get("key")
        else:
            base = media.get("url") or media.get("thumb")
            token = media.get("token") or media.get("thumb_token")
            key = media.get("key") or media.get("thumb_key")
        if not base:
            return {"schema": "wechat.core.v1", "status": "no_url", "tid": tid}
        safe_url = self._strip_url_query(base)
        try:
            data = self._fetch(base, token)
        except Exception as error:
            from ..mcp.errors import redact_sensitive

            return {
                "schema": "wechat.core.v1",
                "status": "fetch_failed",
                "tid": tid,
                "url": safe_url,
                "error": redact_sensitive(repr(error)),
            }
        if (not key or str(key) == "0") and post.get("enc_key"):
            key = post["enc_key"]
        decrypted = False
        fmt = sns_crypto.sniff_image(data)
        if fmt is None and key and str(key) != "0":
            try:
                data = sns_crypto.decrypt(data, key, video=(media["type"] == "video"))
                decrypted = True
                fmt = sns_crypto.sniff_image(data)
            except (ValueError, TypeError):
                decrypted = False
        if fmt is None:
            return {
                "schema": "wechat.core.v1",
                "status": "encrypted",
                "tid": tid,
                "url": safe_url,
                "bytes": len(data),
                "note": "Payload is not a recognised image and could not be decrypted.",
            }
        suffix = ".jpg" if fmt == "jpg" else f".{fmt}"
        raw_out = Path(output_dir or (Path.home() / ".local/share/chatvault-mcp/moments_export"))
        if raw_out.is_symlink():
            raise ValueError("Symlink Moments media export directory not permitted")
        out = reject_path_symlinks(raw_out)
        raw_ident = str(media.get("id") or "0")
        ident = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_ident).strip("._") or "0"
        name = f"moment_{int(tid)}_{ident}{suffix}"
        if self.container_dir is None and output_dir is not None:
            # Preserve the explicit standalone image-export location.
            destination = out / name
        else:
            destination = self._output_scope.destination(
                out, name,
                version="image-" + hashlib.sha256(data).hexdigest(),
            )
        try:
            publish_media(destination, data)
        except ExportConflict:
            return {"schema": "wechat.core.v1", "status": "conflict", "tid": tid, "reason": "existing_export_changed"}
        return {
            "schema": "wechat.core.v1",
            "status": "exported",
            "tid": tid,
            "path": str(destination),
            "bytes": len(data),
            "format": fmt,
            "decrypted": decrypted,
        }

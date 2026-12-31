# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""A self-contained transcript and evidence for each local attachment."""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError

from chatvault_mcp.companion.profile import ConnectionProblem, StrictRecord, checked_directory, private_bytes
from chatvault_mcp.config import Config
from chatvault_mcp.db.doc_parser import validate_zip_archive
from chatvault_mcp.db.media import IndexedMediaMissing, MediaManager
from chatvault_mcp.db.media_crypto import MAX_MEDIA_BYTES, MediaDecodeError, decode_dat_bytes
from chatvault_mcp.db.message_format import extract_app_type
from chatvault_mcp.db.reader import HistoryReader
from chatvault_mcp.media_jobs.embedded import _image
from chatvault_mcp.media_jobs.model import MAX_JOB_BYTES
from chatvault_mcp.media_jobs.source import describe
from chatvault_mcp.privacy import is_forward_message
from chatvault_mcp.privacy_scope import PolicyProvider, SessionMetaIndex, is_session_excluded
from chatvault_mcp.private_files import private_output, reject_path_symlinks
from chatvault_mcp.reports.exporters import _redact_export_text

_MAX_MANIFEST = 16 * 1024 * 1024
_MAX_ROWS = 5000
_STATES = ("original", "preview_only", "missing", "unknown")
_STATUS_BY_REASON = {
    "matched_file": "original", "matched_hd": "original",
    "local_image": "preview_only", "indexed_path_absent": "missing",
}
_OFFICE = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}


class Copy(StrictRecord):
    name: str = Field(pattern=r"^asset-[0-9]{5}\.(txt|pdf|docx|xlsx|pptx|png|jpeg|gif|bin)$")
    size: int = Field(gt=0, le=MAX_MEDIA_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Asset(StrictRecord):
    status: Literal["original", "preview_only", "missing", "unknown"]
    reason: Literal[
        "matched_file", "matched_hd", "local_image", "indexed_path_absent", "forward_contents_unchecked",
        "unsupported_format", "unverified", "no_message_id", "unsupported_media",
    ]
    file: Copy | None = None


class Message(StrictRecord):
    time: int = Field(ge=0, le=253402300799)
    sender: str
    kind: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    text: str
    asset: Asset | None = None


class Manifest(StrictRecord):
    format: Literal["chatvault.archive.v1"]
    session: str
    since: int
    until: int | None
    messages: list[Message] = Field(min_length=1, max_length=_MAX_ROWS)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _document_format(extension: str, data: bytes) -> bool:
    # Only assign a launchable extension to a recognized document. Never extract its members.
    if extension == ".txt":
        try:
            return b"\0" not in data and bool(data.decode("utf-8").strip())
        except UnicodeDecodeError:
            return False
    if extension == ".pdf":
        return data.startswith(b"%PDF-") and b"%%EOF" in data[-1024:]
    if extension in _OFFICE:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return any(item.filename == _OFFICE[extension] and item.file_size and not item.flag_bits & 1
                           for item in validate_zip_archive(archive))
        except (ValueError, zipfile.BadZipFile, NotImplementedError):
            pass
    return False


def _local_image(media: MediaManager, session: str, sid: str) -> tuple[bytes, str, str]:
    # A corrupt or undecodable HD container may still have a usable thumbnail.
    for variant in ("default", "normal", "thumbnail"):
        try:
            data, info = media.local_blob(session, sid, variant)
            data, _ = decode_dat_bytes(data, aes_key=media.image_aes_key, xor_key=media.image_xor_key)
            return data, info["variant"], "." + _image(data)[0]
        except IndexedMediaMissing:
            raise
        except (MediaDecodeError, ConnectionProblem, FileNotFoundError):
            continue
    raise MediaDecodeError("No readable local image")


def _attachment(
    media: MediaManager, session: str, sid: str | None, ref: dict, number: int, files: dict[str, bytes]
) -> Asset:
    kind = ref["media_type"]
    if kind not in ("file", "image"):
        return Asset(status="unknown", reason="unsupported_media")
    if not sid:
        return Asset(status="unknown", reason="no_message_id")
    try:
        if kind == "file":
            data, info = media.local_blob(session, sid)
            if not info.get("content_verified"):
                return Asset(status="unknown", reason="unverified")
            extension = Path(ref["title"]).suffix.lower()
            if _document_format(extension, data):
                status, reason = "original", "matched_file"
            else:
                extension, status, reason = ".bin", "unknown", "unsupported_format"
        else:
            data, variant, extension = _local_image(media, session, sid)
            # A local HD filename (or dimensions) alone cannot prove an original.
            if (variant == "hd" and len(data) == ref["hd_size"]
                    and hashlib.md5(data).hexdigest() in ref["md5_candidates"]):
                status, reason = "original", "matched_hd"
            else:
                status, reason = "preview_only", "local_image"
    except IndexedMediaMissing:
        return Asset(status="missing", reason="indexed_path_absent")
    except (OSError, MediaDecodeError, ConnectionProblem):
        return Asset(status="unknown", reason="unverified")

    name = f"asset-{number:05d}{extension}"
    files[name] = data
    return Asset(status=status, reason=reason, file=Copy(name=name, size=len(data), sha256=_digest(data)))


def _collect(media: MediaManager, provider: PolicyProvider, session: str, since: int,
             until: int | None) -> tuple[Manifest, dict[str, bytes]]:
    reader = media.reader
    revision = reader.message_revision(include_metadata=True)
    policy = provider.get()
    meta = SessionMetaIndex.build(reader, policy=policy)
    if is_session_excluded(policy, session, meta):
        raise ConnectionProblem("no_visible_messages")
    rows: list[Message] = []
    files: dict[str, bytes] = {}
    used = payload = 0
    for raw in reader.iter_transcript(session):
        if raw["create_time"] < since:
            continue
        if until is not None and raw["create_time"] > until:
            break
        message = policy.filter_message(raw, session=session, session_meta_map=meta.meta_map, _name_index=meta.name_index)
        if not message:
            continue
        summary = describe(message)
        kind, text = summary["kind"], summary["text"]
        asset = None
        app = (extract_app_type(raw["content"]) or raw["sub_type"]) if raw["type"] == 49 else 0
        if app == 19 or kind == "merged_forward" or (
            raw["type"] == 49 and app not in (24, 87) and is_forward_message(raw["content"])
        ):
            kind = "merged_forward"
            asset = Asset(status="unknown", reason="forward_contents_unchecked")
        elif message["type"] in (34, 43, 47) or app in (24, 87):
            asset = Asset(status="unknown", reason="unsupported_media")
        elif message["type"] == 3 or app == 6:
            ref = media.parse_media_reference(message)
            kind = "image" if message["type"] == 3 else "file"
            if kind == "file":
                text = ref["title"] or text

            def same_row(candidate, selected=raw):
                keys = ("local_id", "shard", "create_time", "type", "content")
                return all(candidate.get(key) == selected[key] for key in keys)

            scoped = media.scoped(same_row, lambda: [session])
            asset = _attachment(scoped, session, summary["source_id"], ref, len(rows) + 1, files)
            if asset.file:
                payload += asset.file.size
        row = Message(time=summary["time"], sender=_redact_export_text(summary["sender"]),
                      kind=kind, text=_redact_export_text(text), asset=asset)
        rows.append(row)
        used += len(row.model_dump_json().encode())
        if len(rows) > _MAX_ROWS or used > _MAX_MANIFEST or payload > MAX_JOB_BYTES:
            raise ConnectionProblem("range_too_large")
    if not rows:
        raise ConnectionProblem("no_visible_messages")
    title = (meta.meta_map.get(session) or {}).get("display_name") or reader.sender.resolve_display_name(session)
    if provider.get() != policy or revision != reader.message_revision(include_metadata=True):
        raise ConnectionProblem("snapshot_or_policy_changed")
    return Manifest(format="chatvault.archive.v1", session=_redact_export_text(title or session),
                    since=since, until=until, messages=rows), files


def _utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _inventory(manifest: Manifest) -> list[dict]:
    return [
        {"message": i, "time": _utc(row.time), "kind": row.kind, "title": row.text, **row.asset.model_dump()}
        for i, row in reversed(list(enumerate(manifest.messages, 1))) if row.asset
    ]


def _index(manifest: Manifest, raw: bytes) -> bytes:
    # No scripts, remote resources or user-supplied link targets.
    inventory = _inventory(manifest)
    parts = [
        '<!doctype html><html lang="en"><meta charset="utf-8">',
        """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">""",
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        """<title>ChatVault · Offline archive</title><style>
        :root{color-scheme:light dark;--rule:#8885;--accent:#00695c;--warn:#a23e15}
        @media(prefers-color-scheme:dark){:root{--accent:#74dfcc;--warn:#ffb186}}
        body{font:1rem/1.5 system-ui;max-width:52rem;margin:2rem auto;padding:0 1.2rem;overflow-wrap:anywhere}
        h1,h2,p{margin:.3rem 0}h2{margin-top:2rem;font-size:1.2rem}
        ul,ol{list-style:none;margin:0;padding:0}li{padding:.85rem 0;border-bottom:1px solid var(--rule)}
        li:target{border-left:3px solid var(--accent);padding-left:1rem}
        p{white-space:pre-wrap}small,time{font-size:.85rem;opacity:.78}
        a,strong{color:var(--accent)}strong{margin-right:.6rem}.missing,.unknown{color:var(--warn)}
        </style><body><small>CHATVAULT &nbsp; / &nbsp; OFFLINE ARCHIVE</small>""",
        f'<h1>{escape(manifest.session)}</h1><small>{len(manifest.messages)} messages · '
        f'{len(inventory)} attachment records · UTC</small>',
        '<h2>Attachments · newest first</h2>',
        '<p>Missing means absent at indexed paths. Unknown means unchecked or unverified. '
        'A preview cannot confirm whether the original still exists.</p><ul>',
    ]
    for item in inventory:
        number, status = item["message"], item["status"]
        reason = item["reason"].replace("_", " ")
        parts.append(f'<li><strong class="{status}">{status.replace("_", " ").capitalize()}</strong>'
                     f'<small>{escape(item["kind"])} · {reason}</small><p>{escape(item["title"])}</p>'
                     f'<a href="#m{number}"><time>{item["time"][:19].replace("T", " ")}</time></a>')
        if item["file"]:
            name = item["file"]["name"]
            parts.append(f' · <a href="{name}">Open {name}</a>')
        parts.append('</li>')
    parts.append('</ul><h2>Messages · oldest first</h2><ol>')
    for i, row in enumerate(manifest.messages, 1):
        parts.append(f'<li id="m{i}"><small>{_utc(row.time)} · {escape(row.sender)}</small>'
                     f'<p>{escape(row.text)}</p></li>')
    parts.append(f'</ol><small>Manifest SHA-256 · {_digest(raw)}</small></body></html>')
    return "\n".join(parts).encode()


def _directory(path: Path) -> Path:
    if os.name != "posix":
        raise ConnectionProblem("owner_only_filesystem_required")
    if ".." in path.parts:
        raise ConnectionProblem("unsafe_path")
    return reject_path_symlinks(path.expanduser())


def export_archive(
    config: Config, provider: PolicyProvider, session: str, since: int, until: int | None, output: Path
) -> dict:
    root = _directory(output)
    if root.exists():
        raise ConnectionProblem("output_exists")
    if not session.strip() or since < 0 or (until is not None and until < since):
        raise ConnectionProblem("invalid_selection")
    if not config.decrypted_dir.is_dir():
        raise ConnectionProblem("snapshot_unavailable")
    reader = HistoryReader(reject_path_symlinks(config.decrypted_dir))
    try:
        media = MediaManager(
            reader, wechat_base_dir=reject_path_symlinks(config.wechat_base_dir),
            image_aes_key=config.image_aes_key, image_xor_key=config.image_xor_key,
        )
        manifest, files = _collect(media, provider, session, since, until)
    finally:
        reader.shards.close()
    raw = manifest.model_dump_json().encode()
    if len(raw) > _MAX_MANIFEST:
        raise ConnectionProblem("range_too_large")
    files["index.html"] = _index(manifest, raw)
    files["manifest.json"] = raw  # Publish last. An interrupted directory cannot pass verification.
    root.mkdir(mode=0o700)
    for name, data in files.items():
        with private_output(root / name, replace=False) as stream:
            stream.write(data)
    return verify_archive(root)


def verify_archive(path: Path) -> dict:
    root = checked_directory(_directory(path))
    raw = private_bytes(root / "manifest.json", _MAX_MANIFEST)
    try:
        manifest = Manifest.model_validate_json(raw)
    except ValidationError:
        raise ConnectionProblem("invalid_manifest") from None
    if manifest.model_dump_json().encode() != raw:
        raise ConnectionProblem("invalid_manifest")
    inventory = _inventory(manifest)
    expected = {"index.html", "manifest.json"}
    errors = []
    total = 0
    for item in inventory:
        file = item["file"]
        status = _STATUS_BY_REASON.get(item["reason"], "unknown")
        requires_copy = status in ("original", "preview_only") or item["reason"] == "unsupported_format"
        if item["status"] != status or bool(file) != requires_copy:
            raise ConnectionProblem("invalid_manifest")
        if not file:
            continue
        name = file["name"]
        total += file["size"]
        if not name.startswith(f'asset-{item["message"]:05d}.') or total > MAX_JOB_BYTES:
            raise ConnectionProblem("invalid_manifest")
        expected.add(name)
        try:
            data = private_bytes(root / name, file["size"])
            if len(data) != file["size"] or _digest(data) != file["sha256"]:
                errors.append(name)
        except ConnectionProblem:
            errors.append(name)
    index = _index(manifest, raw)
    try:
        if private_bytes(root / "index.html", len(index)) != index:
            errors.append("index.html")
    except ConnectionProblem:
        errors.append("index.html")
    if any(entry.name not in expected for entry in root.iterdir()):
        errors.append("unexpected_entries")
    if errors:
        return {"verified": False, "errors": errors}
    return {
        "verified": True, "errors": [], "messages": len(manifest.messages),
        "counts": {status: sum(item["status"] == status for item in inventory) for status in _STATES},
        "attachments": inventory,
    }

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Render filtered rows and unchanged local bytes. No caller-selected destination paths."""

from __future__ import annotations

import json
import tempfile
import wave
from datetime import datetime, timezone
from pathlib import Path

from wechat_mcp.companion.profile import ConnectionProblem, private_bytes
from wechat_mcp.db.media_crypto import (
    MAX_PCM_BYTES,
    AudioDecoderUnavailableError,
    MediaDecodeError,
    decode_audio_to_wav,
    sniff_plain_image_format,
)
from wechat_mcp.media_jobs.model import MAX_JOB_BYTES, Document, Output
from wechat_mcp.media_jobs.source import View, describe
from wechat_mcp.messaging.model import Target


def media(view: View, target: Target, sid: str, variant: str = "default", *, wav: bool = False) -> Output:
    message = view.exact(target.session, sid)
    if wav and message["type"] != 34:
        raise ConnectionProblem("voice_required")
    try:
        raw, info = view.media.local_blob(target.session, sid, variant, observe=view.watch)
    except FileNotFoundError:
        raise ConnectionProblem("asset_missing") from None
    except MediaDecodeError:
        raise ConnectionProblem("unverified_asset") from None

    if wav:
        with tempfile.TemporaryDirectory(prefix="wechat-media-") as directory:
            path = Path(directory) / "voice.wav"
            try:
                result = decode_audio_to_wav(raw, path, sample_rate=16000)
                with wave.open(str(path), "rb") as audio:
                    if audio.getframerate() != 16000 or audio.getsampwidth() != 2 or audio.getnchannels() != 1:
                        raise ConnectionProblem("invalid_pcm")
                    frames = audio.getnframes()
                    if frames < 1 or len(audio.readframes(frames)) != frames * 2:
                        raise ConnectionProblem("invalid_pcm")
            except AudioDecoderUnavailableError:
                raise ConnectionProblem("codec_unavailable") from None
            except (MediaDecodeError, wave.Error, EOFError):
                raise ConnectionProblem("invalid_audio") from None
            info.update(codec=result["codec"], sample_rate=16000, duration_ms=frames * 1000 / 16000, frames=frames)
            return Output("voice.wav", info, private_bytes(path, MAX_PCM_BYTES + 128))

    ext = {"video": ".mp4", "file": ".bin", "audio": "." + info["variant"]}.get(info["kind"], ".dat")
    if info["kind"] == "image":
        extension = sniff_plain_image_format(raw)
        if extension:
            ext = "." + extension.lower()
    return Output("media" + ext, info, raw)


def _field(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def render(rows: list[dict], fmt: Document) -> bytes:
    result = []
    for row in rows:
        if fmt == "jsonl":
            result.append(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            continue
        timestamp = datetime.fromtimestamp(row["time"], timezone.utc).isoformat()
        ref = row["source_id"] or "-"
        attachment = row.get("media", {})
        label = attachment.get("name") or attachment.get("error", "")
        if fmt == "txt":
            fields = (timestamp, ref, row["sender"], row["kind"], row["text"], label)
            result.append("\t".join(map(_field, fields)) + "\n")
        else:
            # Indent untrusted message content as literal code. Only generated names enter links.
            body = (row["sender"] + "\n" + row["text"]).splitlines()
            result.append(f"## {timestamp} · {ref}\n\n" + "".join("    " + line + "\n" for line in body) + "\n")
            if "name" in attachment:
                result.append(f"[Attachment]({label})\n\n")
            elif label:
                result.append(f"Attachment unavailable ({label})\n\n")
    return "".join(result).encode()


def transcript(view: View, target: Target, messages: list[dict], offset: int, load) -> tuple[list[dict], list[Output]]:
    rows, files = [], []
    used = 0
    for seq, msg in enumerate(messages, start=offset + 1):
        row = describe(msg)
        if load and view.media.parse_media_reference(msg)["is_media"]:
            prefix = f"media-{seq:08d}"
            sid = row["source_id"]
            try:
                if not sid or view.exact(target.session, sid)["local_id"] != msg["local_id"]:
                    raise ConnectionProblem("source_unavailable")
                output = load(sid)
                used += len(output.data)
                if used > MAX_JOB_BYTES:
                    raise ConnectionProblem("job_too_large")
                name = prefix + Path(output.name).suffix
                files.append(Output(name, output.info, output.data))
                row["media"] = {
                    "name": name,
                    "variant": output.info["variant"],
                    "sha256": output.sha256,
                    "source": output.info["source"],
                }
            except ConnectionProblem as exc:
                if exc.code not in {"asset_missing", "source_unavailable", "unverified_asset"}:
                    raise
                row["media"] = {"error": exc.code}
                files.append(Output(prefix, {"source_id": sid, "error": exc.code}))
        rows.append(row)
    return rows, files

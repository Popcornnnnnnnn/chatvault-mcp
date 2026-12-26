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

"""Inline media enrichment (voice transcripts, image OCR, document excerpts) for MCP message reads."""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Tuple, TypeVar, Union

from chatvault_mcp.db.media import MediaManager
from chatvault_mcp.db.media_crypto import (
    AudioDecoderUnavailableError,
    ImageKeyRequiredError,
    MediaDecodeError,
)
from chatvault_mcp.db.multimodal_index import (
    MultimodalIndex,
    OCRBackend,
    TranscriberBackend,
    image_ocr_source,
    merge_ocr_attempt,
    retry_empty_ocr,
    select_ocr_backend,
    select_transcriber,
)
from chatvault_mcp.privacy import redact_sensitive, redact_text

logger = logging.getLogger("chatvault_mcp.mcp.media_enrichment")

EnrichMediaMode = Literal["none", "cached", "auto"]

DEFAULT_MAX_ENRICH = 3
MAX_ENRICH_CAP = 10
DEFAULT_WALL_CLOCK_BUDGET_SECONDS = 8.0
DEFAULT_PER_ITEM_TIMEOUT_SECONDS = 4.0
DEFAULT_MAX_MEDIA_TEXT_CHARS = 1200

_T = TypeVar("_T")


class _UnsupportedMediaError(Exception):
    """Internal marker for unsupported local document attachment formats."""


@dataclass(frozen=True)
class _MediaCandidate:
    doc_key: str
    source_kind: str
    media_kind: str
    session: str
    source_id: str
    create_time: int


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool) or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def normalize_enrich_media(value: Optional[str]) -> EnrichMediaMode:
    """Validate and normalize enrich_media mode."""
    if value is None:
        return "none"
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid enrich_media: {value!r}; expected 'none', 'cached', or 'auto'"
        )
    mode = value.strip().lower()
    if mode not in ("none", "cached", "auto"):
        raise ValueError(
            f"Invalid enrich_media: {value!r}; expected 'none', 'cached', or 'auto'"
        )
    return mode  # type: ignore[return-value]


def clamp_max_enrich(value: int) -> int:
    """Clamp max_enrich to a safe bounded range [1, 10]."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid max_enrich: {value!r}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid max_enrich: {value!r}") from exc
    return max(1, min(parsed, MAX_ENRICH_CAP))


def _classify_message(
    msg: Mapping[str, Any],
    *,
    default_session: Optional[str] = None,
) -> Optional[_MediaCandidate]:
    raw_type = _safe_int(msg.get("type"), 0)
    base_type = raw_type & 0xFFFFFFFF if raw_type > 0xFFFFFFFF else raw_type
    sub_type = _safe_int(msg.get("sub_type"), 0)
    sess = str(msg.get("session") or default_session or "").strip()
    raw_sid = msg.get("server_id")
    sid_val = raw_sid if raw_sid not in (None, "", 0, "0") else msg.get("local_id")
    sid = str(sid_val).strip() if sid_val not in (None, "", 0, "0") else ""
    if not sess or not sid:
        return None
    create_time = _safe_int(msg.get("create_time") or msg.get("ts"), 0)

    if base_type == 3:
        return _MediaCandidate(
            doc_key=f"image_ocr:{sess}:{sid}",
            source_kind="image_ocr",
            media_kind="image_ocr",
            session=sess,
            source_id=sid,
            create_time=create_time,
        )
    if base_type == 34:
        return _MediaCandidate(
            doc_key=f"voice:{sess}:{sid}",
            source_kind="voice",
            media_kind="voice_transcript",
            session=sess,
            source_id=sid,
            create_time=create_time,
        )
    if base_type == 49:
        content_kind = str(msg.get("content_kind") or "").strip().lower()
        if content_kind:
            is_file = content_kind == "file"
        else:
            is_file = (
                sub_type == 6
                or MediaManager.parse_media_reference(dict(msg)).get("media_type") == "file"
            )
        if is_file:
            return _MediaCandidate(
                doc_key=f"file:{sess}:{sid}",
                source_kind="file",
                media_kind="doc_excerpt",
                session=sess,
                source_id=sid,
                create_time=create_time,
            )
    return None


def _format_media_text(
    raw_text: str,
    *,
    media_kind: str,
    source: str,
    backend: str = "",
    redact: bool = False,
    max_item_chars: int = DEFAULT_MAX_MEDIA_TEXT_CHARS,
) -> Dict[str, Any]:
    text = raw_text.strip()
    if redact and text:
        text, _ = redact_text(text)
    truncated = False
    eff_cap = max(32, int(max_item_chars))
    if len(text) > eff_cap:
        text = text[:eff_cap] + "… [truncated]"
        truncated = True
    payload: Dict[str, Any] = {
        "kind": media_kind,
        "text": text,
        "source": source,
    }
    if backend:
        payload["backend"] = backend
    if truncated:
        payload["truncated"] = True
    return payload


def _run_with_timeout(fn: Callable[[], _T], timeout_seconds: float) -> _T:
    """Run a blocking callable in a daemon thread with a hard wall-clock timeout."""
    done = threading.Event()
    box: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["result"] = fn()
            box["ok"] = True
        except BaseException as exc:
            box["exc"] = exc
            box["ok"] = False
        finally:
            done.set()

    thread = threading.Thread(target=_worker, name="chatvault-media-enrich", daemon=True)
    thread.start()
    if not done.wait(timeout=max(0.01, float(timeout_seconds))):
        raise TimeoutError(f"Media enrichment item exceeded {timeout_seconds:.2f}s timeout")
    if box.get("ok"):
        return box["result"]
    raise box["exc"]


def summarize_enrichment(
    mode: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    max_enrich: Optional[int] = None,
) -> Dict[str, Any]:
    """Compute an aggregate enrichment summary directly from enriched message dicts."""
    media_messages = 0
    enriched = 0
    cached_hits = 0
    on_demand = 0
    not_cached = 0
    empty = 0
    unavailable_local = 0
    budget_exceeded = 0

    for msg in messages:
        info = msg.get("media_enrichment")
        if not isinstance(info, Mapping):
            continue
        media_messages += 1
        status = str(info.get("status") or "")
        source = str(info.get("source") or "")
        if status == "ok":
            enriched += 1
            if source == "cache":
                cached_hits += 1
            elif source == "on_demand":
                on_demand += 1
        elif status == "not_cached":
            not_cached += 1
        elif status == "empty":
            empty += 1
        elif status == "unavailable_local":
            unavailable_local += 1
        elif status == "budget_exceeded":
            budget_exceeded += 1

    summary: Dict[str, Any] = {
        "mode": mode,
        "media_messages": media_messages,
        "enriched": enriched,
        "cached_hits": cached_hits,
        "on_demand": on_demand,
        "not_cached": not_cached,
        "empty": empty,
        "unavailable_local": unavailable_local,
        "budget_exceeded": budget_exceeded,
    }
    if mode == "auto" and max_enrich is not None:
        summary["max_enrich"] = int(max_enrich)
    return summary


def _empty_status_for_kind(source_kind: str) -> str:
    if source_kind == "image_ocr":
        return "empty_ocr"
    if source_kind == "voice":
        return "empty_transcript"
    return "empty_text"


def _derive_candidate_once(
    cand: _MediaCandidate,
    *,
    media_manager: Any,
    ocr_backend: Optional[OCRBackend],
    transcriber: Optional[TranscriberBackend],
) -> Tuple[str, str, str, Dict[str, Any]]:
    """Run local-only media derivation + extraction for one candidate message."""
    if cand.source_kind == "image_ocr":
        if ocr_backend is None or not ocr_backend.available():
            raise RuntimeError("ocr_backend_unavailable")
        derived = media_manager.derive_image("default", cand.session, cand.source_id)
        img_path = Path(derived.get("image_path") or derived.get("path") or "")
        if not img_path.is_file():
            raise FileNotFoundError("Derived image file missing")
        ocr_map = ocr_backend.extract_batch([img_path])
        raw_text = str(ocr_map.get(str(img_path)) or "").strip()
        meta = {"file_name": img_path.name}
        if not raw_text:
            meta["ocr_source"] = image_ocr_source(media_manager, cand.session, cand.source_id, derived)
        return raw_text, ocr_backend.name, img_path.name, meta

    if cand.source_kind == "voice":
        if transcriber is None or not transcriber.available():
            raise RuntimeError("transcriber_unavailable")
        derived = media_manager.derive_audio("default", cand.session, cand.source_id)
        wav_path = Path(derived.get("wav_path") or derived.get("path") or "")
        if not wav_path.is_file():
            raise FileNotFoundError("Derived WAV file missing")
        raw_text = str(transcriber.transcribe(wav_path) or "").strip()
        return (
            raw_text,
            transcriber.name,
            f"Voice {cand.source_id}",
            {"duration_ms": derived.get("duration_ms")},
        )

    if cand.source_kind == "file":
        res = media_manager.extract_file_text(
            "default",
            cand.session,
            cand.source_id,
            max_chars=20000,
            page_start=1,
            page_limit=10,
        )
        status = str(res.get("status") or "")
        if status == "ok":
            raw_text = str(res.get("text") or "").strip()
            fname = str(res.get("file_name") or cand.source_id)
            return (
                raw_text,
                str(res.get("backend") or "doc_parser"),
                fname,
                {
                    "file_name": fname,
                    "format": str(res.get("format") or ""),
                    "total_pages": int(res.get("total_pages") or 0),
                    "truncated": bool(res.get("truncated", False)),
                },
            )
        if status == "unsupported":
            raise _UnsupportedMediaError()
        if status == "unavailable":
            raise FileNotFoundError("Local file attachment unavailable")
        raise MediaDecodeError(f"Document extraction returned status={status!r}")

    raise MediaDecodeError(f"Unsupported enrichment kind: {cand.source_kind!r}")


def _enrich_flat_items(
    items: Sequence[Tuple[Optional[str], Mapping[str, Any]]],
    *,
    multimodal_index: Optional[MultimodalIndex],
    media_manager: Optional[Any],
    mode: str,
    max_enrich: int,
    redact: bool,
    max_item_chars: int,
    wall_clock_budget_seconds: float,
    per_item_timeout_seconds: float,
    priority_order: Optional[Sequence[int]],
    ocr_backend: Optional[OCRBackend],
    transcriber: Optional[TranscriberBackend],
    whisper_model_path: Optional[Union[str, Path]],
    transcribe_cmd: Optional[str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    norm_mode = normalize_enrich_media(mode)
    out_messages = [dict(msg) for _, msg in items]
    if norm_mode == "none":
        return out_messages, {}

    eff_max_enrich = clamp_max_enrich(max_enrich)
    candidates: List[Tuple[int, _MediaCandidate]] = []
    for idx, (sess, msg) in enumerate(items):
        cand = _classify_message(msg, default_session=sess)
        if cand is not None:
            candidates.append((idx, cand))

    if not candidates:
        return out_messages, summarize_enrichment(
            norm_mode,
            out_messages,
            max_enrich=(eff_max_enrich if norm_mode == "auto" else None),
        )

    # Step 1: Single batched cache lookup against MultimodalIndex.
    doc_keys = [cand.doc_key for _, cand in candidates]
    cached_entries = (
        multimodal_index.get_entries_by_keys(doc_keys)
        if multimodal_index is not None
        else {}
    )

    missing_by_idx: Dict[int, _MediaCandidate] = {}
    for idx, cand in candidates:
        entry = cached_entries.get(cand.doc_key)
        if entry is not None:
            raw_text = str(entry.get("text") or "").strip()
            if raw_text:
                out_messages[idx]["media_text"] = _format_media_text(
                    raw_text,
                    media_kind=cand.media_kind,
                    source="cache",
                    backend=str(entry.get("backend") or ""),
                    redact=redact,
                    max_item_chars=max_item_chars,
                )
                out_messages[idx]["media_enrichment"] = {
                    "status": "ok",
                    "kind": cand.media_kind,
                    "source": "cache",
                }
            else:
                out_messages[idx]["media_enrichment"] = {
                    "status": "empty",
                    "kind": cand.media_kind,
                    "source": "cache",
                }
        elif norm_mode == "cached":
            out_messages[idx]["media_enrichment"] = {
                "status": "not_cached",
                "kind": cand.media_kind,
            }
        else:
            missing_by_idx[idx] = cand

    if norm_mode == "auto" and missing_by_idx:
        # Check previously recorded empty/unsupported statuses so we don't re-run OCR/STT needlessly.
        processed_map = (
            multimodal_index.get_processed_assets([c.doc_key for c in missing_by_idx.values()])
            if multimodal_index is not None
            else {}
        )
        pending_indices: List[int] = []
        retries: dict[str, str] = {}
        ordered_scan = (
            [i for i in priority_order if i in missing_by_idx]
            if priority_order is not None
            else list(missing_by_idx.keys())
        )
        eff_wall = max(0.05, float(wall_clock_budget_seconds))
        eff_per_item = max(0.05, float(per_item_timeout_seconds))
        deadline = time.monotonic() + eff_wall
        for idx in ordered_scan:
            cand = missing_by_idx[idx]
            prev_status, source = processed_map.get(cand.doc_key, ("", ""))
            if prev_status == "empty_ocr" and source != "hd" and media_manager is not None:
                # Source probes can consult local databases. Keep them inside
                # the auto-enrichment budget and retain the cache on timeout.
                remaining = deadline - time.monotonic()
                try:
                    attempt = remaining > 0 and _run_with_timeout(
                        lambda c=cand, s=source: retry_empty_ocr(media_manager, c.session, c.source_id, s),
                        timeout_seconds=min(eff_per_item, remaining),
                    )
                    if attempt:
                        retries[cand.doc_key] = attempt
                        prev_status = ""
                except TimeoutError:
                    pass
            if prev_status in ("empty_ocr", "empty_transcript", "empty_text"):
                out_messages[idx]["media_enrichment"] = {
                    "status": "empty",
                    "kind": cand.media_kind,
                    "source": "cache",
                }
            elif prev_status == "unsupported":
                out_messages[idx]["media_enrichment"] = {
                    "status": "unavailable_local",
                    "kind": cand.media_kind,
                    "reason": "unsupported_file_format",
                }
            else:
                pending_indices.append(idx)

        if pending_indices:
            needs_ocr = any(missing_by_idx[i].source_kind == "image_ocr" for i in pending_indices)
            needs_stt = any(missing_by_idx[i].source_kind == "voice" for i in pending_indices)

            subprocess_cap = max(2, int(math.ceil(eff_wall)))

            resolved_ocr = ocr_backend
            if needs_ocr and resolved_ocr is None:
                resolved_ocr = select_ocr_backend("auto")
                if hasattr(resolved_ocr, "timeout_seconds") and isinstance(
                    getattr(resolved_ocr, "timeout_seconds"), (int, float)
                ):
                    resolved_ocr.timeout_seconds = min(
                        int(getattr(resolved_ocr, "timeout_seconds")), subprocess_cap
                    )

            resolved_stt = transcriber
            if needs_stt and resolved_stt is None:
                resolved_stt = select_transcriber(
                    model_path=whisper_model_path,
                    transcribe_cmd=transcribe_cmd,
                )
                if hasattr(resolved_stt, "timeout_seconds") and isinstance(
                    getattr(resolved_stt, "timeout_seconds"), (int, float)
                ):
                    resolved_stt.timeout_seconds = min(
                        int(getattr(resolved_stt, "timeout_seconds")), subprocess_cap
                    )

            attempted = 0
            probes = 0
            max_probes = max(12, eff_max_enrich * 4)
            audio_decoder_missing = False
            derived_memo: Dict[str, Tuple[Optional[Dict[str, Any]], Dict[str, Any]]] = {}

            for idx in pending_indices:
                cand = missing_by_idx[idx]
                if cand.doc_key in derived_memo:
                    memo_mt, memo_enr = derived_memo[cand.doc_key]
                    if memo_mt is not None:
                        out_messages[idx]["media_text"] = dict(memo_mt)
                    out_messages[idx]["media_enrichment"] = dict(memo_enr)
                    continue

                if media_manager is None:
                    enr = {
                        "status": "unavailable_local",
                        "kind": cand.media_kind,
                        "reason": "media_manager_unavailable",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue

                if cand.source_kind == "image_ocr" and (
                    resolved_ocr is None or not resolved_ocr.available()
                ):
                    enr = {
                        "status": "unavailable_local",
                        "kind": cand.media_kind,
                        "reason": "ocr_backend_unavailable",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue

                if cand.source_kind == "voice":
                    if audio_decoder_missing:
                        enr = {
                            "status": "unavailable_local",
                            "kind": cand.media_kind,
                            "reason": "audio_decoder_unavailable",
                        }
                        out_messages[idx]["media_enrichment"] = enr
                        derived_memo[cand.doc_key] = (None, enr)
                        continue
                    if resolved_stt is None or not resolved_stt.available():
                        enr = {
                            "status": "unavailable_local",
                            "kind": cand.media_kind,
                            "reason": "transcriber_unavailable",
                        }
                        out_messages[idx]["media_enrichment"] = enr
                        derived_memo[cand.doc_key] = (None, enr)
                        continue

                if attempted >= eff_max_enrich or probes >= max_probes:
                    enr = {
                        "status": "budget_exceeded",
                        "kind": cand.media_kind,
                        "reason": "max_enrich_reached",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    continue

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    enr = {
                        "status": "budget_exceeded",
                        "kind": cand.media_kind,
                        "reason": "wall_clock_budget_exceeded",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    continue

                attempt = retries.get(cand.doc_key)

                def derive(c=cand, stamp=attempt):
                    if stamp and multimodal_index is not None and not multimodal_index.claim_ocr_retry(
                        c.doc_key, processed_map[c.doc_key][1], stamp
                    ):
                        return None
                    return _derive_candidate_once(
                        c, media_manager=media_manager, ocr_backend=resolved_ocr, transcriber=resolved_stt
                    )

                probes += 1
                item_timeout = min(eff_per_item, remaining)
                try:
                    result = _run_with_timeout(derive, timeout_seconds=item_timeout)
                    if result is None:
                        out_messages[idx]["media_enrichment"] = {
                            "status": "empty", "kind": cand.media_kind, "source": "cache",
                        }
                        continue
                    raw_text, backend_name, title, meta = result
                except TimeoutError:
                    attempted += 1
                    enr = {
                        "status": "budget_exceeded",
                        "kind": cand.media_kind,
                        "reason": "item_timeout",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue
                except ImageKeyRequiredError:
                    enr = {
                        "status": "unavailable_local",
                        "kind": cand.media_kind,
                        "reason": "image_key_required",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue
                except AudioDecoderUnavailableError:
                    audio_decoder_missing = True
                    enr = {
                        "status": "unavailable_local",
                        "kind": cand.media_kind,
                        "reason": "audio_decoder_unavailable",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue
                except _UnsupportedMediaError:
                    if multimodal_index is not None:
                        multimodal_index.mark_media_processed(
                            cand.doc_key, cand.source_kind, "unsupported"
                        )
                    enr = {
                        "status": "unavailable_local",
                        "kind": cand.media_kind,
                        "reason": "unsupported_file_format",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue
                except FileNotFoundError:
                    enr = {
                        "status": "unavailable_local",
                        "kind": cand.media_kind,
                        "reason": "media_not_cached_locally",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue
                except Exception as exc:
                    logger.debug(
                        "On-demand media enrichment failed for %s: %s",
                        cand.doc_key,
                        redact_sensitive(str(exc)),
                    )
                    enr = {
                        "status": "unavailable_local",
                        "kind": cand.media_kind,
                        "reason": "media_decode_error",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)
                    continue

                attempted += 1

                if raw_text:
                    if multimodal_index is not None:
                        multimodal_index.upsert_media_entry(
                            doc_key=cand.doc_key,
                            source_kind=cand.source_kind,
                            session=cand.session,
                            source_id=cand.source_id,
                            title=title,
                            text=raw_text,
                            created_at=cand.create_time,
                            backend=backend_name,
                            metadata=meta,
                        )
                    mt = _format_media_text(
                        raw_text,
                        media_kind=cand.media_kind,
                        source="on_demand",
                        backend=backend_name,
                        redact=redact,
                        max_item_chars=max_item_chars,
                    )
                    enr = {
                        "status": "ok",
                        "kind": cand.media_kind,
                        "source": "on_demand",
                    }
                    out_messages[idx]["media_text"] = mt
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (mt, enr)
                else:
                    if multimodal_index is not None:
                        multimodal_index.mark_media_processed(
                            cand.doc_key,
                            cand.source_kind,
                            _empty_status_for_kind(cand.source_kind),
                            ocr_source=merge_ocr_attempt(meta.get("ocr_source", ""), attempt),
                        )
                    enr = {
                        "status": "empty",
                        "kind": cand.media_kind,
                        "source": "on_demand",
                    }
                    out_messages[idx]["media_enrichment"] = enr
                    derived_memo[cand.doc_key] = (None, enr)

    return out_messages, summarize_enrichment(
        norm_mode,
        out_messages,
        max_enrich=(eff_max_enrich if norm_mode == "auto" else None),
    )


def enrich_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    multimodal_index: Optional[MultimodalIndex],
    media_manager: Optional[Any] = None,
    mode: str = "none",
    max_enrich: int = DEFAULT_MAX_ENRICH,
    default_session: Optional[str] = None,
    redact: bool = False,
    max_item_chars: int = DEFAULT_MAX_MEDIA_TEXT_CHARS,
    wall_clock_budget_seconds: float = DEFAULT_WALL_CLOCK_BUDGET_SECONDS,
    per_item_timeout_seconds: float = DEFAULT_PER_ITEM_TIMEOUT_SECONDS,
    prefer_newest: bool = False,
    ocr_backend: Optional[OCRBackend] = None,
    transcriber: Optional[TranscriberBackend] = None,
    whisper_model_path: Optional[Union[str, Path]] = None,
    transcribe_cmd: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Enrich a flat list of privacy-filtered messages with inline media_text and media_enrichment."""
    items = [(default_session, msg) for msg in messages]
    priority = list(range(len(items) - 1, -1, -1)) if prefer_newest else None
    return _enrich_flat_items(
        items,
        multimodal_index=multimodal_index,
        media_manager=media_manager,
        mode=mode,
        max_enrich=max_enrich,
        redact=redact,
        max_item_chars=max_item_chars,
        wall_clock_budget_seconds=wall_clock_budget_seconds,
        per_item_timeout_seconds=per_item_timeout_seconds,
        priority_order=priority,
        ocr_backend=ocr_backend,
        transcriber=transcriber,
        whisper_model_path=whisper_model_path,
        transcribe_cmd=transcribe_cmd,
    )


def enrich_session_message_groups(
    groups: Sequence[Tuple[str, Sequence[Mapping[str, Any]]]],
    *,
    multimodal_index: Optional[MultimodalIndex],
    media_manager: Optional[Any] = None,
    mode: str = "none",
    max_enrich: int = DEFAULT_MAX_ENRICH,
    redact: bool = False,
    max_item_chars: int = DEFAULT_MAX_MEDIA_TEXT_CHARS,
    wall_clock_budget_seconds: float = DEFAULT_WALL_CLOCK_BUDGET_SECONDS,
    per_item_timeout_seconds: float = DEFAULT_PER_ITEM_TIMEOUT_SECONDS,
    prefer_newest_within_group: bool = True,
    ocr_backend: Optional[OCRBackend] = None,
    transcriber: Optional[TranscriberBackend] = None,
    whisper_model_path: Optional[Union[str, Path]] = None,
    transcribe_cmd: Optional[str] = None,
) -> Tuple[List[List[Dict[str, Any]]], Dict[str, Any]]:
    """Batch-enrich multiple session preview lists in one index lookup and one shared budget."""
    flat_items: List[Tuple[Optional[str], Mapping[str, Any]]] = []
    spans: List[Tuple[int, int]] = []
    priority: List[int] = []

    for sess, msgs in groups:
        start = len(flat_items)
        for m in msgs:
            flat_items.append((sess, m))
        end = len(flat_items)
        spans.append((start, end))
        if prefer_newest_within_group:
            priority.extend(range(end - 1, start - 1, -1))
        else:
            priority.extend(range(start, end))

    enriched_flat, summary = _enrich_flat_items(
        flat_items,
        multimodal_index=multimodal_index,
        media_manager=media_manager,
        mode=mode,
        max_enrich=max_enrich,
        redact=redact,
        max_item_chars=max_item_chars,
        wall_clock_budget_seconds=wall_clock_budget_seconds,
        per_item_timeout_seconds=per_item_timeout_seconds,
        priority_order=priority,
        ocr_backend=ocr_backend,
        transcriber=transcriber,
        whisper_model_path=whisper_model_path,
        transcribe_cmd=transcribe_cmd,
    )
    grouped_out = [enriched_flat[start:end] for start, end in spans]
    return grouped_out, summary

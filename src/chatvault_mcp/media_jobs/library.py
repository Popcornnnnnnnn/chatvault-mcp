# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""One already authorized view. Synthetic assets cannot substitute for registered client data."""

from __future__ import annotations

import base64
import json

from chatvault_mcp.companion.profile import ConnectionProblem
from chatvault_mcp.media_jobs import embedded, export
from chatvault_mcp.media_jobs.catalog import Catalog, Note, Offer, Sticker, Transcript
from chatvault_mcp.media_jobs.gif import frames
from chatvault_mcp.media_jobs.model import MAX_READ, Inventory, Output, Reference, Request
from chatvault_mcp.media_jobs.publisher import Item, suffix
from chatvault_mcp.media_jobs.source import View
from chatvault_mcp.media_jobs.store import Batch, Job, Plan, Store
from chatvault_mcp.messaging.model import Target, digest
from chatvault_mcp.privacy import redact_sensitive


class Library:
    def __init__(self, view: View, target: Target, store: Store):
        self.view, self.target, self.store = view, target, store
        self.local = store.root / "library"
        self.synthetic = store.profile.policy().source == "synthetic"
        self._catalog: Catalog | None = None

    @property
    def catalog(self) -> Catalog:
        if self._catalog is None:
            if not self.synthetic:
                raise ConnectionProblem("synthetic_profile_required")
            self.view.watch(self.store.root / "catalog.json")
            self._catalog = Catalog.read(self.store.profile, self.store.root)
        return self._catalog

    def check(self) -> None:
        if self._catalog is not None and self._catalog != Catalog.read(self.store.profile, self.store.root):
            raise ConnectionProblem("catalog_changed")

    def item(self, ref: Reference) -> Item:
        return Item.select(self.view, self.target, self.catalog, ref)

    def inspect(self, ref: Reference) -> dict:
        room = self.target.session
        msg = self.view.exact(room, ref.source_id)
        entry = self.catalog.find(room, ref.source_id) if self.synthetic else None
        if entry:
            entry.check(msg)
        if isinstance(entry, Note):
            return self.note_info(ref)
        if note := embedded.SharedNote.parse(msg, ref):
            return note.info(ref)
        if ref.revision is not None:
            raise ConnectionProblem("not_a_note")
        status = self.view.media.media_status(room, ref.source_id)
        result = {
            "source_id": ref.source_id,
            "kind": status["media_type"],
            "original_verified": False,
            "variants": [
                {
                    "variant": r["variant"],
                    "source": "local_snapshot",
                    "size": r["size"],
                    "container": r["encrypted_container"],
                    **({"content_verified": r["content_verified"]} if "content_verified" in r else {}),
                }
                for r in status["resources"]
                if r["exists_locally"]
            ],
            "can_acquire": False,
        }
        if isinstance(entry, Offer):
            item = self.item(ref)
            cached = item.cached(self.store)
            if cached:
                result["variants"].append(
                    {
                        "variant": item.variant,
                        "source": "synthetic_cache",
                        "size": item.blob.size,
                        "sha256": cached.sha256,
                    }
                )
            result["can_acquire"] = not cached and not item.local(self.view, self.target, self.store)
            result["expected_size"] = item.blob.size
        if msg["type"] == 34:
            transcript = {"origin": "absent", "text": None}
            if isinstance(entry, Transcript):
                transcript = {"origin": entry.origin, "text": redact_sensitive(entry.text)}
            result["transcript"] = transcript
        return result

    def media(self, sid: str, variant: str = "default", *, wav: bool = False) -> Output:
        if self.synthetic and not wav and variant in ("default", "original"):
            entry = self.catalog.find(self.target.session, sid)
            if isinstance(entry, Offer):
                item = self.item(Reference(source_id=sid))
                if variant == "original" and item.blob.kind != "image":
                    raise ConnectionProblem("image_required")
                cached = item.cached(self.store)
                if cached:
                    return cached
        return export.media(self.view, self.target, sid, variant, wav=wav)

    def stickers(self, selection: list[str] | str = "all") -> list[Sticker]:
        available = {st.id: st for st in self.catalog.stickers if st.session == self.target.session}
        if selection == "all":
            return list(available.values())
        try:
            return [available[key] for key in selection]
        except KeyError:
            raise ConnectionProblem("sticker_unavailable") from None

    def list_stickers(self, offset: int, limit: int, inventory: Inventory) -> dict:
        if offset < 0 or not 1 <= limit <= 100:
            raise ConnectionProblem("invalid_page")
        if inventory == "chat":
            return embedded.inventory(self.view, self.target.session, offset, limit)
        available = self.stickers()
        page = []
        known = {}
        for pos, st in enumerate(available[: offset + limit]):
            duplicate = known.get(st.asset.sha256)
            known.setdefault(st.asset.sha256, st.id)
            if pos >= offset:
                page.append(
                    {
                        "id": st.id,
                        "size": st.asset.size,
                        "sha256": st.asset.sha256,
                        "duplicate_of": duplicate,
                        "present": st.asset.identity(self.local) is not None,
                    }
                )
        return {
            "stickers": page,
            "total": len(available),
            "offset": offset,
            "has_more": offset + len(page) < len(available),
        }

    def sticker(self, row: Sticker, seq: int) -> Output:
        if row.asset.identity(self.local):
            self.view.watch(self.local / row.asset.sha256)
        data = row.asset.read(self.local)
        ext = suffix(row.asset)
        count = frames(data) if ext == ".gif" else 1
        return Output(
            f"sticker-{seq:05d}" + ext,
            {
                "source": "synthetic_library",
                "sticker_id": row.id,
                "frames": count,
                "animated": count > 1,
            },
            data,
        )

    def preview(self, sticker_id: str, inventory: Inventory) -> dict:
        if inventory == "chat":
            output = embedded.sticker(self.view, self.target.session, sticker_id, 0, preview=True)
        else:
            row = self.stickers([sticker_id])[0]
            if row.asset.size > MAX_READ:
                raise ConnectionProblem("preview_too_large")
            output = self.sticker(row, 0)
        return {
            **output.info,
            "format": output.name.rsplit(".", 1)[1],
            "sha256": output.sha256,
            "base64": base64.b64encode(output.data).decode("ascii"),
        }

    def note(self, ref: Reference) -> Note | embedded.SharedNote:
        msg = self.view.exact(self.target.session, ref.source_id)
        note = self.catalog.find(self.target.session, ref.source_id) if self.synthetic else None
        if not isinstance(note, Note):
            if shared := embedded.SharedNote.parse(msg, ref):
                return shared
            raise ConnectionProblem("note_unavailable")
        note.check(msg)
        if ref.revision is not None and note.revision != ref.revision:
            raise ConnectionProblem("stale_note")
        if ref.index is not None:
            note.item(ref)
        return note

    def note_info(self, ref: Reference, note: Note | embedded.SharedNote | None = None) -> dict:
        note = note or self.note(ref)
        if isinstance(note, embedded.SharedNote):
            return note.info(ref)
        entries = []
        for i, asset in enumerate(note.items):
            if ref.index is not None and ref.index != i:
                continue
            element = Reference(source_id=ref.source_id, revision=note.revision, index=i)
            item = self.item(element)
            location = (
                "synthetic_library"
                if asset.identity(self.local)
                else ("synthetic_cache" if item.cached(self.store) else "missing")
            )
            entries.append(
                {
                    "index": i,
                    "name": redact_sensitive(asset.name),
                    "kind": asset.kind,
                    "size": asset.size,
                    "sha256": asset.sha256,
                    "source": location,
                }
            )
        return {
            "kind": "note",
            "source_id": ref.source_id,
            "revision": note.revision,
            "title": redact_sensitive(note.title),
            "body": redact_sensitive(note.body),
            "items": entries,
        }

    def attachment(self, ref: Reference) -> Output:
        item = self.item(ref)
        cached = item.cached(self.store)
        if not cached and item.blob.identity(self.local):
            self.view.watch(self.local / item.blob.sha256)
        data = cached.data if cached else item.blob.read(self.local)
        return Output(
            f"item-{ref.index:04d}" + suffix(item.blob),
            {
                "source": "synthetic_cache" if cached else "synthetic_library",
                "source_id": ref.source_id,
                "revision": ref.revision,
                "index": ref.index,
                "kind": item.blob.kind,
            },
            data,
        )

    def _media_pin(self, output: Output) -> str:
        fields = ("source_id", "kind", "variant", "source", "container", "source_sha256")
        return digest(self.view.revision, [output.info.get(key) for key in fields])

    def _note_plan(self, ref: Reference, note: Note | embedded.SharedNote) -> Plan:
        count = 1 if ref.index is not None else 1 + len(note.items)
        binding = note.info(ref) if isinstance(note, embedded.SharedNote) else note.model_dump()
        return Plan(self.view.scope, digest(self.view.revision, binding), count)

    def plan(self, request: Request) -> Plan:
        sid = request.reference.source_id if request.reference else None
        if request.method == "acquire":
            return self.item(request.reference).plan(self.view, self.target, self.store)
        if request.method == "chat":
            count = self.view.count(self.target.session)
            binding = None
        elif request.method == "stickers":
            rows = self.stickers(request.stickers)
            if not rows:
                raise ConnectionProblem("empty_selection")
            count, binding = len(rows), [row.model_dump() for row in rows]
        elif request.method == "chat_stickers":
            binding = request.stickers
            count = (
                embedded.inventory(self.view, self.target.session, 0, 0)["total"] if binding == "all" else len(binding)
            )
            if not count:
                raise ConnectionProblem("empty_selection")
        elif request.method == "note":
            return self._note_plan(request.reference, self.note(request.reference))
        else:
            output = self.media(sid, request.variant)
            if request.method == "wav" and output.info["kind"] != "audio":
                raise ConnectionProblem("voice_required")
            return Plan(self.view.scope, self._media_pin(output), 1, expected=len(output.data))
        return Plan(self.view.scope, digest(self.view.revision, binding), count)

    def batch(self, job: Job) -> Batch:
        req, ref = job.request, job.request.reference
        if job.plan.scope != self.view.scope:
            raise ConnectionProblem("scope_changed")
        if req.method == "acquire":
            rule = None
            if job.rule_id:
                version, rule = self.store.rule(self.target, self.view.scope)
                if job.rule_id != version:
                    raise ConnectionProblem("rule_changed")
            content = self.item(ref).acquire(self.view, self.target, self.store, job.plan, rule)
            return Batch(1, True, (content,))
        if req.method == "chat":
            if digest(self.view.revision, None) != job.plan.pin:
                raise ConnectionProblem("snapshot_changed")
            msgs, cursor = self.view.page(self.target.session, job.cursor, 8 if req.include_media else 128)
            rows, extras = export.transcript(
                self.view, self.target, msgs, job.done, self.media if req.include_media else None
            )
            return Batch(len(rows), cursor is None, tuple(extras), cursor, export.render(rows, req.format or "jsonl"))
        if req.method in ("media", "wav"):
            output = self.media(ref.source_id, req.variant, wav=req.method == "wav")
            if self._media_pin(output) != job.plan.pin:
                raise ConnectionProblem("source_changed")
            return Batch(1, True, (output,))
        if req.method == "chat_stickers":
            return embedded.sticker_batch(self.view, job)
        if req.method == "stickers":
            if self.plan(req) != job.plan:
                raise ConnectionProblem("source_changed")
            rows = self.stickers(req.stickers)
            results = []
            for pos in range(job.done, min(job.done + 8, len(rows))):
                try:
                    output = self.sticker(rows[pos], pos)
                except ConnectionProblem as exc:
                    output = Output(f"sticker-{pos:05d}", {"sticker_id": rows[pos].id, "error": exc.code})
                results.append(output)
            return Batch(len(results), job.done + len(results) == len(rows), tuple(results))
        note = self.note(ref)
        if self._note_plan(ref, note) != job.plan:
            raise ConnectionProblem("source_changed")
        if ref.index is None and job.done == 0:
            document = json.dumps(self.note_info(ref, note), ensure_ascii=False, indent=2).encode()
            source = "local_snapshot" if isinstance(note, embedded.SharedNote) else "synthetic_library"
            output = Output(
                "note.json",
                {"source": source, "revision": ref.revision, "source_id": ref.source_id},
                document,
            )
        else:
            item = ref if ref.index is not None else ref.model_copy(update={"index": job.done - 1})
            try:
                output = (
                    note.attachment(self.view, item) if isinstance(note, embedded.SharedNote) else self.attachment(item)
                )
            except ConnectionProblem as exc:
                output = Output(f"item-{item.index:04d}", {"index": item.index, "error": exc.code})
        return Batch(1, job.done + 1 == job.plan.total, (output,))

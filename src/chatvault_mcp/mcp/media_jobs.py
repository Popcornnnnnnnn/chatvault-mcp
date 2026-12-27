# Copyright (C) 2026 chatvault-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Optional stdio tools. The owner alone initializes stores, approves work, sets rules and saves files."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Callable

from mcp.server.fastmcp import FastMCP

from chatvault_mcp.companion.profile import ConnectionProblem, Identifier
from chatvault_mcp.mcp.metadata import tool_annotation_for
from chatvault_mcp.media_jobs.model import MAX_READ, Inventory, JobID, Login, Reference, Request
from chatvault_mcp.media_jobs.service import Jobs, envelope
from chatvault_mcp.messaging.model import Target
from chatvault_mcp.privacy_scope import PrivacyMetadataError


def install_media(server: FastMCP, jobs: Jobs) -> None:
    async def call(method: Callable, *args) -> dict:
        try:
            result = await asyncio.to_thread(method, *args)
        except ConnectionProblem as exc:
            result = {"state": "unavailable", "code": exc.code}
        except (OSError, sqlite3.Error, TypeError, ValueError, LookupError, PrivacyMetadataError):
            result = {"state": "unavailable", "code": "media_unavailable"}
        return envelope(jobs, result)

    @server.tool(annotations=tool_annotation_for("wechat_media_search"))
    async def wechat_media_search(login: Login, query: str, limit: int = 20, offset: int = 0) -> dict:
        """Search visible chat text, file names and attributed favorites on one selected login."""
        return await call(jobs.sources.search, login, query, limit, offset)

    @server.tool(annotations=tool_annotation_for("wechat_media_info"))
    async def wechat_media_info(target: Target, reference: Reference) -> dict:
        """Inspect actual local variants, transcript provenance or the current shared note revision."""
        return await call(jobs.inspect, target, reference)

    @server.tool(annotations=tool_annotation_for("wechat_media_stickers"))
    async def wechat_media_stickers(
        target: Target, offset: int = 0, limit: int = 50, inventory: Inventory = "saved"
    ) -> dict:
        """Page saved demo stickers or use inventory=chat for visible sticker messages in this snapshot."""
        return await call(jobs.stickers, target, offset, limit, inventory)

    @server.tool(annotations=tool_annotation_for("wechat_media_sticker_preview"))
    async def wechat_media_sticker_preview(
        target: Target, sticker_id: Identifier, inventory: Inventory = "saved"
    ) -> dict:
        """Use the same inventory as the list. Return verified local image bytes and GIF frame count."""
        return await call(jobs.preview, target, sticker_id, inventory)

    @server.tool(annotations=tool_annotation_for("wechat_media_scan"))
    async def wechat_media_scan(target: Target, advance: bool = False, offset: int = 0, limit: int = 50) -> dict:
        """Queue one page under an existing synthetic rule. Set advance to process eligible items now."""
        return await call(jobs.scan, target, advance, offset, limit)

    @server.tool(annotations=tool_annotation_for("wechat_media_job_start"))
    async def wechat_media_job_start(request: Request) -> dict:
        """Queue a scoped export (chat_stickers for chat IDs) or approved demo acquisition. Advance with job_run."""
        return await call(jobs.start, request)

    @server.tool(annotations=tool_annotation_for("wechat_media_job_run"))
    async def wechat_media_job_run(job_id: JobID, steps: int = 1) -> dict:
        """Advance at most 100 batches. Resume a paused job only after rechecking its scope and limits."""
        return await call(jobs.run, job_id, steps)

    @server.tool(annotations=tool_annotation_for("wechat_media_job_get"))
    async def wechat_media_job_get(job_id: JobID, offset: int = 0, limit: int = 50) -> dict:
        """Inspect durable progress and paged item outcomes. This never advances work."""
        return await call(jobs.get, job_id, offset, limit)

    @server.tool(annotations=tool_annotation_for("wechat_media_job_cancel"))
    async def wechat_media_job_cancel(job_id: JobID) -> dict:
        """Cancel pending work and discard unpublished bytes. Terminal jobs retain their outcome."""
        return await call(jobs.cancel, job_id)

    @server.tool(annotations=tool_annotation_for("wechat_media_job_read"))
    async def wechat_media_job_read(job_id: JobID, name: str, offset: int = 0, limit: int = MAX_READ) -> dict:
        """Read one published artifact in base64 chunks, with the full SHA-256 and continuation offset."""
        return await call(jobs.read, job_id, name, offset, limit)

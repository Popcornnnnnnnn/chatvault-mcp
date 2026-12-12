# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Keep every P4 inventory item, evidence level, behavioral test and published tool in sync."""

import re
from pathlib import Path

from tests.media_jobs import test_acquisition as acquisition
from tests.media_jobs import test_boundaries as boundaries
from tests.media_jobs import test_exports as exports
from tests.media_jobs import test_selection as selection
from tests.media_jobs import test_sources as sources
from wechat_mcp.mcp.connection import create_connection_server
from wechat_mcp.mcp.media_jobs import install_media

DOCS = Path(__file__).resolve().parents[2] / "docs"
GATES = {
    "SYS10": ("L", boundaries.test_cancellation_between_read_and_commit_from_another_worker),
    "READ06": ("L", sources.test_global_search_scopes_sources_before_paging),
    "READ07": ("L", exports.test_three_transcript_formats_order_missing_policy_and_atomic_save),
    "MED01": ("L", selection.test_image_variants_never_promote_an_available_fallback),
    "MED02": ("L", exports.test_cached_bytes_digest_and_actual_variant),
    "MED03": ("C", acquisition.test_authorized_acquisition_reopens_exact_bytes_and_source),
    "MED04": ("C", acquisition.test_changed_sources_cannot_complete_acquisition),
    "MED05": ("C", acquisition.test_low_disk_resume_and_rule_change_never_revive_old_job),
    "MED06": ("L", exports.test_voice_transcript_provenance_wav_and_decoder_absence),
    "MED07": ("C", exports.test_voice_transcript_provenance_wav_and_decoder_absence),
    "MED08": ("C", exports.test_large_inventory_paging_duplicates_missing_and_animated_export),
    "MED09": ("C", exports.test_sticker_batch_selection_and_per_item_failures),
    "MED10": ("C", exports.test_note_document_exact_revision_and_slot),
    "MED11": ("C", acquisition.test_per_person_group_and_note_rules_with_independent_budgets),
}


def test_offline_coverage_matches_the_fourteen_matrix_rows():
    matrix = (DOCS / "FEATURE_MATRIX.md").read_text(encoding="utf8")
    rows = [line.split("|") for line in matrix.splitlines() if re.match(r"^\| [A-Z]+\d+ ", line)]
    phase = [(row[1].strip(), row[4].split()[1]) for row in rows if row[4].strip().startswith("P4 ")]
    accepted = (DOCS / "ACCEPTANCE.md").read_text(encoding="utf8").split("## P4 — media jobs")[1].split("\n## ")[0]
    assert sorted(phase) == sorted((label, entry[0]) for label, entry in GATES.items())
    assert sorted(GATES) == sorted(re.findall(r"^\| ([A-Z]+\d+) ", accepted, re.MULTILINE))
    assert len(phase) == 14 and all(callable(case) for _, case in GATES.values())


async def test_published_tool_names_are_exact_and_opt_in(jobs):
    server = create_connection_server(jobs.sources.manager, jobs.sources.snapshot, message_tools=True)
    before = {tool.name for tool in await server.list_tools()}
    install_media(server, jobs)
    after = {tool.name for tool in await server.list_tools()}
    guide = (DOCS / "MEDIA_JOBS.md").read_text(encoding="utf8")
    assert len(before) == 11 and len(after) == 21
    assert after - before == set(re.findall(r"^\| \x60(wechat_media_\w+)\x60 ", guide, re.MULTILINE))

# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Every P3 row has a behavioral test. Live release criteria remain separate."""

import re
from pathlib import Path

from tests.messaging import test_action_stdio as sdk
from tests.messaging import test_actions as actions
from tests.messaging import test_history as history
from tests.messaging import test_profile_reads as scoped

DOCS = Path(__file__).resolve().parents[2] / "docs"
GATES = {
    "READ02": scoped.test_printed_stdio_profile_reads_before_and_after_revocation,
    "READ03": history.test_tied_pages_context_and_search_have_one_order,
    "READ04": history.test_sender_time_conversation_and_type_apply_together,
    "READ08": history.test_structured_messages_preserve_identity_and_compact_fallback,
    "MSG02": sdk.test_dual_profiles_same_references_are_never_interchangeable,
    "MSG03": actions.test_media_and_reference_have_independent_identities,
    "MSG04": actions.test_mention_exact_ids_refreshed_on_apply,
    "MSG05": actions.test_invalid_attachment_type,
    "MSG06": actions.test_asset_rechecked_after_preview,
    "MSG07": actions.test_sticker_never_substitutes_identical_bytes,
    "MSG09": actions.test_mark_read_is_source_bound_and_never_changes_raw_snapshot,
    "MSG10": actions.test_recall_selected_outgoing_only_and_enforce_expiry,
    "MSG11": actions.test_favorite_reports_missing_local_resources,
}


def test_all_phase_three_scenarios_are_accounted_for():
    inventory = (DOCS / "FEATURE_MATRIX.md").read_text(encoding="utf8")
    checks = (DOCS / "ACCEPTANCE.md").read_text(encoding="utf8").split("## P3 — targeted messages")[1].split("\n## ")[0]
    rows = [row.split("|") for row in inventory.splitlines() if re.match(r"^\| [A-Z]+\d+ ", row)]
    matrix = [row[1].strip() for row in rows if row[4].strip().startswith("P3 ")]
    required = re.findall(r"^\| ([A-Z]+\d+) ", checks, re.MULTILINE)
    assert sorted(matrix) == sorted(GATES) == sorted(required)
    assert len(GATES) == 13 and all(callable(case) for case in GATES.values())

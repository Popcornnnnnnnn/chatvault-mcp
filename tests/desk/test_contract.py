# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Cover the original 25 rows, including limits on native effects, in runnable scenarios."""

import re
from pathlib import Path

from tests.desk import test_alerts as alerts
from tests.desk import test_archive as archive
from tests.desk import test_decisions as decisions
from tests.desk import test_desktop as desktop
from tests.desk import test_operations as operations
from tests.desk import test_rules as rules
from wechat_mcp.desk.api import READ
from wechat_mcp.desk.changes import Intent
from wechat_mcp.desk.events import KINDS

DOCS = Path(__file__).resolve().parents[2] / "docs"
GATES = {
    "MSG13": ("W", archive.test_authorized_voice_and_text_repeat_never_change_representation),
    "GRP08": ("U", alerts.test_only_adjacent_complete_group_observations_report_departures),
    "GRP09": ("U", alerts.test_group_badges_follow_actual_roles_and_selected_colors),
    "AUTO01": ("L", decisions.test_default_exclusions_self_loop_and_decision_purge),
    "AUTO02": ("U", decisions.test_share_clone_split_reorder_undo_and_exact_priority),
    "AUTO03": ("L", decisions.test_one_decision_and_separate_ordered_parts),
    "AUTO04": ("L", rules.test_modes_and_unicode),
    "AUTO05": ("L", decisions.test_restart_preserves_independent_cursors_and_peer_overrides),
    "AUTO06": ("W", operations.test_exit_between_parts_never_advances_unknown),
    "AUTO07": ("L", rules.test_midnight_end_exclusive_and_daylight_transitions),
    "AUTO08": ("U", decisions.test_default_exclusions_self_loop_and_decision_purge),
    "REC01": ("L", archive.test_own_other_disappearance_and_notice_only_are_distinct),
    "REC02": ("L", archive.test_kind_matrix_and_distinct_forward_representations),
    "REC03": ("L", archive.test_source_destination_kind_denial_and_scrub_on_exclusion),
    "REC04": ("U", archive.test_mask_temporary_hide_restore_and_dependent_alert_deletion),
    "REC05": ("U", archive.test_mask_temporary_hide_restore_and_dependent_alert_deletion),
    "REC06": ("W", archive.test_kind_matrix_and_distinct_forward_representations),
    "PAY01": ("U", alerts.test_arrival_and_evidenced_totals_by_currency),
    "PAY02": ("U/W", alerts.test_pause_quiet_overrides_exclusion_and_approval),
    "PAY03": ("U", alerts.test_arrival_and_evidenced_totals_by_currency),
    "UI01": ("U", desktop.test_reviewed_appearance_long_aliases_pins_timestamps_navigation_and_reset),
    "UI02": ("U", desktop.test_reviewed_appearance_long_aliases_pins_timestamps_navigation_and_reset),
    "UI03": ("U/X", desktop.test_reviewed_appearance_long_aliases_pins_timestamps_navigation_and_reset),
    "UI04": ("U", desktop.test_visibility_and_authorized_movie_bytes_use_separate_defaults),
    "UI06": ("U", desktop.test_import_domain_choices_override_toggle_count_and_private_history),
}


def test_acceptance_covers_each_frozen_p6_id_and_path():
    table = (DOCS / "FEATURE_MATRIX.md").read_text(encoding="utf8")
    inventory = [row.split("|") for row in table.splitlines() if re.match(r"^\| [A-Z]+\d+ ", row)]
    phase = [(row[1].strip(), row[4].split()[1]) for row in inventory if row[4].strip().startswith("P6 ")]
    assert len(inventory) == 103 and len(phase) == 25
    assert sorted(phase) == sorted((key, path) for key, (path, _) in GATES.items())
    coverage = (
        (DOCS / "ACCEPTANCE.md").read_text(encoding="utf8").split("## P6 — desktop workspace")[1].split("\n## ")[0]
    )
    assert sorted(GATES) == sorted(re.findall(r"^\| ([A-Z]+\d+) ", coverage, re.MULTILINE))
    assert all(callable(example) for _, example in GATES.values())


def test_desktop_guide_matches_exposed_tools_review_kinds_and_recall_types():
    guide = (DOCS / "DESKTOP.md").read_text(encoding="utf8")
    tools = re.findall(r"^\| `wechat_desktop_(\w+)` \|", guide, re.MULTILINE)
    assert sorted(tools) == sorted(READ) and len(tools) == 8
    operations = Intent.model_json_schema()["properties"]["change"]["discriminator"]["mapping"]
    assert len(operations) == 19
    for kind in (*operations, *KINDS):
        assert f"`{kind}`" in guide

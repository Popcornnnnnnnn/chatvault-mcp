# Copyright (C) 2026 wechat-mcp contributors
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 3 or later.

"""Tie the frozen inventory to runnable behavioral checks and the published tool contract."""

import re
from pathlib import Path

from tests.social import test_cli as cli
from tests.social import test_directory as directory
from tests.social import test_feed as feed
from tests.social import test_groups as groups
from tests.social import test_people as people
from tests.social import test_publishing as publishing
from tests.social import test_registered as registered
from wechat_mcp.social.api import ACTIONS, ARCHIVE, DEMO, READ
from wechat_mcp.social.intents import Request

DOCS = Path(__file__).resolve().parents[2] / "docs"
GATES = {
    "READ05": ("L", registered.test_optional_account_categories_member_alias_and_hidden_roles),
    "MSG08": ("W", people.test_card_requires_two_bound_identities),
    "MSG12": ("W", groups.test_pin_current_group_and_message_only),
    "PPL01": ("U", cli.test_interactive_picker_disambiguates_names),
    "PPL02": ("L", directory.test_contact_sections_duplicate_names_and_explicit_fields),
    "PPL03": ("L", directory.test_tags_privacy_and_distinct_page_counts),
    "PPL04": ("W", people.test_labels_duplicate_rename_and_delete_conflict),
    "PPL05": ("W", people.test_exact_100_member_batch_and_boundaries),
    "PPL06": ("W", people.test_remarks_and_each_permission_round_trip),
    "PPL07": ("W", people.test_remarks_and_each_permission_round_trip),
    "PPL08": ("W", people.test_remarks_and_each_permission_round_trip),
    "PPL09": ("W", people.test_request_accept_checks_expiry_subject_and_revision),
    "PPL10": ("W", people.test_outgoing_request_group_membership_and_no_blind_retry),
    "PPL11": ("W", people.test_delete_requires_history_and_label_confirmation),
    "GRP01": ("L", directory.test_membership_roles_pinyin_and_nonfriend_mutual_groups),
    "GRP02": ("L", directory.test_membership_roles_pinyin_and_nonfriend_mutual_groups),
    "GRP03": ("W", groups.test_membership_is_distinct_from_pending_invitation_and_protected_roles),
    "GRP04": ("C/W", directory.test_group_code_requires_media_membership_and_freshness),
    "GRP05": ("W", groups.test_rename_plain_notice_and_separate_preferences),
    "GRP06": ("W", groups.test_revoked_role_and_missing_ownership_stop_management),
    "GRP07": ("W", groups.test_leave_ordinary_group_retains_history_and_expires_access),
    "MOM01": ("L", feed.test_timeline_album_and_interaction_visibility),
    "MOM02": ("L", registered.test_registered_post_requires_normalized_local_bytes_and_filters_nested_identities),
    "MOM03": ("L", feed.test_export_manifest_time_count_and_non_reusable_handle),
    "MOM04": ("W", publishing.test_like_as_self_and_reply_to_one_visible_comment),
    "MOM05": ("W", publishing.test_parent_disappears_without_a_revision_bump),
    "MOM06": ("W", publishing.test_exact_audience_media_and_author_only_delete),
    "MOM07": ("W", publishing.test_exact_audience_media_and_author_only_delete),
    "NOTE01": ("L", feed.test_favorites_combined_filters_and_exact_attachment_read),
    "NOTE02": ("L", feed.test_local_snapshot_author_age_missing_categories_and_registered_note),
    "NOTE03": ("W", publishing.test_own_note_creation_revision_and_attachment_order),
    "NOTE04": ("W", publishing.test_own_note_creation_revision_and_attachment_order),
    "NOTE05": ("W", publishing.test_note_share_single_friend_and_changed_attachment),
}


def test_social_matrix_has_one_acceptance_row_and_a_behavioral_case_per_id():
    text = (DOCS / "FEATURE_MATRIX.md").read_text(encoding="utf8")
    inventory = [row.split("|") for row in text.splitlines() if re.match(r"^\| [A-Z]+\d+ ", row)]
    phase = [(row[1].strip(), row[4].split()[1]) for row in inventory if row[4].strip().startswith("P5 ")]
    accepted = (
        (DOCS / "ACCEPTANCE.md").read_text(encoding="utf8").split("## P5 — social workspace")[1].split("\n## ")[0]
    )
    assert len(phase) == 33 and sorted(phase) == sorted((ident, path) for ident, (path, _) in GATES.items())
    assert sorted(GATES) == sorted(re.findall(r"^\| ([A-Z]+\d+) ", accepted, re.MULTILINE))
    assert all(callable(case) for _, case in GATES.values())


def test_social_guide_matches_advertised_operations_and_discriminator():
    guide = (DOCS / "SOCIAL.md").read_text(encoding="utf8")
    names = re.findall(r"^\| `wechat_social_(\w+)` ", guide, re.MULTILINE)
    assert len(names) == 18 and sorted(names) == sorted({**READ, **ARCHIVE, **DEMO, **ACTIONS})
    kinds = Request.model_json_schema()["properties"]["change"]["discriminator"]["mapping"]
    changes = guide.split("## Change kinds")[1].split("\n## ")[0]
    documented = re.findall(r"^\| `(\w+)` ", changes, re.MULTILINE)
    assert len(kinds) == 28 and sorted(documented) == sorted(kinds)

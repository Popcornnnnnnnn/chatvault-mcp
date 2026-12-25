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

"""Deterministic evidence verification, zero-dep HTML reports, and private exporters."""
from chatvault_mcp.reports.evidence import EvidenceValidator
from chatvault_mcp.reports.exporters import (
    export_jsonl,
    export_obsidian_markdown,
    export_offline_html_transcript,
    export_safe_csv,
)
from chatvault_mcp.reports.obsidian_sync import (
    DEFAULT_WATERMARK_FILENAME,
    LEGACY_MANAGED_END,
    LEGACY_MANAGED_START,
    MANAGED_END,
    MANAGED_START,
    export_obsidian_incremental,
    extract_article_clipping,
    load_obsidian_watermark,
    merge_managed_block,
    sanitize_clipping_url,
    save_obsidian_watermark,
    sync_obsidian_vault,
)
from chatvault_mcp.reports.html_reports import (
    compute_portrait_metrics,
    extract_style_profile,
    render_daily_digest_html,
    render_favorites_html,
    render_portrait_html,
)

__all__ = [
    "DEFAULT_WATERMARK_FILENAME",
    "EvidenceValidator",
    "LEGACY_MANAGED_END",
    "LEGACY_MANAGED_START",
    "MANAGED_END",
    "MANAGED_START",
    "compute_portrait_metrics",
    "extract_article_clipping",
    "extract_style_profile",
    "load_obsidian_watermark",
    "merge_managed_block",
    "render_daily_digest_html",
    "render_favorites_html",
    "render_portrait_html",
    "sanitize_clipping_url",
    "save_obsidian_watermark",
    "sync_obsidian_vault",
    "export_obsidian_incremental",
    "export_obsidian_markdown",
    "export_offline_html_transcript",
    "export_jsonl",
    "export_safe_csv",
]

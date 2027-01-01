# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Deterministic JSON and Markdown rendering for receipt selection reports."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from .analyzer import MemoryEntry, ReportAnalysis, WindowAnalysis


def _fmt_share(value: float | None) -> str:
    if value is None:
        return "unavailable"
    return f"{value:.2f}%"


def _fmt_delta_bytes(value: int) -> str:
    return f"{value:+d} B"


def _fmt_delta_pp(value: float | None) -> str:
    if value is None:
        return "unavailable"
    return f"{value:+.2f} pp"


def build_json_report(analysis: ReportAnalysis) -> dict[str, Any]:
    """Return a JSON-serializable report containing aliases, counts, and bytes only."""
    return {
        "schema_version": analysis.schema_version,
        "request_scope_alias": analysis.request_scope_alias,
        "windows": (
            [asdict(analysis.window_1)]
            if analysis.window_2 is None
            else [asdict(analysis.window_1), asdict(analysis.window_2)]
        ),
        "comparison": {
            "entries": [asdict(row) for row in analysis.comparison],
            "window_1_only_aliases": list(analysis.window_1_only_aliases),
            "window_2_only_aliases": list(analysis.window_2_only_aliases),
        }
        if analysis.window_2 is not None
        else None,
        "limitations": list(analysis.limitations),
    }


def _render_ranking_table(title: str, entries: tuple[MemoryEntry, ...]) -> list[str]:
    lines = [f"### {title}", ""]
    if not entries:
        lines.extend(["_No Atomic Memory selections in this window._", ""])
        return lines
    lines.extend([
        "| Memory | Source Scope | Selections | Distinct requests | Rendered bytes | Byte share | Truncated |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for entry in entries:
        lines.append(
            f"| `{entry.memory_alias}` | `{entry.source_scope_alias}` | {entry.selections} "
            f"| {entry.distinct_requests} | {entry.rendered_bytes} B | {_fmt_share(entry.byte_share_pct)} "
            f"| {entry.truncated_selections} |"
        )
    lines.append("")
    return lines


def _render_window_section(window: WindowAnalysis) -> list[str]:
    lines = [
        f"## Window `{window.label}`",
        "",
        f"- Request Scope alias: `{window.request_scope_alias or 'none'}`",
        f"- Input rows: {window.total_rows} (duplicates skipped: {window.duplicate_rows_skipped})",
        f"- Measured requests: {window.measured_requests} (valid empty Atomic Memory requests: {window.empty_atomic_requests})",
        f"- Missing receipts (excluded from measured requests): {window.missing_receipts}",
        f"- Atomic Memory selections: {window.total_selections}",
        f"- Total rendered bytes: {window.total_rendered_bytes} B",
        f"- Truncated selections: {window.total_truncated_selections}",
        f"- Byte share status: {'available' if window.byte_share_available else 'unavailable (total rendered bytes is 0)'}",
        "",
    ]
    lines.extend(_render_ranking_table("Top 10 by selection count", window.top_by_selections))
    lines.extend(_render_ranking_table("Top 10 by byte share", window.top_by_byte_share))
    if window.entries:
        lines.extend([
            "### Exact revision breakdown",
            "",
            "| Memory | Source Scope | Revision | Selections | Distinct requests | Rendered bytes | Byte share | Truncated |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for entry in window.entries:
            for rev in entry.revisions:
                lines.append(
                    f"| `{entry.memory_alias}` | `{entry.source_scope_alias}` | {rev.revision} "
                    f"| {rev.selections} | {rev.distinct_requests} | {rev.rendered_bytes} B "
                    f"| {_fmt_share(rev.byte_share_pct)} | {rev.truncated_selections} |"
                )
        lines.append("")
    return lines


def _render_comparison_section(analysis: ReportAnalysis) -> list[str]:
    lines = [
        "## Window comparison (`window-1` -> `window-2`)",
        "",
        f"- Request Scope alias: `{analysis.request_scope_alias or 'none'}`",
        f"- Present only in `window-1`: {', '.join(f'`{a}`' for a in analysis.window_1_only_aliases) or 'none'}",
        f"- Present only in `window-2`: {', '.join(f'`{a}`' for a in analysis.window_2_only_aliases) or 'none'}",
        "",
    ]
    if not analysis.comparison:
        lines.extend(["_No Atomic Memory selections in either window._", ""])
        return lines
    lines.extend([
        "| Memory | Source Scope | Presence | W1 bytes | W2 bytes | Byte delta | W1 share | W2 share | Share delta | W1 sel | W2 sel |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for row in analysis.comparison:
        lines.append(
            f"| `{row.memory_alias}` | `{row.source_scope_alias}` | `{row.presence}` "
            f"| {row.window_1_rendered_bytes} B | {row.window_2_rendered_bytes} B "
            f"| {_fmt_delta_bytes(row.delta_rendered_bytes)} "
            f"| {_fmt_share(row.window_1_byte_share_pct)} | {_fmt_share(row.window_2_byte_share_pct)} "
            f"| {_fmt_delta_pp(row.delta_byte_share_pp)} "
            f"| {row.window_1_selections} | {row.window_2_selections} |"
        )
    lines.append("")
    return lines


def render_markdown_report(analysis: ReportAnalysis) -> str:
    """Render a deterministic Markdown report with consistent aliases and explicit limitations."""
    lines = [
        "# Atomic Memory selection report",
        "",
        f"- Schema: `{analysis.schema_version}`",
        "",
    ]
    lines.extend(_render_window_section(analysis.window_1))
    if analysis.window_2 is not None:
        lines.extend(_render_window_section(analysis.window_2))
        lines.extend(_render_comparison_section(analysis))
    lines.extend(["## Limitations", ""])
    for item in analysis.limitations:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)

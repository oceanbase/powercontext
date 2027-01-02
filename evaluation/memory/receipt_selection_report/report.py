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

"""Deterministic, content-free JSON and Markdown rendering for receipt selection reports."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .analyze import SelectionReport, WindowComparison, WindowReport

REPORT_SCHEMA_VERSION = "powercontext.receipt-selection-report.v1"

NON_CLAIMS: tuple[str, ...] = (
    "This report summarizes observed Atomic Memory selections and rendered UTF-8 bytes from input receipt records only.",
    "Selection counts and byte shares do not establish memory relevance, redundancy, or factual quality.",
    "Receipt observations do not establish downstream delivery to an agent, model attention, or actual token savings.",
    "All Scope and Artifact identifiers are replaced with deterministic aliases; queries, memory bodies, prepared "
    "content, credentials, raw IDs, and digests are excluded.",
)


def report_payload(report: SelectionReport) -> dict[str, Any]:
    """Return the deterministic machine-readable report dictionary with pure JSON types."""
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "request_scope": report.request_scope,
        "source_scope_count": report.source_scope_count,
        "distinct_memory_count": report.distinct_memory_count,
        "top_n": report.top_n,
        "window1": _to_json_types(asdict(report.window1)),
        "window2": None if report.window2 is None else _to_json_types(asdict(report.window2)),
        "comparison": None if report.comparison is None else _to_json_types(asdict(report.comparison)),
        "non_claims": list(NON_CLAIMS),
    }


def _to_json_types(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _to_json_types(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_types(item) for item in value]
    return value


def render_json(report: SelectionReport) -> str:
    """Serialize the report to canonical pretty-printed JSON with trailing LF."""
    return json.dumps(report_payload(report), ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def render_markdown(report: SelectionReport) -> str:
    """Render a deterministic, anonymized Markdown report."""
    lines = [
        "# Atomic Memory receipt selection report",
        "",
        f"- Schema: `{REPORT_SCHEMA_VERSION}`",
        f"- Request scope: `{report.request_scope}`",
        f"- Observed source scopes: {report.source_scope_count}",
        f"- Distinct Atomic Memories across window(s): {report.distinct_memory_count}",
    ]

    lines.extend(_render_window_section("Window 1", report.window1))
    if report.window2 is not None:
        lines.extend(_render_window_section("Window 2", report.window2))
    if report.comparison is not None:
        lines.extend(_render_comparison_section(report.comparison))

    lines.extend([
        "",
        "## Privacy and non-claims",
        "",
        *(f"- {item}" for item in NON_CLAIMS),
    ])
    return "\n".join(lines) + "\n"


def write_reports(output_dir: Path, report: SelectionReport) -> tuple[Path, Path]:
    """Write ``report.json`` and ``report.md`` with UTF-8 encoding and LF line endings."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "report.json"
    md_path = output_dir / "report.md"
    json_path.write_text(render_json(report), encoding="utf-8", newline="\n")
    md_path.write_text(render_markdown(report), encoding="utf-8", newline="\n")
    return json_path, md_path


def _render_window_section(title: str, window: WindowReport) -> list[str]:
    lines = [
        "",
        f"## {title}",
        "",
        f"- Request scope: `{window.request_scope}`",
        f"- Total input rows: {window.total_rows}",
        f"- Measured requests: {window.measured_requests} (empty-selection requests: {window.empty_selection_requests})",
        f"- Missing-receipt rows (excluded from measured requests): {window.missing_receipt_rows}",
        f"- Deduplicated identical receipt rows: {window.duplicate_receipt_rows}",
        f"- Ignored non-atomic-memory selections: {window.ignored_non_atomic_selections}",
        f"- Included Atomic Memory selections: {window.total_atomic_selections} "
        f"(truncated: {window.total_truncated_selections})",
        f"- Included Atomic Memory rendered bytes: {window.total_rendered_bytes} B",
        f"- Distinct Atomic Memories: {window.distinct_memories}",
    ]
    if not window.byte_share_available:
        lines.append("- Byte share: unavailable (total included Atomic Memory rendered bytes is 0)")

    lines.extend([
        "",
        f"### {title}: Top {window.top_n} by selection count",
        "",
    ])
    if not window.top_by_selection_count:
        lines.append("No Atomic Memory selections observed in this window.")
    else:
        lines.extend([
            "| Rank | Memory | Source Scope | Selections | Distinct Requests | Rendered Bytes | Byte Share | Truncated |",
            "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |",
            *(
                f"| {rank} | `{entry.memory_alias}` | `{entry.source_scope}` | {entry.selections} "
                f"| {entry.distinct_requests} | {entry.rendered_bytes} | {_fmt_share(entry.byte_share_pct)} "
                f"| {entry.truncated_selections} |"
                for rank, entry in enumerate(window.top_by_selection_count, start=1)
            ),
        ])

    lines.extend([
        "",
        f"### {title}: Top {window.top_n} by byte share",
        "",
    ])
    if not window.top_by_byte_share:
        lines.append("No Atomic Memory selections observed in this window.")
    else:
        lines.extend([
            "| Rank | Memory | Source Scope | Rendered Bytes | Byte Share | Selections | Distinct Requests | Truncated |",
            "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |",
            *(
                f"| {rank} | `{entry.memory_alias}` | `{entry.source_scope}` | {entry.rendered_bytes} "
                f"| {_fmt_share(entry.byte_share_pct)} | {entry.selections} | {entry.distinct_requests} "
                f"| {entry.truncated_selections} |"
                for rank, entry in enumerate(window.top_by_byte_share, start=1)
            ),
        ])

    lines.extend([
        "",
        f"### {title}: Revision breakdown",
        "",
    ])
    if not window.memories:
        lines.append("No Atomic Memory revisions observed in this window.")
    else:
        lines.extend([
            "| Memory | Source Scope | Revision | Selections | Distinct Requests | Rendered Bytes | Byte Share | Truncated |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            *(
                f"| `{entry.memory_alias}` | `{entry.source_scope}` | {rev.revision} | {rev.selections} "
                f"| {rev.distinct_requests} | {rev.rendered_bytes} | {_fmt_share(rev.byte_share_pct)} "
                f"| {rev.truncated_selections} |"
                for entry in window.memories
                for rev in entry.revisions
            ),
        ])
    return lines


def _render_comparison_section(comparison: WindowComparison) -> list[str]:
    lines = [
        "",
        "## Window comparison (Window 1 -> Window 2)",
        "",
        "| Metric | Window 1 | Window 2 | Delta |",
        "| --- | ---: | ---: | ---: |",
        f"| Measured requests | {comparison.window1_measured_requests} | {comparison.window2_measured_requests} "
        f"| {_fmt_delta_int(comparison.delta_measured_requests)} |",
        f"| Missing-receipt rows (excluded) | {comparison.window1_missing_receipt_rows} "
        f"| {comparison.window2_missing_receipt_rows} "
        f"| {_fmt_delta_int(comparison.window2_missing_receipt_rows - comparison.window1_missing_receipt_rows)} |",
        f"| Atomic Memory selections | {comparison.window1_total_atomic_selections} "
        f"| {comparison.window2_total_atomic_selections} | {_fmt_delta_int(comparison.delta_atomic_selections)} |",
        f"| Included rendered bytes | {comparison.window1_total_rendered_bytes} B "
        f"| {comparison.window2_total_rendered_bytes} B | {_fmt_delta_bytes(comparison.delta_total_rendered_bytes)} |",
        "",
        f"- Shared memories: {_fmt_aliases(comparison.shared)}",
        f"- Window 1 only: {_fmt_aliases(comparison.window1_only)}",
        f"- Window 2 only: {_fmt_aliases(comparison.window2_only)}",
    ]
    if not comparison.byte_share_comparable:
        lines.append("- Byte-share deltas: unavailable (at least one window has 0 included Atomic Memory bytes)")

    lines.extend([
        "",
        "### Memory comparison",
        "",
    ])
    if not comparison.entries:
        lines.append("No Atomic Memory selections observed in either window.")
    else:
        lines.extend([
            "| Memory | Source Scope | Presence | W1 Selections | W2 Selections | W1 Bytes | W2 Bytes "
            "| Delta Bytes | W1 Share | W2 Share | Delta Share (pp) |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            *(
                f"| `{entry.memory_alias}` | `{entry.source_scope}` | {entry.presence} "
                f"| {entry.window1_selections} | {entry.window2_selections} "
                f"| {entry.window1_rendered_bytes} | {entry.window2_rendered_bytes} | {_fmt_delta_bytes(entry.delta_bytes)} "
                f"| {_fmt_share(entry.window1_byte_share_pct)} | {_fmt_share(entry.window2_byte_share_pct)} "
                f"| {_fmt_delta_pp(entry.delta_byte_share_pp)} |"
                for entry in comparison.entries
            ),
        ])

    lines.extend([
        "",
        "### Revision comparison",
        "",
    ])
    revision_rows = [
        (entry.memory_alias, entry.source_scope, rev) for entry in comparison.entries for rev in entry.revisions
    ]
    if not revision_rows:
        lines.append("No Atomic Memory revisions observed in either window.")
    else:
        lines.extend([
            "| Memory | Source Scope | Revision | Presence | W1 Selections | W2 Selections | W1 Bytes | W2 Bytes "
            "| Delta Bytes | W1 Share | W2 Share | Delta Share (pp) |",
            "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            *(
                f"| `{alias}` | `{scope}` | {rev.revision} | {rev.presence} "
                f"| {rev.window1_selections} | {rev.window2_selections} "
                f"| {rev.window1_rendered_bytes} | {rev.window2_rendered_bytes} | {_fmt_delta_bytes(rev.delta_bytes)} "
                f"| {_fmt_share(rev.window1_byte_share_pct)} | {_fmt_share(rev.window2_byte_share_pct)} "
                f"| {_fmt_delta_pp(rev.delta_byte_share_pp)} |"
                for alias, scope, rev in revision_rows
            ),
        ])
    return lines


def _fmt_share(value: float | None) -> str:
    return "unavailable" if value is None else f"{value:.1f}%"


def _fmt_delta_int(value: int) -> str:
    return "0" if value == 0 else f"{value:+d}"


def _fmt_delta_bytes(value: int) -> str:
    return "0 B" if value == 0 else f"{value:+d} B"


def _fmt_delta_pp(value: float | None) -> str:
    if value is None:
        return "unavailable"
    return "0.0 pp" if abs(value) < 0.05 else f"{value:+.1f} pp"


def _fmt_aliases(aliases: Sequence[str]) -> str:
    return "none" if not aliases else ", ".join(f"`{alias}`" for alias in aliases)

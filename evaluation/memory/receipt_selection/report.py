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

"""Deterministic JSON and Markdown report rendering for receipt selection analysis."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from evaluation.memory.receipt_selection.models import (
    ComparisonReport,
    MemoryComparison,
    MemoryStats,
    Report,
    WindowReport,
)


def report_to_dict(report: Report) -> dict[str, Any]:
    """Serialize a report into a deterministic JSON-compatible dictionary."""
    return asdict(report)


def render_json(report: Report) -> str:
    """Render a deterministic, pretty-formatted JSON report string."""
    return json.dumps(report_to_dict(report), indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _fmt_share(value: float | None) -> str:
    if value is None:
        return "unavailable"
    display = 0.0 if round(value, 2) == 0.0 else value
    return f"{display:.2f}%"


def _fmt_signed_int(value: int, suffix: str = "") -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value}{suffix}"


def _fmt_signed_pp(value: float | None) -> str:
    if value is None:
        return "unavailable"
    display = 0.0 if round(value, 2) == 0.0 else value
    sign = "+" if display > 0 else ""
    return f"{sign}{display:.2f} pp"


def _render_top_table(memories: tuple[MemoryStats, ...]) -> list[str]:
    if not memories:
        return ["_No Atomic Memory selections observed in this window._", ""]
    lines = [
        "| Rank | Memory | Source scope | Selections | Distinct requests | Rendered bytes | Byte share | Truncated |",
        "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for rank, mem in enumerate(memories, start=1):
        lines.append(
            f"| {rank} | `{mem.memory_alias}` | `{mem.source_scope_alias}` | {mem.selection_count} | "
            f"{mem.distinct_request_count} | {mem.rendered_bytes} B | {_fmt_share(mem.byte_share_pct)} | "
            f"{mem.truncated_count} |"
        )
    lines.append("")
    return lines


def _render_revision_table(memories: tuple[MemoryStats, ...]) -> list[str]:
    if not memories:
        return ["_No Atomic Memory revisions observed in this window._", ""]
    lines = [
        "| Memory | Source scope | Revision | Selections | Distinct requests | Rendered bytes | Byte share | Truncated |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mem in memories:
        for rev in mem.revisions:
            lines.append(
                f"| `{mem.memory_alias}` | `{mem.source_scope_alias}` | {rev.revision} | {rev.selection_count} | "
                f"{rev.distinct_request_count} | {rev.rendered_bytes} B | {_fmt_share(rev.byte_share_pct)} | "
                f"{rev.truncated_count} |"
            )
    lines.append("")
    return lines


def _render_window_section(window: WindowReport) -> list[str]:
    lines = [
        f"## Window: `{window.label}`",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Request scope alias | `{window.request_scope_alias}` |",
        f"| Total JSONL rows | {window.total_rows} |",
        f"| Measured requests | {window.measured_request_count} |",
        f"| Valid empty-selection requests | {window.empty_selection_request_count} |",
        f"| Missing receipts (excluded) | {window.missing_receipt_count} |",
        f"| Deduplicated identical receipts | {window.duplicate_receipt_count} |",
        f"| Atomic Memory selections | {window.total_selection_count} |",
        f"| Total rendered Atomic Memory bytes | {window.total_rendered_bytes} B |",
        f"| Truncated selections | {window.total_truncated_count} |",
        f"| Unique memories | {window.unique_memory_count} |",
        f"| Unique revisions | {window.unique_revision_count} |",
        f"| Byte share status | {'available' if window.byte_share_available else 'unavailable'} |",
        "",
        "### Top 10 memories by selection count",
        "",
        *_render_top_table(window.top_by_selection_count),
        "### Top 10 memories by byte share",
        "",
    ]
    if not window.byte_share_available:
        lines.extend([
            "_Byte share is unavailable because total rendered Atomic Memory bytes is 0._",
            "",
        ])
    else:
        lines.extend(_render_top_table(window.top_by_byte_share))

    lines.extend([
        "### Exact revision breakdown",
        "",
        *_render_revision_table(window.memories),
    ])
    return lines


def _render_single_window_only(title: str, entries: tuple[MemoryComparison, ...]) -> list[str]:
    lines = [f"#### {title}", ""]
    if not entries:
        lines.extend(["_None._", ""])
        return lines
    lines.extend([
        "| Memory | Source scope | Selections | Distinct requests | Rendered bytes | Byte share | Truncated |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for entry in entries:
        snap = entry.window_1 if entry.presence == "window_1_only" else entry.window_2
        lines.append(
            f"| `{entry.memory_alias}` | `{entry.source_scope_alias}` | {snap.selection_count} | "
            f"{snap.distinct_request_count} | {snap.rendered_bytes} B | {_fmt_share(snap.byte_share_pct)} | "
            f"{snap.truncated_count} |"
        )
    lines.append("")
    return lines


def _render_comparison_section(comparison: ComparisonReport) -> list[str]:
    s = comparison.summary
    w1_label = comparison.baseline_label
    w2_label = comparison.comparison_label
    lines = [
        f"## Comparison: `{w1_label}` -> `{w2_label}`",
        "",
        f"Request scope alias: `{comparison.request_scope_alias}` (deltas are `{w2_label}` minus `{w1_label}`).",
        "",
        "| Summary metric | Delta |",
        "| --- | ---: |",
        f"| Measured requests | {_fmt_signed_int(s.measured_request_count_delta)} |",
        f"| Valid empty-selection requests | {_fmt_signed_int(s.empty_selection_request_count_delta)} |",
        f"| Missing receipts (excluded) | {_fmt_signed_int(s.missing_receipt_count_delta)} |",
        f"| Atomic Memory selections | {_fmt_signed_int(s.total_selection_count_delta)} |",
        f"| Total rendered Atomic Memory bytes | {_fmt_signed_int(s.total_rendered_bytes_delta, ' B')} |",
        f"| Truncated selections | {_fmt_signed_int(s.total_truncated_count_delta)} |",
        "",
        "### Memory changes",
        "",
    ]

    if not comparison.entries:
        lines.extend(["_No Atomic Memory selections observed in either window._", ""])
    else:
        lines.extend([
            (
                f"| Memory | Source scope | Presence | `{w1_label}` bytes | `{w1_label}` share | "
                f"`{w2_label}` bytes | `{w2_label}` share | Byte delta | Share delta | "
                "Selection delta | Request delta | Truncated delta |"
            ),
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for entry in comparison.entries:
            lines.append(
                f"| `{entry.memory_alias}` | `{entry.source_scope_alias}` | `{entry.presence}` | "
                f"{entry.window_1.rendered_bytes} B | {_fmt_share(entry.window_1.byte_share_pct)} | "
                f"{entry.window_2.rendered_bytes} B | {_fmt_share(entry.window_2.byte_share_pct)} | "
                f"{_fmt_signed_int(entry.rendered_bytes_delta, ' B')} | {_fmt_signed_pp(entry.byte_share_pp_delta)} | "
                f"{_fmt_signed_int(entry.selection_count_delta)} | "
                f"{_fmt_signed_int(entry.distinct_request_count_delta)} | "
                f"{_fmt_signed_int(entry.truncated_count_delta)} |"
            )
        lines.append("")

        lines.extend([
            "### Revision changes",
            "",
            (
                f"| Memory | Source scope | Revision | Presence | `{w1_label}` bytes | `{w2_label}` bytes | "
                "Byte delta | Share delta | Selection delta | Truncated delta |"
            ),
            "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for entry in comparison.entries:
            for rev in entry.revisions:
                lines.append(
                    f"| `{entry.memory_alias}` | `{entry.source_scope_alias}` | {rev.revision} | `{rev.presence}` | "
                    f"{rev.window_1.rendered_bytes} B | {rev.window_2.rendered_bytes} B | "
                    f"{_fmt_signed_int(rev.rendered_bytes_delta, ' B')} | {_fmt_signed_pp(rev.byte_share_pp_delta)} | "
                    f"{_fmt_signed_int(rev.selection_count_delta)} | {_fmt_signed_int(rev.truncated_count_delta)} |"
                )
        lines.append("")

    lines.extend([
        "### Entries present in only one window",
        "",
        *_render_single_window_only(f"Only in `{w1_label}`", comparison.window_1_only),
        *_render_single_window_only(f"Only in `{w2_label}`", comparison.window_2_only),
    ])
    return lines


def render_markdown(report: Report) -> str:
    """Render a deterministic, human-readable Markdown report."""
    lines = [
        "# Atomic Memory Receipt Selection Report",
        "",
        f"- Schema: `{report.schema_version}`",
        f"- Mode: `{report.mode}`",
        f"- Request scope alias: `{report.request_scope_alias}`",
        "",
    ]

    for window in report.windows:
        lines.extend(_render_window_section(window))

    if report.comparison is not None:
        lines.extend(_render_comparison_section(report.comparison))

    lines.extend(["## Measurement scope and limitations", ""])
    for statement in report.limitations:
        lines.append(f"- {statement}")
    lines.append("")
    return "\n".join(lines)


def write_reports(
    report: Report,
    *,
    output_dir: Path | None = None,
    json_out: Path | None = None,
    markdown_out: Path | None = None,
) -> tuple[Path | None, Path | None]:
    """Write JSON and/or Markdown reports to disk and return the written paths."""
    resolved_json = json_out
    resolved_md = markdown_out
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        if resolved_json is None:
            resolved_json = output_dir / "report.json"
        if resolved_md is None:
            resolved_md = output_dir / "report.md"

    if resolved_json is not None:
        resolved_json.parent.mkdir(parents=True, exist_ok=True)
        resolved_json.write_text(render_json(report), encoding="utf-8")
    if resolved_md is not None:
        resolved_md.parent.mkdir(parents=True, exist_ok=True)
        resolved_md.write_text(render_markdown(report), encoding="utf-8")
    return resolved_json, resolved_md

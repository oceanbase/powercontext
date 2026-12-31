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

"""Markdown and JSON renderers for Atomic Memory selection frequency reports."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from evaluation.memory.selection_frequency.analyzer import (
    AnalysisReport,
    MemoryStats,
    WindowComparison,
    WindowSummary,
)


def report_to_dict(report: AnalysisReport) -> dict[str, Any]:
    """Convert an AnalysisReport into a JSON-serializable dictionary."""
    return dataclasses.asdict(report)


def render_json(report: AnalysisReport) -> str:
    """Render an AnalysisReport as formatted JSON."""
    return json.dumps(report_to_dict(report), indent=2) + "\n"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "unavailable"
    return f"{value:.2f}%"


def _fmt_delta_int(value: int, suffix: str = "") -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value}{suffix}"


def _fmt_delta_pp(value: float | None) -> str:
    if value is None:
        return "unavailable"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.2f} pp"


def _render_memory_table(memories: tuple[MemoryStats, ...]) -> list[str]:
    if not memories:
        return ["_No Atomic Memory selections observed in this window._"]
    lines = [
        "| Memory | Source Scope | Selections | Distinct Requests | Rendered Bytes | Byte Share | Truncated |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for item in memories:
        lines.append(
            f"| `{item.memory_alias}` | `{item.source_scope_alias}` | {item.selections} "
            f"| {item.distinct_requests} | {item.rendered_bytes} B | {_fmt_pct(item.byte_share_pct)} "
            f"| {item.truncated_selections} |"
        )
    return lines


def _render_revision_table(memories: tuple[MemoryStats, ...]) -> list[str]:
    rows: list[str] = []
    for item in memories:
        for rev in item.revisions:
            rows.append(
                f"| `{item.memory_alias}` | `{item.source_scope_alias}` | r{rev.revision} "
                f"| {rev.selections} | {rev.distinct_requests} | {rev.rendered_bytes} B "
                f"| {_fmt_pct(rev.byte_share_pct)} | {rev.truncated_selections} |"
            )
    if not rows:
        return ["_No Atomic Memory revisions observed in this window._"]
    return [
        "| Memory | Source Scope | Revision | Selections | Distinct Requests | Rendered Bytes | Byte Share | Truncated |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
        *rows,
    ]


def _render_window_section(summary: WindowSummary, top_n: int) -> list[str]:
    share_status = "available" if summary.byte_share_available else "unavailable (0 rendered bytes)"
    lines = [
        f"## Window: `{summary.label}`",
        "",
        f"- Request Scope: `{summary.request_scope_alias}`",
        f"- Input rows: {summary.total_rows}",
        f"- Measured requests: {summary.measured_requests} (empty Atomic Memory selections: {summary.empty_selection_requests})",
        f"- Missing receipts (excluded): {summary.missing_receipt_rows}",
        f"- Identical duplicate receipts (deduplicated): {summary.duplicate_receipt_rows}",
        f"- Total Atomic Memory selections: {summary.total_selections}",
        f"- Total Atomic Memory rendered bytes: {summary.total_rendered_bytes} B (byte share: {share_status})",
        f"- Truncated selections: {summary.total_truncated_selections}",
        f"- Distinct memories: {summary.distinct_memories} (distinct revisions: {summary.distinct_revisions})",
        "",
        f"### Top {top_n} by selection count",
        "",
        *_render_memory_table(summary.top_by_selection_count),
        "",
        f"### Top {top_n} by byte share",
        "",
        *_render_memory_table(summary.top_by_byte_share),
        "",
        "### Revision breakdown",
        "",
        *_render_revision_table(summary.memories),
        "",
    ]
    return lines


def _render_comparison_section(comp: WindowComparison) -> list[str]:
    lines = [
        f"## Window comparison: `{comp.before_label}` -> `{comp.after_label}`",
        "",
        f"- Request Scope: `{comp.request_scope_alias}`",
        f"- Measured requests: {comp.measured_requests_before} -> {comp.measured_requests_after} ({_fmt_delta_int(comp.measured_requests_delta)})",
        f"- Total selections: {comp.total_selections_before} -> {comp.total_selections_after} ({_fmt_delta_int(comp.total_selections_delta)})",
        f"- Total rendered bytes: {comp.total_rendered_bytes_before} B -> {comp.total_rendered_bytes_after} B ({_fmt_delta_int(comp.total_rendered_bytes_delta, ' B')})",
        "",
    ]
    if comp.entries:
        lines.extend([
            "| Memory | Source Scope | Presence | Selections | Rendered Bytes | Byte Delta | Share Before | Share After | Share Delta | Truncated |",
            "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
        ])
        for entry in comp.entries:
            lines.append(
                f"| `{entry.memory_alias}` | `{entry.source_scope_alias}` | {entry.presence} "
                f"| {entry.selections_before} -> {entry.selections_after} ({_fmt_delta_int(entry.selections_delta)}) "
                f"| {entry.rendered_bytes_before} B -> {entry.rendered_bytes_after} B "
                f"| {_fmt_delta_int(entry.rendered_bytes_delta, ' B')} "
                f"| {_fmt_pct(entry.byte_share_pct_before)} "
                f"| {_fmt_pct(entry.byte_share_pct_after)} "
                f"| {_fmt_delta_pp(entry.byte_share_delta_pp)} "
                f"| {entry.truncated_selections_before} -> {entry.truncated_selections_after} |"
            )
    else:
        lines.append("_No Atomic Memory selections in either window._")

    only_before_str = ", ".join(f"`{alias}`" for alias in comp.only_in_before) if comp.only_in_before else "none"
    only_after_str = ", ".join(f"`{alias}`" for alias in comp.only_in_after) if comp.only_in_after else "none"
    lines.extend([
        "",
        f"- Entries only in `{comp.before_label}`: {only_before_str}",
        f"- Entries only in `{comp.after_label}`: {only_after_str}",
        "",
    ])
    return lines


def render_markdown(report: AnalysisReport) -> str:
    """Render an AnalysisReport as Markdown."""
    lines = [
        "# Atomic Memory Selection Frequency Report",
        "",
        f"- Schema: `{report.schema}`",
        f"- Request Scope: `{report.request_scope_alias}`",
        "",
    ]
    for summary in report.windows:
        lines.extend(_render_window_section(summary, report.top_n))
    if report.comparison is not None:
        lines.extend(_render_comparison_section(report.comparison))
    lines.extend([
        "## Measurement boundaries",
        "",
        report.limitations,
        "",
    ])
    return "\n".join(lines)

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

"""JSON and Markdown reports. Raw IDs are replaced by aliases before anything is rendered.

The Markdown report is rendered from the JSON payload, so both formats always show the same numbers.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from fractions import Fraction
from typing import Any

from .analysis import MemoryTally, Tally, Window, share

REPORT_SCHEMA_VERSION = "powercontext.memory-selection-concentration-report.v1"
TOP_N = 10
LIMITATIONS = (
    "The report counts observed Atomic Memory selections and the rendered_bytes their receipts recorded.",
    "Byte share divides by the sum of rendered_bytes over the included selections, not by the prepared context size.",
    "These measurements cannot establish relevance, delivery to an agent, or actual token savings.",
    "Aliases are assigned in first-appearance order for this run only.",
)
_PRESENCE = {"both": "both", "window_1_only": "window 1 only", "window_2_only": "window 2 only"}

Payload = dict[str, Any]


class _Aliases:
    """Run-local aliases: request Scope first, then source Scopes and memories in first-appearance order."""

    def __init__(self, windows: Sequence[Window]) -> None:
        self.scopes: dict[str, str] = {windows[0].request_scope: "S1"}
        self.memories: dict[tuple[str, str], str] = {}
        for window in windows:
            for row in window.receipts.values():
                for selection in row.selections:
                    self.scopes.setdefault(selection.source_scope, f"S{len(self.scopes) + 1}")
                    self.memories.setdefault(selection.memory, f"M{len(self.memories) + 1}")

    def order(self, memory: tuple[str, str]) -> int:
        return int(self.memories[memory][1:])

    def identity(self, memory: tuple[str, str]) -> Payload:
        return {"memory": self.memories[memory], "source_scope": self.scopes[memory[0]]}


def build_report(windows: Sequence[Window], receipts_in_both_windows: int = 0) -> Payload:
    """The machine-readable report for one window or a comparison of two windows of the same request Scope."""
    aliases = _Aliases(windows)
    payload: Payload = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "request_scope": "S1",
        "limitations": list(LIMITATIONS),
        "windows": [_window(window, aliases) for window in windows],
        "comparison": None,
    }
    if len(windows) == 2:
        payload["comparison"] = _comparison(windows[0], windows[1], aliases, receipts_in_both_windows)
    return payload


def render_json(payload: Payload) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _percent(value: Fraction | None) -> float | None:
    return None if value is None else round(float(value * 100), 2)


def _delta_pp(before: Fraction | None, after: Fraction | None) -> float | None:
    # Computed from exact shares so that rounding happens once.
    return None if before is None or after is None else round(float((after - before) * 100), 2)


def _counts(tally: Tally | None, total_bytes: int) -> Payload:
    tally = tally or Tally()
    return {
        "selections": tally.selections,
        "distinct_requests": tally.distinct_requests,
        "rendered_bytes": tally.rendered_bytes,
        "byte_share_percent": _percent(share(tally.rendered_bytes, total_bytes)),
        "truncated_selections": tally.truncated_selections,
    }


def _window(window: Window, aliases: _Aliases) -> Payload:
    total = window.totals.rendered_bytes
    memories = []

    def coverage(memory: MemoryTally) -> float | None:
        return _percent(share(memory.distinct_requests, window.measured_requests))

    for key, memory in sorted(window.memories.items(), key=lambda item: aliases.order(item[0])):
        memories.append({
            **aliases.identity(key),
            **_counts(memory, total),
            "request_coverage_percent": coverage(memory),
            "revisions": [
                {"revision": revision, **_counts(tally, total)} for revision, tally in sorted(memory.revisions.items())
            ],
        })

    def top(rank_key: Any) -> list[Payload]:
        ranked = sorted(window.memories.items(), key=lambda item: (*rank_key(item[1]), aliases.order(item[0])))
        return [
            {
                "rank": rank,
                **aliases.identity(key),
                **_counts(memory, total),
                "request_coverage_percent": coverage(memory),
            }
            for rank, (key, memory) in enumerate(ranked[:TOP_N], start=1)
        ]

    return {
        "window": window.number,
        "measured_requests": window.measured_requests,
        "empty_selection_requests": window.empty_requests,
        "missing_receipts": window.missing_receipts,
        "duplicate_rows_ignored": window.duplicate_rows,
        "non_atomic_selections_ignored": window.ignored_selections,
        "selections": window.totals.selections,
        "rendered_bytes": total,
        "truncated_selections": window.totals.truncated_selections,
        "distinct_memories": len(window.memories),
        "distinct_revisions": window.distinct_revisions,
        "top_by_selections": top(lambda memory: (-memory.selections, -memory.rendered_bytes)),
        "top_by_byte_share": top(lambda memory: (-memory.rendered_bytes, -memory.selections)),
        "memories": memories,
    }


def _presence(before: object, after: object) -> str:
    if before is not None and after is not None:
        return "both"
    return "window_1_only" if before is not None else "window_2_only"


def _change(before: Tally | None, after: Tally | None, first: Window, second: Window) -> Payload:
    old, new = before or Tally(), after or Tally()
    return {
        "presence": _presence(before, after),
        "window_1": _counts(before, first.totals.rendered_bytes),
        "window_2": _counts(after, second.totals.rendered_bytes),
        "selections_delta": new.selections - old.selections,
        "rendered_bytes_delta": new.rendered_bytes - old.rendered_bytes,
        "byte_share_delta_pp": _delta_pp(
            share(old.rendered_bytes, first.totals.rendered_bytes),
            share(new.rendered_bytes, second.totals.rendered_bytes),
        ),
        "truncated_selections_delta": new.truncated_selections - old.truncated_selections,
    }


def _comparison(first: Window, second: Window, aliases: _Aliases, receipts_in_both_windows: int) -> Payload:
    keys = sorted(first.memories.keys() | second.memories.keys(), key=aliases.order)
    memories = []
    for key in keys:
        before: MemoryTally | None = first.memories.get(key)
        after: MemoryTally | None = second.memories.get(key)
        revisions = sorted((before.revisions if before else {}).keys() | (after.revisions if after else {}).keys())
        memories.append({
            **aliases.identity(key),
            **_change(before, after, first, second),
            "revisions": [
                {
                    "revision": revision,
                    **_change(
                        before.revisions.get(revision) if before else None,
                        after.revisions.get(revision) if after else None,
                        first,
                        second,
                    ),
                }
                for revision in revisions
            ],
        })

    def totals(name: str, old: int, new: int) -> Payload:
        return {"measure": name, "window_1": old, "window_2": new, "delta": new - old}

    return {
        "request_scope": "S1",
        "receipts_in_both_windows": receipts_in_both_windows,
        "totals": [
            totals("measured_requests", first.measured_requests, second.measured_requests),
            totals("empty_selection_requests", first.empty_requests, second.empty_requests),
            totals("missing_receipts", first.missing_receipts, second.missing_receipts),
            totals("selections", first.totals.selections, second.totals.selections),
            totals("rendered_bytes", first.totals.rendered_bytes, second.totals.rendered_bytes),
            totals("truncated_selections", first.totals.truncated_selections, second.totals.truncated_selections),
        ],
        "memories": memories,
        "window_1_only": [entry["memory"] for entry in memories if entry["presence"] == "window_1_only"],
        "window_2_only": [entry["memory"] for entry in memories if entry["presence"] == "window_2_only"],
    }


# Markdown, rendered only from the JSON payload.


def _fmt_percent(value: float | None) -> str:
    return "unavailable" if value is None else f"{value:.2f}%"


def _fmt_pp(value: float | None) -> str:
    if value is None:
        return "unavailable"
    return "0.00 pp" if value == 0 else f"{value:+.2f} pp"


def _fmt_bytes(value: int) -> str:
    return f"{value:,} B"


def _fmt_delta(value: int, unit: str = "") -> str:
    suffix = f" {unit}" if unit else ""
    return f"0{suffix}" if value == 0 else f"{value:+,}{suffix}"


def _table(header: Sequence[str], rows: Sequence[Sequence[object]], numeric_from: int) -> list[str]:
    align = ["---" if index < numeric_from else "---:" for index in range(len(header))]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(align) + " |"]
    lines.extend("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows)
    return lines


_TOTAL_LABELS = {
    "measured_requests": "Measured requests",
    "empty_selection_requests": "Valid empty selections",
    "missing_receipts": "Missing receipts (excluded)",
    "selections": "Atomic Memory selections",
    "rendered_bytes": "Rendered bytes",
    "truncated_selections": "Truncated selections",
}


def render_markdown(payload: Payload) -> str:
    lines = [
        "# Atomic Memory selection concentration",
        "",
        f"Request Scope: `{payload['request_scope']}`.",
        "",
        *(f"- {limitation}" for limitation in payload["limitations"]),
    ]
    for window in payload["windows"]:
        lines.extend(["", *_markdown_window(window)])
    if payload["comparison"] is not None:
        lines.extend(["", *_markdown_comparison(payload["comparison"])])
    return "\n".join(lines) + "\n"


def _markdown_window(window: Payload) -> list[str]:
    number = window["window"]
    summary = [
        ("Measured requests", window["measured_requests"]),
        ("Valid empty selections (counted)", window["empty_selection_requests"]),
        ("Missing receipts (excluded)", window["missing_receipts"]),
        ("Duplicate rows ignored", window["duplicate_rows_ignored"]),
        ("Non-Atomic selections ignored", window["non_atomic_selections_ignored"]),
        ("Atomic Memory selections", window["selections"]),
        ("Rendered bytes of included selections", _fmt_bytes(window["rendered_bytes"])),
        ("Truncated selections", window["truncated_selections"]),
        ("Distinct memories / revisions", f"{window['distinct_memories']} / {window['distinct_revisions']}"),
    ]
    lines = [f"## Window {number}", "", *_table(("Measure", "Value"), summary, 1)]
    header = (
        "Rank",
        "Memory",
        "Source Scope",
        "Selections",
        "Requests",
        "Request coverage",
        "Rendered bytes",
        "Byte share",
        "Truncated",
    )
    for title, key in (("selection count", "top_by_selections"), ("byte share", "top_by_byte_share")):
        rows = [
            (
                entry["rank"],
                f"`{entry['memory']}`",
                f"`{entry['source_scope']}`",
                entry["selections"],
                entry["distinct_requests"],
                _fmt_percent(entry["request_coverage_percent"]),
                _fmt_bytes(entry["rendered_bytes"]),
                _fmt_percent(entry["byte_share_percent"]),
                entry["truncated_selections"],
            )
            for entry in window[key]
        ]
        lines.extend(["", f"### Window {number}: top {TOP_N} by {title}", ""])
        lines.extend(_table(header, rows, 3) if rows else ["No Atomic Memory selections."])
    listed = {entry["memory"] for key in ("top_by_selections", "top_by_byte_share") for entry in window[key]}
    revision_rows = [
        (
            f"`{memory['memory']}`",
            f"`{memory['source_scope']}`",
            revision["revision"],
            revision["selections"],
            revision["distinct_requests"],
            _fmt_bytes(revision["rendered_bytes"]),
            _fmt_percent(revision["byte_share_percent"]),
            revision["truncated_selections"],
        )
        for memory in window["memories"]
        if memory["memory"] in listed
        for revision in memory["revisions"]
    ]
    if revision_rows:
        lines.extend(["", f"### Window {number}: revisions of the listed memories", ""])
        lines.extend(
            _table(
                (
                    "Memory",
                    "Source Scope",
                    "Revision",
                    "Selections",
                    "Requests",
                    "Rendered bytes",
                    "Byte share",
                    "Truncated",
                ),
                revision_rows,
                2,
            )
        )
    return lines


def _arrow(entry: Payload, key: str, fmt: Any = str) -> str:
    return f"{fmt(entry['window_1'][key])} → {fmt(entry['window_2'][key])}"


def _markdown_comparison(comparison: Payload) -> list[str]:
    lines = ["## Comparison: window 1 → window 2", ""]
    if comparison["receipts_in_both_windows"]:
        lines.extend([
            f"{comparison['receipts_in_both_windows']} identical receipts appear in both windows and are counted in each.",
            "",
        ])
    totals = [
        (
            _TOTAL_LABELS[row["measure"]],
            _fmt_bytes(row["window_1"]) if row["measure"] == "rendered_bytes" else row["window_1"],
            _fmt_bytes(row["window_2"]) if row["measure"] == "rendered_bytes" else row["window_2"],
            _fmt_delta(row["delta"], "B" if row["measure"] == "rendered_bytes" else ""),
        )
        for row in comparison["totals"]
    ]
    lines.extend(_table(("Measure", "Window 1", "Window 2", "Change"), totals, 1))
    ordered = sorted(comparison["memories"], key=lambda entry: -abs(entry["rendered_bytes_delta"]))
    rows = [
        (
            f"`{entry['memory']}`",
            f"`{entry['source_scope']}`",
            _PRESENCE[entry["presence"]],
            _arrow(entry, "selections"),
            _arrow(entry, "distinct_requests"),
            _arrow(entry, "rendered_bytes", _fmt_bytes),
            _fmt_delta(entry["rendered_bytes_delta"], "B"),
            _arrow(entry, "byte_share_percent", _fmt_percent),
            _fmt_pp(entry["byte_share_delta_pp"]),
            _arrow(entry, "truncated_selections"),
        )
        for entry in ordered
    ]
    header = (
        "Memory",
        "Source Scope",
        "Presence",
        "Selections",
        "Requests",
        "Rendered bytes",
        "Byte change",
        "Byte share",
        "Share change",
        "Truncated",
    )
    lines.extend(["", "### Memories by absolute byte change", ""])
    lines.extend(_table(header, rows, 3) if rows else ["No Atomic Memory selections in either window."])
    revision_rows = [
        (
            f"`{entry['memory']}`",
            f"`{entry['source_scope']}`",
            _PRESENCE[revision["presence"]],
            revision["revision"],
            _arrow(revision, "rendered_bytes", _fmt_bytes),
            _fmt_delta(revision["rendered_bytes_delta"], "B"),
            _fmt_pp(revision["byte_share_delta_pp"]),
        )
        for entry in comparison["memories"]
        for revision in entry["revisions"]
        if revision["presence"] != "both"
    ]
    if revision_rows:
        lines.extend(["", "### Revisions present in only one window", ""])
        lines.extend(
            _table(
                ("Memory", "Source Scope", "Presence", "Revision", "Rendered bytes", "Byte change", "Share change"),
                revision_rows,
                3,
            )
        )

    def listing(key: str) -> str:
        names = [
            f"`{entry['memory']}` (`{entry['source_scope']}`)"
            for entry in comparison["memories"]
            if entry["memory"] in comparison[key]
        ]
        return ", ".join(names) or "none"

    lines.extend([
        "",
        f"- Memories only in window 1: {listing('window_1_only')}",
        f"- Memories only in window 2: {listing('window_2_only')}",
    ])
    return lines

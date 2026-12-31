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

"""Render the measured payload as deterministic JSON and Markdown."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .analysis import TOP, _share

_MEMORY_COLUMNS = (
    "| Memory | Source Scope | Selections | Requests | Rendered bytes | Byte share | Truncated | "
    "Revisions (selections, requests, bytes, truncated) |"
)


def write_reports(output: Path, payload: dict[str, Any]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
    (output / "report.md").write_text(markdown(payload), encoding="utf-8", newline="\n")


def markdown(payload: dict[str, Any]) -> str:
    lines = [
        "# Atomic Memory selection share",
        "",
        f"Request Scope: {payload['request_scope']}. Scopes (`S`) and memories (`M`) are numbered by first "
        "appearance, window 1 first.",
        "",
        f"> {payload['caveat']}",
    ]
    for number, window in enumerate(payload["windows"], start=1):
        lines += _window(number, window)
    if payload["comparison"] is not None:
        lines += _comparison(payload["comparison"])
    return "\n".join(lines) + "\n"


def _window(number: int, window: dict[str, Any]) -> list[str]:
    memories = {entry["memory"]: entry for entry in window["memories"]}
    lines = [
        "",
        f"## Window {number}",
        "",
        "| Measure | Value |",
        "| --- | ---: |",
        f"| Measured requests | {window['measured_requests']} |",
        f"| Requests with no Atomic Memory selection | {window['empty_requests']} |",
        f"| Missing receipts, excluded | {window['missing_receipts']} |",
        f"| Repeated identical rows, counted once | {window['duplicate_rows']} |",
        f"| Atomic Memory selections | {window['selections']} |",
        f"| Rendered bytes | {window['rendered_bytes']} |",
        f"| Truncated selections | {window['truncated_selections']} |",
    ]
    for title, key in (("selection count", "top_by_selections"), ("byte share", "top_by_byte_share")):
        lines += ["", f"### Top {TOP} by {title}", ""]
        if not window[key]:
            lines.append("No Atomic Memory selections.")
            continue
        lines += [_MEMORY_COLUMNS, "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |"]
        for name in window[key]:
            entry = memories[name]
            revisions = "; ".join(
                f"r{item['revision']} ({item['selections']}, {item['requests']}, {item['rendered_bytes']} B, "
                f"{item['truncated_selections']})"
                for item in entry["revisions"]
            )
            lines.append(
                f"| {name} | {entry['source_scope']} | {entry['selections']} | {entry['requests']} | "
                f"{entry['rendered_bytes']} | {_percent(_share(entry['rendered_bytes'], window['rendered_bytes']))} | "
                f"{entry['truncated_selections']} | "
                f"{revisions} |"
            )
    return lines


def _comparison(comparison: dict[str, Any]) -> list[str]:
    lines = ["", "## Comparison", "", "| Measure | Window 1 | Window 2 | Change |", "| --- | ---: | ---: | ---: |"]
    for measure, values in comparison["totals"].items():
        label = measure.replace("_", " ").capitalize()
        lines.append(f"| {label} | {values['window_1']} | {values['window_2']} | {values['change']:+d} |")
    rows = comparison["memories"]
    totals = comparison["totals"]["rendered_bytes"]
    lines += [
        "",
        "### Changes by memory, largest byte change first",
        "",
        "| Memory | Source Scope | Present in | Window 1 bytes | Window 2 bytes | Change | Window 1 share | "
        "Window 2 share | Change |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        # Shares are recomputed from integer bytes so each value is rounded once, not again from the JSON field.
        old = _share(row["window_1_rendered_bytes"], totals["window_1"])
        new = _share(row["window_2_rendered_bytes"], totals["window_2"])
        change = "N/A" if old is None or new is None else f"{new - old:+.2f} pp"
        lines.append(
            f"| {row['memory']} | {row['source_scope']} | {_presence(row['presence'])} | "
            f"{row['window_1_rendered_bytes']} | {row['window_2_rendered_bytes']} | "
            f"{row['rendered_bytes_change']:+d} B | {_percent(old)} | {_percent(new)} | {change} |"
        )
    for presence in ("window_1", "window_2"):
        only = [row["memory"] for row in rows if row["presence"] == presence]
        lines += ["", f"Only in {_presence(presence).lower()}: {len(only)}" + (f" ({', '.join(only)})" if only else "")]
    return lines


def _presence(value: str) -> str:
    return {"both": "Both", "window_1": "Window 1", "window_2": "Window 2"}[value]


def _percent(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.2f}%"

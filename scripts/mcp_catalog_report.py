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

"""Offline analyzer for exported MCP ``tools/list`` JSON catalogs.

This module intentionally uses only the Python standard library. It performs no
network calls, reads no credentials, executes no tools, and leaves the input
file untouched. Report outputs contain only tool names, measurements, and
diagnostics—never tool descriptions, schema bodies, or other source content.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

ESTIMATE_BYTES_PER_UNIT = 4
ESTIMATE_METHOD = "ceil(utf8_bytes / 4)"
ESTIMATE_ASSUMPTIONS = "Heuristic byte-to-token ratio assuming roughly 4 UTF-8 bytes per token on compact JSON."
ESTIMATE_DISCLAIMER = (
    "Estimate only; not measured model usage or billing savings. "
    "Actual context usage depends on host loading, formatting, and model tokenization."
)
TOP_LARGEST_LIMIT = 10


class CatalogReportError(ValueError):
    """Actionable validation error for malformed or incomplete catalog exports."""


@dataclass(frozen=True)
class ToolSizeEntry:
    """Serialized size measurement for a single MCP tool definition."""

    name: str
    utf8_bytes: int
    estimated_tokens: int

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "utf8_bytes": self.utf8_bytes,
            "estimated_tokens": self.estimated_tokens,
        }


@dataclass(frozen=True)
class ExclusionPreview:
    """Before/after comparison for excluding a set of tool names on a copy."""

    requested_exclusions: tuple[str, ...]
    removed_names: tuple[str, ...]
    retained_names: tuple[str, ...]
    unknown_exclusions: tuple[str, ...]
    duplicate_exclusions: tuple[str, ...]
    before_tool_count: int
    after_tool_count: int
    before_utf8_bytes: int
    after_utf8_bytes: int
    byte_difference: int
    percentage_reduction: float
    before_estimated_tokens: int
    after_estimated_tokens: int
    estimated_token_difference: int

    def to_dict(self) -> dict[str, object]:
        return {
            "requested_exclusions": list(self.requested_exclusions),
            "removed_names": list(self.removed_names),
            "retained_names": list(self.retained_names),
            "unknown_exclusions": list(self.unknown_exclusions),
            "duplicate_exclusions": list(self.duplicate_exclusions),
            "before_tool_count": self.before_tool_count,
            "after_tool_count": self.after_tool_count,
            "before_utf8_bytes": self.before_utf8_bytes,
            "after_utf8_bytes": self.after_utf8_bytes,
            "byte_difference": self.byte_difference,
            "percentage_reduction": self.percentage_reduction,
            "before_estimated_tokens": self.before_estimated_tokens,
            "after_estimated_tokens": self.after_estimated_tokens,
            "estimated_token_difference": self.estimated_token_difference,
        }


@dataclass(frozen=True)
class CatalogReport:
    """Complete offline measurement and exclusion preview report."""

    tool_count: int
    total_utf8_bytes: int
    estimated_tokens: int
    top_largest_tools: tuple[ToolSizeEntry, ...]
    exclusion_preview: ExclusionPreview
    diagnostics: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "tool_count": self.tool_count,
            "total_utf8_bytes": self.total_utf8_bytes,
            "token_estimate": {
                "estimated_tokens": self.estimated_tokens,
                "method": ESTIMATE_METHOD,
                "assumptions": ESTIMATE_ASSUMPTIONS,
                "disclaimer": ESTIMATE_DISCLAIMER,
            },
            "top_largest_tools": [entry.to_dict() for entry in self.top_largest_tools],
            "exclusion_preview": self.exclusion_preview.to_dict(),
            "diagnostics": list(self.diagnostics),
        }


def compact_utf8_bytes(value: Any) -> int:
    """Return UTF-8 byte length of compact JSON without ASCII escaping."""
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(serialized.encode("utf-8"))


def estimate_tokens(utf8_bytes: int) -> int:
    """Compute a clearly labeled heuristic token estimate from UTF-8 bytes."""
    if utf8_bytes <= 0:
        return 0
    return math.ceil(utf8_bytes / ESTIMATE_BYTES_PER_UNIT)


def _validate_tools_list_payload(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        msg = "Invalid catalog export: top-level JSON value must be an object containing 'result.tools'."
        raise CatalogReportError(msg)

    if "error" in payload:
        msg = (
            "Invalid catalog export: JSON-RPC response contains 'error' instead of a valid 'result.tools' response. "
            "Export a successful MCP tools/list response."
        )
        raise CatalogReportError(msg)

    result = payload.get("result")
    if not isinstance(result, dict):
        msg = "Invalid catalog export: missing or non-object 'result' field (expected 'result.tools')."
        raise CatalogReportError(msg)

    next_cursor = result.get("nextCursor")
    if next_cursor is not None:
        if not isinstance(next_cursor, str):
            msg = "Invalid catalog export: 'result.nextCursor' must be a string or null."
            raise CatalogReportError(msg)
        if next_cursor.strip():
            msg = (
                "Incomplete catalog export: 'result.nextCursor' is present, indicating paginated results. "
                "Fetch all pages and merge them into a complete tools/list export without 'nextCursor'."
            )
            raise CatalogReportError(msg)

    tools = result.get("tools")
    if not isinstance(tools, list):
        msg = "Invalid catalog export: 'result.tools' must be a JSON array."
        raise CatalogReportError(msg)

    return _validate_tool_entries(tools)


def _validate_tool_entry(entry: Any, index: int) -> tuple[str, dict[str, Any]]:
    if not isinstance(entry, dict):
        msg = f"Invalid catalog export: 'result.tools[{index}]' must be a JSON object."
        raise CatalogReportError(msg)

    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        msg = f"Invalid catalog export: 'result.tools[{index}].name' must be a non-empty string."
        raise CatalogReportError(msg)

    input_schema = entry.get("inputSchema")
    if not isinstance(input_schema, dict):
        msg = f"Invalid catalog export: 'result.tools[{index}].inputSchema' is required and must be a JSON object."
        raise CatalogReportError(msg)

    if input_schema.get("type") != "object":
        msg = f"Invalid catalog export: 'result.tools[{index}].inputSchema.type' must be 'object'."
        raise CatalogReportError(msg)

    for str_field in ("description", "title"):
        field_val = entry.get(str_field)
        if field_val is not None and not isinstance(field_val, str):
            msg = f"Invalid catalog export: 'result.tools[{index}].{str_field}' must be a string when present."
            raise CatalogReportError(msg)

    for obj_field in ("outputSchema", "annotations"):
        field_val = entry.get(obj_field)
        if field_val is not None and not isinstance(field_val, dict):
            msg = f"Invalid catalog export: 'result.tools[{index}].{obj_field}' must be a JSON object when present."
            raise CatalogReportError(msg)

    return name, entry


def _validate_tool_entries(tools: list[Any]) -> list[dict[str, Any]]:
    seen_names: set[str] = set()
    duplicates: list[str] = []
    validated: list[dict[str, Any]] = []

    for index, raw_entry in enumerate(tools):
        name, entry = _validate_tool_entry(raw_entry, index)
        if name in seen_names:
            if name not in duplicates:
                duplicates.append(name)
        else:
            seen_names.add(name)

        validated.append(entry)

    if duplicates:
        joined = ", ".join(sorted(duplicates))
        msg = f"Invalid catalog export: duplicate tool name(s) found in 'result.tools': {joined}."
        raise CatalogReportError(msg)

    return validated


def _deduplicate_exclusions(exclusions: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    unique: list[str] = []
    duplicates: list[str] = []
    seen: set[str] = set()

    for raw_name in exclusions:
        name = raw_name.strip()
        if not name:
            continue
        if name in seen:
            if name not in duplicates:
                duplicates.append(name)
        else:
            seen.add(name)
            unique.append(name)

    return tuple(unique), tuple(duplicates)


def analyze_catalog(payload: Any, exclude_names: Sequence[str] = ()) -> CatalogReport:
    """Analyze a validated MCP ``tools/list`` JSON payload and preview exclusions."""
    tools = _validate_tools_list_payload(payload)
    total_utf8_bytes = compact_utf8_bytes(tools)
    total_estimated_tokens = estimate_tokens(total_utf8_bytes)

    measured_tools = [
        ToolSizeEntry(
            name=str(tool["name"]),
            utf8_bytes=(tool_bytes := compact_utf8_bytes(tool)),
            estimated_tokens=estimate_tokens(tool_bytes),
        )
        for tool in tools
    ]
    top_largest = tuple(sorted(measured_tools, key=lambda item: (-item.utf8_bytes, item.name))[:TOP_LARGEST_LIMIT])

    unique_exclusions, duplicate_exclusions = _deduplicate_exclusions(exclude_names)
    known_names = {entry.name for entry in measured_tools}
    exclusion_set = set(unique_exclusions)

    unknown_exclusions = tuple(name for name in unique_exclusions if name not in known_names)
    removed_names = tuple(entry.name for entry in measured_tools if entry.name in exclusion_set)
    retained_tools = [tool for tool in tools if str(tool["name"]) not in exclusion_set]
    retained_names = tuple(str(tool["name"]) for tool in retained_tools)

    after_utf8_bytes = compact_utf8_bytes(retained_tools)
    after_estimated_tokens = estimate_tokens(after_utf8_bytes)
    byte_difference = total_utf8_bytes - after_utf8_bytes
    percentage_reduction = round((byte_difference / total_utf8_bytes) * 100.0, 2) if total_utf8_bytes > 0 else 0.0

    diagnostics: list[str] = []
    if not tools:
        diagnostics.append("Catalog is empty; compact empty array '[]' occupies 2 UTF-8 bytes.")
    if unknown_exclusions:
        diagnostics.append(f"Unknown exclusion name(s) not found in catalog: {', '.join(unknown_exclusions)}.")
    if duplicate_exclusions:
        diagnostics.append(f"Repeated exclusion name(s) counted once: {', '.join(duplicate_exclusions)}.")

    preview = ExclusionPreview(
        requested_exclusions=unique_exclusions,
        removed_names=removed_names,
        retained_names=retained_names,
        unknown_exclusions=unknown_exclusions,
        duplicate_exclusions=duplicate_exclusions,
        before_tool_count=len(tools),
        after_tool_count=len(retained_tools),
        before_utf8_bytes=total_utf8_bytes,
        after_utf8_bytes=after_utf8_bytes,
        byte_difference=byte_difference,
        percentage_reduction=percentage_reduction,
        before_estimated_tokens=total_estimated_tokens,
        after_estimated_tokens=after_estimated_tokens,
        estimated_token_difference=total_estimated_tokens - after_estimated_tokens,
    )

    return CatalogReport(
        tool_count=len(tools),
        total_utf8_bytes=total_utf8_bytes,
        estimated_tokens=total_estimated_tokens,
        top_largest_tools=top_largest,
        exclusion_preview=preview,
        diagnostics=tuple(diagnostics),
    )


def load_catalog_file(path: Path) -> Any:
    """Read and parse a UTF-8 JSON catalog export without modifying the file."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        msg = f"Failed to read catalog file '{path}' as UTF-8: {detail}."
        raise CatalogReportError(msg) from exc

    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        msg = f"Invalid JSON in catalog file '{path}' at line {exc.lineno}, column {exc.colno}: {exc.msg}."
        raise CatalogReportError(msg) from exc


def format_text_report(report: CatalogReport) -> str:
    """Render a human-readable report matching the JSON structure."""
    preview = report.exclusion_preview
    lines: list[str] = [
        "MCP Tool Catalog Size Report",
        "============================",
        f"Tool count: {report.tool_count}",
        f"Total compact UTF-8 bytes: {report.total_utf8_bytes}",
        f"Estimated tokens: {report.estimated_tokens} (method: {ESTIMATE_METHOD})",
        f"Assumptions: {ESTIMATE_ASSUMPTIONS}",
        f"Note: {ESTIMATE_DISCLAIMER}",
        "",
        f"Top {TOP_LARGEST_LIMIT} largest tools (by compact UTF-8 bytes, tie-break by name):",
    ]

    if report.top_largest_tools:
        for rank, entry in enumerate(report.top_largest_tools, start=1):
            lines.append(f"  {rank:>2}. {entry.name}: {entry.utf8_bytes} bytes (~{entry.estimated_tokens} est. tokens)")
    else:
        lines.append("  (none)")

    lines.extend([
        "",
        "Exclusion Preview:",
        f"  Tool count: {preview.before_tool_count} -> {preview.after_tool_count}",
        (
            f"  Compact array bytes: {preview.before_utf8_bytes} -> {preview.after_utf8_bytes} "
            f"(diff: -{preview.byte_difference} bytes, -{preview.percentage_reduction:.2f}%)"
        ),
        (
            f"  Estimated tokens: {preview.before_estimated_tokens} -> {preview.after_estimated_tokens} "
            f"(diff: -{preview.estimated_token_difference} est. tokens)"
        ),
        f"  Removed ({len(preview.removed_names)}): {', '.join(preview.removed_names) or '(none)'}",
        f"  Retained ({len(preview.retained_names)}): {', '.join(preview.retained_names) or '(none)'}",
        f"  Unknown exclusions ({len(preview.unknown_exclusions)}): {', '.join(preview.unknown_exclusions) or '(none)'}",
        f"  Duplicate exclusions ({len(preview.duplicate_exclusions)}): {', '.join(preview.duplicate_exclusions) or '(none)'}",
    ])

    if report.diagnostics:
        lines.append("")
        lines.append("Diagnostics:")
        lines.extend(f"  - {item}" for item in report.diagnostics)

    return "\n".join(lines)


def _read_exclude_file(path: Path) -> list[str]:
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        msg = f"Failed to read exclude file '{path}' as UTF-8: {detail}."
        raise CatalogReportError(msg) from exc

    names: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            names.append(line)
    return names


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure an exported MCP tools/list JSON catalog offline and preview "
            "the size impact of excluding selected tools."
        )
    )
    parser.add_argument(
        "input_file",
        type=Path,
        help="Path to a complete MCP tools/list JSON response file containing 'result.tools'.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="TOOL_NAME",
        help="Tool name to exclude in the preview. Repeat to exclude multiple tools.",
    )
    parser.add_argument(
        "--exclude-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="Optional newline-delimited file of tool names to exclude (blank lines and '#' comments ignored).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output the report as JSON instead of human-readable text.",
    )
    return parser


def _write_utf8_line(stream: TextIO, text: str) -> None:
    """Write a UTF-8 encoded line regardless of the stream's default encoding."""
    line = f"{text}\n"
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        stream.flush()
        buffer.write(line.encode("utf-8"))
        buffer.flush()
        return
    stream.write(line)
    stream.flush()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        exclusions = list(args.exclude)
        if args.exclude_file is not None:
            exclusions.extend(_read_exclude_file(args.exclude_file))
        payload = load_catalog_file(args.input_file)
        report = analyze_catalog(payload, exclude_names=exclusions)
    except CatalogReportError as exc:
        _write_utf8_line(sys.stderr, f"Error: {exc}")
        return 1

    output = json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.as_json else format_text_report(report)
    _write_utf8_line(sys.stdout, output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

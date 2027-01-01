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

"""Measure an offline MCP ``tools/list`` JSON export and preview tool exclusions.

This script uses only the Python standard library and never imports PowerContext,
opens network connections, requires credentials, executes tools, or modifies its
input file. Output contains only tool names, byte/count measurements, heuristic
token estimates, and validation diagnostics.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

TOP_LARGEST_LIMIT = 10
ESTIMATE_METHOD = "utf8_bytes_div_4_ceil"
ESTIMATE_ASSUMPTIONS = "Rough heuristic assuming 1 token ~= 4 UTF-8 bytes of compact JSON (rounded up)."
ESTIMATE_DISCLAIMER = (
    "Heuristic estimate only; not measured model usage or billing savings. "
    "Actual context usage depends on host tool loading, prompt formatting, and model tokenization."
)


class CatalogValidationError(ValueError):
    """Actionable error raised when an MCP catalog export or exclusion input is invalid."""

    @classmethod
    def unreadable_file(cls, path: Path, reason: OSError) -> CatalogValidationError:
        return cls(f"Cannot read input file '{path}': {reason}")

    @classmethod
    def invalid_utf8(cls, path: Path, reason: UnicodeDecodeError) -> CatalogValidationError:
        return cls(f"Input file '{path}' is not valid UTF-8: {reason}")

    @classmethod
    def invalid_json(cls, path: Path, reason: json.JSONDecodeError) -> CatalogValidationError:
        return cls(f"Input file '{path}' contains invalid JSON at line {reason.lineno}, column {reason.colno}.")

    @classmethod
    def root_not_object(cls) -> CatalogValidationError:
        return cls("Top-level JSON value must be an object containing 'result.tools'.")

    @classmethod
    def missing_result_object(cls) -> CatalogValidationError:
        return cls("Input JSON must contain an object at key 'result' (for example, a tools/list response).")

    @classmethod
    def incomplete_pagination(cls, cursor: Any) -> CatalogValidationError:
        return cls(
            f"Incomplete paginated tools/list response: 'result.nextCursor' is {cursor!r}. "
            "Export all pages into a single complete 'result.tools' array without a non-empty nextCursor."
        )

    @classmethod
    def invalid_next_cursor(cls) -> CatalogValidationError:
        return cls("Field 'result.nextCursor' must be a string or null when present.")

    @classmethod
    def missing_tools_list(cls) -> CatalogValidationError:
        return cls("Input JSON must contain a list at 'result.tools'.")

    @classmethod
    def invalid_tool_entry(cls, index: int) -> CatalogValidationError:
        return cls(f"Tool entry at 'result.tools[{index}]' must be a JSON object.")

    @classmethod
    def invalid_tool_name(cls, index: int) -> CatalogValidationError:
        return cls(f"Tool entry at 'result.tools[{index}]' must have a non-empty string 'name'.")

    @classmethod
    def duplicate_tool_names(cls, names: Sequence[str]) -> CatalogValidationError:
        joined = ", ".join(names)
        return cls(f"Duplicate tool names found in 'result.tools': {joined}. Each tool name must be unique.")

    @classmethod
    def unreadable_exclude_file(cls, path: Path, reason: OSError) -> CatalogValidationError:
        return cls(f"Cannot read exclusion file '{path}': {reason}")

    @classmethod
    def invalid_exclude_utf8(cls, path: Path, reason: UnicodeDecodeError) -> CatalogValidationError:
        return cls(f"Exclusion file '{path}' is not valid UTF-8: {reason}")


@dataclass(frozen=True)
class ToolSize:
    name: str
    utf8_bytes: int


@dataclass(frozen=True)
class TokenEstimateMetadata:
    method: str
    assumptions: str
    disclaimer: str
    catalog_tokens: int


@dataclass(frozen=True)
class ExclusionPreview:
    requested_names: list[str]
    removed_names: list[str]
    retained_names: list[str]
    unknown_exclusions: list[str]
    duplicate_exclusions: list[str]
    before_count: int
    after_count: int
    before_bytes: int
    after_bytes: int
    bytes_saved: int
    percent_reduction: float
    estimated_tokens_before: int
    estimated_tokens_after: int
    estimated_tokens_saved: int


@dataclass(frozen=True)
class CatalogReport:
    tool_count: int
    total_utf8_bytes: int
    top_largest: list[ToolSize]
    token_estimate: TokenEstimateMetadata
    exclusion_preview: ExclusionPreview

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compact_json_bytes(value: Any) -> bytes:
    """Serialize JSON compactly with UTF-8 encoding and no ASCII escaping."""

    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def estimate_tokens_from_bytes(byte_count: int) -> int:
    """Estimate tokens heuristically from compact UTF-8 JSON byte length."""

    if byte_count <= 0:
        return 0
    return math.ceil(byte_count / 4)


def load_json_file(path: Path) -> Any:
    """Read and parse a UTF-8 JSON file without modifying it."""

    try:
        raw_text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogValidationError.invalid_utf8(path, exc) from exc
    except OSError as exc:
        raise CatalogValidationError.unreadable_file(path, exc) from exc

    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CatalogValidationError.invalid_json(path, exc) from exc


def load_exclude_file(path: Path) -> list[str]:
    """Read tool names to exclude from a UTF-8 text file (ignoring blanks and ``#`` comments)."""

    try:
        raw_text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogValidationError.invalid_exclude_utf8(path, exc) from exc
    except OSError as exc:
        raise CatalogValidationError.unreadable_exclude_file(path, exc) from exc

    names: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        names.append(stripped)
    return names


def _validate_tool_entries(tools: list[Any]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    validated: list[dict[str, Any]] = []
    for index, entry in enumerate(tools):
        if not isinstance(entry, dict):
            raise CatalogValidationError.invalid_tool_entry(index)
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise CatalogValidationError.invalid_tool_name(index)
        if name in seen:
            duplicates.add(name)
        else:
            seen.add(name)
        validated.append(entry)

    if duplicates:
        raise CatalogValidationError.duplicate_tool_names(sorted(duplicates))

    return validated


def extract_tools(payload: Any) -> list[dict[str, Any]]:
    """Validate an MCP ``tools/list`` JSON response and return its complete tools list."""

    if not isinstance(payload, dict):
        raise CatalogValidationError.root_not_object()

    result = payload.get("result")
    if not isinstance(result, dict):
        raise CatalogValidationError.missing_result_object()

    if "nextCursor" in result:
        next_cursor = result["nextCursor"]
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise CatalogValidationError.invalid_next_cursor()
        if isinstance(next_cursor, str) and next_cursor != "":
            raise CatalogValidationError.incomplete_pagination(next_cursor)

    tools = result.get("tools")
    if not isinstance(tools, list):
        raise CatalogValidationError.missing_tools_list()

    return _validate_tool_entries(tools)


def _deduplicate_exclusions(exclude_names: Sequence[str]) -> tuple[list[str], list[str]]:
    unique: list[str] = []
    seen: set[str] = set()
    duplicates: set[str] = set()
    for raw_name in exclude_names:
        name = raw_name.strip()
        if not name:
            continue
        if name in seen:
            duplicates.add(name)
        else:
            seen.add(name)
            unique.append(name)
    return unique, sorted(duplicates)


def analyze_catalog(payload: Any, *, exclude_names: Sequence[str] = ()) -> CatalogReport:
    """Measure a validated MCP ``tools/list`` payload and preview exclusions on a copy."""

    tools = extract_tools(payload)
    total_bytes = len(compact_json_bytes(tools))
    tool_sizes = [ToolSize(name=tool["name"], utf8_bytes=len(compact_json_bytes(tool))) for tool in tools]
    top_largest = sorted(tool_sizes, key=lambda item: (-item.utf8_bytes, item.name))[:TOP_LARGEST_LIMIT]

    unique_exclusions, duplicate_exclusions = _deduplicate_exclusions(exclude_names)
    known_names = {tool["name"] for tool in tools}
    excluded_known = {name for name in unique_exclusions if name in known_names}
    unknown_exclusions = sorted(name for name in unique_exclusions if name not in known_names)

    retained_tools = [tool for tool in tools if tool["name"] not in excluded_known]
    removed_names = sorted(excluded_known)
    retained_names = [tool["name"] for tool in retained_tools]

    after_bytes = len(compact_json_bytes(retained_tools))
    bytes_saved = total_bytes - after_bytes
    percent_reduction = round((bytes_saved / total_bytes) * 100.0, 2) if total_bytes > 0 else 0.0

    est_before = estimate_tokens_from_bytes(total_bytes)
    est_after = estimate_tokens_from_bytes(after_bytes)

    preview = ExclusionPreview(
        requested_names=unique_exclusions,
        removed_names=removed_names,
        retained_names=retained_names,
        unknown_exclusions=unknown_exclusions,
        duplicate_exclusions=duplicate_exclusions,
        before_count=len(tools),
        after_count=len(retained_tools),
        before_bytes=total_bytes,
        after_bytes=after_bytes,
        bytes_saved=bytes_saved,
        percent_reduction=percent_reduction,
        estimated_tokens_before=est_before,
        estimated_tokens_after=est_after,
        estimated_tokens_saved=est_before - est_after,
    )
    token_estimate = TokenEstimateMetadata(
        method=ESTIMATE_METHOD,
        assumptions=ESTIMATE_ASSUMPTIONS,
        disclaimer=ESTIMATE_DISCLAIMER,
        catalog_tokens=est_before,
    )
    return CatalogReport(
        tool_count=len(tools),
        total_utf8_bytes=total_bytes,
        top_largest=top_largest,
        token_estimate=token_estimate,
        exclusion_preview=preview,
    )


def _format_name_list(names: Sequence[str]) -> str:
    return ", ".join(names) if names else "(none)"


def render_text_report(report: CatalogReport) -> str:
    """Render a human-readable report matching the JSON report values exactly."""

    preview = report.exclusion_preview
    estimate = report.token_estimate
    lines = [
        "MCP Tool Catalog Size Report",
        f"Tool count: {report.tool_count}",
        f"Total compact UTF-8 bytes: {report.total_utf8_bytes}",
        f"Estimated tokens (catalog): {estimate.catalog_tokens}",
        "",
        f"Top {TOP_LARGEST_LIMIT} largest tools (bytes, name tie-break):",
    ]
    if report.top_largest:
        for rank, item in enumerate(report.top_largest, start=1):
            lines.append(f"  {rank}. {item.name}: {item.utf8_bytes} bytes")
    else:
        lines.append("  (none)")

    lines.extend([
        "",
        "Exclusion preview:",
        f"  Requested unique exclusions: {_format_name_list(preview.requested_names)}",
        f"  Removed ({len(preview.removed_names)}): {_format_name_list(preview.removed_names)}",
        f"  Retained ({len(preview.retained_names)}): {_format_name_list(preview.retained_names)}",
        f"  Counts: {preview.before_count} -> {preview.after_count}",
        f"  Compact UTF-8 bytes: {preview.before_bytes} -> {preview.after_bytes}",
        f"  Bytes saved: {preview.bytes_saved} ({preview.percent_reduction:.2f}%)",
        (
            f"  Estimated tokens: {preview.estimated_tokens_before} -> {preview.estimated_tokens_after} "
            f"(saved {preview.estimated_tokens_saved})"
        ),
    ])
    if preview.unknown_exclusions:
        lines.append(f"  Unknown exclusions (ignored): {_format_name_list(preview.unknown_exclusions)}")
    if preview.duplicate_exclusions:
        lines.append(f"  Duplicate exclusions (counted once): {_format_name_list(preview.duplicate_exclusions)}")

    lines.extend([
        "",
        "Token estimate notes:",
        f"  Method: {estimate.method}",
        f"  Assumptions: {estimate.assumptions}",
        f"  Disclaimer: {estimate.disclaimer}",
    ])
    return "\n".join(lines) + "\n"


def render_json_report(report: CatalogReport) -> str:
    """Render the structured report as UTF-8 JSON."""

    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure compact UTF-8 byte sizes of a complete MCP tools/list JSON export "
            "and preview tool exclusions offline."
        )
    )
    parser.add_argument("input", type=Path, help="Path to a complete MCP tools/list JSON file.")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="NAME",
        help="Tool name to exclude in the preview (repeatable).",
    )
    parser.add_argument(
        "--exclude-file",
        type=Path,
        default=None,
        help="Optional UTF-8 file containing one tool name per line to exclude ('#' comments ignored).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for offline MCP tool catalog size reporting."""

    args = _build_parser().parse_args(argv)
    try:
        exclude_names = list(args.exclude)
        if args.exclude_file is not None:
            exclude_names.extend(load_exclude_file(args.exclude_file))
        payload = load_json_file(args.input)
        report = analyze_catalog(payload, exclude_names=exclude_names)
    except CatalogValidationError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    if args.format == "json":
        sys.stdout.write(render_json_report(report))
    else:
        sys.stdout.write(render_text_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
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

"""Measure a complete MCP tools/list export offline and preview tool exclusions."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, cast

LARGEST_TOOLS_LIMIT = 10
SERIALIZATION_DESCRIPTION = 'compact UTF-8 JSON (separators=(",",":"), ensure_ascii=False, all fields included)'
ESTIMATOR_METHOD = "character:weighted@1"
ESTIMATOR_ASSUMPTIONS = (
    "Computed on the compact UTF-8 JSON tools array (separators=(',',':'), ensure_ascii=False): "
    "ceil((ascii_chars + 4 * non_ascii_chars) / 4), approximating 4 ASCII characters per token "
    "and 1 non-ASCII character per token without a model-specific tokenizer."
)
ESTIMATOR_CAVEAT = (
    "Estimate only, not measured model usage or billing savings. "
    "Actual context usage depends on host loading (such as deferred loading), "
    "formatting, wrapper envelopes, and tokenization by the target model."
)
_CHARACTER_UNITS_PER_TOKEN = 4
_NON_ASCII_CHARACTER_UNITS = 4


class CatalogValidationError(ValueError):
    """Raised when an exported MCP tools/list input is malformed or incomplete."""


@dataclass(frozen=True)
class ToolSizeEntry:
    name: str
    bytes: int
    share_percent: float
    estimated_tokens: int


@dataclass(frozen=True)
class TokenEstimateInfo:
    method: str
    assumptions: str
    caveat: str
    tools_array_tokens: int


@dataclass(frozen=True)
class ExclusionPreview:
    duplicate_exclusions: tuple[str, ...]
    unknown_names: tuple[str, ...]
    removed_names: tuple[str, ...]
    retained_names: tuple[str, ...]
    removed_count: int
    retained_count: int
    after_bytes: int
    byte_difference: int
    reduction_percent: float
    after_estimated_tokens: int


@dataclass(frozen=True)
class CatalogReport:
    tool_count: int
    total_bytes: int
    serialization: str
    token_estimate: TokenEstimateInfo
    largest_tools: tuple[ToolSizeEntry, ...]
    exclusion_preview: ExclusionPreview


def serialize_compact(value: object) -> str:
    """Serialize a JSON value without extra whitespace or ASCII escaping."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def estimate_tokens(text: str) -> int:
    """Estimate tokens for one serialized string without a model-specific tokenizer."""
    size = len(text)
    ascii_size = size if text.isascii() else len(text.encode("ascii", "ignore"))
    units = ascii_size + (size - ascii_size) * _NON_ASCII_CHARACTER_UNITS
    return (units + _CHARACTER_UNITS_PER_TOKEN - 1) // _CHARACTER_UNITS_PER_TOKEN


def _reject_json_constant(token: str) -> Any:
    message = f"Malformed JSON input: non-standard constant {token!r} is not allowed."
    raise CatalogValidationError(message)


def _reject_duplicate_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members = dict(pairs)
    if len(members) != len(pairs):
        # A repeated member such as nextCursor or tools would silently hide part of the export.
        message = "Malformed JSON input: an object repeats a member name, so the export is ambiguous."
        raise CatalogValidationError(message)
    return members


def _parse_finite_float(token: str) -> float:
    value = float(token)
    if math.isinf(value):
        message = "Malformed JSON input: a number is too large to represent as a finite value."
        raise CatalogValidationError(message)
    return value


def parse_catalog_json(raw_text: str) -> Any:
    """Parse strict UTF-8 JSON without exposing raw source content on failure."""
    try:
        return json.loads(
            raw_text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
            object_pairs_hook=_reject_duplicate_members,
        )
    except json.JSONDecodeError as error:
        message = f"Malformed JSON input at line {error.lineno}, column {error.colno}: {error.msg}."
        raise CatalogValidationError(message) from error


def _read_utf8(path: Path, label: str) -> str:
    try:
        data = sys.stdin.buffer.read() if str(path) == "-" else path.read_bytes()
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        message = f"{label} is not valid UTF-8 text (byte offset {error.start})."
        raise CatalogValidationError(message) from error
    except OSError as error:
        message = f"Unable to read {label.lower()}: {error.strerror or type(error).__name__}."
        raise CatalogValidationError(message) from error


def load_exclude_file(path: Path) -> list[str]:
    """Read tool names to exclude, one per line, ignoring blank lines and '#' comments."""
    lines = (line.strip() for line in _read_utf8(path, "Exclude file").splitlines())
    names = [line for line in lines if line and not line.startswith("#")]
    if any(name.startswith(("{", "[")) for name in names):
        message = "Unexpected JSON in --exclude-file. Supply one tool name per line."
        raise CatalogValidationError(message)
    return names


def _validate_rpc_envelope(payload: dict[str, Any]) -> None:
    if "error" in payload:
        message = "Cannot report on a JSON-RPC error response."
        raise CatalogValidationError(message)
    if "method" in payload or "params" in payload:
        message = "Invalid JSON-RPC response: 'method' and 'params' belong to requests."
        raise CatalogValidationError(message)
    if "jsonrpc" in payload or "id" in payload:
        if payload.get("jsonrpc") != "2.0":
            message = "Invalid JSON-RPC response: 'jsonrpc' must be '2.0'."
            raise CatalogValidationError(message)
        if type(payload.get("id")) not in (str, int):
            message = "Invalid JSON-RPC response: 'id' must be a string or integer."
            raise CatalogValidationError(message)


def _extract_result_object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        message = "Invalid MCP tools/list export: top-level JSON value must be an object containing result.tools."
        raise CatalogValidationError(message)
    _validate_rpc_envelope(payload)
    if "result" not in payload:
        message = "Invalid MCP tools/list export: missing 'result' object containing 'tools'."
        raise CatalogValidationError(message)
    result = payload["result"]
    if not isinstance(result, dict):
        message = "Invalid MCP tools/list export: 'result' must be a JSON object."
        raise CatalogValidationError(message)
    if "_meta" in result and not isinstance(result["_meta"], dict):
        message = "Invalid MCP tools/list export: 'result._meta' must be a JSON object."
        raise CatalogValidationError(message)
    next_cursor = result.get("nextCursor")
    if next_cursor is not None:
        if not isinstance(next_cursor, str):
            message = "Invalid MCP tools/list export: 'result.nextCursor' must be a string or null."
            raise CatalogValidationError(message)
        message = (
            "Incomplete paginated MCP tools/list export: 'result.nextCursor' is set. "
            "Fetch all pages and merge the tools into one result.tools array."
        )
        raise CatalogValidationError(message)
    return result


def _valid_icon(icon: object) -> bool:
    if not isinstance(icon, dict) or not isinstance(icon.get("src"), str):
        return False
    if "mimeType" in icon and not isinstance(icon.get("mimeType"), str):
        return False
    sizes = icon.get("sizes", [])
    return isinstance(sizes, list) and all(isinstance(size, str) for size in sizes)


def _validate_schema(tool: dict[str, Any], field: str, index: int) -> None:
    schema = tool.get(field)
    if not isinstance(schema, dict):
        message = f"Invalid tool definition at result.tools[{index}]: '{field}' must be a JSON object."
        raise CatalogValidationError(message)
    path = f"result.tools[{index}].{field}"
    if schema.get("type") != "object":
        message = f"{path}.type must be 'object'."
        raise CatalogValidationError(message)
    properties = schema.get("properties", {})
    if not isinstance(properties, dict) or not all(isinstance(value, (dict, bool)) for value in properties.values()):
        message = f"{path}.properties must be a JSON object mapping names to object or boolean schemas."
        raise CatalogValidationError(message)
    required = schema.get("required", [])
    if (
        not isinstance(required, list)
        or not all(isinstance(name, str) for name in required)
        or len(set(required)) != len(required)
    ):
        message = f"{path}.required must be an array of unique strings."
        raise CatalogValidationError(message)


def _validate_optional_fields(tool: dict[str, Any], index: int) -> None:
    path = f"result.tools[{index}]"
    for field in ("title", "description"):
        if field in tool and not isinstance(tool[field], str):
            message = f"{path}.{field} must be a string."
            raise CatalogValidationError(message)
    for field in ("annotations", "_meta", "execution"):
        if field in tool and not isinstance(tool[field], dict):
            message = f"{path}.{field} must be a JSON object."
            raise CatalogValidationError(message)

    annotations = tool.get("annotations", {})
    if "title" in annotations and not isinstance(annotations["title"], str):
        message = f"{path}.annotations.title must be a string."
        raise CatalogValidationError(message)
    for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
        if hint in annotations and not isinstance(annotations[hint], bool):
            message = f"{path}.annotations.{hint} must be a boolean."
            raise CatalogValidationError(message)
    icons = tool.get("icons", [])
    if not isinstance(icons, list) or not all(_valid_icon(icon) for icon in icons):
        message = f"{path}.icons must be an array of MCP icon objects with a string 'src'."
        raise CatalogValidationError(message)
    execution = tool.get("execution", {})
    if "taskSupport" in execution and execution["taskSupport"] not in ("forbidden", "optional", "required"):
        message = f"{path}.execution.taskSupport must be 'forbidden', 'optional' or 'required'."
        raise CatalogValidationError(message)


def _extract_complete_tools(payload: Any) -> tuple[list[dict[str, Any]], set[str]]:
    """Validate a complete MCP tools/list response and return the tools and their unique names."""
    result = _extract_result_object(payload)
    raw_tools = result.get("tools")
    if not isinstance(raw_tools, list):
        message = "Invalid MCP tools/list export: 'result.tools' must be a JSON array."
        raise CatalogValidationError(message)
    seen_names: set[str] = set()
    duplicate_names: set[str] = set()
    for index, item in enumerate(raw_tools):
        if not isinstance(item, dict):
            message = f"Invalid tool definition at result.tools[{index}]: expected a JSON object."
            raise CatalogValidationError(message)
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            message = f"Invalid tool name at result.tools[{index}]: expected a non-empty string."
            raise CatalogValidationError(message)
        tool = cast(dict[str, Any], item)
        _validate_schema(tool, "inputSchema", index)
        if "outputSchema" in tool:
            _validate_schema(tool, "outputSchema", index)
        _validate_optional_fields(tool, index)
        if name in seen_names:
            duplicate_names.add(name)
        seen_names.add(name)
    if duplicate_names:
        names = ", ".join(sorted(duplicate_names))
        message = (
            f"Duplicate tool name(s) in result.tools: {names}. "
            "Ensure each tool appears once in a complete tools/list export."
        )
        raise CatalogValidationError(message)
    return raw_tools, seen_names


def _normalize_exclusions(exclude_names: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    unique: set[str] = set()
    duplicates: set[str] = set()
    for name in exclude_names:
        if name in unique:
            duplicates.add(name)
        else:
            unique.add(name)
    return tuple(sorted(unique)), tuple(sorted(duplicates))


def _percentage(numerator: int, denominator: int) -> float:
    # The denominator is a serialized array, which is at least two bytes ("[]").
    return round(numerator / denominator * 100, 2)


def analyze_catalog(
    payload: Any,
    *,
    exclude: Sequence[str] = (),
) -> CatalogReport:
    """Measure a complete MCP tools/list export and preview exclusions on a copy."""
    tools, catalog_names = _extract_complete_tools(payload)
    before_json = serialize_compact(tools)
    try:
        before_bytes = len(before_json.encode("utf-8"))
    except UnicodeEncodeError as error:
        message = (
            "Invalid MCP tools/list export: a string contains an unpaired surrogate escape, which is not valid UTF-8."
        )
        raise CatalogValidationError(message) from error
    before_tokens = estimate_tokens(before_json)

    entries: list[ToolSizeEntry] = []
    for tool in tools:
        tool_name = tool["name"]
        tool_json = serialize_compact(tool)
        tool_bytes = len(tool_json.encode("utf-8"))
        entries.append(
            ToolSizeEntry(
                name=tool_name,
                bytes=tool_bytes,
                share_percent=_percentage(tool_bytes, before_bytes),
                estimated_tokens=estimate_tokens(tool_json),
            )
        )
    largest_tools = tuple(sorted(entries, key=lambda entry: (-entry.bytes, entry.name))[:LARGEST_TOOLS_LIMIT])

    requested_exclusions, duplicate_exclusions = _normalize_exclusions(exclude)
    unknown_names = tuple(name for name in requested_exclusions if name not in catalog_names)
    removed_names = tuple(name for name in requested_exclusions if name in catalog_names)
    excluded_known = set(removed_names)
    retained_names = tuple(sorted(catalog_names - excluded_known))
    after_json = serialize_compact([tool for tool in tools if tool["name"] not in excluded_known])
    after_bytes = len(after_json.encode("utf-8"))
    after_tokens = estimate_tokens(after_json)
    byte_difference = before_bytes - after_bytes

    preview = ExclusionPreview(
        duplicate_exclusions=duplicate_exclusions,
        unknown_names=unknown_names,
        removed_names=removed_names,
        retained_names=retained_names,
        removed_count=len(removed_names),
        retained_count=len(retained_names),
        after_bytes=after_bytes,
        byte_difference=byte_difference,
        reduction_percent=_percentage(byte_difference, before_bytes),
        after_estimated_tokens=after_tokens,
    )
    token_estimate = TokenEstimateInfo(
        method=ESTIMATOR_METHOD,
        assumptions=ESTIMATOR_ASSUMPTIONS,
        caveat=ESTIMATOR_CAVEAT,
        tools_array_tokens=before_tokens,
    )
    return CatalogReport(
        tool_count=len(tools),
        total_bytes=before_bytes,
        serialization=SERIALIZATION_DESCRIPTION,
        token_estimate=token_estimate,
        largest_tools=largest_tools,
        exclusion_preview=preview,
    )


def _format_name_list(names: Sequence[str]) -> str:
    return ", ".join(names) if names else "(none)"


def format_text_report(report: CatalogReport) -> str:
    """Render a human-readable report matching the JSON report fields."""
    preview = report.exclusion_preview
    lines = [
        "MCP Tool Catalog Report",
        "=======================",
        f"Tool count: {report.tool_count}",
        f"Total compact UTF-8 bytes: {report.total_bytes}",
        f"Serialization: {report.serialization}",
        "",
        "Token estimate (heuristic, not measured model usage)",
        "----------------------------------------------------",
        f"Estimated tokens (tools array): {report.token_estimate.tools_array_tokens}",
        f"Method: {report.token_estimate.method}",
        f"Assumptions: {report.token_estimate.assumptions}",
        f"Caveat: {report.token_estimate.caveat}",
        "",
        f"Largest tools (up to {LARGEST_TOOLS_LIMIT}, by compact UTF-8 bytes, tie-break by name)",
        "---------------------------------------------------------------------",
    ]
    if report.largest_tools:
        for rank, entry in enumerate(report.largest_tools, start=1):
            lines.append(
                f"{rank:>2}. {entry.name}: {entry.bytes} bytes "
                f"({entry.share_percent:.2f}%, ~{entry.estimated_tokens} est. tokens)"
            )
    else:
        lines.append("(none)")

    unknown_label = "Unknown tool names [warning]" if preview.unknown_names else "Unknown tool names"
    lines.extend((
        "",
        "Exclusion preview",
        "-----------------",
        f"Duplicate exclusions counted once ({len(preview.duplicate_exclusions)}): "
        f"{_format_name_list(preview.duplicate_exclusions)}",
        f"{unknown_label} ({len(preview.unknown_names)}): {_format_name_list(preview.unknown_names)}",
        f"Before: {report.tool_count} tools, {report.total_bytes} bytes "
        f"(~{report.token_estimate.tools_array_tokens} est. tokens)",
        f"After: {preview.retained_count} tools, {preview.after_bytes} bytes (~{preview.after_estimated_tokens} est. tokens)",
        f"Byte difference: {preview.byte_difference} bytes reduced ({preview.reduction_percent:.2f}% reduction)",
        f"Removed ({preview.removed_count}): {_format_name_list(preview.removed_names)}",
        f"Retained ({preview.retained_count}): {_format_name_list(preview.retained_names)}",
    ))
    return "\n".join(lines)


def format_json_report(report: CatalogReport) -> str:
    """Render the report as UTF-8 JSON without ASCII escaping."""
    return json.dumps(asdict(report), indent=2, ensure_ascii=False)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Analyze a complete exported MCP tools/list JSON response offline and "
            "preview exclusions by tool name without modifying the input file or Server."
        )
    )
    parser.add_argument(
        "catalog",
        type=Path,
        help="Path to a complete MCP tools/list JSON export containing result.tools (or '-' for stdin).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="TOOL_NAME",
        help="Tool name to exclude from the preview copy (repeatable; duplicates are counted once).",
    )
    parser.add_argument(
        "--exclude-file",
        type=Path,
        help="Optional UTF-8 file listing tool names to exclude, one per line (blank lines and '#' comments ignored).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit the report as JSON instead of human-readable text.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    try:
        payload = parse_catalog_json(_read_utf8(arguments.catalog, "Catalog input"))
        excludes = list(arguments.exclude)
        if arguments.exclude_file is not None:
            excludes.extend(load_exclude_file(arguments.exclude_file))
        report = analyze_catalog(payload, exclude=excludes)
    except CatalogValidationError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    output = format_json_report(report) if arguments.json_output else format_text_report(report)
    # Write UTF-8 regardless of the locale so non-ASCII names survive pipes and redirects.
    sys.stdout.buffer.write(f"{output}\n".encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

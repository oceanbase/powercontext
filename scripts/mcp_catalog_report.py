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

"""Analyze an exported MCP ``tools/list`` JSON catalog offline."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

TOP_LARGEST_LIMIT = 10
ESTIMATE_BYTES_PER_TOKEN = 4
ESTIMATE_METHOD = "utf8_bytes_div_4_ceil"
ESTIMATE_ASSUMPTIONS = (
    "Heuristic estimate of ceil(compact_utf8_bytes / 4). "
    "Actual context usage depends on host loading, formatting, and tokenization; "
    "this report does not measure model usage or billing savings."
)


class CatalogValidationError(ValueError):
    """Raised when an exported MCP ``tools/list`` JSON payload is invalid."""


def _compact_utf8_bytes(value: Any) -> int:
    try:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        msg = f"Catalog entry contains a value that cannot be serialized as strict JSON: {exc}"
        raise CatalogValidationError(msg) from exc
    return len(serialized.encode("utf-8"))


def _estimate_tokens(byte_count: int) -> int:
    return math.ceil(byte_count / ESTIMATE_BYTES_PER_TOKEN) if byte_count > 0 else 0


def _reject_non_finite(token: str) -> Any:
    msg = f"Invalid JSON constant {token!r}: strict JSON does not permit NaN or Infinity."
    raise CatalogValidationError(msg)


def _check_complete_pagination(container: dict[str, Any], location: str) -> None:
    if "nextCursor" in container:
        cursor = container["nextCursor"]
        if cursor is None:
            return
        if isinstance(cursor, str) and not cursor.strip():
            return
        msg = (
            f"Incomplete paginated catalog: {location}.nextCursor is set. "
            "Export all pages into a single complete tools/list response without nextCursor before analyzing."
        )
        raise CatalogValidationError(msg)


def _require_type(value: Any, expected: type[Any], location: str) -> None:
    """Reject mismatched fields without exposing their values."""
    if not isinstance(value, expected):
        msg = f"Invalid {location}: expected {expected.__name__}."
        raise CatalogValidationError(msg)


def _validate_optional_type_fields(value: dict[str, Any], fields: dict[str, type[Any]], location: str) -> None:
    for field, expected in fields.items():
        if field in value:
            _require_type(value[field], expected, f"{location}.{field}")


def _validate_schema(schema: Any, location: str) -> None:
    """Check the MCP schema envelope without evaluating JSON Schema keywords."""
    _require_type(schema, dict, location)
    if schema.get("type") != "object":
        msg = f"Invalid {location}.type: expected 'object'."
        raise CatalogValidationError(msg)
    _validate_optional_type_fields(schema, {"$schema": str, "properties": dict, "required": list}, location)
    for index, definition in enumerate(schema.get("properties", {}).values()):
        # Property names may contain sensitive content; report only their ordinal position.
        _require_type(definition, dict, f"{location}.properties[{index}]")
    for index, field in enumerate(schema.get("required", [])):
        _require_type(field, str, f"{location}.required[{index}]")


def _validate_tool_fields(tool: dict[str, Any], location: str) -> None:
    """Validate the MCP 2025-11-25 Tool envelope; preserve extension fields as supplied."""
    _validate_schema(tool.get("inputSchema"), f"{location}.inputSchema")
    _validate_optional_type_fields(
        tool,
        {"title": str, "description": str, "_meta": dict, "annotations": dict, "execution": dict, "icons": list},
        location,
    )
    if "outputSchema" in tool:
        _validate_schema(tool["outputSchema"], f"{location}.outputSchema")
    _validate_optional_type_fields(
        tool.get("annotations", {}),
        {"title": str, "readOnlyHint": bool, "destructiveHint": bool, "idempotentHint": bool, "openWorldHint": bool},
        f"{location}.annotations",
    )
    execution = tool.get("execution", {})
    if "taskSupport" in execution and execution["taskSupport"] not in ("forbidden", "optional", "required"):
        msg = f"Invalid {location}.execution.taskSupport: expected a supported task capability."
        raise CatalogValidationError(msg)
    for index, icon in enumerate(tool.get("icons", [])):
        icon_location = f"{location}.icons[{index}]"
        _require_type(icon, dict, icon_location)
        _require_type(icon.get("src"), str, f"{icon_location}.src")
        _validate_optional_type_fields(icon, {"mimeType": str, "sizes": list}, icon_location)
        for size_index, size in enumerate(icon.get("sizes", [])):
            _require_type(size, str, f"{icon_location}.sizes[{size_index}]")
        if "theme" in icon and icon["theme"] not in ("light", "dark"):
            msg = f"Invalid {icon_location}.theme: expected 'light' or 'dark'."
            raise CatalogValidationError(msg)


def _validate_tools_list(tools: Any, *, source_label: str) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        msg = f"Invalid result.tools in {source_label}: expected a JSON array, got {type(tools).__name__}."
        raise CatalogValidationError(msg)

    seen_names: dict[str, int] = {}
    validated: list[dict[str, Any]] = []
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict):
            msg = (
                f"Invalid tool definition at result.tools[{index}] in {source_label}: "
                f"expected a JSON object, got {type(tool).__name__}."
            )
            raise CatalogValidationError(msg)
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip():
            msg = (
                f"Invalid tool name at result.tools[{index}] in {source_label}: "
                "each tool definition must have a non-empty string 'name' field."
            )
            raise CatalogValidationError(msg)
        if name in seen_names:
            first_index = seen_names[name]
            msg = (
                f"Duplicate tool name {name!r} at result.tools[{index}] in {source_label} "
                f"(first seen at result.tools[{first_index}]). Remove duplicates before analyzing."
            )
            raise CatalogValidationError(msg)
        normalized = {str(key): value for key, value in tool.items()}
        _validate_tool_fields(normalized, f"result.tools[{index}]")
        seen_names[name] = index
        validated.append(normalized)
    return validated


def load_catalog_tools(raw_text: str, *, source_label: str = "input") -> list[dict[str, Any]]:
    """Parse and validate a complete MCP ``tools/list`` JSON response."""
    try:
        payload = json.loads(raw_text, parse_constant=_reject_non_finite)
    except CatalogValidationError:
        raise
    except json.JSONDecodeError as exc:
        msg = (
            f"Malformed JSON in {source_label} at line {exc.lineno}, column {exc.colno}: {exc.msg}. "
            "Provide a complete UTF-8 JSON tools/list response."
        )
        raise CatalogValidationError(msg) from exc

    if not isinstance(payload, dict):
        msg = (
            f"Invalid catalog root in {source_label}: expected a JSON object containing result.tools, "
            f"got {type(payload).__name__}."
        )
        raise CatalogValidationError(msg)

    if "error" in payload and "result" not in payload:
        msg = (
            f"Invalid catalog in {source_label}: received an error response without result.tools. "
            "Re-export a successful tools/list response."
        )
        raise CatalogValidationError(msg)

    _check_complete_pagination(payload, "root")

    if "result" not in payload:
        msg = (
            f"Missing result object in {source_label}. "
            "Expected a complete MCP tools/list JSON response containing result.tools."
        )
        raise CatalogValidationError(msg)

    result = payload["result"]
    if not isinstance(result, dict):
        msg = f"Invalid result field in {source_label}: expected a JSON object, got {type(result).__name__}."
        raise CatalogValidationError(msg)

    _check_complete_pagination(result, "result")

    if "tools" not in result:
        msg = (
            f"Missing result.tools in {source_label}. "
            "Expected result.tools to be a list of MCP tool definition objects."
        )
        raise CatalogValidationError(msg)

    return _validate_tools_list(result["tools"], source_label=source_label)


def _normalize_exclusions(exclude_names: Sequence[str]) -> tuple[list[str], list[str]]:
    unique: list[str] = []
    seen: set[str] = set()
    duplicates: list[str] = []
    seen_duplicates: set[str] = set()
    for name in exclude_names:
        if name in seen:
            if name not in seen_duplicates:
                duplicates.append(name)
                seen_duplicates.add(name)
            continue
        seen.add(name)
        unique.append(name)
    return unique, duplicates


def _share_percent(part_bytes: int, total_bytes: int) -> float:
    if total_bytes <= 0:
        return 0.0
    return round(part_bytes / total_bytes * 100.0, 2)


def build_report(
    tools: Sequence[dict[str, Any]],
    *,
    exclude_names: Sequence[str] = (),
    top_n: int = TOP_LARGEST_LIMIT,
) -> dict[str, Any]:
    """Build a content-free catalog size report and exclusion preview."""
    catalog_copy = [dict(tool) for tool in tools]
    total_bytes = _compact_utf8_bytes(catalog_copy)
    tool_count = len(catalog_copy)

    sized_tools = [{"name": tool["name"], "bytes": _compact_utf8_bytes(tool)} for tool in catalog_copy]
    sized_tools.sort(key=lambda item: (-item["bytes"], item["name"]))
    largest_tools = [
        {
            "rank": rank,
            "name": item["name"],
            "bytes": item["bytes"],
            "share_percent": _share_percent(item["bytes"], total_bytes),
        }
        for rank, item in enumerate(sized_tools[: max(top_n, 0)], start=1)
    ]

    catalog_names = [tool["name"] for tool in catalog_copy]
    catalog_name_set = set(catalog_names)
    unique_exclusions, duplicate_exclusions = _normalize_exclusions(exclude_names)
    unknown_exclusions = [name for name in unique_exclusions if name not in catalog_name_set]
    known_exclusions = {name for name in unique_exclusions if name in catalog_name_set}

    retained_tools = [tool for tool in catalog_copy if tool["name"] not in known_exclusions]
    removed_names = [name for name in catalog_names if name in known_exclusions]
    retained_names = [tool["name"] for tool in retained_tools]
    retained_bytes = _compact_utf8_bytes(retained_tools)
    byte_diff = total_bytes - retained_bytes
    reduction_percent = 0.0 if total_bytes == 0 else round(byte_diff / total_bytes * 100.0, 2)

    original_estimated_tokens = _estimate_tokens(total_bytes)
    retained_estimated_tokens = _estimate_tokens(retained_bytes)

    return {
        "serialization": "compact_json_utf8",
        "tool_count": tool_count,
        "total_bytes": total_bytes,
        "token_estimate": {
            "estimated_tokens": original_estimated_tokens,
            "method": ESTIMATE_METHOD,
            "bytes_per_token": ESTIMATE_BYTES_PER_TOKEN,
            "is_estimate": True,
            "assumptions": ESTIMATE_ASSUMPTIONS,
        },
        "largest_tools": largest_tools,
        "exclusion_preview": {
            "requested_exclusions": unique_exclusions,
            "duplicate_exclusions_ignored": duplicate_exclusions,
            "unknown_exclusions": unknown_exclusions,
            "removed_names": removed_names,
            "retained_names": retained_names,
            "removed_count": len(removed_names),
            "retained_count": len(retained_names),
            "original_bytes": total_bytes,
            "retained_bytes": retained_bytes,
            "byte_diff": byte_diff,
            "reduction_percent": reduction_percent,
            "original_estimated_tokens": original_estimated_tokens,
            "retained_estimated_tokens": retained_estimated_tokens,
            "estimated_token_diff": original_estimated_tokens - retained_estimated_tokens,
        },
    }


def _format_name_list(names: Sequence[str]) -> str:
    return ", ".join(names) if names else "(none)"


def format_text_report(report: dict[str, Any]) -> str:
    """Format a report dictionary into human-readable text matching the JSON fields."""
    estimate = report["token_estimate"]
    preview = report["exclusion_preview"]

    lines = [
        "MCP tool catalog report",
        f"Serialization: {report['serialization']}",
        f"Tool count: {report['tool_count']}",
        f"Total bytes: {report['total_bytes']}",
        (
            f"Estimated tokens (estimate only): {estimate['estimated_tokens']} "
            f"(method={estimate['method']}, bytes_per_token={estimate['bytes_per_token']})"
        ),
        f"Estimate assumptions: {estimate['assumptions']}",
        "",
        f"Largest tools (top {TOP_LARGEST_LIMIT}):",
    ]
    largest = report["largest_tools"]
    if not largest:
        lines.append("  (none)")
    else:
        for item in largest:
            lines.append(
                f"  {item['rank']}. {item['name']}: {item['bytes']} bytes ({item['share_percent']:.2f}% of array)"
            )

    lines.extend([
        "",
        "Exclusion preview:",
        f"  Requested exclusions: {_format_name_list(preview['requested_exclusions'])}",
        f"  Duplicate exclusions ignored: {_format_name_list(preview['duplicate_exclusions_ignored'])}",
        f"  Unknown exclusions: {_format_name_list(preview['unknown_exclusions'])}",
        f"  Removed count: {preview['removed_count']}",
        f"  Removed names: {_format_name_list(preview['removed_names'])}",
        f"  Retained count: {preview['retained_count']}",
        f"  Retained names: {_format_name_list(preview['retained_names'])}",
        f"  Original bytes: {preview['original_bytes']}",
        f"  Retained bytes: {preview['retained_bytes']}",
        f"  Byte diff: {preview['byte_diff']}",
        f"  Reduction: {preview['reduction_percent']:.2f}%",
        (
            f"  Estimated tokens (estimate only): {preview['original_estimated_tokens']} -> "
            f"{preview['retained_estimated_tokens']} (diff: {preview['estimated_token_diff']})"
        ),
    ])
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Analyze an exported MCP tools/list JSON response offline and optionally preview excluding tools by name."
        )
    )
    parser.add_argument(
        "input",
        help="Path to a complete UTF-8 JSON tools/list response containing result.tools, or '-' to read stdin.",
    )
    parser.add_argument(
        "--exclude",
        dest="exclude_names",
        action="append",
        default=[],
        metavar="NAME",
        help="Tool name to exclude in the preview. Repeat this flag to exclude multiple tools.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.input == "-":
            raw_text = sys.stdin.buffer.read().decode("utf-8")
            source_label = "stdin"
        else:
            input_path = Path(args.input)
            raw_text = input_path.read_bytes().decode("utf-8")
            source_label = str(input_path)
    except UnicodeDecodeError as exc:
        print(f"Error: input is not valid UTF-8: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error: could not read catalog file {args.input!r}: {exc}", file=sys.stderr)
        return 2

    try:
        tools = load_catalog_tools(raw_text, source_label=source_label)
        report = build_report(tools, exclude_names=args.exclude_names)
    except CatalogValidationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.output_format == "json":
        rendered = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    else:
        rendered = format_text_report(report)
    # Redirected reports are UTF-8 even when the host uses a legacy code page.
    output = getattr(sys.stdout, "buffer", None)
    if output is None:
        sys.stdout.write(rendered)
    else:
        output.write(rendered.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

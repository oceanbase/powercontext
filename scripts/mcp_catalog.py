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

"""Export and offline-analyze MCP ``tools/list`` tool catalogs.

``server_mcp_tools()`` and the ``export`` subcommand inspect the Server's public MCP
tool catalog without executing domain operations. The ``report`` subcommand runs
completely offline using only the Python standard library, without credentials,
network calls, PowerContext imports, or tool execution.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, cast

if TYPE_CHECKING:
    from mcp.types import Tool

REPORT_SCHEMA_VERSION = 1
TOP_TOOL_LIMIT = 10
BYTES_PER_ESTIMATE_UNIT = 4


class CatalogValidationError(ValueError):
    """Raised when an exported MCP ``tools/list`` payload is invalid or incomplete."""


@dataclass(frozen=True)
class TokenEstimateInfo:
    method: str
    formula: str
    bytes_per_token: int
    assumptions: str
    caveat: str


ESTIMATE_INFO = TokenEstimateInfo(
    method="utf8_bytes_div_4_ceil",
    formula=f"ceil(compact_utf8_bytes / {BYTES_PER_ESTIMATE_UNIT})",
    bytes_per_token=BYTES_PER_ESTIMATE_UNIT,
    assumptions=(
        f"Rough heuristic dividing compact UTF-8 JSON byte length by {BYTES_PER_ESTIMATE_UNIT} and rounding up."
    ),
    caveat=(
        "Heuristic estimate only, not measured model usage or billing savings. "
        "Actual context usage depends on host tool loading, wrapper formatting, and model tokenization."
    ),
)


@dataclass(frozen=True)
class CatalogSummary:
    tool_count: int
    compact_array_bytes: int
    estimated_tokens: int


@dataclass(frozen=True)
class TopToolEntry:
    rank: int
    name: str
    bytes: int
    share_percent: float
    estimated_tokens: int


@dataclass(frozen=True)
class ExclusionPreview:
    requested_names: list[str]
    removed_names: list[str]
    retained_names: list[str]
    unknown_names: list[str]
    duplicate_exclusions: list[str]
    original_tool_count: int
    removed_tool_count: int
    retained_tool_count: int
    original_bytes: int
    retained_bytes: int
    bytes_saved: int
    reduction_percent: float
    original_estimated_tokens: int
    retained_estimated_tokens: int
    estimated_tokens_saved: int


@dataclass(frozen=True)
class CatalogReport:
    schema_version: int
    catalog: CatalogSummary
    token_estimate: TokenEstimateInfo
    top_tools: list[TopToolEntry]
    exclusion_preview: ExclusionPreview


def _list_server_mcp_tools(*, handoff_report_enabled: bool = True) -> tuple[Tool, ...]:
    from fastmcp import Client

    from powercontext.server.app import create_app
    from powercontext.server.mcp import create_mcp_server

    async def inspect() -> tuple[Tool, ...]:
        async with Client(create_mcp_server(create_app(handoff_report_enabled=handoff_report_enabled))) as client:
            return tuple(await client.list_tools())

    return asyncio.run(inspect())


@lru_cache(maxsize=1)
def server_mcp_tools() -> tuple[Tool, ...]:
    """List the complete catalog, including opt-in Handoff reporting tools."""
    return _list_server_mcp_tools(handoff_report_enabled=True)


def build_export_payload(*, handoff_report_enabled: bool = True) -> dict[str, Any]:
    """Build a complete JSON-RPC ``tools/list`` response from the repository catalog helper."""
    tools = server_mcp_tools() if handoff_report_enabled else _list_server_mcp_tools(handoff_report_enabled=False)
    serialized_tools = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": serialized_tools,
        },
    }


def _reject_json_constant(token: str) -> Any:
    message = f"Invalid JSON constant '{token}'; expected standard RFC 8259 JSON."
    raise CatalogValidationError(message)


def compact_json_bytes(value: Any) -> bytes:
    """Serialize a JSON value compactly as UTF-8 without extra whitespace or ASCII escaping."""
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    try:
        return serialized.encode("utf-8")
    except UnicodeEncodeError:
        message = "Tool catalog contains unpaired Unicode surrogate code points that cannot be encoded as UTF-8."
        raise CatalogValidationError(message) from None


def estimate_tokens(utf8_bytes: int) -> int:
    """Estimate tokens from compact UTF-8 byte length using ``ceil(bytes / 4)``."""
    return math.ceil(utf8_bytes / BYTES_PER_ESTIMATE_UNIT)


def parse_tools_list_json(raw_text: str) -> list[dict[str, Any]]:
    """Parse and validate a complete MCP ``tools/list`` JSON response."""
    try:
        payload = json.loads(raw_text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        message = f"Invalid JSON input at line {exc.lineno}, column {exc.colno}: {exc.msg}."
        raise CatalogValidationError(message) from None
    return extract_tools(payload)


_TOOL_ANNOTATION_BOOL_FIELDS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
_TASK_EXECUTION_MODES = frozenset({"forbidden", "optional", "required"})


def _tool_field_error(index: int, field: str, requirement: str) -> CatalogValidationError:
    return CatalogValidationError(f"Tool definition at index {index}: field '{field}' {requirement}.")


def _validate_tool_annotations(index: int, annotations: Any) -> None:
    if annotations is None:
        return
    if not isinstance(annotations, dict):
        raise _tool_field_error(index, "annotations", "must be a JSON object or null")
    title = annotations.get("title")
    if title is not None and not isinstance(title, str):
        raise _tool_field_error(index, "annotations.title", "must be a string or null")
    for field in _TOOL_ANNOTATION_BOOL_FIELDS:
        value = annotations.get(field)
        if value is not None and not isinstance(value, bool):
            raise _tool_field_error(index, f"annotations.{field}", "must be a boolean or null")


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_unique_string_list(value: Any) -> bool:
    return _is_string_list(value) and len(set(value)) == len(value)


def _validate_schema_mapping(index: int, field: str, value: Any) -> None:
    if not isinstance(value, dict):
        raise _tool_field_error(index, field, "must be a JSON object")
    if not all(isinstance(entry, (dict, bool)) for entry in value.values()):
        raise _tool_field_error(index, field, "must map keys to JSON Schema objects or booleans")


def _validate_object_schema_keywords(index: int, field: str, schema: dict[str, Any]) -> None:
    for mapping_key in ("properties", "$defs", "definitions"):
        if mapping_key in schema:
            _validate_schema_mapping(index, f"{field}.{mapping_key}", schema[mapping_key])
    if "required" in schema and not _is_unique_string_list(schema["required"]):
        raise _tool_field_error(index, f"{field}.required", "must be a JSON array of unique strings")
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], (bool, dict)):
        raise _tool_field_error(index, f"{field}.additionalProperties", "must be a boolean or JSON object")


def _validate_object_schema(index: int, field: str, schema: Any, *, required: bool) -> None:
    if schema is None:
        if required:
            raise _tool_field_error(index, field, "is required and must be a JSON object")
        return
    if not isinstance(schema, dict):
        requirement = "is required and must be a JSON object" if required else "must be a JSON object or null"
        raise _tool_field_error(index, field, requirement)
    if schema.get("type") != "object":
        raise _tool_field_error(index, f"{field}.type", "must be 'object'")
    for text_key in ("title", "description"):
        if text_key in schema and not isinstance(schema[text_key], str):
            raise _tool_field_error(index, f"{field}.{text_key}", "must be a string")
    _validate_object_schema_keywords(index, field, cast("dict[str, Any]", schema))


def _validate_tool_icons(index: int, icons: Any) -> None:
    if icons is None:
        return
    if not isinstance(icons, list):
        raise _tool_field_error(index, "icons", "must be a JSON array or null")
    for icon_index, icon in enumerate(icons):
        prefix = f"icons[{icon_index}]"
        if not isinstance(icon, dict):
            raise _tool_field_error(index, prefix, "must be a JSON object")
        if not isinstance(icon.get("src"), str):
            raise _tool_field_error(index, f"{prefix}.src", "is required and must be a string")
        mime_type = icon.get("mimeType")
        if mime_type is not None and not isinstance(mime_type, str):
            raise _tool_field_error(index, f"{prefix}.mimeType", "must be a string or null")
        sizes = icon.get("sizes")
        if sizes is not None and not _is_string_list(sizes):
            raise _tool_field_error(index, f"{prefix}.sizes", "must be a JSON array of strings or null")


def _validate_tool_execution(index: int, execution: Any) -> None:
    if execution is None:
        return
    if not isinstance(execution, dict):
        raise _tool_field_error(index, "execution", "must be a JSON object or null")
    task_support = execution.get("taskSupport")
    if task_support is not None and (not isinstance(task_support, str) or task_support not in _TASK_EXECUTION_MODES):
        raise _tool_field_error(
            index,
            "execution.taskSupport",
            "must be one of 'forbidden', 'optional', 'required', or null",
        )


def _validate_tool_entry(index: int, entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        message = f"Tool definition at index {index} must be a JSON object."
        raise CatalogValidationError(message)
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _tool_field_error(index, "name", "is required and must be a non-empty string")
    _validate_object_schema(index, "inputSchema", entry.get("inputSchema"), required=True)
    _validate_object_schema(index, "outputSchema", entry.get("outputSchema"), required=False)

    for field in ("title", "description"):
        value = entry.get(field)
        if value is not None and not isinstance(value, str):
            raise _tool_field_error(index, field, "must be a string or null")
    meta = entry.get("_meta")
    if meta is not None and not isinstance(meta, dict):
        raise _tool_field_error(index, "_meta", "must be a JSON object or null")

    _validate_tool_annotations(index, entry.get("annotations"))
    _validate_tool_icons(index, entry.get("icons"))
    _validate_tool_execution(index, entry.get("execution"))
    return cast("dict[str, Any]", entry)


def _validate_tool_entries(tools: list[Any]) -> list[dict[str, Any]]:
    validated: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    duplicate_names: list[str] = []
    for index, entry in enumerate(tools):
        tool = _validate_tool_entry(index, entry)
        name = cast("str", tool["name"])
        if name in seen_names:
            if name not in duplicate_names:
                duplicate_names.append(name)
        else:
            seen_names.add(name)
        validated.append(tool)

    if duplicate_names:
        message = f"Duplicate tool name(s) in result.tools: {', '.join(duplicate_names)}."
        raise CatalogValidationError(message)

    return validated


def extract_tools(payload: Any) -> list[dict[str, Any]]:
    """Validate an MCP ``tools/list`` response object and return its tool definitions."""
    if not isinstance(payload, dict):
        message = "Expected a top-level JSON object containing result.tools."
        raise CatalogValidationError(message)
    if payload.get("error") is not None:
        message = "Input is a JSON-RPC error response; export a successful tools/list response containing result.tools."
        raise CatalogValidationError(message)

    result = payload.get("result")
    if not isinstance(result, dict):
        message = "Missing or invalid 'result' object; expected a complete tools/list response containing result.tools."
        raise CatalogValidationError(message)

    if "nextCursor" in result and result["nextCursor"] is not None:
        message = (
            "Incomplete paginated tools/list response: result.nextCursor is present. "
            "Fetch all pages and merge result.tools with result.nextCursor omitted or null."
        )
        raise CatalogValidationError(message)

    tools = result.get("tools")
    if not isinstance(tools, list):
        message = "Missing or invalid 'result.tools' array; expected a JSON list of tool definitions."
        raise CatalogValidationError(message)

    return _validate_tool_entries(tools)


def analyze_catalog(
    tools: Sequence[dict[str, Any]],
    *,
    exclude_names: Sequence[str] = (),
) -> CatalogReport:
    """Measure compact UTF-8 sizes, rank the largest definitions, and preview exclusions."""
    catalog_copy = list(tools)
    total_bytes = len(compact_json_bytes(catalog_copy))
    total_estimated_tokens = estimate_tokens(total_bytes)

    measured = [(str(tool["name"]), len(compact_json_bytes(tool))) for tool in catalog_copy]
    ranked = sorted(measured, key=lambda item: (-item[1], item[0]))
    top_tools = [
        TopToolEntry(
            rank=index,
            name=name,
            bytes=size_bytes,
            share_percent=round((size_bytes / total_bytes) * 100, 2) if total_bytes else 0.0,
            estimated_tokens=estimate_tokens(size_bytes),
        )
        for index, (name, size_bytes) in enumerate(ranked[:TOP_TOOL_LIMIT], start=1)
    ]

    requested_names: list[str] = []
    seen_requested: set[str] = set()
    duplicate_exclusions: list[str] = []
    seen_duplicates: set[str] = set()
    for name in exclude_names:
        if name in seen_requested:
            if name not in seen_duplicates:
                seen_duplicates.add(name)
                duplicate_exclusions.append(name)
            continue
        seen_requested.add(name)
        requested_names.append(name)

    catalog_names = {str(tool["name"]) for tool in catalog_copy}
    removed_tools = [tool for tool in catalog_copy if tool["name"] in seen_requested]
    retained_tools = [tool for tool in catalog_copy if tool["name"] not in seen_requested]
    unknown_names = [name for name in requested_names if name not in catalog_names]

    retained_bytes = len(compact_json_bytes(retained_tools))
    bytes_saved = total_bytes - retained_bytes
    reduction_percent = round((bytes_saved / total_bytes) * 100, 2) if total_bytes else 0.0
    retained_estimated_tokens = estimate_tokens(retained_bytes)

    return CatalogReport(
        schema_version=REPORT_SCHEMA_VERSION,
        catalog=CatalogSummary(
            tool_count=len(catalog_copy),
            compact_array_bytes=total_bytes,
            estimated_tokens=total_estimated_tokens,
        ),
        token_estimate=ESTIMATE_INFO,
        top_tools=top_tools,
        exclusion_preview=ExclusionPreview(
            requested_names=requested_names,
            removed_names=[str(tool["name"]) for tool in removed_tools],
            retained_names=[str(tool["name"]) for tool in retained_tools],
            unknown_names=unknown_names,
            duplicate_exclusions=duplicate_exclusions,
            original_tool_count=len(catalog_copy),
            removed_tool_count=len(removed_tools),
            retained_tool_count=len(retained_tools),
            original_bytes=total_bytes,
            retained_bytes=retained_bytes,
            bytes_saved=bytes_saved,
            reduction_percent=reduction_percent,
            original_estimated_tokens=total_estimated_tokens,
            retained_estimated_tokens=retained_estimated_tokens,
            estimated_tokens_saved=total_estimated_tokens - retained_estimated_tokens,
        ),
    )


def format_report_json(report: CatalogReport) -> str:
    """Render a catalog report as UTF-8 JSON."""
    return json.dumps(asdict(report), ensure_ascii=False, indent=2) + "\n"


def _format_name_list(names: Sequence[str]) -> str:
    return ", ".join(names) if names else "(none)"


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
    return width


def _pad_right(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def format_report_text(report: CatalogReport) -> str:
    """Render a catalog report as human-readable text matching the JSON report fields."""
    catalog = report.catalog
    token = report.token_estimate
    preview = report.exclusion_preview
    lines = [
        "MCP Tool Catalog Report",
        "=======================",
        f"Tool count: {catalog.tool_count}",
        f"Compact tools array: {catalog.compact_array_bytes:,} UTF-8 bytes",
        f"Estimated tokens: {catalog.estimated_tokens:,} (method: {token.method}; formula: {token.formula})",
        f"Assumptions: {token.assumptions}",
        f"Note: {token.caveat}",
        "",
        f"Top {TOP_TOOL_LIMIT} Largest Tool Definitions",
        "-------------------------------",
    ]
    if not report.top_tools:
        lines.append("(none)")
    else:
        name_width = max(_display_width("Tool"), *(_display_width(entry.name) for entry in report.top_tools))
        lines.append(
            f"{'Rank':>4}  {_pad_right('Tool', name_width)}  {'UTF-8 Bytes':>11}  {'Share':>7}  {'Est. Tokens':>11}"
        )
        for entry in report.top_tools:
            lines.append(
                f"{entry.rank:>4}  {_pad_right(entry.name, name_width)}  "
                f"{entry.bytes:>11,}  {entry.share_percent:>6.2f}%  {entry.estimated_tokens:>11,}"
            )

    lines.extend([
        "",
        "Exclusion Preview",
        "-----------------",
        (
            f"Tools: {preview.original_tool_count} -> {preview.retained_tool_count} "
            f"(removed {preview.removed_tool_count}, retained {preview.retained_tool_count})"
        ),
        (
            f"Compact tools array: {preview.original_bytes:,} -> {preview.retained_bytes:,} UTF-8 bytes "
            f"(saved {preview.bytes_saved:,} bytes, {preview.reduction_percent:.2f}%)"
        ),
        (
            f"Estimated tokens: {preview.original_estimated_tokens:,} -> {preview.retained_estimated_tokens:,} "
            f"(delta {preview.estimated_tokens_saved:,})"
        ),
        f"Requested exclusions ({len(preview.requested_names)}): {_format_name_list(preview.requested_names)}",
        f"Removed tools ({preview.removed_tool_count}): {_format_name_list(preview.removed_names)}",
        f"Retained tools ({preview.retained_tool_count}): {_format_name_list(preview.retained_names)}",
        f"Unknown exclusions ({len(preview.unknown_names)}): {_format_name_list(preview.unknown_names)}",
        (
            f"Repeated exclusions counted once ({len(preview.duplicate_exclusions)}): "
            f"{_format_name_list(preview.duplicate_exclusions)}"
        ),
    ])
    return "\n".join(lines) + "\n"


def _read_utf8_text(path: Path, *, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        message = f"Failed to read {label} '{path}': {exc.strerror or exc}."
        raise CatalogValidationError(message) from None
    except UnicodeDecodeError as exc:
        message = f"Failed to decode {label} '{path}' as UTF-8: {exc.reason}."
        raise CatalogValidationError(message) from None


def _read_exclude_file(path: Path) -> list[str]:
    text = _read_utf8_text(path, label="exclude file")
    names: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        names.append(stripped)
    return names


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp_catalog.py",
        description="Export a PowerContext MCP tools/list catalog or analyze a saved export offline.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    export_parser = subparsers.add_parser(
        "export",
        help="Export a complete MCP tools/list JSON-RPC response from the repository catalog helper.",
    )
    export_parser.add_argument(
        "--output",
        "-o",
        default="-",
        help="Output JSON file path, or '-' to write to stdout (default: '-').",
    )
    export_parser.add_argument(
        "--handoff-report",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include the opt-in get_handoff_report tool (default: enabled).",
    )

    report_parser = subparsers.add_parser(
        "report",
        help="Analyze a saved MCP tools/list JSON response offline and preview tool exclusions.",
    )
    report_parser.add_argument(
        "input",
        help="Path to a saved MCP tools/list JSON file, or '-' to read UTF-8 JSON from stdin.",
    )
    report_parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="TOOL_NAME",
        help="Exact tool name to exclude from the preview copy (repeatable).",
    )
    report_parser.add_argument(
        "--exclude-file",
        action="append",
        default=[],
        metavar="PATH",
        help="File containing exact tool names to exclude, one per line (# comments and blank lines ignored).",
    )
    report_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of human-readable text.",
    )
    return parser


def _write_utf8(stream: TextIO, text: str, *, errors: str = "strict") -> None:
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        stream.flush()
        buffer.write(text.encode("utf-8", errors=errors))
        buffer.flush()
        return
    stream.write(text)


def _run_export(args: argparse.Namespace) -> int:
    payload = build_export_payload(handoff_report_enabled=args.handoff_report)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if args.output == "-":
        _write_utf8(sys.stdout, rendered)
        return 0
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered, encoding="utf-8", newline="\n")
    tool_count = len(payload["result"]["tools"])
    state = "enabled" if args.handoff_report else "disabled"
    _write_utf8(
        sys.stderr,
        f"Exported {tool_count} tools to {output_path} (handoff_report={state}).\n",
        errors="backslashreplace",
    )
    return 0


def _read_stdin_utf8() -> str:
    buffer = getattr(sys.stdin, "buffer", None)
    try:
        if buffer is not None:
            return buffer.read().decode("utf-8")
        return sys.stdin.read()
    except OSError as exc:
        message = f"Failed to read stdin: {exc.strerror or exc}."
        raise CatalogValidationError(message) from None
    except UnicodeDecodeError as exc:
        message = f"Failed to decode stdin as UTF-8: {exc.reason}."
        raise CatalogValidationError(message) from None


def _run_report(args: argparse.Namespace) -> int:
    raw_text = _read_stdin_utf8() if args.input == "-" else _read_utf8_text(Path(args.input), label="catalog file")

    exclude_names = list(args.exclude)
    for file_path in args.exclude_file:
        exclude_names.extend(_read_exclude_file(Path(file_path)))

    tools = parse_tools_list_json(raw_text)
    report = analyze_catalog(tools, exclude_names=exclude_names)
    output = format_report_json(report) if args.json else format_report_text(report)
    _write_utf8(sys.stdout, output)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            return _run_export(args)
        return _run_report(args)
    except CatalogValidationError as exc:
        _write_utf8(sys.stderr, f"Error: {exc}\n", errors="backslashreplace")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

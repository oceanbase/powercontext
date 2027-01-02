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

"""Offline size report and exclusion preview for a complete MCP tools/list export."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn, TextIO, cast

DEFAULT_TOP_N = 10
BYTES_PER_ESTIMATED_TOKEN = 4
ESTIMATE_METHOD = "utf8_bytes_div_4_ceil"
ESTIMATE_FORMULA = "ceil(utf8_bytes / 4)"
ESTIMATE_CAVEAT = (
    "Heuristic estimate only; not measured model token usage or billing savings. "
    "Actual context usage varies with host loading, prompt formatting, and model tokenization."
)
OutputFormat = Literal["text", "json"]


class McpCatalogReportError(ValueError):
    """Actionable validation or input error raised during offline catalog reporting."""

    @classmethod
    def unreadable_file(cls, path: Path, reason: str) -> McpCatalogReportError:
        return cls(f"Cannot read MCP catalog export '{path}': {reason}.")

    @classmethod
    def malformed_json(cls, line: int, column: int) -> McpCatalogReportError:
        return cls(
            f"Malformed JSON in MCP catalog export (line {line}, column {column}). "
            "Provide a complete, valid JSON tools/list response."
        )

    @classmethod
    def nonstandard_json_constant(cls, token: str) -> McpCatalogReportError:
        return cls(f"Non-standard JSON constant {token!r} is not allowed in an MCP tools/list export.")

    @classmethod
    def invalid_top_level(cls) -> McpCatalogReportError:
        return cls("Expected a JSON object representing a complete MCP tools/list response containing result.tools.")

    @classmethod
    def jsonrpc_error_response(cls) -> McpCatalogReportError:
        return cls("Input is a JSON-RPC error response rather than a complete MCP tools/list result.tools payload.")

    @classmethod
    def missing_or_invalid_result(cls) -> McpCatalogReportError:
        return cls("Missing or invalid 'result' object. Expected a complete MCP tools/list response with result.tools.")

    @classmethod
    def incomplete_pagination(cls) -> McpCatalogReportError:
        return cls(
            "Input is an incomplete paginated tools/list response (result.nextCursor is set). "
            "Fetch and merge all pages into a single complete result.tools array before running this report."
        )

    @classmethod
    def missing_or_invalid_tools(cls) -> McpCatalogReportError:
        return cls("Missing or invalid 'result.tools' array. Expected a JSON array of MCP tool definitions.")

    @classmethod
    def invalid_tool_entry(cls, index: int) -> McpCatalogReportError:
        return cls(f"Tool definition at result.tools[{index}] must be a JSON object.")

    @classmethod
    def invalid_tool_name(cls, index: int) -> McpCatalogReportError:
        return cls(f"Tool definition at result.tools[{index}] must define a non-empty string 'name'.")

    @classmethod
    def invalid_tool_input_schema(cls, index: int) -> McpCatalogReportError:
        return cls(f"Tool definition at result.tools[{index}] must define a JSON object 'inputSchema'.")

    @classmethod
    def duplicate_tool_names(cls, duplicates: Sequence[str]) -> McpCatalogReportError:
        joined = ", ".join(duplicates)
        return cls(
            f"Duplicate tool name(s) in result.tools: {joined}. Provide a deduplicated complete tools/list export."
        )

    @classmethod
    def invalid_exclude_name(cls) -> McpCatalogReportError:
        return cls("Each exclusion name must be a non-empty string.")

    @classmethod
    def invalid_top_n(cls) -> McpCatalogReportError:
        return cls("top_n must be a non-negative integer.")

    @classmethod
    def conflicting_format_options(cls) -> McpCatalogReportError:
        return cls("Cannot combine --format text with --json.")


@dataclass(frozen=True, slots=True)
class ToolSizeEntry:
    """Measured serialized size for a single MCP tool definition."""

    name: str
    utf8_bytes: int
    estimated_tokens: int


@dataclass(frozen=True, slots=True)
class CatalogSummary:
    """Aggregate tool count and serialized array size."""

    total_tools: int
    total_utf8_bytes: int
    estimated_tokens: int


@dataclass(frozen=True, slots=True)
class TokenEstimateInfo:
    """Explicit method metadata and assumptions for heuristic token estimates."""

    method: str = ESTIMATE_METHOD
    bytes_per_token: int = BYTES_PER_ESTIMATED_TOKEN
    formula: str = ESTIMATE_FORMULA
    is_estimate: bool = True
    caveat: str = ESTIMATE_CAVEAT


@dataclass(frozen=True, slots=True)
class ExclusionPreview:
    """Before/after catalog comparison for a requested set of excluded tool names."""

    requested_exclusions: tuple[str, ...]
    duplicate_exclusions: tuple[str, ...]
    unknown_exclusions: tuple[str, ...]
    removed_tools: tuple[str, ...]
    retained_tools: tuple[str, ...]
    before: CatalogSummary
    after: CatalogSummary
    saved_utf8_bytes: int
    reduction_percent: float
    saved_estimated_tokens: int


@dataclass(frozen=True, slots=True)
class McpCatalogReport:
    """Complete offline size report for an MCP tools/list catalog."""

    catalog: CatalogSummary
    largest_tools: tuple[ToolSizeEntry, ...]
    top_n: int
    token_estimate: TokenEstimateInfo = TokenEstimateInfo()
    preview: ExclusionPreview | None = None


def _reject_nonstandard_json_constant(token: str) -> NoReturn:
    raise McpCatalogReportError.nonstandard_json_constant(token)


def compact_json_bytes(value: Any) -> int:
    """Return the exact UTF-8 byte length of compact JSON without ASCII escaping."""

    encoded = json.dumps(
        value,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return len(encoded)


def estimate_tokens(utf8_bytes: int) -> int:
    """Estimate token count from UTF-8 bytes using ceil(utf8_bytes / 4)."""

    if utf8_bytes <= 0:
        return 0
    return (utf8_bytes + BYTES_PER_ESTIMATED_TOKEN - 1) // BYTES_PER_ESTIMATED_TOKEN


def parse_exclude_arguments(raw_values: Sequence[str] | None) -> tuple[str, ...]:
    """Parse repeatable and/or comma-separated CLI --exclude values without dropping duplicates."""

    if not raw_values:
        return ()
    parsed: list[str] = []
    for raw in raw_values:
        parts = [part.strip() for part in raw.split(",")]
        if not any(parts):
            raise McpCatalogReportError.invalid_exclude_name()
        for part in parts:
            if not part:
                raise McpCatalogReportError.invalid_exclude_name()
            parsed.append(part)
    return tuple(parsed)


def load_mcp_catalog_payload(path: Path | str) -> object:
    """Read and strictly decode a UTF-8 JSON MCP tools/list export without modifying it."""

    file_path = Path(path)
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise McpCatalogReportError.unreadable_file(file_path, f"invalid UTF-8 ({error.reason})") from None
    except OSError as error:
        reason = error.strerror or str(error)
        raise McpCatalogReportError.unreadable_file(file_path, reason) from None

    try:
        return json.loads(raw_text, parse_constant=_reject_nonstandard_json_constant)
    except json.JSONDecodeError as error:
        raise McpCatalogReportError.malformed_json(error.lineno, error.colno) from None


def _extract_raw_tools_list(payload: object) -> list[object]:
    if not isinstance(payload, dict):
        raise McpCatalogReportError.invalid_top_level()
    if payload.get("error") is not None:
        raise McpCatalogReportError.jsonrpc_error_response()
    result = payload.get("result")
    if not isinstance(result, dict):
        raise McpCatalogReportError.missing_or_invalid_result()
    next_cursor = result.get("nextCursor")
    if next_cursor is not None and next_cursor != "":
        raise McpCatalogReportError.incomplete_pagination()
    tools_value = result.get("tools")
    if not isinstance(tools_value, list):
        raise McpCatalogReportError.missing_or_invalid_tools()
    return cast("list[object]", tools_value)


def _extract_validated_tools(payload: object) -> list[dict[str, Any]]:
    tools_value = _extract_raw_tools_list(payload)
    validated: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    duplicate_names: set[str] = set()
    for index, entry in enumerate(tools_value):
        if not isinstance(entry, dict):
            raise McpCatalogReportError.invalid_tool_entry(index)
        tool_dict = cast("dict[str, Any]", entry)
        name = tool_dict.get("name")
        if not isinstance(name, str) or not name.strip():
            raise McpCatalogReportError.invalid_tool_name(index)
        if not isinstance(tool_dict.get("inputSchema"), dict):
            raise McpCatalogReportError.invalid_tool_input_schema(index)
        if name in seen_names:
            duplicate_names.add(name)
        seen_names.add(name)
        validated.append(tool_dict)

    if duplicate_names:
        raise McpCatalogReportError.duplicate_tool_names(sorted(duplicate_names))
    return validated


def _build_exclusion_preview(
    tools: Sequence[dict[str, Any]],
    before: CatalogSummary,
    exclude: Sequence[str],
) -> ExclusionPreview:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for name in exclude:
        if not isinstance(name, str) or not name.strip():
            raise McpCatalogReportError.invalid_exclude_name()
        if name in seen:
            duplicates.add(name)
        seen.add(name)

    catalog_names = {tool["name"] for tool in tools}
    removed_set = seen & catalog_names
    unknown = tuple(sorted(seen - catalog_names))
    removed = tuple(sorted(removed_set))
    retained_tools_defs = [tool for tool in tools if tool["name"] not in removed_set]
    retained = tuple(sorted(tool["name"] for tool in retained_tools_defs))

    after_bytes = compact_json_bytes(retained_tools_defs)
    after = CatalogSummary(
        total_tools=len(retained_tools_defs),
        total_utf8_bytes=after_bytes,
        estimated_tokens=estimate_tokens(after_bytes),
    )
    saved_bytes = before.total_utf8_bytes - after.total_utf8_bytes
    reduction_percent = (
        round((saved_bytes / before.total_utf8_bytes) * 100.0, 2) if before.total_utf8_bytes > 0 else 0.0
    )
    return ExclusionPreview(
        requested_exclusions=tuple(sorted(seen)),
        duplicate_exclusions=tuple(sorted(duplicates)),
        unknown_exclusions=unknown,
        removed_tools=removed,
        retained_tools=retained,
        before=before,
        after=after,
        saved_utf8_bytes=saved_bytes,
        reduction_percent=reduction_percent,
        saved_estimated_tokens=before.estimated_tokens - after.estimated_tokens,
    )


def analyze_mcp_catalog(
    payload: object,
    *,
    exclude: Sequence[str] = (),
    top_n: int = DEFAULT_TOP_N,
) -> McpCatalogReport:
    """Measure a complete MCP tools/list JSON payload and optionally preview tool exclusions."""

    if isinstance(top_n, bool) or top_n < 0:
        raise McpCatalogReportError.invalid_top_n()

    tools = _extract_validated_tools(payload)
    total_bytes = compact_json_bytes(tools)
    summary = CatalogSummary(
        total_tools=len(tools),
        total_utf8_bytes=total_bytes,
        estimated_tokens=estimate_tokens(total_bytes),
    )

    measured_tools = [
        ToolSizeEntry(
            name=tool["name"],
            utf8_bytes=tool_bytes,
            estimated_tokens=estimate_tokens(tool_bytes),
        )
        for tool in tools
        for tool_bytes in (compact_json_bytes(tool),)
    ]
    measured_tools.sort(key=lambda entry: (-entry.utf8_bytes, entry.name))
    largest_tools = tuple(measured_tools[:top_n])

    preview = _build_exclusion_preview(tools, summary, exclude) if exclude else None
    return McpCatalogReport(
        catalog=summary,
        largest_tools=largest_tools,
        top_n=top_n,
        preview=preview,
    )


def analyze_mcp_catalog_file(
    path: Path | str,
    *,
    exclude: Sequence[str] = (),
    top_n: int = DEFAULT_TOP_N,
) -> McpCatalogReport:
    """Load an MCP tools/list JSON export file from disk and return its offline report."""

    payload = load_mcp_catalog_payload(path)
    return analyze_mcp_catalog(payload, exclude=exclude, top_n=top_n)


def report_to_dict(report: McpCatalogReport) -> dict[str, Any]:
    """Convert an offline report into a JSON-serializable dictionary without source content."""

    preview_payload: dict[str, Any] | None = None
    if report.preview is not None:
        preview = report.preview
        preview_payload = {
            "requested_exclusions": list(preview.requested_exclusions),
            "duplicate_exclusions": list(preview.duplicate_exclusions),
            "unknown_exclusions": list(preview.unknown_exclusions),
            "removed_tools": list(preview.removed_tools),
            "retained_tools": list(preview.retained_tools),
            "before": {
                "total_tools": preview.before.total_tools,
                "total_utf8_bytes": preview.before.total_utf8_bytes,
                "estimated_tokens": preview.before.estimated_tokens,
            },
            "after": {
                "total_tools": preview.after.total_tools,
                "total_utf8_bytes": preview.after.total_utf8_bytes,
                "estimated_tokens": preview.after.estimated_tokens,
            },
            "delta": {
                "removed_tools": len(preview.removed_tools),
                "saved_utf8_bytes": preview.saved_utf8_bytes,
                "reduction_percent": preview.reduction_percent,
                "saved_estimated_tokens": preview.saved_estimated_tokens,
            },
        }

    return {
        "catalog": {
            "total_tools": report.catalog.total_tools,
            "total_utf8_bytes": report.catalog.total_utf8_bytes,
            "estimated_tokens": report.catalog.estimated_tokens,
        },
        "serialization": {
            "format": "compact_json_utf8",
            "separators": [",", ":"],
            "ensure_ascii": False,
        },
        "token_estimate": {
            "method": report.token_estimate.method,
            "bytes_per_token": report.token_estimate.bytes_per_token,
            "formula": report.token_estimate.formula,
            "is_estimate": report.token_estimate.is_estimate,
            "caveat": report.token_estimate.caveat,
        },
        "largest_tools": [
            {
                "name": entry.name,
                "utf8_bytes": entry.utf8_bytes,
                "estimated_tokens": entry.estimated_tokens,
            }
            for entry in report.largest_tools
        ],
        "preview": preview_payload,
    }


def format_report_json(report: McpCatalogReport) -> str:
    """Format an offline report as indented UTF-8 JSON."""

    return json.dumps(report_to_dict(report), indent=2, ensure_ascii=False)


def _format_name_list(names: Sequence[str]) -> str:
    return ", ".join(names) if names else "none"


def format_report_text(report: McpCatalogReport) -> str:
    """Format an offline report as human-readable text matching the JSON report."""

    lines = [
        "MCP Tool Catalog Size Report",
        f"Total tools: {report.catalog.total_tools}",
        f"Total compact JSON size: {report.catalog.total_utf8_bytes} UTF-8 bytes",
        (
            f"Estimated tokens: {report.catalog.estimated_tokens} "
            f"(estimate: {report.token_estimate.formula}, method={report.token_estimate.method})"
        ),
        f"Token estimate note: {report.token_estimate.caveat}",
        "",
    ]

    if report.largest_tools:
        lines.append(f"Largest {len(report.largest_tools)} tools (by compact UTF-8 JSON bytes):")
        for rank, entry in enumerate(report.largest_tools, start=1):
            lines.append(f"  {rank}. {entry.name}: {entry.utf8_bytes} bytes (~{entry.estimated_tokens} est. tokens)")
    else:
        lines.append("Largest tools: none")

    if report.preview is not None:
        preview = report.preview
        removed_count = len(preview.removed_tools)
        tool_word = "tool" if removed_count == 1 else "tools"
        lines.extend([
            "",
            "Exclusion Preview",
            (
                f"Before: {preview.before.total_tools} tools, "
                f"{preview.before.total_utf8_bytes} UTF-8 bytes "
                f"(~{preview.before.estimated_tokens} est. tokens)"
            ),
            (
                f"After: {preview.after.total_tools} tools, "
                f"{preview.after.total_utf8_bytes} UTF-8 bytes "
                f"(~{preview.after.estimated_tokens} est. tokens)"
            ),
            (
                f"Difference: -{removed_count} {tool_word}, "
                f"-{preview.saved_utf8_bytes} UTF-8 bytes "
                f"({preview.reduction_percent:.2f}% reduction, "
                f"~{preview.saved_estimated_tokens} est. tokens)"
            ),
            f"Removed tools ({removed_count}): {_format_name_list(preview.removed_tools)}",
            f"Retained tools ({len(preview.retained_tools)}): {_format_name_list(preview.retained_tools)}",
        ])
        if preview.unknown_exclusions:
            lines.append(
                f"Warning: unknown exclusion name(s) ({len(preview.unknown_exclusions)}): "
                f"{_format_name_list(preview.unknown_exclusions)}"
            )
        if preview.duplicate_exclusions:
            lines.append(
                f"Duplicate exclusion name(s) deduplicated ({len(preview.duplicate_exclusions)}): "
                f"{_format_name_list(preview.duplicate_exclusions)}"
            )

    return "\n".join(lines)


def resolve_output_format(
    output_format: OutputFormat | None,
    *,
    json_flag: bool,
) -> OutputFormat:
    """Resolve mutually consistent --format and --json flags."""

    if output_format == "text" and json_flag:
        raise McpCatalogReportError.conflicting_format_options()
    if output_format == "json" or json_flag:
        return "json"
    return "text"


def render_report(report: McpCatalogReport, output_format: OutputFormat) -> str:
    """Render a report in either human-readable text or JSON format."""

    if output_format == "json":
        return format_report_json(report)
    return format_report_text(report)


def write_utf8_line(text: str, *, stream: TextIO | None = None) -> None:
    """Write a complete UTF-8 line regardless of the target stream's default text encoding."""

    target = sys.stdout if stream is None else stream
    payload = f"{text}\n"
    buffer = getattr(target, "buffer", None)
    if buffer is not None:
        target.flush()
        buffer.write(payload.encode("utf-8"))
        buffer.flush()
        return
    target.write(payload)
    target.flush()


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m powercontext.mcp_catalog_report",
        description=(
            "Measure serialized compact UTF-8 size of an offline MCP tools/list JSON export "
            "and optionally preview excluding specific tool names."
        ),
    )
    parser.add_argument(
        "input_file",
        type=Path,
        help="Path to a complete MCP tools/list JSON response file containing result.tools.",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="NAME",
        help="Tool name to exclude in the preview. Repeat or separate multiple names with commas.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=("text", "json"),
        default=None,
        help="Output format (default: text).",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Shorthand for --format json.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the standalone offline MCP catalog size report CLI."""

    parser = _build_argument_parser()
    args = parser.parse_args(argv)
    try:
        resolved_format = resolve_output_format(args.output_format, json_flag=args.json_output)
        excludes = parse_exclude_arguments(args.exclude)
        report = analyze_mcp_catalog_file(args.input_file, exclude=excludes)
    except McpCatalogReportError as error:
        write_utf8_line(f"error: {error}", stream=sys.stderr)
        return 2
    write_utf8_line(render_report(report, resolved_format))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

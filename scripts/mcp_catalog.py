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

"""Export the local MCP tool catalog or measure a saved tools/list response offline."""

from __future__ import annotations

import argparse
import json
import math
import sys
import textwrap
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never

if TYPE_CHECKING:
    from mcp.types import Tool


@lru_cache(maxsize=2)
def server_mcp_tools(*, handoff_report_enabled: bool = True) -> tuple[Tool, ...]:
    """List the built-in catalog, including Handoff reporting by default."""

    # Only export needs the project environment. The report runs with the standard library alone.
    import asyncio

    from fastmcp import Client

    from powercontext.server.app import create_app
    from powercontext.server.mcp import create_mcp_server

    async def inspect() -> tuple[Tool, ...]:
        app = create_app(handoff_report_enabled=handoff_report_enabled)
        async with Client(create_mcp_server(app)) as client:
            return tuple(await client.list_tools())

    return asyncio.run(inspect())


def _export(handoff_report: bool) -> None:
    tools = server_mcp_tools(handoff_report_enabled=handoff_report)
    definitions = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    response = {"jsonrpc": "2.0", "id": 1, "result": {"tools": definitions}}
    sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))


def _invalid(message: str) -> Never:
    """Report a field or position without quoting any of the supplied values."""
    raise argparse.ArgumentTypeError(message)


def _finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        _invalid("Use finite JSON numbers in the catalog.")
    return number


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        _invalid("Duplicate JSON key. Export the catalog again with unique object keys.")
    return obj


def _check_schema(schema: Any, field: str) -> None:
    # Check the common structure without resolving references or assuming a particular schema dialect.
    if not isinstance(schema, dict):
        _invalid(f"{field} must be a JSON Schema object.")
    if "$schema" in schema and not isinstance(schema["$schema"], str):
        _invalid(f"{field}.$schema must be a string.")
    if "type" in schema:
        allowed = ("array", "boolean", "integer", "null", "number", "object", "string")
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not types or any(item not in allowed for item in types) or len(set(types)) != len(types):
            _invalid(f"{field}.type must be a JSON Schema type or a nonempty array of unique types.")
    properties = schema.get("properties", {})
    if not isinstance(properties, dict) or not all(isinstance(item, (dict, bool)) for item in properties.values()):
        _invalid(f"{field}.properties must map names to schemas.")
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
        _invalid(f"{field}.required must be an array of property names.")
    if len(set(required)) != len(required):
        _invalid(f"{field}.required must contain unique property names.")


def _check_icons(icons: Any, field: str) -> None:
    if not isinstance(icons, list):
        _invalid(f"{field} must be an array.")
    for index, icon in enumerate(icons):
        if not isinstance(icon, dict) or not isinstance(icon.get("src"), str):
            _invalid(f"{field}[{index}] must have a string src.")
        if "mimeType" in icon and not isinstance(icon.get("mimeType"), str):
            _invalid(f"{field}[{index}].mimeType must be a string.")
        if "theme" in icon and icon.get("theme") not in ("light", "dark"):
            _invalid(f"{field}[{index}].theme must be light or dark.")
        sizes = icon.get("sizes", [])
        if not isinstance(sizes, list) or not all(isinstance(size, str) for size in sizes):
            _invalid(f"{field}[{index}].sizes must be an array of strings.")


def _check_metadata(tool: dict[str, Any], field: str) -> None:
    for key, expected, kind in (
        ("title", str, "a string"),
        ("description", str, "a string"),
        ("annotations", dict, "an object"),
        ("execution", dict, "an object"),
        ("_meta", dict, "an object"),
    ):
        if key in tool and not isinstance(tool[key], expected):
            _invalid(f"{field}.{key} must be {kind}.")
    annotations = tool.get("annotations", {})
    if "title" in annotations and not isinstance(annotations["title"], str):
        _invalid(f"{field}.annotations.title must be a string.")
    for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
        if key in annotations and not isinstance(annotations[key], bool):
            _invalid(f"{field}.annotations.{key} must be a boolean.")
    execution = tool.get("execution", {})
    if "taskSupport" in execution and execution["taskSupport"] not in ("forbidden", "optional", "required"):
        _invalid(f"{field}.execution.taskSupport must be forbidden, optional or required.")
    if "icons" in tool:
        _check_icons(tool["icons"], f"{field}.icons")


def _validate_tool(tool: Any, index: int) -> str:
    field = f"result.tools[{index}]"
    if not isinstance(tool, dict):
        _invalid(f"{field} must be a tool object.")
    name = tool.get("name")
    if not isinstance(name, str) or not name.strip():
        _invalid(f"{field}.name must be a nonempty string.")
    _check_schema(tool.get("inputSchema"), f"{field}.inputSchema")
    if tool["inputSchema"].get("type") != "object":
        _invalid(f"{field}.inputSchema must describe an object.")
    # Only tool arguments require an object root. An output schema can describe any JSON value.
    if "outputSchema" in tool:
        _check_schema(tool["outputSchema"], f"{field}.outputSchema")
    _check_metadata(tool, field)
    return name


def _read_response(source: str) -> dict[str, Any]:
    try:
        raw = sys.stdin.buffer.read() if source == "-" else Path(source).read_bytes()
        response = json.loads(
            raw.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_finite_number,
            parse_float=_finite_number,
        )
    except OSError as exc:
        message = f"Cannot read the catalog file ({exc.strerror})."
        raise argparse.ArgumentTypeError(message) from None
    except json.JSONDecodeError as exc:
        message = f"Invalid JSON at line {exc.lineno}, column {exc.colno}. Supply one complete tools/list response."
        raise argparse.ArgumentTypeError(message) from None
    except (ValueError, RecursionError):
        message = "Supply valid UTF-8 JSON within Python's size and nesting limits."
        raise argparse.ArgumentTypeError(message) from None
    if not isinstance(response, dict) or {"error", "method", "params"}.intersection(response):
        _invalid("Supply a successful tools/list response with result.tools.")
    if response.get("jsonrpc", "2.0") != "2.0":
        _invalid("Supply a successful JSON-RPC 2.0 tools/list response with result.tools.")
    if "id" in response and type(response["id"]) not in (int, float, str):
        _invalid("The JSON-RPC response id must be a number or string.")
    return response


def _read_tools(source: str) -> list[dict[str, Any]]:
    result = _read_response(source).get("result")
    if isinstance(result, dict) and result.get("resultType", "complete") != "complete":
        _invalid("Expected result.resultType to be complete. Finish the tools/list request before exporting.")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        _invalid("Expected a result.tools array in the tools/list response.")
    if "_meta" in result and not isinstance(result["_meta"], dict):
        _invalid("Expected an object at result._meta.")
    if result.get("nextCursor") is not None:
        _invalid("Incomplete export. Follow result.nextCursor and combine all pages before reporting.")

    positions: dict[str, int] = {}
    for index, tool in enumerate(result["tools"]):
        name = _validate_tool(tool, index)
        if name in positions:
            _invalid(f"Duplicate tool name in result.tools[{positions[name]}] and result.tools[{index}].")
        positions[name] = index
    return result["tools"]


def _size(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))


@dataclass(frozen=True)
class _Measurement:
    count: int
    utf8_bytes: int
    estimated_tokens: int

    @classmethod
    def measure(cls, tools: list[dict[str, Any]]) -> _Measurement:
        size = _size(tools)
        return cls(len(tools), size, (size + 3) // 4)


@dataclass(frozen=True)
class _ToolSize:
    name: str
    utf8_bytes: int
    input_schema_bytes: int
    output_schema_bytes: int
    other_bytes: int
    cumulative_percent: float


def _largest_tools(tools: list[dict[str, Any]], total: int) -> list[_ToolSize]:
    sizes = {tool["name"]: _size(tool) for tool in tools}
    ranked = sorted(tools, key=lambda tool: (-sizes[tool["name"]], tool["name"]))
    largest = []
    cumulative = 0
    for tool in ranked[:10]:
        size = sizes[tool["name"]]
        cumulative += size
        inputs = _size(tool["inputSchema"])
        outputs = _size(tool["outputSchema"]) if "outputSchema" in tool else 0
        largest.append(
            _ToolSize(
                name=tool["name"],
                utf8_bytes=size,
                input_schema_bytes=inputs,
                output_schema_bytes=outputs,
                other_bytes=size - inputs - outputs,
                cumulative_percent=round(100 * cumulative / total, 2),
            )
        )
    return largest


@dataclass(frozen=True)
class _Report:
    original: _Measurement
    preview: _Measurement
    bytes_removed: int
    reduction_percent: float
    largest_tools: list[_ToolSize]
    removed_count: int
    removed: list[str]
    retained: list[str]
    unknown_exclusions: list[str]
    estimate_method: str = (
        "Token estimates assume 4 UTF-8 bytes per token, rounded up. Host loading, formatting and tokenization "
        "affect actual context usage. These estimates cannot measure model usage or billing savings."
    )

    def text(self) -> str:
        lines = ["                 Tools    UTF-8 bytes    Estimated tokens"]
        for label, size in (("Original", self.original), ("Preview", self.preview)):
            lines.append(f"{label:<14}{size.count:>8}{size.utf8_bytes:>15}{size.estimated_tokens:>20}")
        lines.append(f"Reduction   {self.bytes_removed} bytes ({self.reduction_percent:.4f}%)")
        if self.unknown_exclusions:
            lines.append(f"Unknown exclusions  {self.unknown_exclusions!r}")
        if self.largest_tools:
            lines.extend([
                "",
                "Largest original definitions (UTF-8 bytes, cumulative share of the original array)",
                "     Total   Input schema  Output schema     Other   Cumulative  Preview  Name",
            ])
        for tool in self.largest_tools:
            action = "remove" if tool.name in self.removed else "keep"
            lines.append(
                f"{tool.utf8_bytes:>10}{tool.input_schema_bytes:>15}{tool.output_schema_bytes:>15}"
                f"{tool.other_bytes:>10}{tool.cumulative_percent:>12.2f}%  {action:<7}  {tool.name!r}"
            )
        for label, names in (("Removed", self.removed), ("Retained", self.retained)):
            lines.append(f"\n{label} ({len(names)})")
            lines.append(textwrap.fill(repr(names), width=96, break_long_words=False, break_on_hyphens=False))
        lines.extend(["", textwrap.fill(self.estimate_method, width=96)])
        return "\n".join(lines)


def _report(tools: list[dict[str, Any]], exclusions: set[str]) -> _Report:
    """Measure the original array and an exclusion preview, including each array's own delimiters."""
    kept = [tool for tool in tools if tool["name"] not in exclusions]
    removed = [tool["name"] for tool in tools if tool["name"] in exclusions]
    original = _Measurement.measure(tools)
    preview = _Measurement.measure(kept) if removed else original
    difference = original.utf8_bytes - preview.utf8_bytes
    return _Report(
        original=original,
        preview=preview,
        bytes_removed=difference,
        reduction_percent=round(100 * difference / original.utf8_bytes, 4),
        largest_tools=_largest_tools(tools, original.utf8_bytes),
        removed_count=len(removed),
        removed=removed,
        retained=[tool["name"] for tool in kept],
        unknown_exclusions=sorted(exclusions.difference(removed)),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser(
        "export",
        help="export the local Server catalog",
        description="Write full tool definitions to stdout. Run in the project environment and keep the export private.",
    )
    export.add_argument(
        "--handoff-report",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="include get_handoff_report (enabled by default, as on a stock Server)",
    )
    report = commands.add_parser(
        "report",
        help="measure a complete export offline",
        description="Preview exclusions without calling tools or changing the catalog. Repeat --exclude for exact names.",
    )
    report.add_argument("catalog", type=_read_tools, help="tools/list JSON file or - for standard input")
    report.add_argument("--exclude", action="append", default=[], metavar="NAME", help="omit this tool in the preview")
    report.add_argument("--json", action="store_true", help="print machine-readable JSON")
    args = parser.parse_args()
    if args.command == "export":
        _export(args.handoff_report)
        return

    try:
        data = _report(args.catalog, set(args.exclude))
    except (ValueError, RecursionError):
        report.error("Use valid Unicode, finite JSON numbers and supported nesting in tool definitions.")
    output = json.dumps(asdict(data), ensure_ascii=False, indent=2) if args.json else data.text()
    sys.stdout.buffer.write((output + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()

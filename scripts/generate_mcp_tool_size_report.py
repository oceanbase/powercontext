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

"""Measure a saved MCP tools/list response offline and preview excluding tools by name.

The report reads one file, uses only the standard library and prints tool names, measurements and
diagnostics. It never prints descriptions, schemas or other definition content.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import textwrap
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NoReturn

REPORT_FORMAT = "powercontext.mcp-tool-size-report.v1"
LARGEST_LIMIT = 10
BYTES_PER_TOKEN = 4
SERIALIZATION = "UTF-8 bytes of compact JSON: no whitespace between tokens, non-ASCII characters unescaped"
TOKEN_METHOD = f"ceil(UTF-8 bytes / {BYTES_PER_TOKEN})"
TOKEN_ASSUMPTIONS = (
    f"One token per {BYTES_PER_TOKEN} UTF-8 bytes on average; real tokenizers differ by model and content.",
    "Non-ASCII text uses more bytes per character, so the ratio can over- or underestimate its tokens.",
    "Only the tools array is counted; host wrapping, instructions and tools from other servers are not.",
)
CONTEXT_NOTE = (
    "Actual context usage depends on how the host loads, formats and tokenizes tool definitions, including "
    "whether it defers or filters tools. These figures are offline estimates, not measured model usage or billing."
)
JSON_SCHEMA_TYPES = frozenset({"array", "boolean", "integer", "null", "number", "object", "string"})
TASK_SUPPORT = frozenset({"forbidden", "optional", "required"})


class CatalogError(Exception):
    """The input cannot be measured; the message says how to fix it without quoting the input."""


def _reject(message: str) -> NoReturn:
    raise CatalogError(message)


def _reject_constant(value: str) -> NoReturn:
    _reject(f"the file contains {value}, which is not valid JSON; export the catalog again")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        _reject("a JSON object repeats a key, so its size is ambiguous; export the catalog again")
    return result


def _compact(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _read_document(path: Path) -> object:
    try:
        raw = path.read_bytes()
    except OSError as error:
        _reject(f"cannot read {path}: {error.strerror or error}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        _reject("the file is not UTF-8 text; save the tools/list response as UTF-8 JSON")
    try:
        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except json.JSONDecodeError as error:
        _reject(
            f"the file is not valid JSON (line {error.lineno}, column {error.colno}); "
            "save the complete JSON-RPC response to tools/list"
        )
    except ValueError:
        # Python limits the digits it converts to an integer.
        _reject("the file contains a number that is too long to measure; export the catalog again")
    except RecursionError:
        _reject("the JSON nesting is too deep to measure")


def _tools_array(document: object) -> list[Any]:
    if not isinstance(document, dict):
        _reject('expected a JSON object such as {"jsonrpc":"2.0","id":1,"result":{"tools":[...]}}')
    if document.get("error") is not None:
        _reject("the file holds a JSON-RPC error response; fix the request and export tools/list again")
    result = document.get("result")
    if not isinstance(result, dict):
        _reject('missing "result" object; save the whole tools/list response, not only the tools array')
    tools = result.get("tools")
    if not isinstance(tools, list):
        _reject('missing "result.tools" array; save a successful tools/list response')
    if result.get("resultType", "complete") != "complete":
        _reject('result.resultType is not "complete"; finish the request and save the complete tools/list response')
    # Any non-null cursor marks a partial page: MCP allows an empty string as a cursor.
    if result.get("nextCursor") is not None:
        _reject(
            "result.nextCursor is set, so this is one page of a paginated catalog; request every page with "
            "params.cursor, merge their tools into one result.tools array and remove nextCursor"
        )
    return tools


Check = Callable[[Any, str], None]


def _malformed(where: str, expected: str) -> NoReturn:
    _reject(f"{where} must be {expected}; fix the server's tool definition and export the catalog again")


def _expect(kind: type, expected: str) -> Check:
    def check(value: Any, where: str) -> None:
        if not isinstance(value, kind):
            _malformed(where, expected)

    return check


_check_string = _expect(str, "a string")
_check_boolean = _expect(bool, "a boolean")
_check_object = _expect(dict, "a JSON object")


def _check_string_array(value: Any, where: str) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        _malformed(where, "an array of strings")


def _check_fields(value: Any, where: str, checks: Mapping[str, Check]) -> None:
    """Check the known fields that are present; MCP allows additional ones."""
    _check_object(value, where)
    for field, check in checks.items():
        if field in value:
            check(value[field], f"{where}.{field}")


def _check_properties(value: Any, where: str) -> None:
    _check_object(value, where)
    # JSON Schema 2020-12 also allows true and false as schemas.
    if not all(isinstance(schema, dict | bool) for schema in value.values()):
        _malformed(where, "an object whose values are all JSON Schemas")


def _check_schema_type(value: Any, where: str) -> None:
    names = value if isinstance(value, list) else [value]
    if not names or not all(isinstance(name, str) and name in JSON_SCHEMA_TYPES for name in names):
        _malformed(where, "a JSON Schema type name or a non-empty array of them")


SCHEMA_CHECKS: Mapping[str, Check] = {
    "$schema": _check_string,
    "properties": _check_properties,
    "required": _check_string_array,
}


def _check_input_schema(value: Any, where: str) -> None:
    _check_object(value, where)
    # Tool arguments are always a JSON object, so MCP requires this exact type at the root.
    if value.get("type") != "object":
        _malformed(f"{where}.type", 'the string "object"')
    _check_fields(value, where, SCHEMA_CHECKS)


def _check_output_schema(value: Any, where: str) -> None:
    # MCP 2026-07-28 allows any root type here; earlier versions allowed only "object".
    _check_fields(value, where, {"type": _check_schema_type, **SCHEMA_CHECKS})


def _check_annotations(value: Any, where: str) -> None:
    hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
    _check_fields(value, where, {"title": _check_string, **dict.fromkeys(hints, _check_boolean)})


def _check_icons(value: Any, where: str) -> None:
    if not isinstance(value, list):
        _malformed(where, "an array")
    for index, icon in enumerate(value):
        if not isinstance(icon, dict):
            _malformed(f"{where}[{index}]", "a JSON object")
        _check_string(icon.get("src"), f"{where}[{index}].src")
        optional: dict[str, Check] = {"mimeType": _check_string, "sizes": _check_string_array, "theme": _check_string}
        _check_fields(icon, f"{where}[{index}]", optional)


def _check_task_support(value: Any, where: str) -> None:
    if not isinstance(value, str) or value not in TASK_SUPPORT:
        _malformed(where, '"forbidden", "optional" or "required"')


def _check_execution(value: Any, where: str) -> None:
    _check_fields(value, where, {"taskSupport": _check_task_support})


TOOL_CHECKS: Mapping[str, Check] = {
    "title": _check_string,
    "description": _check_string,
    "outputSchema": _check_output_schema,
    "annotations": _check_annotations,
    "icons": _check_icons,
    "execution": _check_execution,
    "_meta": _check_object,
}


def _check_tool(tool: Any, index: int, seen: dict[str, int]) -> None:
    """Reject a definition that no MCP version allows, naming its index and field but not its content."""
    where = f"result.tools[{index}]"
    if not isinstance(tool, dict):
        _malformed(where, "a JSON object")
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        _malformed(f"{where}.name", "a non-empty string")
    if name in seen:
        _reject(
            f"{where}.name repeats the name of result.tools[{seen[name]}]; "
            "a host cannot load both, so export a catalog with unique names"
        )
    seen[name] = index
    _check_input_schema(tool.get("inputSchema"), f"{where}.inputSchema")
    _check_fields(tool, where, TOOL_CHECKS)
    for field, value in tool.items():
        _check_measurable(field, value, where)


def _check_measurable(field: str, value: object, where: str) -> None:
    # A field MCP does not define is content, so only its tool is named.
    label = f"{where}.{field}" if field in {"name", "inputSchema", *TOOL_CHECKS} else where
    try:
        _compact({field: value})
    except UnicodeEncodeError:
        _reject(f"{label} contains an unpaired surrogate escape that cannot be encoded as UTF-8")
    except ValueError:
        _reject(f"{label} contains a number outside the range that can be measured")
    except RecursionError:
        _reject(f"{label} is nested too deeply to measure")


def load_tools(path: Path) -> list[dict[str, Any]]:
    """Return the complete, validated ``result.tools`` array from a saved tools/list response."""
    tools = _tools_array(_read_document(path))
    seen: dict[str, int] = {}
    for index, tool in enumerate(tools):
        _check_tool(tool, index, seen)
    return tools


def _percent(part: int, whole: int) -> float:
    return round(part * 100 / whole, 2) if whole else 0.0


def _tokens(size: int) -> int:
    return math.ceil(size / BYTES_PER_TOKEN)


def build_report(tools: list[dict[str, Any]], exclusions: list[str]) -> dict[str, Any]:
    """Measure the catalog and the copy that remains after removing ``exclusions`` by exact name."""
    sizes = {tool["name"]: len(_compact(tool)) for tool in tools}
    total = len(_compact(tools))
    largest = sorted(sizes, key=lambda name: (-sizes[name], name))[:LARGEST_LIMIT]

    requested = list(dict.fromkeys(exclusions))
    repeated = sorted(name for name, count in Counter(exclusions).items() if count > 1)
    excluded = set(requested)
    retained_tools = [tool for tool in tools if tool["name"] not in excluded]
    retained_size = len(_compact(retained_tools))
    return {
        "format": REPORT_FORMAT,
        "serialization": SERIALIZATION,
        "catalog": {
            "tool_count": len(tools),
            "array_bytes": total,
            "estimated_tokens": _tokens(total),
        },
        "largest_tools": [
            {"rank": rank, "name": name, "bytes": sizes[name], "share_percent": _percent(sizes[name], total)}
            for rank, name in enumerate(largest, start=1)
        ],
        "preview": {
            "requested_exclusions": requested,
            "repeated_exclusions": repeated,
            "unknown_exclusions": [name for name in requested if name not in sizes],
            "removed": [tool["name"] for tool in tools if tool["name"] in excluded],
            "retained": [tool["name"] for tool in retained_tools],
            "before": {"tool_count": len(tools), "array_bytes": total, "estimated_tokens": _tokens(total)},
            "after": {
                "tool_count": len(retained_tools),
                "array_bytes": retained_size,
                "estimated_tokens": _tokens(retained_size),
            },
            "bytes_removed": total - retained_size,
            "reduction_percent": _percent(total - retained_size, total),
        },
        "token_estimate": {
            "label": "Estimated tokens (heuristic, not measured)",
            "method": TOKEN_METHOD,
            "assumptions": list(TOKEN_ASSUMPTIONS),
        },
        "note": CONTEXT_NOTE,
    }


def _display(name: str) -> str:
    """Show a plain name as-is and quote one that could disturb a terminal or a list."""
    if name.isprintable() and not any(char.isspace() or char in ',"' for char in name):
        return name
    return json.dumps(name, ensure_ascii=False)


def _names(label: str, names: list[str]) -> list[str]:
    text = ", ".join(_display(name) for name in names) if names else "(none)"
    return textwrap.wrap(
        f"  {label}: {text}", width=100, subsequent_indent="    ", break_long_words=False, break_on_hyphens=False
    )


def render_text(report: dict[str, Any]) -> str:
    """Render every measurement in ``report`` for a terminal."""
    catalog, preview, estimate = report["catalog"], report["preview"], report["token_estimate"]
    before, after = preview["before"], preview["after"]
    lines = [
        "MCP tool catalog size report",
        f"Serialization: {report['serialization']}",
        "",
        "Catalog",
        f"  Tools: {catalog['tool_count']}",
        f"  Tools array: {catalog['array_bytes']} bytes",
        f"  {estimate['label']}: {catalog['estimated_tokens']}",
        "",
        f"Largest tool definitions (top {LARGEST_LIMIT}, ties by name)",
    ]
    if report["largest_tools"]:
        lines.extend(
            f"  {entry['rank']:>2}. {entry['bytes']:>8} bytes  {entry['share_percent']:>6.2f}%  {_display(entry['name'])}"
            for entry in report["largest_tools"]
        )
    else:
        lines.append("  (catalog is empty)")
    lines.extend([
        "",
        "Exclusion preview (computed on a copy; the input file is unchanged)",
        *_names("Requested exclusions", preview["requested_exclusions"]),
        *_names("Repeated exclusions (counted once)", preview["repeated_exclusions"]),
        *_names("Unknown exclusions (not in catalog)", preview["unknown_exclusions"]),
        *_names(f"Removed ({len(preview['removed'])})", preview["removed"]),
        *_names(f"Retained ({len(preview['retained'])})", preview["retained"]),
        f"  Tools: {before['tool_count']} -> {after['tool_count']}",
        f"  Tools array: {before['array_bytes']} -> {after['array_bytes']} bytes",
        f"  Bytes removed: {preview['bytes_removed']} ({preview['reduction_percent']:.2f}% reduction)",
        f"  {estimate['label']}: {before['estimated_tokens']} -> {after['estimated_tokens']}",
        "",
        f"Token estimate method: {estimate['method']}",
        *(f"  - {assumption}" for assumption in estimate["assumptions"]),
        f"Note: {report['note']}",
    ])
    return "\n".join(lines) + "\n"


def _read_exclusion_file(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        _reject(f"cannot read exclusion file {path}: {error.strerror or error}")
    except UnicodeDecodeError:
        _reject(f"exclusion file {path} is not UTF-8 text")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure a saved MCP tools/list response and preview excluding tools by name, offline."
    )
    parser.add_argument("catalog", type=Path, help="file holding a complete JSON-RPC tools/list response")
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="NAME", help="exact tool name to exclude; repeatable"
    )
    parser.add_argument(
        "--exclude-file",
        type=Path,
        metavar="PATH",
        help="UTF-8 file with one tool name per line; blank lines and lines starting with # are skipped",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text", help="output format (default: text)")
    args = parser.parse_args(argv)

    try:
        exclusions = list(args.exclude)
        if args.exclude_file is not None:
            exclusions.extend(_read_exclusion_file(args.exclude_file))
        report = build_report(load_tools(args.catalog), exclusions)
    except CatalogError as error:
        sys.stderr.buffer.write(f"error: {error}\n".encode("utf-8", "backslashreplace"))
        sys.stderr.flush()
        return 2

    output = json.dumps(report, ensure_ascii=False, indent=2) + "\n" if args.format == "json" else render_text(report)
    sys.stdout.buffer.write(output.encode("utf-8"))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

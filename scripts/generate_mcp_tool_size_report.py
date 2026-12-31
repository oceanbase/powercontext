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
    if result.get("nextCursor"):
        _reject(
            "result.nextCursor is set, so this is one page of a paginated catalog; request every page with "
            "params.cursor, merge their tools into one result.tools array and remove nextCursor"
        )
    return tools


def _check_tool(tool: object, index: int, seen: dict[str, int]) -> None:
    if not isinstance(tool, dict):
        _reject(f"result.tools[{index}] is not a JSON object")
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        _reject(f"result.tools[{index}] needs a non-empty string name")
    if name in seen:
        _reject(
            f"duplicate tool name {_display(name)} at result.tools[{seen[name]}] and result.tools[{index}]; "
            "a host cannot load both, so export a catalog with unique names"
        )
    seen[name] = index
    if not isinstance(tool.get("inputSchema"), dict):
        _reject(f"tool {_display(name)} at result.tools[{index}] needs an inputSchema object")
    try:
        _compact(tool)
    except UnicodeEncodeError:
        _reject(f"tool {_display(name)} contains an unpaired surrogate escape that cannot be encoded as UTF-8")
    except ValueError:
        _reject(f"tool {_display(name)} contains a number outside the range that can be measured")
    except RecursionError:
        _reject(f"tool {_display(name)} is nested too deeply to measure")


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

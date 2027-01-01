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

"""Measure a complete MCP tools/list export offline and preview excluding tools by name."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ESTIMATE = (
    "Token estimates assume four UTF-8 bytes per token, rounded up. "
    "Actual usage depends on host loading, formatting and tokenization."
)
OPTIONAL_TOOL_FIELDS = (
    ("outputSchema", dict, "a JSON object"),
    ("annotations", dict, "a JSON object"),
    ("execution", dict, "a JSON object"),
    ("_meta", dict, "a JSON object"),
    ("icons", list, "an array"),
    ("title", str, "a string"),
    ("description", str, "a string"),
)


def _reject_constant(value: str) -> None:
    raise ValueError


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _read_catalog(path: Path, parser: argparse.ArgumentParser) -> list[dict[str, Any]]:
    try:
        response = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields, parse_constant=_reject_constant
        )
    except OSError:
        parser.error("cannot read the catalog file")
    except (ValueError, RecursionError):
        parser.error("provide valid UTF-8 JSON with unique object keys")
    result = response.get("result") if isinstance(response, dict) and "error" not in response else None
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        parser.error("expected a tools/list response with a result.tools array")
    if result.get("nextCursor") is not None:
        parser.error("result.nextCursor indicates more pages. Combine all pages before reporting")
    tools = result["tools"]
    _validate_tools(tools, parser)
    return tools


def _validate_tools(tools: list[Any], parser: argparse.ArgumentParser) -> None:
    names: set[str] = set()
    for index, tool in enumerate(tools):
        name = tool.get("name") if isinstance(tool, dict) else None
        if not isinstance(name, str) or not name.strip():
            parser.error(f"result.tools[{index}] needs a nonempty string name")
        if name in names:
            parser.error(f"duplicate tool name at result.tools[{index}]")
        names.add(name)
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            parser.error(f"result.tools[{index}] needs an object inputSchema")
        for field, expected_type, label in OPTIONAL_TOOL_FIELDS:
            if field in tool and not isinstance(tool[field], expected_type):
                parser.error(f"result.tools[{index}].{field} must be {label}")


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


def report(tools: list[dict[str, Any]], exclude: set[str]) -> dict[str, Any]:
    sizes = {tool["name"]: _size(tool) for tool in tools}
    retained = [tool for tool in tools if tool["name"] not in exclude]
    before = _size(tools)
    after = _size(retained)
    largest = sorted(sizes, key=lambda name: (-sizes[name], name))[:10]
    return {
        "tool_count": len(tools),
        "bytes": before,
        "estimated_tokens": (before + 3) // 4,
        "largest": [{"name": name, "bytes": sizes[name]} for name in largest],
        "removed": [name for name in sizes if name in exclude],
        "removed_count": len(tools) - len(retained),
        "retained": [tool["name"] for tool in retained],
        "retained_count": len(retained),
        "retained_bytes": after,
        "retained_estimated_tokens": (after + 3) // 4,
        "bytes_saved": before - after,
        "reduction_percent": round((before - after) * 100 / before, 2),
        "unknown_exclusions": sorted(exclude - sizes.keys()),
        "estimate_method": ESTIMATE,
    }


def _text(data: dict[str, Any]) -> str:
    lines = [
        f"Catalog  {data['tool_count']} tools, {data['bytes']} bytes, ~{data['estimated_tokens']} tokens",
        "Largest definitions (UTF-8 bytes)",
    ]
    for entry in data["largest"]:
        lines.append(f"  {entry['bytes']:>8}  {json.dumps(entry['name'], ensure_ascii=False)}")
    lines.extend([
        f"Removed ({data['removed_count']})  {json.dumps(data['removed'], ensure_ascii=False)}",
        f"Retained ({data['retained_count']})  {json.dumps(data['retained'], ensure_ascii=False)}",
        f"Unknown exclusions  {json.dumps(data['unknown_exclusions'], ensure_ascii=False)}",
        f"Preview  {data['retained_bytes']} bytes, ~{data['retained_estimated_tokens']} tokens",
        f"Reduction  {data['bytes_saved']} bytes ({data['reduction_percent']:.2f}%)",
        data["estimate_method"],
    ])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path, help="complete tools/list JSON file")
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="NAME", help="repeat for each exact tool name"
    )
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args()
    try:
        data = report(_read_catalog(args.catalog, parser), set(args.exclude))
    except (ValueError, RecursionError):
        parser.error("tool definitions require valid UTF-8, finite JSON numbers and supported nesting depth")
    output = json.dumps(data, ensure_ascii=False, indent=2) if args.json else _text(data)
    sys.stdout.buffer.write((output + "\n").encode("utf-8"))


if __name__ == "__main__":
    main()

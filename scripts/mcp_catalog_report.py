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

"""Measure a saved MCP tools/list response offline. No Server or MCP SDK required."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

ESTIMATE = (
    "Token estimate: compact UTF-8 bytes divided by four, rounded up. "
    "Actual context depends on host loading, formatting and tokenization. "
    "This does not measure model usage or billing."
)


class CatalogError(ValueError):
    """A safe diagnostic that never interpolates input values."""


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        msg = "Duplicate JSON keys. Export an unambiguous tools/list response."
        raise CatalogError(msg)
    return obj


def _reject_constant(_value: str) -> None:
    msg = "Invalid JSON number. Use finite numbers in the tools/list response."
    raise CatalogError(msg)


def _read_tools(path: Path) -> list[dict[str, Any]]:
    data = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields, parse_constant=_reject_constant
    )
    if not isinstance(data, dict) or "error" in data or not isinstance(data.get("result"), dict):
        msg = "Expected a successful tools/list response containing result.tools."
        raise CatalogError(msg)
    result = data["result"]
    if result.get("nextCursor") is not None:
        msg = "Incomplete catalog. Follow nextCursor and combine all pages into one result.tools array."
        raise CatalogError(msg)
    tools = result.get("tools")
    if not isinstance(tools, list):
        msg = "Expected result.tools to be an array."
        raise CatalogError(msg)
    seen: set[str] = set()
    for index, tool in enumerate(tools):
        if not isinstance(tool, dict):
            msg = f"Expected a tool object with a name at result.tools[{index}]."
            raise CatalogError(msg)
        name = tool.get("name")
        if not isinstance(name, str) or not name.strip() or not name.isprintable():
            msg = f"Expected a nonempty printable tool name at result.tools[{index}]."
            raise CatalogError(msg)
        if name in seen:
            msg = f"Duplicate tool name at result.tools[{index}]. Check for overlapping pages."
            raise CatalogError(msg)
        seen.add(name)
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            msg = f"Expected an object inputSchema at result.tools[{index}]."
            raise CatalogError(msg)
        if not isinstance(tool.get("description", ""), str):
            msg = f"Expected a string description at result.tools[{index}]."
            raise CatalogError(msg)
    return tools


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _measure(tools: list[dict[str, Any]]) -> dict[str, int]:
    size = _size(tools)
    return {"count": len(tools), "bytes": size, "estimated_tokens": (size + 3) // 4}


def catalog_report(path: Path, exclude: set[str]) -> dict[str, Any]:
    """Report a counterfactual catalog without modifying the export or registration."""
    tools = _read_tools(path)
    retained = [tool for tool in tools if tool["name"] not in exclude]
    names = {tool["name"] for tool in tools}
    largest = sorted(
        ({"name": tool["name"], "bytes": _size(tool)} for tool in tools),
        key=lambda entry: (-entry["bytes"], entry["name"]),
    )
    before, after = _measure(tools), _measure(retained)
    difference = before["bytes"] - after["bytes"]
    return {
        "before": before,
        "after": after,
        "largest": largest[:10],
        "removed": sorted(names & exclude),
        "retained": [tool["name"] for tool in retained],
        "unknown": sorted(exclude - names),
        "bytes_removed": difference,
        "reduction_percent": round(100 * difference / before["bytes"], 2),
        "method": ESTIMATE,
    }


def _print_report(report: dict[str, Any]) -> None:
    for key in ("before", "after"):
        row = report[key]
        print(f"{key.title()}: {row['count']} tools, {row['bytes']} bytes, ~{row['estimated_tokens']} tokens")
    print(f"Reduction: {report['bytes_removed']} bytes ({report['reduction_percent']:.2f}%)")
    for key in ("removed", "retained", "unknown"):
        print(f"{key.title()} ({len(report[key])}): {json.dumps(report[key], ensure_ascii=False)}")
    print("Largest definitions before exclusions (UTF-8 bytes):")
    for item in report["largest"]:
        print(f"  {item['bytes']:>8}  {item['name']}")
    print(report["method"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="NAME", help="Preview omitting a tool. Repeat for more."
    )
    parser.add_argument("--json", action="store_true", help="Print a machine-readable report.")
    args = parser.parse_args()
    try:
        report = catalog_report(args.catalog, set(args.exclude))
    except CatalogError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("Cannot read catalog. Check the file path and permissions.")
    except (ValueError, RecursionError):
        parser.error("Invalid catalog. Supply a complete UTF-8 JSON response with finite numbers.")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)


if __name__ == "__main__":
    main()

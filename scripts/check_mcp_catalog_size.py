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

"""Measure a saved MCP tools/list response and preview exclusions offline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Never

ESTIMATE_METHOD = (
    "Token estimate: one token per four UTF-8 bytes, rounded up. "
    "Actual context usage depends on host loading, formatting and tokenization. "
    "This does not measure model usage or billing."
)


class CatalogError(ValueError):
    """An actionable diagnostic safe to print without any catalog contents."""


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        message = "Duplicate JSON key. Export the catalog again with unique object keys."
        raise CatalogError(message)
    return fields


def _reject_constant(value: str) -> Never:
    message = f"Invalid JSON constant {value}. Use finite numbers only."
    raise CatalogError(message)


def _read_tools(data: bytes) -> list[dict[str, Any]]:
    response = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
    result = response.get("result") if isinstance(response, dict) else None
    if not isinstance(result, dict) or "error" in response or not isinstance(result.get("tools"), list):
        message = "Expected a successful tools/list response with a result.tools array."
        raise CatalogError(message)
    if result.get("nextCursor") is not None:
        message = "Incomplete export (result.nextCursor). Fetch all pages and combine their tools into one array."
        raise CatalogError(message)

    seen: set[str] = set()
    for index, tool in enumerate(result["tools"]):
        name = tool.get("name") if isinstance(tool, dict) else None
        if not isinstance(name, str) or not name.strip():
            message = f"Expected a non-empty string at result.tools[{index}].name."
            raise CatalogError(message)
        if name in seen:
            message = f"Duplicate tool name at result.tools[{index}]. Check for overlapping pages."
            raise CatalogError(message)
        seen.add(name)
        for field, kind in (("description", str), ("inputSchema", dict), ("outputSchema", dict)):
            if field in tool and not isinstance(tool[field], kind):
                message = f"Invalid result.tools[{index}].{field}. Check the tool definition."
                raise CatalogError(message)
    return result["tools"]


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def measure_catalog(data: bytes, exclude: set[str]) -> dict[str, Any]:
    """Count complete definitions and reserialize each array to include its own delimiters."""
    tools = _read_tools(data)
    sizes = {tool["name"]: _size(tool) for tool in tools}
    largest = sorted(sizes, key=lambda name: (-sizes[name], name))[:10]
    removed = [tool for tool in tools if tool["name"] in exclude]
    retained = [tool for tool in tools if tool["name"] not in exclude]
    before, after = _size(tools), _size(retained)
    return {
        "count": len(tools),
        "bytes": before,
        "largest": [{"name": name, "bytes": sizes[name]} for name in largest],
        "removed": {"names": [t["name"] for t in removed], "count": len(removed), "bytes": _size(removed)},
        "retained": {"names": [t["name"] for t in retained], "count": len(retained), "bytes": after},
        "unknown": sorted(exclude - sizes.keys()),
        "bytes_saved": before - after,
        "reduction_percent": round(100 * (before - after) / before, 4),
        "estimated_tokens": {"before": (before + 3) // 4, "after": (after + 3) // 4, "method": ESTIMATE_METHOD},
    }


def _print_report(report: dict[str, Any]) -> None:
    def count(n: int) -> str:
        return f"{n} tool" if n == 1 else f"{n} tools"

    print(f"Catalog: {count(report['count'])}, {report['bytes']} UTF-8 bytes")
    print("Largest definitions (bytes):")
    for item in report["largest"]:
        print(f"  {item['bytes']:>8}  {json.dumps(item['name'], ensure_ascii=False)}")
    for key in ("removed", "retained"):
        group = report[key]
        names = json.dumps(group["names"], ensure_ascii=False)
        print(f"{key.title()}: {count(group['count'])}, {group['bytes']} bytes  {names}")
    if report["unknown"]:
        print(f"Unknown exclusions: {json.dumps(report['unknown'], ensure_ascii=False)}")
    print(f"Reduction: {report['bytes_saved']} bytes ({report['reduction_percent']}%)")
    tokens = report["estimated_tokens"]
    print(f"Estimated tokens: {tokens['before']} before, {tokens['after']} after")
    print(tokens["method"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", help="UTF-8 JSON file containing result.tools, or - for stdin")
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="NAME", help="preview omitting NAME (repeatable)"
    )
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args()
    try:
        data = sys.stdin.buffer.read() if args.catalog == "-" else Path(args.catalog).read_bytes()
        report = measure_catalog(data, set(args.exclude))
    except OSError as exc:
        parser.error(f"Cannot read catalog. Check the file and permissions ({exc.strerror}).")
    except CatalogError as exc:
        parser.error(str(exc))
    except json.JSONDecodeError as exc:
        parser.error(f"Invalid JSON at line {exc.lineno}, column {exc.colno}. Supply one complete tools/list response.")
    except (ValueError, RecursionError):
        parser.error("Invalid catalog. Supply UTF-8 JSON with finite numbers and valid nesting.")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)


if __name__ == "__main__":
    main()

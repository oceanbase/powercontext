# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""离线测量完整的 MCP 工具目录。只在副本中预览排除项。"""

import argparse
import json
import math
import sys
import unicodedata
from pathlib import Path
from typing import NoReturn

METHOD = (
    "Rough token estimate: ceil(compact UTF-8 bytes / 4), assuming four bytes per token. "
    "Host loading, formatting and tokenization affect actual context usage. "
    "This does not measure model usage or billing savings."
)


class CatalogError(ValueError):
    """输入错误仅使用固定的诊断文案。"""


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # ty: ignore[missing-override-decorator]
        self.exit(2, "Invalid arguments. Use --help for the catalog and --exclude syntax.\n")


def _unique_fields(pairs):
    value = dict(pairs)
    if len(pairs) != len(value):
        raise CatalogError("Remove duplicate JSON keys from the export.")  # noqa: TRY003
    return value


def _invalid_constant(_value):
    raise ValueError


def _name(value):
    # 终端中不输出控制字符。保留正常的非 ASCII 名称。
    if not isinstance(value, str) or not value.strip() or any(unicodedata.category(c) in {"Cc", "Cs"} for c in value):
        raise CatalogError("Provide non-empty tool names without control characters.")  # noqa: TRY003
    return value


def _check_object_fields(value, location):
    # 只沿对象结构中的子模式递归。跳过示例和扩展字段里的同名键。
    if isinstance(value, bool):
        return
    if not isinstance(value, dict):
        raise CatalogError(f"{location} must be a schema object or boolean.")  # noqa: TRY003
    required = value.get("required", [])
    if (
        not isinstance(required, list)
        or not all(isinstance(key, str) for key in required)
        or len(set(required)) != len(required)
    ):
        raise CatalogError(f"{location}.required must list unique strings.")  # noqa: TRY003
    properties = value.get("properties", {})
    if not isinstance(properties, dict):
        raise CatalogError(f"{location}.properties must be an object.")  # noqa: TRY003
    for child in properties.values():
        _check_object_fields(child, f"{location}.properties")
    if "additionalProperties" in value:
        _check_object_fields(value["additionalProperties"], f"{location}.additionalProperties")


def _check_schema(tool, position, field):
    value = tool.get(field)
    if not isinstance(value, dict) or value.get("type") != "object":
        raise CatalogError(f"Check the object schema for tool {position} ({field}).")  # noqa: TRY003
    _check_object_fields(value, f"Check tool {position} {field}")


def _annotations(value):
    # 对已知字段检查原始 JSON 类型。未知的扩展字段仍按原样计入。
    if not isinstance(value, dict) or not isinstance(value.get("title"), str | None):
        return False
    hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
    return all(isinstance(value.get(key), bool | None) for key in hints)


def _validate(tool, position):
    if not isinstance(tool, dict):
        raise CatalogError(f"Tool {position} must be an object.")  # noqa: TRY003
    name = _name(tool.get("name"))
    _check_schema(tool, position, "inputSchema")
    if "outputSchema" in tool:
        _check_schema(tool, position, "outputSchema")
    if any(key in tool and not isinstance(tool[key], str) for key in ("description", "title")):
        raise CatalogError(f"Check the title and description strings for tool {position}.")  # noqa: TRY003
    if "annotations" in tool and not _annotations(tool["annotations"]):
        raise CatalogError(f"Check the annotations object, title and boolean hints for tool {position}.")  # noqa: TRY003
    return name


def _tools(data):
    envelope = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    if not isinstance(envelope, dict) or "error" in envelope or envelope.get("jsonrpc", "2.0") != "2.0":
        raise CatalogError("Supply one successful tools/list JSON response.")  # noqa: TRY003
    result = envelope.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        raise CatalogError("Expected a tools/list response containing a result.tools array.")  # noqa: TRY003
    if any(result.get(key) is not None for key in ("nextCursor", "next_cursor")):
        raise CatalogError("Incomplete catalog. Collect all pages before measuring the combined tools array.")  # noqa: TRY003
    names = set()
    for position, tool in enumerate(result["tools"], 1):
        name = _validate(tool, position)
        if name in names:
            raise CatalogError(f"Duplicate tool name at position {position}. Export each tool once.")  # noqa: TRY003
        names.add(name)
    return result["tools"]


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def _catalog(tools):
    size = _size(tools)
    return {
        "names": [tool["name"] for tool in tools],
        "count": len(tools),
        "bytes": size,
        "estimated_tokens": math.ceil(size / 4),
    }


def measure(data: bytes, exclusions: list[str]):
    tools = _tools(data)
    excluded = {_name(name) for name in exclusions}
    before = _catalog(tools)
    # 重新序列化保留的数组。即使所有工具被排除也仍有一对方括号。
    after = _catalog([tool for tool in tools if tool["name"] not in excluded])
    removed = [name for name in before["names"] if name in excluded]
    difference = before["bytes"] - after["bytes"]
    largest = sorted(
        ({"name": tool["name"], "bytes": _size(tool)} for tool in tools),
        key=lambda item: (-item["bytes"], item["name"]),
    )[:10]
    return {
        "original": before,
        "largest": largest,
        "removed": {"names": removed, "count": len(removed)},
        "retained": after,
        "unknown": sorted(excluded.difference(before["names"])),
        "reduction_bytes": difference,
        "reduction_percent": round(100 * difference / before["bytes"], 4),
        "estimate_method": METHOD,
    }


def _names(values):
    return json.dumps(values, ensure_ascii=False)


def text_report(report):
    for key in ("original", "retained"):
        data = report[key]
        yield f"{key.title()}: {data['count']} tools, {data['bytes']} B, estimated tokens: {data['estimated_tokens']}"
        yield _names(data["names"])
    yield f"Removed ({report['removed']['count']}): {_names(report['removed']['names'])}"
    yield f"Unknown exclusions: {_names(report['unknown'])}"
    yield f"Reduction: {report['reduction_bytes']} B ({report['reduction_percent']}%)"
    yield "Largest definitions in original catalog (up to 10):"
    for item in report["largest"]:
        yield f"  {item['bytes']} B  {_names(item['name'])}"
    yield report["estimate_method"]


def main():
    parser = Parser(description="Measure a complete MCP tools/list export offline.")
    parser.add_argument("catalog", help="saved JSON response or - for standard input")
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="NAME", help="preview excluding one tool (repeatable)"
    )
    parser.add_argument("--json", action="store_true", help="emit the same measurements as JSON")
    args = parser.parse_args()
    try:
        data = sys.stdin.buffer.read() if args.catalog == "-" else Path(args.catalog).read_bytes()
        result = measure(data, args.exclude)
    except CatalogError as error:
        print(error, file=sys.stderr)
        return 2
    except OSError:
        print("Cannot read catalog. Check the input path and read permissions.", file=sys.stderr)
        return 2
    except (ValueError, RecursionError):
        print("Check for valid UTF-8 JSON, finite numbers and reasonable nesting.", file=sys.stderr)
        return 2
    report = json.dumps(result, ensure_ascii=False, indent=2) if args.json else "\n".join(text_report(result))
    sys.stdout.buffer.write((report + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

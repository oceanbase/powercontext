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


"""从无第三方依赖的 Python 进程验证离线目录报告。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mcp_tool_sizes.py"
SCHEMA = {"type": "object"}


def export(tools, **extra):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": tools, **extra}}, indent=2).encode()


def invoke(data, *args, fails=False, path=None):
    if path:
        path.write_bytes(data)
    process = subprocess.run(
        [sys.executable, "-S", SCRIPT, path or "-", *args],
        input=None if path else data,
        capture_output=True,
        check=False,
    )
    assert b"private" not in process.stdout + process.stderr
    if path:
        assert path.read_bytes() == data
    if fails:
        assert process.returncode == 2 and not process.stdout and process.stderr
        assert b"Traceback" not in process.stderr
        return process.stderr.decode()
    assert process.returncode == 0 and not process.stderr
    return process.stdout.decode()


def test_non_ascii_before_and_after_and_matching_text(tmp_path):
    first = {"name": "查询", "description": "查找📚", "inputSchema": SCHEMA}
    second = {"name": "extra", "inputSchema": SCHEMA, "_meta": {"private": 42}}
    data = export([first, second])
    # 独立写出紧凑序列。保留扩展字段并计入逗号与括号。
    left = '{"name":"查询","description":"查找📚","inputSchema":{"type":"object"}}'.encode()
    right = b'{"name":"extra","inputSchema":{"type":"object"},"_meta":{"private":42}}'
    before = len(b"[" + left + b"," + right + b"]")
    after = len(b"[" + right + b"]")
    options = ["--exclude", "查询", "--exclude", "查询", "--exclude", "missing", "--exclude", "missing"]
    result = json.loads(invoke(data, *options, "--json", path=tmp_path / "private.json"))
    assert result["original"] == {
        "count": 2,
        "bytes": before,
        "names": ["查询", "extra"],
        "estimated_tokens": (before + 3) // 4,
    }
    assert result["retained"] == {"count": 1, "bytes": after, "names": ["extra"], "estimated_tokens": (after + 3) // 4}
    assert result["removed"] == {"names": ["查询"], "count": 1}
    assert result["unknown"] == ["missing"]
    assert result["reduction_bytes"] == before - after
    assert result["reduction_percent"] == round(100 * (before - after) / before, 4)
    assert {x["name"]: x["bytes"] for x in result["largest"]} == {"查询": len(left), "extra": len(right)}
    text = invoke(data, *options)
    for view in ("original", "retained"):
        row = result[view]
        assert f"{row['count']} tools, {row['bytes']} B, estimated tokens: {row['estimated_tokens']}" in text
    assert f"{before - after} B ({result['reduction_percent']}%)" in text
    assert 'Removed (1): ["查询"]' in text and 'Unknown exclusions: ["missing"]' in text
    assert result["estimate_method"] in text
    assert all(secret not in text + str(result) for secret in ["查找📚", "inputSchema", "_meta"])


def test_empty_no_exclusions_unknown_and_all_excluded():
    empty = json.loads(invoke(export([]), "--json", "--exclude", "optional"))
    assert empty["original"]["bytes"] == empty["retained"]["bytes"] == 2
    assert empty["unknown"] == ["optional"] and not empty["largest"]
    catalog = export([{"name": "optional", "inputSchema": SCHEMA}])
    unchanged = json.loads(invoke(catalog, "--json"))
    assert unchanged["retained"] == unchanged["original"] and unchanged["reduction_percent"] == 0
    removed = json.loads(invoke(catalog, "--json", "--exclude", "optional"))
    assert removed["retained"]["bytes"] == 2 and removed["retained"]["count"] == 0
    assert removed["reduction_bytes"] == unchanged["original"]["bytes"] - 2


def test_stable_top_ten_optional_fields_and_ties():
    tools = [{"name": f"t{i:02}", "inputSchema": SCHEMA} for i in range(12)]
    tools[-1]["outputSchema"] = {"type": "object", "description": "private"}
    first = json.loads(invoke(export(tools), "--json"))
    second = json.loads(invoke(export(tools[::-1]), "--json"))
    assert first["largest"] == second["largest"]
    assert [x["name"] for x in first["largest"]] == ["t11", *(f"t{i:02}" for i in range(9))]


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        (b"private", "JSON"),
        (b"\xff", "UTF-8"),
        (b"[]", "successful"),
        (b'{"result":{},"result":{}}', "duplicate JSON"),
        (b'{"result":{"tools":[]}, "error":{"message":"private"}}', "successful"),
        (b'{"result":{"tools":"private"}}', "result.tools"),
        (export([], nextCursor="private"), "all pages"),
        (export([], nextCursor=""), "all pages"),
        (export([{"name": "private", "inputSchema": SCHEMA}] * 2), "Duplicate tool name"),
        (export(["private"]), "object"),
        (export([{"name": "  ", "inputSchema": SCHEMA}]), "non-empty"),
        (export([{"name": "private\n", "inputSchema": SCHEMA}]), "control"),
        (export([{"name": "private"}]), "inputSchema"),
        (export([{"name": "private", "inputSchema": []}]), "schema"),
        (export([{"name": "private", "inputSchema": {"type": "array"}}]), "schema"),
        (export([{"name": "private", "inputSchema": SCHEMA, "description": 44}]), "description"),
        (export([{"name": "private", "inputSchema": SCHEMA, "extra": float("inf")}]), "finite"),
    ],
)
def test_invalid_exports_do_not_disclose_source(data, fragment):
    assert fragment in invoke(data, "--json", fails=True)


@pytest.mark.parametrize("annotations", ["private", 42, [], False, None])
def test_reject_non_object_annotations_with_position(annotations):
    first = {"name": "ok", "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True}}
    second = {"name": "bad", "inputSchema": SCHEMA, "annotations": annotations}
    error = invoke(export([first, second]), fails=True)
    assert "annotations" in error and "tool 2" in error


def test_redirected_unicode_is_utf8_in_both_formats(monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    data = export([{"name": "查找", "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True}}])
    assert '["查找"]' in invoke(data)
    assert json.loads(invoke(data, "--json"))["original"]["names"] == ["查找"]


@pytest.mark.parametrize(
    "annotations",
    [
        {"title": ["private"]},
        {"readOnlyHint": "private"},
        {"destructiveHint": 1},
        {"idempotentHint": []},
        {"openWorldHint": {"private": True}},
    ],
)
def test_reject_malformed_annotation_fields_before_exclusions(annotations):
    tool = {"name": "bad", "inputSchema": SCHEMA, "annotations": annotations}
    error = invoke(export([tool]), "--exclude", "bad", "--json", fails=True)
    assert "annotations" in error and "tool 1" in error


def test_measure_valid_annotation_extensions_without_normalizing_or_printing_them():
    annotations = {"readOnlyHint": False, "title": "查找", "destructiveHint": None, "extra": ["private"]}
    tools = [{"name": "find", "inputSchema": SCHEMA, "annotations": annotations}]
    result = json.loads(invoke(export(tools), "--json"))
    expected = json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode()
    assert result["original"]["bytes"] == len(expected)


@pytest.mark.parametrize("field", ["inputSchema", "outputSchema"])
@pytest.mark.parametrize(
    ("fragment", "location"),
    [
        ({"required": ["private", "private"]}, "required"),
        ({"properties": {"private": 3}}, "properties"),
        ({"properties": {"private": {"required": [False]}}}, "required"),
        ({"properties": {"private": {"properties": []}}}, "properties"),
        ({"additionalProperties": "private"}, "additionalProperties"),
    ],
)
def test_schema_diagnostics_do_not_leak_user_keys_or_skip_exclusions(field, fragment, location):
    valid = {"name": "ok", "inputSchema": SCHEMA}
    bad = dict(valid, name="bad")
    bad[field] = {**SCHEMA, **fragment}
    error = invoke(export([valid, bad]), "--exclude", "bad", "--json", fails=True)
    assert "tool 2" in error and field in error and location in error


def test_allow_boolean_subschemas_refs_and_arbitrary_data_inside_examples():
    schema = {
        "type": "object",
        "properties": {"enabled": True, "legacy": False, "child": {"$ref": "#/$defs/item"}},
        "$defs": {"item": {"type": "number"}},
        "additionalProperties": False,
        "examples": [{"required": "private", "properties": 3}],
    }
    tools = [{"name": "hello", "inputSchema": schema, "outputSchema": schema}]
    report = json.loads(invoke(export(tools), "--json"))
    assert report["original"]["bytes"] == len(json.dumps(tools, separators=(",", ":")).encode())

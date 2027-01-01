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

"""Tests for the offline MCP tool catalog size report and exclusion preview."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "mcp_catalog_report.py"


def _compact_bytes(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _run_report(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT_PATH), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _write_json(path: Path, payload: object) -> str:
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    path.write_text(content, encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_two_tool_unicode_example_and_independent_byte_counts(tmp_path: Path) -> None:
    tool_a = {
        "name": "search_memory",
        "description": "检索项目记忆 🔍",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
        "customMeta": {"owner": "secret-schema-value"},
    }
    tool_b = {
        "name": "工具_beta",
        "description": "记录一条确认信息 ✅",
        "inputSchema": {"type": "object", "properties": {"note": {"type": "string"}}},
    }
    catalog_file = tmp_path / "tools.json"
    before_sha = _write_json(catalog_file, {"jsonrpc": "2.0", "id": 1, "result": {"tools": [tool_a, tool_b]}})

    expected_total = _compact_bytes([tool_a, tool_b])
    expected_retained = _compact_bytes([tool_b])
    expected_a = _compact_bytes(tool_a)
    expected_b = _compact_bytes(tool_b)
    assert expected_total == expected_a + expected_b + 3  # '[' + ',' + ']'

    json_proc = _run_report(str(catalog_file), "--exclude", "search_memory", "--format", "json")
    assert json_proc.returncode == 0, json_proc.stderr
    report = json.loads(json_proc.stdout)

    assert report["tool_count"] == 2
    assert report["total_bytes"] == expected_total
    assert report["token_estimate"]["estimated_tokens"] == math.ceil(expected_total / 4)
    assert report["token_estimate"]["is_estimate"] is True
    assert report["token_estimate"]["method"] == "utf8_bytes_div_4_ceil"

    preview = report["exclusion_preview"]
    assert preview["removed_names"] == ["search_memory"]
    assert preview["retained_names"] == ["工具_beta"]
    assert preview["removed_count"] == 1
    assert preview["retained_count"] == 1
    assert preview["original_bytes"] == expected_total
    assert preview["retained_bytes"] == expected_retained
    assert preview["byte_diff"] == expected_total - expected_retained
    assert preview["reduction_percent"] == round((expected_total - expected_retained) / expected_total * 100.0, 2)
    assert preview["unknown_exclusions"] == []
    assert preview["duplicate_exclusions_ignored"] == []

    # Descriptions, schemas, and extra field values must never appear in JSON or text output.
    text_proc = _run_report(str(catalog_file), "--exclude", "search_memory", "--format", "text")
    assert text_proc.returncode == 0, text_proc.stderr
    for output in (json_proc.stdout, text_proc.stdout):
        assert "检索项目记忆" not in output
        assert "记录一条确认信息" not in output
        assert "secret-schema-value" not in output
        assert "inputSchema" not in output
        assert "customMeta" not in output

    # Human-readable text report matches key JSON values.
    assert f"Tool count: {report['tool_count']}" in text_proc.stdout
    assert f"Total bytes: {report['total_bytes']}" in text_proc.stdout
    assert f"Removed count: {preview['removed_count']}" in text_proc.stdout
    assert f"Retained count: {preview['retained_count']}" in text_proc.stdout
    assert f"Original bytes: {preview['original_bytes']}" in text_proc.stdout
    assert f"Retained bytes: {preview['retained_bytes']}" in text_proc.stdout
    assert f"Byte diff: {preview['byte_diff']}" in text_proc.stdout
    assert f"Reduction: {preview['reduction_percent']:.2f}%" in text_proc.stdout
    assert "search_memory" in text_proc.stdout
    assert "工具_beta" in text_proc.stdout

    # Input file must remain byte-for-byte unchanged.
    assert hashlib.sha256(catalog_file.read_bytes()).hexdigest() == before_sha


def test_exclusions_no_op_unknown_duplicate_and_remove_all(tmp_path: Path) -> None:
    tools = [
        {"name": "alpha", "description": "第一", "inputSchema": {"type": "object"}},
        {"name": "beta", "description": "第二", "inputSchema": {"type": "object"}},
    ]
    catalog_file = tmp_path / "tools.json"
    _write_json(catalog_file, {"result": {"tools": tools}})
    total = _compact_bytes(tools)

    # No exclusions.
    proc_none = _run_report(str(catalog_file), "--format", "json")
    assert proc_none.returncode == 0, proc_none.stderr
    none_preview = json.loads(proc_none.stdout)["exclusion_preview"]
    assert none_preview["removed_names"] == []
    assert none_preview["retained_names"] == ["alpha", "beta"]
    assert none_preview["original_bytes"] == total
    assert none_preview["retained_bytes"] == total
    assert none_preview["byte_diff"] == 0
    assert none_preview["reduction_percent"] == 0.0

    # Repeated and unknown exclusions.
    proc_dup = _run_report(
        str(catalog_file),
        "--exclude",
        "alpha",
        "--exclude",
        "missing_tool",
        "--exclude",
        "alpha",
        "--exclude",
        "missing_tool",
        "--format",
        "json",
    )
    assert proc_dup.returncode == 0, proc_dup.stderr
    dup_preview = json.loads(proc_dup.stdout)["exclusion_preview"]
    assert dup_preview["requested_exclusions"] == ["alpha", "missing_tool"]
    assert dup_preview["duplicate_exclusions_ignored"] == ["alpha", "missing_tool"]
    assert dup_preview["unknown_exclusions"] == ["missing_tool"]
    assert dup_preview["removed_names"] == ["alpha"]
    assert dup_preview["removed_count"] == 1
    assert dup_preview["retained_names"] == ["beta"]
    assert dup_preview["retained_count"] == 1
    assert dup_preview["retained_bytes"] == _compact_bytes([tools[1]])

    # Remove every tool: compact empty array "[]" occupies exactly 2 bytes.
    proc_all = _run_report(str(catalog_file), "--exclude", "alpha", "--exclude", "beta", "--format", "json")
    assert proc_all.returncode == 0, proc_all.stderr
    all_preview = json.loads(proc_all.stdout)["exclusion_preview"]
    assert all_preview["removed_count"] == 2
    assert all_preview["retained_count"] == 0
    assert all_preview["retained_names"] == []
    assert all_preview["retained_bytes"] == 2
    assert all_preview["byte_diff"] == total - 2
    assert all_preview["original_estimated_tokens"] == math.ceil(total / 4)
    assert all_preview["retained_estimated_tokens"] == 1


def test_empty_catalog(tmp_path: Path) -> None:
    catalog_file = tmp_path / "empty.json"
    _write_json(catalog_file, {"result": {"tools": []}})

    proc = _run_report(str(catalog_file), "--format", "json")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["tool_count"] == 0
    assert report["total_bytes"] == 2
    assert report["largest_tools"] == []
    assert report["exclusion_preview"]["retained_bytes"] == 2
    assert report["exclusion_preview"]["reduction_percent"] == 0.0

    text_proc = _run_report(str(catalog_file), "--format", "text")
    assert text_proc.returncode == 0, text_proc.stderr
    assert "Tool count: 0" in text_proc.stdout
    assert "Total bytes: 2" in text_proc.stdout


def test_top_ten_limit_and_name_tie_break(tmp_path: Path) -> None:
    tools = [
        {"name": f"tool_{i:02d}", "description": "x" * 10, "inputSchema": {"type": "object"}} for i in range(12, 0, -1)
    ]
    tools[0]["description"] = "x" * 30  # tool_12 largest
    catalog_file = tmp_path / "many.json"
    _write_json(catalog_file, {"result": {"tools": tools}})

    proc = _run_report(str(catalog_file), "--format", "json")
    assert proc.returncode == 0, proc.stderr
    largest = json.loads(proc.stdout)["largest_tools"]
    assert len(largest) == 10
    assert largest[0]["name"] == "tool_12"
    # Remaining 9 must tie-break strictly ascending by name: tool_01 .. tool_09.
    assert [entry["name"] for entry in largest[1:]] == [f"tool_{i:02d}" for i in range(1, 10)]


@pytest.mark.parametrize(
    ("raw", "expected_snippet"),
    [
        ("{not valid json", "Malformed JSON"),
        ("[]", "expected a JSON object"),
        ('{"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "boom"}}', "error response"),
        ('{"jsonrpc": "2.0"}', "Missing result object"),
        ('{"result": "nope"}', "expected a JSON object"),
        ('{"result": {}}', "Missing result.tools"),
        ('{"result": {"tools": {}}}', "expected a JSON array"),
        ('{"result": {"tools": [], "nextCursor": "page-2"}}', "Incomplete paginated catalog"),
        ('{"result": {"tools": []}, "nextCursor": "page-2"}', "Incomplete paginated catalog"),
        ('{"result": {"tools": ["bad"]}}', "expected a JSON object"),
        ('{"result": {"tools": [{"description": "missing name"}]}}', "non-empty string 'name'"),
        ('{"result": {"tools": [{"name": "   "}]}}', "non-empty string 'name'"),
        (
            '{"result": {"tools": [{"name": "dup", "inputSchema": {"type": "object"}}, '
            '{"name": "other", "inputSchema": {"type": "object"}}, {"name": "dup", "inputSchema": {"type": "object"}}]}}',
            "Duplicate tool name 'dup'",
        ),
        ('{"result": {"tools": [{"name": "nan_tool", "x": NaN}]}}', "NaN or Infinity"),
    ],
)
def test_validation_rejects_invalid_inputs(tmp_path: Path, raw: str, expected_snippet: str) -> None:
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(raw, encoding="utf-8")

    proc = _run_report(str(bad_file))
    assert proc.returncode == 2
    assert expected_snippet in proc.stderr


def test_accepts_null_next_cursor_and_stdin() -> None:
    payload = json.dumps({
        "result": {
            "tools": [{"name": "solo", "description": "ok", "inputSchema": {"type": "object"}}],
            "nextCursor": None,
        }
    })
    proc = _run_report("-", "--format", "json", stdin_text=payload)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["tool_count"] == 1
    assert report["largest_tools"][0]["name"] == "solo"


@pytest.mark.parametrize("output_format", ["text", "json"])
@pytest.mark.parametrize(
    ("tool_fields", "field_path"),
    [
        ({}, "inputSchema"),
        ({"inputSchema": "private-value"}, "inputSchema"),
        ({"inputSchema": {"type": "private-value"}}, "inputSchema.type"),
        ({"inputSchema": {"type": "object", "$schema": 42}}, "inputSchema.$schema"),
        ({"inputSchema": {"type": "object", "properties": []}}, "inputSchema.properties"),
        ({"inputSchema": {"type": "object", "properties": {"private-value": 2}}}, "inputSchema.properties[0]"),
        ({"inputSchema": {"type": "object", "required": ["ok", 2]}}, "inputSchema.required[1]"),
        ({"description": 42}, "description"),
        ({"title": {"private-value": 1}}, "title"),
        ({"outputSchema": {"type": "array"}}, "outputSchema.type"),
        ({"outputSchema": []}, "outputSchema"),
        ({"_meta": "private-value"}, "_meta"),
        ({"annotations": {"readOnlyHint": 1}}, "annotations.readOnlyHint"),
        ({"annotations": []}, "annotations"),
        ({"execution": {"taskSupport": "private-value"}}, "execution.taskSupport"),
        ({"icons": [{"src": "private-value", "sizes": ["any", 4]}]}, "icons[0].sizes[1]"),
        ({"icons": [{"mimeType": "private-value"}]}, "icons[0].src"),
        ({"icons": [{"src": "private-value", "theme": "private-value"}]}, "icons[0].theme"),
    ],
)
def test_tool_fields_reject_invalid_types_without_input_values(
    tool_fields: dict[str, object], field_path: str, output_format: str
) -> None:
    tool: dict[str, object] = {"name": "private-value"}
    if tool_fields and "inputSchema" not in tool_fields:
        tool["inputSchema"] = {"type": "object"}
    tool.update(tool_fields)
    valid_tool = {"name": "valid", "inputSchema": {"type": "object"}}
    payload = json.dumps({"result": {"tools": [valid_tool, tool]}})
    proc = _run_report("-", "--format", output_format, stdin_text=payload)
    assert proc.returncode == 2
    assert not proc.stdout
    assert f"result.tools[1].{field_path}" in proc.stderr
    assert "private-value" not in proc.stderr


def test_valid_typed_fields_and_unknown_extensions_keep_exact_byte_count() -> None:
    tool = {
        "name": "工具",
        "title": "工具标题",
        "description": "秘密说明",
        "inputSchema": {
            "type": "object",
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "properties": {"查询": {"type": "string", "description": "内部字段"}},
            "required": ["查询"],
            "additionalProperties": False,
        },
        "outputSchema": {"type": "object", "properties": {}},
        "annotations": {"title": "内部标签", "readOnlyHint": True, "destructiveHint": False},
        "execution": {"taskSupport": "optional"},
        "icons": [{"src": "https://example.invalid/secret.png", "sizes": ["any"], "theme": "dark"}],
        "_meta": {"private-meta": "秘密数据"},
        "customMeta": {"value": "unknown-extension-data"},
    }
    payload = json.dumps({"result": {"tools": [tool]}}, ensure_ascii=False)
    for output_format in ("text", "json"):
        proc = _run_report("-", "--format", output_format, stdin_text=payload)
        assert proc.returncode == 0, proc.stderr
        if output_format == "json":
            report = json.loads(proc.stdout)
            assert report["total_bytes"] == _compact_bytes([tool])
        else:
            assert f"Total bytes: {_compact_bytes([tool])}" in proc.stdout
        for private_value in ("秘密说明", "内部字段", "秘密数据", "secret.png", "unknown-extension-data"):
            assert private_value not in proc.stdout


@pytest.mark.parametrize("output_format", ["text", "json"])
def test_redirected_output_is_utf8_with_legacy_stdio(output_format: str) -> None:
    tool = {"name": "工具_beta", "inputSchema": {"type": "object"}}
    payload = json.dumps({"result": {"tools": [tool]}}, ensure_ascii=False).encode()
    proc = subprocess.run(
        [sys.executable, "-S", str(SCRIPT_PATH), "-", "--format", output_format],
        input=payload,
        env={**os.environ, "PYTHONIOENCODING": "cp1252:strict"},
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    rendered = proc.stdout.decode("utf-8")
    assert tool["name"] in rendered
    if output_format == "json":
        assert json.loads(rendered)["total_bytes"] == _compact_bytes([tool])

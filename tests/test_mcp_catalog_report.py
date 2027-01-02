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

"""Behavior tests for the offline MCP tool catalog size report (Task 13, Refs #3436)."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import mcp_catalog_report as report_mod
import pytest


def _compact_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _two_tool_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": "search_memory",
                    "description": "检索项目记忆: 支持中文与多语言描述 🔍",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string", "description": "SECRET_SCHEMA_MARKER_A"}},
                        "required": ["query"],
                    },
                    "annotations": {"readOnlyHint": True},
                    "x-extra-field": {"nested": "included-in-size-not-in-output"},
                },
                {
                    "name": "remember_memory",
                    "description": "Save a new memory entry with SECRET_DESCRIPTION_MARKER_B.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"content": {"type": "string"}},
                    },
                },
            ]
        },
    }


def test_two_tool_unicode_example_and_independent_byte_verification(tmp_path: Path) -> None:
    payload = _two_tool_payload()
    tools = payload["result"]["tools"]
    input_path = tmp_path / "catalog.json"
    original_text = json.dumps(payload, ensure_ascii=False, indent=2)
    input_path.write_text(original_text, encoding="utf-8")

    expected_before = _compact_bytes(tools)
    expected_after = _compact_bytes([tools[1]])
    expected_diff = expected_before - expected_after
    expected_pct = round((expected_diff / expected_before) * 100.0, 2)

    report = report_mod.analyze_catalog(payload, exclude_names=["search_memory"])

    assert report.tool_count == 2
    assert report.total_utf8_bytes == expected_before
    assert report.estimated_tokens == math.ceil(expected_before / 4)
    assert [entry.name for entry in report.top_largest_tools] == ["search_memory", "remember_memory"]
    assert report.top_largest_tools[0].utf8_bytes == _compact_bytes(tools[0])
    assert report.top_largest_tools[1].utf8_bytes == _compact_bytes(tools[1])

    preview = report.exclusion_preview
    assert preview.before_tool_count == 2
    assert preview.after_tool_count == 1
    assert preview.before_utf8_bytes == expected_before
    assert preview.after_utf8_bytes == expected_after
    assert preview.byte_difference == expected_diff
    assert preview.percentage_reduction == expected_pct
    assert preview.removed_names == ("search_memory",)
    assert preview.retained_names == ("remember_memory",)
    assert preview.unknown_exclusions == ()
    assert preview.duplicate_exclusions == ()

    # Re-serializing removes both the tool object and the array comma delimiter.
    assert expected_before - expected_after == _compact_bytes(tools[0]) + 1
    # Input file remains untouched.
    assert input_path.read_text(encoding="utf-8") == original_text


def test_exclusions_unknown_duplicates_none_and_all_removed() -> None:
    payload = _two_tool_payload()
    tools = payload["result"]["tools"]
    expected_before = _compact_bytes(tools)

    # No exclusions.
    no_excl = report_mod.analyze_catalog(payload)
    assert no_excl.exclusion_preview.before_tool_count == 2
    assert no_excl.exclusion_preview.after_tool_count == 2
    assert no_excl.exclusion_preview.before_utf8_bytes == expected_before
    assert no_excl.exclusion_preview.after_utf8_bytes == expected_before
    assert no_excl.exclusion_preview.byte_difference == 0
    assert no_excl.exclusion_preview.percentage_reduction == 0.0
    assert no_excl.exclusion_preview.removed_names == ()
    assert no_excl.exclusion_preview.retained_names == ("search_memory", "remember_memory")

    # Unknown and repeated exclusions.
    mixed = report_mod.analyze_catalog(
        payload,
        exclude_names=["search_memory", "missing_tool", "search_memory", "missing_tool"],
    )
    assert mixed.exclusion_preview.removed_names == ("search_memory",)
    assert mixed.exclusion_preview.retained_names == ("remember_memory",)
    assert mixed.exclusion_preview.unknown_exclusions == ("missing_tool",)
    assert mixed.exclusion_preview.duplicate_exclusions == ("search_memory", "missing_tool")
    assert any("missing_tool" in diag for diag in mixed.diagnostics)
    assert any("counted once" in diag for diag in mixed.diagnostics)

    # Removing every tool leaves compact empty array '[]' (2 bytes).
    all_removed = report_mod.analyze_catalog(payload, exclude_names=["search_memory", "remember_memory"])
    assert all_removed.exclusion_preview.after_tool_count == 0
    assert all_removed.exclusion_preview.after_utf8_bytes == 2
    assert all_removed.exclusion_preview.byte_difference == expected_before - 2
    assert all_removed.exclusion_preview.retained_names == ()


def test_empty_catalog_and_unicode_tool_names() -> None:
    empty_payload = {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
    empty_report = report_mod.analyze_catalog(empty_payload)
    assert empty_report.tool_count == 0
    assert empty_report.total_utf8_bytes == 2
    assert empty_report.top_largest_tools == ()
    assert empty_report.exclusion_preview.after_utf8_bytes == 2
    assert any("2 UTF-8 bytes" in diag for diag in empty_report.diagnostics)

    unicode_payload = {
        "result": {
            "tools": [
                {"name": "记忆_搜索", "description": "中文", "inputSchema": {"type": "object"}},
            ]
        }
    }
    unicode_report = report_mod.analyze_catalog(unicode_payload)
    assert unicode_report.tool_count == 1
    assert unicode_report.top_largest_tools[0].name == "记忆_搜索"
    assert unicode_report.total_utf8_bytes == _compact_bytes(unicode_payload["result"]["tools"])


def test_top_ten_ranking_and_stable_name_tiebreak() -> None:
    tools = [
        {"name": f"tool_{i:02d}", "description": "x" * 10, "inputSchema": {"type": "object"}} for i in range(12, 0, -1)
    ]
    # Add two larger tools with identical byte size to test tie-breaking by name.
    tools.append({"name": "zeta_big", "description": "y" * 40, "inputSchema": {"type": "object"}})
    tools.append({"name": "alpha_big", "description": "y" * 40, "inputSchema": {"type": "object"}})
    # Ensure exact same serialized byte length for the two large tools.
    assert _compact_bytes(tools[-1]) == _compact_bytes(tools[-2]) + 1
    tools[-2]["name"] = "zbeta_big"
    assert _compact_bytes(tools[-1]) == _compact_bytes(tools[-2])

    report = report_mod.analyze_catalog({"result": {"tools": tools}})
    assert len(report.top_largest_tools) == 10
    assert report.top_largest_tools[0].name == "alpha_big"
    assert report.top_largest_tools[1].name == "zbeta_big"
    # Remaining 8 entries are all same size, sorted ascending by name.
    assert [entry.name for entry in report.top_largest_tools[2:]] == [f"tool_{i:02d}" for i in range(1, 9)]


@pytest.mark.parametrize(
    ("payload", "expected_fragment"),
    [
        (["not", "an", "object"], "top-level JSON value"),
        ({"error": {"code": -32600, "message": "bad"}}, "contains 'error'"),
        ({"jsonrpc": "2.0"}, "missing or non-object 'result'"),
        ({"result": {"tools": "not-a-list"}}, "'result.tools' must be a JSON array"),
        ({"result": {"tools": [], "nextCursor": "page-2"}}, "paginated results"),
        ({"result": {"tools": [], "nextCursor": 123}}, "'result.nextCursor' must be a string or null"),
        ({"result": {"tools": ["bad-entry"]}}, "must be a JSON object"),
        ({"result": {"tools": [{"name": "   "}]}}, "must be a non-empty string"),
        (
            {"result": {"tools": [{"name": "lookup"}]}},
            "'result.tools[0].inputSchema' is required and must be a JSON object",
        ),
        (
            {"result": {"tools": [{"name": "lookup", "inputSchema": None}]}},
            "'result.tools[0].inputSchema' is required and must be a JSON object",
        ),
        (
            {"result": {"tools": [{"name": "lookup", "inputSchema": ["not", "an", "object"]}]}},
            "'result.tools[0].inputSchema' is required and must be a JSON object",
        ),
        (
            {"result": {"tools": [{"name": "lookup", "inputSchema": "object"}]}},
            "'result.tools[0].inputSchema' is required and must be a JSON object",
        ),
        (
            {"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "string"}}]}},
            "'result.tools[0].inputSchema.type' must be 'object'",
        ),
        (
            {"result": {"tools": [{"name": "lookup", "inputSchema": {}}]}},
            "'result.tools[0].inputSchema.type' must be 'object'",
        ),
        (
            {
                "result": {
                    "tools": [
                        {"name": "ok_tool", "inputSchema": {"type": "object"}},
                        {"name": "broken_type", "inputSchema": {"type": "array"}},
                    ]
                }
            },
            "'result.tools[1].inputSchema.type' must be 'object'",
        ),
        (
            {
                "result": {
                    "tools": [
                        {"name": "ok_tool", "inputSchema": {"type": "object"}},
                        {"name": "broken_tool", "inputSchema": None},
                    ]
                }
            },
            "'result.tools[1].inputSchema' is required and must be a JSON object",
        ),
        (
            {"result": {"tools": [{"name": "lookup", "description": 123, "inputSchema": {"type": "object"}}]}},
            "'result.tools[0].description' must be a string when present",
        ),
        (
            {"result": {"tools": [{"name": "lookup", "title": 456, "inputSchema": {"type": "object"}}]}},
            "'result.tools[0].title' must be a string when present",
        ),
        (
            {
                "result": {
                    "tools": [
                        {"name": "lookup", "inputSchema": {"type": "object"}, "outputSchema": "not-an-object"},
                    ]
                }
            },
            "'result.tools[0].outputSchema' must be a JSON object when present",
        ),
        (
            {
                "result": {
                    "tools": [
                        {"name": "lookup", "inputSchema": {"type": "object"}, "annotations": ["bad"]},
                    ]
                }
            },
            "'result.tools[0].annotations' must be a JSON object when present",
        ),
        (
            {
                "result": {
                    "tools": [
                        {"name": "dup_tool", "inputSchema": {"type": "object"}},
                        {"name": "dup_tool", "inputSchema": {"type": "object"}},
                    ]
                }
            },
            "duplicate tool name(s)",
        ),
    ],
)
def test_rejects_malformed_duplicate_and_paginated_inputs(
    payload: Any,
    expected_fragment: str,
) -> None:
    with pytest.raises(report_mod.CatalogReportError, match=re.escape(expected_fragment)):
        report_mod.analyze_catalog(payload)


def test_accepts_full_mcp_tool_fields_and_unknown_extensions() -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": "full_tool",
                    "title": "Full MCP Tool",
                    "description": "Valid tool with all optional MCP fields and extensions.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {"results": {"type": "array"}},
                    },
                    "annotations": {
                        "title": "Full Tool Annotation",
                        "readOnlyHint": True,
                    },
                    "_meta": {"source": "custom-mcp"},
                    "x-extension": ["preserved", 123],
                },
                {
                    "name": "minimal_nullable_tool",
                    "title": None,
                    "description": None,
                    "inputSchema": {"type": "object"},
                    "outputSchema": None,
                    "annotations": None,
                },
            ]
        },
    }
    tools = payload["result"]["tools"]
    report = report_mod.analyze_catalog(payload)
    assert report.tool_count == 2
    assert report.total_utf8_bytes == _compact_bytes(tools)
    assert report.top_largest_tools[0].name == "full_tool"
    assert report.top_largest_tools[0].utf8_bytes == _compact_bytes(tools[0])


def test_cli_rejects_null_input_schema_without_leaking_values(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_schema_file = tmp_path / "null_schema.json"
    bad_schema_file.write_text(
        json.dumps({"result": {"tools": [{"name": "lookup", "inputSchema": None}]}}),
        encoding="utf-8",
    )

    exit_code = report_mod.main([str(bad_schema_file)])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "result.tools[0].inputSchema" in captured.err

    leaked_marker = "SECRET_BAD_SCHEMA_VALUE"
    bad_output_file = tmp_path / "bad_output_schema.json"
    bad_output_file.write_text(
        json.dumps({
            "result": {
                "tools": [
                    {
                        "name": "lookup",
                        "inputSchema": {"type": "object"},
                        "outputSchema": leaked_marker,
                    }
                ]
            }
        }),
        encoding="utf-8",
    )

    exit_code_2 = report_mod.main([str(bad_output_file)])
    assert exit_code_2 == 1
    captured_2 = capsys.readouterr()
    assert captured_2.out == ""
    assert "result.tools[0].outputSchema" in captured_2.err
    assert leaked_marker not in captured_2.err

    leaked_schema_marker = "SECRET_WRONG_TYPE_SCHEMA_BODY"
    wrong_type_file = tmp_path / "wrong_type_schema.json"
    wrong_type_file.write_text(
        json.dumps({
            "result": {
                "tools": [
                    {
                        "name": "lookup",
                        "inputSchema": {
                            "type": "string",
                            "description": leaked_schema_marker,
                        },
                    }
                ]
            }
        }),
        encoding="utf-8",
    )

    for cli_args in ([str(wrong_type_file)], [str(wrong_type_file), "--json"]):
        exit_code_3 = report_mod.main(cli_args)
        assert exit_code_3 == 1
        captured_3 = capsys.readouterr()
        assert captured_3.out == ""
        assert "result.tools[0].inputSchema.type" in captured_3.err
        assert leaked_schema_marker not in captured_3.err
        assert '"string"' not in captured_3.err


def test_cli_subprocess_writes_utf8_reports_under_cp1252_io_encoding(tmp_path: Path) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {"name": "查找", "inputSchema": {"type": "object"}},
            ]
        },
    }
    catalog_path = tmp_path / "unicode_catalog.json"
    catalog_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    script_path = Path(report_mod.__file__).resolve()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"

    text_out_path = tmp_path / "report.txt"
    with text_out_path.open("wb") as text_file:
        text_proc = subprocess.run(
            [sys.executable, str(script_path), str(catalog_path)],
            stdout=text_file,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
    assert text_proc.returncode == 0
    assert text_proc.stderr == b""
    text_output = text_out_path.read_text(encoding="utf-8")
    assert "Tool count: 1" in text_output
    assert "查找:" in text_output

    json_out_path = tmp_path / "report.json"
    with json_out_path.open("wb") as json_file:
        json_proc = subprocess.run(
            [sys.executable, str(script_path), str(catalog_path), "--json"],
            stdout=json_file,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
    assert json_proc.returncode == 0
    assert json_proc.stderr == b""
    parsed = json.loads(json_out_path.read_text(encoding="utf-8"))
    assert parsed["tool_count"] == 1
    assert parsed["top_largest_tools"][0]["name"] == "查找"

    # Also verify piped stdout and UTF-8 error output under cp1252.
    pipe_proc = subprocess.run(
        [sys.executable, str(script_path), str(catalog_path), "--json"],
        capture_output=True,
        env=env,
        check=False,
    )
    assert pipe_proc.returncode == 0
    assert pipe_proc.stderr == b""
    assert json.loads(pipe_proc.stdout.decode("utf-8"))["top_largest_tools"][0]["name"] == "查找"

    dup_path = tmp_path / "dup_unicode.json"
    dup_path.write_text(
        json.dumps(
            {
                "result": {
                    "tools": [
                        {"name": "查找", "inputSchema": {"type": "object"}},
                        {"name": "查找", "inputSchema": {"type": "object"}},
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    err_proc = subprocess.run(
        [sys.executable, str(script_path), str(dup_path)],
        capture_output=True,
        env=env,
        check=False,
    )
    assert err_proc.returncode == 1
    assert err_proc.stdout == b""
    assert "查找" in err_proc.stderr.decode("utf-8")


def test_cli_text_and_json_parity_and_no_source_content_leakage(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _two_tool_payload()
    input_path = tmp_path / "tools_list.json"
    input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    exit_json = report_mod.main([str(input_path), "--exclude", "search_memory", "--json"])
    assert exit_json == 0
    json_stdout = capsys.readouterr().out
    parsed = json.loads(json_stdout)

    exit_text = report_mod.main([str(input_path), "--exclude", "search_memory"])
    assert exit_text == 0
    text_stdout = capsys.readouterr().out

    # Human-readable and JSON outputs report matching metrics and caveats.
    assert f"Tool count: {parsed['tool_count']}" in text_stdout
    assert f"Total compact UTF-8 bytes: {parsed['total_utf8_bytes']}" in text_stdout
    assert str(parsed["token_estimate"]["estimated_tokens"]) in text_stdout
    assert parsed["token_estimate"]["method"] in text_stdout
    assert "not measured model usage or billing savings" in text_stdout
    assert "host loading, formatting, and model tokenization" in text_stdout
    assert f"-{parsed['exclusion_preview']['byte_difference']} bytes" in text_stdout

    # Neither output may leak tool descriptions, schema bodies, or extra field content.
    for output in (json_stdout, text_stdout):
        assert "SECRET_SCHEMA_MARKER_A" not in output
        assert "SECRET_DESCRIPTION_MARKER_B" not in output
        assert "检索项目记忆" not in output
        assert "included-in-size-not-in-output" not in output


def test_cli_rejects_malformed_json_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_file = tmp_path / "broken.json"
    bad_file.write_text("{not valid json", encoding="utf-8")

    exit_code = report_mod.main([str(bad_file)])
    assert exit_code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Invalid JSON" in captured.err


def test_cli_rejects_non_utf8_file_and_supports_exclude_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    binary_file = tmp_path / "binary.json"
    binary_file.write_bytes(b"\xff\xfe\x00\x80")

    exit_bin = report_mod.main([str(binary_file)])
    assert exit_bin == 1
    assert "as UTF-8" in capsys.readouterr().err

    payload = _two_tool_payload()
    input_path = tmp_path / "catalog.json"
    input_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    exclude_file = tmp_path / "exclude.txt"
    exclude_file.write_text("# comment line\n\nsearch_memory\n", encoding="utf-8")

    exit_ok = report_mod.main([str(input_path), "--exclude-file", str(exclude_file), "--json"])
    assert exit_ok == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["exclusion_preview"]["removed_names"] == ["search_memory"]
    assert parsed["exclusion_preview"]["retained_names"] == ["remember_memory"]


def test_real_local_export_roundtrip_and_independent_serialization(tmp_path: Path) -> None:
    """Verify the separate export helper produces a valid input for the offline analyzer."""
    import mcp_catalog

    export_path = tmp_path / "local_export.json"
    export_exit = mcp_catalog.main(["--output", str(export_path)])
    assert export_exit == 0

    exported_payload = json.loads(export_path.read_text(encoding="utf-8"))
    tools = exported_payload["result"]["tools"]
    assert isinstance(tools, list)
    assert len(tools) > 0

    baseline = report_mod.analyze_catalog(exported_payload)
    assert baseline.tool_count == len(tools)
    assert baseline.total_utf8_bytes == _compact_bytes(tools)

    largest_name = baseline.top_largest_tools[0].name
    excluded = report_mod.analyze_catalog(exported_payload, exclude_names=[largest_name])
    remaining_tools = [tool for tool in tools if tool["name"] != largest_name]

    assert excluded.exclusion_preview.before_utf8_bytes == _compact_bytes(tools)
    assert excluded.exclusion_preview.after_utf8_bytes == _compact_bytes(remaining_tools)
    assert excluded.exclusion_preview.removed_names == (largest_name,)

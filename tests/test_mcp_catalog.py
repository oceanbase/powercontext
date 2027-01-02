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

"""Behavior tests for MCP tool catalog export and offline size/exclusion reporting."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp_catalog import (
    CatalogValidationError,
    analyze_catalog,
    build_export_payload,
    compact_json_bytes,
    format_report_json,
    format_report_text,
    main,
    parse_tools_list_json,
    server_mcp_tools,
)

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "mcp_catalog.py"


def _independent_compact_utf8(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _two_tool_unicode_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": "search_知识",
                    "description": "检索项目上下文与历史记忆 — café 🚀",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string", "description": "查询词"}},
                        "required": ["query"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {"hits": {"type": "array"}},
                    },
                    "annotations": {"readOnlyHint": True},
                    "_meta": {"source": "custom-field-counted-in-bytes"},
                },
                {
                    "name": "ping_tool",
                    "description": "Simple ASCII health check.",
                    "inputSchema": {"type": "object", "properties": {}},
                },
            ]
        },
    }


def test_two_tool_unicode_catalog_matches_independent_serialization() -> None:
    payload = _two_tool_unicode_payload()
    tools = parse_tools_list_json(json.dumps(payload, ensure_ascii=False, indent=2))
    original_snapshot = copy.deepcopy(tools)

    report = analyze_catalog(tools, exclude_names=["search_知识"])

    # Original list and tool dicts are never mutated.
    assert tools == original_snapshot

    expected_all = _independent_compact_utf8(payload["result"]["tools"])
    expected_t0 = _independent_compact_utf8(payload["result"]["tools"][0])
    expected_t1 = _independent_compact_utf8(payload["result"]["tools"][1])
    expected_retained = _independent_compact_utf8([payload["result"]["tools"][1]])

    # Confirm UTF-8 byte length differs from both character length and ASCII-escaped length.
    compact_text = json.dumps(payload["result"]["tools"], ensure_ascii=False, separators=(",", ":"))
    ascii_escaped = json.dumps(payload["result"]["tools"], ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    assert len(expected_all) > len(compact_text)
    assert len(expected_all) != len(ascii_escaped)

    assert report.catalog.tool_count == 2
    assert report.catalog.compact_array_bytes == len(expected_all)
    assert report.catalog.estimated_tokens == math.ceil(len(expected_all) / 4)

    assert [entry.name for entry in report.top_tools] == ["search_知识", "ping_tool"]
    assert [entry.bytes for entry in report.top_tools] == [len(expected_t0), len(expected_t1)]

    preview = report.exclusion_preview
    assert preview.removed_names == ["search_知识"]
    assert preview.retained_names == ["ping_tool"]
    assert preview.unknown_names == []
    assert preview.duplicate_exclusions == []
    assert preview.original_tool_count == 2
    assert preview.removed_tool_count == 1
    assert preview.retained_tool_count == 1
    assert preview.original_bytes == len(expected_all)
    assert preview.retained_bytes == len(expected_retained)
    # Removing one of two tools also removes the separating comma.
    assert preview.bytes_saved == len(expected_t0) + 1
    assert preview.bytes_saved == len(expected_all) - len(expected_retained)
    assert preview.reduction_percent == round((preview.bytes_saved / len(expected_all)) * 100, 2)


def test_exclusions_cover_none_unknown_duplicates_and_all_removed() -> None:
    payload = _two_tool_unicode_payload()
    tools = parse_tools_list_json(json.dumps(payload, ensure_ascii=False))
    expected_all_bytes = len(_independent_compact_utf8(payload["result"]["tools"]))

    # No exclusions
    none_report = analyze_catalog(tools)
    assert none_report.exclusion_preview.removed_names == []
    assert none_report.exclusion_preview.retained_names == ["search_知识", "ping_tool"]
    assert none_report.exclusion_preview.retained_bytes == expected_all_bytes
    assert none_report.exclusion_preview.bytes_saved == 0
    assert none_report.exclusion_preview.reduction_percent == 0.0

    # Unknown and repeated exclusions (counted once)
    mixed_report = analyze_catalog(
        tools,
        exclude_names=["ping_tool", "missing_a", "ping_tool", "missing_a", "missing_b"],
    )
    mixed = mixed_report.exclusion_preview
    assert mixed.requested_names == ["ping_tool", "missing_a", "missing_b"]
    assert mixed.removed_names == ["ping_tool"]
    assert mixed.retained_names == ["search_知识"]
    assert mixed.unknown_names == ["missing_a", "missing_b"]
    assert mixed.duplicate_exclusions == ["ping_tool", "missing_a"]
    assert mixed.removed_tool_count == 1
    assert mixed.retained_tool_count == 1

    # Remove every tool -> compact empty array [] occupies exactly 2 bytes
    all_removed = analyze_catalog(tools, exclude_names=["search_知识", "ping_tool"])
    empty_preview = all_removed.exclusion_preview
    assert empty_preview.removed_names == ["search_知识", "ping_tool"]
    assert empty_preview.retained_names == []
    assert empty_preview.removed_tool_count == 2
    assert empty_preview.retained_tool_count == 0
    assert empty_preview.retained_bytes == 2
    assert empty_preview.bytes_saved == expected_all_bytes - 2
    assert empty_preview.reduction_percent == round(((expected_all_bytes - 2) / expected_all_bytes) * 100, 2)


def test_empty_catalog_is_supported_with_two_byte_array() -> None:
    payload = {"jsonrpc": "2.0", "id": 1, "result": {"tools": [], "nextCursor": None}}
    tools = parse_tools_list_json(json.dumps(payload))
    report = analyze_catalog(tools, exclude_names=["nonexistent"])

    assert report.catalog.tool_count == 0
    assert report.catalog.compact_array_bytes == 2
    assert report.top_tools == []
    assert report.exclusion_preview.original_bytes == 2
    assert report.exclusion_preview.retained_bytes == 2
    assert report.exclusion_preview.bytes_saved == 0
    assert report.exclusion_preview.reduction_percent == 0.0
    assert report.exclusion_preview.unknown_names == ["nonexistent"]


def test_top_ten_ranking_uses_stable_name_tie_break_and_includes_all_fields() -> None:
    # 12 tools: 10 equal-sized tools inserted out of alphabetical order, plus 1 larger via extra field and 1 smaller.
    equal_tools = [
        {"name": f"tool_{suffix}", "description": "same", "inputSchema": {"type": "object"}}
        for suffix in reversed("abcdefghij")
    ]
    extra_field_tool = {
        "name": "tool_extra",
        "description": "same",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "customExtra": {"nested": [1, 2, 3, 4, 5]},
    }
    small_tool = {"name": "a_tiny", "inputSchema": {"type": "object"}}
    tools = [*equal_tools, extra_field_tool, small_tool]

    report = analyze_catalog(tools)
    assert len(report.top_tools) == 10
    assert report.top_tools[0].name == "tool_extra"
    assert report.top_tools[0].bytes == len(compact_json_bytes(extra_field_tool))
    # Remaining 9 slots are the alphabetically first 9 of the 10 tied tools (tool_a..tool_i).
    assert [entry.name for entry in report.top_tools[1:]] == [f"tool_{ch}" for ch in "abcdefghi"]


@pytest.mark.parametrize(
    ("raw_input", "expected_fragment"),
    [
        ("{not valid json", "Invalid JSON"),
        ('{"result": {"tools": [{"name": "a", "inputSchema": {}, "score": NaN}]}}', "Invalid JSON constant"),
        ("[]", "top-level JSON object"),
        ('{"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "secret_err"}}', "error response"),
        ('{"jsonrpc": "2.0", "id": 1}', "Missing or invalid 'result'"),
        ('{"result": {"tools": "not-a-list"}}', "Missing or invalid 'result.tools'"),
        ('{"result": {"tools": [], "nextCursor": "page-2"}}', "Incomplete paginated"),
        ('{"result": {"tools": [], "nextCursor": ""}}', "Incomplete paginated"),
        ('{"result": {"tools": [], "nextCursor": 123}}', "Incomplete paginated"),
        ('{"result": {"tools": ["bad"]}}', "Tool definition at index 0 must be a JSON object."),
        (
            '{"result": {"tools": [{"description": "SECRET_BODY", "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'name' is required and must be a non-empty string.",
        ),
        (
            '{"result": {"tools": [{"name": "   ", "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'name' is required and must be a non-empty string.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup"}]}}',
            "Tool definition at index 0: field 'inputSchema' is required and must be a JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": null}]}}',
            "Tool definition at index 0: field 'inputSchema' is required and must be a JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": ["SECRET_BODY"]}]}}',
            "Tool definition at index 0: field 'inputSchema' is required and must be a JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": "SECRET_BODY"}]}}',
            "Tool definition at index 0: field 'inputSchema' is required and must be a JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "ok", "inputSchema": {"type": "object"}}, {"name": "bad", "description": 12, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 1: field 'description' must be a string or null.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {}}]}}',
            "Tool definition at index 0: field 'inputSchema.type' must be 'object'.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "string"}}]}}',
            "Tool definition at index 0: field 'inputSchema.type' must be 'object'.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "properties": 1}}]}}',
            "Tool definition at index 0: field 'inputSchema.properties' must be a JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "properties": {"SECRET_BODY": "bad"}}}]}}',
            "Tool definition at index 0: field 'inputSchema.properties' must map keys to JSON Schema objects or booleans.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "required": "SECRET_BODY"}}]}}',
            "Tool definition at index 0: field 'inputSchema.required' must be a JSON array of unique strings.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "required": [1]}}]}}',
            "Tool definition at index 0: field 'inputSchema.required' must be a JSON array of unique strings.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "required": [true]}}]}}',
            "Tool definition at index 0: field 'inputSchema.required' must be a JSON array of unique strings.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "required": ["x", "x"]}}]}}',
            "Tool definition at index 0: field 'inputSchema.required' must be a JSON array of unique strings.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "required": ["SECRET_BODY", "SECRET_BODY"]}}]}}',
            "Tool definition at index 0: field 'inputSchema.required' must be a JSON array of unique strings.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "additionalProperties": "SECRET_BODY"}}]}}',
            "Tool definition at index 0: field 'inputSchema.additionalProperties' must be a boolean or JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "$defs": ["SECRET_BODY"]}}]}}',
            "Tool definition at index 0: field 'inputSchema.$defs' must be a JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "definitions": {"SECRET_BODY": 7}}}]}}',
            "Tool definition at index 0: field 'inputSchema.definitions' must map keys to JSON Schema objects or booleans.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "title": 123}}]}}',
            "Tool definition at index 0: field 'inputSchema.title' must be a string.",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": {"type": "object", "description": ["SECRET_BODY"]}}]}}',
            "Tool definition at index 0: field 'inputSchema.description' must be a string.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "title": 99, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'title' must be a string or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "outputSchema": ["SECRET_BODY"], "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'outputSchema' must be a JSON object or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "outputSchema": {"type": "array"}, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'outputSchema.type' must be 'object'.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "outputSchema": {"type": "object", "properties": 1}, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'outputSchema.properties' must be a JSON object.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "outputSchema": {"type": "object", "required": [1]}, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'outputSchema.required' must be a JSON array of unique strings.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "outputSchema": {"type": "object", "required": ["SECRET_BODY", "SECRET_BODY"]}, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'outputSchema.required' must be a JSON array of unique strings.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "_meta": "SECRET_BODY", "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field '_meta' must be a JSON object or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "annotations": "SECRET_BODY", "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'annotations' must be a JSON object or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "annotations": {"title": 7}, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'annotations.title' must be a string or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "annotations": {"readOnlyHint": "yes"}, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'annotations.readOnlyHint' must be a boolean or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "icons": "SECRET_BODY", "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'icons' must be a JSON array or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "icons": [{}], "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'icons[0].src' is required and must be a string.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "icons": [{"src": "https://example.invalid/i.png", "sizes": [48]}], "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'icons[0].sizes' must be a JSON array of strings or null.",
        ),
        (
            '{"result": {"tools": [{"name": "bad", "execution": {"taskSupport": "SECRET_BODY"}, "inputSchema": {"type": "object"}}]}}',
            "Tool definition at index 0: field 'execution.taskSupport' must be one of 'forbidden', 'optional', 'required', or null.",
        ),
        (
            '{"result": {"tools": [{"name": "dup", "inputSchema": {"type": "object"}}, {"name": "dup", "inputSchema": {"type": "object"}}]}}',
            "Duplicate tool name(s) in result.tools: dup",
        ),
    ],
)
def test_validation_rejects_malformed_paginated_and_duplicate_inputs(raw_input: str, expected_fragment: str) -> None:
    with pytest.raises(CatalogValidationError, match=re.escape(expected_fragment)) as exc_info:
        parse_tools_list_json(raw_input)
    message = str(exc_info.value)
    assert "secret_err" not in message
    assert "SECRET_BODY" not in message


def test_validation_accepts_full_mcp_tool_optional_fields_and_extras() -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": "rich_tool",
                    "title": "Rich Tool",
                    "description": "Valid typed fields plus allowed extra keys.",
                    "inputSchema": {
                        "type": "object",
                        "title": "RichInput",
                        "description": "Schema description",
                        "properties": {"q": {"type": "string"}, "flag": True},
                        "required": ["q"],
                        "additionalProperties": False,
                        "$defs": {"Item": {"type": "object"}, "Never": False},
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {"ok": {"type": "boolean"}},
                        "required": ["ok"],
                        "additionalProperties": {"type": "string"},
                        "definitions": {"Meta": {"type": "object"}},
                    },
                    "annotations": {
                        "title": "Hint Title",
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": False,
                        "extraHint": 1,
                    },
                    "icons": [
                        {
                            "src": "https://example.invalid/icon.svg",
                            "mimeType": "image/svg+xml",
                            "sizes": ["48x48"],
                            "extraIconField": True,
                        }
                    ],
                    "execution": {"taskSupport": "optional", "extraExec": "ok"},
                    "_meta": {"owner": "mcp"},
                    "customExtra": {"counted": True},
                },
                {
                    "name": "nullable_tool",
                    "title": None,
                    "description": None,
                    "inputSchema": {"type": "object"},
                    "outputSchema": None,
                    "annotations": None,
                    "icons": None,
                    "execution": None,
                    "_meta": None,
                },
            ]
        },
    }
    tools = parse_tools_list_json(json.dumps(payload))
    assert [tool["name"] for tool in tools] == ["rich_tool", "nullable_tool"]


def test_text_and_json_outputs_match_and_redact_descriptions_and_schemas() -> None:
    description_marker = "CONFIDENTIAL_DESCRIPTION_MARKER_9911"
    schema_marker = "CONFIDENTIAL_SCHEMA_BODY_MARKER_8822"
    meta_marker = "CONFIDENTIAL_META_MARKER_7733"
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": "tool_one",
                    "description": description_marker,
                    "inputSchema": {"type": "object", "properties": {schema_marker: {"type": "string"}}},
                    "_meta": {"tag": meta_marker},
                },
                {
                    "name": "tool_two",
                    "description": "another body that must stay hidden",
                    "inputSchema": {"type": "object"},
                },
            ]
        },
    }
    tools = parse_tools_list_json(json.dumps(payload))
    report = analyze_catalog(tools, exclude_names=["tool_one", "tool_one", "ghost"])

    rendered_json = format_report_json(report)
    rendered_text = format_report_text(report)
    parsed = json.loads(rendered_json)

    # Privacy/redaction: neither output leaks descriptions, schema bodies, or extra field content.
    for forbidden in (description_marker, schema_marker, meta_marker, "another body that must stay hidden"):
        assert forbidden not in rendered_json
        assert forbidden not in rendered_text

    # Token estimate assumptions and non-billing caveat appear in both outputs.
    for output in (rendered_json, rendered_text):
        assert "utf8_bytes_div_4_ceil" in output
        assert "ceil(compact_utf8_bytes / 4)" in output
        assert "not measured model usage or billing savings" in output
        assert "host tool loading" in output

    # Key measurements and lists match between JSON and text.
    preview = parsed["exclusion_preview"]
    assert f"Tool count: {parsed['catalog']['tool_count']}" in rendered_text
    assert f"Compact tools array: {parsed['catalog']['compact_array_bytes']:,} UTF-8 bytes" in rendered_text
    assert f"Estimated tokens: {parsed['catalog']['estimated_tokens']:,}" in rendered_text
    assert (
        f"Compact tools array: {preview['original_bytes']:,} -> {preview['retained_bytes']:,} UTF-8 bytes "
        f"(saved {preview['bytes_saved']:,} bytes, {preview['reduction_percent']:.2f}%)"
    ) in rendered_text
    assert "Removed tools (1): tool_one" in rendered_text
    assert "Retained tools (1): tool_two" in rendered_text
    assert "Unknown exclusions (1): ghost" in rendered_text
    assert "Repeated exclusions counted once (1): tool_one" in rendered_text


def test_cli_report_runs_offline_with_stdlib_only_leaves_file_unchanged(tmp_path: Path) -> None:
    payload = _two_tool_unicode_payload()
    input_file = tmp_path / "catalog.json"
    raw_content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    input_file.write_text(raw_content, encoding="utf-8")
    before_bytes = input_file.read_bytes()

    exclude_file = tmp_path / "exclude.txt"
    exclude_file.write_text("# comment line\n\n  ping_tool  \nunknown_tool\n", encoding="utf-8")

    # Run with -I (isolated mode) so third-party / project packages are unreachable.
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT_PATH),
            "report",
            str(input_file),
            "--exclude-file",
            str(exclude_file),
            "--exclude",
            "ping_tool",
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    data = json.loads(completed.stdout)
    assert data["catalog"]["tool_count"] == 2
    assert data["exclusion_preview"]["removed_names"] == ["ping_tool"]
    assert data["exclusion_preview"]["retained_names"] == ["search_知识"]
    assert data["exclusion_preview"]["unknown_names"] == ["unknown_tool"]
    assert data["exclusion_preview"]["duplicate_exclusions"] == ["ping_tool"]
    # Input file is completely untouched.
    assert input_file.read_bytes() == before_bytes

    # Also verify stdin ('-') works in isolated stdlib-only mode.
    stdin_run = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), "report", "-", "--json"],
        input=raw_content,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert stdin_run.returncode == 0, stdin_run.stderr
    assert json.loads(stdin_run.stdout)["catalog"]["tool_count"] == 2


def test_cli_report_returns_exit_code_2_for_missing_or_invalid_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "does-not-exist.json"
    assert main(["report", str(missing)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Failed to read catalog file" in captured.err

    # Directory path instead of file.
    assert main(["report", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Failed to read catalog file" in captured.err

    bad_utf8 = tmp_path / "bad.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    assert main(["report", str(bad_utf8)]) == 2
    captured = capsys.readouterr()
    assert "Failed to decode catalog file" in captured.err

    # Valid UTF-8 JSON carrying an escaped unpaired UTF-16 surrogate must exit 2 without leaking content.
    surrogate_file = tmp_path / "surrogate.json"
    surrogate_file.write_text(
        (
            '{"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"bad_tool",'
            '"description":"\\ud800LEAK_MARKER_4455","inputSchema":{"type":"object"}}]}}'
        ),
        encoding="utf-8",
    )
    assert main(["report", str(surrogate_file)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unpaired Unicode surrogate" in captured.err
    assert "LEAK_MARKER_4455" not in captured.err


def test_cli_report_under_isolated_no_site_python_rejects_malformed_tool_fields(tmp_path: Path) -> None:
    missing_schema = tmp_path / "missing-schema.json"
    missing_schema.write_text('{"result":{"tools":[{"name":"lookup"}]}}', encoding="utf-8")
    missing_run = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT_PATH), "report", str(missing_schema), "--json"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert missing_run.returncode == 2
    assert missing_run.stdout == ""
    assert "index 0" in missing_run.stderr
    assert "inputSchema" in missing_run.stderr
    assert "lookup" not in missing_run.stderr

    bad_description = tmp_path / "bad-description.json"
    bad_description.write_text(
        '{"result":{"tools":[{"name":"lookup","description":12,"inputSchema":{"type":"object","x":"SECRET_SCHEMA"}}]}}',
        encoding="utf-8",
    )
    bad_desc_run = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT_PATH), "report", str(bad_description), "--json"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert bad_desc_run.returncode == 2
    assert bad_desc_run.stdout == ""
    assert "index 0" in bad_desc_run.stderr
    assert "description" in bad_desc_run.stderr
    assert "SECRET_SCHEMA" not in bad_desc_run.stderr
    assert "lookup" not in bad_desc_run.stderr

    bad_schema_props = tmp_path / "bad-schema-properties.json"
    bad_schema_props.write_text(
        '{"result":{"tools":[{"name":"lookup","inputSchema":{"type":"object","properties":1}}]}}',
        encoding="utf-8",
    )
    bad_props_run = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT_PATH), "report", str(bad_schema_props), "--json"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert bad_props_run.returncode == 2
    assert bad_props_run.stdout == ""
    assert "index 0" in bad_props_run.stderr
    assert "inputSchema.properties" in bad_props_run.stderr
    assert "lookup" not in bad_props_run.stderr

    dup_required = tmp_path / "dup-required.json"
    dup_required.write_text(
        '{"result":{"tools":[{"name":"lookup","inputSchema":{"type":"object","required":["dup_secret","dup_secret"]}}]}}',
        encoding="utf-8",
    )
    dup_required_run = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT_PATH), "report", str(dup_required), "--json"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert dup_required_run.returncode == 2
    assert dup_required_run.stdout == ""
    assert "index 0" in dup_required_run.stderr
    assert "inputSchema.required" in dup_required_run.stderr
    assert "unique strings" in dup_required_run.stderr
    assert "dup_secret" not in dup_required_run.stderr
    assert "lookup" not in dup_required_run.stderr


def test_cli_report_writes_utf8_under_cp1252_stdout_redirection(tmp_path: Path) -> None:
    catalog_file = tmp_path / "unicode-catalog.json"
    raw_payload = '{"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"查找","inputSchema":{"type":"object"}}]}}'
    catalog_file.write_text(raw_payload, encoding="utf-8")

    # Strip PYTHON* vars (including PYTHONUTF8) and force cp1252 stdio encoding without -I/-E.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    env["PYTHONIOENCODING"] = "cp1252"

    # Confirm the child interpreter actually starts with cp1252 stdout when redirected.
    probe = subprocess.run(
        [sys.executable, "-S", "-c", "import sys; print(sys.stdout.encoding)"],
        check=True,
        capture_output=True,
        env=env,
    )
    assert probe.stdout.decode("ascii").strip().lower() == "cp1252"

    # Default text output redirected to a file under PYTHONIOENCODING=cp1252.
    text_out = tmp_path / "report.txt"
    with text_out.open("wb") as handle:
        text_run = subprocess.run(
            [sys.executable, "-S", str(SCRIPT_PATH), "report", str(catalog_file)],
            check=False,
            stdout=handle,
            stderr=subprocess.PIPE,
            env=env,
        )
    assert text_run.returncode == 0, text_run.stderr
    assert text_run.stderr == b""
    text_bytes = text_out.read_bytes()
    assert "查找".encode() in text_bytes
    text_content = text_bytes.decode("utf-8")
    assert "Tool count: 1" in text_content
    assert "   1  查找  " in text_content

    # --json output redirected to a file under PYTHONIOENCODING=cp1252.
    json_out = tmp_path / "report.json"
    with json_out.open("wb") as handle:
        json_run = subprocess.run(
            [sys.executable, "-S", str(SCRIPT_PATH), "report", str(catalog_file), "--json"],
            check=False,
            stdout=handle,
            stderr=subprocess.PIPE,
            env=env,
        )
    assert json_run.returncode == 0, json_run.stderr
    assert json_run.stderr == b""
    json_bytes = json_out.read_bytes()
    assert "查找".encode() in json_bytes
    parsed = json.loads(json_bytes.decode("utf-8"))
    assert parsed["catalog"]["tool_count"] == 1
    assert [entry["name"] for entry in parsed["top_tools"]] == ["查找"]

    # Piped stdin + stdout under PYTHONIOENCODING=cp1252 works for both modes.
    pipe_run = subprocess.run(
        [sys.executable, "-S", str(SCRIPT_PATH), "report", "-", "--json"],
        input=raw_payload.encode("utf-8"),
        check=False,
        capture_output=True,
        env=env,
    )
    assert pipe_run.returncode == 0, pipe_run.stderr
    assert pipe_run.stderr == b""
    assert json.loads(pipe_run.stdout.decode("utf-8"))["top_tools"][0]["name"] == "查找"

    # Stderr diagnostics with Unicode file paths or duplicate Unicode tool names do not raise UnicodeEncodeError.
    missing_unicode = tmp_path / "查找-missing.json"
    missing_run = subprocess.run(
        [sys.executable, "-S", str(SCRIPT_PATH), "report", str(missing_unicode)],
        check=False,
        capture_output=True,
        env=env,
    )
    assert missing_run.returncode == 2
    assert missing_run.stdout == b""
    assert "查找-missing.json" in missing_run.stderr.decode("utf-8")

    dup_unicode = tmp_path / "dup-unicode.json"
    dup_unicode.write_text(
        '{"result":{"tools":[{"name":"查找","inputSchema":{"type":"object"}},{"name":"查找","inputSchema":{"type":"object"}}]}}',
        encoding="utf-8",
    )
    dup_run = subprocess.run(
        [sys.executable, "-S", str(SCRIPT_PATH), "report", str(dup_unicode)],
        check=False,
        capture_output=True,
        env=env,
    )
    assert dup_run.returncode == 2
    assert dup_run.stdout == b""
    assert "Duplicate tool name(s) in result.tools: 查找" in dup_run.stderr.decode("utf-8")

    # Also verify isolated -I -S stdlib-only invocation on the Unicode catalog in both modes.
    for extra_args in ([], ["--json"]):
        iso_run = subprocess.run(
            [sys.executable, "-I", "-S", str(SCRIPT_PATH), "report", str(catalog_file), *extra_args],
            check=False,
            capture_output=True,
        )
        assert iso_run.returncode == 0, iso_run.stderr
        assert "查找".encode() in iso_run.stdout


def test_format_report_text_aligns_cjk_tool_columns_by_display_width() -> None:
    tools = parse_tools_list_json(json.dumps(_two_tool_unicode_payload(), ensure_ascii=False))
    rendered = format_report_text(analyze_catalog(tools))
    table_lines = [line for line in rendered.splitlines() if line.startswith(("Rank", "   1", "   2"))]
    assert len(table_lines) == 3
    # "search_知识" has display width 11 (7 ASCII + 2 wide chars) while "ping_tool" has display width 9,
    # so "ping_tool" receives two extra padding spaces to align the byte count column.
    assert "   1  search_知识  " in table_lines[1]
    assert "   2  ping_tool    " in table_lines[2]


def test_cli_report_rejects_non_utf8_stdin_under_isolated_python() -> None:
    bad_stdin = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), "report", "-"],
        input=b'{"result":{"tools":[{"name":"\xff"}]}}',
        check=False,
        capture_output=True,
    )
    assert bad_stdin.returncode == 2
    assert bad_stdin.stdout == b""
    assert b"Failed to decode stdin as UTF-8" in bad_stdin.stderr


def test_export_and_report_roundtrip_on_real_powercontext_catalog(tmp_path: Path) -> None:
    full_export = tmp_path / "full-catalog.json"
    assert main(["export", "--output", str(full_export)]) == 0
    full_tools = parse_tools_list_json(full_export.read_text(encoding="utf-8"))
    assert len(full_tools) == len(server_mcp_tools())
    assert any(tool["name"] == "get_handoff_report" for tool in full_tools)

    # Default Server without opt-in get_handoff_report has one fewer tool.
    no_report_payload = build_export_payload(handoff_report_enabled=False)
    no_report_names = {tool["name"] for tool in no_report_payload["result"]["tools"]}
    assert "get_handoff_report" not in no_report_names
    assert len(no_report_names) == len(full_tools) - 1

    # Independently serialize the exported catalog before and after excluding its largest tool.
    baseline_report = analyze_catalog(full_tools)
    largest_name = baseline_report.top_tools[0].name
    expected_before = len(_independent_compact_utf8(full_tools))
    expected_after = len(_independent_compact_utf8([t for t in full_tools if t["name"] != largest_name]))

    preview_report = analyze_catalog(full_tools, exclude_names=[largest_name])
    assert preview_report.catalog.tool_count == len(full_tools)
    assert preview_report.catalog.compact_array_bytes == expected_before
    assert preview_report.exclusion_preview.retained_tool_count == len(full_tools) - 1
    assert preview_report.exclusion_preview.retained_bytes == expected_after
    assert preview_report.exclusion_preview.bytes_saved == expected_before - expected_after

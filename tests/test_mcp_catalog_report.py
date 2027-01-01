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

"""Behavior tests for offline MCP tool catalog reporting and exclusion preview."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import mcp_catalog
import mcp_catalog_report
import pydantic
import pytest
from mcp.types import Tool

REPO_ROOT = Path(__file__).resolve().parents[1]
REPORT_SCRIPT = REPO_ROOT / "scripts" / "mcp_catalog_report.py"


def _compact_utf8_bytes(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _two_tool_unicode_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": "catalog",
        "result": {
            "_meta": {"source": "catalog-secret"},
            "tools": [
                {
                    "name": "search_记忆",
                    "title": "搜索记忆",
                    "description": "检索跨会话项目记忆与上下文摘要。",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string", "description": "搜索关键词"}},
                        "required": ["query"],
                    },
                    "outputSchema": {"type": "object", "properties": {"data": True}},
                    "annotations": {"readOnlyHint": True},
                    "icons": [{"src": "https://example.org/search.png", "sizes": ["48x48"]}],
                    "execution": {"taskSupport": "optional"},
                    "_meta": {"visibility": "internal-marker-do-not-leak"},
                },
                {
                    "name": "save_note",
                    "description": "Store one note.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                    },
                    "x-extension": {"hiddenField": "extension-secret-body"},
                },
            ],
        },
    }


def test_two_tool_unicode_independent_totals_and_single_exclusion() -> None:
    payload = _two_tool_unicode_payload()
    snapshot = copy.deepcopy(payload)
    tools = payload["result"]["tools"]

    expected_before = _compact_utf8_bytes(tools)
    expected_unicode_tool = _compact_utf8_bytes(tools[0])
    expected_ascii_tool = _compact_utf8_bytes(tools[1])
    expected_after = _compact_utf8_bytes([tools[1]])
    expected_diff = expected_before - expected_after
    expected_pct = round(expected_diff / expected_before * 100.0, 2)

    report = mcp_catalog_report.analyze_catalog(payload, exclude=["search_记忆"])

    assert payload == snapshot
    assert report.tool_count == 2
    assert report.total_bytes == expected_before
    assert [(item.name, item.bytes) for item in report.largest_tools] == [
        ("search_记忆", expected_unicode_tool),
        ("save_note", expected_ascii_tool),
    ]

    preview = report.exclusion_preview
    assert preview.removed_count == 1
    assert preview.retained_count == 1
    assert preview.removed_names == ("search_记忆",)
    assert preview.retained_names == ("save_note",)
    assert preview.unknown_names == ()
    assert preview.duplicate_exclusions == ()
    assert preview.after_bytes == expected_after
    # Removing one entry from a two-tool array also removes one comma delimiter.
    assert preview.byte_difference == expected_diff == expected_unicode_tool + 1
    assert preview.reduction_percent == expected_pct


def test_sizes_match_hand_written_compact_literal_for_escaped_pretty_input() -> None:
    before_literal = (
        '[{"name":"search_记忆","description":"记忆 é","inputSchema":{"type":"object"}},'
        '{"name":"b","inputSchema":{"type":"object"}}]'
    )
    after_literal = '[{"name":"search_记忆","description":"记忆 é","inputSchema":{"type":"object"}}]'
    escaped_pretty = json.dumps({"result": {"tools": json.loads(before_literal)}}, indent=2, ensure_ascii=True)
    assert "\\u8bb0" in escaped_pretty

    report = mcp_catalog_report.analyze_catalog(mcp_catalog_report.parse_catalog_json(escaped_pretty), exclude=["b"])

    assert report.total_bytes == len(before_literal.encode("utf-8"))
    assert report.exclusion_preview.after_bytes == len(after_literal.encode("utf-8"))
    assert report.exclusion_preview.byte_difference == len(',{"name":"b","inputSchema":{"type":"object"}}')


def test_exclusion_edge_cases_no_exclusions_unknown_duplicates_and_remove_all() -> None:
    payload = _two_tool_unicode_payload()
    tools = payload["result"]["tools"]
    expected_before = _compact_utf8_bytes(tools)

    none_report = mcp_catalog_report.analyze_catalog(payload)
    none_preview = none_report.exclusion_preview
    assert none_preview.removed_names == ()
    assert none_preview.retained_names == ("save_note", "search_记忆")
    assert none_preview.retained_count == 2
    assert none_preview.after_bytes == expected_before
    assert none_preview.byte_difference == 0
    assert none_preview.reduction_percent == 0.0
    assert none_preview.unknown_names == ()
    assert none_preview.duplicate_exclusions == ()

    mixed_report = mcp_catalog_report.analyze_catalog(
        payload,
        exclude=["save_note", "ghost_b", "save_note", "ghost_a", "ghost_b"],
    )
    mixed_preview = mixed_report.exclusion_preview
    assert mixed_preview.duplicate_exclusions == ("ghost_b", "save_note")
    assert mixed_preview.unknown_names == ("ghost_a", "ghost_b")
    assert mixed_preview.removed_names == ("save_note",)
    assert mixed_preview.retained_names == ("search_记忆",)
    assert mixed_preview.removed_count == 1
    assert mixed_preview.retained_count == 1
    assert mixed_preview.after_bytes == _compact_utf8_bytes([tools[0]])

    all_report = mcp_catalog_report.analyze_catalog(payload, exclude=["search_记忆", "save_note"])
    all_preview = all_report.exclusion_preview
    assert all_preview.removed_count == 2
    assert all_preview.retained_count == 0
    assert all_preview.removed_names == ("save_note", "search_记忆")
    assert all_preview.retained_names == ()
    assert all_preview.after_bytes == 2
    assert all_preview.byte_difference == expected_before - 2
    assert all_preview.reduction_percent == round((expected_before - 2) / expected_before * 100.0, 2)


def test_empty_catalog_with_absent_or_null_cursor() -> None:
    for result_obj in ({"tools": []}, {"tools": [], "nextCursor": None}):
        report = mcp_catalog_report.analyze_catalog({"result": result_obj}, exclude=["missing_tool"])
        assert report.tool_count == 0
        assert report.total_bytes == 2
        assert report.largest_tools == ()
        assert report.exclusion_preview.after_bytes == 2
        assert report.exclusion_preview.byte_difference == 0
        assert report.exclusion_preview.reduction_percent == 0.0
        assert report.exclusion_preview.unknown_names == ("missing_tool",)
        assert report.exclusion_preview.removed_names == ()
        assert report.exclusion_preview.retained_names == ()


def test_top_ten_ranking_and_stable_name_tie_break() -> None:
    # Ten equal-sized tools in reverse name order compete for nine slots behind the largest.
    schema = {"type": "object"}
    tools = [{"name": "z_small", "inputSchema": schema}]
    for suffix in reversed([f"eq_{i:02d}" for i in range(10)]):
        tools.append({"name": suffix, "description": "x" * 20, "inputSchema": schema})
    tools.append({"name": "a_huge", "description": "y" * 80, "inputSchema": schema})

    report = mcp_catalog_report.analyze_catalog({"result": {"tools": tools}})
    assert report.tool_count == 12
    assert len(report.largest_tools) == 10
    assert [entry.name for entry in report.largest_tools] == [
        "a_huge",
        "eq_00",
        "eq_01",
        "eq_02",
        "eq_03",
        "eq_04",
        "eq_05",
        "eq_06",
        "eq_07",
        "eq_08",
    ]


@pytest.mark.parametrize(
    ("raw_input", "expected_fragment"),
    [
        ("{invalid json", "Malformed JSON"),
        ('{"result": {"tools": [NaN]}}', "non-standard constant"),
        ("[]", "top-level JSON value must be an object"),
        ('{"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "secret"}}', "error response"),
        ('{"error": null, "result": {"tools": []}}', "error response"),
        ('{"jsonrpc": "2.0", "id": 1}', "missing 'result'"),
        ('{"result": []}', "'result' must be a JSON object"),
        ('{"result": {}}', "'result.tools' must be a JSON array"),
        ('{"result": {"tools": "not-a-list"}}', "'result.tools' must be a JSON array"),
        ('{"result": {"tools": [], "_meta": "secret"}}', "result._meta"),
        ('{"result": {"tools": [], "nextCursor": "page-2-token"}}', "Incomplete paginated"),
        ('{"result": {"tools": [], "nextCursor": ""}}', "Incomplete paginated"),
        ('{"result": {"tools": [], "nextCursor": 123}}', "'result.nextCursor' must be a string or null"),
        ('{"result": {"tools": ["not-an-object"]}}', "result.tools[0]"),
        ('{"result": {"tools": [{"description": "no name"}]}}', "Invalid tool name at result.tools[0]"),
        ('{"result": {"tools": [{"name": "   "}]}}', "Invalid tool name at result.tools[0]"),
        ('{"result": {"tools": [{"name": "a"}]}}', "result.tools[0]: 'inputSchema' must be a JSON object"),
        (
            '{"result": {"tools": [{"name": "a", "inputSchema": "secret"}]}}',
            "result.tools[0]: 'inputSchema' must be a JSON object",
        ),
        (
            '{"result": {"tools": [{"name": "dup_b", "inputSchema": {"type": "object"}}, '
            '{"name": "dup_a", "inputSchema": {"type": "object"}}, '
            '{"name": "dup_b", "inputSchema": {"type": "object"}}, '
            '{"name": "dup_a", "inputSchema": {"type": "object"}}]}}',
            "Duplicate tool name(s) in result.tools: dup_a, dup_b",
        ),
        ('{"result": {"nextCursor": "page-2-token", "tools": [], "nextCursor": null}}', "repeats a member name"),
        ('{"result": {"tools": [{"name": "a", "description": "secret"}], "tools": []}}', "repeats a member name"),
    ],
)
def test_rejects_malformed_duplicate_and_paginated_inputs(raw_input: str, expected_fragment: str) -> None:
    with pytest.raises(mcp_catalog_report.CatalogValidationError) as exc_info:
        payload = mcp_catalog_report.parse_catalog_json(raw_input)
        mcp_catalog_report.analyze_catalog(payload)
    error_text = str(exc_info.value)
    assert expected_fragment in error_text
    # Actionable errors must not echo raw cursor tokens or error message bodies.
    assert "page-2-token" not in error_text
    assert "secret" not in error_text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("inputSchema", {}),
        ("inputSchema", {"type": "string"}),
        ("outputSchema", "secret"),
        ("outputSchema", {}),
        ("outputSchema", {"type": "array"}),
    ],
)
def test_rejects_invalid_tool_fields(field: str, value: object) -> None:
    tool = {"name": "a", "inputSchema": {"type": "object"}, field: value}
    with pytest.raises(mcp_catalog_report.CatalogValidationError) as error:
        mcp_catalog_report.analyze_catalog({"result": {"tools": [tool]}})
    assert "result.tools[0]" in str(error.value)
    assert field in str(error.value)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("description", [12345, {"secret": 1}, ["secret"], True])
def test_rejects_non_string_description_without_echoing_value(description: object) -> None:
    schema = {"type": "object"}
    tools = [
        {"name": "ok_text", "description": "valid", "inputSchema": schema},
        {"name": "ok_null", "description": None, "inputSchema": schema},
        {"name": "bad", "description": description, "inputSchema": schema},
    ]
    with pytest.raises(mcp_catalog_report.CatalogValidationError) as error:
        mcp_catalog_report.analyze_catalog({"result": {"tools": tools}})
    message = str(error.value)
    assert "result.tools[2]: 'description' must be a string or null" in message
    assert "secret" not in message
    assert "12345" not in message
    assert "True" not in message

    report = mcp_catalog_report.analyze_catalog({"result": {"tools": tools[:2]}})
    assert report.tool_count == 2


_SECRET_VALUES = ("secret", "discard", "12345")


@pytest.mark.parametrize(
    ("members", "path"),
    [
        ({"annotations": "discard"}, "annotations"),
        ({"annotations": ["secret"]}, "annotations"),
        ({"title": 12345}, "title"),
        ({"title": {"secret": 1}}, "title"),
        ({"icons": "secret"}, "icons"),
        ({"icons": {"secret": 1}}, "icons"),
        ({"_meta": "secret"}, "_meta"),
        ({"_meta": ["secret"]}, "_meta"),
        ({"execution": "secret"}, "execution"),
        ({"execution": ["secret"]}, "execution"),
        ({"annotations": {"title": ["secret"]}}, "annotations.title"),
        ({"annotations": {"readOnlyHint": "secret"}}, "annotations.readOnlyHint"),
        ({"annotations": {"destructiveHint": 12345}}, "annotations.destructiveHint"),
        ({"annotations": {"idempotentHint": ["secret"]}}, "annotations.idempotentHint"),
        ({"annotations": {"openWorldHint": {"secret": True}}}, "annotations.openWorldHint"),
        ({"icons": ["secret"]}, "icons[0]"),
        ({"icons": [{}]}, "icons[0]"),
        ({"icons": [{"src": "https://example.org/a.png"}, {"src": 12345}]}, "icons[1]"),
        ({"icons": [{"src": "a.png", "mimeType": ["secret"]}]}, "icons[0].mimeType"),
        ({"icons": [{"src": "a.png", "sizes": "secret"}]}, "icons[0].sizes"),
        ({"icons": [{"src": "a.png", "sizes": ["48x48", 12345]}]}, "icons[0].sizes"),
        ({"execution": {"taskSupport": "secret"}}, "execution.taskSupport"),
    ],
)
def test_rejects_optional_tool_members_the_mcp_tool_model_rejects(members: dict[str, Any], path: str) -> None:
    bad_tool = {"name": "bad", "inputSchema": {"type": "object"}, **members}
    with pytest.raises(pydantic.ValidationError):
        Tool.model_validate(bad_tool)

    tools = [{"name": "ok", "inputSchema": {"type": "object"}}, bad_tool]
    with pytest.raises(mcp_catalog_report.CatalogValidationError) as error:
        mcp_catalog_report.analyze_catalog({"result": {"tools": tools}})
    message = str(error.value)
    assert message.startswith(f"Invalid tool definition at result.tools[1]: '{path}' must be ")
    for raw in _SECRET_VALUES:
        assert raw not in message


def test_accepts_null_empty_lax_and_extension_optional_members_the_mcp_tool_model_accepts() -> None:
    schema = {"type": "object"}
    tools = [
        {
            "name": "all_null",
            "inputSchema": schema,
            **dict.fromkeys(("title", "description", "outputSchema", "annotations", "icons", "_meta", "execution")),
        },
        {"name": "all_empty", "title": "", "inputSchema": schema, "annotations": {}, "icons": [], "_meta": {}},
        {
            "name": "nested_null",
            "inputSchema": schema,
            "annotations": dict.fromkeys((
                "title",
                "readOnlyHint",
                "destructiveHint",
                "idempotentHint",
                "openWorldHint",
                "x-hint",
            )),
            "icons": [{"src": "", "mimeType": None, "sizes": None, "theme": "dark"}],
            "execution": {"taskSupport": None, "x-mode": 1},
        },
        {
            "name": "lax_and_extensions",
            "inputSchema": schema,
            "annotations": {"readOnlyHint": "true", "destructiveHint": 0, "idempotentHint": 1.0, "openWorldHint": "No"},
            "icons": [{"src": "icon.svg", "mimeType": "image/svg+xml", "sizes": []}],
            "execution": {"taskSupport": "required"},
            "x-extension": ["any", {"json": None}],
        },
    ]
    for tool in tools:
        Tool.model_validate(tool)

    report = mcp_catalog_report.analyze_catalog({"result": {"tools": tools}})
    assert report.tool_count == len(tools)


def test_cli_rejects_non_object_annotations_without_echoing_value(tmp_path: Path) -> None:
    catalog_file = tmp_path / "catalog.json"
    catalog_file.write_text(
        '{"result":{"tools":[{"name":"lookup","inputSchema":{"type":"object"},"annotations":"discard"}]}}',
        encoding="utf-8",
    )
    run = subprocess.run(
        [sys.executable, "-I", "-S", str(REPORT_SCRIPT), str(catalog_file)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert run.returncode == 1
    assert "Invalid tool definition at result.tools[0]: 'annotations' must be a JSON object or null." in run.stderr
    assert "discard" not in run.stderr
    assert not run.stdout


@pytest.mark.parametrize("field", ["inputSchema", "outputSchema"])
@pytest.mark.parametrize(
    ("keyword", "value"),
    [
        ("properties", []),
        ("properties", {"secret": "string"}),
        ("required", "secret"),
        ("required", ["secret", {}]),
        ("required", ["secret", "secret"]),
    ],
)
def test_rejects_invalid_schema_fields(field: str, keyword: str, value: object) -> None:
    tool = {"name": "a", "inputSchema": {"type": "object"}, field: {"type": "object", keyword: value}}
    with pytest.raises(mcp_catalog_report.CatalogValidationError) as error:
        mcp_catalog_report.analyze_catalog({"result": {"tools": [tool]}})
    assert f"result.tools[0].{field}.{keyword}" in str(error.value)
    assert "secret" not in str(error.value)


def test_human_readable_and_json_parity_and_no_source_content_leak(tmp_path: Path) -> None:
    payload = _two_tool_unicode_payload()
    catalog_file = tmp_path / "catalog.json"
    original_content = json.dumps(payload, indent=4, ensure_ascii=False) + "\n"
    catalog_file.write_text(original_content, encoding="utf-8")

    # -I -S with a bare environment proves the report runs on the standard library alone.
    clean_env = {"PATH": os.environ.get("PATH", ""), "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}
    args_base = [
        sys.executable,
        "-I",
        "-S",
        str(REPORT_SCRIPT),
        str(catalog_file),
        "--exclude",
        "search_记忆",
        "--exclude",
        "search_记忆",
        "--exclude",
        "unknown_tool",
    ]
    json_run = subprocess.run(
        [*args_base, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=clean_env,
        check=False,
    )
    text_run = subprocess.run(
        args_base,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=clean_env,
        check=False,
    )

    assert json_run.returncode == 0, json_run.stderr
    assert text_run.returncode == 0, text_run.stderr
    assert catalog_file.read_text(encoding="utf-8") == original_content

    data = json.loads(json_run.stdout)
    text = text_run.stdout

    assert f"Tool count: {data['tool_count']}" in text
    assert f"Total compact UTF-8 bytes: {data['total_bytes']}" in text
    assert f"Estimated tokens (tools array): {data['token_estimate']['tools_array_tokens']}" in text
    assert f"Method: {data['token_estimate']['method']}" in text
    assert data["token_estimate"]["assumptions"] in text
    assert data["token_estimate"]["caveat"] in text
    assert "not measured model usage" in data["token_estimate"]["caveat"].lower()
    assert "billing savings" in data["token_estimate"]["caveat"].lower()
    assert "host loading" in data["token_estimate"]["caveat"].lower()
    assert "formatting" in data["token_estimate"]["caveat"].lower()
    assert "tokenization" in data["token_estimate"]["caveat"].lower()

    for entry in data["largest_tools"]:
        assert (
            f"{entry['name']}: {entry['bytes']} bytes "
            f"({entry['share_percent']:.2f}%, ~{entry['estimated_tokens']} est. tokens)"
        ) in text

    preview = data["exclusion_preview"]
    assert f"Before: {data['tool_count']} tools, {data['total_bytes']} bytes" in text
    assert f"After: {preview['retained_count']} tools, {preview['after_bytes']} bytes" in text
    assert (
        f"Byte difference: {preview['byte_difference']} bytes reduced ({preview['reduction_percent']:.2f}% reduction)"
        in text
    )
    assert f"Removed ({preview['removed_count']}): {', '.join(preview['removed_names'])}" in text
    assert f"Retained ({preview['retained_count']}): {', '.join(preview['retained_names'])}" in text
    assert (
        f"Unknown tool names [warning] ({len(preview['unknown_names'])}): {', '.join(preview['unknown_names'])}" in text
    )
    assert (
        f"Duplicate exclusions counted once ({len(preview['duplicate_exclusions'])}): "
        f"{', '.join(preview['duplicate_exclusions'])}" in text
    )

    for forbidden in (
        "检索跨会话项目记忆与上下文摘要",
        "Store one note.",
        "inputSchema",
        "搜索关键词",
        "internal-marker-do-not-leak",
        "catalog-secret",
        "extension-secret-body",
        str(catalog_file),
    ):
        assert forbidden not in json_run.stdout
        assert forbidden not in text_run.stdout


def test_cli_exclude_file_and_error_exit_code(tmp_path: Path) -> None:
    payload = _two_tool_unicode_payload()
    catalog_file = tmp_path / "catalog.json"
    catalog_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    exclude_file = tmp_path / "excludes.txt"
    # Windows editors may prepend a BOM; it must not become part of the first name.
    exclude_file.write_text("save_note\n# comment line\n\n", encoding="utf-8-sig")

    ok = subprocess.run(
        [sys.executable, "-I", str(REPORT_SCRIPT), str(catalog_file), "--exclude-file", str(exclude_file), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    data = json.loads(ok.stdout)
    assert data["exclusion_preview"]["removed_names"] == ["save_note"]
    assert data["exclusion_preview"]["retained_names"] == ["search_记忆"]

    missing = subprocess.run(
        [sys.executable, "-I", "-S", str(REPORT_SCRIPT), str(tmp_path / "does-not-exist.json")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert missing.returncode == 1
    assert "Unable to read catalog input" in missing.stderr
    assert not missing.stdout

    invalid_utf8 = tmp_path / "bad-utf8.json"
    invalid_utf8.write_bytes(b"\xff\xfe\xfd")
    bad_encoding = subprocess.run(
        [sys.executable, "-I", "-S", str(REPORT_SCRIPT), str(invalid_utf8)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert bad_encoding.returncode == 1
    assert "not valid UTF-8" in bad_encoding.stderr
    assert not bad_encoding.stdout

    stdin_run = subprocess.run(
        [sys.executable, "-I", "-S", str(REPORT_SCRIPT), "-", "--json"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert stdin_run.returncode == 0, stdin_run.stderr
    assert json.loads(stdin_run.stdout)["tool_count"] == 2


def test_real_local_catalog_export_matches_independent_serialization(tmp_path: Path) -> None:
    export_file = tmp_path / "local-mcp-tools.json"
    exit_code = mcp_catalog.main(["--handoff-report", "--output", str(export_file)])
    assert exit_code == 0

    exported = json.loads(export_file.read_text(encoding="utf-8"))
    exported_tools = exported["result"]["tools"]
    assert exported_tools
    exported_names = {tool["name"] for tool in exported_tools}
    assert "get_handoff_report" in exported_names

    base_report = mcp_catalog_report.analyze_catalog(exported)
    assert base_report.tool_count == len(exported_tools)
    assert base_report.total_bytes == _compact_utf8_bytes(exported_tools)
    assert len(base_report.largest_tools) == min(10, len(exported_tools))

    largest_name = min(exported_tools, key=lambda tool: (-_compact_utf8_bytes(tool), tool["name"]))["name"]
    assert base_report.largest_tools[0].name == largest_name
    preview_report = mcp_catalog_report.analyze_catalog(exported, exclude=[largest_name])
    remaining_tools = [tool for tool in exported_tools if tool["name"] != largest_name]

    expected_before = _compact_utf8_bytes(exported_tools)
    expected_after = _compact_utf8_bytes(remaining_tools)
    assert preview_report.total_bytes == expected_before
    assert preview_report.exclusion_preview.after_bytes == expected_after
    assert preview_report.exclusion_preview.byte_difference == expected_before - expected_after
    assert preview_report.exclusion_preview.removed_names == (largest_name,)
    assert preview_report.exclusion_preview.retained_count == len(exported_tools) - 1

    disabled_export = mcp_catalog.export_mcp_tools_list(handoff_report_enabled=False)
    disabled_names = {tool["name"] for tool in disabled_export["result"]["tools"]}
    assert "get_handoff_report" not in disabled_names
    assert disabled_names < exported_names


def test_cli_uses_utf8_regardless_of_locale_encoding(tmp_path: Path) -> None:
    payload = _two_tool_unicode_payload()
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "latin-1"}
    for source, stdin in ((str(tmp_path / "catalog.json"), None), ("-", raw)):
        (tmp_path / "catalog.json").write_bytes(raw)
        run = subprocess.run(
            [sys.executable, "-S", str(REPORT_SCRIPT), source, "--json"],
            input=stdin,
            capture_output=True,
            env=env,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        data = json.loads(run.stdout.decode("utf-8"))
        assert data["total_bytes"] == _compact_utf8_bytes(payload["result"]["tools"])
        assert {entry["name"] for entry in data["largest_tools"]} == {"search_记忆", "save_note"}

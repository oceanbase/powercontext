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

"""Behavior tests for offline MCP tool catalog size measurement and exclusion previews."""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path
from typing import Any

import check_mcp_catalog_size as catalog_size
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check_mcp_catalog_size.py"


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
                    "description": "搜索项目记忆 (含中文描述) SENTINEL_DESC_ALPHA",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"query": {"type": "string", "title": "SENTINEL_SCHEMA_ALPHA"}},
                    },
                    "x_extra": {"note": "SENTINEL_EXTRA_ALPHA"},
                },
                {
                    "name": "get_scope",
                    "description": "Fetch active scope SENTINEL_DESC_BETA",
                    "inputSchema": {"type": "object", "properties": {}},
                },
            ]
        },
    }


def _write_json(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_two_tool_unicode_independent_byte_verification() -> None:
    payload = _two_tool_payload()
    tools = payload["result"]["tools"]
    expected_before = _compact_bytes(tools)
    expected_after = _compact_bytes([tools[1]])
    expected_saved = expected_before - expected_after
    expected_pct = round((expected_saved / expected_before) * 100.0, 2)

    report = catalog_size.analyze_catalog(payload, exclude_names=["search_memory"])

    assert report.tool_count == 2
    assert report.total_utf8_bytes == expected_before
    assert [(item.name, item.utf8_bytes) for item in report.top_largest] == [
        ("search_memory", _compact_bytes(tools[0])),
        ("get_scope", _compact_bytes(tools[1])),
    ]

    preview = report.exclusion_preview
    assert preview.removed_names == ["search_memory"]
    assert preview.retained_names == ["get_scope"]
    assert preview.before_count == 2
    assert preview.after_count == 1
    assert preview.before_bytes == expected_before
    assert preview.after_bytes == expected_after
    assert preview.bytes_saved == expected_saved
    assert preview.percent_reduction == expected_pct
    assert preview.unknown_exclusions == []
    assert preview.duplicate_exclusions == []
    assert report.token_estimate.catalog_tokens == math.ceil(expected_before / 4)
    assert preview.estimated_tokens_after == math.ceil(expected_after / 4)


def test_top_ten_stable_name_tie_break() -> None:
    tools = [
        {"name": f"tool_{char}", "description": "x"}
        for char in ("l", "k", "j", "i", "h", "g", "f", "e", "d", "c", "b", "a")
    ]
    report = catalog_size.analyze_catalog({"result": {"tools": tools}})

    assert len(report.top_largest) == 10
    assert [item.name for item in report.top_largest] == [
        "tool_a",
        "tool_b",
        "tool_c",
        "tool_d",
        "tool_e",
        "tool_f",
        "tool_g",
        "tool_h",
        "tool_i",
        "tool_j",
    ]


def test_empty_catalog_reports_two_bytes() -> None:
    report = catalog_size.analyze_catalog({"result": {"tools": []}}, exclude_names=["missing"])

    assert report.tool_count == 0
    assert report.total_utf8_bytes == 2
    assert report.top_largest == []
    assert report.token_estimate.catalog_tokens == 1
    preview = report.exclusion_preview
    assert preview.before_bytes == 2
    assert preview.after_bytes == 2
    assert preview.bytes_saved == 0
    assert preview.percent_reduction == 0.0
    assert preview.unknown_exclusions == ["missing"]


def test_no_exclusions_duplicates_unknowns_and_remove_all() -> None:
    payload = _two_tool_payload()
    no_excl = catalog_size.analyze_catalog(payload)
    assert no_excl.exclusion_preview.removed_names == []
    assert no_excl.exclusion_preview.retained_names == ["search_memory", "get_scope"]
    assert no_excl.exclusion_preview.bytes_saved == 0
    assert no_excl.exclusion_preview.percent_reduction == 0.0

    mixed = catalog_size.analyze_catalog(
        payload,
        exclude_names=["search_memory", "search_memory", "ghost_tool", "ghost_tool"],
    )
    assert mixed.exclusion_preview.removed_names == ["search_memory"]
    assert mixed.exclusion_preview.unknown_exclusions == ["ghost_tool"]
    assert mixed.exclusion_preview.duplicate_exclusions == ["ghost_tool", "search_memory"]
    assert mixed.exclusion_preview.requested_names == ["search_memory", "ghost_tool"]

    removed_all = catalog_size.analyze_catalog(payload, exclude_names=["search_memory", "get_scope"])
    assert removed_all.exclusion_preview.after_count == 0
    assert removed_all.exclusion_preview.after_bytes == 2
    assert removed_all.exclusion_preview.retained_names == []
    assert removed_all.exclusion_preview.bytes_saved == removed_all.total_utf8_bytes - 2


@pytest.mark.parametrize(
    ("payload", "expected_fragment"),
    [
        ([], "Top-level JSON value must be an object"),
        ({}, "object at key 'result'"),
        ({"result": []}, "object at key 'result'"),
        ({"result": {"tools": [], "nextCursor": "page-2"}}, "Incomplete paginated"),
        ({"result": {"tools": [], "nextCursor": 123}}, "nextCursor"),
        ({"result": {}}, "list at 'result.tools'"),
        ({"result": {"tools": "not-a-list"}}, "list at 'result.tools'"),
        ({"result": {"tools": ["bad"]}}, r"result\.tools\[0\]"),
        ({"result": {"tools": [{"name": "   "}]}}, "non-empty string 'name'"),
        ({"result": {"tools": [{"name": "dup"}, {"name": "dup"}]}}, "Duplicate tool names"),
    ],
)
def test_rejects_malformed_and_paginated_payloads(payload: Any, expected_fragment: str) -> None:
    with pytest.raises(catalog_size.CatalogValidationError, match=expected_fragment):
        catalog_size.analyze_catalog(payload)


def test_cli_matching_text_and_json_no_content_leak_and_input_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_path = _write_json(tmp_path / "catalog.json", _two_tool_payload())
    original_bytes = input_path.read_bytes()
    exclude_file = tmp_path / "exclude.txt"
    exclude_file.write_text("# comment\n\nsearch_memory\nunknown_tool\nsearch_memory\n", encoding="utf-8")

    rc_json = catalog_size.main([str(input_path), "--exclude-file", str(exclude_file), "--format", "json"])
    assert rc_json == 0
    json_out = capsys.readouterr().out
    parsed = json.loads(json_out)

    rc_text = catalog_size.main([str(input_path), "--exclude-file", str(exclude_file), "--format", "text"])
    assert rc_text == 0
    text_out = capsys.readouterr().out

    assert input_path.read_bytes() == original_bytes

    preview = parsed["exclusion_preview"]
    assert f"Tool count: {parsed['tool_count']}" in text_out
    assert f"Total compact UTF-8 bytes: {parsed['total_utf8_bytes']}" in text_out
    assert f"Counts: {preview['before_count']} -> {preview['after_count']}" in text_out
    assert f"Compact UTF-8 bytes: {preview['before_bytes']} -> {preview['after_bytes']}" in text_out
    assert f"Bytes saved: {preview['bytes_saved']} ({preview['percent_reduction']:.2f}%)" in text_out
    assert parsed["token_estimate"]["method"] in text_out
    assert parsed["token_estimate"]["assumptions"] in text_out
    assert parsed["token_estimate"]["disclaimer"] in text_out
    assert "unknown_tool" in text_out
    assert "Duplicate exclusions (counted once): search_memory" in text_out

    for sentinel in ("SENTINEL_DESC_ALPHA", "SENTINEL_SCHEMA_ALPHA", "SENTINEL_EXTRA_ALPHA", "SENTINEL_DESC_BETA"):
        assert sentinel not in json_out
        assert sentinel not in text_out


def test_cli_invalid_json_returns_nonzero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not json", encoding="utf-8")

    rc = catalog_size.main([str(bad_file)])
    captured = capsys.readouterr()

    assert rc == 2
    assert "invalid JSON" in captured.err


def test_checker_uses_only_stdlib_no_powercontext_or_fastmcp_imports() -> None:
    tree = ast.parse(CHECK_SCRIPT.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    assert "powercontext" not in imported
    assert "fastmcp" not in imported
    assert "httpx" not in imported
    assert "requests" not in imported


def test_export_helper_envelope_accepted_by_checker() -> None:
    class _FakeTool:
        def __init__(self, name: str, description: str) -> None:
            self._payload = {
                "name": name,
                "description": description,
                "inputSchema": {"type": "object", "properties": {}},
            }

        def model_dump(self, *, mode: str, by_alias: bool, exclude_none: bool) -> dict[str, Any]:
            assert mode == "json"
            assert by_alias is True
            assert exclude_none is True
            return dict(self._payload)

    mcp_catalog = pytest.importorskip("mcp_catalog")
    envelope = mcp_catalog.build_tools_list_response([_FakeTool("alpha", "中文说明"), _FakeTool("beta", "ok")])
    report = catalog_size.analyze_catalog(envelope, exclude_names=["alpha"])

    assert report.tool_count == 2
    assert report.exclusion_preview.removed_names == ["alpha"]
    assert report.exclusion_preview.retained_names == ["beta"]

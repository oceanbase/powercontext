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

"""Tests for offline MCP tool catalog size reporting and exclusion preview."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from mcp_catalog import _main as export_catalog_main
from mcp_catalog import export_tools_list_response, server_mcp_tools
from typer.testing import CliRunner

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.cli.app import create_cli
from powercontext.mcp_catalog_report import (
    McpCatalogReportError,
    analyze_mcp_catalog,
    analyze_mcp_catalog_file,
    format_report_json,
    format_report_text,
    main,
    report_to_dict,
)
from powercontext.server.factory import create_server_app
from powercontext.server.mcp import create_mcp_server
from powercontext.server.settings import ServerSettings


def _compact_utf8_len(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _two_tool_unicode_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": "search_memory_中文",
                    "description": "检索记忆内容 (包含中文与表情 🚀) - SECRET_DESCRIPTION_MARKER_ALPHA",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "SECRET_SCHEMA_MARKER_QUERY",
                            }
                        },
                        "required": ["query"],
                    },
                    "outputSchema": {
                        "type": "object",
                        "properties": {"hits": {"type": "array", "description": "SECRET_OUTPUT_SCHEMA_MARKER"}},
                    },
                    "annotations": {"readOnlyHint": True},
                    "_meta": {"custom": "SECRET_META_MARKER"},
                },
                {
                    "name": "capture_note",
                    "description": "Capture a short note — SECRET_DESCRIPTION_MARKER_BETA",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"text": {"type": "string", "description": "SECRET_SCHEMA_MARKER_TEXT"}},
                    },
                },
            ]
        },
    }


def test_two_tool_non_ascii_exact_compact_utf8_bytes_before_and_after_exclusion() -> None:
    payload = _two_tool_unicode_payload()
    tools = payload["result"]["tools"]
    expected_before_bytes = _compact_utf8_len(tools)
    expected_after_bytes = _compact_utf8_len([tools[1]])
    expected_tool0_bytes = _compact_utf8_len(tools[0])
    expected_tool1_bytes = _compact_utf8_len(tools[1])

    # Confirm non-ASCII UTF-8 bytes differ from ASCII-escaped JSON length so the test catches ensure_ascii=True bugs.
    ascii_escaped_len = len(json.dumps(tools, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
    assert expected_before_bytes != ascii_escaped_len
    # Confirm comma separator between the two tools is accounted for: [t0,t1] vs [t1].
    assert expected_before_bytes == 2 + expected_tool0_bytes + 1 + expected_tool1_bytes
    assert expected_after_bytes == 2 + expected_tool1_bytes

    report = analyze_mcp_catalog(payload, exclude=["search_memory_中文"])

    assert report.catalog.total_tools == 2
    assert report.catalog.total_utf8_bytes == expected_before_bytes
    assert report.catalog.estimated_tokens == math.ceil(expected_before_bytes / 4)
    assert [(entry.name, entry.utf8_bytes) for entry in report.largest_tools] == [
        ("search_memory_中文", expected_tool0_bytes),
        ("capture_note", expected_tool1_bytes),
    ]

    assert report.preview is not None
    assert report.preview.before.total_tools == 2
    assert report.preview.before.total_utf8_bytes == expected_before_bytes
    assert report.preview.after.total_tools == 1
    assert report.preview.after.total_utf8_bytes == expected_after_bytes
    assert report.preview.saved_utf8_bytes == expected_before_bytes - expected_after_bytes
    assert report.preview.reduction_percent == round(
        ((expected_before_bytes - expected_after_bytes) / expected_before_bytes) * 100.0, 2
    )
    assert report.preview.removed_tools == ("search_memory_中文",)
    assert report.preview.retained_tools == ("capture_note",)
    assert report.preview.unknown_exclusions == ()
    assert report.preview.duplicate_exclusions == ()


def test_top_ten_largest_tools_uses_deterministic_ascending_name_tie_break() -> None:
    # Twelve tools with equal length names ("tool_01".."tool_12") and equal descriptions so sizes tie cleanly,
    # except two heavier tools that must sort first.
    tools: list[dict[str, Any]] = []
    for index in reversed(range(1, 13)):
        tools.append({
            "name": f"tool_{index:02d}",
            "description": "same-size",
            "inputSchema": {"type": "object"},
        })
    tools[0]["description"] = "same-size-heavier-tool-12"
    tools[1]["description"] = "same-size-heavier-tool-11"

    report = analyze_mcp_catalog({"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}})

    assert len(report.largest_tools) == 10
    assert [entry.name for entry in report.largest_tools] == [
        "tool_11",
        "tool_12",
        "tool_01",
        "tool_02",
        "tool_03",
        "tool_04",
        "tool_05",
        "tool_06",
        "tool_07",
        "tool_08",
    ]


def test_exclusion_edge_cases_unknown_repeated_none_and_remove_all() -> None:
    payload = _two_tool_unicode_payload()
    tools = payload["result"]["tools"]
    before_bytes = _compact_utf8_len(tools)

    # No exclusions.
    no_preview = analyze_mcp_catalog(payload)
    assert no_preview.preview is None
    assert report_to_dict(no_preview)["preview"] is None
    assert "Exclusion Preview" not in format_report_text(no_preview)

    # Unknown and repeated exclusions.
    mixed = analyze_mcp_catalog(
        payload,
        exclude=["capture_note", "missing_b", "capture_note", "missing_a", "missing_a"],
    )
    assert mixed.preview is not None
    assert mixed.preview.removed_tools == ("capture_note",)
    assert mixed.preview.retained_tools == ("search_memory_中文",)
    assert mixed.preview.unknown_exclusions == ("missing_a", "missing_b")
    assert mixed.preview.duplicate_exclusions == ("capture_note", "missing_a")
    assert mixed.preview.after.total_tools == 1
    assert mixed.preview.after.total_utf8_bytes == _compact_utf8_len([tools[0]])

    # Only unknown exclusions -> no crash, zero bytes saved.
    unknown_only = analyze_mcp_catalog(payload, exclude=["does_not_exist"])
    assert unknown_only.preview is not None
    assert unknown_only.preview.removed_tools == ()
    assert unknown_only.preview.retained_tools == ("capture_note", "search_memory_中文")
    assert unknown_only.preview.unknown_exclusions == ("does_not_exist",)
    assert unknown_only.preview.after.total_utf8_bytes == before_bytes
    assert unknown_only.preview.saved_utf8_bytes == 0
    assert unknown_only.preview.reduction_percent == 0.0

    # Removing every tool -> empty array "[]" is exactly 2 UTF-8 bytes.
    remove_all = analyze_mcp_catalog(payload, exclude=["capture_note", "search_memory_中文"])
    assert remove_all.preview is not None
    assert remove_all.preview.after.total_tools == 0
    assert remove_all.preview.after.total_utf8_bytes == 2
    assert remove_all.preview.saved_utf8_bytes == before_bytes - 2
    assert remove_all.preview.removed_tools == ("capture_note", "search_memory_中文")
    assert remove_all.preview.retained_tools == ()


def test_empty_catalog_and_null_or_empty_next_cursor_are_accepted() -> None:
    for extra in ({}, {"nextCursor": None}, {"nextCursor": ""}):
        payload = {"jsonrpc": "2.0", "id": 1, "result": {"tools": [], **extra}}
        report = analyze_mcp_catalog(payload, exclude=["ghost"])
        assert report.catalog.total_tools == 0
        assert report.catalog.total_utf8_bytes == 2
        assert report.catalog.estimated_tokens == 1
        assert report.largest_tools == ()
        assert report.preview is not None
        assert report.preview.before.total_utf8_bytes == 2
        assert report.preview.after.total_utf8_bytes == 2
        assert report.preview.saved_utf8_bytes == 0
        assert report.preview.reduction_percent == 0.0
        assert report.preview.unknown_exclusions == ("ghost",)


@pytest.mark.parametrize(
    ("raw_content", "expected_fragment"),
    [
        ("{not valid json", "Malformed JSON"),
        ('{"result": {"tools": [{"name": "a", "x": NaN}]}}', "Non-standard JSON constant"),
        ("[]", "Expected a JSON object"),
        ('{"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "SECRET_ERR"}}', "JSON-RPC error"),
        ('{"jsonrpc": "2.0", "id": 1}', "Missing or invalid 'result'"),
        ('{"jsonrpc": "2.0", "id": 1, "result": {}}', "Missing or invalid 'result.tools'"),
        ('{"jsonrpc": "2.0", "id": 1, "result": {"tools": "nope"}}', "Missing or invalid 'result.tools'"),
        (
            '{"jsonrpc": "2.0", "id": 1, "result": {"tools": [], "nextCursor": "page-2"}}',
            "incomplete paginated",
        ),
        (
            '{"jsonrpc": "2.0", "id": 1, "result": {"tools": [], "nextCursor": 123}}',
            "incomplete paginated",
        ),
        (
            '{"jsonrpc": "2.0", "id": 1, "result": {"tools": ["not-an-object"]}}',
            "result.tools[0]",
        ),
        (
            '{"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"description": "missing name"}]}}',
            "non-empty string 'name'",
        ),
        (
            '{"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "   "}]}}',
            "non-empty string 'name'",
        ),
        (
            '{"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "lookup"}]}}',
            "result.tools[0] must define a JSON object 'inputSchema'",
        ),
        (
            '{"result": {"tools": [{"name": "lookup", "inputSchema": null}]}}',
            "result.tools[0] must define a JSON object 'inputSchema'",
        ),
        (
            (
                '{"jsonrpc": "2.0", "id": 1, "result": {"tools": ['
                '{"name": "ok", "inputSchema": {"type": "object"}}, '
                '{"name": "bad_list", "inputSchema": ["SECRET_SCHEMA_VALUE"]}'
                "]}}"
            ),
            "result.tools[1] must define a JSON object 'inputSchema'",
        ),
        (
            (
                '{"jsonrpc": "2.0", "id": 1, "result": {"tools": ['
                '{"name": "bad_str", "inputSchema": "SECRET_SCHEMA_VALUE"}'
                "]}}"
            ),
            "result.tools[0] must define a JSON object 'inputSchema'",
        ),
        (
            ('{"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "bad_int", "inputSchema": 42}]}}'),
            "result.tools[0] must define a JSON object 'inputSchema'",
        ),
        (
            (
                '{"jsonrpc": "2.0", "id": 1, "result": {"tools": ['
                '{"name": "dup", "inputSchema": {"type": "object"}}, '
                '{"name": "ok", "inputSchema": {"type": "object"}}, '
                '{"name": "dup", "inputSchema": {"type": "object"}}'
                "]}}"
            ),
            "Duplicate tool name(s) in result.tools: dup",
        ),
    ],
)
def test_validation_rejects_invalid_exports_without_leaking_body(
    tmp_path: Path, raw_content: str, expected_fragment: str
) -> None:
    export_file = tmp_path / "bad.json"
    export_file.write_text(raw_content, encoding="utf-8")

    with pytest.raises(McpCatalogReportError, match=re.escape(expected_fragment)) as exc:
        analyze_mcp_catalog_file(export_file)
    assert "SECRET_ERR" not in str(exc.value)
    assert "SECRET_SCHEMA_VALUE" not in str(exc.value)


def test_text_and_json_agreement_no_leakage_and_input_file_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    export_file = _write_json(tmp_path / "catalog.json", _two_tool_unicode_payload())
    before_bytes = export_file.read_bytes()
    before_sha256 = hashlib.sha256(before_bytes).hexdigest()
    before_mtime_ns = export_file.stat().st_mtime_ns

    # Run standalone module CLI in both text and JSON modes.
    exit_json = main([
        str(export_file),
        "--exclude",
        "search_memory_中文,unknown_tool",
        "--exclude",
        "search_memory_中文",
        "--format",
        "json",
    ])
    assert exit_json == 0
    json_stdout = capsys.readouterr().out
    parsed_json = json.loads(json_stdout)

    exit_text = main([
        str(export_file),
        "--exclude",
        "search_memory_中文,unknown_tool",
        "--exclude",
        "search_memory_中文",
        "--format",
        "text",
    ])
    assert exit_text == 0
    text_stdout = capsys.readouterr().out

    # Run product Typer CLI and verify identical JSON output (including global --json flag).
    runner = CliRunner()
    cli = create_cli([])
    typer_json = runner.invoke(
        cli,
        [
            "mcp-catalog-report",
            str(export_file),
            "--exclude",
            "search_memory_中文,unknown_tool",
            "--exclude",
            "search_memory_中文",
            "--json",
        ],
    )
    assert typer_json.exit_code == 0
    assert json.loads(typer_json.stdout) == parsed_json

    typer_parent_json = runner.invoke(
        cli,
        [
            "--json",
            "mcp-catalog-report",
            str(export_file),
            "--exclude",
            "search_memory_中文,unknown_tool",
            "--exclude",
            "search_memory_中文",
        ],
    )
    assert typer_parent_json.exit_code == 0
    assert json.loads(typer_parent_json.stdout) == parsed_json

    typer_text = runner.invoke(
        cli,
        [
            "mcp-catalog-report",
            str(export_file),
            "--exclude",
            "search_memory_中文,unknown_tool",
            "--exclude",
            "search_memory_中文",
        ],
    )
    assert typer_text.exit_code == 0
    assert typer_text.stdout.strip() == text_stdout.strip()

    # Check text and JSON agreement on every key number and diagnostic.
    catalog = parsed_json["catalog"]
    preview = parsed_json["preview"]
    assert f"Total tools: {catalog['total_tools']}" in text_stdout
    assert f"Total compact JSON size: {catalog['total_utf8_bytes']} UTF-8 bytes" in text_stdout
    assert f"Estimated tokens: {catalog['estimated_tokens']}" in text_stdout
    assert parsed_json["token_estimate"]["is_estimate"] is True
    assert parsed_json["token_estimate"]["formula"] in text_stdout
    assert parsed_json["token_estimate"]["caveat"] in text_stdout
    assert (
        f"Before: {preview['before']['total_tools']} tools, {preview['before']['total_utf8_bytes']} UTF-8 bytes"
        in text_stdout
    )
    assert (
        f"After: {preview['after']['total_tools']} tools, {preview['after']['total_utf8_bytes']} UTF-8 bytes"
        in text_stdout
    )
    assert (
        f"-{preview['delta']['saved_utf8_bytes']} UTF-8 bytes ({preview['delta']['reduction_percent']:.2f}% reduction"
        in text_stdout
    )
    assert "Removed tools (1): search_memory_中文" in text_stdout
    assert "Retained tools (1): capture_note" in text_stdout
    assert "Warning: unknown exclusion name(s) (1): unknown_tool" in text_stdout
    assert "Duplicate exclusion name(s) deduplicated (1): search_memory_中文" in text_stdout

    # Verify zero leakage of descriptions, inputSchema, outputSchema, annotations, or _meta bodies.
    forbidden_markers = (
        "SECRET_DESCRIPTION_MARKER_ALPHA",
        "SECRET_DESCRIPTION_MARKER_BETA",
        "SECRET_SCHEMA_MARKER_QUERY",
        "SECRET_SCHEMA_MARKER_TEXT",
        "SECRET_OUTPUT_SCHEMA_MARKER",
        "SECRET_META_MARKER",
        "inputSchema",
        "outputSchema",
        "readOnlyHint",
    )
    for output_blob in (json_stdout, text_stdout, typer_json.stdout, typer_text.stdout):
        for marker in forbidden_markers:
            assert marker not in output_blob

    # Verify input file is completely untouched.
    after_bytes = export_file.read_bytes()
    assert after_bytes == before_bytes
    assert hashlib.sha256(after_bytes).hexdigest() == before_sha256
    assert export_file.stat().st_mtime_ns == before_mtime_ns


def test_cli_error_exit_codes_for_missing_file_null_input_schema_and_conflicting_format(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.json"
    assert main([str(missing)]) == 2
    assert "Cannot read MCP catalog export" in capsys.readouterr().err

    null_schema_file = tmp_path / "null-schema.json"
    null_schema_file.write_text(
        '{"result":{"tools":[{"name":"lookup","inputSchema":null}]}}',
        encoding="utf-8",
    )
    assert main([str(null_schema_file), "--json"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "result.tools[0]" in captured.err
    assert "inputSchema" in captured.err

    runner = CliRunner()
    cli_null_schema = runner.invoke(create_cli([]), ["mcp-catalog-report", str(null_schema_file), "--json"])
    assert cli_null_schema.exit_code == 2
    assert cli_null_schema.stdout == ""
    assert "result.tools[0]" in cli_null_schema.stderr
    assert "inputSchema" in cli_null_schema.stderr

    valid_file = _write_json(tmp_path / "valid.json", _two_tool_unicode_payload())
    assert main([str(valid_file), "--format", "text", "--json"]) == 2
    assert "Cannot combine --format text with --json" in capsys.readouterr().err

    result = runner.invoke(create_cli([]), ["mcp-catalog-report", str(valid_file), "--format", "text", "--json"])
    assert result.exit_code == 2
    assert "Cannot combine --format text with --json" in result.stderr


@pytest.mark.parametrize("output_mode", ["text", "json"])
@pytest.mark.parametrize("entrypoint", ["module", "cli"])
def test_unicode_tool_names_succeed_when_stdout_redirected_with_cp1252(
    tmp_path: Path,
    entrypoint: str,
    output_mode: str,
) -> None:
    payload = {
        "result": {
            "tools": [
                {
                    "name": "查找",
                    "inputSchema": {"type": "object"},
                }
            ]
        }
    }
    catalog_file = _write_json(tmp_path / "unicode-catalog.json", payload)
    output_file = tmp_path / f"report-{entrypoint}-{output_mode}.out"

    if entrypoint == "module":
        command = [sys.executable, "-m", "powercontext.mcp_catalog_report", str(catalog_file)]
    else:
        command = [
            sys.executable,
            "-c",
            "from powercontext.cli.app import main; main()",
            "mcp-catalog-report",
            str(catalog_file),
        ]
    if output_mode == "json":
        command.append("--json")

    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    existing_pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else src_dir

    with output_file.open("wb") as redirected_stdout:
        completed = subprocess.run(
            command,
            env=env,
            stdout=redirected_stdout,
            stderr=subprocess.PIPE,
            check=False,
        )

    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    assert completed.stderr == b""
    raw_bytes = output_file.read_bytes()
    assert raw_bytes
    decoded = raw_bytes.decode("utf-8")
    expected_bytes = _compact_utf8_len(payload["result"]["tools"])

    if output_mode == "json":
        parsed = json.loads(decoded)
        assert parsed["catalog"]["total_tools"] == 1
        assert parsed["catalog"]["total_utf8_bytes"] == expected_bytes
        assert parsed["largest_tools"][0]["name"] == "查找"
    else:
        assert "Total tools: 1" in decoded
        assert f"Total compact JSON size: {expected_bytes} UTF-8 bytes" in decoded
        assert "1. 查找:" in decoded


def test_real_local_powercontext_mcp_export_matches_default_server_and_serialization(tmp_path: Path) -> None:
    default_app = create_server_app(
        settings=ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'default.db'}"))
    )

    async def list_default_server_tool_names() -> set[str]:
        async with Client(create_mcp_server(default_app)) as client:
            return {tool.name for tool in await client.list_tools()}

    expected_default_server_names = asyncio.run(list_default_server_tool_names())
    assert expected_default_server_names == {tool.name for tool in server_mcp_tools()}
    assert "get_handoff_report" in expected_default_server_names

    default_payload = export_tools_list_response()
    handoff_off_payload = export_tools_list_response(handoff_report_enabled=False)

    default_names = {tool["name"] for tool in default_payload["result"]["tools"]}
    handoff_off_names = {tool["name"] for tool in handoff_off_payload["result"]["tools"]}
    assert default_names == expected_default_server_names
    assert default_names - handoff_off_names == {"get_handoff_report"}

    cli_default_file = tmp_path / "cli-default.json"
    cli_off_file = tmp_path / "cli-handoff-off.json"
    assert export_catalog_main(["--output", str(cli_default_file)]) == 0
    assert export_catalog_main(["--no-handoff-report-enabled", "--output", str(cli_off_file)]) == 0
    assert {
        tool["name"] for tool in json.loads(cli_default_file.read_text(encoding="utf-8"))["result"]["tools"]
    } == expected_default_server_names
    assert {
        tool["name"] for tool in json.loads(cli_off_file.read_text(encoding="utf-8"))["result"]["tools"]
    } == handoff_off_names

    export_file = _write_json(tmp_path / "powercontext-tools-list.json", default_payload)
    baseline = analyze_mcp_catalog_file(export_file)
    assert baseline.catalog.total_tools == len(default_payload["result"]["tools"])
    assert baseline.catalog.total_utf8_bytes == _compact_utf8_len(default_payload["result"]["tools"])
    assert len(baseline.largest_tools) == 10

    handoff_preview = analyze_mcp_catalog_file(export_file, exclude=["get_handoff_report"])
    assert handoff_preview.preview is not None
    assert handoff_preview.preview.removed_tools == ("get_handoff_report",)
    assert handoff_preview.preview.unknown_exclusions == ()

    largest_name = baseline.largest_tools[0].name
    preview_report = analyze_mcp_catalog_file(export_file, exclude=[largest_name])
    remaining_tools = [tool for tool in default_payload["result"]["tools"] if tool["name"] != largest_name]
    expected_after_bytes = _compact_utf8_len(remaining_tools)

    assert preview_report.preview is not None
    assert preview_report.preview.removed_tools == (largest_name,)
    assert preview_report.preview.after.total_tools == baseline.catalog.total_tools - 1
    assert preview_report.preview.after.total_utf8_bytes == expected_after_bytes
    assert preview_report.preview.saved_utf8_bytes == baseline.catalog.total_utf8_bytes - expected_after_bytes
    # Ensure formatters succeed cleanly on the full real catalog.
    assert (
        json.loads(format_report_json(preview_report))["preview"]["after"]["total_utf8_bytes"] == expected_after_bytes
    )
    assert largest_name in format_report_text(preview_report)

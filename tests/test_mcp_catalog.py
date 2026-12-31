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

"""Check MCP exports and run offline reports in an isolated Python interpreter."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import orjson
import pytest
from fastmcp import Client

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.mcp import create_mcp_server
from powercontext.server.settings import ServerSettings

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mcp_catalog.py"

# Literal compact definitions let us check the counts independently of the report's serializer.
SEARCH = (
    '{"name":"查找","description":"雪❄️","inputSchema":{"type":"object",'
    '"properties":{"private_field":{"type":"string"}}},"_meta":{"origin":"undisclosed"}}'
)
BETA = '{"name":"beta","inputSchema":{"type":"object"}}'


def _report(*args: str, stdin: bytes = b"", check: bool = True) -> subprocess.CompletedProcess[bytes]:
    # No user configuration, project imports or site packages are available to the offline command.
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), "report", *args], input=stdin, capture_output=True, check=check
    )


def test_unicode_preview_matches_text_and_keeps_input_private(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.json"
    payload = {"jsonrpc": "2.0", "id": "private-id", "result": {"tools": [json.loads(SEARCH), json.loads(BETA)]}}
    original = json.dumps(payload, indent=2).encode()
    catalog.write_bytes(original)
    args = (str(catalog), "--exclude", "查找", "--exclude", "missing", "--exclude", "查找", "--exclude", "missing")
    machine = _report(*args, "--json")
    human = _report(*args)
    assert catalog.read_bytes() == original
    for result in (machine, human):
        assert result.stderr == b""
        for secret in ("雪", "private_field", "undisclosed", "private-id", "inputSchema"):
            assert secret.encode() not in result.stdout

    before = len(f"[{SEARCH},{BETA}]".encode())
    after = len(f"[{BETA}]".encode())
    report = json.loads(machine.stdout)
    assert report["original"] == {"count": 2, "utf8_bytes": before, "estimated_tokens": 52}
    assert report["preview"] == {"count": 1, "utf8_bytes": after, "estimated_tokens": 13}
    largest, second = report["largest_tools"]
    assert largest == {
        "name": "查找",
        "utf8_bytes": len(SEARCH.encode()),
        "input_schema_bytes": 66,
        "output_schema_bytes": 0,
        "other_bytes": 91,
        "cumulative_percent": 75.85,
    }
    assert second["name"] == "beta"
    assert second["utf8_bytes"] == len(BETA.encode())
    # Brackets and the comma belong to the array, not to either definition.
    assert second["cumulative_percent"] == round(100 * (before - 3) / before, 2)
    assert report["removed"] == ["查找"]
    assert report["removed_count"] == 1
    assert report["retained"] == ["beta"]
    assert report["unknown_exclusions"] == ["missing"]
    assert report["bytes_removed"] == before - after
    assert report["reduction_percent"] == pytest.approx(100 * (before - after) / before, abs=0.0001)

    text = " ".join(human.stdout.decode().split())
    assert f"Original 2 {before} 52" in text
    assert f"Preview 1 {after} 13" in text
    assert f"{before - after} bytes ({report['reduction_percent']}%)" in text
    assert "157 66 0 91 75.85% remove '查找'" in text
    assert "47 17 0 30 98.55% keep 'beta'" in text
    assert "Removed (1) ['查找']" in text and "Retained (1) ['beta']" in text
    assert "Unknown exclusions ['missing']" in text
    assert "4 UTF-8 bytes per token" in report["estimate_method"]
    assert report["estimate_method"] in text


def test_rank_ties_by_name_at_cutoff_and_preserve_all_tools_by_default() -> None:
    names = [f"tool-{i:02}" for i in reversed(range(12))]
    tools = [{"name": name, "inputSchema": {"type": "object"}} for name in names]
    export = json.dumps({"result": {"tools": tools, "nextCursor": None}}).encode()
    report = json.loads(_report("-", "--json", stdin=export).stdout)
    assert [entry["name"] for entry in report["largest_tools"]] == sorted(names)[:10]
    assert report["original"] == report["preview"]
    assert report["retained"] == names
    assert report["removed"] == report["unknown_exclusions"] == []
    assert report["bytes_removed"] == report["reduction_percent"] == 0


@pytest.mark.parametrize("schema", [{"type": "string"}, {"type": ["integer", "null"]}, {"$ref": "#/$defs/item"}])
def test_complete_response_counts_output_schema_and_extensions_without_disclosing_them(schema: dict[str, Any]) -> None:
    tool = {
        **json.loads(BETA),
        "inputSchema": {
            "type": "object",
            "properties": {"private": False, "ref": {"$ref": "https://example.invalid/private"}},
        },
        "outputSchema": {**schema, "$defs": {"item": {"type": "string"}}, "description": "private"},
        "annotations": {"readOnlyHint": True},
        "icons": [{"src": "https://example.invalid/private", "mimeType": "image/png", "theme": "dark"}],
        "execution": {"taskSupport": "optional"},
        "extension": {"private": [0.0, False, None]},
    }
    response = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private", "tools": [tool]}
    export = json.dumps({"jsonrpc": "2.0", "id": 1, "result": response}).encode()
    result = _report("-", "--json", "--exclude", "unknown", stdin=export)
    report = json.loads(result.stdout)
    assert report["original"] == report["preview"]
    assert report["original"]["utf8_bytes"] == len(orjson.dumps([tool]))
    assert report["largest_tools"][0]["output_schema_bytes"] == len(orjson.dumps(tool["outputSchema"]))
    assert report["unknown_exclusions"] == ["unknown"]
    assert b"private" not in result.stdout + result.stderr


def test_preview_matches_names_exactly_and_escapes_terminal_controls() -> None:
    names = ["café", "cafe\u0301", "Café", "plugin__line\n\x1b[31m"]
    tools = [{**json.loads(BETA), "name": name} for name in names]
    export = json.dumps({"result": {"tools": tools}}).encode()
    args = ("-", "--exclude", names[0], "--exclude", "CAFE")
    machine = json.loads(_report(*args, "--json", stdin=export).stdout)
    assert machine["removed"] == names[:1]
    assert machine["retained"] == names[1:]
    assert machine["unknown_exclusions"] == ["CAFE"]
    human = _report(*args, stdin=export).stdout.decode()
    assert "\x1b" not in human and repr(names[-1]) in human


def test_missing_file_reports_a_read_error_without_echoing_the_path(tmp_path: Path) -> None:
    result = _report(str(tmp_path / "private.json"), check=False)
    assert result.returncode == 2 and not result.stdout
    assert b"Cannot read" in result.stderr and b"private" not in result.stderr


@pytest.mark.parametrize("tools", [[], [json.loads(BETA)], [json.loads(BETA), json.loads(SEARCH)]])
def test_empty_preview_still_counts_both_brackets(tools: list[dict[str, Any]]) -> None:
    args = [arg for tool in tools for arg in ("--exclude", tool["name"])]
    export = json.dumps({"result": {"tools": tools}}).encode()
    report = json.loads(_report("-", "--json", *args, stdin=export).stdout)
    assert report["preview"] == {"count": 0, "utf8_bytes": 2, "estimated_tokens": 1}
    assert report["bytes_removed"] == len(orjson.dumps(tools)) - 2
    assert report["removed_count"] == len(tools)
    assert report["retained"] == []


@pytest.mark.parametrize(
    ("document", "diagnostic"),
    [
        (b'{"private":\xff}', "UTF-8"),
        (b'{"private":', "line 1"),
        (b'{"result":{"tools":[],"tools":[]}}', "Duplicate JSON key"),
        (b'{"result":{"tools":{}}}', "result.tools"),
        (b'{"error":{"message":"private"},"result":{"tools":[]}}', "successful"),
        (b'{"method":"tools/list","params":{},"result":{"tools":[]}}', "response"),
        (b'{"jsonrpc":"1.0","result":{"tools":[]}}', "JSON-RPC 2.0"),
        (b'{"id":false,"result":{"tools":[]}}', "response id"),
        (b'{"result":{"_meta":"private","tools":[]}}', "result._meta"),
        (b'{"result":{"resultType":"input_required","requestState":"private"}}', "resultType"),
        (b'{"result":{"resultType":"input_required","tools":[]}}', "resultType"),
        (b'{"result":{"tools":[],"nextCursor":"private"}}', "nextCursor"),
        (b'{"result":{"tools":[],"nextCursor":""}}', "nextCursor"),
        (b'{"result":{"tools":["private"]}}', "result.tools[0]"),
        (b'{"result":{"tools":[{"name":" "}]}}', ".name"),
        (b'{"result":{"tools":[{"name":"private"}]}}', "inputSchema"),
        (f'{{"result":{{"tools":[{BETA},{BETA}]}}}}'.encode(), "Duplicate tool name"),
        (b'{"result":{"tools":[]},"private":NaN}', "finite"),
        (b'{"result":{"tools":[]},"private":1e400}', "finite"),
        (rb'{"result":{"tools":[{"name":"\ud800","inputSchema":{"type":"object"}}]}}', "Unicode"),
    ],
)
def test_invalid_catalog_has_actionable_diagnostic_without_source(document: bytes, diagnostic: str) -> None:
    result = _report("-", "--json", stdin=document, check=False)
    assert result.returncode == 2 and not result.stdout
    assert diagnostic in result.stderr.decode()
    assert b"private" not in result.stderr and b"Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("description", {"private": True}),
        ("outputSchema", "private"),
        ("outputSchema", {"type": "private"}),
        ("outputSchema", {"type": ["string", "string"]}),
        ("outputSchema", {"type": [{"private": 1}]}),
        ("inputSchema", "private"),
        ("inputSchema", {"type": "array"}),
        ("inputSchema", {"type": "object", "properties": ["private"]}),
        ("inputSchema", {"type": "object", "properties": {"private": 1}}),
        ("inputSchema", {"type": "object", "required": "private"}),
        ("inputSchema", {"type": "object", "$schema": ["private"]}),
        ("outputSchema", {"required": ["private", "private"]}),
        ("_meta", ["private"]),
        ("annotations", "private"),
        ("annotations", {"readOnlyHint": "private"}),
        ("annotations", {"title": ["private"]}),
        ("icons", "private"),
        ("icons", [{"private": True}]),
        ("icons", [{"src": "private", "sizes": [1]}]),
        ("icons", [{"src": "private", "mimeType": 42}]),
        ("icons", [{"src": "private", "theme": "private"}]),
        ("execution", "private"),
        ("execution", {"taskSupport": True}),
    ],
)
def test_invalid_definitions_cannot_be_hidden_by_excluding_them(field: str, value: object) -> None:
    tool = {**json.loads(BETA), field: value}
    export = json.dumps({"result": {"tools": [tool]}}).encode()
    result = _report("-", "--exclude", "beta", stdin=export, check=False)
    assert result.returncode == 2 and not result.stdout
    assert f"result.tools[0].{field}" in result.stderr.decode()
    assert b"private" not in result.stderr


@pytest.mark.parametrize("options", [[], ["--no-handoff-report"]], ids=["server-default", "handoff-off"])
def test_local_export_matches_the_configured_server(tmp_path: Path, options: list[str]) -> None:
    command = [sys.executable, str(SCRIPT), "export", *options]
    exported = subprocess.run(command, check=True, capture_output=True).stdout
    tools = json.loads(exported)["result"]["tools"]

    # The standalone create_app() and a configured PowerContext Server have different defaults.
    settings = ServerSettings(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'catalog.db'}"))
    if "--no-handoff-report" in options:
        settings.handoff_report.enabled = False

    async def server_catalog() -> list[dict[str, Any]]:
        async with Client(create_mcp_server(create_server_app(settings=settings))) as client:
            return [
                tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in await client.list_tools()
            ]

    assert tools == asyncio.run(server_catalog())
    assert any(tool["name"] == "get_handoff_report" for tool in tools) is settings.handoff_report.enabled

    # Verify the full arrays with an independent serializer, including optional fields and delimiters.
    largest = max(tools, key=lambda tool: len(orjson.dumps(tool)))
    report = json.loads(_report("-", "--exclude", largest["name"], "--json", stdin=exported).stdout)
    retained = [tool for tool in tools if tool != largest]
    assert report["original"]["count"] == len(tools)
    assert report["original"]["utf8_bytes"] == len(orjson.dumps(tools))
    assert report["preview"]["count"] == len(retained)
    assert report["preview"]["utf8_bytes"] == len(orjson.dumps(retained))
    cumulative = 0
    ranked = sorted(tools, key=lambda tool: (-len(orjson.dumps(tool)), tool["name"]))[:10]
    for entry, tool in zip(report["largest_tools"], ranked, strict=True):
        cumulative += len(orjson.dumps(tool))
        assert entry["name"] == tool["name"]
        assert entry["utf8_bytes"] == len(orjson.dumps(tool))
        assert entry["input_schema_bytes"] == len(orjson.dumps(tool["inputSchema"]))
        assert entry["output_schema_bytes"] == (
            len(orjson.dumps(tool["outputSchema"])) if "outputSchema" in tool else 0
        )
        assert entry["other_bytes"] + entry["input_schema_bytes"] + entry["output_schema_bytes"] == entry["utf8_bytes"]
        assert entry["cumulative_percent"] == round(100 * cumulative / len(orjson.dumps(tools)), 2)

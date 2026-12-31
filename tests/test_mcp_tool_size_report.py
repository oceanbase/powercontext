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

"""The offline MCP tool size report, run as operators run it on a saved tools/list response."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
REPORT = SCRIPTS / "generate_mcp_tool_size_report.py"

# Hand-written compact definitions, so expected sizes do not reuse the report's serializer.
LOOKUP = (
    '{"name":"lookup","description":"Suche nach Überschriften 检索","inputSchema":{"type":"object",'
    '"properties":{"secretField":{"type":"string"}}},"annotations":{"readOnlyHint":true}}'
)
WRITE = '{"name":"write","inputSchema":{"type":"object"},"_meta":{"privateMarker":1}}'
PRIVATE_CONTENT = ("Suche", "Überschriften", "检索", "secretField", "privateMarker", "readOnlyHint", "inputSchema")


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _response(tools_json: str, **result: Any) -> str:
    extra = "".join(f',"{key}":{json.dumps(value)}' for key, value in result.items())
    return f'{{"jsonrpc":"2.0","id":1,"result":{{"tools":{tools_json}{extra}}}}}'


def _write(tmp_path: Path, text: str, name: str = "catalog.json") -> Path:
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def _run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    # -I -S: an isolated interpreter without site-packages proves the report needs only the standard library.
    return subprocess.run(
        [sys.executable, "-I", "-S", str(REPORT), *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _json_report(*args: str | Path) -> dict[str, Any]:
    result = _run(*args, "--format", "json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_two_tool_unicode_catalog_measures_before_and_after_excluding_one(tmp_path: Path) -> None:
    path = _write(tmp_path, _response(f"[{LOOKUP},{WRITE}]"))
    before_digest, before_mtime = hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns

    report = _json_report(path, "--exclude", "lookup")
    text = _run(path, "--exclude", "lookup")

    before, after = _size(f"[{LOOKUP},{WRITE}]"), _size(f"[{WRITE}]")
    assert before == _size(LOOKUP) + _size(WRITE) + 3
    assert report["catalog"] == {"tool_count": 2, "array_bytes": before, "estimated_tokens": math.ceil(before / 4)}
    assert report["largest_tools"] == [
        {"rank": 1, "name": "lookup", "bytes": _size(LOOKUP), "share_percent": round(_size(LOOKUP) * 100 / before, 2)},
        {"rank": 2, "name": "write", "bytes": _size(WRITE), "share_percent": round(_size(WRITE) * 100 / before, 2)},
    ]
    preview = report["preview"]
    assert preview["removed"] == ["lookup"] and preview["retained"] == ["write"]
    assert preview["before"] == {"tool_count": 2, "array_bytes": before, "estimated_tokens": math.ceil(before / 4)}
    assert preview["after"] == {"tool_count": 1, "array_bytes": after, "estimated_tokens": math.ceil(after / 4)}
    assert preview["bytes_removed"] == before - after == _size(LOOKUP) + 1
    assert preview["reduction_percent"] == round((before - after) * 100 / before, 2)

    assert text.returncode == 0
    for line in (
        "Tools: 2 -> 1",
        f"Tools array: {before} -> {after} bytes",
        f"Bytes removed: {before - after} ({preview['reduction_percent']:.2f}% reduction)",
        f"Estimated tokens (heuristic, not measured): {math.ceil(before / 4)} -> {math.ceil(after / 4)}",
        "Removed (1): lookup",
        "Retained (1): write",
    ):
        assert line in text.stdout
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before_digest
    assert path.stat().st_mtime_ns == before_mtime


def test_report_names_and_measures_without_copying_definition_content(tmp_path: Path) -> None:
    path = _write(tmp_path, _response(f"[{LOOKUP},{WRITE}]"))
    for output in (_run(path, "--exclude", "write").stdout, _run(path, "--format", "json").stdout):
        assert "lookup" in output
        for private in PRIVATE_CONTENT:
            assert private not in output


def test_text_and_json_reports_carry_the_same_token_estimate_and_caveat(tmp_path: Path) -> None:
    path = _write(tmp_path, _response(f"[{LOOKUP},{WRITE}]"))
    report = _json_report(path)
    text = _run(path).stdout
    estimate = report["token_estimate"]
    assert estimate["label"] in text and estimate["method"] in text
    assert all(assumption in text for assumption in estimate["assumptions"])
    assert report["note"] in text
    assert "not measured model usage or billing" in report["note"]
    assert "host loads, formats and tokenizes" in report["note"]


def test_no_exclusions_leaves_the_preview_equal_to_the_catalog(tmp_path: Path) -> None:
    path = _write(tmp_path, _response(f"[{LOOKUP},{WRITE}]"))
    preview = _json_report(path)["preview"]
    assert preview["removed"] == [] and preview["retained"] == ["lookup", "write"]
    assert preview["after"] == preview["before"]
    assert preview["bytes_removed"] == 0 and preview["reduction_percent"] == 0


def test_removing_every_tool_leaves_a_two_byte_array(tmp_path: Path) -> None:
    path = _write(tmp_path, _response(f"[{LOOKUP},{WRITE}]"))
    report = _json_report(path, "--exclude", "write", "--exclude", "lookup")
    preview = report["preview"]
    assert preview["removed"] == ["lookup", "write"] and preview["retained"] == []
    assert preview["after"] == {"tool_count": 0, "array_bytes": 2, "estimated_tokens": 1}
    assert preview["bytes_removed"] == report["catalog"]["array_bytes"] - 2


def test_empty_catalog_is_a_two_byte_array(tmp_path: Path) -> None:
    path = _write(tmp_path, _response("[]"))
    report = _json_report(path, "--exclude", "anything")
    assert report["catalog"] == {"tool_count": 0, "array_bytes": 2, "estimated_tokens": 1}
    assert report["largest_tools"] == []
    assert report["preview"]["unknown_exclusions"] == ["anything"]
    assert report["preview"]["bytes_removed"] == 0
    assert "(catalog is empty)" in _run(path).stdout


def test_unknown_and_repeated_exclusions_are_flagged_and_counted_once(tmp_path: Path) -> None:
    path = _write(tmp_path, _response(f"[{LOOKUP},{WRITE}]"))
    names = _write(tmp_path, "# drop the writer\nwrite\n\nmissing\nwrite\n", "exclude.txt")
    report = _json_report(path, "--exclude", "write", "--exclude", "absent", "--exclude-file", names)
    preview = report["preview"]
    assert preview["requested_exclusions"] == ["write", "absent", "missing"]
    assert preview["repeated_exclusions"] == ["write"]
    assert preview["unknown_exclusions"] == ["absent", "missing"]
    assert preview["removed"] == ["write"] and preview["after"]["tool_count"] == 1
    assert preview["after"]["array_bytes"] == _size(f"[{LOOKUP}]")
    text = _run(path, "--exclude", "write", "--exclude", "absent", "--exclude-file", names).stdout
    assert "Unknown exclusions (not in catalog): absent, missing" in text
    assert "Repeated exclusions (counted once): write" in text


def test_largest_ten_break_size_ties_by_name_and_count_every_field(tmp_path: Path) -> None:
    tools: list[dict[str, Any]] = [{"name": name, "inputSchema": {"type": "object"}} for name in "lkjihgfedcba"]
    tools.append({"name": "zz", "inputSchema": {"type": "object"}, "outputSchema": {"type": "object"}, "x-extra": []})
    path = _write(tmp_path, _response(json.dumps(tools)))
    largest = _json_report(path)["largest_tools"]
    assert [entry["name"] for entry in largest] == ["zz", *"abcdefghi"]
    assert largest[0]["bytes"] == _size(
        '{"name":"zz","inputSchema":{"type":"object"},"outputSchema":{"type":"object"},"x-extra":[]}'
    )
    assert [entry["rank"] for entry in largest] == list(range(1, 11))


def test_sizes_do_not_depend_on_how_the_export_was_formatted(tmp_path: Path) -> None:
    compact = _json_report(_write(tmp_path, _response(f"[{LOOKUP},{WRITE}]"), "compact.json"))
    document = json.loads(_response(f"[{LOOKUP},{WRITE}]"))
    pretty = _write(tmp_path, "﻿" + json.dumps(document, indent=4, ensure_ascii=True), "pretty.json")
    assert _json_report(pretty) == compact


@pytest.mark.parametrize(
    ("document", "hint"),
    [
        ("{not json", "not valid JSON"),
        ('[{"name":"lookup"}]', "JSON object"),
        ('{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"secret detail"}}', "JSON-RPC error"),
        ('{"tools":[]}', '"result"'),
        ('{"result":{"tools":{}}}', "result.tools"),
        (_response(f"[{WRITE}]", nextCursor="page-2"), "nextCursor"),
        (_response(f"[{WRITE}]", nextCursor=""), "nextCursor"),
        (_response("[]", resultType="input_required"), "result.resultType"),
        (_response(f"[{WRITE},{WRITE}]"), "result.tools[1].name repeats the name of result.tools[0]"),
        (_response('["secret detail"]'), "result.tools[0] must be a JSON object"),
        (
            _response('[{"description":"secret detail","inputSchema":{}}]'),
            "result.tools[0].name must be a non-empty string",
        ),
        (_response('[{"name":"write","description":"secret detail"}]'), "inputSchema"),
        (_response('[{"name":"write","inputSchema":{"default":NaN}}]'), "NaN"),
        (_response('[{"name":"write","name":"other","inputSchema":{}}]'), "repeats a key"),
        (
            _response('[{"name":"write","inputSchema":{"type":"object"},"description":"\\ud800 secret detail"}]'),
            "surrogate",
        ),
        (_response('[{"name":"write","inputSchema":{"maximum":' + "9" * 5000 + "}}]"), "too long to measure"),
        (_response('[{"name":"write","inputSchema":{"type":"object","maximum":1e999}}]'), "outside the range"),
    ],
)
def test_invalid_exports_are_rejected_with_an_actionable_error(tmp_path: Path, document: str, hint: str) -> None:
    result = _run(_write(tmp_path, document), "--format", "json")
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("error: ") and hint in result.stderr
    assert "secret detail" not in result.stderr and "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("fields", "location"),
    [
        ({"name": None}, "name"),
        ({"name": ""}, "name"),
        ({"name": 7}, "name"),
        ({"title": ["secret detail"]}, "title"),
        ({"description": {"text": "secret detail"}}, "description"),
        ({"inputSchema": None}, "inputSchema"),
        ({"inputSchema": ["secret detail"]}, "inputSchema"),
        ({"inputSchema": {}}, "inputSchema.type"),
        ({"inputSchema": {"type": "string"}}, "inputSchema.type"),
        ({"inputSchema": {"type": ["object"]}}, "inputSchema.type"),
        ({"inputSchema": {"type": "object", "$schema": 1}}, "inputSchema.$schema"),
        ({"inputSchema": {"type": "object", "properties": ["secret detail"]}}, "inputSchema.properties"),
        ({"inputSchema": {"type": "object", "properties": {"secret detail": "string"}}}, "inputSchema.properties"),
        ({"inputSchema": {"type": "object", "required": "secret detail"}}, "inputSchema.required"),
        ({"inputSchema": {"type": "object", "required": ["secret detail", 1]}}, "inputSchema.required"),
        ({"outputSchema": "secret detail"}, "outputSchema"),
        ({"outputSchema": {"type": "secret detail"}}, "outputSchema.type"),
        ({"outputSchema": {"type": "object", "properties": []}}, "outputSchema.properties"),
        ({"outputSchema": {"type": "object", "required": {}}}, "outputSchema.required"),
        ({"annotations": ["secret detail"]}, "annotations"),
        ({"annotations": {"title": 1}}, "annotations.title"),
        ({"annotations": {"readOnlyHint": "secret detail"}}, "annotations.readOnlyHint"),
        ({"icons": {}}, "icons"),
        ({"icons": [{"mimeType": "image/png"}]}, "icons[0].src"),
        ({"icons": [{"src": "data:,", "sizes": "48x48"}]}, "icons[0].sizes"),
        ({"execution": {"taskSupport": "secret detail"}}, "execution.taskSupport"),
        ({"_meta": "secret detail"}, "_meta"),
    ],
)
def test_malformed_definitions_name_the_tool_index_and_field(
    tmp_path: Path, fields: dict[str, Any], location: str
) -> None:
    malformed = {"name": "demo", "inputSchema": {"type": "object"}, **fields}
    result = _run(_write(tmp_path, _response(f"[{WRITE},{json.dumps(malformed)}]")))
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith(f"error: result.tools[1].{location} must be ")
    assert "secret detail" not in result.stderr


def test_definitions_allowed_by_the_mcp_specification_are_measured(tmp_path: Path) -> None:
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}
    tools = [
        {"name": "closed", "inputSchema": {"type": "object", "additionalProperties": False}},
        {"name": "检索", "description": "", "inputSchema": {**schema, "properties": {"any": True}, "required": []}},
        {"name": "composed", "inputSchema": {"type": "object", "oneOf": [{"required": ["a"]}], "$defs": {}}},
        {"name": "list", "inputSchema": schema, "outputSchema": {"type": "array", "items": {"type": "string"}}},
        {"name": "nullable", "inputSchema": schema, "outputSchema": {"type": ["object", "null"]}},
        {"name": "untyped", "inputSchema": schema, "outputSchema": {"anyOf": [{"type": "object"}]}},
        {
            "name": "decorated",
            "title": "Decorated",
            "inputSchema": schema,
            "annotations": {"title": "D", "readOnlyHint": False, "x-extra": 1},
            "icons": [{"src": "data:,", "mimeType": "image/png", "sizes": ["any"], "theme": "dark"}],
            "execution": {"taskSupport": "optional"},
            "_meta": {},
            "x-extra": None,
        },
    ]
    path = _write(tmp_path, _response(json.dumps(tools), resultType="complete", nextCursor=None))
    assert _json_report(path)["preview"]["retained"] == [tool["name"] for tool in tools]


def test_export_follows_an_empty_string_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import mcp_catalog
    from fastmcp import Client
    from mcp.types import ListToolsResult, Tool

    async def list_page(self: Any, *, cursor: str | None = None) -> ListToolsResult:
        name, following = ("first", "") if cursor is None else ("second", None)
        return ListToolsResult(tools=[Tool(name=name, inputSchema={"type": "object"})], nextCursor=following)

    monkeypatch.setattr(Client, "list_tools_mcp", list_page)
    output = tmp_path / "catalog.json"
    assert mcp_catalog.main(["--output", str(output)]) == 0
    assert _json_report(output)["preview"]["retained"] == ["first", "second"]


def test_missing_or_non_utf8_files_are_rejected(tmp_path: Path) -> None:
    missing = _run(tmp_path / "absent.json")
    assert missing.returncode == 2 and "cannot read" in missing.stderr
    latin1 = tmp_path / "latin1.json"
    latin1.write_bytes(_response('[{"name":"caf\xe9","inputSchema":{}}]').encode("latin-1"))
    result = _run(latin1)
    assert result.returncode == 2 and "not UTF-8" in result.stderr


def test_exported_server_catalog_reports_its_optional_tools(tmp_path: Path) -> None:
    from mcp_catalog import main as export_catalog

    with_handoff, without_handoff = tmp_path / "with.json", tmp_path / "without.json"
    assert export_catalog(["--output", str(with_handoff)]) == 0
    assert export_catalog(["--output", str(without_handoff), "--without-handoff-report"]) == 0

    full = _json_report(with_handoff, "--exclude", "get_handoff_report")
    default = _json_report(without_handoff)
    exported = json.loads(with_handoff.read_text(encoding="utf-8"))["result"]["tools"]
    assert full["catalog"]["tool_count"] == len(exported) == default["catalog"]["tool_count"] + 1
    assert full["preview"]["removed"] == ["get_handoff_report"]
    assert full["preview"]["after"]["array_bytes"] == default["catalog"]["array_bytes"]
    compact = json.dumps(exported, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert full["catalog"]["array_bytes"] == len(compact)

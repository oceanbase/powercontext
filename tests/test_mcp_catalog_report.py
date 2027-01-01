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

"""Behavior of the offline MCP catalog report on exported JSON."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "generate_mcp_catalog_report.py"


def _run(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-IS", str(SCRIPT), str(path), *args], capture_output=True, encoding="utf-8", check=False
    )


def test_preview_counts_utf8_and_delimiters_without_disclosing_definitions(tmp_path: Path) -> None:
    first = (
        '{"name":"检查","title":"内部标题","description":"仅本地","inputSchema":{"type":"object"},'
        '"outputSchema":{"type":"object","properties":{"answer":{"type":"string"}}},'
        '"annotations":{"readOnlyHint":true},"execution":{"taskSupport":"optional"},'
        '"icons":[{"src":"https://example.com/icon.svg"}],"_meta":{"private":true},"x-extra":["扩展"]}'
    )
    second = '{"name":"read","inputSchema":{"type":"object","properties":{"hidden":{}}}}'
    tools = f"[{first},{second}]"
    path = tmp_path / "catalog.json"
    original = json.dumps({"id": 123, "result": {"tools": json.loads(tools)}}, indent=4)
    path.write_text(original, encoding="utf-8")
    args = ("--exclude", "检查", "--exclude", "missing", "--exclude", "检查")
    machine = _run(path, *args, "--json")
    human = _run(path, *args)
    assert machine.returncode == human.returncode == 0
    assert path.read_text(encoding="utf-8") == original
    data = json.loads(machine.stdout)
    before, after = len(tools.encode()), len(f"[{second}]".encode())
    assert data["tool_count"] == 2 and data["bytes"] == before
    assert data["retained_count"] == 1 and data["retained_bytes"] == after
    assert data["removed_count"] == 1 and data["bytes_saved"] == before - after
    assert data["reduction_percent"] == round(100 * (before - after) / before, 2)
    assert data["removed"] == ["检查"] and data["retained"] == ["read"]
    assert data["unknown_exclusions"] == ["missing"]
    assert data["largest"] == [{"name": "检查", "bytes": len(first.encode())}, {"name": "read", "bytes": len(second)}]
    assert data["estimated_tokens"] == (before + 3) // 4
    assert data["retained_estimated_tokens"] == (after + 3) // 4
    for expected in [
        f"{before} bytes",
        f"{after} bytes",
        f"{before - after} bytes",
        f"{data['reduction_percent']:.2f}%",
        data["estimate_method"],
        "检查",
        "read",
        "missing",
    ]:
        assert expected in human.stdout
    for private in (
        "仅本地",
        "private",
        "hidden",
        "answer",
        "inputSchema",
        "outputSchema",
        "内部标题",
        "readOnlyHint",
        "taskSupport",
        "icon.svg",
        "扩展",
    ):
        assert private not in machine.stdout + machine.stderr + human.stdout + human.stderr


@pytest.mark.parametrize("options", [[], ["--json"]])
def test_redirected_report_preserves_unicode_on_an_ascii_stream(tmp_path: Path, options: list[str]) -> None:
    path = tmp_path / "export.json"
    path.write_text('{"result":{"tools":[{"name":"记忆","inputSchema":{"type":"object"}}]}}', encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-S", str(SCRIPT), str(path), *options],
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "记忆" in result.stdout.decode("utf-8")


def test_top_ten_breaks_size_ties_by_name_and_counts_empty_brackets(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    names = list("kjihgfedcba")
    tools = [{"name": name, "inputSchema": {"type": "object"}} for name in names]
    path.write_text(json.dumps({"result": {"tools": tools}}))
    full = json.loads(_run(path, "--json").stdout)
    assert [tool["name"] for tool in full["largest"]] == list("abcdefghij")
    assert full["retained"] == names and full["bytes_saved"] == 0
    exclusions = [arg for name in names for arg in ("--exclude", name)]
    empty = json.loads(_run(path, *exclusions, "--json").stdout)
    assert empty["retained_bytes"] == 2 and empty["bytes_saved"] == full["bytes"] - 2
    assert empty["retained"] == []
    path.write_text('{"result":{"tools":[]}}')
    original = json.loads(_run(path, "--json").stdout)
    assert original["bytes"] == original["retained_bytes"] == 2
    assert original["reduction_percent"] == 0 and original["largest"] == []


@pytest.mark.parametrize(
    ("document", "diagnostic"),
    [
        ('{"private":', "JSON"),
        ('{"tools":["private"]}', "result.tools"),
        ('{"result":{"tools":[],"nextCursor":"private"}}', "nextCursor"),
        ('{"result":{"tools":["private"]}}', "name"),
        ('{"result":{"tools":[{"name":"private"}]}}', "inputSchema"),
        (
            '{"result":{"tools":[{"name":"private","inputSchema":{"type":"object"},"outputSchema":null}]}}',
            "result.tools[0].outputSchema",
        ),
        ('{"result":{"tools":[{"name":"private","inputSchema":{"type":"object"}},{"name":"private"}]}}', "duplicate"),
    ],
)
def test_invalid_export_fails_without_echoing_input(tmp_path: Path, document: str, diagnostic: str) -> None:
    path = tmp_path / "catalog.json"
    path.write_text(document)
    result = _run(path, "--json")
    assert result.returncode != 0 and not result.stdout
    assert diagnostic in result.stderr
    assert "private" not in result.stderr and "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("annotations", "discard"),
        ("annotations", None),
        ("outputSchema", "object"),
        ("execution", "discard"),
        ("_meta", ["discard"]),
        ("icons", {"src": "discard"}),
        ("title", ["discard"]),
        ("description", {"text": "discard"}),
    ],
)
def test_invalid_optional_field_identifies_the_tool_without_echoing_input(
    tmp_path: Path, field: str, value: object
) -> None:
    tools = [
        {"name": "read", "inputSchema": {"type": "object"}},
        {"name": "private", "inputSchema": {"type": "object"}, field: value},
    ]
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"result": {"tools": tools}}))
    for args in ((), ("--json", "--exclude", "private")):
        result = _run(path, *args)
        assert result.returncode == 2 and not result.stdout
        assert f"result.tools[1].{field}" in result.stderr
        assert "private" not in result.stderr and "discard" not in result.stderr and "Traceback" not in result.stderr

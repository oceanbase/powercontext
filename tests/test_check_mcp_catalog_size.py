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

"""Exercise the offline catalog report without site packages or a running Server."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_mcp_catalog_size.py"

# Literal compact definitions keep the byte oracle independent of the report serializer.
FIRST = '{"name":"查找","description":"海洋🌊","inputSchema":{"type":"object","title":"private-schema"}}'
SECOND = '{"name":"read","inputSchema":{"type":"object"},"_meta":{"note":"private-meta"}}'
BOTH = f"[{FIRST},{SECOND}]"


def _run(*args: str, data: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([sys.executable, "-IS", "-X", "utf8", SCRIPT, *args], input=data, capture_output=True)


def _export(array: str) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": 42, "result": {"tools": json.loads(array)}}, indent=2).encode()


def test_unicode_preview_matches_text_and_preserves_input(tmp_path: Path) -> None:
    path = tmp_path / "tools.json"
    original = _export(BOTH)
    path.write_bytes(original)
    args = (str(path), "--exclude", "查找", "--exclude", "查找", "--exclude", "absent", "--exclude", "absent")
    machine, human = _run(*args, "--json"), _run(*args)
    assert path.read_bytes() == original
    for result in (machine, human):
        assert result.returncode == 0 and not result.stderr
        for hidden in ("海洋", "private-schema", "private-meta", "inputSchema", "description"):
            assert hidden not in result.stdout.decode()

    report = json.loads(machine.stdout)
    before, after = len(BOTH.encode()), len(f"[{SECOND}]".encode())
    assert report["count"] == 2 and report["bytes"] == before
    assert report["largest"] == [
        {"name": "查找", "bytes": len(FIRST.encode())},
        {"name": "read", "bytes": len(SECOND.encode())},
    ]
    assert report["removed"] == {"count": 1, "names": ["查找"], "bytes": len(f"[{FIRST}]".encode())}
    assert report["retained"] == {"count": 1, "names": ["read"], "bytes": after}
    assert report["unknown"] == ["absent"]
    assert report["bytes_saved"] == before - after
    assert report["reduction_percent"] == round((before - after) * 100 / before, 4)
    estimate = report["estimated_tokens"]
    assert estimate["before"] == (before + 3) // 4 and estimate["after"] == (after + 3) // 4
    assert "four UTF-8 bytes" in estimate["method"] and "tokenization" in estimate["method"]

    text = human.stdout.decode()
    assert f"2 tools, {before} UTF-8 bytes" in text
    for item in report["largest"]:
        assert f'{item["bytes"]}  "{item["name"]}"' in text
    assert f'Removed: 1 tool, {report["removed"]["bytes"]} bytes  ["查找"]' in text
    assert f'Retained: 1 tool, {after} bytes  ["read"]' in text
    assert 'Unknown exclusions: ["absent"]' in text
    assert f"{before - after} bytes ({report['reduction_percent']}%)" in text
    assert f"{estimate['before']} before, {estimate['after']} after" in text
    assert estimate["method"] in text


def test_empty_and_unchanged_arrays_include_brackets() -> None:
    for array in ("[]", BOTH):
        unchanged = json.loads(_run("-", "--json", data=_export(array)).stdout)
        assert unchanged["bytes"] == unchanged["retained"]["bytes"] == len(array.encode())
        assert unchanged["removed"] == {"names": [], "count": 0, "bytes": 2}
        assert unchanged["bytes_saved"] == unchanged["reduction_percent"] == 0
    empty = json.loads(_run("-", "--json", "--exclude", "read", "--exclude", "查找", data=_export(BOTH)).stdout)
    assert empty["retained"] == {"names": [], "count": 0, "bytes": 2}
    assert empty["bytes_saved"] == len(BOTH.encode()) - 2


def test_rank_ties_by_name_before_cutting_off_at_ten() -> None:
    tools = [{"name": name, "inputSchema": {"type": "object"}} for name in "lkjihgfedcba"]
    report = json.loads(_run("-", "--json", data=_export(json.dumps(tools))).stdout)
    assert report["count"] == 12
    assert [item["name"] for item in report["largest"]] == list("abcdefghij")


@pytest.mark.parametrize(
    ("data", "diagnostic"),
    [
        (b'{"private":', "Invalid JSON"),
        (b"\xff", "UTF-8"),
        (b'{"id":NaN,"result":{"tools":[]}}', "finite numbers"),
        (b"[]", "result.tools"),
        (b'{"result":{"tools":{}}}', "result.tools"),
        (b'{"error":{"message":"private"},"result":{"tools":[]}}', "result.tools"),
        (b'{"result":{"tools":[],"nextCursor":"private"}}', "nextCursor"),
        (b'{"result":{"tools":[],"nextCursor":""}}', "nextCursor"),
        (b'{"result":{"tools":[],"tools":[]}}', "Duplicate JSON key"),
        (_export("[null]"), "tools[0].name"),
        (_export('[{"name":"  "}]'), "tools[0].name"),
        (_export('[{"name":"private","inputSchema":"private"}]'), "inputSchema"),
        (_export(f"[{SECOND},{SECOND}]"), "Duplicate tool name"),
        (b'{"result":{"tools":[{"name":"private","extra":NaN}]}}', "finite numbers"),
    ],
)
def test_invalid_exports_fail_without_echoing_input(data: bytes, diagnostic: str) -> None:
    result = _run("-", "--json", data=data)
    assert result.returncode == 2 and not result.stdout
    assert diagnostic in result.stderr.decode()
    assert b"private" not in result.stderr and b"Traceback" not in result.stderr

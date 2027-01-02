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

"""Exercise the standalone report using only the Python standard library."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPORT = Path(__file__).resolve().parents[1] / "scripts" / "mcp_catalog_report.py"


def run_report(path, *args):
    return subprocess.run(
        [sys.executable, "-I", "-S", str(REPORT), str(path), *args], capture_output=True, text=True, check=False
    )


def test_preview_includes_extra_fields_and_recounts_array_delimiters(tmp_path):
    first = '{"name":"咖啡","inputSchema":{"type":"object"},"description":"秘密","annotations":{"title":"secret"}}'
    second = '{"name":"B","inputSchema":{"type":"object"}}'
    original = f"[{first},{second}]"
    retained = f"[{second}]"
    export = tmp_path / "catalog.json"
    payload = json.dumps({"result": {"tools": json.loads(original)}}, indent=2)
    export.write_text(payload, encoding="utf-8")
    args = ["--exclude", "咖啡", "--exclude", "unknown", "--exclude", "咖啡"]
    result = run_report(export, *args, "--json")
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    before, after = len(original.encode()), len(retained.encode())
    assert report["before"] == {"count": 2, "bytes": before, "estimated_tokens": (before + 3) // 4}
    assert report["after"] == {"count": 1, "bytes": after, "estimated_tokens": (after + 3) // 4}
    assert report["bytes_removed"] == before - after
    assert report["reduction_percent"] == round(100 * (before - after) / before, 2)
    assert report["largest"] == [{"name": "咖啡", "bytes": len(first.encode())}, {"name": "B", "bytes": len(second)}]
    assert report["removed"] == ["咖啡"]
    assert report["unknown"] == ["unknown"]
    assert report["retained"] == ["B"]
    text = run_report(export, *args)
    assert text.returncode == 0
    assert f"Before: 2 tools, {before} bytes" in text.stdout
    assert f"After: 1 tools, {after} bytes" in text.stdout
    assert report["method"] in text.stdout
    for value in ("秘密", "secret", "inputSchema"):
        assert value not in text.stdout + result.stdout
    assert export.read_text(encoding="utf-8") == payload


@pytest.mark.parametrize("names", ["", "lkjihgfedcba"])
def test_largest_ties_and_empty_preview(tmp_path, names):
    export = tmp_path / "tools"
    tools = [{"name": name, "inputSchema": {"type": "object"}} for name in names]
    export.write_text(json.dumps({"result": {"tools": tools}}))
    unchanged = json.loads(run_report(export, "--json").stdout)
    assert unchanged["before"] == unchanged["after"]
    assert unchanged["reduction_percent"] == 0
    assert [item["name"] for item in unchanged["largest"]] == sorted(names)[:10]
    preview = json.loads(run_report(export, "--json", *(f"--exclude={name}" for name in names)).stdout)
    assert preview["after"] == {"count": 0, "bytes": 2, "estimated_tokens": 1}
    assert preview["removed"] == sorted(names)


@pytest.mark.parametrize(
    ("payload", "diagnostic"),
    [
        ('{"secret":', "UTF-8 JSON"),
        ('{"result":{"tools":{},"secret":0}}', "array"),
        ('{"result":{"tools":[],"nextCursor":"secret"}}', "nextCursor"),
        ('{"result":{"tools":[null]}}', "name"),
        ('{"result":{"tools":[]},"secret":NaN}', "finite numbers"),
        ('{"result":{"tools":[{"name":"secret","inputSchema":{"type":"object"},"description":1}]}}', "description"),
        ('{"result":{"tools":[{"name":"secret"}]}}', "inputSchema"),
        (
            '{"result":{"tools":[{"name":"secret","inputSchema":{"type":"object"}},{"name":"secret"}]}}',
            "Duplicate tool",
        ),
        ('{"result":{"tools":[],"tools":["secret"]}}', "Duplicate JSON"),
        ('{"error":{"message":"secret"}}', "result.tools"),
    ],
)
def test_invalid_input_is_actionable_and_redacted(tmp_path, payload, diagnostic):
    path = tmp_path / "secret.json"
    path.write_text(payload)
    result = run_report(path, "--json")
    assert result.returncode == 2
    assert not result.stdout
    assert diagnostic in result.stderr
    assert "secret" not in result.stderr

# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""从原始 JSONL 行验证离线报告和错误脱敏。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

MODULE = "evaluation.memory.receipt_concentration"
ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "evaluation/memory/receipt_concentration/fixtures"


def item(name, size, revision=1, scope="secret-source", truncated=False):
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": scope,
            "artifact": {"family": "atomic-memory", "artifact_id": f"secret-{name}", "revision": revision},
        },
        "rendered_bytes": size,
        "truncated": truncated,
        "text": "secret-body",
    }


def row(number, *items, key="receipt"):
    return {
        "scope_id": "secret-scope",
        "query": "secret-same-question",
        "content": "secret-full-context",
        "credentials": "secret-token",
        key: {
            "receipt_id": f"secret-receipt-{number}",
            "selected": list(items),
            "used_bytes": 99999,
            "query_digest": "secret-digest",
        },
    }


def save(tmp_path, name, rows):
    path = tmp_path / f"secret-{name}.jsonl"
    path.write_bytes(b"".join((x if isinstance(x, bytes) else json.dumps(x).encode()) + b"\n" for x in rows))
    return path


def run(output, *windows, fails=False):
    # 禁用第三方包加载。命令行的输入和输出路径也带有敏感标记。
    result = subprocess.run(
        [sys.executable, "-S", "-m", MODULE, *windows, "--output", output],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "secret" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    if fails:
        assert result.returncode == 2 and not result.stdout
        return result.stderr
    assert result.returncode == 0 and not result.stdout and not result.stderr
    raw = (output / "report.json").read_text(encoding="utf-8")
    md = (output / "report.md").read_text(encoding="utf-8")
    assert "secret" not in raw + md
    return json.loads(raw), md


def test_exact_example_and_revision_breakdown(tmp_path):
    a = item("A", 100)
    first = save(
        tmp_path,
        "before",
        [
            row(1, a),
            row(2, a, item("B", 100), key="receipt_payload"),
            row(3, item("A", 200, 2, truncated=True)),
            row(1, a),
            {"scope_id": "secret-scope", "receipt": None},
        ],
    )
    second = save(tmp_path, "after", [row(4, item("B", 120), item("A", 180, 2))])
    data, md = run(tmp_path / "secret-result", first, second)
    before, after = data["windows"]
    assert (before["requests"], before["missing_receipts"], before["duplicate_receipts"]) == (3, 1, 1)
    assert (before["rendered_bytes"], after["rendered_bytes"]) == (500, 300)
    assert (before["selections"], before["truncated"]) == (4, 1)
    memory = before["memories"][0]
    assert (memory["selections"], memory["requests"], memory["rendered_bytes"], memory["byte_share_pct"]) == (
        3,
        3,
        400,
        80,
    )
    assert [(r["revision"], r["requests"], r["rendered_bytes"], r["truncated"]) for r in memory["revisions"]] == [
        (1, 2, 200, 0),
        (2, 1, 200, 1),
    ]
    assert before["top_by_selections"]["requests"] == 3
    change = data["comparison"][0]
    assert change["after_share_pct"] == 60 and change["delta_bytes"] == -220 and change["delta_pp"] == -20
    assert "400 B (80.00%) | 180 B (60.00%) | -220 B | -20.00 pp" in md


def test_cross_scope_same_id_repeated_items_and_empty_receipts(tmp_path):
    first = save(
        tmp_path,
        "before",
        [
            row(1, item("A", 7), item("A", 11), item("A", 17, 2), item("A", 22, scope="secret-other")),
            row(2, {"kind": "experience", "rendered_bytes": 99999}),
            row(3),
            {"scope_id": "secret-scope"},
        ],
    )
    second = save(tmp_path, "after", [row(4, item("A", 4), item("B", 10))])
    data, md = run(tmp_path / "reports", first, second)
    before = data["windows"][0]
    assert (before["selections"], before["requests"], before["missing_receipts"]) == (4, 3, 1)
    assert before["rendered_bytes"] == 57
    other, main = before["memories"]
    assert main["source"] != other["source"]
    assert (main["requests"], main["selections"], main["rendered_bytes"]) == (1, 3, 35)
    assert main["revisions"][0]["requests"] == 1
    assert before["top_by_selections"]["requests"] == 1
    assert before["top_by_selections"]["request_coverage_pct"] == pytest.approx(100 / 3)
    assert [r["presence"] for r in data["comparison"]] == ["first_only", "both", "second_only"]
    assert "first_only" in md and "second_only" in md


def test_zero_bytes_and_missing_only_window(tmp_path):
    empty = save(tmp_path, "empty", [{"scope_id": "secret-scope", "receipt_payload": None}])
    zero = save(tmp_path, "zero", [row(1, item("A", 0)), row(2)])
    data, md = run(tmp_path / "reports", empty, zero)
    first, second = data["windows"]
    assert first["requests"] == 0 and first["missing_receipts"] == 1
    assert first["top_by_byte_share"]["byte_share_pct"] is None
    assert second["requests"] == 2 and second["memories"][0]["byte_share_pct"] is None
    assert data["comparison"][0]["delta_pp"] is None and "n/a" in md


def test_top_ten_and_aliases_are_order_independent(tmp_path):
    rows = [row(i, item(f"{i:02}", 1)) for i in range(12)]
    rows += [row(12, item("11", 80)), row(13, item("10", 1))]
    forward = save(tmp_path, "forward", rows)
    reverse = save(tmp_path, "reverse", reversed(rows))
    data, md = run(tmp_path / "one", forward)
    assert run(tmp_path / "two", reverse) == (data, md)
    assert "comparison" not in data and "Change from window" not in md
    window = data["windows"][0]
    assert window["top_by_selections"]["memories"] == ["M11", "M12", *(f"M{i}" for i in range(1, 9))]
    assert window["top_by_byte_share"]["memories"] == ["M12", "M11", *(f"M{i}" for i in range(1, 9))]


@pytest.mark.parametrize(
    "invalid",
    [
        b'{"secret":',
        b"\xffsecret",
        b" ",
        b"[]",
        b'{"scope_id":"secret","scope_id":"secret"}',
        b'{"scope_id":"secret-scope","receipt":NaN}',
        {"scope_id": "secret-scope", "receipt": {}},
        {"scope_id": "secret-scope", "receipt": {"receipt_id": "secret", "selected": None}},
        {"scope_id": "secret-scope", "receipt": None, "receipt_payload": None},
        row(2, item("A", -1)),
        row(2, item("A", True)),
        row(2, item("A", 0.4)),
        row(2, item("A", 1, revision=0)),
        row(2, item("A", 1, revision=True)),
        row(2, item("A", 1, truncated=1)),
        row(2, item("A", 1, scope=" ")),
        row(2, {"kind": "atomic-memory"}),
        {**row(2), "receipt": {"receipt_id": " ", "selected": []}},
        row(1, item("A", 9)),
        {**row(3), "scope_id": "secret-other"},
    ],
)
def test_bad_rows_are_reported_without_values(tmp_path, invalid):
    first = save(tmp_path, "input", [row(1, item("A", 10)), invalid])
    output = tmp_path / "reports"
    error = run(output, first, fails=True)
    assert "Window 1, line 2" in error and not output.exists()


def test_duplicate_windows_with_only_ignored_fields_changed(tmp_path):
    original = row(1, item("A", 10))
    replay = {**original, "content": "secret-other-context", "query": "secret-different-question"}
    replay["receipt_payload"] = replay.pop("receipt")
    data, _md = run(tmp_path / "reports", save(tmp_path, "input", [original, replay]))
    assert data["windows"][0]["requests"] == 1 and data["windows"][0]["duplicate_receipts"] == 1


def test_other_window_scope_and_file_failures(tmp_path):
    first = save(tmp_path, "before", [row(1)])
    second = save(tmp_path, "after", [{**row(2), "scope_id": "secret-other"}])
    output = tmp_path / "secret-reports"
    assert "Window 2, line 1" in run(output, first, second, fails=True)
    assert run(output, tmp_path / "secret-missing", fails=True)
    assert not output.exists()
    run(output, first)
    previous = (output / "report.md").read_bytes()
    assert run(output, second, fails=True)
    assert (output / "report.md").read_bytes() == previous


def test_redacted_local_server_fixture(tmp_path):
    data, md = run(tmp_path / "reports", FIXTURES / "before.jsonl", FIXTURES / "after.jsonl")
    first, second = data["windows"]
    assert (first["requests"], first["selections"], first["rendered_bytes"]) == (3, 6, 1943)
    assert (second["requests"], second["selections"], second["rendered_bytes"], second["truncated"]) == (2, 2, 531, 1)
    assert "-908 B | -8.55 pp" in md and "-504 B | +8.55 pp" in md


def test_independent_windows_reusing_receipt_id_do_not_round_a_real_shift_to_zero(tmp_path):
    first = save(tmp_path, "before", [row(1, item("A", 33333), item("B", 66667))])
    second = save(tmp_path, "after", [row(1, item("A", 33334, revision=2), item("B", 66666))])
    data, md = run(tmp_path / "reports", first, second)
    assert [window["requests"] for window in data["windows"]] == [1, 1]
    assert [row["delta_bytes"] for row in data["comparison"]] == [1, -1]
    assert [row["delta_pp"] for row in data["comparison"]] == [0.001, -0.001]
    assert "+0.001 pp" in md and "-0.001 pp" in md


def test_equal_proportions_with_different_byte_totals_are_unchanged(tmp_path):
    first = save(tmp_path, "before", [row(1, item("A", 1), item("B", 2))])
    second = save(tmp_path, "after", [row(2, item("A", 111), item("B", 222))])
    data, md = run(tmp_path / "reports", first, second)
    assert [row["delta_pp"] for row in data["comparison"]] == [0, 0]
    assert md.count("+0.00 pp") == 2

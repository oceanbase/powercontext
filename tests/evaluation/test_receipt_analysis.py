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

"""Observable CLI behavior of the offline Atomic Memory receipt report."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SUITE = Path(__file__).resolve().parents[2] / "evaluation/memory/receipt_analysis"


def _item(name="a", size=100, revision=1, truncated=False, source="private-scope"):
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": source,
            "artifact": {"family": "atomic-memory", "artifact_id": f"private-{name}", "revision": revision},
        },
        "rendered_bytes": size,
        "truncated": truncated,
    }


def _row(number, *items):
    return {"scope_id": "private-scope", "receipt": {"receipt_id": f"private-receipt-{number}", "selected": items}}


def _save(path, *rows):
    path.write_bytes(b"".join((row if isinstance(row, bytes) else json.dumps(row).encode()) + b"\n" for row in rows))
    return path


def _run(output, *inputs):
    # Isolate the CLI from the checkout's packages and site configuration.
    return subprocess.run(
        [sys.executable, "-I", "-S", SUITE / "report.py", *inputs, "--output", output],
        capture_output=True,
        text=True,
        check=False,
    )


def _reports(tmp_path, *inputs):
    output = tmp_path / "private-output"
    result = _run(output, *inputs)
    assert result.returncode == 0, result.stderr
    data = (output / "report.json").read_text(encoding="utf-8")
    markdown = (output / "report.md").read_text(encoding="utf-8")
    assert "private-" not in data + markdown + result.stdout + result.stderr
    return json.loads(data), markdown


def test_two_windows_group_exact_revisions_without_double_counting(tmp_path):
    before = _save(
        tmp_path / "private-before",
        _row(1, _item()),
        _row(2, _item()),
        _row(3, _item(size=200, revision=2, truncated=True), _item("b")),
    )
    after = _save(tmp_path / "private-after", _row(4, _item("c", 120), _item(size=180, revision=2)))
    report, md = _reports(tmp_path, before, after)
    first, second = report["windows"]
    assert (first["measured_requests"], first["selections"], first["rendered_bytes"]) == (3, 4, 500)
    a = first["memories"]["S1/M1"]
    assert (a["distinct_requests"], a["selections"], a["rendered_bytes"], a["byte_share_pct"]) == (3, 3, 400, 80)
    assert [
        (r["revision"], r["selections"], r["rendered_bytes"], r["truncated_selections"]) for r in a["revisions"]
    ] == [(1, 2, 200, 0), (2, 1, 200, 1)]
    assert second["rendered_bytes"] == 300
    assert second["memories"]["S1/M1"]["byte_share_pct"] == 60
    changes = {(r["memory"], r["revision"]): r for r in report["changes"]}
    assert changes["S1/M1", None]["rendered_bytes_delta"] == -220
    assert changes["S1/M1", None]["byte_share_delta_pp"] == -20
    assert changes["S1/M1", 1]["presence"] == "first_only"
    assert changes["S1/M1", 2]["rendered_bytes_delta"] == -20
    assert changes["S1/M2", None]["presence"] == "first_only"
    assert changes["S1/M3", None]["presence"] == "second_only"
    assert "| S1/M1 | all | 3 | 3 | 400 B | 80.00% | 1 |" in md
    assert "| S1/M1 | 2 | 1 | 1 | 200 B | 40.00% | 1 |" in md
    assert "| S1/M1 | all | 1 | 1 | 180 B | 60.00% | 0 |" in md
    assert "| S1/M1 | all | both | -220 B | -20.00 pp |" in md
    assert "| S1/M2 | all | first only | -100 B | -20.00 pp |" in md
    assert "| S1/M3 | all | second only | +120 B | +40.00 pp |" in md


def test_uses_only_atomic_projection_and_counts_unique_receipts_not_questions(tmp_path):
    first = _row(1, _item(), _item(truncated=True), _item(revision=2), {"kind": "code", "rendered_bytes": 9999})
    first.update({"query_text": "private-query", "prepared_content": "private-content", "token": "private-token"})
    first["receipt"].update({"query_digest": "private-digest", "content_digest": "private-body", "used_bytes": 10000})
    second = _row(2, _item())
    second["receipt"]["query_digest"] = "private-digest"
    second["receipt_payload"] = second.pop("receipt")
    path = _save(
        tmp_path / "private-diagnostics",
        first,
        second,
        first,
        _row(3),
        _row(4, {"kind": "topic-memory", "rendered_bytes": 1234}),
        {"scope_id": "private-scope", "receipt": None},
        {"scope_id": "private-scope"},
    )
    report, md = _reports(tmp_path, path)
    assert "changes" not in report
    (window,) = report["windows"]
    assert (window["measured_requests"], window["missing_receipts"], window["duplicate_receipts"]) == (4, 2, 1)
    assert (window["selections"], window["distinct_requests"], window["rendered_bytes"]) == (4, 2, 400)
    memory = window["memories"]["S1/M1"]
    assert (memory["selections"], memory["distinct_requests"], memory["truncated_selections"]) == (4, 2, 1)
    assert memory["revisions"][0]["distinct_requests"] == 2
    assert "Measured requests 4 · Missing receipts 2 · Duplicate receipts 1" in md
    assert "| S1/M1 | 1 | 3 | 2 | 300 B | 75.00% | 1 |" in md


def test_overlapping_windows_count_each_receipt_once_per_window(tmp_path):
    row = _row(1, _item())
    first = _save(tmp_path / "first", row, row)
    second = _save(tmp_path / "second", row, _row(2), row)
    report, _ = _reports(tmp_path, first, second)
    assert [window["measured_requests"] for window in report["windows"]] == [1, 2]
    assert all(window["duplicate_receipts"] == 1 for window in report["windows"])
    assert all(window["rendered_bytes"] == 100 for window in report["windows"])
    assert all(change["rendered_bytes_delta"] == 0 for change in report["changes"])


def test_empty_selection_and_missing_diagnostic_are_different_even_without_memories(tmp_path):
    empty = _save(tmp_path / "empty", _row(1))
    missing = _save(tmp_path / "missing", {"scope_id": "private-scope", "receipt_payload": None})
    report, md = _reports(tmp_path, empty, missing)
    assert [(w["measured_requests"], w["missing_receipts"]) for w in report["windows"]] == [(1, 0), (0, 1)]
    assert all(not w["memories"] and not w["byte_share_available"] for w in report["windows"])
    assert report["changes"] == []
    assert "Measured requests 1 · Missing receipts 0" in md
    assert "Measured requests 0 · Missing receipts 1" in md
    assert "Byte share unavailable" in md


def test_source_scopes_are_distinct_even_when_request_scope_and_artifact_ids_match(tmp_path):
    a = _item(source="private-other")
    before = _save(tmp_path / "before", _row(1, a, _item(size=300)))
    after = _save(tmp_path / "after", _row(2, _item(size=300), a))
    report, md = _reports(tmp_path, before, after)
    for window in report["windows"]:
        assert window["memories"]["S2/M1"]["byte_share_pct"] == 25
        assert window["memories"]["S1/M2"]["byte_share_pct"] == 75
    assert all(change["rendered_bytes_delta"] == 0 for change in report["changes"])
    assert "| S2/M1 | all | both | +0 B | +0.00 pp |" in md


def test_zero_bytes_are_unavailable_including_comparison(tmp_path):
    before = _save(tmp_path / "before", _row(1, _item(size=0)), _row(2))
    after = _save(tmp_path / "after", _row(3, _item()))
    report, md = _reports(tmp_path, before, after)
    first = report["windows"][0]
    assert first["byte_share_available"] is False
    assert first["memories"]["S1/M1"]["byte_share_pct"] is None
    assert all(change["byte_share_delta_pp"] is None for change in report["changes"])
    assert "| S1/M1 | all | 1 | 1 | 0 B | unavailable | 0 |" in md
    assert "| S1/M1 | all | both | +100 B | unavailable |" in md


def test_independent_top_ten_rankings_keep_full_totals(tmp_path):
    rows = [_row(f"{i}-{j}", _item(str(i), 120 * (i + 1) // (11 - i))) for i in range(11) for j in range(11 - i)]
    report, md = _reports(tmp_path, _save(tmp_path / "window", *rows))
    (window,) = report["windows"]
    assert window["selections"] == 66
    assert len(window["memories"]) == 11
    for title, key, order in (
        ("selections", "top_by_selections", range(1, 11)),
        ("byte share", "top_by_byte_share", range(11, 1, -1)),
    ):
        expected = [f"S1/M{i}" for i in order]
        assert window[key] == expected
        section = md.split(f"### Top 10 by {title}")[1].split("###")[0]
        assert [line.split()[1] for line in section.splitlines() if line.startswith("| S")] == expected


def test_sanitized_server_receipts_and_unrounded_percentage_point_delta(tmp_path):
    fixtures = SUITE / "fixtures"
    report, md = _reports(tmp_path, fixtures / "before.jsonl", fixtures / "after.jsonl")
    first, second = report["windows"]
    assert (first["measured_requests"], first["selections"], first["rendered_bytes"]) == (4, 4, 213 + 213 + 210 + 935)
    assert (second["measured_requests"], second["truncated_selections"], second["rendered_bytes"]) == (3, 1, 335 + 203)
    assert report["changes"][0]["byte_share_delta_pp"] == round(100 * (335 / 538 - 1361 / 1571), 2)
    assert "| S1/M1 | all | both | -1026 B | -24.37 pp |" in md


@pytest.mark.parametrize(
    "bad",
    [
        b'{"private-key":',
        b"private-invalid-utf8\xff",
        b'{"scope_id":"private-a","scope_id":"private-b"}',
        {"scope_id": "private-scope", "receipt": {"receipt_id": "private-id"}},
        _row(2, {"kind": "atomic-memory"}),
        _row(2, _item(revision=True)),
        _row(2, _item(revision=0)),
        _row(2, _item(size=-1)),
        _row(2, _item(size=True)),
        _row(2, _item(truncated="private-string")),
        _row(2, _item(source="")),
        _row(1, _item(truncated=True)),
        {"scope_id": "private-mismatch", "receipt": None},
    ],
)
def test_bad_records_fail_closed_with_location_only(tmp_path, bad):
    path = _save(tmp_path / "private-file", _row(1, _item()), bad)
    output = tmp_path / "private-output"
    result = _run(output, path)
    assert result.returncode != 0
    assert "window 1, line 2" in result.stderr
    assert "private-" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert not output.exists()


def test_rejects_conflicting_receipts_and_mismatched_scopes_between_files(tmp_path):
    first = _save(tmp_path / "first", _row(1))
    for row, message in (
        (_row(1, _item()), "conflicting duplicate receipt"),
        ({"scope_id": "private-different", "receipt_payload": None}, "mismatched request Scope"),
    ):
        second = _save(tmp_path / "private-second", row)
        result = _run(tmp_path / "output", first, second)
        assert result.returncode != 0
        assert f"window 2, line 1: {message}" in result.stderr
        assert "private-" not in result.stderr + result.stdout

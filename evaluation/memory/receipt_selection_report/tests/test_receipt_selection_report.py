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

"""Behavior tests for evaluation.memory.receipt_selection_report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evaluation.memory.receipt_selection_report import (
    AnalysisError,
    analyze_windows,
    build_json_report,
    render_markdown_report,
)
from evaluation.memory.receipt_selection_report.analyzer import parse_window_text
from evaluation.memory.receipt_selection_report.cli import main as cli_main


def _atomic_item(
    scope_id: str,
    artifact_id: str,
    revision: int,
    rendered_bytes: int,
    *,
    truncated: bool = False,
) -> dict[str, object]:
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": scope_id,
            "artifact": {
                "family": "atomic-memory",
                "artifact_id": artifact_id,
                "revision": revision,
            },
        },
        "rendered_bytes": rendered_bytes,
        "truncated": truncated,
    }


def _row(
    scope_id: str,
    receipt_id: str | None,
    selected: list[dict[str, object]] | None = None,
    *,
    diagnostics: bool = False,
    extra: dict[str, object] | None = None,
) -> str:
    payload: dict[str, object] | None = (
        None if receipt_id is None else {"receipt_id": receipt_id, "selected": selected or []}
    )
    key = "receipt_payload" if diagnostics else "receipt"
    obj: dict[str, object] = {"scope_id": scope_id, key: payload}
    if extra:
        obj.update(extra)
    return json.dumps(obj)


def _write_jsonl(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_acceptance_example_80_to_60_percent_and_minus_220b(tmp_path: Path) -> None:
    w1 = _write_jsonl(
        tmp_path / "window-1.jsonl",
        [
            _row("raw-scope-alpha", "raw-r1", [_atomic_item("raw-scope-alpha", "alpha-A", 1, 100)]),
            _row(
                "raw-scope-alpha",
                "raw-r2",
                [
                    _atomic_item("raw-scope-alpha", "alpha-A", 1, 100),
                    _atomic_item("raw-scope-alpha", "beta-B", 1, 100, truncated=True),
                ],
            ),
            _row("raw-scope-alpha", "raw-r3", [_atomic_item("raw-scope-alpha", "alpha-A", 2, 200)]),
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "window-2.jsonl",
        [
            _row("raw-scope-alpha", "raw-r4", [_atomic_item("raw-scope-alpha", "alpha-A", 2, 180)]),
            _row("raw-scope-alpha", "raw-r5", [_atomic_item("raw-scope-alpha", "beta-B", 1, 120)]),
        ],
    )

    analysis = analyze_windows([w1, w2])
    json_report = build_json_report(analysis)
    md_report = render_markdown_report(analysis)

    win1 = json_report["windows"][0]
    win2 = json_report["windows"][1]
    assert win1["measured_requests"] == 3
    assert win1["total_rendered_bytes"] == 500
    assert win2["total_rendered_bytes"] == 300

    entry_a_w1 = next(entry for entry in win1["entries"] if entry["memory_alias"] == "M1")
    assert entry_a_w1["selections"] == 3
    assert entry_a_w1["distinct_requests"] == 3
    assert entry_a_w1["rendered_bytes"] == 400
    assert entry_a_w1["byte_share_pct"] == pytest.approx(80.0)
    assert [(r["revision"], r["selections"], r["rendered_bytes"]) for r in entry_a_w1["revisions"]] == [
        (1, 2, 200),
        (2, 1, 200),
    ]

    comp_a = next(entry for entry in json_report["comparison"]["entries"] if entry["memory_alias"] == "M1")
    assert comp_a["window_1_byte_share_pct"] == pytest.approx(80.0)
    assert comp_a["window_2_byte_share_pct"] == pytest.approx(60.0)
    assert comp_a["delta_rendered_bytes"] == -220
    assert comp_a["delta_byte_share_pp"] == pytest.approx(-20.0)

    assert "-220 B" in md_report
    assert "-20.00 pp" in md_report
    assert "80.00%" in md_report
    assert "60.00%" in md_report
    for raw_token in ("raw-scope-alpha", "raw-r1", "raw-r4", "alpha-A", "beta-B"):
        assert raw_token not in json.dumps(json_report)
        assert raw_token not in md_report
    assert "cannot establish recall relevance" in md_report


def test_deduplicates_identical_receipt_and_counts_distinct_receipts_separately(tmp_path: Path) -> None:
    repeated = _row("scope-1", "r1", [_atomic_item("scope-1", "mem-a", 1, 100)])
    same_question_new_receipt = _row("scope-1", "r2", [_atomic_item("scope-1", "mem-a", 1, 100)])
    same_receipt_two_revs = _row(
        "scope-1",
        "r3",
        [
            _atomic_item("scope-1", "mem-a", 1, 50),
            _atomic_item("scope-1", "mem-a", 2, 50, truncated=True),
        ],
    )
    w1 = _write_jsonl(tmp_path / "w1.jsonl", [repeated, repeated, same_question_new_receipt, same_receipt_two_revs])
    analysis = analyze_windows([w1])
    win = analysis.window_1
    assert win.total_rows == 4
    assert win.duplicate_rows_skipped == 1
    assert win.measured_requests == 3
    assert win.total_selections == 4
    assert win.total_rendered_bytes == 300
    assert win.total_truncated_selections == 1
    entry = win.entries[0]
    assert entry.selections == 4
    assert entry.distinct_requests == 3
    assert entry.truncated_selections == 1


def test_conflicting_duplicate_and_malformed_rows_report_line_without_echo() -> None:
    sentinel_query = "QUERY_BODY_SENTINEL_999"
    sentinel_id = "RAW_RECEIPT_ID_SENTINEL_888"
    conflict = "\n".join([
        _row("scope-1", sentinel_id, [_atomic_item("scope-1", "mem-a", 1, 100)]),
        _row("scope-1", sentinel_id, [_atomic_item("scope-1", "mem-a", 1, 120)]),
    ])
    with pytest.raises(AnalysisError) as exc_info:
        parse_window_text(conflict, label="window-1")
    message = str(exc_info.value)
    assert "line 2" in message
    assert sentinel_id not in message

    malformed = "\n".join([
        _row("scope-1", "r1", []),
        f'{{"broken": "{sentinel_query}',
    ])
    with pytest.raises(AnalysisError) as bad_info:
        parse_window_text(malformed, label="window-1")
    bad_message = str(bad_info.value)
    assert "line 2" in bad_message
    assert sentinel_query not in bad_message


def test_missing_receipt_vs_empty_selection_and_zero_byte_share_unavailable(tmp_path: Path) -> None:
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            _row("scope-1", "r1", []),
            _row(
                "scope-1",
                "r2",
                [
                    {
                        "kind": "topic-memory",
                        "artifact_address": {
                            "scope_id": "scope-1",
                            "artifact": {"family": "topic-memory", "artifact_id": "topic-1", "revision": 1},
                        },
                        "rendered_bytes": 999,
                        "truncated": False,
                    }
                ],
            ),
            _row("scope-1", None),
        ],
    )
    analysis = analyze_windows([w1])
    win = analysis.window_1
    assert win.measured_requests == 2
    assert win.empty_atomic_requests == 2
    assert win.missing_receipts == 1
    assert win.total_rendered_bytes == 0
    assert win.byte_share_available is False
    md = render_markdown_report(analysis)
    assert "unavailable" in md


def test_diagnostics_projection_and_cross_source_scope_separation(tmp_path: Path) -> None:
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            _row(
                "req-scope",
                "r1",
                [
                    _atomic_item("source-alpha", "shared-id", 1, 100),
                    _atomic_item("source-beta", "shared-id", 1, 300),
                ],
                diagnostics=True,
                extra={
                    "query_text": "SENSITIVE_QUERY_TEXT",
                    "query_digest": "sha256:SENSITIVE_DIGEST",
                    "prepared_content": "SENSITIVE_BODY_TEXT",
                    "api_key": "sk-SENSITIVE-KEY",
                },
            )
        ],
    )
    analysis = analyze_windows([w1])
    assert len(analysis.window_1.entries) == 2
    assert {e.source_scope_alias for e in analysis.window_1.entries} == {"S2", "S3"}
    serialized = json.dumps(build_json_report(analysis)) + render_markdown_report(analysis)
    for sensitive in (
        "req-scope",
        "source-alpha",
        "source-beta",
        "shared-id",
        "SENSITIVE_QUERY_TEXT",
        "SENSITIVE_DIGEST",
        "SENSITIVE_BODY_TEXT",
        "sk-SENSITIVE-KEY",
    ):
        assert sensitive not in serialized


def test_mismatched_request_scopes_rejected_and_top_ten_capped(tmp_path: Path) -> None:
    w1 = _write_jsonl(tmp_path / "w1.jsonl", [_row("scope-alpha", "r1", [])])
    w2 = _write_jsonl(tmp_path / "w2.jsonl", [_row("scope-beta", "r2", [])])
    with pytest.raises(AnalysisError) as exc_info:
        analyze_windows([w1, w2])
    assert "scope-alpha" not in str(exc_info.value)
    assert "scope-beta" not in str(exc_info.value)

    many_items = [_atomic_item("scope-alpha", f"mem-{i:02d}", 1, (i + 1) * 10) for i in range(12)]
    w_big = _write_jsonl(tmp_path / "big.jsonl", [_row("scope-alpha", "r1", many_items)])
    w_only = _write_jsonl(tmp_path / "only.jsonl", [_row("scope-alpha", "r2", [many_items[0]])])
    analysis = analyze_windows([w_big, w_only])
    assert len(analysis.window_1.top_by_selections) == 10
    assert len(analysis.window_1.top_by_byte_share) == 10
    assert len(analysis.window_1_only_aliases) == 11
    assert analysis.window_2_only_aliases == ()


def test_cli_writes_json_and_markdown_reports(tmp_path: Path) -> None:
    w1 = _write_jsonl(tmp_path / "w1.jsonl", [_row("s", "r1", [_atomic_item("s", "a", 1, 100)])])
    w2 = _write_jsonl(tmp_path / "w2.jsonl", [_row("s", "r2", [_atomic_item("s", "a", 2, 80)])])
    json_out = tmp_path / "out" / "report.json"
    md_out = tmp_path / "out" / "report.md"
    code = cli_main([str(w1), str(w2), "--json-out", str(json_out), "--markdown-out", str(md_out)])
    assert code == 0
    report = json.loads(json_out.read_text(encoding="utf-8"))
    md = md_out.read_text(encoding="utf-8")
    assert report["comparison"]["entries"][0]["delta_rendered_bytes"] == -20
    assert "-20 B" in md


def test_invalid_utf8_has_physical_line_number_and_no_payload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.jsonl"
    prefix = (_row("scope", "r1") + "\r\n").encode("utf-8")
    path.write_bytes(prefix * 4 + b"private-payload\xff\n")
    assert cli_main([str(path)]) == 2
    captured = capsys.readouterr()
    assert "window-1 line 5" in captured.err
    assert "UTF-8" in captured.err
    assert "private-payload" not in captured.err
    assert not captured.out


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
def test_embedded_unicode_separator_is_not_a_jsonl_boundary(tmp_path: Path, separator: str) -> None:
    row = json.dumps({"scope_id": f"left{separator}right", "receipt": None}, ensure_ascii=False)
    path = tmp_path / "physical.jsonl"
    path.write_bytes((row + "\r\n" + row).encode("utf-8"))
    assert parse_window_text(row + "\n" + row, label="window-1").total_rows == 2
    assert analyze_windows([path]).window_1.total_rows == 2

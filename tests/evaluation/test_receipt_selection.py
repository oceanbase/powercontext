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

"""Behavior tests for the offline Atomic Memory receipt selection analyzer."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from evaluation.memory.receipt_selection import (
    REPORT_SCHEMA_VERSION,
    ReceiptAnalysisError,
    analyze_window,
    analyze_windows,
    render_markdown,
    report_to_dict,
)
from evaluation.memory.receipt_selection.cli import main

_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "evaluation" / "memory" / "receipt_selection" / "fixtures"


def _atomic_item(
    artifact_id: str,
    *,
    source_scope: str = "req-scope",
    revision: int = 1,
    rendered_bytes: int = 100,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": source_scope,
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
    receipt_id: str,
    selected: list[dict[str, Any]],
    *,
    scope_id: str = "req-scope",
    key: str = "receipt",
    extras: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "scope_id": scope_id,
        key: {"receipt_id": receipt_id, "selected": selected},
    }
    if extras:
        payload.update(extras)
    return payload


def _write_jsonl(path: Path, rows: Sequence[dict[str, Any] | str]) -> Path:
    lines = [row if isinstance(row, str) else json.dumps(row, separators=(",", ":")) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_issue_3610_reference_example_80_to_60_percent_both_formats(tmp_path: Path) -> None:
    """Verify the exact 400/500 B (80%) -> 180/300 B (60%) (-220 B, -20 pp) scenario in JSON and Markdown."""
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            _row("R1", [_atomic_item("A", revision=1, rendered_bytes=100)]),
            _row(
                "R2",
                [
                    _atomic_item("A", revision=1, rendered_bytes=100),
                    _atomic_item("B", revision=1, rendered_bytes=100),
                ],
            ),
            _row("R3", [_atomic_item("A", revision=2, rendered_bytes=200)]),
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            _row("R4", [_atomic_item("A", revision=2, rendered_bytes=180)]),
            _row("R5", [_atomic_item("B", revision=1, rendered_bytes=120)]),
        ],
    )

    report = analyze_windows(w1, w2)
    payload = report_to_dict(report)
    md = render_markdown(report)

    assert payload["schema_version"] == REPORT_SCHEMA_VERSION
    assert payload["mode"] == "two_window_comparison"

    win1 = payload["windows"][0]
    assert win1["measured_request_count"] == 3
    assert win1["total_selection_count"] == 4
    assert win1["total_rendered_bytes"] == 500

    mem_a_w1 = win1["top_by_byte_share"][0]
    assert mem_a_w1["memory_alias"] == "memory-1"
    assert mem_a_w1["selection_count"] == 3
    assert mem_a_w1["distinct_request_count"] == 3
    assert mem_a_w1["rendered_bytes"] == 400
    assert mem_a_w1["byte_share_pct"] == 80.0
    assert [(r["revision"], r["selection_count"], r["rendered_bytes"]) for r in mem_a_w1["revisions"]] == [
        (1, 2, 200),
        (2, 1, 200),
    ]

    win2 = payload["windows"][1]
    assert win2["total_rendered_bytes"] == 300
    mem_a_w2 = next(m for m in win2["memories"] if m["memory_alias"] == "memory-1")
    assert mem_a_w2["rendered_bytes"] == 180
    assert mem_a_w2["byte_share_pct"] == 60.0

    comp_a = next(e for e in payload["comparison"]["entries"] if e["memory_alias"] == "memory-1")
    assert comp_a["presence"] == "both"
    assert comp_a["rendered_bytes_delta"] == -220
    assert comp_a["byte_share_pp_delta"] == -20.0

    assert "-220 B" in md
    assert "-20.00 pp" in md
    assert "400 B" in md
    assert "80.00%" in md
    assert "180 B" in md
    assert "60.00%" in md


def test_selections_distinct_requests_truncations_and_non_atomic_filtering(tmp_path: Path) -> None:
    """Count selections, distinct requests, rendered bytes, and truncations separately; ignore non-atomic kinds."""
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            # Same memory appears with two revisions in one receipt -> 2 selections, 1 distinct request.
            # Full prepared context size (`used_bytes`, `content_bytes`) and non-atomic items must not affect totals.
            {
                "scope_id": "S1",
                "status": "ready",
                "content_bytes": 7500,
                "receipt": {
                    "receipt_id": "R1",
                    "used_bytes": 7500,
                    "selected": [
                        _atomic_item("A", source_scope="S1", revision=1, rendered_bytes=120, truncated=True),
                        _atomic_item("A", source_scope="S1", revision=2, rendered_bytes=80, truncated=False),
                        {
                            "kind": "topic-memory",
                            "artifact_address": {
                                "scope_id": "S1",
                                "artifact": {"family": "topic-memory", "artifact_id": "T1", "revision": 1},
                            },
                            "rendered_bytes": 1500,
                            "truncated": True,
                        },
                        {
                            "kind": "code",
                            "code_evidence": {
                                "scope_id": "S1",
                                "fingerprint": "fp",
                                "path": "src/app.py",
                                "file_sha256": "deadbeef",
                                "start_line": 1,
                                "end_line": 10,
                                "snippet_sha256": "cafebabe",
                            },
                            "rendered_bytes": 900,
                            "truncated": False,
                        },
                    ],
                },
            },
            # Diagnostics export projection (`receipt_payload`) with non-atomic item only -> 0 atomic selections.
            {
                "scope_id": "S1",
                "receipt_payload": {
                    "receipt_id": "R2",
                    "selected": [
                        {
                            "kind": "experience",
                            "artifact_address": {
                                "scope_id": "S1",
                                "artifact": {"family": "experience", "artifact_id": "E1", "revision": 1},
                            },
                            "rendered_bytes": 400,
                            "truncated": False,
                        }
                    ],
                },
            },
        ],
    )

    report = analyze_window(w1)
    win = report.windows[0]
    assert win.measured_request_count == 2
    assert win.empty_selection_request_count == 1
    assert win.total_selection_count == 2
    assert win.total_rendered_bytes == 200
    assert win.total_truncated_count == 1

    mem = win.memories[0]
    assert mem.selection_count == 2
    assert mem.distinct_request_count == 1
    assert mem.rendered_bytes == 200
    assert mem.truncated_count == 1
    assert [(r.revision, r.selection_count, r.distinct_request_count, r.truncated_count) for r in mem.revisions] == [
        (1, 1, 1, 1),
        (2, 1, 1, 0),
    ]


def test_empty_selection_vs_missing_receipt_and_zero_byte_share_unavailable(tmp_path: Path) -> None:
    """Valid empty receipts count as measured requests; missing receipts are excluded; zero-byte share is unavailable."""
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            _row("R1", [], scope_id="S1"),
            {"scope_id": "S1", "receipt": None},
            {"scope_id": "S1", "receipt_payload": None},
            {"scope_id": "S1", "status": "ready"},
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            _row("R2", [_atomic_item("A", source_scope="S1", rendered_bytes=0)], scope_id="S1"),
        ],
    )

    report = analyze_windows(w1, w2)
    win1, win2 = report.windows
    assert win1.measured_request_count == 1
    assert win1.empty_selection_request_count == 1
    assert win1.missing_receipt_count == 3
    assert win1.total_rendered_bytes == 0
    assert win1.byte_share_available is False
    assert win1.top_by_selection_count == ()
    assert win1.top_by_byte_share == ()

    assert win2.measured_request_count == 1
    assert win2.total_selection_count == 1
    assert win2.total_rendered_bytes == 0
    assert win2.byte_share_available is False
    assert len(win2.top_by_selection_count) == 1
    assert win2.top_by_selection_count[0].byte_share_pct is None
    assert win2.top_by_byte_share == ()

    assert report.comparison is not None
    assert report.comparison.byte_share_comparison_available is False
    assert report.comparison.entries[0].byte_share_pp_delta is None

    md = render_markdown(report)
    assert "unavailable" in md


def test_deduplication_repeated_question_and_conflicting_duplicate_rejection(tmp_path: Path) -> None:
    """Identical duplicate receipt_id does not inflate; distinct receipt_ids count separately; conflicts fail."""
    w_ok = _write_jsonl(
        tmp_path / "ok.jsonl",
        [
            _row("R1", [_atomic_item("A", rendered_bytes=100)]),
            # Exact duplicate of R1 -> deduplicated.
            _row("R1", [_atomic_item("A", rendered_bytes=100)]),
            # Repeated question with a different receipt_id -> counts separately.
            _row("R2", [_atomic_item("A", rendered_bytes=100)]),
        ],
    )
    ok_report = analyze_window(w_ok)
    win = ok_report.windows[0]
    assert win.total_rows == 3
    assert win.measured_request_count == 2
    assert win.duplicate_receipt_count == 1
    assert win.total_selection_count == 2
    assert win.total_rendered_bytes == 200

    raw_receipt_id = "rcpt-raw-conflict-999"
    w_conflict = _write_jsonl(
        tmp_path / "conflict.jsonl",
        [
            _row(raw_receipt_id, [_atomic_item("raw-art-1", rendered_bytes=100)], scope_id="raw-scope-1"),
            _row(raw_receipt_id, [_atomic_item("raw-art-1", rendered_bytes=150)], scope_id="raw-scope-1"),
        ],
    )
    with pytest.raises(ReceiptAnalysisError) as exc_info:
        analyze_window(w_conflict, label="win-conflict")

    message = str(exc_info.value)
    assert "win-conflict line 2" in message
    assert "line 1" in message
    assert "conflicting duplicate receipt_id" in message
    assert raw_receipt_id not in message
    assert "raw-art-1" not in message
    assert "raw-scope-1" not in message


def test_cross_source_scope_isolation_and_mismatched_request_scope_rejection(tmp_path: Path) -> None:
    """Matching artifact IDs from different source Scopes never merge; mismatched request Scopes are rejected."""
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            _row(
                "R1",
                [
                    _atomic_item("same-id", source_scope="primary-scope", rendered_bytes=300),
                    _atomic_item("same-id", source_scope="referenced-scope", rendered_bytes=100),
                ],
                scope_id="primary-scope",
            )
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            _row(
                "R2",
                [
                    _atomic_item("same-id", source_scope="referenced-scope", rendered_bytes=200),
                ],
                scope_id="primary-scope",
            )
        ],
    )

    report = analyze_windows(w1, w2)
    win1 = report.windows[0]
    assert win1.unique_memory_count == 2
    assert {(m.source_scope_alias, m.rendered_bytes) for m in win1.memories} == {
        ("scope-1", 300),
        ("scope-2", 100),
    }
    assert report.comparison is not None
    assert len(report.comparison.entries) == 2
    assert len(report.comparison.window_1_only) == 1
    assert report.comparison.window_1_only[0].source_scope_alias == "scope-1"
    shared = next(e for e in report.comparison.entries if e.presence == "both")
    assert shared.source_scope_alias == "scope-2"
    assert shared.rendered_bytes_delta == 100
    assert shared.byte_share_pp_delta == 75.0

    # Mixed request scopes within a single window must fail without leaking raw scope IDs.
    w_mixed = _write_jsonl(
        tmp_path / "mixed.jsonl",
        [
            _row("R1", [], scope_id="secret-scope-alpha"),
            _row("R2", [], scope_id="secret-scope-beta"),
        ],
    )
    with pytest.raises(ReceiptAnalysisError) as within_exc:
        analyze_window(w_mixed)
    assert "line 2" in str(within_exc.value)
    assert "secret-scope-alpha" not in str(within_exc.value)
    assert "secret-scope-beta" not in str(within_exc.value)

    # Mismatched request scopes across two windows must fail without leaking raw scope IDs.
    w_other = _write_jsonl(tmp_path / "other.jsonl", [_row("R3", [], scope_id="secret-scope-gamma")])
    with pytest.raises(ReceiptAnalysisError) as cross_exc:
        analyze_windows(w1, w_other)
    assert "mismatched request scope_id" in str(cross_exc.value)
    assert "primary-scope" not in str(cross_exc.value)
    assert "secret-scope-gamma" not in str(cross_exc.value)


def test_top_ten_and_order_independent_deterministic_reports(tmp_path: Path) -> None:
    """Top-10 rankings and aliases stay byte-identical when JSONL rows are reordered."""
    rows_w1 = [
        _row(
            f"R{idx}",
            [_atomic_item(f"art-{idx:02d}", rendered_bytes=100 + (idx % 3) * 50)],
        )
        for idx in range(1, 13)
    ]
    rows_w1.append(_row("R13", [_atomic_item("art-01", rendered_bytes=50)]))

    rows_w2 = [
        _row(
            f"W2R{idx}",
            [_atomic_item(f"art-{idx:02d}", rendered_bytes=80 + idx * 10)],
        )
        for idx in range(2, 15)
    ]

    f1_a = _write_jsonl(tmp_path / "w1_a.jsonl", rows_w1)
    f2_a = _write_jsonl(tmp_path / "w2_a.jsonl", rows_w2)
    f1_b = _write_jsonl(tmp_path / "w1_b.jsonl", list(reversed(rows_w1)))
    f2_b = _write_jsonl(tmp_path / "w2_b.jsonl", list(reversed(rows_w2)))

    report_a = analyze_windows(f1_a, f2_a)
    report_b = analyze_windows(f1_b, f2_b)

    assert len(report_a.windows[0].top_by_selection_count) == 10
    assert len(report_a.windows[0].top_by_byte_share) == 10
    assert report_a.windows[0].unique_memory_count == 12
    assert report_a.windows[0].top_by_selection_count[0].selection_count == 2

    assert report_to_dict(report_a) == report_to_dict(report_b)
    assert render_markdown(report_a) == render_markdown(report_b)

    assert report_a.comparison is not None
    assert len(report_a.comparison.window_1_only) == 1
    assert len(report_a.comparison.window_2_only) == 2


def test_malformed_lines_reported_by_line_number_without_leaking_sensitive_input(tmp_path: Path) -> None:
    """Malformed JSONL lines identify exact line numbers and never echo queries, bodies, IDs, or secrets."""
    sentinels = [
        "TOP_SECRET_QUERY_TOKEN",
        "SECRET_MEMORY_BODY_TEXT",
        "Bearer sk-live-secret-98765",
        "sha256:abcdef1234567890abcdef",
        "raw-sensitive-scope-id",
        "raw-sensitive-artifact-id",
        "raw-sensitive-receipt-id",
    ]
    bad_file = _write_jsonl(
        tmp_path / "malformed.jsonl",
        [
            _row("ok-r1", [], scope_id="raw-sensitive-scope-id"),
            '{not-valid-json "query": "TOP_SECRET_QUERY_TOKEN", "auth": "Bearer sk-live-secret-98765"}',
            json.dumps({
                "scope_id": "raw-sensitive-scope-id",
                "query_text": "TOP_SECRET_QUERY_TOKEN",
                "prepared_content": "SECRET_MEMORY_BODY_TEXT",
                "receipt": {
                    "receipt_id": "raw-sensitive-receipt-id",
                    "query_digest": "sha256:abcdef1234567890abcdef",
                    "selected": [
                        {
                            "kind": "atomic-memory",
                            "artifact_address": {
                                "scope_id": "raw-sensitive-scope-id",
                                "artifact": {
                                    "family": "atomic-memory",
                                    "artifact_id": "raw-sensitive-artifact-id",
                                    "revision": True,
                                },
                            },
                            "rendered_bytes": -5,
                            "truncated": False,
                        }
                    ],
                },
            }),
            json.dumps(["TOP_SECRET_QUERY_TOKEN"]),
        ],
    )

    with pytest.raises(ReceiptAnalysisError) as exc_info:
        analyze_window(bad_file, label="bad-window")

    err_text = str(exc_info.value)
    assert "bad-window line 2: invalid JSON" in err_text
    assert "bad-window line 3:" in err_text
    assert "bad-window line 4: row must be a JSON object" in err_text
    for sentinel in sentinels:
        assert sentinel not in err_text


def test_reports_redact_sensitive_fields_and_include_limitations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Neither JSON nor Markdown reports nor CLI output leak queries, bodies, credentials, raw IDs, or digests."""
    sentinels = [
        "SENSITIVE_USER_QUERY_XYZ",
        "SENSITIVE_PREPARED_BODY_XYZ",
        "sk-secret-api-key-12345",
        "sha256:111122223333444455556666",
        "sha256:999988887777666655554444",
        "org:private-customer-scope",
        "mem_private_raw_artifact_id",
        "rcpt_private_raw_receipt_id",
    ]
    w1 = _write_jsonl(
        tmp_path / "sensitive.jsonl",
        [
            {
                "scope_id": "org:private-customer-scope",
                "query_text": "SENSITIVE_USER_QUERY_XYZ",
                "content": "SENSITIVE_PREPARED_BODY_XYZ",
                "authorization": "Bearer sk-secret-api-key-12345",
                "receipt": {
                    "receipt_id": "rcpt_private_raw_receipt_id",
                    "query_digest": "sha256:111122223333444455556666",
                    "content_digest": "sha256:999988887777666655554444",
                    "selected": [
                        _atomic_item(
                            "mem_private_raw_artifact_id",
                            source_scope="org:private-customer-scope",
                            revision=1,
                            rendered_bytes=250,
                            truncated=False,
                        )
                    ],
                },
            }
        ],
    )
    out_dir = tmp_path / "out"
    code = main(["--window", str(w1), "--output", str(out_dir)])
    captured = capsys.readouterr()

    assert code == 0
    json_text = (out_dir / "report.json").read_text(encoding="utf-8")
    md_text = (out_dir / "report.md").read_text(encoding="utf-8")
    combined = "\n".join([json_text, md_text, captured.out, captured.err])

    for sentinel in sentinels:
        assert sentinel not in combined

    parsed = json.loads(json_text)
    assert any("cannot establish relevance" in line for line in parsed["limitations"])
    assert "cannot establish relevance" in md_text


def test_sanitized_local_server_fixtures_replay_offline_via_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify the committed sanitized local-Server fixtures replay offline cleanly in both formats."""
    w1 = _FIXTURES_DIR / "window-1.jsonl"
    w2 = _FIXTURES_DIR / "window-2.jsonl"
    assert w1.is_file()
    assert w2.is_file()

    out_dir = tmp_path / "fixture-report"
    code = main(["--window", str(w1), "--compare", str(w2), "--output", str(out_dir)])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.err == ""

    payload = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    md_text = (out_dir / "report.md").read_text(encoding="utf-8")

    win1, win2 = payload["windows"]
    assert win1["measured_request_count"] == 4
    assert win1["empty_selection_request_count"] == 1
    assert win1["total_truncated_count"] >= 1
    assert win2["measured_request_count"] == 4
    assert win2["empty_selection_request_count"] == 1

    comparison = payload["comparison"]
    assert len(comparison["window_1_only"]) >= 1
    assert len(comparison["window_2_only"]) >= 1
    # Verify revision change (rev 1 in window 1 -> rev 2 in window 2) is captured.
    assert any(
        any(rev["revision"] == 1 and rev["presence"] == "window_1_only" for rev in entry["revisions"])
        and any(rev["revision"] == 2 and rev["presence"] == "window_2_only" for rev in entry["revisions"])
        for entry in comparison["entries"]
    )
    assert "## Comparison: `window-1` -> `window-2`" in md_text


def test_cli_stdout_formats_and_sanitized_error_exit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verify stdout JSON/Markdown modes and clean non-zero exits on malformed/unreadable inputs."""
    w1 = _write_jsonl(tmp_path / "w1.jsonl", [_row("R1", [_atomic_item("A", rendered_bytes=120)])])
    assert main(["--window", str(w1), "--format", "json"]) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["windows"][0]["total_rendered_bytes"] == 120

    assert main(["--window", str(w1), "--format", "markdown"]) == 0
    md_out = capsys.readouterr().out
    assert "# Atomic Memory Receipt Selection Report" in md_out

    bad_utf8 = tmp_path / "bad.jsonl"
    bad_utf8.write_bytes(b"\xff\xfeinvalid")
    assert main(["--window", str(bad_utf8)]) == 1
    assert "window-1 line 1: invalid UTF-8" in capsys.readouterr().err

    assert main(["--window", str(tmp_path / "nonexistent.jsonl")]) == 1
    assert "could not be read" in capsys.readouterr().err

    assert main(["--window", str(w1), "--compare", str(w1), "--window-label", "same", "--compare-label", "same"]) == 1
    assert "distinct" in capsys.readouterr().err


def test_window_swap_preserves_aliases_and_negates_deltas(tmp_path: Path) -> None:
    """Swapping Window 1 and Window 2 assigns identical memory/scope aliases with negated deltas."""
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            _row(
                "R1",
                [
                    _atomic_item("alpha", source_scope="S1", rendered_bytes=100),
                    _atomic_item("beta", source_scope="S2", rendered_bytes=300),
                ],
                scope_id="S1",
            )
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            _row(
                "R2",
                [
                    _atomic_item("alpha", source_scope="S1", rendered_bytes=500),
                    _atomic_item("gamma", source_scope="S3", rendered_bytes=100),
                ],
                scope_id="S1",
            )
        ],
    )

    fwd = analyze_windows(w1, w2)
    rev = analyze_windows(w2, w1)

    assert fwd.comparison is not None
    assert rev.comparison is not None
    fwd_map = {e.memory_alias: e for e in fwd.comparison.entries}
    rev_map = {e.memory_alias: e for e in rev.comparison.entries}
    assert set(fwd_map) == set(rev_map) == {"memory-1", "memory-2", "memory-3"}
    for alias, fwd_entry in fwd_map.items():
        rev_entry = rev_map[alias]
        assert fwd_entry.source_scope_alias == rev_entry.source_scope_alias
        assert fwd_entry.window_1 == rev_entry.window_2
        assert fwd_entry.window_2 == rev_entry.window_1
        assert fwd_entry.rendered_bytes_delta == -rev_entry.rendered_bytes_delta
        assert fwd_entry.byte_share_pp_delta is not None
        assert rev_entry.byte_share_pp_delta is not None
        assert fwd_entry.byte_share_pp_delta == -rev_entry.byte_share_pp_delta


def test_natural_numeric_alias_ordering_for_twelve_tied_memories(tmp_path: Path) -> None:
    """When >=10 memories tie, Top 10 keeps memory-1..memory-10 in natural numeric order."""
    rows = [_row(f"R{i}", [_atomic_item(f"item-{i:02d}", rendered_bytes=100)]) for i in range(1, 13)]
    w1 = _write_jsonl(tmp_path / "tied.jsonl", rows)

    report = analyze_window(w1)
    win = report.windows[0]
    expected_top_10 = [f"memory-{i}" for i in range(1, 11)]
    expected_all_12 = [f"memory-{i}" for i in range(1, 13)]

    assert [m.memory_alias for m in win.top_by_selection_count] == expected_top_10
    assert [m.memory_alias for m in win.top_by_byte_share] == expected_top_10
    assert [m.memory_alias for m in win.memories] == expected_all_12


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_rfc8259_json_constants_rejected_as_invalid_json(tmp_path: Path, constant: str) -> None:
    """Reject NaN, Infinity, and -Infinity in JSONL inputs as invalid JSON without echoing values."""
    bad = _write_jsonl(
        tmp_path / f"const_{constant}.jsonl",
        [f'{{"scope_id":"S1","extra":{constant},"receipt":{{"receipt_id":"R1","selected":[]}}}}'],
    )
    with pytest.raises(ReceiptAnalysisError) as exc_info:
        analyze_window(bad, label="const-win")
    message = str(exc_info.value)
    assert message == "const-win line 1: invalid JSON"
    assert constant not in message


def test_tiny_negative_share_delta_normalizes_negative_zero(tmp_path: Path) -> None:
    """Tiny negative share changes never render as -0.0 in JSON or -0.00 pp in Markdown."""
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            _row(
                "R1",
                [
                    _atomic_item("A", rendered_bytes=1),
                    _atomic_item("C", rendered_bytes=10),
                    _atomic_item("B", rendered_bytes=999_989),
                ],
            )
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            _row(
                "R2",
                [
                    _atomic_item("A", rendered_bytes=1),
                    _atomic_item("C", rendered_bytes=10),
                    _atomic_item("B", rendered_bytes=1_999_989),
                ],
            )
        ],
    )

    report = analyze_windows(w1, w2)
    assert report.comparison is not None
    entry_a = next(e for e in report.comparison.entries if e.window_1.rendered_bytes == 1)
    entry_c = next(e for e in report.comparison.entries if e.window_1.rendered_bytes == 10)
    assert entry_a.byte_share_pp_delta == 0.0
    assert str(entry_a.byte_share_pp_delta) == "0.0"
    assert entry_c.byte_share_pp_delta == -0.0005

    md = render_markdown(report)
    assert "-0.00 pp" not in md
    assert "-0.00%" not in md


def test_embedded_unicode_line_separators_inside_json_string_stay_single_row(tmp_path: Path) -> None:
    """Unescaped U+2028/U+2029 inside a JSON string field must not split a valid JSONL row."""
    raw = (
        '{"scope_id":"S1","query_text":"line1\u2028line2\u2029line3","receipt":{"receipt_id":"R1",'
        '"selected":[{"kind":"atomic-memory","artifact_address":{"scope_id":"S1",'
        '"artifact":{"family":"atomic-memory","artifact_id":"A","revision":1}},'
        '"rendered_bytes":128,"truncated":false}]}}\n'
    )
    path = tmp_path / "unicode_sep.jsonl"
    path.write_text(raw, encoding="utf-8")

    report = analyze_window(path)
    win = report.windows[0]
    assert win.total_rows == 1
    assert win.measured_request_count == 1
    assert win.total_rendered_bytes == 128


def test_strict_type_checks_and_directory_input_rejected(tmp_path: Path) -> None:
    """Reject bool rendered_bytes, int truncated flag, and directory paths cleanly."""
    bad = _write_jsonl(
        tmp_path / "types.jsonl",
        [
            {
                "scope_id": "S1",
                "receipt": {
                    "receipt_id": "R1",
                    "selected": [
                        {
                            "kind": "atomic-memory",
                            "artifact_address": {
                                "scope_id": "S1",
                                "artifact": {"family": "atomic-memory", "artifact_id": "A", "revision": 1},
                            },
                            "rendered_bytes": False,
                            "truncated": False,
                        }
                    ],
                },
            },
            {
                "scope_id": "S1",
                "receipt": {
                    "receipt_id": "R2",
                    "selected": [
                        {
                            "kind": "atomic-memory",
                            "artifact_address": {
                                "scope_id": "S1",
                                "artifact": {"family": "atomic-memory", "artifact_id": "A", "revision": 1},
                            },
                            "rendered_bytes": 100,
                            "truncated": 1,
                        }
                    ],
                },
            },
        ],
    )
    with pytest.raises(ReceiptAnalysisError) as exc_info:
        analyze_window(bad, label="types-win")
    err = str(exc_info.value)
    assert "types-win line 1:" in err
    assert "rendered_bytes" in err
    assert "types-win line 2:" in err
    assert "truncated" in err

    with pytest.raises(ReceiptAnalysisError) as dir_exc:
        analyze_window(tmp_path, label="dir-win")
    assert str(dir_exc.value) == "dir-win: input file could not be read"


def test_invalid_utf8_reports_exact_line_number_without_leaking_bytes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Appending an invalid UTF-8 5th line identifies line 5 without leaking any raw content."""
    valid_four = (_FIXTURES_DIR / "window-1.jsonl").read_bytes()
    bad_fifth = tmp_path / "bad_line_5.jsonl"
    bad_fifth.write_bytes(valid_four + b"sentinel-secret-\xff\n")

    assert main(["--window", str(bad_fifth)]) == 1
    err = capsys.readouterr().err
    assert "window-1 line 5: invalid UTF-8" in err
    assert "sentinel-secret" not in err
    assert "\\xff" not in err

    # Leading UTF-8 BOM on line 1 is accepted while preserving exact line numbering.
    bom_file = tmp_path / "bom_and_bad_line_5.jsonl"
    bom_file.write_bytes(b"\xef\xbb\xbf" + valid_four)
    bom_report = analyze_window(bom_file)
    assert bom_report.windows[0].measured_request_count == 4

    # Invalid UTF-8 on line 1 identifies line 1 without leaking raw bytes.
    bad_first = tmp_path / "bad_line_1.jsonl"
    bad_first.write_bytes(b"sentinel-secret-\xff\n" + valid_four)
    with pytest.raises(ReceiptAnalysisError) as first_exc:
        analyze_window(bad_first, label="win-bom")
    assert str(first_exc.value) == "win-bom line 1: invalid UTF-8"
    assert "sentinel-secret" not in str(first_exc.value)

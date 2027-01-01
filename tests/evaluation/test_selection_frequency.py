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

"""Behavior tests for offline Atomic Memory selection frequency analysis."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evaluation.memory.selection_frequency.analyzer import (
    LIMITATION_NOTICE,
    AnalysisError,
    analyze_windows,
)
from evaluation.memory.selection_frequency.report import render_json, render_markdown
from evaluation.memory.selection_frequency.run import main

_FIXTURES_DIR = Path(__file__).resolve().parents[2] / "evaluation" / "memory" / "selection_frequency" / "fixtures"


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
    use_payload_key: bool = False,
    extra: dict[str, object] | None = None,
) -> str:
    key = "receipt_payload" if use_payload_key else "receipt"
    receipt: dict[str, object] | None = None
    if receipt_id is not None:
        receipt = {"receipt_id": receipt_id, "selected": selected or []}
    payload: dict[str, object] = {"scope_id": scope_id, key: receipt}
    if extra:
        payload.update(extra)
    return json.dumps(payload)


def _write_jsonl(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_acceptance_80_to_60_two_window_comparison(tmp_path: Path) -> None:
    """Verify the exact 3-request 80% -> 60% (-220 B, -20 pp) acceptance scenario in JSON and Markdown."""
    w1 = _write_jsonl(
        tmp_path / "window-1.jsonl",
        [
            _row("S1", "R1", [_atomic_item("S1", "A", 1, 100)]),
            _row("S1", "R2", [_atomic_item("S1", "A", 1, 100)]),
            _row("S1", "R3", [_atomic_item("S1", "A", 2, 200), _atomic_item("S1", "B", 1, 100)]),
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "window-2.jsonl",
        [
            _row("S1", "R4", [_atomic_item("S1", "A", 2, 180), _atomic_item("S1", "B", 1, 120)]),
        ],
    )

    report = analyze_windows([w1, w2])
    assert report.windows[0].measured_requests == 3
    assert report.windows[0].total_rendered_bytes == 500
    assert report.windows[1].total_rendered_bytes == 300

    # A is memory-1, B is memory-2 (sorted by (scope_alias, artifact_id))
    w1_a = next(m for m in report.windows[0].memories if m.memory_alias == "memory-1")
    assert w1_a.selections == 3
    assert w1_a.distinct_requests == 3
    assert w1_a.rendered_bytes == 400
    assert w1_a.byte_share_pct == pytest.approx(80.0)
    assert [(r.revision, r.selections, r.rendered_bytes) for r in w1_a.revisions] == [
        (1, 2, 200),
        (2, 1, 200),
    ]

    assert report.comparison is not None
    comp_a = next(e for e in report.comparison.entries if e.memory_alias == "memory-1")
    assert comp_a.rendered_bytes_before == 400
    assert comp_a.rendered_bytes_after == 180
    assert comp_a.rendered_bytes_delta == -220
    assert comp_a.byte_share_pct_before == pytest.approx(80.0)
    assert comp_a.byte_share_pct_after == pytest.approx(60.0)
    assert comp_a.byte_share_delta_pp == pytest.approx(-20.0)

    json_payload = json.loads(render_json(report))
    json_a = next(e for e in json_payload["comparison"]["entries"] if e["memory_alias"] == "memory-1")
    assert json_a["rendered_bytes_delta"] == -220
    assert json_a["byte_share_delta_pp"] == pytest.approx(-20.0)
    assert json_payload["limitations"] == LIMITATION_NOTICE

    md = render_markdown(report)
    assert "400 B -> 180 B" in md
    assert "-220 B" in md
    assert "80.00%" in md
    assert "60.00%" in md
    assert "-20.00 pp" in md
    assert LIMITATION_NOTICE in md


def test_empty_selection_vs_missing_receipt_and_diagnostics_payload(tmp_path: Path) -> None:
    """Empty selection counts as a measured request; missing receipt is reported separately; non-atomic items ignored."""
    w1 = _write_jsonl(
        tmp_path / "diag.jsonl",
        [
            _row("S1", "R1", [], use_payload_key=True),
            _row("S1", None, use_payload_key=True),
            _row(
                "S1",
                "R2",
                [
                    {
                        "kind": "experience",
                        "artifact_address": {
                            "scope_id": "S1",
                            "artifact": {"family": "experience", "artifact_id": "E1", "revision": 1},
                        },
                        "rendered_bytes": 999,
                        "truncated": False,
                    },
                    _atomic_item("S1", "A", 1, 150, truncated=True),
                ],
                use_payload_key=True,
            ),
            _row(
                "S1",
                "R3",
                [
                    {
                        "kind": "code",
                        "code_evidence": {"path": "src/a.py"},
                        "rendered_bytes": 500,
                        "truncated": False,
                    }
                ],
                use_payload_key=True,
            ),
        ],
    )

    report = analyze_windows([w1])
    win = report.windows[0]
    assert win.total_rows == 4
    assert win.measured_requests == 3
    assert win.empty_selection_requests == 2  # R1 (empty) + R3 (only non-atomic items)
    assert win.missing_receipt_rows == 1
    assert win.total_selections == 1
    assert win.total_rendered_bytes == 150
    assert win.total_truncated_selections == 1


def test_identical_duplicate_deduplicated_different_receipts_counted_conflicting_rejected(tmp_path: Path) -> None:
    """Identical duplicate receipt_id does not inflate totals; distinct receipt_ids count separately; conflict fails."""
    w_ok = _write_jsonl(
        tmp_path / "ok.jsonl",
        [
            _row("S1", "R1", [_atomic_item("S1", "A", 1, 100)]),
            _row("S1", "R1", [_atomic_item("S1", "A", 1, 100)]),  # identical duplicate
            _row("S1", "R2", [_atomic_item("S1", "A", 1, 100)]),  # different receipt_id for same question
        ],
    )
    report = analyze_windows([w_ok])
    win = report.windows[0]
    assert win.measured_requests == 2
    assert win.duplicate_receipt_rows == 1
    assert win.total_selections == 2
    assert win.total_rendered_bytes == 200

    w_conflict = _write_jsonl(
        tmp_path / "conflict.jsonl",
        [
            _row("S1", "SECRET_RECEIPT_999", [_atomic_item("S1", "A", 1, 100)]),
            _row("S1", "SECRET_RECEIPT_999", [_atomic_item("S1", "A", 1, 250)]),
        ],
    )
    with pytest.raises(AnalysisError) as exc_info:
        analyze_windows([w_conflict])
    err = str(exc_info.value)
    assert "line 2" in err
    assert "line 1" in err
    assert "SECRET_RECEIPT_999" not in err


def test_same_artifact_id_across_different_source_scopes_never_merged(tmp_path: Path) -> None:
    """Entries with the same artifact_id from different source Scopes stay distinct."""
    w1 = _write_jsonl(
        tmp_path / "multi-source.jsonl",
        [
            _row(
                "req-scope",
                "R1",
                [
                    _atomic_item("req-scope", "shared-id", 1, 100),
                    _atomic_item("other-scope", "shared-id", 1, 300),
                ],
            )
        ],
    )
    report = analyze_windows([w1])
    win = report.windows[0]
    assert win.distinct_memories == 2
    assert win.total_rendered_bytes == 400
    aliases = {(m.memory_alias, m.source_scope_alias, m.rendered_bytes) for m in win.memories}
    assert aliases == {
        ("memory-1", "scope-1", 100),
        ("memory-2", "scope-2", 300),
    }


def test_mismatched_request_scopes_rejected_and_single_window_entries_reported(tmp_path: Path) -> None:
    """Window comparison rejects mismatched request Scopes without leaking raw IDs, and reports single-window entries."""
    w1 = _write_jsonl(tmp_path / "w1.jsonl", [_row("SECRET_SCOPE_ALPHA", "R1", [_atomic_item("S1", "A", 1, 100)])])
    w2 = _write_jsonl(tmp_path / "w2.jsonl", [_row("SECRET_SCOPE_BETA", "R2", [_atomic_item("S1", "A", 1, 100)])])
    with pytest.raises(AnalysisError) as exc_info:
        analyze_windows([w1, w2])
    err = str(exc_info.value)
    assert "SECRET_SCOPE_ALPHA" not in err
    assert "SECRET_SCOPE_BETA" not in err

    w_before = _write_jsonl(
        tmp_path / "before.jsonl",
        [_row("S1", "R1", [_atomic_item("S1", "A", 1, 100), _atomic_item("S1", "OLD", 1, 50)])],
    )
    w_after = _write_jsonl(
        tmp_path / "after.jsonl",
        [_row("S1", "R2", [_atomic_item("S1", "A", 1, 100), _atomic_item("S1", "NEW", 1, 80)])],
    )
    report = analyze_windows([w_before, w_after])
    assert report.comparison is not None
    assert len(report.comparison.only_in_before) == 1
    assert len(report.comparison.only_in_after) == 1
    presences = {e.presence for e in report.comparison.entries}
    assert presences == {"both", "only_in_before", "only_in_after"}


def test_top_ten_rankings_and_zero_byte_share_unavailable(tmp_path: Path) -> None:
    """Top-10 rankings cap at 10 and order independently; zero total rendered bytes reports share unavailable."""
    rows: list[str] = []
    # 12 memories: M01 appears 5 times at 10 B each (50 B total), M12 appears 1 time at 500 B
    for idx in range(1, 6):
        rows.append(_row("S1", f"R-m1-{idx}", [_atomic_item("S1", "M01", 1, 10)]))
    for mem_num in range(2, 12):
        rows.append(_row("S1", f"R-m{mem_num}", [_atomic_item("S1", f"M{mem_num:02d}", 1, 20 + mem_num)]))
    rows.append(_row("S1", "R-m12", [_atomic_item("S1", "M12", 1, 500)]))

    w_many = _write_jsonl(tmp_path / "many.jsonl", rows)
    report = analyze_windows([w_many])
    win = report.windows[0]
    assert len(win.top_by_selection_count) == 10
    assert len(win.top_by_byte_share) == 10
    assert win.top_by_selection_count[0].selections == 5
    assert win.top_by_byte_share[0].rendered_bytes == 500
    assert win.top_by_selection_count[0].memory_alias != win.top_by_byte_share[0].memory_alias

    w_zero = _write_jsonl(tmp_path / "zero.jsonl", [_row("S1", "R1", [])])
    zero_report = analyze_windows([w_zero])
    assert zero_report.windows[0].byte_share_available is False
    assert "unavailable" in render_markdown(zero_report)


def test_malformed_row_and_redaction_and_readonly_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Malformed rows report line number without echoing sensitive content; CLI does not mutate inputs."""
    sensitive_query = "TOP_SECRET_USER_QUERY_XYZ"
    sensitive_body = "CONFIDENTIAL_MEMORY_BODY_ABC"
    sensitive_auth_header = "Bearer sk-live-secret-header-123"
    sensitive_scope = "org:secret-tenant-scope"
    sensitive_artifact = "art-secret-uuid-9876"
    sensitive_digest = "sha256:deadbeefcafebabe1234"

    w_clean = _write_jsonl(
        tmp_path / "clean.jsonl",
        [
            _row(
                sensitive_scope,
                "rcpt-secret-001",
                [_atomic_item(sensitive_scope, sensitive_artifact, 1, 120)],
                extra={
                    "query_text": sensitive_query,
                    "prepared_content": sensitive_body,
                    "query_digest": sensitive_digest,
                    "authorization": sensitive_auth_header,
                },
            )
        ],
    )
    original_bytes = w_clean.read_bytes()

    rc_md = main([str(w_clean)])
    assert rc_md == 0
    md_out = capsys.readouterr().out

    rc_json = main([str(w_clean), "--json"])
    assert rc_json == 0
    json_out = capsys.readouterr().out

    for output in (md_out, json_out):
        for secret in (
            sensitive_query,
            sensitive_body,
            sensitive_auth_header,
            sensitive_scope,
            sensitive_artifact,
            sensitive_digest,
            "rcpt-secret-001",
        ):
            assert secret not in output

    assert w_clean.read_bytes() == original_bytes

    w_bad = _write_jsonl(
        tmp_path / "bad.jsonl",
        [
            _row(sensitive_scope, "R1", []),
            f'{{"scope_id":"{sensitive_scope}","query":"{sensitive_query}", broken json',
        ],
    )
    rc_bad = main([str(w_bad)])
    assert rc_bad == 1
    err_out = capsys.readouterr().err
    assert "line 2" in err_out
    assert sensitive_scope not in err_out
    assert sensitive_query not in err_out


def test_invalid_utf8_row_reports_line_number_without_leaking_content(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid UTF-8 on row 5 reports line 5 in both analyzer and CLI without leaking row content or IDs."""
    sensitive_scope = "org:utf8-secret-scope"
    sensitive_receipt = "rcpt-utf8-secret-5"
    sensitive_query = "SECRET_UTF8_QUERY_PAYLOAD"

    valid_lines = [_row(sensitive_scope, f"R{idx}", []) for idx in range(1, 5)]
    bad_fifth_row = (
        f'{{"scope_id":"{sensitive_scope}","receipt":{{"receipt_id":"{sensitive_receipt}","selected":[]}},'
        f'"query":"{sensitive_query}'
    ).encode() + b'\xff"}\n'

    w_bad_utf8 = tmp_path / "bad-utf8.jsonl"
    w_bad_utf8.write_bytes(("\n".join(valid_lines) + "\n").encode("utf-8") + bad_fifth_row)

    with pytest.raises(AnalysisError) as exc_info:
        analyze_windows([w_bad_utf8])
    analyzer_err = str(exc_info.value)
    assert analyzer_err == "window-1 line 5: invalid UTF-8"
    for secret in (sensitive_scope, sensitive_receipt, sensitive_query):
        assert secret not in analyzer_err

    rc = main([str(w_bad_utf8)])
    assert rc == 1
    cli_err = capsys.readouterr().err
    assert "window-1 line 5: invalid UTF-8" in cli_err
    for secret in (sensitive_scope, sensitive_receipt, sensitive_query):
        assert secret not in cli_err


def test_sanitized_local_server_fixtures_replay_offline(capsys: pytest.CaptureFixture[str]) -> None:
    """Sanitized fixtures generated from a real local Server run replay cleanly offline."""
    w1 = _FIXTURES_DIR / "window-1.jsonl"
    w2 = _FIXTURES_DIR / "window-2.jsonl"
    assert w1.is_file()
    assert w2.is_file()

    rc = main([str(w1), str(w2), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "powercontext.memory-selection-frequency.v1"
    assert len(payload["windows"]) == 2
    assert payload["comparison"] is not None
    assert payload["windows"][0]["empty_selection_requests"] >= 1
    assert payload["windows"][1]["empty_selection_requests"] >= 1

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

"""Observable behavior of the offline Atomic Memory selection concentration report."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from evaluation.memory.selection_concentration import alias, run

SUITE = Path(__file__).resolve().parents[2] / "evaluation" / "memory" / "selection_concentration"
FIXTURES = SUITE / "fixtures"
PINNED = SUITE / "reports" / "local-server"


def item(
    artifact: str, revision: int, rendered_bytes: int, *, scope: str = "S1", truncated: bool = False
) -> dict[str, Any]:
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": scope,
            "artifact": {"family": "atomic-memory", "artifact_id": artifact, "revision": revision},
        },
        "rendered_bytes": rendered_bytes,
        "truncated": truncated,
    }


def row(receipt_id: str | None, *selected: dict[str, Any], scope: str = "S1", key: str = "receipt") -> str:
    receipt = None if receipt_id is None else {"receipt_id": receipt_id, "selected": list(selected)}
    return json.dumps({"scope_id": scope, key: receipt})


def window(tmp_path: Path, name: str, *lines: str) -> Path:
    path = tmp_path / f"{name}.jsonl"
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


def report(tmp_path: Path, *windows: Path) -> tuple[dict[str, Any], str]:
    output = tmp_path / "report"
    assert run.main([*map(str, windows), "--output", str(output)]) == 0
    return (
        json.loads((output / "report.json").read_text(encoding="utf-8")),
        (output / "report.md").read_text(encoding="utf-8"),
    )


def memory(entries: list[dict[str, Any]], alias_name: str) -> dict[str, Any]:
    return next(entry for entry in entries if entry["memory"] == alias_name)


def test_issue_example_shows_the_same_decrease_in_both_formats(tmp_path: Path) -> None:
    first = window(
        tmp_path,
        "first",
        row("R1", item("A", 1, 100), item("B", 1, 100)),
        row("R2", item("A", 1, 100)),
        row("R3", item("A", 2, 200)),
    )
    second = window(tmp_path, "second", row("R4", item("A", 2, 180), item("B", 1, 120)))

    payload, markdown = report(tmp_path, first, second)

    before = payload["windows"][0]
    assert (before["measured_requests"], before["selections"], before["rendered_bytes"]) == (3, 4, 500)
    a = memory(before["memories"], "M1")
    assert (a["selections"], a["distinct_requests"], a["rendered_bytes"], a["byte_share_percent"]) == (3, 3, 400, 80.0)
    assert [(r["revision"], r["selections"], r["rendered_bytes"]) for r in a["revisions"]] == [(1, 2, 200), (2, 1, 200)]
    assert memory(payload["windows"][1]["memories"], "M1")["byte_share_percent"] == 60.0
    change = memory(payload["comparison"]["memories"], "M1")
    assert (change["rendered_bytes_delta"], change["byte_share_delta_pp"]) == (-220, -20.0)
    assert "| `M1` | `S1` | both | 3 → 1 | 3 → 1 | 400 B → 180 B | -220 B | 80.00% → 60.00% | -20.00 pp |" in markdown
    assert "| `M1` | `S1` | 1 | 2 | 2 | 200 B | 40.00% | 0 |" in markdown


def test_empty_selection_is_a_request_and_missing_receipts_are_reported_separately(tmp_path: Path) -> None:
    rows = window(
        tmp_path,
        "rows",
        row("R1", item("A", 1, 100)),
        row("R2"),
        row(None),
        json.dumps({"scope_id": "S1"}),
        row(None, key="receipt_payload"),
    )

    payload, markdown = report(tmp_path, rows)

    stats = payload["windows"][0]
    assert stats["measured_requests"] == 2
    assert stats["empty_selection_requests"] == 1
    assert stats["missing_receipts"] == 3
    assert memory(stats["memories"], "M1")["request_coverage_percent"] == 50.0
    assert "| Missing receipts (excluded) | 3 |" in markdown


def test_identical_replays_count_once_and_new_receipts_for_the_same_question_count_again(tmp_path: Path) -> None:
    rows = window(
        tmp_path,
        "rows",
        row("R1", item("A", 1, 100)),
        row("R1", item("A", 1, 100)),
        row("R2", item("A", 1, 100)),
    )

    stats = report(tmp_path, rows)[0]["windows"][0]

    assert stats["duplicate_rows_ignored"] == 1
    assert (stats["measured_requests"], stats["selections"], stats["rendered_bytes"]) == (2, 2, 200)
    assert memory(stats["memories"], "M1")["distinct_requests"] == 2


def test_conflicting_duplicate_is_rejected_by_line_without_writing_a_report(tmp_path: Path, capsys) -> None:
    rows = window(
        tmp_path,
        "rows",
        row("receipt-secret-1", item("artifact-secret", 1, 100)),
        row("receipt-secret-1", item("artifact-secret", 1, 101)),
    )
    output = tmp_path / "out"

    assert run.main([str(rows), "--output", str(output)]) == 1

    error = capsys.readouterr().err
    assert "window 1, line 2: receipt_id repeats line 1 with different selections" in error
    assert "secret" not in error
    assert not output.exists()


def test_malformed_rows_are_identified_by_line_without_echoing_their_contents(tmp_path: Path, capsys) -> None:
    marker = "sk-live-do-not-print"
    rows = window(
        tmp_path,
        "rows",
        row("R1", item("A", 1, 100)),
        '{"scope_id": "S1", "query": "' + marker + '", ',
        row("R3", item(marker, 0, 100)),
        row("R4", {**item("A", 1, 100), "rendered_bytes": True}),
        json.dumps({"scope_id": "S1", "receipt": {"selected": [], "content": marker}}),
        json.dumps({"scope_id": marker, "receipt": None, "receipt_payload": None}),
        row("R7", {**item("A", 1, 100), "artifact_address": {"scope_id": "S1", "artifact": {"family": marker}}}),
    )

    assert run.main([str(rows)]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "error: window 1, line 2: the row is not a valid JSON value",
        "error: window 1, line 3: receipt.selected[0].artifact_address.artifact.revision must be a positive integer",
        "error: window 1, line 4: receipt.selected[0].rendered_bytes must be a non-negative integer",
        "error: window 1, line 5: receipt.receipt_id must be a non-empty string",
        "error: window 1, line 6: the row must not contain both receipt and receipt_payload",
        "error: window 1, line 7: receipt.selected[0].artifact_address.artifact.family must be atomic-memory",
    ]


def test_only_atomic_memory_selections_contribute_to_counts_and_bytes(tmp_path: Path) -> None:
    topic = {
        "kind": "topic-memory",
        "artifact_address": {
            "scope_id": "S1",
            "artifact": {"family": "topic-memory", "artifact_id": "T", "revision": 1},
        },
        "rendered_bytes": 5000,
        "truncated": True,
    }
    code = {"kind": "code", "code_evidence": {"path": "src/app.py"}, "rendered_bytes": 900, "truncated": False}
    rows = window(tmp_path, "rows", row("R1", topic, item("A", 1, 100), code), row("R2", topic))

    stats = report(tmp_path, rows)[0]["windows"][0]

    assert stats["non_atomic_selections_ignored"] == 3
    assert (stats["measured_requests"], stats["empty_selection_requests"]) == (2, 1)
    assert (stats["selections"], stats["rendered_bytes"], stats["truncated_selections"]) == (1, 100, 0)
    assert memory(stats["memories"], "M1")["byte_share_percent"] == 100.0


def test_matching_artifact_ids_from_different_source_scopes_stay_separate(tmp_path: Path) -> None:
    first = window(tmp_path, "first", row("R1", item("A", 1, 300), item("A", 1, 100, scope="shared")))
    second = window(tmp_path, "second", row("R2", item("A", 1, 100, scope="shared")))

    payload, markdown = report(tmp_path, first, second)

    entries = payload["comparison"]["memories"]
    assert [(entry["memory"], entry["source_scope"], entry["presence"]) for entry in entries] == [
        ("M1", "S1", "window_1_only"),
        ("M2", "S2", "both"),
    ]
    assert memory(entries, "M2")["byte_share_delta_pp"] == 75.0
    assert "- Memories only in window 1: `M1` (`S1`)" in markdown
    assert "- Memories only in window 2: none" in markdown


def test_windows_for_different_request_scopes_are_rejected(tmp_path: Path, capsys) -> None:
    first = window(tmp_path, "first", row("R1", item("A", 1, 100), scope="scope-secret-a"))
    second = window(tmp_path, "second", row("R2", item("A", 1, 100), scope="scope-secret-b"))
    mixed = window(tmp_path, "mixed", row("R1", scope="scope-secret-a"), row("R2", scope="scope-secret-b"))

    assert run.main([str(first), str(second)]) == 1
    assert run.main([str(mixed)]) == 1

    error = capsys.readouterr().err
    assert "the windows use different request Scopes" in error
    assert "window 1, line 2: scope_id differs from line 1" in error
    assert "secret" not in error


def test_receipt_repeated_across_windows_must_match(tmp_path: Path, capsys) -> None:
    first = window(tmp_path, "first", row("R1", item("A", 1, 100)), row("R2", item("A", 1, 100)))
    same = window(tmp_path, "same", row("R1", item("A", 1, 100)))
    changed = window(tmp_path, "changed", row("R2", item("A", 2, 100)))

    payload, markdown = report(tmp_path, first, same)
    assert run.main([str(first), str(changed)]) == 1

    assert payload["comparison"]["receipts_in_both_windows"] == 1
    assert "1 identical receipts appear in both windows and are counted in each." in markdown
    assert "window 2, line 1: receipt_id also appears in window 1, line 2, with different selections" in (
        capsys.readouterr().err
    )


def test_share_is_unavailable_when_included_selections_have_no_bytes(tmp_path: Path) -> None:
    empty = window(tmp_path, "empty", row("R1"), row(None))
    zero = window(tmp_path, "zero", row("R2", item("A", 1, 0)))

    payload, markdown = report(tmp_path, empty, zero)

    stats = payload["windows"][1]
    assert memory(stats["memories"], "M1")["byte_share_percent"] is None
    assert memory(payload["comparison"]["memories"], "M1")["byte_share_delta_pp"] is None
    assert "| `M1` | `S1` | window 2 only | 0 → 1 | 0 → 1 | 0 B → 0 B | 0 B | unavailable → unavailable |" in markdown
    assert "No Atomic Memory selections." in markdown


def test_each_ranking_lists_the_top_ten_by_its_own_measure(tmp_path: Path) -> None:
    rows = [row(f"R{index}", item("big", 1, 1000)) for index in range(1)]
    rows += [row(f"F{index}", item("frequent", 1, 10)) for index in range(5)]
    rows += [row(f"M{index}", item(f"memory-{index}", 1, 100 + index)) for index in range(10)]

    stats = report(tmp_path, window(tmp_path, "rows", *rows))[0]["windows"][0]

    by_count = stats["top_by_selections"]
    by_bytes = stats["top_by_byte_share"]
    assert len(stats["memories"]) == 12
    assert (len(by_count), len(by_bytes)) == (10, 10)
    assert (by_count[0]["memory"], by_count[0]["selections"]) == ("M2", 5)
    assert (by_bytes[0]["memory"], by_bytes[0]["rendered_bytes"]) == ("M1", 1000)
    assert "M2" not in [entry["memory"] for entry in by_bytes]
    assert sum(entry["rendered_bytes"] for entry in stats["memories"]) == stats["rendered_bytes"]


def test_diagnostics_projection_matches_prepare_receipts(tmp_path: Path) -> None:
    selected = (item("A", 1, 100), item("B", 2, 50, truncated=True))
    prepare = window(tmp_path, "prepare", row("R1", *selected), row("R2"), row(None))
    diagnostics = window(
        tmp_path,
        "diagnostics",
        row("R1", *selected, key="receipt_payload"),
        row("R2", key="receipt_payload"),
        row(None, key="receipt_payload"),
    )

    assert report(tmp_path / "a", prepare) == report(tmp_path / "b", diagnostics)


def test_reports_exclude_raw_ids_digests_and_content(tmp_path: Path) -> None:
    raw = {
        "scope_id": "scp_requestsecret",
        "query": "what is the launch password",
        "content": "prepared body text",
        "receipt": {
            "receipt_id": "4f0c1c38-receipt-secret",
            "query_digest": "sha256:querydigestsecret",
            "content_digest": "sha256:contentdigestsecret",
            "selected": [item("art_memorysecret", 3, 120, scope="scp_requestsecret")],
        },
    }
    rows = window(tmp_path, "rows", json.dumps(raw))

    payload, markdown = report(tmp_path, rows)

    for text in (json.dumps(payload), markdown):
        for value in ("secret", "sha256", "password", "prepared body"):
            assert value not in text


def test_local_server_fixture_replays_to_the_pinned_reports_and_matches_its_rows(tmp_path: Path) -> None:
    windows = [FIXTURES / "window-1.jsonl", FIXTURES / "window-2.jsonl"]

    payload, markdown = report(tmp_path, *windows)

    assert payload == json.loads((PINNED / "report.json").read_text(encoding="utf-8"))
    assert markdown == (PINNED / "report.md").read_text(encoding="utf-8")
    for path, stats in zip(windows, payload["windows"], strict=True):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        selected = [entry for line in rows for entry in line["receipt"]["selected"]]
        assert stats["measured_requests"] == len(rows)
        assert stats["empty_selection_requests"] == sum(not line["receipt"]["selected"] for line in rows)
        assert stats["rendered_bytes"] == sum(entry["rendered_bytes"] for entry in selected)
        assert stats["truncated_selections"] == sum(entry["truncated"] for entry in selected)
    revised = memory(payload["comparison"]["memories"], "M1")
    assert [(r["revision"], r["presence"]) for r in revised["revisions"]] == [
        (1, "window_1_only"),
        (2, "window_2_only"),
    ]


def test_replaying_a_duplicate_and_a_missing_receipt_leaves_measured_requests_unchanged(tmp_path: Path) -> None:
    lines = (FIXTURES / "window-1.jsonl").read_text(encoding="utf-8").splitlines()
    replay = window(tmp_path, "replay", *lines, lines[0], row(None))

    original = report(tmp_path / "original", FIXTURES / "window-1.jsonl")[0]["windows"][0]
    replayed = report(tmp_path / "replayed", replay)[0]["windows"][0]

    assert (replayed["duplicate_rows_ignored"], replayed["missing_receipts"]) == (1, 1)
    for measure in ("measured_requests", "selections", "rendered_bytes", "top_by_selections", "memories"):
        assert replayed[measure] == original[measure]


def test_aliasing_two_windows_keeps_the_report_identical(tmp_path: Path) -> None:
    topic = {"kind": "topic-memory", "artifact_address": {"scope_id": "scp_req", "artifact": {"artifact_id": "art_t"}}}
    code = {"kind": "code", "code_evidence": {"path": "src/private.py"}}
    first = window(
        tmp_path,
        "first",
        row(
            "receipt-x", item("art_x", 1, 100, scope="scp_req"), item("art_x", 1, 50, scope="scp_ref"), scope="scp_req"
        ),
        row(
            "receipt-x", item("art_x", 1, 100, scope="scp_req"), item("art_x", 1, 50, scope="scp_ref"), scope="scp_req"
        ),
        row(None, scope="scp_req"),
    )
    second = window(
        tmp_path, "second", row("receipt-y", topic, item("art_x", 2, 70, scope="scp_req"), code, scope="scp_req")
    )
    aliased = tmp_path / "aliased"

    assert alias.main([str(first), str(second), "--output", str(aliased)]) == 0

    text = "".join(path.read_text(encoding="utf-8") for path in sorted(aliased.glob("window-*.jsonl")))
    assert "scp_" not in text
    assert "art_" not in text
    assert "receipt-" not in text
    assert "topic" not in text
    assert "private" not in text
    assert report(tmp_path / "raw", first, second) == report(
        tmp_path / "aliases", aliased / "window-1.jsonl", aliased / "window-2.jsonl"
    )


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_script_runs_offline_from_any_directory(tmp_path: Path, extra: list[str]) -> None:
    command = [sys.executable, "-I", str(SUITE / "run.py"), str(FIXTURES / "window-1.jsonl"), *extra]

    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)

    assert result.returncode == 0
    assert result.stderr == ""
    if extra:
        assert json.loads(result.stdout)["windows"][0]["measured_requests"] == 4
    else:
        assert result.stdout.startswith("# Atomic Memory selection concentration\n")

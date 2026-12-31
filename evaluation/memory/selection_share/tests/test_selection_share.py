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

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evaluation.memory.selection_share.run import main

_SUITE = Path(__file__).resolve().parents[1]
_FIXTURES = _SUITE / "fixtures"
_PINNED = _SUITE / "reports" / "local-server"
_SCOPE = "scp_private_request_scope"


def _item(artifact_id: str, revision: int, rendered_bytes: int, *, truncated: bool = False, scope: str = _SCOPE):
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": scope,
            "artifact": {"family": "atomic-memory", "artifact_id": artifact_id, "revision": revision},
        },
        "rendered_bytes": rendered_bytes,
        "truncated": truncated,
    }


def _row(receipt_id: str, *items: dict[str, Any], scope: str = _SCOPE) -> dict[str, Any]:
    return {"scope_id": scope, "receipt": {"receipt_id": receipt_id, "selected": list(items)}}


def _write(path: Path, *rows: dict[str, Any] | str) -> Path:
    path.write_text("".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows), "utf-8")
    return path


def _run(tmp_path: Path, *windows: Path) -> tuple[int, dict[str, Any] | None, str]:
    output = tmp_path / "out"
    code = main([argument for window in windows for argument in ("--window", str(window))] + ["--output", str(output)])
    if code:
        assert not output.exists()
        return code, None, ""
    return code, json.loads((output / "report.json").read_text("utf-8")), (output / "report.md").read_text("utf-8")


def _memory(window: dict[str, Any], name: str) -> dict[str, Any]:
    return next(entry for entry in window["memories"] if entry["memory"] == name)


def test_two_windows_report_the_exact_byte_and_share_change(tmp_path: Path, capsys) -> None:
    first = _write(
        tmp_path / "w1.jsonl",
        _row("rcp_private_1", _item("art_private_a", 1, 100), _item("art_private_b", 1, 100)),
        _row("rcp_private_2", _item("art_private_a", 1, 100)),
        _row("rcp_private_3", _item("art_private_a", 2, 200)),
    )
    second = _write(
        tmp_path / "w2.jsonl", _row("rcp_private_4", _item("art_private_a", 2, 180), _item("art_private_b", 1, 120))
    )

    code, report, text = _run(tmp_path, first, second)

    assert code == 0
    assert report is not None
    window = report["windows"][0]
    assert (window["measured_requests"], window["selections"], window["rendered_bytes"]) == (3, 4, 500)
    a = _memory(window, "M1")
    assert (a["selections"], a["requests"], a["rendered_bytes"], a["byte_share_pct"]) == (3, 3, 400, 80.0)
    assert [(r["revision"], r["selections"], r["requests"], r["rendered_bytes"]) for r in a["revisions"]] == [
        (1, 2, 2, 200),
        (2, 1, 1, 200),
    ]
    assert _memory(report["windows"][1], "M1")["byte_share_pct"] == 60.0
    change = next(row for row in report["comparison"]["memories"] if row["memory"] == "M1")
    assert (change["rendered_bytes_change"], change["byte_share_change_pp"]) == (-220, -20.0)
    assert "| M1 | S1 | Both | 400 | 180 | -220 B | 80.00% | 60.00% | -20.00 pp |" in text
    assert "| M1 | S1 | 3 | 3 | 400 | 80.00% | 0 | r1 (2, 2, 200 B, 0); r2 (1, 1, 200 B, 0) |" in text
    assert report["caveat"] in text
    assert "token savings" in report["caveat"]
    printed = capsys.readouterr().out
    for private in ("scp_private", "art_private", "rcp_private"):
        assert private not in json.dumps(report)
        assert private not in text
        assert private not in printed


def test_the_local_server_fixture_replays_the_pinned_report(tmp_path: Path) -> None:
    windows = (_FIXTURES / "local-server-window-1.jsonl", _FIXTURES / "local-server-window-2.jsonl")

    code, report, text = _run(tmp_path, *windows)

    assert code == 0
    assert (tmp_path / "out" / "report.json").read_bytes() == (_PINNED / "report.json").read_bytes()
    assert text == (_PINNED / "report.md").read_text("utf-8")
    assert report is not None
    first, second = report["windows"]
    # The repeated question has two receipts, and the zero-hit question is a valid empty selection.
    assert (first["measured_requests"], first["empty_requests"], first["truncated_selections"]) == (5, 1, 1)
    assert [r["revision"] for r in _memory(first, "M2")["revisions"]] == [1]
    assert [r["revision"] for r in _memory(second, "M2")["revisions"]] == [2]
    assert first["rendered_bytes"] == sum(
        item["rendered_bytes"]
        for line in windows[0].read_text("utf-8").splitlines()
        for item in json.loads(line)["receipt"]["selected"]
    )


def test_identical_repeats_count_once_and_missing_receipts_are_excluded(tmp_path: Path) -> None:
    row = _row("rcp_1", _item("art_a", 1, 50))
    reordered = json.dumps({
        "receipt": {"selected": row["receipt"]["selected"], "receipt_id": "rcp_1"},
        "scope_id": _SCOPE,
    })
    window = _write(
        tmp_path / "w.jsonl",
        row,
        reordered,
        {"scope_id": _SCOPE, "receipt": None},
        {"scope_id": _SCOPE},
        _row("rcp_2"),
        "",
    )

    code, report, text = _run(tmp_path, window)

    assert code == 0
    assert report is not None
    summary = report["windows"][0]
    assert (summary["measured_requests"], summary["empty_requests"]) == (2, 1)
    assert (summary["missing_receipts"], summary["duplicate_rows"]) == (2, 1)
    assert (summary["selections"], summary["rendered_bytes"]) == (1, 50)
    assert report["comparison"] is None
    assert "| Missing receipts, excluded | 2 |" in text


def test_a_window_without_selected_bytes_reports_the_share_as_unavailable(tmp_path: Path) -> None:
    first = _write(tmp_path / "w1.jsonl", _row("rcp_1", _item("art_a", 1, 0)), {"scope_id": _SCOPE, "receipt": None})
    second = _write(tmp_path / "w2.jsonl", _row("rcp_2", _item("art_a", 1, 40)))

    code, report, text = _run(tmp_path, first, second)

    assert code == 0
    assert report is not None
    assert _memory(report["windows"][0], "M1")["byte_share_pct"] is None
    change = report["comparison"]["memories"][0]
    assert (change["rendered_bytes_change"], change["byte_share_change_pp"]) == (40, None)
    assert "| M1 | S1 | Both | 0 | 40 | +40 B | N/A | 100.00% | N/A |" in text


def test_markdown_shares_are_rounded_once_from_the_byte_counts(tmp_path: Path) -> None:
    first = _write(tmp_path / "w1.jsonl", _row("rcp_1", _item("art_a", 1, 250), _item("art_b", 1, 250)))
    second = _write(tmp_path / "w2.jsonl", _row("rcp_2", _item("art_a", 1, 250), _item("art_b", 1, 255)))

    code, _, text = _run(tmp_path, first, second)

    assert code == 0
    assert "| M1 | S1 | Both | 250 | 250 | +0 B | 50.00% | 49.50% | -0.50 pp |" in text
    assert "| M1 | S1 | 1 | 1 | 250 | 49.50% | 0 | r1 (1, 1, 250 B, 0) |" in text


def test_matching_artifact_ids_from_different_source_scopes_stay_separate(tmp_path: Path) -> None:
    first = _write(
        tmp_path / "w1.jsonl",
        _row(
            "rcp_1",
            _item("art_same", 1, 30),
            _item("art_same", 1, 70, scope="scp_shared"),
            {"kind": "code", "code_evidence": {"path": "a.py"}, "rendered_bytes": 900, "truncated": False},
            {"kind": "topic-memory", "rendered_bytes": 900, "truncated": True},
        ),
    )
    second = _write(tmp_path / "w2.jsonl", _row("rcp_2", _item("art_same", 1, 70, scope="scp_shared")))

    code, report, text = _run(tmp_path, first, second)

    assert code == 0
    assert report is not None
    window = report["windows"][0]
    assert [(m["memory"], m["source_scope"], m["rendered_bytes"]) for m in window["memories"]] == [
        ("M1", "S1", 30),
        ("M2", "S2", 70),
    ]
    assert (window["rendered_bytes"], window["truncated_selections"]) == (100, 0)
    presence = {row["memory"]: row["presence"] for row in report["comparison"]["memories"]}
    assert presence == {"M1": "window_1", "M2": "both"}
    assert "Only in window 1: 1 (M1)" in text


def test_top_ten_breaks_ties_by_first_appearance(tmp_path: Path) -> None:
    items = [_item(f"art_{index:02d}", 1, 10) for index in range(12)]
    window = _write(
        tmp_path / "w.jsonl", _row("rcp_1", *items[6:]), _row("rcp_2", *items[:6]), _row("rcp_3", items[11])
    )

    code, report, _ = _run(tmp_path, window)

    assert code == 0
    assert report is not None
    summary = report["windows"][0]
    assert summary["top_by_selections"] == ["M6", "M1", "M2", "M3", "M4", "M5", "M7", "M8", "M9", "M10"]
    assert summary["top_by_byte_share"] == summary["top_by_selections"]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (
            [
                '{"scope_id": "SECRET-QUERY',
                _row("rcp_1", _item("art_a", 1, -1)),
                {"scope_id": "SECRET-QUERY", "receipt": 7},
            ],
            [
                "error: window 1 line 1: malformed row (the row must be UTF-8 JSON)",
                "error: window 1 line 2: malformed row (receipt.selected[0].rendered_bytes must be an integer of at least 0)",
                "error: window 1 line 3: malformed row (receipt must be an object or null)",
            ],
        ),
        (
            [_row("rcp_SECRET", _item("art_a", 1, 5)), _row("rcp_SECRET", _item("art_a", 1, 6))],
            ["error: window 1 line 2: receipt conflicts with line 1"],
        ),
        (
            [_row("rcp_1"), _row("rcp_2", scope="SECRET-SCOPE")],
            ["error: window 1 line 2: request Scope differs from line 1"],
        ),
        (
            [
                _row("rcp_1", _item("art_a", 1, True)),
                _row("rcp_2", _item("art_a", 0, 5)),
                _row(
                    "rcp_3",
                    {
                        **_item("art_a", 1, 5),
                        "artifact_address": {
                            "scope_id": "SECRET-SCOPE",
                            "artifact": {"family": "topic-memory", "artifact_id": "SECRET-ID", "revision": 1},
                        },
                    },
                ),
                {"receipt": {"receipt_id": "rcp_4", "selected": []}},
                _row("rcp_5", {**_item("art_a", 1, 5), "kind": ""}),
            ],
            [
                "error: window 1 line 1: malformed row (receipt.selected[0].rendered_bytes must be an integer of at least 0)",
                "error: window 1 line 2: malformed row "
                "(receipt.selected[0].artifact_address.artifact.revision must be an integer of at least 1)",
                "error: window 1 line 3: malformed row "
                '(receipt.selected[0].artifact_address.artifact.family must be "atomic-memory")',
                "error: window 1 line 4: malformed row (scope_id must be a non-empty string)",
                "error: window 1 line 5: malformed row (receipt.selected[0].kind must be a non-empty string)",
            ],
        ),
    ],
)
def test_invalid_rows_are_rejected_by_line_number_without_their_content(tmp_path: Path, capsys, rows, expected) -> None:
    code, _, _ = _run(tmp_path, _write(tmp_path / "w.jsonl", *rows))

    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.splitlines() == expected
    assert "SECRET" not in captured.err + captured.out


def test_windows_for_different_request_scopes_are_rejected(tmp_path: Path, capsys) -> None:
    first = _write(tmp_path / "w1.jsonl", _row("rcp_1"))
    second = _write(tmp_path / "w2.jsonl", _row("rcp_2", scope="scp_SECRET"))

    code, _, _ = _run(tmp_path, first, second)

    assert code == 1
    assert capsys.readouterr().err == "error: window 2: request Scope differs from window 1\n"


def test_distinct_requests_differ_from_selections(tmp_path: Path) -> None:
    window = _write(
        tmp_path / "w.jsonl",
        _row("rcp_1", _item("art_a", 1, 10), _item("art_a", 2, 20, truncated=True)),
        _row("rcp_2", _item("art_a", 1, 10)),
    )

    code, report, text = _run(tmp_path, window)

    assert code == 0
    assert report is not None
    memory = _memory(report["windows"][0], "M1")
    assert (memory["selections"], memory["requests"], memory["truncated_selections"]) == (3, 2, 1)
    assert [
        (r["revision"], r["selections"], r["requests"], r["truncated_selections"]) for r in memory["revisions"]
    ] == [
        (1, 2, 2, 0),
        (2, 1, 1, 1),
    ]
    assert "| M1 | S1 | 3 | 2 | 40 | 100.00% | 1 | r1 (2, 2, 20 B, 0); r2 (1, 1, 20 B, 1) |" in text


def test_an_identical_receipt_counts_in_each_window(tmp_path: Path) -> None:
    row = _row("rcp_1", _item("art_a", 1, 5))
    first = _write(tmp_path / "w1.jsonl", row)
    second = _write(tmp_path / "w2.jsonl", _row("rcp_2", _item("art_a", 1, 5)), row)

    code, report, _ = _run(tmp_path, first, second)

    assert code == 0
    assert report is not None
    assert [(w["measured_requests"], w["duplicate_rows"]) for w in report["windows"]] == [(1, 0), (2, 0)]


def test_a_receipt_with_different_data_in_both_windows_is_rejected(tmp_path: Path, capsys) -> None:
    first = _write(tmp_path / "w1.jsonl", _row("rcp_SECRET", _item("art_a", 1, 5)))
    second = _write(tmp_path / "w2.jsonl", _row("rcp_2"), _row("rcp_SECRET", _item("art_a", 1, 6)))

    code, _, _ = _run(tmp_path, first, second)

    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == "error: window 2 line 2: receipt conflicts with window 1 line 1\n"
    assert "SECRET" not in captured.err + captured.out


def test_an_unwritable_output_is_reported_without_its_path(tmp_path: Path, capsys) -> None:
    window = _write(tmp_path / "w.jsonl", _row("rcp_1", _item("art_a", 1, 5)))
    output = tmp_path / "SECRET-output"
    output.write_text("", "utf-8")

    code = main(["--window", str(window), "--output", str(output)])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.err == "error: the reports cannot be written to the output directory\n"
    assert "SECRET" not in captured.err + captured.out


def test_unreadable_and_empty_windows_are_named_without_paths(tmp_path: Path, capsys) -> None:
    empty = _write(tmp_path / "empty.jsonl", "", "  ")

    code, _, _ = _run(tmp_path, empty, tmp_path / "SECRET-missing.jsonl")

    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.splitlines() == ["error: window 1: no rows", "error: window 2: the file cannot be read"]
    assert "SECRET" not in captured.err + captured.out


def test_the_comparison_lists_every_memory_beyond_the_top_ten(tmp_path: Path) -> None:
    others = [f"art_{index:02d}" for index in range(10)]
    first = _write(tmp_path / "w1.jsonl", _row("rcp_1", _item("art_big", 1, 1000), *(_item(a, 1, 100) for a in others)))
    second = _write(
        tmp_path / "w2.jsonl", _row("rcp_2", _item("art_big", 1, 1000), *(_item(a, 1, 200) for a in others))
    )

    code, report, text = _run(tmp_path, first, second)

    assert code == 0
    assert report is not None
    assert len(report["comparison"]["memories"]) == 11
    # The unchanged memory has the smallest byte change but the largest share change.
    assert "| M1 | S1 | Both | 1000 | 1000 | +0 B | 50.00% | 33.33% | -16.67 pp |" in text

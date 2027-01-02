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

"""Validate the public offline command independently of a Server or model."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SUITE = Path(__file__).resolve().parents[1] / "evaluation" / "memory" / "receipt_report"


def selection(artifact="private-A", revision=1, size=100, *, scope="private-source", truncated=False):
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": scope,
            "artifact": {"family": "atomic-memory", "artifact_id": artifact, "revision": revision},
        },
        "rendered_bytes": size,
        "truncated": truncated,
    }


def request(identity, *items, scope="private-scope"):
    return {
        "scope_id": scope,
        "query": "private-question",
        "content": "private-content",
        "receipt": {
            "receipt_id": f"private-{identity}",
            "selected": list(items),
            "used_bytes": 1234567,
            "content_digest": "private-digest",
        },
    }


def save(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def run(*args, expected=0):
    process = subprocess.run(
        [sys.executable, "-I", "-S", str(SUITE / "report.py"), *args], capture_output=True, text=True, check=False
    )
    assert "private" not in process.stdout + process.stderr
    assert process.returncode == expected, process.stderr
    if expected:
        assert not process.stdout
        return process.stderr
    return process.stdout


def test_two_windows_compare_distinct_requests_and_revision_bytes(tmp_path):
    first = request(1, selection(), selection("private-B"))
    second = request(2, selection(truncated=True))
    third = request(3, selection(revision=2, size=200), {"kind": "code", "rendered_bytes": 9999})
    third["receipt_payload"] = third.pop("receipt")
    before = save(tmp_path / "a", first, second, first, third, {"scope_id": "private-scope", "receipt": None})
    after = save(
        tmp_path / "b", request(4, selection(revision=2, size=180), selection("private-C", size=120)), request(5)
    )
    data = json.loads(run(before, after, "--json"))
    left, right = data["windows"]
    assert left["requests"] == 3
    assert (left["missing_receipts"], left["duplicates"]) == (1, 1)
    assert (left["rendered_bytes"], right["rendered_bytes"], right["requests"]) == (500, 300, 2)
    a, b = left["top_by_selections"]
    assert left["top_by_byte_share"] == [a, b]
    counts = left["memories"][a]
    assert counts["selections"] == counts["requests"] == 3
    assert counts["rendered_bytes"] == 400 and counts["share_percent"] == 80
    assert counts["revisions"]["1"] == {
        "rendered_bytes": 200,
        "requests": 2,
        "selections": 2,
        "share_percent": 40,
        "truncated": 1,
    }
    assert counts["revisions"]["2"]["rendered_bytes"] == 200
    assert right["memories"][a]["share_percent"] == 60
    assert data["changes"][a] == {"presence": "both", "bytes_change": -220, "percentage_points_change": -20}
    assert data["changes"][b]["presence"] == "first_only"
    assert data["changes"][right["top_by_byte_share"][1]]["presence"] == "second_only"
    text = run(before, after)
    assert f"| {a} | both | -220 B | -20 pp |" in text
    assert "| 400 | 80% |" in text and "| 180 | 60% |" in text


def test_zero_bytes_do_not_hide_distinct_sources_or_duplicate_selections(tmp_path):
    repeated = selection(size=0)
    path = save(tmp_path / "zero", request(1, repeated, repeated, selection(size=0, scope="other")), request(2))
    other = save(tmp_path / "other", request(3, selection()))
    data = json.loads(run(path, other, "--json"))
    left = data["windows"][0]
    assert left["requests"] == 2
    assert len(left["memories"]) == 2
    assert left["top_by_byte_share"] is None
    row = left["memories"][left["top_by_selections"][0]]
    assert row["requests"] == 1 and row["selections"] == 2 and row["share_percent"] is None
    assert all(delta["percentage_points_change"] is None for delta in data["changes"].values())
    assert "unavailable" in run(path, other)


def test_rankings_cap_and_sort_independently(tmp_path):
    path = save(
        tmp_path / "ranking",
        request(1, *(selection(str(i), size=i) for i in range(15))),
        request(2, selection("0", size=1)),
    )
    data = json.loads(run(path, "--json"))["windows"][0]
    counts, sizes = data["top_by_selections"], data["top_by_byte_share"]
    assert len(counts) == len(sizes) == 10
    assert data["memories"][counts[0]]["selections"] == 2
    assert [data["memories"][alias]["rendered_bytes"] for alias in sizes] == list(range(14, 4, -1))


@pytest.mark.parametrize(
    "bad",
    [
        request(1, selection(size=0)),
        request(2, selection(size=True)),
        request(2, selection(revision=0)),
        request(3, selection(truncated=1)),
        request(2, scope="private-other"),
        {"scope_id": "private-scope", "receipt": {}},
        "private-data",
    ],
)
def test_diagnostics_report_positions_without_echoing_rows(tmp_path, bad):
    path = save(tmp_path / "private-path", request(1, selection()), bad)
    assert "Window 1, line 2" in run(path, "--json", expected=2)


def test_unreadable_or_malformed_json_and_mismatched_windows(tmp_path):
    first = save(tmp_path / "first", request(1))
    second = tmp_path / "private-file"
    assert "Window 2" in run(first, second, expected=2)
    second.write_bytes(b'{"private-token":\xff')
    assert "line 1" in run(second, expected=2)
    save(second, request(3, scope="other"))
    assert "different request Scopes" in run(first, second, expected=2)


def test_live_fixture_projects_only_the_synthetic_memory():
    files = sorted((SUITE / "fixtures").glob("window-*.jsonl"))
    data = json.loads(run(*files, "--json"))
    for revision, window in enumerate(data["windows"], 1):
        assert window["requests"] == 3
        assert window["memories"]["S1/M1"]["requests"] == 2
        assert list(window["memories"]["S1/M1"]["revisions"]) == [str(revision)]

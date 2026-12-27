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
"""Offline checks for windowing, token weighting and workload integrity."""

from __future__ import annotations

import pytest
from compaction_metrics import recovery, totals, validate
from compaction_workload import STAGES, expected, trace


def test_recovery_censors_short_intervals():
    cut = {"summary": True}
    request = {"summary": False}
    rows = [request, cut, request, cut, cut, *[request] * 6]
    assert [i for i, _ in recovery(rows)] == [1, 1, 2, 3, 4, 5]
    assert not list(recovery([request]))


def test_weight_by_input():
    rows = [{"input": 100, "cached": 0, "output": 3}, {"input": 900, "cached": 800, "output": 4}]
    assert totals(rows) == {"n": 2, "input": 1000, "cached": 800, "uncached": 200, "output": 7, "pct": 80}
    assert totals([])["pct"] is None


def test_truncated_run():
    with pytest.raises(ValueError, match="missing or duplicate turns"):
        validate([{"event": "run", "arm": "native"}])


def test_expected_fields_match_only_failure():
    for i, stage in enumerate(STAGES):
        (row,) = [line.split(",") for line in trace(stage).splitlines()[1:] if line.split(",")[2] != "200"]
        assert [expected(i * 6 + j) for j in range(6)] == [*row[:5], row[0]]

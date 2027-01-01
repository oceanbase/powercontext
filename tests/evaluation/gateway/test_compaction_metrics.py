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


def trial(arm):
    events = [{"event": "run", "arm": arm}]
    serial = 0
    for turn in range(18):
        events.append({"event": "seed", "turn": turn, "bytes": 1})
        if arm == "managed":
            events.append({"event": "recall", "turn": turn, "hit": True})
        kinds = (["summary"] if turn in (2, 8, 14) else []) + ["user"]
        if turn % 6 == 0:
            events.append({"event": "extra_tool", "turn": turn})
            kinds.append("continuation")
        for kind in kinds:
            serial += 1
            summary = kind == "summary"
            if arm == "managed":
                events.append({"event": "assembly", "turn": turn, "summary": summary, "cut": True, "recall": True})
            elif summary:
                events.append({"event": "item/started", "turn": turn})
            row = {"turn": turn, "dispatch": serial, "summary": summary}
            events.append({"event": "dispatch", "kind": kind, **row})
            events.append({
                "event": "injection",
                "dispatch": serial,
                "prepared": 1,
                "contexts": 1,
                "size": 10,
                "failed": 0,
            })
            events.append({"event": "request", "cached": 1, "input": 2, **row})
            if summary:
                if arm == "managed":
                    events.append({"event": "cut", "turn": turn, "cut": turn, "applied": True, "failed": False})
                else:
                    events.append({"event": "item/completed", "turn": turn})
        events.append({"event": "turn", "turn": turn, "status": "completed", "calls": int(turn % 6 == 0)})
    return events


def test_dispatches_match_usage_even_with_shared_tool_continuations():
    events = trial("current")
    validate(events)
    next(e for e in events if e["event"] == "request" and e["turn"] == 3)["turn"] = 4
    with pytest.raises(ValueError, match="usage mismatch"):
        validate(events)


def test_rejects_swapped_summary_and_continuation():
    events = trial("current")
    for e in events:
        if e["event"] in ("request", "dispatch") and e["turn"] == 2:
            e["summary"] = not e["summary"]
            e["kind"] = "summary" if e["summary"] else "user"
    with pytest.raises(ValueError, match="ambiguous summary"):
        validate(events)


def test_missing_admitted_recall():
    events = trial("current")
    next(e for e in events if e["event"] == "injection")["size"] = 0
    with pytest.raises(ValueError, match="missing admitted recall"):
        validate(events)


@pytest.mark.parametrize("missing", ["cut", "failed", "recall"])
def test_managed_requires_applied_cuts_and_fresh_search(missing):
    events = trial("managed")
    validate(events)
    if missing == "recall":
        events.remove(next(e for e in events if e["event"] == "recall" and e["turn"] == 9))
    else:
        last = [e for e in events if e["event"] == "cut"][-1]
        last[missing] = True if missing == "failed" else 8
    with pytest.raises(ValueError, match=r"fresh recall|failed compaction|repeated cut"):
        validate(events)


def test_http_waits_for_summary_notification():
    from concurrent.futures import ThreadPoolExecutor

    from live_compaction import CurrentRequests

    current = CurrentRequests()
    body = {"input": [{"role": "user"}]}
    params = {"turnId": "turn", "item": {"type": "contextCompaction", "id": "id"}}
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(current.classify, body)
        current.observe("item/started", params)
        assert pending.result() == "summary"
        pending = pool.submit(current.classify, body)
        current.observe("item/completed", params)
        current.observe("item/completed", {"item": {"type": "userMessage"}})
        assert pending.result() == "user"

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
"""Validate complete live trials and pool token counts across independent sessions."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate(events):
    def select(kind):
        return [e for e in events if e["event"] == kind]

    require(len(select("run")) == 1 and not select("failure"), "missing run or provider failure")
    arm = select("run")[0]["arm"]
    turns = select("turn")
    require([t["turn"] for t in turns] == list(range(18)), "missing or duplicate turns")
    require(
        all(t["status"] == "completed" and t["calls"] == int(t["turn"] % 6 == 0) for t in turns), "incomplete workload"
    )
    require([e["turn"] for e in select("seed") if e["bytes"] > 0] == list(range(18)), "missing fixture")
    requests = select("request")
    cuts = [r["turn"] for r in requests if r["summary"]]
    require(len(cuts) >= 3 and not requests[-1]["summary"], "insufficient compaction or no continuation")
    require(all(0 <= r["cached"] <= r["input"] and r["input"] > 0 for r in requests), "invalid usage")
    require([r["turn"] for r in requests] == sorted(r["turn"] for r in requests), "unordered requests")
    validate_dispatches(arm, requests, select("dispatch"), select("injection"))
    if arm == "managed":
        assembly = select("assembly")
        require(not select("item/started") and len(assembly) == len(requests), "mixed compaction or missing assembly")
        require({e["turn"] for e in select("recall") if e["hit"]} == set(range(18)), "missing fresh recall")
        applied = select("cut")
        require([e["turn"] for e in applied] == cuts, "missing applied cut")
        require(all(e["applied"] and not e["failed"] and e["cut"] for e in applied), "failed compaction")
        require(len({e["cut"] for e in applied}) == len(cuts), "repeated cut")
        for i, r in enumerate(requests):
            require((r["turn"], r["summary"]) == (assembly[i]["turn"], assembly[i]["summary"]), "assembly mismatch")
            if r["summary"]:
                require(assembly[i + 1]["cut"], "summary marker absent")
    else:
        require(arm in {"native", "current"}, "unknown arm")
        validate_order(events)
        for kind in ("item/started", "item/completed"):
            require([e["turn"] for e in select(kind)] == cuts, "unconfirmed Codex cuts")
        if arm == "native":
            require([e["turn"] for e in select("history") if e["adopted"]] == cuts, "missing epoch switch")
            require(any(e["nonempty"] >= 2 for e in select("history")), "no retained history")


def validate_dispatches(arm, requests, dispatches, evidence):
    require([d["dispatch"] for d in dispatches] == list(range(1, len(requests) + 1)), "missing dispatch")
    for d, r in zip(dispatches, requests, strict=True):
        require(all(d[k] == r[k] for k in ("dispatch", "turn", "summary")), "usage mismatch")
    for turn in range(18):
        ordinary = [d for d in dispatches if d["turn"] == turn and not d["summary"]]
        require(len(ordinary) >= 1 + int(turn % 6 == 0), "missing turn usage")
    if arm == "current":
        require(len(evidence) == len(requests), "missing injection evidence")
        for d, e in zip(dispatches, evidence, strict=True):
            require(d["dispatch"] == e["dispatch"] and not e["failed"], "failed preparation")
            require((d["kind"] == "summary") == d["summary"], "invalid dispatch kind")
            if d["kind"] == "user":
                require(min(e["prepared"], e["contexts"], e["size"]) > 0, "missing admitted recall")
        require([d["turn"] for d in dispatches if d["kind"] == "user"] == list(range(18)), "missing user dispatch")


def validate_order(events):
    compacting = False
    dispatched = False
    for e in events:
        if e["event"] == "item/started":
            require(not compacting, "nested compaction")
            compacting = True
        elif e["event"] == "dispatch":
            require(e["summary"] == compacting and not dispatched, "ambiguous summary dispatch")
            dispatched = compacting
        elif e["event"] == "item/completed":
            require(dispatched, "unconfirmed summary")
            compacting = dispatched = False


def totals(rows):
    inputs = sum(r["input"] for r in rows)
    cached = sum(r["cached"] for r in rows)
    return {
        "n": len(rows),
        "input": inputs,
        "cached": cached,
        "uncached": inputs - cached,
        "output": sum(r["output"] for r in rows),
        "pct": round(cached * 100 / inputs, 2) if inputs else None,
    }


def recovery(rows):
    """Stop each observation window at the next summary or the session boundary."""
    offset = None
    for row in rows:
        if row["summary"]:
            offset = 0
        elif offset is not None and offset < 5:
            offset += 1
            yield offset, row


def summarize(trials):
    for trial in trials:
        validate(trial)
    require(len({(t[0]["arm"], t[0]["threshold"], t[0]["model"]) for t in trials}) == 1, "mixed cohort")
    sessions = [[r for r in t if r["event"] == "request"] for t in trials]
    rows = [r for s in sessions for r in s]
    windows = [pair for s in sessions for pair in recovery(s)]
    return {
        "arm": trials[0][0]["arm"],
        "sessions": len(trials),
        "correct": sum(e["correct"] for t in trials for e in t if e["event"] == "turn"),
        "extra": sum(e["event"] == "extra_tool" for t in trials for e in t),
        "all": totals(rows),
        "summary": totals([r for r in rows if r["summary"]]),
        "task": totals([r for r in rows if not r["summary"]]),
        "recovery": [totals([r for offset, r in windows if offset == i]) for i in range(1, 6)],
        "followups": [totals([r for r in rows if not r["summary"] and r["turn"] % 6 == i]) for i in range(1, 6)],
    }


if __name__ == "__main__":
    print(
        json.dumps(
            summarize([[json.loads(line) for line in Path(path).read_text().splitlines()] for path in sys.argv[1:]])
        )
    )

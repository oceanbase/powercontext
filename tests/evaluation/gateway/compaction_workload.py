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
"""Read-only incident investigation using deterministic trace exports."""

from __future__ import annotations

STAGES = ("ingress", "queue", "storage")


def prompts():
    for stage in STAGES:
        yield (
            stage,
            f"Alpha port incident. Call read_trace once with stage {stage}. Identify the only failing ticket in that export. Reply with just the ticket ID.",
            True,
        )
        for question in (
            "Which component failed in that export? Reply with its name only.",
            "What HTTP status did its failing row report? Digits only.",
            "What was its retry delay in milliseconds? Digits only.",
            "Which deployment zone should we inspect? Give only the failing zone.",
            "For the handoff, repeat the failing ticket ID from this stage. ID only.",
        ):
            yield (
                stage,
                f"Alpha port, {stage} triage. Never call any tool here. If missing, reply UNKNOWN. {question}",
                False,
            )


def trace(stage):
    idx = STAGES.index(stage)
    rows = ["ticket,component,status,retry_ms,zone,latency_ms"]
    for i in range(355):
        bad = i == [301, 219, 169][idx]
        rows.append(
            f"ALP-{3100 + 500 * idx + i},{stage},{[502, 429, 503][idx] if bad else 200},{[740, 360, 820][idx] if bad else 0},zone-{i % 7},{(i * 41) % 86 + 8}"
        )
    return "\n".join(rows)


def expected(turn):
    n = turn // 6
    row = trace(STAGES[n]).splitlines()[[301, 219, 169][n] + 1].split(",")
    return row[turn % 6 if turn % 6 != 5 else 0]

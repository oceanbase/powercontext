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
"""Compare two qualified Gateway baselines; never equate changed security semantics."""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
from collections import Counter
from pathlib import Path
from typing import Any

EXPECTED_NEGATIVE_CHECKS = {"before_send_zero_send": True, "before_release_zero_content": True}
EXPECTED_BASIC_GROUPS = {("S", 1), ("S", 8), ("L", 1), ("L", 4)}


def validate_group_pair(  # noqa: C901 - validation of one complete measurement pair.
    before: dict[str, Any], after: dict[str, Any], samples: int, warmup: int, rounds: int
) -> None:
    """A comparison must retain identical workloads and fully checked, completed rounds."""
    key = before["size"], before["concurrency"]
    for group in (before, after):
        if group.get("negative_checks") != EXPECTED_NEGATIVE_CHECKS:
            raise ValueError(f"required input/output gate probes missing in {key}")  # noqa: TRY003
    for field in ("input_bytes", "output_bytes", "budget_delta_p99_ms", "budget_throughput_ratio"):
        if before.get(field) != after.get(field):
            raise ValueError(f"different {field} in {key}")  # noqa: TRY003
    previous, current = before["rounds"], after["rounds"]
    if len(previous) != rounds or len(current) != rounds or not all(r.get("qualified") for r in (*previous, *current)):
        raise ValueError(f"unqualified or missing rounds in {key}")  # noqa: TRY003
    for index, (old, new) in enumerate(zip(previous, current, strict=True)):
        expected_order = ["direct", "gateway"] if index % 2 == 0 else ["gateway", "direct"]
        if old.get("order") != expected_order or new.get("order") != expected_order:
            raise ValueError(f"different arm order in {key}")  # noqa: TRY003
        for round_ in (old, new):
            for arm in ("direct", "gateway"):
                stats = round_["arms"][arm]
                if (
                    stats["completed"] != samples
                    or stats["attempted"] != samples
                    or stats["warmup_outcomes"] != {"ok": warmup}
                ):
                    raise ValueError(f"failed or missing requests in {key}; compare coverage separately")  # noqa: TRY003


def compare(  # noqa: C901 - compares registered workload and output coverage.
    before: dict[str, Any], after: dict[str, Any]
) -> dict[str, Any]:
    if before.get("schema") != "powercontext.gateway-benchmark.v1" or after.get("schema") != before["schema"]:
        raise ValueError("both inputs must be Gateway benchmark v1 results")  # noqa: TRY003
    if "process_limits" not in before["environment"] or "process_limits" not in after["environment"]:
        raise ValueError("missing measured process limits")  # noqa: TRY003
    for result in (before, after):
        environment = result["environment"]
        if environment.get("fixture") != "shared_2466_gateway_process_fixture" or not all(
            environment.get(field) for field in ("runner_sha256", "fixture_contract_sha256", "process_fixture_sha256")
        ):
            raise ValueError("missing shared fixture provenance")  # noqa: TRY003
    for field in (
        "platform",
        "logical_cpus",
        "memory_bytes",
        "process_limits",
        "protocol",
        "deployment",
        "provider_delay_ms",
        "cpu",
        "python",
        "core_python_version",
        "gateway_build_profile",
        "runner_sha256",
        "fixture_contract_sha256",
        "process_fixture_sha256",
        "fixture",
    ):
        if before["environment"].get(field) != after["environment"].get(field):
            raise ValueError(f"different measurement environment: {field}")  # noqa: TRY003
    if before["config"] != after["config"]:
        raise ValueError("workload, limits or sample counts differ")  # noqa: TRY003
    if any(before["config"][field] < minimum for field, minimum in (("samples", 2000), ("warmup", 200), ("rounds", 3))):
        raise ValueError("not a full registered benchmark workload")  # noqa: TRY003
    if before["environment"]["gateway"]["dirty"] or after["environment"]["gateway"]["dirty"]:
        raise ValueError("Gateway checkouts must be clean and pinned")  # noqa: TRY003
    if before["environment"]["core"]["dirty"] or after["environment"]["core"]["dirty"]:
        raise ValueError("Core checkouts must be clean and pinned")  # noqa: TRY003
    if before["environment"]["gateway"]["commit"] == after["environment"]["gateway"]["commit"] and (
        before["environment"]["core"]["commit"] == after["environment"]["core"]["commit"]
    ):
        raise ValueError("before and after are the same commits")  # noqa: TRY003
    previous = {(g["size"], g["concurrency"]): g for g in before["groups"]}
    current = {(g["size"], g["concurrency"]): g for g in after["groups"]}
    if not previous or previous.keys() != current.keys():
        raise ValueError("different or missing workload groups")  # noqa: TRY003
    groups = []
    for key in sorted(previous):
        validate_group_pair(
            previous[key],
            current[key],
            before["config"]["samples"],
            before["config"]["warmup"],
            before["config"]["rounds"],
        )
        old, new = previous[key]["rounds"], current[key]["rounds"]
        old_delta = statistics.median(r["delta_p99_ms"] for r in old)
        new_delta = statistics.median(r["delta_p99_ms"] for r in new)
        groups.append({
            "size": key[0],
            "concurrency": key[1],
            "before_delta_p99_ms": old_delta,
            "after_delta_p99_ms": new_delta,
            "change_in_delta_p99_ms": new_delta - old_delta,
            "before_gateway_p99_ms": statistics.median(r["arms"]["gateway"]["release_ms"]["p99"] for r in old),
            "after_gateway_p99_ms": statistics.median(r["arms"]["gateway"]["release_ms"]["p99"] for r in new),
        })
    return {
        "schema": "powercontext.gateway-benchmark-comparison.v1",
        "before": {k: before["environment"][k]["commit"] for k in ("gateway", "core")},
        "after": {k: after["environment"][k]["commit"] for k in ("gateway", "core")},
        "basic_coverage": "complete"
        if previous.keys() == EXPECTED_BASIC_GROUPS
        and before.get("basic_coverage") == after.get("basic_coverage") == "complete"
        else "incomplete",
        "g8a_acceptance": (
            "pending"
            if any(result.get("g8a_acceptance") not in ("complete", "failed") for result in (before, after))
            else "failed"
            if "failed" in (before.get("g8a_acceptance"), after.get("g8a_acceptance"))
            else "complete"
        ),
        "security_semantics_equivalent": "unknown",
        "note": "Cross-commit latency changes alone do not isolate the cost of a specific change or prove security equivalence.",
        "groups": groups,
    }


def verify_sample_summary(path: Path, result: dict[str, Any]) -> None:  # noqa: C901 - checks raw archive coverage.
    """Refuse an archive whose arm/round outcomes disagree with the reported coverage."""
    expected: Counter[tuple[str, int, int, str, bool, str]] = Counter()
    for group in result["groups"]:
        for index, round_ in enumerate(group["rounds"]):
            for arm, stats in round_["arms"].items():
                for warmup, outcome_field, count_field in (
                    (True, "warmup_outcomes", "warmup_attempted"),
                    (False, "outcomes", "attempted"),
                ):
                    outcomes = stats[outcome_field]
                    if sum(outcomes.values()) != stats[count_field]:
                        raise ValueError("sample archive mismatch: summary attempts disagree with outcomes")  # noqa: TRY003
                    if not warmup and outcomes.get("ok", 0) != stats["completed"]:
                        raise ValueError("sample archive mismatch: summary completed count disagrees")  # noqa: TRY003
                    for status, count in outcomes.items():
                        expected[(group["size"], group["concurrency"], index, arm, warmup, status)] += count

    observed: Counter[tuple[str, int, int, str, bool, str]] = Counter()
    try:
        with (path.parent / "samples.jsonl").open("rb") as archive:
            for line in archive:
                sample = json.loads(line)
                if not isinstance(sample, dict) or type(sample.get("warmup")) is not bool:
                    raise ValueError("invalid sample")  # noqa: TRY003, TRY301
                key = (
                    sample["size"],
                    sample["concurrency"],
                    sample["round"],
                    sample["arm"],
                    sample["warmup"],
                    sample["status"],
                )
                observed[key] += 1
    except (KeyError, TypeError, UnicodeError, ValueError) as error:
        raise ValueError("sample archive mismatch: invalid or unreported sample") from error  # noqa: TRY003
    if observed != expected:
        raise ValueError("sample archive mismatch: summary outcomes differ from raw samples")  # noqa: TRY003


def load_result(path: Path) -> dict[str, Any]:
    """Refuse summaries detached from the archived samples they describe."""
    result = json.loads(path.read_text(encoding="utf-8"))
    manifest = result.get("sample_file")
    if not isinstance(manifest, dict) or manifest.get("name") != "samples.jsonl":
        raise ValueError("sample archive mismatch: missing manifest")  # noqa: TRY003
    digest = hashlib.sha256()
    records = 0
    try:
        with (path.parent / "samples.jsonl").open("rb") as archive:
            for chunk in iter(lambda: archive.read(1_048_576), b""):
                digest.update(chunk)
                records += chunk.count(b"\n")
    except FileNotFoundError as error:
        raise ValueError("sample archive mismatch: file missing") from error  # noqa: TRY003
    if records != manifest.get("records") or digest.hexdigest() != manifest.get("sha256"):
        raise ValueError("sample archive mismatch: records or digest changed")  # noqa: TRY003
    verify_sample_summary(path, result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = compare(load_result(args.before), load_result(args.after))
    except ValueError as error:
        parser.exit(2, f"comparison refused: {error}\n")
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(args.output)


if __name__ == "__main__":
    main()

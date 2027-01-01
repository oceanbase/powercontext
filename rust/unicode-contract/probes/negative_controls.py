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

"""Prove targeted assertions reject surrogate-pair merging and wrong UCD goldens."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:  # allow direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "probes"

from .fixture_codec import codepoints, decode_string, dump_json


def identity(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def run_check(root: Path, fixtures: Path, reference: Path, output: Path) -> dict[str, Any]:
    command = [
        sys.executable,
        str(root / "contract_probe.py"),
        "--fixtures",
        str(fixtures),
        "--output",
        str(output),
        "--check",
        str(reference),
    ]
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
        command,
        cwd=root.parents[2],
        text=True,
        capture_output=True,
        timeout=180,
    )
    location = None
    for line in completed.stderr.splitlines():
        marker = "target mismatch at "
        index = line.find(marker)
        if index >= 0:
            location = line[index + len(marker) :].strip()
    path = location.split(":", 1)[0] if location is not None else None
    return {
        "command": command,
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "mismatch_location": location,
        "mismatch_path": path,
        "target_assertion_failed": completed.returncode != 0 and location is not None,
    }


def exact_target_failure(result: dict[str, Any], expected_path: str) -> bool:
    return result["exit_code"] != 0 and result.get("mismatch_path") == expected_path


def evaluate_status(
    baseline: dict[str, Any],
    pair: dict[str, Any],
    ucd: dict[str, Any],
    *,
    expected_pair_path: str,
    expected_ucd_path: str,
    reference_unchanged: bool,
    fixture_binding_matches: bool,
) -> str:
    baseline_passed = baseline["exit_code"] == 0 and baseline.get("mismatch_path") is None and fixture_binding_matches
    controls_passed = exact_target_failure(pair, expected_pair_path) and exact_target_failure(ucd, expected_ucd_path)
    return "PASS" if baseline_passed and controls_passed and reference_unchanged else "FAIL"


def not_run_result() -> dict[str, Any]:
    return {
        "exit_code": None,
        "stdout": "",
        "stderr": "NOT_RUN because the unchanged reference baseline did not pass",
        "mismatch_location": None,
        "mismatch_path": None,
        "target_assertion_failed": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--temp-root", type=Path, required=True)
    arguments = parser.parse_args()
    arguments.temp_root.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parent
    before = {"fixtures": identity(arguments.fixtures), "reference": identity(arguments.reference)}
    fixture_document = json.loads(arguments.fixtures.read_text(encoding="utf-8"))
    reference_document = json.loads(arguments.reference.read_text(encoding="utf-8"))
    fixture_binding_matches = reference_document.get("fixtures", {}).get("sha256") == before["fixtures"]["sha256"]
    reference_cases = reference_document["cases"]
    pair_index = next(index for index, case in enumerate(reference_cases) if case["id"] == "pair_only")
    ucd_index = next(index for index, case in enumerate(reference_cases) if case["id"] == "ucd_105d2_combining")
    ucd_property_index = next(
        index
        for index, row in enumerate(reference_cases[ucd_index]["observations"]["character_properties"])
        if row["codepoint"] == 0x105D2
    )
    pair_expected_path = f"cases[{pair_index}].observations.spans.normalized.value.codepoints"
    ucd_expected_path = (
        f"cases[{ucd_index}].observations.character_properties[{ucd_property_index}].assigned_by_generator_rule"
    )

    baseline_result: dict[str, Any]
    pair_result = not_run_result()
    pair_result["mutated_case"] = "pair_only"
    pair_result["mutated_field"] = "observations.spans.normalized.value.codepoints"
    pair_result["expected_mismatch_path"] = pair_expected_path
    ucd_result = not_run_result()
    ucd_result["mutated_case"] = "ucd_105d2_combining"
    ucd_result["expected_mismatch_path"] = ucd_expected_path

    with tempfile.TemporaryDirectory(prefix="pc2739-negative-", dir=arguments.temp_root) as temporary:
        temporary_root = Path(temporary)
        baseline_root = temporary_root / "baseline"
        pair_root = temporary_root / "pair"
        ucd_root = temporary_root / "ucd"
        for directory in (baseline_root, pair_root, ucd_root):
            directory.mkdir()
        baseline_fixtures = baseline_root / "cases.json"
        baseline_reference = baseline_root / "reference.json"
        pair_fixtures = pair_root / "cases.json"
        pair_reference = pair_root / "reference.json"
        ucd_fixtures = ucd_root / "cases.json"
        ucd_reference = ucd_root / "reference.json"
        for source, destination in (
            (arguments.fixtures, baseline_fixtures),
            (arguments.reference, baseline_reference),
            (arguments.fixtures, pair_fixtures),
            (arguments.reference, pair_reference),
            (arguments.fixtures, ucd_fixtures),
            (arguments.reference, ucd_reference),
        ):
            shutil.copyfile(source, destination)

        # A contaminated or stale reference must stop the controls before either mutation is trusted.
        baseline_result = run_check(root, baseline_fixtures, baseline_reference, baseline_root / "actual.json")
        baseline_ready = (
            baseline_result["exit_code"] == 0
            and baseline_result.get("mismatch_path") is None
            and fixture_binding_matches
        )
        if baseline_ready:
            pair_document = json.loads(pair_reference.read_text(encoding="utf-8"))
            pair_case = pair_document["cases"][pair_index]
            fixture_case = next(case for case in fixture_document["cases"] if case["id"] == "pair_only")
            explicit_pair = decode_string(fixture_case["input"])
            # This deliberately unsafe UTF-16 round-trip is confined to the disposable fixture.
            merged = explicit_pair.encode("utf-16-le", "surrogatepass").decode("utf-16-le")
            if codepoints(merged) != [0x1F600]:
                message = "negative setup did not produce the intended merged scalar"
                raise AssertionError(message)
            # Keep the recorded input metadata intact and corrupt the expected *observation*
            # instead: this is what an implementation that silently merged the pair would return,
            # so the comparator must reject the result rather than the input record.
            normalized = pair_case["observations"]["spans"]["normalized"]
            if normalized["value"]["codepoints"] != codepoints(explicit_pair):
                message = "negative setup expected an unmerged normalized observation"
                raise AssertionError(message)
            normalized["value"]["codepoints"] = codepoints(merged)
            normalized["value"]["python_type"] = "builtins.str"
            dump_json(pair_reference, pair_document)
            pair_result = run_check(root, pair_fixtures, pair_reference, pair_root / "actual.json")
            pair_result["merged_codepoints"] = codepoints(merged)
            pair_result["mutated_case"] = "pair_only"
            pair_result["mutated_field"] = "observations.spans.normalized.value.codepoints"
            pair_result["expected_mismatch_path"] = pair_expected_path

            ucd_document = json.loads(ucd_reference.read_text(encoding="utf-8"))
            ucd_case = ucd_document["cases"][ucd_index]
            property_row = ucd_case["observations"]["character_properties"][ucd_property_index]
            original_assigned = property_row["assigned_by_generator_rule"]
            property_row["assigned_by_generator_rule"] = not original_assigned
            dump_json(ucd_reference, ucd_document)
            ucd_result = run_check(root, ucd_fixtures, ucd_reference, ucd_root / "actual.json")
            ucd_result["mutated_case"] = "ucd_105d2_combining"
            ucd_result["expected_mismatch_path"] = ucd_expected_path
            ucd_result["wrong_expectation"] = {
                "codepoint": "U+105D2",
                "field": "assigned_by_generator_rule",
                "reference_value": original_assigned,
                "wrong_value": not original_assigned,
            }

    after = {"fixtures": identity(arguments.fixtures), "reference": identity(arguments.reference)}
    reference_unchanged = before == after
    pair_result["exact_target_failure"] = exact_target_failure(pair_result, pair_expected_path)
    ucd_result["exact_target_failure"] = exact_target_failure(ucd_result, ucd_expected_path)
    status = evaluate_status(
        baseline_result,
        pair_result,
        ucd_result,
        expected_pair_path=pair_expected_path,
        expected_ucd_path=ucd_expected_path,
        reference_unchanged=reference_unchanged,
        fixture_binding_matches=fixture_binding_matches,
    )
    result = {
        "schema": "powercontext.unicode-contract.negative-controls.v1",
        "evidence_kind": "REAL_TARGETED_ASSERTION_FAILURES_IN_DISPOSABLE_COPIES",
        "python": sys.version,
        "executable": sys.executable,
        "unchanged_reference_baseline": baseline_result,
        "fixture_binding_matches": fixture_binding_matches,
        "pair_merge": pair_result,
        "wrong_ucd": ucd_result,
        "reference_before": before,
        "reference_after": after,
        "reference_unchanged": reference_unchanged,
        "status": status,
        "native_execution": "NOT_RUN",
    }
    dump_json(arguments.output, result)
    print(
        f"{status}: pair_exit={pair_result['exit_code']}; ucd_exit={ucd_result['exit_code']}; "
        f"reference_unchanged={reference_unchanged}"
    )
    if status != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()

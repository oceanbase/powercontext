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

"""Focused regressions for targeted negative controls and snapshot canonicalization."""

# ruff: noqa: E402, S101 - test assertions and intentional task-root import setup

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

TASK_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TASK_ROOT))

from probes import contract_probe, negative_controls, snapshot
from probes.fixture_codec import dump_json

PAIR_PATH = "cases[4].observations.spans.normalized.value.codepoints"
UCD_PATH = "cases[23].observations.character_properties[1].assigned_by_generator_rule"
UNRELATED_PATH = "cases[0].observations.analyze_text.value.codepoints"


def result(exit_code: int, mismatch_path: str | None = None) -> dict[str, Any]:
    return {
        "exit_code": exit_code,
        "mismatch_path": mismatch_path,
        "target_assertion_failed": exit_code != 0 and mismatch_path is not None,
    }


def status(
    baseline: dict[str, Any],
    pair: dict[str, Any],
    ucd: dict[str, Any],
    *,
    reference_unchanged: bool = True,
    fixture_binding_matches: bool = True,
) -> str:
    return negative_controls.evaluate_status(
        baseline,
        pair,
        ucd,
        expected_pair_path=PAIR_PATH,
        expected_ucd_path=UCD_PATH,
        reference_unchanged=reference_unchanged,
        fixture_binding_matches=fixture_binding_matches,
    )


def test_unchanged_baseline_and_exact_targets_pass() -> None:
    assert status(result(0), result(1, PAIR_PATH), result(1, UCD_PATH)) == "PASS"


def test_unrelated_cases_zero_baseline_failure_cannot_pass() -> None:
    baseline = result(1, UNRELATED_PATH)
    # Even if both mutated runs independently happen to report their targets, a contaminated
    # unchanged reference invalidates the control before either mutation can be trusted.
    assert status(baseline, result(1, PAIR_PATH), result(1, UCD_PATH)) == "FAIL"
    assert not negative_controls.exact_target_failure(baseline, PAIR_PATH)
    assert not negative_controls.exact_target_failure(baseline, UCD_PATH)


def test_each_control_must_fail_at_its_own_exact_path() -> None:
    baseline = result(0)
    assert status(baseline, result(1, UNRELATED_PATH), result(1, UCD_PATH)) == "FAIL"
    assert status(baseline, result(1, PAIR_PATH), result(1, UNRELATED_PATH)) == "FAIL"
    assert status(baseline, result(1, PAIR_PATH), result(1, UCD_PATH)) == "PASS"


def test_contaminated_reference_blocks_real_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixtures = TASK_ROOT / "fixtures" / "cases.json"
    reference = tmp_path / "contaminated-reference.json"
    output = tmp_path / "negative.json"
    document = contract_probe.run(fixtures)
    first_value = document["cases"][0]["observations"]["analyze_text"]["value"]
    assert first_value["codepoints"] == []
    first_value["codepoints"].append(ord("a"))
    dump_json(reference, document)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "negative_controls.py",
            "--fixtures",
            str(fixtures),
            "--reference",
            str(reference),
            "--output",
            str(output),
            "--temp-root",
            str(tmp_path / "temp"),
        ],
    )
    with pytest.raises(SystemExit) as completed:
        negative_controls.main()
    assert completed.value.code == 1

    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["status"] == "FAIL"
    assert evidence["unchanged_reference_baseline"]["exit_code"] == 1
    assert evidence["unchanged_reference_baseline"]["mismatch_path"] == UNRELATED_PATH
    for name in ("pair_merge", "wrong_ucd"):
        control = evidence[name]
        assert control["exit_code"] is None
        assert control["exact_target_failure"] is False
        assert control["stderr"] == "NOT_RUN because the unchanged reference baseline did not pass"
    assert evidence["reference_unchanged"] is True


def test_stale_fixture_or_modified_reference_fails() -> None:
    baseline = result(0)
    pair = result(1, PAIR_PATH)
    ucd = result(1, UCD_PATH)
    assert status(baseline, pair, ucd, fixture_binding_matches=False) == "FAIL"
    assert status(baseline, pair, ucd, reference_unchanged=False) == "FAIL"


def test_all_task_json_matches_repository_pretty_format_bytes() -> None:
    mismatches: list[str] = []
    paths = sorted(TASK_ROOT.rglob("*.json"))
    assert paths
    for path in paths:
        raw = path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
        expected = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if raw != expected:
            mismatches.append(path.relative_to(TASK_ROOT).as_posix())
    assert mismatches == []


def test_snapshot_canonical_bytes_are_sorted_compact_utf8() -> None:
    assert snapshot.canonical_bytes({"é": 1, "a": 2}) == '{"a":2,"é":1}'.encode()


def test_snapshot_canonical_bytes_reject_nan() -> None:
    with pytest.raises(ValueError, match="Out of range float values are not JSON compliant"):
        snapshot.canonical_bytes({"value": float("nan")})


def test_external_ignored_input_identity_does_not_require_repository_relative_path() -> None:
    stdlib_module = Path(os.__file__).resolve()
    identity = snapshot.file_identity(stdlib_module)
    assert identity["path"] == snapshot.path_label(stdlib_module)
    assert identity["bytes"] == stdlib_module.stat().st_size
    assert len(identity["sha256"]) == 64
    try:
        stdlib_module.relative_to(snapshot.REPO_ROOT)
    except ValueError:
        assert identity["path"] == stdlib_module.as_posix()


def test_snapshot_delivery_projection_allows_only_the_id_substitution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relative = "rust/unicode-contract/evidence/example.json"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    snapshot_id = "a" * 64
    pending_raw = b'{"snapshot_id":"PENDING","evidence":"unchanged"}\n'
    bound_raw = pending_raw.replace(b"PENDING", snapshot_id.encode("ascii"))
    path.write_bytes(bound_raw)
    monkeypatch.setattr(snapshot, "REPO_ROOT", tmp_path)
    expected = snapshot.identity_from_bytes(path, pending_raw)
    monkeypatch.setattr(snapshot, "delivery_files", lambda: {relative: snapshot.file_identity(path)})
    manifest = {
        "delivery_at_id": {
            "placeholder": "PENDING",
            "projection": snapshot.DELIVERY_PROJECTION,
            "files": {relative: expected},
        }
    }

    snapshot.verify_delivery_at_id(manifest, snapshot_id)
    path.write_bytes(bound_raw.replace(b'"unchanged"', b'"tampered"'))
    with pytest.raises(AssertionError, match="content changed beyond its ID binding"):
        snapshot.verify_delivery_at_id(manifest, snapshot_id)


def sealed_delivery_document() -> dict[str, Any]:
    delivery = {
        "status": "SEALED",
        "snapshot_id": "b" * 64,
        "algorithm": "test",
        "files": {"report": {"sha256": "abc"}},
        "repository": {"diff_worktree": {"sha256": "def"}},
        "submodules": {"gitlinks": []},
    }
    return {
        "snapshot_id": "b" * 64,
        "delivery": delivery,
        "delivery_sha256": snapshot.canonical_sha256(delivery),
    }


def test_delivery_seal_detects_file_and_final_git_tampering(monkeypatch: pytest.MonkeyPatch) -> None:
    document = sealed_delivery_document()
    current_files = dict(document["delivery"]["files"])
    current_git = dict(document["delivery"]["repository"])
    current_submodules = dict(document["delivery"]["submodules"])
    monkeypatch.setattr(snapshot, "delivery_files", lambda: current_files)
    monkeypatch.setattr(snapshot, "git_state", lambda: current_git)
    monkeypatch.setattr(snapshot, "submodules", lambda: current_submodules)

    snapshot.verify_delivery(document)
    current_files["report"] = {"sha256": "changed"}
    with pytest.raises(AssertionError, match="report/evidence file set or raw bytes changed"):
        snapshot.verify_delivery(document)

    current_files = dict(document["delivery"]["files"])
    monkeypatch.setattr(snapshot, "delivery_files", lambda: current_files)
    current_git["diff_worktree"] = {"sha256": "changed"}
    with pytest.raises(AssertionError, match="final Git status or raw diff hash changed"):
        snapshot.verify_delivery(document)


def test_delivery_seal_rejects_a_changed_canonical_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    document = sealed_delivery_document()
    document["delivery_sha256"] = "0" * 64
    with pytest.raises(AssertionError, match="delivery_sha256 does not match"):
        snapshot.verify_delivery(document)

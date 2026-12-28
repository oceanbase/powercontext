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

"""Calibrate once, bind the measurements and freeze policy before held-out calls."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import TextIO

from pydantic import TypeAdapter

from powercontext.builtin.runtime.decision_model import DecisionOutcome

from .assessment import POLICY_VERSION, Answer, Assessment, Candidate, Check, rescore
from .backends import JEV_VERDICTS, Backend, decision_request
from .dataset import AssessmentVerdict, Case, Dataset, load_dataset, validate_split_pair
from .deterministic import assess_deterministic
from .report import LIMITS, Report, Rows, breakdown, calibration_grid, held_out_report, select_configuration

STOP_REASONS = {"credential_rejected", "insufficient_credit", "rate_limited"}
MIN_CALIBRATION_ANSWER_RATE = 0.8


def _identity(backend: Backend | None, dataset_id: str, hashes: dict[str, str]) -> Report:
    directory = Path(__file__).resolve().parent
    root = directory.parents[2]
    paths = (
        *directory.glob("*.py"),
        directory / "PROTOCOL.md",
        root / "evaluation/memory/write_gate/jev.py",
        root / "examples/systemone/adapter.py",
        root / "examples/systemone/laya.py",
        root / "src/powercontext/builtin/runtime/decision_model.py",
        root / "src/powercontext/builtin/work/models.py",
        root / "src/powercontext/builtin/inference/models.py",
        root / "src/powercontext/builtin/inference/errors.py",
    )
    manifest = {path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest() for path in sorted(paths)}
    return {
        "schema_version": 1,
        "dataset_id": dataset_id,
        "dataset_hashes": hashes,
        "evaluation_code_files": manifest,
        "evaluation_code_digest": sha256(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "candidate": backend.candidate.value if backend else Candidate.DETERMINISTIC.value,
        "backend_model_id": backend.model_id if backend else None,
        "endpoint_sha256": sha256(backend.endpoint.encode()).hexdigest() if backend else None,
        "policy_version": POLICY_VERSION,
        "decision_limits": LIMITS,
        "min_calibration_answer_rate": MIN_CALIBRATION_ANSWER_RATE,
    }


def _model_row(base: Assessment, answer: Answer, model: str, elapsed: float) -> Assessment:
    unknown = answer.verdict == AssessmentVerdict.UNKNOWN
    return base.model_copy(
        update={
            **dict(answer),
            "model_version": model,
            "coverage": "unadjudicated" if unknown or answer.choice == DecisionOutcome.ABSTAIN else "adjudicated",
            "used_fallback": answer.fallback_reason is not None,
            "advisory_flag": not unknown and answer.verdict != AssessmentVerdict.SUPPORTS,
            "latency_ms": elapsed,
        }
    )


async def evaluate_dataset(
    dataset: Dataset,
    backend: Backend | None = None,
    *,
    configuration: str | None = None,
    checkpoint: TextIO | None = None,
) -> Rows:
    """Flush each attempt immediately. Calibration checkpoints use the raw answer before thresholding."""
    if dataset.split == "held_out" and backend is not None and configuration is None:
        raise ValueError("freeze configuration before held-out inference")  # noqa: TRY003
    rows: list[tuple[Case, Assessment]] = []
    stopped = False
    for case in dataset.cases:
        row = assess_deterministic(case)
        if stopped:
            row = row.model_copy(
                update={
                    "status": "not_attempted",
                    "coverage": "unadjudicated",
                    "verdict": AssessmentVerdict.UNKNOWN,
                    "advisory_flag": False,
                }
            )
        elif backend is not None and not row.advisory_flag:
            request = decision_request(case)
            started = perf_counter()
            answer = await backend.assess(request)
            row = _model_row(row, answer, backend.model_id, (perf_counter() - started) * 1000)
            stopped = row.fallback_reason in STOP_REASONS
            if configuration is not None:
                row = rescore(row, configuration)
        rows.append((case, row))
        if checkpoint is not None:
            checkpoint.write(json.dumps({"split": dataset.split, **row.model_dump(mode="json")}) + "\n")
            checkpoint.flush()
    return tuple(rows)


def _valid_measurement(row: Assessment, base: Assessment, backend: Backend | None, selected: str) -> bool:
    if base.advisory_flag or backend is None:
        return row == base
    if row.latency_ms is None or row.fallback_reason in STOP_REASONS:
        return False
    if row.used_fallback:
        if (
            row.verdict != AssessmentVerdict.UNKNOWN
            or row.choice is not None
            or row.rationale_code is not None
            or row.probabilities is not None
            or row.confidence is not None
        ):
            return False
    elif row.usage.requests != 1:
        return False
    elif backend.candidate == Candidate.JEV:
        if (
            row.choice is None
            or row.probabilities is None
            or row.rationale_code is not None
            or row.verdict != JEV_VERDICTS[row.choice]
        ):
            return False
    elif (
        row.rationale_code is None or row.confidence is None or row.choice is not None or row.probabilities is not None
    ):
        return False
    answer = Answer.model_validate({key: getattr(row, key) for key in Answer.model_fields})
    return row == rescore(_model_row(base, answer, backend.model_id, row.latency_ms), selected)


def _complete_calibration(rows: Rows, backend: Backend | None) -> bool:
    if backend is None:
        return True
    if any(row.fallback_reason in STOP_REASONS for _, row in rows):
        return False
    eligible = [row for _, row in rows if row.deterministic_checks == (Check.CLEAR,)]
    answered = sum(row.model_version is not None and not row.used_fallback for row in eligible)
    return bool(eligible) and answered / len(eligible) >= MIN_CALIBRATION_ANSWER_RATE


def _reuse(
    raw: bytes, calibration: Dataset, identity: Report, backend: Backend | None, configuration: str | None
) -> Rows:
    value = json.loads(raw)
    if not isinstance(value, dict) or any(
        value.get(key) != item for key, item in {**identity, "phase": "calibration_only"}.items()
    ):
        raise ValueError("calibration report does not match this evaluation")  # noqa: TRY003
    records = TypeAdapter(tuple[Assessment, ...]).validate_json(json.dumps(value["cases"]["calibration"]))
    if len(records) != len(calibration.cases):
        raise ValueError("incomplete calibration report")  # noqa: TRY003
    rows = tuple(zip(calibration.cases, records, strict=True))
    if not _complete_calibration(rows, backend):
        raise ValueError("incomplete calibration report")  # noqa: TRY003
    selected = select_configuration(calibration_grid(rows, Candidate(identity["candidate"])))
    for case, row in rows:
        if not _valid_measurement(row, assess_deterministic(case), backend, selected):
            raise ValueError("invalid calibration measurement")  # noqa: TRY003
    if configuration is not None and configuration != selected:
        raise ValueError("configuration must match calibration winner")  # noqa: TRY003
    if value.get("selected_configuration") != selected:
        raise ValueError("calibration selection mismatch")  # noqa: TRY003
    return rows


async def run_evaluation(
    calibration: Path,
    held_out: Path,
    *,
    backend: Backend | None = None,
    calibration_only: bool = False,
    calibration_report: Path | None = None,
    configuration: str | None = None,
    checkpoint: Path,
) -> Report:
    train, train_hash = load_dataset(calibration)
    test, test_hash = load_dataset(held_out)
    validate_split_pair(train, test)
    candidate = backend.candidate if backend else Candidate.DETERMINISTIC
    identity = _identity(backend, train.dataset_id, {"calibration": train_hash, "held_out": test_hash})
    commit = (
        await asyncio.to_thread(
            subprocess.check_output, ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, text=True
        )
    ).strip()
    cached = await asyncio.to_thread(calibration_report.read_bytes) if calibration_report else None
    rows = _reuse(cached, train, identity, backend, configuration) if cached is not None else None
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint.open("x", encoding="utf-8") as stream:
        if rows is None:
            rows = await evaluate_dataset(train, backend, checkpoint=stream)
        grid = calibration_grid(rows, candidate)
        selected = select_configuration(grid) if _complete_calibration(rows, backend) else None
        if cached is None and configuration is not None and selected is not None and selected != configuration:
            raise ValueError("configuration must match calibration winner")  # noqa: TRY003
        if selected:
            rows = tuple((case, rescore(row, selected)) for case, row in rows)
        result: Report = {
            **identity,
            "code_commit": commit,
            "phase": "calibration_only",
            "calibration_report_sha256": sha256(cached).hexdigest() if cached else None,
            "selected_configuration": selected,
            "calibration_grid": grid,
            "calibration": breakdown(rows),
            "cases": {"calibration": [row.model_dump(mode="json") for _, row in rows]},
            "adoption_decision": "not_assessed",
            "decision_reasons": ["incomplete calibration" if selected is None else "calibration only"],
        }
        if not calibration_only and selected is not None:
            measured = await evaluate_dataset(test, backend, configuration=selected, checkpoint=stream)
            result.update(held_out_report(measured, candidate))
            result["phase"] = "held_out_evaluation"
            result["cases"]["held_out"] = [row.model_dump(mode="json") for _, row in measured]
    result["completed_at_utc"] = datetime.now(UTC).isoformat()
    return result

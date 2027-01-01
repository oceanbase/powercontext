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

"""Offline reporting accepts the native prepare output without live initialization."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from dataclasses import replace

import pytest

from powercontext_eval_evidence_admission.manifests import EvaluationError, read_json
from powercontext_eval_evidence_admission.v18 import core, workflow


def test_offline_report_after_native_preparation_without_live_initialization(tmp_path, monkeypatch):
    suite = core.suite_for("synthetic-v1")
    small = replace(
        suite,
        cases=tuple(c for c in suite.cases if c.case_id == "small-complete"),
        experiment=suite.experiment.model_copy(update={"budgets": (8192,), "repetitions": 1}),
    )
    # Reduce only the fixture matrix, retaining native Source/SQLite/Pipeline preparation.
    # The frozen 972-row reliability requirement still rejects this incomplete matrix for live use.
    monkeypatch.setattr(core, "DATASETS", ("synthetic-v1",))
    monkeypatch.setattr(core, "suite_for", lambda _dataset: small)
    session = tmp_path / "session"
    expected = asyncio.run(core.prepare(session))
    original = (session / "state.json").read_bytes()
    assert "preparation_hash" not in read_json(session / "state.json")
    output = tmp_path / "offline-summary.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "powercontext_eval_evidence_admission.v18",
            "offline-report",
            "--session",
            str(session),
            "--output",
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == read_json(output) == expected
    assert expected["rows"] == 3 and not expected["generation_performed"]
    assert not expected["reliability_passed"]
    with pytest.raises(EvaluationError, match="preparation_identity_or_reliability_changed"):
        workflow.load(session, committed=False)
    assert expected["decision"] == "insufficient_evidence"
    assert (session / "state.json").read_bytes() == original
    assert not (session / "preflight.json").exists() and not (session / "audit").exists()

    preparation = read_json(session / "preparation.json")
    preparation["identity_hash"] = "0" * 64
    core.dump(session / "preparation.json", preparation)
    rejected = tmp_path / "rejected.json"
    changed = subprocess.run(
        [
            sys.executable,
            "-m",
            "powercontext_eval_evidence_admission.v18",
            "offline-report",
            "--session",
            str(session),
            "--output",
            str(rejected),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert changed.returncode == 2
    assert json.loads(changed.stdout) == {"error": "v18_preparation_identity_or_reliability_changed"}
    assert not rejected.exists() and (session / "state.json").read_bytes() == original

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

"""Reporting must fail closed on interrupted or mismatched live evidence."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from evaluation.memory.topic_evidence.baseline import BASE, baseline_prompts
from evaluation.memory.topic_evidence.report import current_prompts, fingerprint, main, summarize


def save(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def lines(path: Path, values: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(v, ensure_ascii=False) + "\n" for v in values), encoding="utf-8")


@pytest.fixture
def evidence(tmp_path: Path) -> Path:
    save(tmp_path / "cases.json", {"cases": [{"id": "constraint-zh", "kind": "constraint", "text": "禁止发布。"}]})
    for arm in ("baseline", "updated"):
        save(tmp_path / arm / "prompts.json", baseline_prompts() if arm == "baseline" else current_prompts())
        save(
            tmp_path / arm / "manifest.json",
            {
                "trials": 3,
                "controls": {"model": "synthetic"},
                "max_requests": 2,
                "timeout_seconds": 90,
                "concurrency": 2,
                "base_commit": BASE,
                "cases_sha256": fingerprint(tmp_path / "cases.json"),
                "prompts_sha256": fingerprint(tmp_path / arm / "prompts.json"),
            },
        )
        lines(
            tmp_path / arm / "observations.jsonl",
            [
                {
                    "case_id": "constraint-zh",
                    "trial": t,
                    "status": "ok",
                    "cursor": 1,
                    "topics": [{"title": "限制", "summary": "禁止发布。", "detail": "禁止发布。"}],
                    "calls": [],
                }
                for t in range(3)
            ],
        )
    save(
        tmp_path / "reviews/manifest.json",
        {
            "cases_sha256": fingerprint(tmp_path / "cases.json"),
            "observations_sha256": {
                arm: fingerprint(tmp_path / arm / "observations.jsonl") for arm in ("baseline", "updated")
            },
        },
    )
    lines(
        tmp_path / "reviews/observations.jsonl",
        [
            {
                "case_id": "constraint-zh",
                "trial": t,
                "status": "ok",
                "mapping": {"x": "baseline", "y": "updated"},
                "findings": {
                    "x": {
                        "missing_evidence_commentary": "No results recorded",
                        "lost_concepts": [],
                        "unsupported_claims": [],
                    },
                    "y": {"missing_evidence_commentary": "", "lost_concepts": [], "unsupported_claims": []},
                },
            }
            for t in range(3)
        ],
    )
    return tmp_path


def test_complete_paired_evidence_can_be_reported(evidence: Path) -> None:
    result = summarize(evidence)
    assert result["evidence_valid"] and result["measured_acceptance"]
    assert result["arms"]["updated"]["windows"] == 3


@pytest.mark.parametrize(
    "damage",
    [
        "missing-window",
        "failed-window",
        "duplicate-review",
        "missing-review",
        "changed-model",
        "stale-review",
        "malformed-review",
    ],
)
def test_incomplete_evidence_replaces_previous_green_summary(evidence: Path, monkeypatch, damage: str) -> None:
    path = evidence / (
        "updated/observations.jsonl"
        if damage in {"missing-window", "failed-window", "stale-review"}
        else "reviews/observations.jsonl"
    )
    rows = [json.loads(s) for s in path.read_text().splitlines()]
    if damage in {"missing-window", "missing-review"}:
        rows.pop()
    elif damage == "failed-window":
        rows[0]["status"] = "failed"
    elif damage == "duplicate-review":
        rows.append(rows[0])
    elif damage == "stale-review":
        rows[0]["topics"][0]["detail"] = "different output"
    elif damage == "malformed-review":
        del rows[0]["findings"]["y"]["lost_concepts"]
    else:
        manifest_path = evidence / "updated/manifest.json"
        m = json.loads(manifest_path.read_text())
        m["controls"]["model"] = "different-model"
        save(manifest_path, m)
    lines(path, rows)
    save(evidence / "summary.json", {"evidence_valid": True, "measured_acceptance": True})
    monkeypatch.setattr(sys, "argv", ["report", str(evidence)])
    with pytest.raises(SystemExit, match="Evidence validation failed"):
        main()
    result = json.loads((evidence / "summary.json").read_text())
    assert result["evidence_valid"] is False
    assert result["measured_acceptance"] is False


def test_stale_adjudication_cannot_override_new_outputs(evidence: Path, monkeypatch) -> None:
    save(evidence / "adjudication.json", {"reviews_sha256": "wrong-hash", "observations_sha256": {}, "entries": []})
    monkeypatch.setattr(sys, "argv", ["report", str(evidence)])
    with pytest.raises(SystemExit, match="stale-adjudication"):
        main()
    assert json.loads((evidence / "summary.json").read_text())["measured_acceptance"] is False


def test_changed_current_prompt_invalidates_saved_acceptance(evidence: Path, monkeypatch) -> None:
    import evaluation.memory.topic_evidence.report as report

    # An ordinary code change after a run must not reuse its saved green result.
    monkeypatch.setattr(report, "current_prompts", lambda: {"probe": {"instructions": "new current guidance"}})
    monkeypatch.setattr(sys, "argv", ["report", str(evidence)])
    with pytest.raises(SystemExit, match="current-code-prompt-mismatch"):
        main()
    assert json.loads((evidence / "summary.json").read_text())["measured_acceptance"] is False


@pytest.mark.parametrize("damage", ["unknown-case", "wrong-value-type", "empty-quote", "unknown-field"])
def test_invalid_adjudication_cannot_preserve_green_summary(evidence: Path, monkeypatch, damage: str) -> None:
    entry = {
        "case_id": "constraint-zh",
        "trial": 0,
        "arm": "baseline",
        "field": "missing_evidence_commentary",
        "original": "No results recorded",
        "value": "",
        "source_quote": "禁止发布。",
        "output_quote": "禁止发布。",
        "reason": "The output contains the prohibition only.",
    }
    if damage == "unknown-case":
        entry["case_id"] = "nonexistent-case"
    elif damage == "wrong-value-type":
        entry["value"] = []
    elif damage == "empty-quote":
        entry["output_quote"] = ""
    else:
        entry["field"] = "waive-acceptance"
    save(
        evidence / "adjudication.json",
        {
            "reviews_sha256": fingerprint(evidence / "reviews/observations.jsonl"),
            "observations_sha256": {
                a: fingerprint(evidence / a / "observations.jsonl") for a in ("baseline", "updated")
            },
            "entries": [entry],
        },
    )
    save(evidence / "summary.json", {"measured_acceptance": True})
    monkeypatch.setattr(sys, "argv", ["report", str(evidence)])
    with pytest.raises(SystemExit, match="Evidence validation failed"):
        main()
    assert json.loads((evidence / "summary.json").read_text())["measured_acceptance"] is False


@pytest.mark.parametrize("replacement", ["updated-files", *baseline_prompts()])
def test_wrong_baseline_is_rejected_even_with_matching_hashes(evidence: Path, monkeypatch, replacement: str) -> None:
    if replacement == "updated-files":
        for name in ("prompts.json", "manifest.json"):
            shutil.copyfile(evidence / "updated" / name, evidence / "baseline" / name)
    else:
        path = evidence / "baseline/prompts.json"
        prompts = json.loads(path.read_text(encoding="utf-8"))
        # Keep the v3 identity and update the self-declared checksum, as a mixed run could do.
        prompts[replacement]["instructions"] += " Different instructions."
        assert prompts[replacement]["version"].endswith(".v3")
        save(path, prompts)
        manifest_path = evidence / "baseline/manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["prompts_sha256"] = fingerprint(path)
        save(manifest_path, manifest)
    unchanged = {
        str(p): p.read_bytes()
        for folder in ("baseline", "updated", "reviews")
        for p in (evidence / folder).glob("observations.jsonl")
    }
    save(evidence / "summary.json", {"evidence_valid": True, "measured_acceptance": True})
    monkeypatch.setattr(sys, "argv", ["report", str(evidence)])
    with pytest.raises(SystemExit, match="pinned-baseline-prompt-mismatch"):
        main()
    result = json.loads((evidence / "summary.json").read_text(encoding="utf-8"))
    assert result["evidence_valid"] is False
    assert result["measured_acceptance"] is False
    assert all(Path(path).read_bytes() == data for path, data in unchanged.items())

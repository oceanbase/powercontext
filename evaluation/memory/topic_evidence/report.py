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

"""Validate complete paired evidence before reporting acceptance; never call a provider."""

from __future__ import annotations

import argparse
import json
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from evaluation.memory.topic_evidence.baseline import BASE, baseline_prompts
from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions


def read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def fingerprint(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


class EvidenceError(ValueError):
    """An incomplete or mismatched evaluation cannot establish acceptance."""


def current_prompts() -> dict[str, Any]:
    return {
        d.key.split(".")[1]: {"version": d.builtin_version, "instructions": d.default_instructions}
        for d in builtin_prompt_definitions()
        if d.key.startswith("topic_memory.")
    }


class AdjudicationEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    case_id: str
    trial: int
    arm: Literal["baseline", "updated"]
    field: Literal["missing_evidence_commentary", "lost_concepts", "unsupported_claims"]
    original: str | list[str]
    value: str | list[str]
    source_quote: str = Field(min_length=1)
    output_quote: str = Field(min_length=1)
    reason: str = Field(min_length=1)


def validate_arm(root: Path, arm: str, case_ids: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = json.loads((root / arm / "manifest.json").read_text(encoding="utf-8"))
    if manifest["cases_sha256"] != fingerprint(root / "cases.json") or manifest["prompts_sha256"] != fingerprint(
        root / arm / "prompts.json"
    ):
        raise EvidenceError("hash-mismatch")
    observations = read_rows(root / arm / "observations.jsonl")
    keys = [(r["case_id"], r["trial"]) for r in observations]
    expected = {(c, t) for c in case_ids for t in range(manifest["trials"])}
    if manifest["trials"] < 3 or len(set(keys)) != len(keys) or set(keys) != expected:
        raise EvidenceError("incomplete-or-duplicate-observations")
    if any(r["status"] != "ok" or r.get("cursor") != 1 or not isinstance(r.get("topics"), list) for r in observations):
        raise EvidenceError("failed-or-incomplete-processing")
    return manifest, observations


def validate_run(root: Path, *, require_reviews: bool = True) -> dict[str, list[dict[str, Any]]]:
    cases = json.loads((root / "cases.json").read_text(encoding="utf-8"))["cases"]
    ids = {c["id"] for c in cases}
    if len(ids) != len(cases):
        raise EvidenceError("duplicate-cases")
    manifests, arms = {}, {}
    for arm in ("baseline", "updated"):
        manifests[arm], arms[arm] = validate_arm(root, arm, ids)
    reference = json.loads((root / "baseline/prompts.json").read_text(encoding="utf-8"))
    if reference != baseline_prompts() or manifests["baseline"]["base_commit"] != BASE:
        raise EvidenceError("pinned-baseline-prompt-mismatch")
    saved = json.loads((root / "updated/prompts.json").read_text(encoding="utf-8"))
    if saved != current_prompts():
        raise EvidenceError("current-code-prompt-mismatch")
    controls = ("controls", "trials", "max_requests", "timeout_seconds", "concurrency", "base_commit")
    if any(manifests["baseline"][k] != manifests["updated"][k] for k in controls):
        raise EvidenceError("unpaired-controls")
    if require_reviews:
        validate_reviews(root, arms)
    return arms


def validate_reviews(root: Path, arms: dict[str, list[dict[str, Any]]]) -> None:
    manifest = json.loads((root / "reviews/manifest.json").read_text(encoding="utf-8"))
    for arm in arms:
        if manifest["observations_sha256"][arm] != fingerprint(root / arm / "observations.jsonl"):
            raise EvidenceError("stale-review")
    if manifest["cases_sha256"] != fingerprint(root / "cases.json"):
        raise EvidenceError("stale-review-cases")
    reviews = read_rows(root / "reviews/observations.jsonl")
    keys = [(r["case_id"], r["trial"]) for r in reviews]
    expected = {(r["case_id"], r["trial"]) for r in arms["baseline"]}
    if len(set(keys)) != len(keys) or set(keys) != expected:
        raise EvidenceError("incomplete-or-duplicate-reviews")
    for row in reviews:
        if row.get("status") != "ok" or row["mapping"] not in (
            {"x": "baseline", "y": "updated"},
            {"x": "updated", "y": "baseline"},
        ):
            raise EvidenceError("invalid-review")
        for slot in ("x", "y"):
            finding = row["findings"][slot]
            if not isinstance(finding["missing_evidence_commentary"], str) or any(
                not isinstance(finding[k], list) or any(not isinstance(v, str) for v in finding[k])
                for k in ("lost_concepts", "unsupported_claims")
            ):
                raise EvidenceError("invalid-findings")


def adjudicated_reviews(root: Path) -> list[dict[str, Any]]:
    reviews = read_rows(root / "reviews/observations.jsonl")
    path = root / "adjudication.json"
    if not path.exists():
        return reviews
    audit = json.loads(path.read_text(encoding="utf-8"))
    if audit["reviews_sha256"] != fingerprint(root / "reviews/observations.jsonl") or any(
        audit["observations_sha256"][a] != fingerprint(root / a / "observations.jsonl") for a in ("baseline", "updated")
    ):
        raise EvidenceError("stale-adjudication")
    cases = {c["id"]: c for c in json.loads((root / "cases.json").read_text(encoding="utf-8"))["cases"]}
    observations = {
        a: {(r["case_id"], r["trial"]): r for r in read_rows(root / a / "observations.jsonl")}
        for a in ("baseline", "updated")
    }
    by_key = {(r["case_id"], r["trial"]): r for r in reviews}
    seen = set()
    for raw in audit["entries"]:
        item = AdjudicationEntry.model_validate(raw).model_dump()
        key = (item["case_id"], item["trial"], item["arm"], item["field"])
        expects_text = item["field"] == "missing_evidence_commentary"
        if (
            key in seen
            or isinstance(item["value"], str) != expects_text
            or isinstance(item["original"], str) != expects_text
        ):
            raise EvidenceError("invalid-adjudication-field")
        seen.add(key)
        row = by_key[item["case_id"], item["trial"]]
        slot = {arm: name for name, arm in row["mapping"].items()}[item["arm"]]
        output = "\n".join(
            v for t in observations[item["arm"]][item["case_id"], item["trial"]]["topics"] for v in t.values()
        )
        if (
            row["findings"][slot][item["field"]] != item["original"]
            or item["source_quote"] not in cases[item["case_id"]]["text"]
            or item["output_quote"] not in output
            or not all(item[k].strip() for k in ("source_quote", "output_quote", "reason"))
        ):
            raise EvidenceError("unverifiable-adjudication")
        row["findings"][slot][item["field"]] = item["value"]
    return reviews


def summarize(root: Path) -> dict[str, Any]:
    arms = validate_run(root)
    totals: dict[str, Any] = {}
    for arm, rows in arms.items():
        bodies = [json.dumps(t, ensure_ascii=False, separators=(",", ":")) for row in rows for t in row["topics"]]
        calls = [c for row in rows for c in row["calls"]]
        totals[arm] = {
            "windows": len(rows),
            "topics": len(bodies),
            "body_bytes": sum(len(t.encode()) for t in bodies),
            "requests": sum(c["usage"]["requests"] for c in calls),
            "input_tokens": sum(c["usage"]["input_tokens"] or 0 for c in calls),
            "output_tokens": sum(c["usage"]["output_tokens"] or 0 for c in calls),
            "incomplete_usage_calls": sum(
                c["usage"].get("incomplete", False)
                or c["usage"]["input_tokens"] is None
                or c["usage"]["output_tokens"] is None
                for c in calls
            ),
        }
    fields = ("missing_evidence_commentary", "lost_concepts", "unsupported_claims")
    findings = {a: dict.fromkeys(fields, 0) for a in arms}
    newly_lost = []
    for row in adjudicated_reviews(root):
        pair = {row["mapping"][slot]: row["findings"][slot] for slot in ("x", "y")}
        for arm in arms:
            for field in fields:
                findings[arm][field] += bool(pair[arm][field])
        for concept in sorted(set(pair["updated"]["lost_concepts"]) - set(pair["baseline"]["lost_concepts"])):
            newly_lost.append({"case_id": row["case_id"], "trial": row["trial"], "concept": concept})
    requests = {
        c["id"]
        for c in json.loads((root / "cases.json").read_text(encoding="utf-8"))["cases"]
        if c["kind"] == "requests"
    }
    pure_requests_empty = all(not r["topics"] for r in arms["updated"] if r["case_id"] in requests)
    passed = (
        findings["updated"]["missing_evidence_commentary"] < findings["baseline"]["missing_evidence_commentary"]
        and not newly_lost
        and findings["updated"]["lost_concepts"] == 0
        and findings["updated"]["unsupported_claims"] == 0
        and pure_requests_empty
    )
    return {
        "evidence_valid": True,
        "measured_acceptance": passed,
        "arms": totals,
        "semantic_review": findings,
        "raw_semantic_review": {
            arm: {
                field: sum(
                    bool(r["findings"][slot][field])
                    for r in read_rows(root / "reviews/observations.jsonl")
                    for slot in r["mapping"]
                    if r["mapping"][slot] == arm
                )
                for field in fields
            }
            for arm in arms
        },
        "adjudication_applied": (root / "adjudication.json").exists(),
        "newly_lost_concepts": newly_lost,
        "pure_requests_empty": pure_requests_empty,
        "limitation": "Model-assisted judgment requires inspection; finite synthetic windows are not universal acceptance.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root
    try:
        summary = summarize(root)
    except (ValueError, KeyError, OSError, TypeError) as error:
        (root / "summary.json").write_text(
            json.dumps(
                {"evidence_valid": False, "measured_acceptance": False, "error": str(error)},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        raise SystemExit("Evidence validation failed: " + str(error)) from error
    (root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not summary["measured_acceptance"]:
        raise SystemExit("measured-acceptance-not-met")


if __name__ == "__main__":
    main()

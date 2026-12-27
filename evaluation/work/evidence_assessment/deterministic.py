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

"""Resolve structural gaps without reading human labels or interpreting prose."""

from __future__ import annotations

from .assessment import Assessment, Check
from .dataset import AssessmentVerdict, Case, EvidenceRef


def assess_deterministic(case: Case) -> Assessment:
    checks: set[Check] = set()
    if not case.evidence:
        checks.add(Check.MISSING)
    for item in case.evidence:
        if item.availability != "available" or not item.text.strip():
            checks.add(Check.MISSING)
            continue
        if item.truncated:
            checks.add(Check.TRUNCATED)
        if item.target_revision != item.revision:
            checks.add(Check.REVISION)
        if item.target_attempt != item.attempt:
            checks.add(Check.ATTEMPT)

    if checks:
        verdict = AssessmentVerdict.UNKNOWN
    elif case.asserts_pass and any(
        item.exit_code not in (None, 0) or item.check_status in {"failed", "timed_out", "cancelled"}
        for item in case.evidence
    ):
        checks.add(Check.FAILED)
        verdict = AssessmentVerdict.CONTRADICTS
    elif case.asserts_pass and any(
        item.check_status in {"skipped", "unavailable", "unknown"} for item in case.evidence
    ):
        checks.add(Check.INCOMPLETE)
        verdict = AssessmentVerdict.INSUFFICIENT_TO_JUDGE
    else:
        verdict = AssessmentVerdict.SUPPORTS
    return Assessment(
        claim_id=case.case_id,
        claim_kind=case.claim_kind,
        basis=case.basis,
        evidence_refs=tuple(
            EvidenceRef.model_validate(item.model_dump(include=set(EvidenceRef.model_fields))) for item in case.evidence
        ),
        deterministic_checks=tuple(sorted(checks)) or (Check.CLEAR,),
        advisory_flag=bool(checks),
        verdict=verdict,
        coverage="unadjudicated" if verdict == AssessmentVerdict.UNKNOWN else "adjudicated",
    )

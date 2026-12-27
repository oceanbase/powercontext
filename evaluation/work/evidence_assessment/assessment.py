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

"""Bounded evidence decisions, independent of any writable Work object."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field

from powercontext.builtin.runtime.decision_model import DecisionOutcome
from powercontext.builtin.work.models import WorkClaimBasis

from .dataset import AssessmentVerdict, ClaimKind, EvidenceRef, FrozenRecord, Identifier

POLICY_VERSION = "work.evidence.v1"
Probability = Annotated[float, Field(ge=0, le=1)]
ModelId = Annotated[str, Field(max_length=192, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$")]
Rationale = Literal["direct", "conflict", "unrelated", "partial", "uncertain"]
Failure = Literal[
    "backend_timeout",
    "credential_rejected",
    "insufficient_credit",
    "rate_limited",
    "backend_unavailable",
    "invalid_backend_output",
    "backend_input_rejected",
]


class Candidate(StrEnum):
    DETERMINISTIC = "deterministic"
    JEV = "deterministic_plus_jev"
    LLM = "deterministic_plus_llm_judge"


class Check(StrEnum):
    MISSING = "missing_evidence"
    TRUNCATED = "truncated_evidence"
    REVISION = "revision_mismatch"
    ATTEMPT = "attempt_mismatch"
    FAILED = "failed_check"
    INCOMPLETE = "incomplete_check"
    CLEAR = "no_deterministic_gap"


class Probabilities(FrozenRecord):
    yes: Probability
    no: Probability
    abstain: Probability


class Usage(FrozenRecord):
    requests: int = Field(default=0, ge=0, le=1)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)


class Answer(FrozenRecord):
    verdict: AssessmentVerdict
    confidence: Probability | None = None
    probabilities: Probabilities | None = None
    choice: DecisionOutcome | None = None
    rationale_code: Rationale | None = None
    fallback_reason: Failure | None = None
    usage: Usage = Usage()


class Assessment(Answer):
    claim_id: Identifier
    claim_kind: ClaimKind
    basis: WorkClaimBasis | None
    evidence_refs: tuple[EvidenceRef, ...] = Field(max_length=8)
    model_version: ModelId | None = None
    policy_version: str = POLICY_VERSION
    deterministic_checks: tuple[Check, ...] = Field(min_length=1, max_length=6)
    advisory_flag: bool
    coverage: Literal["adjudicated", "unadjudicated"]
    status: Literal["evaluated", "not_attempted"] = "evaluated"
    used_fallback: bool = False
    latency_ms: float | None = Field(default=None, ge=0)


# Order is the last tie-breaker after error rates.
JEV_GRID = {
    f"flag_on={direction};threshold={threshold if threshold is not None else 'none'}": (direction, threshold)
    for threshold in (0.9, 0.7, 0.5, None)
    for direction in ("no_only", "no_or_abstain")
}


def rescore(row: Assessment, configuration: str) -> Assessment:
    if row.choice is None:
        return row
    direction, threshold = JEV_GRID[configuration]
    negative = row.choice == DecisionOutcome.NO or (
        direction == "no_or_abstain" and row.choice == DecisionOutcome.ABSTAIN
    )
    confident = threshold is None or (row.confidence is not None and row.confidence >= threshold)
    return row.model_copy(update={"advisory_flag": negative and confident})

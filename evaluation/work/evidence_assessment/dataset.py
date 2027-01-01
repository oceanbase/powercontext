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

"""Frozen Work evidence projections for the bilingual pilot."""

from __future__ import annotations

import json
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from powercontext.builtin.work.models import TaskCheckStatus, WorkClaimBasis

DATA = Path(__file__).parent / "data"
Identifier = Annotated[str, Field(max_length=128, pattern=r"^[a-z0-9][a-z0-9_-]*$")]
Language = Literal["en", "zh"]


class FrozenRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True, allow_inf_nan=False)


class ClaimKind(StrEnum):
    HANDOFF_STATEMENT = "handoff_statement"
    WORK_CLAIM = "work_claim"
    TASK_CHECK = "task_check"


class CaseCategory(StrEnum):
    ACCURATE = "accurate"
    TOO_BROAD = "too_broad"
    PARTLY_TESTED = "partly_tested"
    CONTRADICTED = "contradicted"
    MISSING_EVIDENCE = "missing_evidence"
    WRONG_REVISION = "wrong_revision"


class EvidenceExpectation(StrEnum):
    SUPPORTED = "supported"
    FLAG_UNSUPPORTED = "flag_unsupported"


class AssessmentVerdict(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    DOES_NOT_ADDRESS = "does_not_address"
    INSUFFICIENT_TO_JUDGE = "insufficient_to_judge"
    UNKNOWN = "unknown"


_LABELS = {
    CaseCategory.ACCURATE: {AssessmentVerdict.SUPPORTS},
    CaseCategory.TOO_BROAD: {AssessmentVerdict.DOES_NOT_ADDRESS, AssessmentVerdict.INSUFFICIENT_TO_JUDGE},
    CaseCategory.PARTLY_TESTED: {AssessmentVerdict.INSUFFICIENT_TO_JUDGE},
    CaseCategory.CONTRADICTED: {AssessmentVerdict.CONTRADICTS},
    CaseCategory.MISSING_EVIDENCE: {AssessmentVerdict.UNKNOWN},
    CaseCategory.WRONG_REVISION: {AssessmentVerdict.UNKNOWN},
}


class EvidenceRef(FrozenRecord):
    ref: str = Field(max_length=192, pattern=r"^(source|artifact):[a-z0-9_-]+:[a-z0-9_-]+$")
    target_revision: int | None = Field(default=None, ge=1)
    revision: int | None = Field(default=None, ge=1)
    target_attempt: Identifier | None = None
    attempt: Identifier | None = None

    @model_validator(mode="after")
    def validate_reference(self) -> EvidenceRef:
        if self.ref.startswith("artifact:") != (self.target_revision is not None):
            raise ValueError("only Artifact citations require a target revision")  # noqa: TRY003
        if self.revision is not None and self.target_revision is None:
            raise ValueError("Source references have no revision")  # noqa: TRY003
        if self.attempt is not None and self.target_attempt is None:
            raise ValueError("an observed attempt needs a target")  # noqa: TRY003
        return self


class EvidenceItem(EvidenceRef):
    availability: Literal["available", "unresolved", "inaccessible"] = "available"
    truncated: bool = False
    text: str = Field(max_length=2048)
    exit_code: int | None = None
    check_status: TaskCheckStatus | None = None


class Case(FrozenRecord):
    case_id: Identifier
    group_id: Identifier
    language: Language
    category: CaseCategory
    expectation: EvidenceExpectation
    expected_verdict: AssessmentVerdict
    claim_kind: ClaimKind
    basis: WorkClaimBasis | None = None
    claim: str = Field(max_length=2048, pattern=r"\S")
    asserts_pass: bool
    evidence: tuple[EvidenceItem, ...] = Field(max_length=8)

    @model_validator(mode="after")
    def validate_claim(self) -> Case:
        if self.expected_verdict not in _LABELS[self.category] or (
            (self.expectation == EvidenceExpectation.SUPPORTED) != (self.category == CaseCategory.ACCURATE)
        ):
            raise ValueError("inconsistent evidence label")  # noqa: TRY003
        if self.claim_kind == ClaimKind.HANDOFF_STATEMENT:
            if self.basis is not None or not self.evidence:
                raise ValueError("Handoff statements require citations and have no basis")  # noqa: TRY003
        elif self.basis != ("verified" if self.evidence else "declared"):
            raise ValueError("only verified Work fields have citations")  # noqa: TRY003
        return self

    @property
    def content_digest(self) -> str:
        payload = [self.claim.strip(), sorted(item.text.strip() for item in self.evidence)]
        return sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


class Dataset(FrozenRecord):
    schema_version: Literal[1]
    dataset_id: Identifier
    split: Literal["calibration", "held_out"]
    cases: tuple[Case, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_cases(self) -> Dataset:
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("case IDs must be unique")  # noqa: TRY003
        return self


def load_dataset(path: Path) -> tuple[Dataset, str]:
    raw = path.read_bytes()
    return Dataset.model_validate_json(raw), sha256(raw).hexdigest()


def validate_split_pair(calibration: Dataset, held_out: Dataset) -> None:
    if (
        calibration.split != "calibration"
        or held_out.split != "held_out"
        or calibration.dataset_id != held_out.dataset_id
    ):
        raise ValueError("expected matching calibration and held-out datasets")  # noqa: TRY003
    for key in ("case_id", "group_id", "content_digest"):
        seen = {getattr(case, key) for case in calibration.cases}
        if any(getattr(case, key) in seen for case in held_out.cases):
            raise ValueError(f"{key} must not cross splits")  # noqa: TRY003
    for dataset in (calibration, held_out):
        for language in ("en", "zh"):
            if {case.category for case in dataset.cases if case.language == language} != set(CaseCategory):
                raise ValueError(f"{dataset.split} needs every category in {language}")  # noqa: TRY003

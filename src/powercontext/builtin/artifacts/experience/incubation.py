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

"""Model-backed incubation of reviewed Experience candidates."""

from __future__ import annotations

from typing import Protocol, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from powercontext.builtin.artifacts.experience.models import ExperienceContent
from powercontext.builtin.artifacts.generation import require_candidate_citations
from powercontext.builtin.inference import (
    GenerationResult,
    InferenceBudgetExceededError,
    InvalidInferenceOutputError,
    StructuredGenerator,
)
from powercontext.builtin.inference.budget import hard_limit_decision
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
)
from powercontext.builtin.source_window import SourceWindowBudget
from powercontext.builtin.sources import CONTENT_SOURCE_NAME, ContentSource
from powercontext.sources import Source, SourceRef

TASK_OUTCOME_SOURCE_KIND = "task-outcome"
EXPERIENCE_INCUBATION_CURSOR_NAME = "experience-incubation"
EXPERIENCE_INCUBATION_WINDOW_LIMIT = 32
MAX_EXPERIENCE_INCUBATION_SOURCES = 100
MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS = 64_000
MAX_EXPERIENCE_CANDIDATE_EVIDENCE = 32
EXPERIENCE_INCUBATION_REASON = "Incubated from bounded task-outcome evidence by the configured Experience pipeline."


class ExperienceIncubationEvidence(BaseModel):
    """One bounded Task Outcome exposed to the Experience generator."""

    evidence_id: str
    content: str = Field(min_length=1, max_length=MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS)


class ExperienceIncubationInput(BaseModel):
    """A bounded Source window containing only eligible Task Outcomes."""

    evidence: tuple[ExperienceIncubationEvidence, ...] = Field(
        min_length=1,
        max_length=MAX_EXPERIENCE_INCUBATION_SOURCES,
    )

    def check_citations(self, output: ExperienceIncubationOutput) -> None:
        """Keep ambiguous omissions within the existing structured-output correction budget."""
        if output.has_unexpected_fields():
            # Reject misplaced citations locally after generation, without asking for a correction.
            return
        if len(self.evidence) != 1 and any(not candidate.evidence_ids for candidate in output.candidates):
            raise InvalidInferenceOutputError(
                "experience-incubate", "each candidate must cite evidence_ids when multiple Task Outcomes are supplied"
            )


class ExperienceIncubationCandidate(BaseModel):
    """One schema-valid Experience proposal citing operation-local evidence."""

    # Preserve unexpected fields until the pipeline can distinguish a misplaced citation from an omission.
    model_config = ConfigDict(extra="allow", json_schema_extra=require_candidate_citations)

    proposal: ExperienceContent
    evidence_ids: tuple[str, ...] = Field(default_factory=tuple, max_length=MAX_EXPERIENCE_CANDIDATE_EVIDENCE)


class ExperienceIncubationOutput(BaseModel):
    """Schema-bound generator output; an empty tuple is a valid no-op."""

    model_config = ConfigDict(extra="allow", json_schema_extra={"additionalProperties": False})

    candidates: tuple[ExperienceIncubationCandidate, ...] = ()

    def has_unexpected_fields(self) -> bool:
        return bool(self.model_extra) or any(candidate.model_extra for candidate in self.candidates)


class ExperienceCandidateInput(BaseModel):
    """One validated Candidate write ready for the Review Inbox."""

    proposal: ExperienceContent
    sources: tuple[SourceRef, ...] = Field(min_length=1, max_length=MAX_EXPERIENCE_CANDIDATE_EVIDENCE)
    reason: str = EXPERIENCE_INCUBATION_REASON


class ExperienceCandidatePipeline(Protocol):
    """Turn a bounded Source window into zero or more reviewed writes."""

    async def incubate(self, sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
        """Return validated writes without allocating Candidate or Artifact identity."""

        ...


class LLMExperienceCandidatePipeline:
    """Map schema-valid model proposals back to exact Task Outcome Sources."""

    timeout_seconds: float | None = None

    def __init__(
        self,
        generator: StructuredGenerator[ExperienceIncubationInput, ExperienceIncubationOutput],
        *,
        window_budget: SourceWindowBudget | None = None,
    ) -> None:
        self._generator = generator
        self.window_budget = window_budget

    async def incubate(self, sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
        incubation_input, evidence, narrative_ids = _incubation_input(sources)
        if incubation_input is None:
            return ()
        result = await self._generator.generate(incubation_input)
        output = _validated_output(result)
        incubation_input.check_citations(output)
        candidates: list[ExperienceCandidateInput] = []
        seen: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
        for candidate in output.candidates:
            citations = candidate.evidence_ids or tuple(evidence)
            selected = _selected_sources(citations, evidence)
            proposal = candidate.proposal
            # A narrative can support a lesson, but has no verified check or observation for recurrence.
            if proposal.failure is not None and narrative_ids.issuperset(citations):
                proposal = proposal.model_copy(update={"failure": None})
            key = (
                proposal.model_dump_json(),
                tuple((source.source_type, source.source_id) for source in selected),
            )
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                ExperienceCandidateInput(
                    proposal=proposal,
                    sources=selected,
                )
            )
        return tuple(candidates)


def _is_task_outcome(source: Source) -> TypeGuard[ContentSource]:
    return isinstance(source, ContentSource) and source.metadata.get("kind") == TASK_OUTCOME_SOURCE_KIND


def incubation_case_limit(sources: tuple[Source, ...], budget: SourceWindowBudget | None = None) -> int:
    """Keep whole Task Outcomes and count intervening records in the Source cursor."""
    count = 0
    limit = len(sources)
    for index, source in enumerate(sources):
        if _is_task_outcome(source):
            count += 1
            if count > MAX_EXPERIENCE_INCUBATION_SOURCES or (
                budget is not None and len(source.content) > MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS
            ):
                limit = max(1, index)
                break
    if budget is None:
        return limit

    def request(size: int) -> ExperienceIncubationInput | None:
        value, _, _ = _incubation_input(sources[:size])
        return value

    return budget.fitting_prefix(limit, request)


def smaller_incubation_prefix(sources: tuple[Source, ...], error: InferenceBudgetExceededError) -> int | None:
    """Return the first excluded Source index for a confirmed pre-send rejection."""

    decision = error.decision
    if (
        error.requests_sent
        or decision.operation != "experience.incubate"
        or decision.phase not in {"selection", "initial_dispatch"}
    ):
        return None
    if decision.dimension in {"input_tokens", "context_tokens"}:
        return len(sources) // 2
    if decision.dimension == "input_bytes":
        for index, source in enumerate(sources):
            if _is_task_outcome(source) and len(source.content) > MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS:
                return index
    return None


def _incubation_input(
    sources: tuple[Source, ...],
) -> tuple[ExperienceIncubationInput | None, dict[str, SourceRef], set[str]]:
    projected: list[ExperienceIncubationEvidence] = []
    evidence: dict[str, SourceRef] = {}
    narrative_ids: set[str] = set()
    for source in sources:
        if not _is_task_outcome(source):
            continue
        evidence_id = f"source:{CONTENT_SOURCE_NAME}/{source.name}"
        if len(source.content) > MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS:
            # Keeping the whole case boundary matters more than admitting a cut-down
            # Task Outcome: truncation would let the generator reason about a case it
            # only partially received.
            raise InferenceBudgetExceededError(
                hard_limit_decision(
                    operation="experience.incubate",
                    dimension="input_bytes",
                    estimated_value=len(source.content),
                    limit_value=MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS,
                    unit="characters",
                )
            )
        projected.append(ExperienceIncubationEvidence(evidence_id=evidence_id, content=source.content))
        evidence[evidence_id] = SourceRef(source_type=CONTENT_SOURCE_NAME, source_id=source.name)
        # Keep schema-tagged, JSON-shaped and BOM-prefixed records under strict Review even if malformed.
        if "schema" not in source.metadata and not source.content.lstrip().startswith(("{", "[", "\ufeff")):
            narrative_ids.add(evidence_id)
    if not projected:
        return None, {}, set()
    try:
        return ExperienceIncubationInput(evidence=tuple(projected)), evidence, narrative_ids
    except ValidationError as error:
        raise attach_diagnostics(
            InvalidInferenceOutputError(
                "experience-incubate",
                "eligible Task Outcome evidence exceeded the bounded input contract",
            ),
            ProcessingDiagnostics(
                stage=ProcessingStage.BUSINESS_VALIDATION,
                input_item_count=len(projected),
                failure_location="experience-incubate-input",
                cause_exception_type=type(error).__name__,
            ),
        ) from error


def _validated_output(result: GenerationResult[ExperienceIncubationOutput]) -> ExperienceIncubationOutput:
    if not isinstance(result, GenerationResult):
        raise InvalidInferenceOutputError("experience-incubate", "generator returned the wrong output type")
    try:
        output = ExperienceIncubationOutput.model_validate(result.output)
    except ValidationError as error:
        raise InvalidInferenceOutputError(
            "experience-incubate",
            "generator returned an invalid output tree",
        ) from error
    if output.has_unexpected_fields():
        raise _invalid_citation(detail="unexpected output fields; cite evidence_ids only on individual candidates")
    return output


def _invalid_citation(detail: str) -> InvalidInferenceOutputError:
    return attach_diagnostics(
        InvalidInferenceOutputError("experience-incubate", detail),
        ProcessingDiagnostics(
            stage=ProcessingStage.BUSINESS_VALIDATION,
            reason=ProcessingFailureReason.INVALID_OUTPUT,
            failure_location="experience-incubate-evidence",
        ),
    )


def _selected_sources(values: tuple[str, ...], evidence: dict[str, SourceRef]) -> tuple[SourceRef, ...]:
    selected: list[SourceRef] = []
    seen: set[tuple[str, str]] = set()
    for evidence_id in values:
        try:
            source = evidence[evidence_id]
        except KeyError:
            raise _invalid_citation(detail="candidate cited evidence outside the current Task Outcome window") from None
        key = (source.source_type, source.source_id)
        if key not in seen:
            seen.add(key)
            selected.append(source)
    return tuple(selected)


__all__ = [
    "EXPERIENCE_INCUBATION_CURSOR_NAME",
    "EXPERIENCE_INCUBATION_REASON",
    "EXPERIENCE_INCUBATION_WINDOW_LIMIT",
    "MAX_EXPERIENCE_CANDIDATE_EVIDENCE",
    "MAX_EXPERIENCE_INCUBATION_SOURCES",
    "MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS",
    "TASK_OUTCOME_SOURCE_KIND",
    "ExperienceCandidateInput",
    "ExperienceCandidatePipeline",
    "ExperienceIncubationCandidate",
    "ExperienceIncubationEvidence",
    "ExperienceIncubationInput",
    "ExperienceIncubationOutput",
    "LLMExperienceCandidatePipeline",
]

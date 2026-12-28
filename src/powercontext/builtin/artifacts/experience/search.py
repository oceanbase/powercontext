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

"""Search projections owned by the Experience Artifact Family."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, model_validator
from pydantic_core import InitErrorDetails
from typing_extensions import override

from powercontext.artifacts import ArtifactRef
from powercontext.artifacts.fusion import FusionSelection, RrfParameters, parse_fusion_parameters
from powercontext.artifacts.search import ArtifactSearchMatch, ArtifactSearchQuery, ChannelScore
from powercontext.builtin.artifacts.experience.models import Experience, ExperienceContent
from powercontext.builtin.artifacts.memory.models import MemoryQueryEmbedding
from powercontext.builtin.artifacts.search import (
    DEFAULT_ADMISSION_FLOOR,
    AdmissionCounts,
    AdmissionFloor,
    EmptyFilters,
    LexicalSearchAdmission,
    analyze_text,
)


class ExperienceSearchAdmission(LexicalSearchAdmission):
    """Independent lexical and semantic admission for Experience search."""

    min_semantic_similarity: float = Field(
        default=DEFAULT_ADMISSION_FLOOR.min_semantic_similarity, ge=-1, le=1, allow_inf_nan=False
    )

    @override
    def as_floor(self) -> AdmissionFloor:
        return AdmissionFloor(self.lexical_coverage, self.lexical_min_matched_terms, self.min_semantic_similarity)


class ExperienceSearchRequest(ArtifactSearchQuery):
    """Public search controls for approved, active Experience heads."""

    mode: Literal["text", "vector", "hybrid"] = "text"
    filters: EmptyFilters = Field(default_factory=EmptyFilters)
    admission: ExperienceSearchAdmission = Field(default_factory=ExperienceSearchAdmission)
    min_score: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    fusion: FusionSelection | None = None

    @property
    def vector_channels(self) -> dict[str, str]:
        """Map public ranking names to the stored Experience inputs."""
        if self.mode == "text":
            return {}
        return EXPERIENCE_VECTOR_RANKINGS.copy()

    def fusion_parameters(self) -> RrfParameters:
        if self.fusion is not None and self.fusion.method != "rrf":
            raise _search_error(("fusion", "method"), "Experience supports only rrf fusion")
        try:
            return RrfParameters() if self.fusion is None else parse_fusion_parameters(self.fusion)
        except ValidationError as error:
            errors: list[InitErrorDetails] = []
            for detail in error.errors(include_url=False):
                item: InitErrorDetails = {
                    "type": detail["type"],
                    "loc": ("fusion", "params", *detail["loc"]),
                    "input": None,
                }
                if "ctx" in detail:
                    item["ctx"] = detail["ctx"]
                errors.append(item)
            raise ValidationError.from_exception_data("ExperienceSearchRequest", errors) from None

    @model_validator(mode="after")
    def validate_controls(self) -> ExperienceSearchRequest:
        if self.mode == "text" and "min_semantic_similarity" in self.admission.model_fields_set:
            raise _search_error(
                ("admission", "min_semantic_similarity"), "semantic admission requires vector or hybrid mode"
            )
        if self.mode == "vector":
            for field in ("lexical_coverage", "lexical_min_matched_terms"):
                if field in self.admission.model_fields_set:
                    raise _search_error(("admission", field), "lexical admission requires text or hybrid mode")
        enabled = set(self.vector_channels)
        if self.mode != "vector":
            enabled.add("text")
        params = self.fusion_parameters()
        for name in params.weights:
            if name not in enabled:
                raise _search_error(("fusion", "params", "weights", name), "fusion weights must name enabled channels")
        if not any(params.weights.get(name, 1.0) > 0 for name in enabled):
            raise _search_error(("fusion", "params", "weights"), "enabled channels must have positive total weight")
        return self


def _search_error(path: tuple[str | int, ...], message: str) -> ValidationError:
    return ValidationError.from_exception_data(
        "ExperienceSearchRequest",
        [{"type": "value_error", "loc": path, "input": None, "ctx": {"error": ValueError(message)}}],
    )


@dataclass(frozen=True)
class ExperienceSearchOutcome:
    """Experience hits and bounded admission observations for Recall recovery planning.

    ``admission`` is ``None`` when the index did not measure candidates. Hybrid recall
    counts distinct revisions across the lexical and vector results. A revision that
    gains another channel at a lower floor can rise above the fused ranking cutoff.
    """

    hits: tuple[ExperienceSearchHit, ...] = ()
    admission: AdmissionCounts | None = None
    matches: tuple[ArtifactSearchMatch, ...] = ()
    artifacts: tuple[Experience, ...] = ()
    mode: Literal["fts", "vector", "hybrid"] | None = None
    query_embedding: MemoryQueryEmbedding | None = None
    embedding_calls: int = 0
    embedding_wait_seconds: float = 0.0
    embedding_fallback: str | None = None


class ExperienceSearchHit(BaseModel):
    """One relevant approved Experience head."""

    artifact_ref: ArtifactRef
    content: ExperienceContent
    retrieval_score: float | None = None
    channel_scores: dict[str, ChannelScore] | None = None
    relevance: float | None = Field(default=None, exclude=True)


def render_experience(content: ExperienceContent, /) -> str:
    """Render complete typed Experience content for bounded context delivery."""

    lines = [
        f"Situation: {content.situation}",
        f"Action: {content.action}",
        f"Outcome: {content.outcome}",
        f"Lesson: {content.lesson}",
    ]
    if content.failure is not None:
        lines.append(f"Failure cue: {content.failure.signature.recall_cue}")
        if content.failure.signature.symptom is not None:
            lines.append(f"Symptom: {content.failure.signature.symptom}")
        lines.append(f"Repair surface: {content.failure.repair_surface}")
        lines.append(f"Verification condition: {content.failure.verification.condition}")
        lines.append(f"Verification check: {content.failure.verification.check_subject}")
    return "\n".join(lines)


def experience_searchable_text(content: ExperienceContent, /) -> str:
    """Build the deterministic lexical projection for one Experience Revision."""

    return analyze_text(experience_search_text(content))


MAX_EXPERIENCE_CHANNEL_CANDIDATES = 100
EXPERIENCE_VECTOR_CHANNELS: tuple[str, str] = ("trigger", "resolution")
EXPERIENCE_VECTOR_RANKINGS: dict[str, str] = {f"{channel}_vector": channel for channel in EXPERIENCE_VECTOR_CHANNELS}
EXPERIENCE_VECTOR_RECIPE = "experience.vector.trigger-resolution.v1"


def experience_search_text(content: ExperienceContent, /) -> str:
    """Return only user-authored fields so renderer labels cannot cause matches."""

    fields = [content.situation, content.action, content.outcome, content.lesson]
    if content.failure is not None:
        fields.append(content.failure.signature.recall_cue)
        if content.failure.signature.symptom is not None:
            fields.append(content.failure.signature.symptom)
    return "\n".join(fields)


def experience_embedding_texts(content: ExperienceContent, /) -> dict[str, str]:
    """Encode the situation separately from the lesson, action and outcome."""

    trigger_fields: list[str] = []
    if content.failure is not None:
        trigger_fields.append(content.failure.signature.recall_cue)
        if content.failure.signature.symptom is not None:
            trigger_fields.append(content.failure.signature.symptom)
    trigger_fields.append(content.situation)
    return {
        "trigger": "\n".join(trigger_fields),
        "resolution": "\n".join((content.lesson, content.action, content.outcome)),
    }


__all__ = [
    "EXPERIENCE_VECTOR_CHANNELS",
    "EXPERIENCE_VECTOR_RANKINGS",
    "EXPERIENCE_VECTOR_RECIPE",
    "MAX_EXPERIENCE_CHANNEL_CANDIDATES",
    "ExperienceSearchHit",
    "ExperienceSearchOutcome",
    "ExperienceSearchRequest",
    "experience_embedding_texts",
    "experience_search_text",
    "experience_searchable_text",
    "render_experience",
]

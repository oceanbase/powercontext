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

"""Generate typed reviewed content from exact bounded evidence."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from enum import StrEnum
from typing import TypeAlias, TypeVar

from pydantic import BaseModel

from powercontext.artifacts import Artifact, ArtifactRef
from powercontext.builtin.artifacts.atomic_memory.models import AtomicMemory, AtomicMemoryStateValue
from powercontext.builtin.artifacts.experience import Experience, ExperienceContent, ExperienceGenerator
from powercontext.builtin.artifacts.generation import (
    MAX_GENERATION_EVIDENCE,
    MAX_GENERATION_EVIDENCE_CHARS,
    ArtifactGenerationInput,
    GenerationEvidence,
    GenerationEvidenceKind,
)
from powercontext.builtin.artifacts.prompt.service import ScopedPrompts, current_prompt, prompt_operation
from powercontext.builtin.artifacts.skill import Skill, SkillContent, SkillGenerator
from powercontext.builtin.evidence.resolver import AuthorizationContext, EvidenceAuthorizer
from powercontext.builtin.inference.budget import hard_limit_decision
from powercontext.builtin.inference.errors import InferenceBudgetExceededError
from powercontext.builtin.persistence.artifacts import ArtifactRepository
from powercontext.builtin.persistence.atomic_memory import AtomicMemoryStateRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.generation_sources import (
    GenerationSourceAccess,
    guard_generation,
    require_processing_enabled,
)
from powercontext.builtin.review.errors import InvalidCandidateError
from powercontext.builtin.review.models import Candidate
from powercontext.builtin.review.service import CandidateCommitHook, ReviewService, generation_inputs
from powercontext.errors import PowerContextError
from powercontext.sources import Source, SourceRef


class SkillGenerationOrigin(StrEnum):
    """Lineage shape selected explicitly by the owning integration."""

    EXPERIENCE = "experience"
    SOURCE = "source"
    USAGE = "usage"


class GenerationCapabilityUnavailableError(PowerContextError, RuntimeError):
    """Raised before persistence when a Family generator is not configured."""

    def __init__(self, family: str) -> None:
        self.family = family
        super().__init__(f"{family} generation is not configured")


GeneratedCandidate: TypeAlias = Candidate[ExperienceContent] | Candidate[SkillContent]
_Proposal = TypeVar("_Proposal", ExperienceContent, SkillContent)
_Predecessors: TypeAlias = tuple[tuple[SourceRef, GenerationEvidence], ...]


class GeneratedCandidateResult(BaseModel):
    """A generated Candidate with its committed status, or an explicit semantic no-op."""

    candidate: GeneratedCandidate | None = None

    @property
    def generated(self) -> bool:
        return self.candidate is not None


class ReviewedGenerationService:
    """Resolve evidence, call the model outside a transaction, then enter Review.

    ``commit_lock`` is held only while the Candidate is stored, so other writes don't wait for the model.
    """

    def __init__(
        self,
        *,
        database: AsyncDatabase,
        scope_id: str,
        sources: GenerationSourceAccess,
        artifacts: ArtifactRepository,
        review: ReviewService,
        experience_generator: ExperienceGenerator | None,
        skill_generator: SkillGenerator | None,
        prompt_context: ScopedPrompts | None = None,
    ) -> None:
        self._database = database
        self._scope_id = scope_id
        self._prompt_context = prompt_context
        self._sources = sources
        self._artifacts = artifacts
        self._review = review
        self._experience_generator = experience_generator
        self._skill_generator = skill_generator
        self._authorize: EvidenceAuthorizer | None = None

    def configure_authorization(self, authorize: EvidenceAuthorizer, context: AuthorizationContext) -> None:
        self._authorize = authorize
        self._review.configure_authorization(authorize, context)

    @prompt_operation("experience.generate")
    async def experience(
        self,
        *,
        sources: tuple[SourceRef, ...],
        artifacts: tuple[ArtifactRef, ...],
        target: ArtifactRef | None,
        reason: str | None,
        on_commit: CandidateCommitHook | None = None,
        commit_lock: AbstractAsyncContextManager[None] | None = None,
    ) -> GeneratedCandidateResult:
        if self._experience_generator is None:
            raise GenerationCapabilityUnavailableError(Experience.family)
        if target is not None and target.family != Experience.family:
            raise InvalidCandidateError("target", "must identify an Experience")
        proposal, inputs, scope_version = await self._generate(
            self._experience_generator.generate, sources, artifacts, target, operation="experience.generate"
        )
        if proposal is None:
            return GeneratedCandidateResult()
        async with nullcontext() if commit_lock is None else commit_lock:
            with generation_inputs(self._scope_id, inputs, scope_version):
                candidate = await self._review.propose_experience(
                    proposal,
                    sources=sources,
                    artifacts=_with_prompt_lineage(artifacts, "experience.generate"),
                    target=target,
                    reason=reason,
                    **({"on_commit": on_commit} if on_commit is not None else {}),
                )
        return GeneratedCandidateResult(candidate=candidate)

    @prompt_operation("skill.generate")
    async def skill(
        self,
        *,
        origin: SkillGenerationOrigin,
        sources: tuple[SourceRef, ...],
        artifacts: tuple[ArtifactRef, ...],
        target: ArtifactRef | None,
        reason: str | None,
        on_commit: CandidateCommitHook | None = None,
        commit_lock: AbstractAsyncContextManager[None] | None = None,
    ) -> GeneratedCandidateResult:
        if self._skill_generator is None:
            raise GenerationCapabilityUnavailableError(Skill.family)
        validate_skill_lineage(origin, sources, artifacts, target)
        proposal, inputs, scope_version = await self._generate(
            self._skill_generator.generate, sources, artifacts, target, operation="skill.generate"
        )
        if proposal is None:
            return GeneratedCandidateResult()
        async with nullcontext() if commit_lock is None else commit_lock:
            with generation_inputs(self._scope_id, inputs, scope_version):
                candidate = await self._review.propose_skill(
                    proposal,
                    sources=sources,
                    artifacts=_with_prompt_lineage(artifacts, "skill.generate"),
                    target=target,
                    reason=reason,
                    **({"on_commit": on_commit} if on_commit is not None else {}),
                )
        return GeneratedCandidateResult(candidate=candidate)

    async def _generate(
        self,
        generate: Callable[[ArtifactGenerationInput], Awaitable[_Proposal | None]],
        sources: tuple[SourceRef, ...],
        artifacts: tuple[ArtifactRef, ...],
        target: ArtifactRef | None,
        *,
        operation: str,
    ) -> tuple[_Proposal | None, tuple[SourceRef, ...], int | None]:
        evidence, refs, context, version = await self._evidence(sources, artifacts, operation=operation)
        source_evidence, artifact_evidence = evidence[: len(refs)], evidence[len(refs) :]
        while True:
            inputs = refs + tuple(ref for ref, _ in context)
            selected = source_evidence + tuple(item for _, item in context) + artifact_evidence
            request = _generation_input(selected, target)
            async with guard_generation(self._database, self._scope_id, self._sources.repository, inputs, version):
                try:
                    return await generate(request), inputs, version
                except InferenceBudgetExceededError as error:
                    if (
                        not context
                        or error.requests_sent
                        or error.decision.phase not in {"selection", "initial_dispatch"}
                        or error.decision.dimension not in {"input_tokens", "context_tokens"}
                    ):
                        raise
                    # Retry admission once with exactly the requested evidence.
                    context = ()

    async def _supplement(self, connection, rows, limit: int, operation: str) -> _Predecessors:
        if not rows:
            return ()
        inputs = await self._sources.repository.with_predecessors(
            connection, self._scope_id, rows, through=max(r.journal_position for r in rows), limit=limit
        )
        context = []
        for row in inputs[len(rows) :]:
            if self._authorize is not None:
                await self._authorize(row.ref)
            try:
                item = _source_evidence(row.ref, row.value, operation=operation)
            except InferenceBudgetExceededError:
                # An optional predecessor must fit in full. Never truncate it.
                continue
            context.append((row.ref, item))
        return tuple(context)

    async def _evidence(
        self,
        sources: tuple[SourceRef, ...],
        artifacts: tuple[ArtifactRef, ...],
        *,
        operation: str,
    ) -> tuple[tuple[GenerationEvidence, ...], tuple[SourceRef, ...], _Predecessors, int | None]:
        evidence: list[GenerationEvidence] = []
        if self._authorize is not None:
            for ref in (*sources, *artifacts):
                await self._authorize(ref)
        try:
            async with self._database.transaction() as connection:
                version = await require_processing_enabled(connection, self._scope_id) if sources else None
                source_rows = await self._sources.require_for_generation(connection, self._scope_id, sources)
                evidence.extend(_source_evidence(row.ref, row.value, operation=operation) for row in source_rows)
                for ref in artifacts:
                    if ref.family == "prompt":
                        raise InvalidCandidateError("evidence", "Prompt configuration is not factual evidence")
                    artifact = await self._artifacts.get(connection, self._scope_id, ref)
                    if isinstance(artifact, AtomicMemory):
                        state = await AtomicMemoryStateRepository().get(connection, self._scope_id, ref.artifact_id)
                        if state.state is not AtomicMemoryStateValue.ACTIVE:
                            raise InvalidCandidateError("evidence", "Atomic Memory is not active")
                    evidence.append(_artifact_evidence(ref, artifact, operation=operation))
                context = await self._supplement(
                    connection, source_rows, MAX_GENERATION_EVIDENCE - len(artifacts), operation
                )
        except RepositoryNotFoundError as error:
            raise InvalidCandidateError("evidence", "reference is not available in this scope") from error
        if not evidence:
            raise InvalidCandidateError("evidence", "at least one exact reference is required")
        return tuple(evidence), tuple(row.ref for row in source_rows), context, version


def _with_prompt_lineage(artifacts: tuple[ArtifactRef, ...], key: str) -> tuple[ArtifactRef, ...]:
    selection = current_prompt(key)
    if selection is None or selection.artifact is None or selection.artifact in artifacts:
        return artifacts
    return (*artifacts, selection.artifact)


def _source_evidence(ref: SourceRef, source: Source, *, operation: str) -> GenerationEvidence:
    return _bounded_evidence(
        evidence_id=f"source:{ref.source_type}/{ref.source_id}",
        kind=GenerationEvidenceKind.SOURCE,
        content=source.model_dump_json(),
        operation=operation,
    )


def _artifact_evidence(ref: ArtifactRef, artifact: Artifact[BaseModel], *, operation: str) -> GenerationEvidence:
    return _bounded_evidence(
        evidence_id=f"artifact:{ref.family}/{ref.artifact_id}@{ref.revision}",
        kind=GenerationEvidenceKind.ARTIFACT,
        content=artifact.model_dump_json(),
        operation=operation,
    )


def _bounded_evidence(
    *,
    evidence_id: str,
    kind: GenerationEvidenceKind,
    content: str,
    operation: str,
) -> GenerationEvidence:
    if len(content) > MAX_GENERATION_EVIDENCE_CHARS:
        raise InferenceBudgetExceededError(
            hard_limit_decision(
                operation=operation,
                dimension="input_bytes",
                estimated_value=len(content),
                limit_value=MAX_GENERATION_EVIDENCE_CHARS,
                unit="characters",
            )
        )
    return GenerationEvidence(evidence_id=evidence_id, kind=kind, content=content)


def _generation_input(
    evidence: tuple[GenerationEvidence, ...],
    target: ArtifactRef | None,
) -> ArtifactGenerationInput:
    target_id = None if target is None else f"artifact:{target.family}/{target.artifact_id}@{target.revision}"
    if target_id is not None and target_id not in {value.evidence_id for value in evidence}:
        raise InvalidCandidateError("artifacts", "must include the exact target Artifact")
    return ArtifactGenerationInput(evidence=evidence, target_evidence_id=target_id)


def validate_skill_lineage(
    origin: SkillGenerationOrigin,
    sources: tuple[SourceRef, ...],
    artifacts: tuple[ArtifactRef, ...],
    target: ArtifactRef | None,
) -> None:
    """Validate the shared provenance contract before proposing a generated Skill."""

    if origin is SkillGenerationOrigin.EXPERIENCE:
        if target is not None or not artifacts or any(ref.family != Experience.family for ref in artifacts):
            raise InvalidCandidateError(
                "origin",
                "Experience generation requires approved Experience references and no target",
            )
        return
    if origin is SkillGenerationOrigin.SOURCE:
        if target is not None or not sources or artifacts:
            raise InvalidCandidateError("origin", "Source generation requires only exact Source references")
        return
    if target is None or target.family != Skill.family or target not in artifacts or not sources:
        raise InvalidCandidateError(
            "origin",
            "usage evolution requires the exact target Skill and bounded Source evidence",
        )


__all__ = [
    "GeneratedCandidateResult",
    "GenerationCapabilityUnavailableError",
    "ReviewedGenerationService",
    "SkillGenerationOrigin",
    "validate_skill_lineage",
]

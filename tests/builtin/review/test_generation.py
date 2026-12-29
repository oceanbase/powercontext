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

from __future__ import annotations

import asyncio
from typing import cast

import pytest

from powercontext.builtin.artifacts.experience import ExperienceContent
from powercontext.builtin.artifacts.generation import MAX_GENERATION_EVIDENCE_CHARS, ArtifactGenerationInput
from powercontext.builtin.artifacts.skill import SkillContent
from powercontext.builtin.inference.budget import hard_limit_decision
from powercontext.builtin.inference.errors import InferenceBudgetExceededError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.review import InvalidCandidateError
from powercontext.builtin.review.generation import GenerationCapabilityUnavailableError
from powercontext.builtin.review.service import ReviewService
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    BuiltinRuntime,
    CaptureSource,
    GenerateExperienceRequest,
    GenerateSkillRequest,
    ListCandidatesRequest,
    ProposeExperienceRequest,
    SkillGenerationOrigin,
    open_builtin_runtime,
)
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.source_eligibility import SourceNotEligibleError
from powercontext.sources import SourceRef


async def _create_scope(runtime: BuiltinRuntime, idempotency_key: str = "project") -> str:
    assert runtime.scopes is not None
    scope = await runtime.scopes.create(
        ScopeDraft(title="Project", summary="Review generation tests", idempotency_key=idempotency_key)
    )
    return scope.scope_id


def _experience() -> ExperienceContent:
    return ExperienceContent(
        situation="The checked-in HTTP client follows an OpenAPI contract.",
        action="Regenerate the client and run the contract tests.",
        outcome="The generated client and server contract remained aligned.",
        lesson="Regenerate checked-in clients before validating a changed contract.",
    )


def _skill() -> SkillContent:
    return SkillContent(
        name="regenerate-http-contract",
        description="Use after changing the PowerContext OpenAPI contract.",
        instructions="Regenerate checked-in transport code, inspect the diff, then run contract tests.",
        validation=("make api-generate-check passes", "make contract-test passes"),
    )


class _ExperienceGenerator:
    def __init__(self, proposal: ExperienceContent | None) -> None:
        self.proposal = proposal
        self.inputs: list[ArtifactGenerationInput] = []

    async def generate(self, value: ArtifactGenerationInput, /) -> ExperienceContent | None:
        self.inputs.append(value)
        return self.proposal


class _SkillGenerator:
    def __init__(self, proposal: SkillContent | None) -> None:
        self.proposal = proposal
        self.inputs: list[ArtifactGenerationInput] = []

    async def generate(self, value: ArtifactGenerationInput, /) -> SkillContent | None:
        self.inputs.append(value)
        return self.proposal


def test_generation_without_model_fails_before_candidate_persistence() -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            scope_id = await _create_scope(runtime)
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-1", content="bounded evidence", metadata={})
            )

            with pytest.raises(GenerationCapabilityUnavailableError):
                await runtime.experience.for_scope(scope_id).generate(
                    GenerateExperienceRequest(sources=(captured.source_ref,))
                )

            inbox = await runtime.review.for_scope(scope_id).list(ListCandidatesRequest())
            capabilities = await runtime.capabilities()
            assert inbox.candidates == ()
            assert capabilities.experience_generation is False
            assert capabilities.managed_skill_generation is False

    asyncio.run(scenario())


@pytest.mark.parametrize("generated", [False, True])
def test_review_adapter_without_commit_hook_preserves_existing_proposal_signature(monkeypatch, generated):
    class ReviewAdapter:
        def __init__(self, delegate):
            self.delegate = delegate

        async def propose_experience(self, proposal, /, *, sources, artifacts, target, reason):
            return await self.delegate.propose_experience(
                proposal, sources=sources, artifacts=artifacts, target=target, reason=reason
            )

    async def scenario():
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), experience_generator=_ExperienceGenerator(_experience())
        ) as runtime:
            scope_id = await _create_scope(runtime)
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(
                    source_id="adapter-evidence", content="The adapter supports reviewed proposals.", metadata={}
                )
            )
            review_factory = runtime._review_service
            generation_factory = runtime._generation_service
            assert review_factory is not None and generation_factory is not None

            def review_adapter(scope):
                return cast(ReviewService, ReviewAdapter(review_factory(scope)))

            def generation_adapter(scope):
                service = generation_factory(scope)
                service._review = review_adapter(scope)
                return service

            monkeypatch.setattr(runtime, "_review_service", review_adapter)
            monkeypatch.setattr(runtime, "_generation_service", generation_adapter)
            if generated:
                result = await runtime.experience.for_scope(scope_id).generate(
                    GenerateExperienceRequest(sources=(captured.source_ref,))
                )
                candidate = result.candidate
            else:
                candidate = await runtime.experience.for_scope(scope_id).propose(
                    ProposeExperienceRequest(proposal=_experience(), sources=(captured.source_ref,))
                )
            assert candidate is not None
            assert candidate.sources == (captured.source_ref,)
            assert candidate.status.value == "pending"

    asyncio.run(scenario())


def test_experience_generation_uses_exact_source_and_supports_no_op() -> None:
    async def scenario() -> None:
        generator = _ExperienceGenerator(_experience())
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_generator=generator,
        ) as runtime:
            scope_id = await _create_scope(runtime)
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-1", content="contract validation passed", metadata={})
            )

            result = await runtime.experience.for_scope(scope_id).generate(
                GenerateExperienceRequest(
                    sources=(captured.source_ref,),
                    reason="Generate from a selected successful task.",
                )
            )

            assert result.generated is True
            assert result.candidate is not None
            assert result.candidate.sources == (captured.source_ref,)
            assert generator.inputs[0].evidence[0].evidence_id == "source:content/task-1"

        no_op = _ExperienceGenerator(None)
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_generator=no_op,
        ) as runtime:
            scope_id = await _create_scope(runtime)
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-2", content="nothing reusable", metadata={})
            )
            result = await runtime.experience.for_scope(scope_id).generate(
                GenerateExperienceRequest(sources=(captured.source_ref,))
            )
            inbox = await runtime.review.for_scope(scope_id).list(ListCandidatesRequest())

            assert result.generated is False
            assert inbox.candidates == ()

    asyncio.run(scenario())


def test_explicit_generation_rejects_a_lineage_only_source_before_model_use() -> None:
    async def scenario() -> None:
        generator = _ExperienceGenerator(_experience())
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_generator=generator,
        ) as runtime:
            scope_id = await _create_scope(runtime)
            created = await runtime.records.for_scope(scope_id).create_artifact(
                "atomic-memory",
                ArtifactWrite(content={"kind": "fact", "text": "Direct input."}),
            )

            with pytest.raises(SourceNotEligibleError) as error:
                await runtime.experience.for_scope(scope_id).generate(
                    GenerateExperienceRequest(sources=(created.sources[0],))
                )

            assert error.value.source == created.sources[0]
            assert generator.inputs == []

    asyncio.run(scenario())


def test_experience_generation_targets_an_exact_approved_revision() -> None:
    async def scenario() -> None:
        generator = _ExperienceGenerator(_experience())
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_generator=generator,
        ) as runtime:
            scope_id = await _create_scope(runtime)
            first_source = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-1", content="contract validation passed", metadata={})
            )
            first_candidate = await runtime.experience.for_scope(scope_id).generate(
                GenerateExperienceRequest(sources=(first_source.source_ref,))
            )
            assert first_candidate.candidate is not None
            first_approval = await runtime.review.for_scope(scope_id).approve(
                ApproveCandidateRequest(
                    candidate_id=first_candidate.candidate.candidate_id,
                    expected_version=1,
                )
            )
            assert first_approval.result_artifact is not None
            later_source = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-2", content="generation also had to run first", metadata={})
            )

            replacement = await runtime.experience.for_scope(scope_id).generate(
                GenerateExperienceRequest(
                    sources=(later_source.source_ref,),
                    artifacts=(first_approval.result_artifact,),
                    target=first_approval.result_artifact,
                )
            )

            assert replacement.candidate is not None
            assert replacement.candidate.target == first_approval.result_artifact
            assert generator.inputs[-1].target_evidence_id is not None
            with pytest.raises(InvalidCandidateError):
                await runtime.experience.for_scope(scope_id).generate(
                    GenerateExperienceRequest(
                        sources=(later_source.source_ref,),
                        target=first_approval.result_artifact,
                    )
                )
            assert len(generator.inputs) == 2

    asyncio.run(scenario())


def test_managed_skill_generation_enforces_origin_specific_lineage() -> None:
    async def scenario() -> None:
        experience_generator = _ExperienceGenerator(_experience())
        skill_generator = _SkillGenerator(_skill())
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_generator=experience_generator,
            skill_generator=skill_generator,
        ) as runtime:
            scope_id = await _create_scope(runtime)
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-1", content="contract validation passed", metadata={})
            )
            experience_candidate = await runtime.experience.for_scope(scope_id).generate(
                GenerateExperienceRequest(sources=(captured.source_ref,))
            )
            assert experience_candidate.candidate is not None
            approved = await runtime.review.for_scope(scope_id).approve(
                ApproveCandidateRequest(
                    candidate_id=experience_candidate.candidate.candidate_id,
                    expected_version=1,
                )
            )
            assert approved.result_artifact is not None

            generated = await runtime.skill.for_scope(scope_id).generate(
                GenerateSkillRequest(
                    origin=SkillGenerationOrigin.EXPERIENCE,
                    sources=(captured.source_ref,),
                    artifacts=(approved.result_artifact,),
                )
            )
            assert generated.candidate is not None
            assert generated.candidate.sources == (captured.source_ref,)
            assert generated.candidate.artifacts == (approved.result_artifact,)
            assert any(
                evidence.evidence_id.startswith("artifact:experience/")
                for evidence in skill_generator.inputs[0].evidence
            )
            skill_approval = await runtime.review.for_scope(scope_id).approve(
                ApproveCandidateRequest(
                    candidate_id=generated.candidate.candidate_id,
                    expected_version=1,
                )
            )
            assert skill_approval.result_artifact is not None
            usage = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="task-2", content="Skill validation passed.", metadata={})
            )
            replacement = await runtime.skill.for_scope(scope_id).generate(
                GenerateSkillRequest(
                    origin=SkillGenerationOrigin.USAGE,
                    sources=(usage.source_ref,),
                    artifacts=(skill_approval.result_artifact,),
                    target=skill_approval.result_artifact,
                )
            )
            assert replacement.candidate is not None
            assert replacement.candidate.target == skill_approval.result_artifact

            with pytest.raises(InvalidCandidateError):
                await runtime.skill.for_scope(scope_id).generate(
                    GenerateSkillRequest(
                        origin=SkillGenerationOrigin.EXPERIENCE,
                        sources=(captured.source_ref,),
                        artifacts=(),
                    )
                )
            assert len(skill_generator.inputs) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("oversized", [False, True])
def test_experience_review_depends_only_on_shared_context_that_fits(oversized: bool) -> None:
    async def scenario() -> None:
        generator = _ExperienceGenerator(_experience())
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), experience_generator=generator
        ) as runtime:
            assert runtime.source_sharing is not None
            origin, user = await _create_scope(runtime, "group"), await _create_scope(runtime, "user")
            inputs = []
            question_text = "x" * (MAX_GENERATION_EVIDENCE_CHARS + 1) if oversized else "How do we test the contract?"
            for name, content, metadata in (
                ("Q", question_text, {}),
                (
                    "R",
                    "Regenerate the client before testing.",
                    {"context_ref": {"source_type": "content", "source_id": "Q"}},
                ),
            ):
                await runtime.sources.for_scope(origin).capture(
                    CaptureSource(source_id=name, content=content, metadata=metadata)
                )
                shared = await runtime.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=name)
                inputs.append(SourceRef.model_validate(shared["results"][0]["source_ref"]))

            question, reply = inputs
            service = runtime.experience.for_scope(user)
            if oversized:
                with pytest.raises(InferenceBudgetExceededError):
                    await service.generate(GenerateExperienceRequest(sources=(reply, question)))
            result = await service.generate(GenerateExperienceRequest(sources=(reply,)))
            seen = (reply,) if oversized else (reply, question)
            assert [item.evidence_id for item in generator.inputs[0].evidence] == [
                f"source:content/{ref.source_id}" for ref in seen
            ]
            assert result.candidate is not None and result.candidate.sources == (reply,)

            await runtime.source_sharing.purge(origin, "content", "Q")
            decision = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=result.candidate.candidate_id, expected_version=1)
            )
            assert decision.status.value == ("approved" if oversized else "rejected")

    asyncio.run(scenario())


@pytest.mark.parametrize("sent", [False, True])
def test_skill_drops_optional_context_only_on_pre_dispatch_input_rejection(sent: bool) -> None:
    class LimitedSkillGenerator(_SkillGenerator):
        async def generate(self, value: ArtifactGenerationInput, /) -> SkillContent | None:
            if len(value.evidence) > 1:
                error = InferenceBudgetExceededError(
                    hard_limit_decision(
                        operation="skill.generate",
                        dimension="input_tokens",
                        estimated_value=501,
                        limit_value=500,
                        unit="tokens",
                    )
                )
                error.requests_sent = int(sent)
                raise error
            return await super().generate(value)

    async def scenario() -> None:
        generator = LimitedSkillGenerator(_skill())
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), skill_generator=generator) as runtime:
            scope = await _create_scope(runtime)
            sources = runtime.sources.for_scope(scope)
            await sources.capture(CaptureSource(source_id="Q", content="How do we validate the contract?", metadata={}))
            reply = await sources.capture(
                CaptureSource(
                    source_id="R",
                    content="Regenerate the client, then run contract tests.",
                    metadata={"context_ref": {"source_type": "content", "source_id": "Q"}},
                )
            )
            request = GenerateSkillRequest(origin=SkillGenerationOrigin.SOURCE, sources=(reply.source_ref,))
            service = runtime.skill.for_scope(scope)
            if sent:
                with pytest.raises(InferenceBudgetExceededError):
                    await service.generate(request)
            else:
                result = await service.generate(request)
                assert result.candidate is not None and result.candidate.sources == (reply.source_ref,)
                assert [item.evidence_id for item in generator.inputs[0].evidence] == ["source:content/R"]

    asyncio.run(scenario())


def test_oversized_explicit_generation_evidence_never_becomes_a_candidate() -> None:
    async def scenario() -> None:
        generator = _ExperienceGenerator(_experience())
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_generator=generator,
        ) as runtime:
            scope_id = await _create_scope(runtime)
            oversized = "x" * (MAX_GENERATION_EVIDENCE_CHARS + 1)
            captured = await runtime.sources.for_scope(scope_id).capture(
                CaptureSource(source_id="huge", content=oversized, metadata={})
            )

            with pytest.raises(InferenceBudgetExceededError) as rejected:
                await runtime.experience.for_scope(scope_id).generate(
                    GenerateExperienceRequest(sources=(captured.source_ref,))
                )

            decision = rejected.value.decision
            assert decision.operation == "experience.generate"
            assert decision.dimension == "input_bytes"
            assert decision.unit == "characters"
            assert generator.inputs == []
            inbox = await runtime.review.for_scope(scope_id).list(ListCandidatesRequest())
            assert inbox.candidates == ()

    asyncio.run(scenario())

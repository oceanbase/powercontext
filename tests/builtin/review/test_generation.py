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
import json
from typing import cast

import pytest

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.experience import ExperienceContent
from powercontext.builtin.artifacts.generation import ArtifactGenerationInput
from powercontext.builtin.artifacts.skill import SkillContent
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


@pytest.mark.parametrize("family", ["experience", "skill"])
@pytest.mark.parametrize(
    "content",
    ["x" * 64_000, "x" * 64_001, "Verified observation. " * 4_000, "已验证的观察。" * 10_000],
    ids=["serialized-overhead", "former-boundary", "english", "chinese"],
)
def test_explicit_generation_preserves_large_source_evidence(family, content) -> None:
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
                CaptureSource(source_id="huge", content=content, metadata={"kind": "task-outcome"})
            )

            if family == "experience":
                result = await runtime.experience.for_scope(scope_id).generate(
                    GenerateExperienceRequest(sources=(captured.source_ref,))
                )
                generator = experience_generator
            else:
                result = await runtime.skill.for_scope(scope_id).generate(
                    GenerateSkillRequest(origin=SkillGenerationOrigin.SOURCE, sources=(captured.source_ref,))
                )
                generator = skill_generator

            assert result.candidate is not None
            assert result.candidate.sources == (captured.source_ref,)
            assert json.loads(generator.inputs[0].evidence[0].content)["content"] == content
            inbox = await runtime.review.for_scope(scope_id).list(ListCandidatesRequest())
            assert inbox.candidates == (result.candidate,)

    asyncio.run(scenario())


def test_experience_generation_preserves_large_artifact_evidence() -> None:
    async def scenario() -> None:
        generator = _ExperienceGenerator(_experience())
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), experience_generator=generator
        ) as runtime:
            scope_id = await _create_scope(runtime)
            content = "Verified observation. " * 4_000
            artifact = await runtime.records.for_scope(scope_id).create_artifact(
                "profile", ArtifactWrite(content={"content": content})
            )
            ref = ArtifactRef(family="profile", artifact_id=artifact.artifact_id, revision=artifact.revision)

            result = await runtime.experience.for_scope(scope_id).generate(GenerateExperienceRequest(artifacts=(ref,)))

            assert result.candidate is not None
            assert result.candidate.artifacts == (ref,)
            assert json.loads(generator.inputs[0].evidence[0].content)["content"]["content"] == content + "\n"
            inbox = await runtime.review.for_scope(scope_id).list(ListCandidatesRequest())
            assert inbox.candidates == (result.candidate,)

    asyncio.run(scenario())

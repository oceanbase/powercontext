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

import httpx
import pytest

from powercontext.builtin.artifacts.experience import ExperienceContent
from powercontext.builtin.artifacts.generation import ArtifactGenerationInput
from powercontext.builtin.artifacts.skill import SkillContent
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, RuntimeConfig, open_builtin_runtime
from powercontext.client import PowerContextClient, ServerResponseError
from powercontext.http import (
    ApproveCandidateRequest,
    CaptureContentSourceRequest,
    CreateScopeRequest,
    GeneratedCandidateStatus,
    GenerateExperienceRequest,
    GenerateSkillRequest,
    GetCandidateRequest,
    SkillGenerationOrigin,
)
from powercontext.server.app import ServerApplication, create_app


class _ExperienceGenerator:
    def __init__(self) -> None:
        self.inputs: list[ArtifactGenerationInput] = []

    async def generate(self, value: ArtifactGenerationInput, /) -> ExperienceContent:
        self.inputs.append(value)
        return ExperienceContent(
            situation="The public OpenAPI contract changes.",
            action="Regenerate checked-in clients and run contract tests.",
            outcome="The generated client and server contract remained aligned.",
            lesson="Regenerate the client before validating a changed contract.",
        )


class _SkillGenerator:
    async def generate(self, _value: ArtifactGenerationInput, /) -> SkillContent:
        return SkillContent(
            name="regenerate-http-contract",
            description="Use after changing the PowerContext OpenAPI contract.",
            instructions="Regenerate checked-in transport code, inspect the diff, then run contract tests.",
            validation=("make api-generate-check passes", "make contract-test passes"),
        )


@pytest.mark.parametrize(
    ("auto_experience", "auto_skill"), [(False, False), (True, False), (False, True), (True, True)]
)
def test_http_sdk_generates_reviewed_experience_and_managed_skill_candidates(
    tmp_path, auto_experience, auto_skill
) -> None:
    async def scenario() -> None:
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'review.db'}")
        async with open_builtin_runtime(BuiltinConfig(database=database)) as initial:
            assert initial.scopes is not None
            scope = await initial.scopes.default_scope_id()
            assert scope is not None
        settings = RuntimeConfig(
            experience_auto_approve_scopes=(scope,) if auto_experience else (),
            skill_auto_approve_scopes=(scope,) if auto_skill else (),
        )
        experience_generator = _ExperienceGenerator()
        async with open_builtin_runtime(
            BuiltinConfig(database=database, runtime=settings),
            experience_generator=experience_generator,
            skill_generator=_SkillGenerator(),
        ) as runtime:
            app = create_app(application=cast(ServerApplication, runtime))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as transport:
                client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
                scope_id = (await client.get_default_scope()).scope_id
                content = "Verified observation. " * 4_000 + "The final check passed."
                captured = await client.capture_content_source(
                    CaptureContentSourceRequest(
                        scope_id=scope_id,
                        source_id="task-1",
                        content=content,
                    )
                )
                generated_experience = await client.generate_experience(
                    GenerateExperienceRequest(
                        scope_id=scope_id,
                        source_refs=[captured.source],
                        artifact_refs=[],
                    )
                )
                assert generated_experience.status == ("approved" if auto_experience else "pending")
                assert generated_experience.candidate is not None
                assert generated_experience.candidate.source_refs == [captured.source]
                assert json.loads(experience_generator.inputs[0].evidence[0].content)["content"] == content
                approved_experience = await client.approve_candidate(
                    ApproveCandidateRequest(
                        scope_id=scope_id,
                        candidate_id=generated_experience.candidate.candidate_id,
                        expected_version=1,
                    )
                )
                assert approved_experience.result_artifact is not None

                generated_skill = await client.generate_skill(
                    GenerateSkillRequest(
                        scope_id=scope_id,
                        origin=SkillGenerationOrigin.EXPERIENCE,
                        source_refs=[],
                        artifact_refs=[approved_experience.result_artifact],
                    )
                )

                assert generated_skill.status == ("approved" if auto_skill else "pending")
                assert generated_skill.candidate is not None
                for result, enabled in ((generated_skill, auto_skill), (generated_experience, auto_experience)):
                    assert result.candidate is not None
                    request = GetCandidateRequest(scope_id=scope_id, candidate_id=result.candidate.candidate_id)
                    history = await client.get_candidate_history(request)
                    assert history.versions[0].auto_approved_by == ("runtime" if enabled else None)
                    if enabled:
                        assert result.candidate.result_artifact == history.versions[0].result_artifact
                if auto_experience:
                    replacement = await client.generate_experience(
                        GenerateExperienceRequest(
                            scope_id=scope_id,
                            target=approved_experience.result_artifact,
                            source_refs=[captured.source],
                            artifact_refs=[approved_experience.result_artifact],
                        )
                    )
                    assert replacement.status is GeneratedCandidateStatus.PENDING
                    other = await client.create_scope(
                        CreateScopeRequest(
                            title="Manual review",
                            summary="Separate review policy",
                            idempotency_key="manual-review",
                        )
                    )
                    other_source = await client.capture_content_source(
                        CaptureContentSourceRequest(
                            scope_id=other.scope_id,
                            source_id="task-1",
                            content="The contract checks passed.",
                        )
                    )
                    unconfigured = await client.generate_experience(
                        GenerateExperienceRequest(
                            scope_id=other.scope_id,
                            source_refs=[other_source.source],
                            artifact_refs=[],
                        )
                    )
                    assert unconfigured.status is GeneratedCandidateStatus.PENDING
                source_skill = await client.generate_skill(
                    GenerateSkillRequest(
                        scope_id=scope_id,
                        origin=SkillGenerationOrigin.SOURCE,
                        source_refs=[captured.source],
                        artifact_refs=[],
                    )
                )
                assert source_skill.status is GeneratedCandidateStatus.PENDING
                assert generated_skill.candidate.family == "skill"
                assert generated_skill.candidate.artifact_refs == [approved_experience.result_artifact]

    asyncio.run(scenario())


def test_http_generation_reports_missing_model_without_creating_a_candidate() -> None:
    async def scenario() -> None:
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig())) as runtime:
            app = create_app(application=cast(ServerApplication, runtime))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as transport:
                client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
                scope_id = (await client.get_default_scope()).scope_id
                captured = await client.capture_content_source(
                    CaptureContentSourceRequest(
                        scope_id=scope_id,
                        source_id="task-1",
                        content="Bounded evidence.",
                    )
                )
                with pytest.raises(ServerResponseError) as unavailable:
                    await client.generate_experience(
                        GenerateExperienceRequest(
                            scope_id=scope_id,
                            source_refs=[captured.source],
                            artifact_refs=[],
                        )
                    )

                assert (unavailable.value.status_code, unavailable.value.code) == (503, "generation_unavailable")

    asyncio.run(scenario())


def test_archive_preserves_automatic_approval_after_restore(tmp_path) -> None:
    from powercontext.builtin.runtime import CaptureSource
    from powercontext.builtin.runtime import GenerateExperienceRequest as RuntimeGenerateExperienceRequest
    from powercontext.builtin.runtime import GetCandidateRequest as RuntimeGetCandidateRequest
    from powercontext.builtin.scope import ScopeDraft

    async def authorize(_scopes):
        pass

    async def scenario():
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'original.db'}")
        async with open_builtin_runtime(BuiltinConfig(database=database)) as initial:
            assert initial.scopes is not None
            scope = (
                await initial.scopes.create(
                    ScopeDraft(title="Archive", summary="Auto-approved Experience", idempotency_key="archive")
                )
            ).scope_id
        config = BuiltinConfig(database=database, runtime=RuntimeConfig(experience_auto_approve_scopes=(scope,)))
        archive = tmp_path / "approved.pcb"
        async with open_builtin_runtime(config, experience_generator=_ExperienceGenerator()) as runtime:
            receipt = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="task", content="Tests passed.", metadata={})
            )
            result = await runtime.experience.for_scope(scope).generate(
                RuntimeGenerateExperienceRequest(sources=(receipt.source_ref,))
            )
            assert result.candidate is not None and result.candidate.auto_approved_by == "runtime"
            assert runtime.archive is not None
            await runtime.archive.export([scope], archive, authorize=authorize)
        async with open_builtin_runtime(BuiltinConfig()) as restored:
            assert restored.archive is not None
            await restored.archive.restore(archive)
            stored = await restored.review.for_scope(scope).get(
                RuntimeGetCandidateRequest(candidate_id=result.candidate.candidate_id)
            )
            assert stored.candidate_kind == "artifact"
            assert stored.auto_approved_by == "runtime"
            assert stored.result_artifact == result.candidate.result_artifact

    asyncio.run(scenario())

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

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from powercontext.builtin.inference.errors import InferenceBudgetExceededError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    BuiltinConfig,
    CaptureSource,
    GenerateExperienceRequest,
    GenerateSkillRequest,
    InferenceConfig,
    ListCandidatesRequest,
    RuntimeConfig,
    SkillGenerationOrigin,
    composition,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.config import GenerationOperationBudgetConfig
from powercontext.builtin.scope import ScopeDraft


@pytest.mark.parametrize("family", ["experience", "skill"])
@pytest.mark.parametrize(
    ("contents", "input_limit", "context_window", "dimension"),
    [
        (("Verified observation. " * 4_000,), 100_000, 125_000, None),
        (("Verified observation. " * 4_000,), 1_000, 125_000, "input_tokens"),
        (("已验证的观察。" * 6_000,), None, 32_768, "context_tokens"),
        (("Verified observation. " * 2_000,) * 2, 14_000, 125_000, "input_tokens"),
    ],
    ids=["fits-in-full", "input-overflow", "context-overflow", "combined-overflow"],
)
def test_explicit_generation_admits_the_complete_request(
    monkeypatch, family, contents, input_limit, context_window, dimension
) -> None:
    sent = []

    async def respond(messages, info):
        sent.append(messages)
        return ModelResponse(parts=[TextPart('{"proposal":null}')], usage=RequestUsage(input_tokens=1, output_tokens=1))

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    operation = f"{family}.generate"

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(),
            inference=InferenceConfig(
                generation_model="test",
                generation_model_context_window_tokens=context_window,
                generation_operation_budgets={
                    operation: GenerationOperationBudgetConfig(input_tokens_limit=input_limit)
                },
            ),
            runtime=RuntimeConfig(
                artifact_processing_families=(),
                memory_schedule_seconds=None,
                experience_schedule_seconds=None,
                profile_schedule_enabled=False,
                dream_enabled=False,
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Budget", summary="Explicit generation budget", idempotency_key="budget")
                )
            ).scope_id
            receipts = await runtime.sources.for_scope(scope).capture_many(
                tuple(
                    CaptureSource(source_id=f"task-{index}", content=content, metadata={})
                    for index, content in enumerate(contents)
                )
            )

            async def generate(refs):
                if family == "experience":
                    return await runtime.experience.for_scope(scope).generate(GenerateExperienceRequest(sources=refs))
                return await runtime.skill.for_scope(scope).generate(
                    GenerateSkillRequest(origin=SkillGenerationOrigin.SOURCE, sources=refs)
                )

            refs = tuple(receipt.source_ref for receipt in receipts)
            if len(refs) > 1:
                # Each Source fits alone; the selected set must still be admitted as one complete request.
                for ref in refs:
                    assert not (await generate((ref,))).generated
                assert len(sent) == len(refs)
                sent.clear()
            if dimension is None:
                assert not (await generate(refs)).generated
                assert len(sent) == 1
                prompt = next(
                    part.content for message in sent[0] for part in message.parts if isinstance(part, UserPromptPart)
                )
                evidence = json.loads(prompt)["evidence"]
                assert [json.loads(item["content"])["content"] for item in evidence] == list(contents)
            else:
                with pytest.raises(InferenceBudgetExceededError) as rejected:
                    await generate(refs)
                assert rejected.value.decision.operation == operation
                assert rejected.value.decision.dimension == dimension
                assert rejected.value.requests_sent == 0
                assert sent == []
            assert not (await runtime.review.for_scope(scope).list(ListCandidatesRequest())).candidates

    asyncio.run(scenario())

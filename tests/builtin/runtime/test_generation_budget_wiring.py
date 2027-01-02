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

"""A configured allowance reaches the business pipelines, and rejection sends nothing."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from powercontext.builtin.artifacts.profile.service import _generate_within_budget
from powercontext.builtin.inference import InferenceBudgetExceededError
from powercontext.builtin.inference.budget import RequestEstimate, admit_request
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import (
    BuiltinConfig,
    CaptureSource,
    GenerateSkillRequest,
    SkillGenerationOrigin,
    composition,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.config import (
    GenerationOperationBudgetConfig,
    GenerationRequestBudgetConfig,
    InferenceConfig,
    RuntimeConfig,
)
from powercontext.builtin.scope import ScopeDraft


def test_atomic_extraction_rejects_before_dispatch_when_the_payload_does_not_fit(monkeypatch, tmp_path) -> None:
    sent: list[Any] = []

    async def respond(messages, info):
        sent.append(messages)
        return ModelResponse(parts=[TextPart('{"candidates":[]}')], usage=RequestUsage(input_tokens=1, output_tokens=1))

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'extract-budget.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_request_budget=GenerationRequestBudgetConfig(input_tokens_limit=1_000),
                generation_operation_budgets={
                    "atomic_memory.extract": GenerationOperationBudgetConfig(input_tokens_limit=50)
                },
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="extract-budget", summary="extract-budget", idempotency_key="extract-budget")
                )
            ).scope_id
            for index in range(3):
                await runtime.sources.for_scope(scope).capture(
                    CaptureSource(
                        source_id=f"turn-{index}",
                        content="Use migration tests.",
                        metadata={"note": "preserve evidence; " * 120},
                    )
                )
            with pytest.raises(InferenceBudgetExceededError) as rejected:
                await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert rejected.value.decision.operation == "atomic_memory.extract"
            assert rejected.value.decision.dimension == "input_tokens"
            assert rejected.value.decision.limit_value == 50

    asyncio.run(scenario())

    assert sent == []


class _BudgetedProfileGenerator:
    """Admits a Profile request only while it holds at most ``max_sources`` Sources."""

    def __init__(self, max_sources: int) -> None:
        self.max_sources = max_sources
        self.calls: list[int] = []

    async def generate(self, value):
        self.calls.append(len(value.sources))
        if len(value.sources) <= self.max_sources:
            return "# Profile"
        raise rejected_profile_request()


def rejected_profile_request() -> InferenceBudgetExceededError:
    config = InferenceConfig(
        generation_model="test",
        generation_request_budget=GenerationRequestBudgetConfig(input_tokens_limit=100),
        generation_operation_budgets={"profile.generate": GenerationOperationBudgetConfig(input_tokens_limit=10)},
    )
    budget = config.generation_budget("profile.generate")
    estimate = RequestEstimate(
        estimated_input_tokens=10_000,
        estimator=budget.estimator,
        scope="complete_request",
    )
    return InferenceBudgetExceededError(admit_request(budget, estimate, operation="profile.generate"))


def _window(count: int) -> tuple[Any, ...]:
    return tuple(
        SimpleNamespace(
            journal_position=index + 1,
            value=SimpleNamespace(model_dump_json=lambda index=index: '{"content":"evidence"}'),
        )
        for index in range(count)
    )


def test_profile_generation_shrinks_the_window_instead_of_failing() -> None:
    generator = _BudgetedProfileGenerator(max_sources=2)

    async def scenario():
        return await _generate_within_budget(generator, _window(4), previous_content="# Profile")

    evidence, through, markdown = asyncio.run(scenario())

    assert generator.calls == [4, 2]
    assert len(evidence) == 2
    assert through == 2
    assert markdown == "# Profile"


def test_profile_generation_rejects_a_single_source_that_does_not_fit() -> None:
    generator = _BudgetedProfileGenerator(max_sources=0)

    async def scenario():
        return await _generate_within_budget(generator, _window(2), previous_content=None)

    with pytest.raises(InferenceBudgetExceededError):
        asyncio.run(scenario())
    assert generator.calls == [2, 1]


def test_rerank_admits_against_the_declared_endpoint_capacity(monkeypatch, tmp_path) -> None:
    sent: list[Any] = []

    async def respond(messages, info):
        sent.append(messages)
        return ModelResponse(
            parts=[TextPart('{"selected_ranks":[1]}')], usage=RequestUsage(input_tokens=1, output_tokens=1)
        )

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'rerank-budget.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                rerank_model="test/rerank",
                rerank_context_window_tokens=200,
                rerank_request_budget=GenerationRequestBudgetConfig(
                    input_tokens_limit=10,
                    output_reserve_tokens=1,
                ),
            ),
            runtime=RuntimeConfig(memory_rerank_enabled=True),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="rerank-budget", summary="rerank-budget", idempotency_key="rerank-budget")
                )
            ).scope_id
            await runtime.records.for_scope(scope).create_artifact(
                "atomic-memory", ArtifactWrite(content={"kind": "decision", "text": "Candidate 1"})
            )
            with pytest.raises(InferenceBudgetExceededError) as rejected:
                await runtime.atomic_memory.for_scope(scope).search("Candidate", limit=1, mode="text")
            assert rejected.value.decision.operation == "memory.rerank"
            assert rejected.value.decision.dimension == "input_tokens"

    asyncio.run(scenario())

    assert sent == []


def test_operation_request_limit_is_enforced_by_the_composed_skill_generator(monkeypatch, tmp_path) -> None:
    calls = []

    async def respond(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart('{"proposal":"invalid"}')])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        from powercontext.builtin.inference.errors import InferenceError

        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'skill-requests.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_operation_budgets={"skill.generate": GenerationOperationBudgetConfig(max_requests=1)},
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="skill-requests", summary="skill-requests", idempotency_key="skill-requests")
                )
            ).scope_id
            captured = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="e", content="Fact", metadata={})
            )
            with pytest.raises(InferenceError):
                await runtime.skill.for_scope(scope).generate(
                    GenerateSkillRequest(
                        origin=SkillGenerationOrigin.SOURCE,
                        sources=(captured.source_ref,),
                        artifacts=(),
                    )
                )

    asyncio.run(scenario())
    assert len(calls) == 1


def test_operation_timeout_is_enforced_by_the_composed_skill_generator(monkeypatch, tmp_path) -> None:
    from powercontext.builtin.inference import InferenceTimeoutError

    async def respond(messages, info):
        await asyncio.sleep(0.5)
        return ModelResponse(parts=[TextPart('{"proposal":null}')])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'skill-timeout.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_operation_budgets={"skill.generate": GenerationOperationBudgetConfig(timeout_seconds=0.05)},
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="skill-timeout", summary="skill-timeout", idempotency_key="skill-timeout")
                )
            ).scope_id
            captured = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="e", content="Fact", metadata={})
            )
            with pytest.raises(InferenceTimeoutError):
                await runtime.skill.for_scope(scope).generate(
                    GenerateSkillRequest(
                        origin=SkillGenerationOrigin.SOURCE,
                        sources=(captured.source_ref,),
                        artifacts=(),
                    )
                )

    asyncio.run(scenario())


def test_profile_retry_growth_does_not_start_a_new_generation() -> None:
    from pydantic_ai.messages import UserPromptPart

    from powercontext.builtin.artifacts.profile.generation import LLMProfileGenerator
    from powercontext.builtin.artifacts.profile.service import ProfileGenerationInput, ProfileGenerationOutput
    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator

    calls = []

    async def respond(messages, info):
        payloads = [part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart)]
        calls.append(len(json.loads(payloads[-1])["sources"]))
        return ModelResponse(
            parts=[TextPart(json.dumps({"content": ["X" * 10_000]}))],
            usage=RequestUsage(input_tokens=10, output_tokens=100),
        )

    async def scenario():
        raw = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Update profile",
            input_type=ProfileGenerationInput,
            output_type=ProfileGenerationOutput,
            budget=InferenceConfig(
                generation_request_budget=GenerationRequestBudgetConfig(input_tokens_limit=1500)
            ).generation_budget("profile.generate"),
            operation="profile.generate",
            limits=InferenceLimits(max_requests=2),
        )
        with pytest.raises(InferenceBudgetExceededError) as rejected:
            await _generate_within_budget(LLMProfileGenerator(raw), _window(4), None)
        assert rejected.value.decision.phase == "retry_dispatch"
        assert rejected.value.requests_sent == 1
        assert rejected.value.usage is not None
        assert rejected.value.usage.requests == 1

    asyncio.run(scenario())
    assert calls == [4]


def test_profile_local_reselection_shares_one_deadline() -> None:
    from powercontext.builtin.inference import InferenceTimeoutError

    class SlowSelection(_BudgetedProfileGenerator):
        timeout_seconds = 0.05

        async def generate(self, value):
            await asyncio.sleep(0.03)
            return await super().generate(value)

    async def scenario():
        with pytest.raises(InferenceTimeoutError):
            await _generate_within_budget(SlowSelection(max_sources=1), _window(4), None)

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["atomic_memory.extract", "atomic_memory.reconcile"])
def test_one_pass_turn_uses_its_operation_request_and_output_limits(monkeypatch, tmp_path, operation) -> None:
    from powercontext.builtin.inference import InferenceError

    calls: list[dict[str, Any] | None] = []
    step1_reply = json.dumps({
        "items": [{"memory": "Migration rule", "details": ["Use migration tests."], "query": "migration"}]
    })

    async def respond(messages, info):
        calls.append(info.model_settings)
        if operation == "atomic_memory.reconcile" and len(calls) == 1:
            return ModelResponse(parts=[TextPart(step1_reply)])
        return ModelResponse(parts=[TextPart("invalid reply")])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'one-pass-{operation}.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_operation_budgets={
                    operation: GenerationOperationBudgetConfig(max_requests=1, output_tokens_limit=128)
                },
            ),
            runtime=RuntimeConfig(atomic_memory_processing_mode="one_pass"),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="one-pass-limit", summary="one-pass-limit", idempotency_key="one-pass-limit")
                )
            ).scope_id
            await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="turn-1", content="Use migration tests.", metadata={})
            )
            with pytest.raises(InferenceError):
                await runtime.atomic_memory.for_scope(scope).flush(limit=1)

    asyncio.run(scenario())
    expected_calls = 1 if operation == "atomic_memory.extract" else 2
    assert len(calls) == expected_calls
    target_settings = calls[-1]
    assert target_settings is not None
    assert target_settings["max_tokens"] == 128


def test_one_pass_reconciliation_admits_the_prior_conversation(monkeypatch, tmp_path) -> None:
    calls: list[Any] = []
    oversized_step1_reply = json.dumps({
        "items": [{"memory": "Migration rule", "details": ["detail " * 800], "query": "migration"}]
    })

    async def respond(messages, info):
        calls.append(messages)
        if len(calls) == 1:
            return ModelResponse(parts=[TextPart(oversized_step1_reply)])
        # One-pass falls back to per-candidate extraction when step 2 + prior conversation exceeds reconcile budget.
        return ModelResponse(
            parts=[
                TextPart(
                    json.dumps({
                        "candidates": [
                            {
                                "kind": "fact",
                                "text": "Use migration tests.",
                                "description": "Migration testing rule.",
                                "evidence_ids": ["source:1"],
                            }
                        ]
                    })
                )
            ]
        )

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'one-pass-reconcile.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_operation_budgets={
                    "atomic_memory.reconcile": GenerationOperationBudgetConfig(input_tokens_limit=500)
                },
            ),
            runtime=RuntimeConfig(
                atomic_memory_processing_mode="one_pass",
                atomic_memory_related_mode="fts",
                atomic_memory_related_fts_fallback=True,
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="one-pass-budget", summary="one-pass-budget", idempotency_key="one-pass-budget")
                )
            ).scope_id
            await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="turn-1", content="Use migration tests.", metadata={})
            )
            await runtime.records.for_scope(scope).create_artifact(
                "atomic-memory",
                ArtifactWrite(
                    content={"kind": "decision", "text": "Existing migration tests rule. " + "history " * 400}
                ),
            )
            with pytest.raises(InferenceBudgetExceededError) as rejected:
                await runtime.atomic_memory.for_scope(scope).flush(limit=2)
            assert rejected.value.decision.operation == "atomic_memory.reconcile"
            assert rejected.value.requests_sent == 0

    asyncio.run(scenario())
    # Step 1 ran once in one-pass; step 2 was never dispatched because the prior conversation exceeded
    # atomic_memory.reconcile's budget, and fallback reconciliation also rejected before dispatch.
    assert len(calls) == 2
    # Every model call was a single-turn request (no second conversation turn carrying the step-1 history).
    assert all(len(messages) == 1 for messages in calls)

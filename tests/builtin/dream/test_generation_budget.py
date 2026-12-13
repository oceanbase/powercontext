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
from contextlib import AsyncExitStack

import anthropic._base_client as anthropic_client
import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from powercontext.builtin.dream.generation import DreamGenerationInput, LLMDreamGenerator
from powercontext.builtin.dream.models import DreamBudget, DreamPlan
from powercontext.builtin.evidence.models import EvidenceProjection
from powercontext.builtin.inference import InferenceBudgetExceededError
from powercontext.builtin.inference.budget import EffectiveRequestBudget
from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator
from powercontext.builtin.inference.request_accounting import BudgetedModel
from powercontext.builtin.runtime import composition
from powercontext.builtin.runtime.config import GenerationRequestBudgetConfig, InferenceConfig


def _deployment_budget(input_tokens_limit: int | None) -> EffectiveRequestBudget:
    config = InferenceConfig(
        generation_model="test/model",
        generation_request_budget=GenerationRequestBudgetConfig(input_tokens_limit=input_tokens_limit),
    )
    return config.generation_deployment_budget


def _dream_input() -> DreamGenerationInput:
    return DreamGenerationInput(
        operation="revise_profile",
        target_evidence_id=None,
        evidence=EvidenceProjection(evidence=(), root_groups=()),
    )


def _generator(model: FunctionModel, budget: EffectiveRequestBudget | None) -> LLMDreamGenerator:
    return LLMDreamGenerator(
        {
            "revise_profile": PydanticAIStructuredGenerator(
                model=BudgetedModel(model),
                instructions="Review the artifact evidence and propose one change.",
                input_type=DreamGenerationInput,
                output_type=DreamPlan,
                limits=InferenceLimits(timeout_seconds=30.0, max_requests=1),
                model_settings={},
                name="artifact_dreaming",
            )
        },
        config_id="test-config",
        budget=budget,
    )


def test_dream_generation_is_rejected_before_any_provider_call() -> None:
    calls: list[object] = []

    def handler(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart(content="{}")])

    generator = _generator(FunctionModel(handler), _deployment_budget(10))

    async def scenario():
        return await generator.generate(_dream_input())

    with pytest.raises(InferenceBudgetExceededError) as rejected:
        asyncio.run(scenario())

    assert rejected.value.decision.operation == "revise_profile"
    assert rejected.value.decision.dimension == "input_tokens"
    assert rejected.value.decision.phase == "initial_dispatch"
    assert calls == []


def test_dream_generation_without_deployment_capacity_reaches_the_model() -> None:
    calls: list[object] = []

    def handler(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart(content="{}")])

    generator = _generator(FunctionModel(handler), _deployment_budget(None))

    async def scenario():
        return await generator.generate(_dream_input())

    with pytest.raises(Exception) as rejected:
        asyncio.run(scenario())

    assert not isinstance(rejected.value, InferenceBudgetExceededError)
    assert len(calls) == 1


def test_anthropic_dream_uses_prompted_output_for_prompt_demonstrations(monkeypatch: pytest.MonkeyPatch) -> None:
    http = vars(anthropic_client).get("httpx") or vars(anthropic_client)["httpx2"]
    model_name = "claude-sonnet-5-5"
    plan = {
        "outcome": "proposed",
        "intent": "correct",
        "reason": "Use the approved example.",
        "evidence_ids": ["source-1"],
        "proposal": {
            "schema_version": "powercontext.prompt.v1",
            "mode": "custom",
            "instructions": "Summarize the input.",
            "demonstrations": [{"input": {"items": [{"text": "input"}]}, "expected_output": ["summary"]}],
        },
    }
    requests: list[dict[str, object]] = []

    def respond(request: http.Request) -> http.Response:
        body = json.loads(request.content)
        requests.append(body)
        output = {"outcome": "no_change", "reason": "Already correct."} if body.get("output_config") else plan
        return http.Response(
            200,
            json={
                "id": "msg_dream",
                "type": "message",
                "role": "assistant",
                "model": model_name,
                "content": [{"type": "text", "text": json.dumps(output)}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        )

    async def scenario() -> None:
        async with AsyncExitStack() as resources:
            client = await resources.enter_async_context(http.AsyncClient(transport=http.MockTransport(respond)))
            model = AnthropicModel(model_name, provider=AnthropicProvider(api_key="fixture", http_client=client))
            assert model.profile.get("supports_json_schema_output")

            async def open_model(*args, **kwargs):
                return model, model

            monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
            generator = await composition._dream_generator(
                InferenceConfig(generation_model=f"anthropic:{model_name}"),
                DreamBudget(max_output_tokens=512),
                resources,
                None,
            )
            assert generator is not None
            evidence = EvidenceProjection(evidence=(), root_groups=())
            prompt = await generator.generate(
                DreamGenerationInput(operation="revise_prompt", target_evidence_id=None, evidence=evidence)
            )
            memory = await generator.generate(
                DreamGenerationInput(operation="revise_memory", target_evidence_id=None, evidence=evidence)
            )
            assert prompt.output.model_dump(mode="json") == plan
            assert memory.output.outcome == "no_change"

    asyncio.run(scenario())
    assert len(requests) == 2
    assert "output_config" not in requests[0]
    assert "output_config" in requests[1]
    assert [request["max_tokens"] for request in requests] == [512, 512]

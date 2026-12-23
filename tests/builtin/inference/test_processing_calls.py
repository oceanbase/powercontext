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

"""Only final, attributable model outcomes may affect processing admission."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx2
import pytest
import time_machine
from openai import AsyncOpenAI
from pydantic import BaseModel
from pydantic_ai import Embedder
from pydantic_ai.embeddings import TestEmbeddingModel
from pydantic_ai.exceptions import ModelConnectionError, ModelContextWindowExceededError, ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.openai import OpenAIProvider

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.inference import (
    InferenceBudgetExceededError,
    InferenceError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
    processing_calls,
)
from powercontext.builtin.inference.budget import EmbeddingBudget
from powercontext.builtin.inference.minimax import MiniMaxEmbeddingModel
from powercontext.builtin.inference.models import ConversationTurn
from powercontext.builtin.inference.processing_calls import bind_processing_calls
from powercontext.builtin.inference.pydantic_ai import (
    InferenceLimits,
    PydanticAIConversationGenerator,
    PydanticAIEmbeddingModel,
    PydanticAIStructuredGenerator,
)
from powercontext.builtin.inference.usage import generation_deadline
from powercontext.builtin.plugins.storage import ServerModels
from powercontext.builtin.runtime import processing_recovery
from powercontext.builtin.runtime.config import GenerationRequestBudgetConfig, InferenceConfig
from powercontext.plugins import ChatMessage
from tests.builtin.runtime.recovery_helpers import RecoveryClock, open_recovery


class _Value(BaseModel):
    value: str


@pytest.mark.parametrize(
    ("provider_error", "expected"),
    [
        (ModelHTTPError(503, "test"), ("unavailable", None)),
        (ModelHTTPError(429, "test", headers={"retry-after": "57"}), ("rate_limit", 57)),
        (ModelHTTPError(503, "test", retry_after=3000), ("unavailable", 1800)),
        (ModelHTTPError(429, "test", {"error": {"code": "insufficient_quota"}}), ("configuration", None)),
        (
            ModelHTTPError(429, "test", provider_error_code="insufficient_quota", retry_after=3000),
            ("configuration", 1800),
        ),
        (ModelHTTPError(401, "test", provider_error_code="invalid_api_key"), ("configuration", None)),
        (ModelHTTPError(404, "test", provider_error_code="model_not_found"), ("configuration", None)),
        (
            ModelHTTPError(400, "test", {"error": {"code": "unsupported_parameter", "param": "temperature"}}),
            ("configuration", None),
        ),
        (ModelHTTPError(400, "test", {"error": {"code": "unsupported_parameter", "param": "tools"}}), None),
        (ModelHTTPError(403, "test", {"message": "invalid_api_key"}), None),
        (ModelHTTPError(400, "test", provider_error_code="context_length_exceeded"), ("input_rejected", None)),
        (ModelHTTPError(422, "test", {"error": {"code": "context_window_exceeded"}}), ("input_rejected", None)),
        (ModelContextWindowExceededError("test", "Private input"), ("input_rejected", None)),
        (ModelHTTPError(503, "test", in_stream=True), None),
        (ModelConnectionError("test", "no connection", phase="connect"), None),
        (ModelConnectionError("test", "no response", phase="read"), None),
    ],
)
def test_generation_counts_only_confirmed_provider_failures(provider_error, expected) -> None:
    async def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        raise provider_error

    generator = PydanticAIStructuredGenerator(
        model=FunctionModel(respond),
        instructions="Private instructions",
        input_type=_Value,
        output_type=_Value,
        operation="experience.incubate",
    )
    calls = []
    with bind_processing_calls(lambda *args: calls.append(args)), pytest.raises(InferenceError):
        asyncio.run(generator.generate(_Value(value="Private input")))
    assert [(kind, result, delay) for kind, _, result, delay in calls] == (
        [] if expected is None else [("generation", *expected)]
    )
    assert "Private" not in repr(calls)


def test_one_terminal_result_after_correction_and_distinct_stage_contracts() -> None:
    replies = iter(["invalid", '{"value":"corrected"}', "invalid", "invalid"])

    async def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(next(replies))])

    def generate(stage: str):
        adapter = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Test",
            input_type=_Value,
            output_type=_Value,
            operation="topic_memory.global",
            stage=stage,
        )
        return asyncio.run(adapter.generate(_Value(value="input")))

    calls = []
    with bind_processing_calls(lambda *args: calls.append(args)):
        assert generate("global").usage.requests == 2
        with pytest.raises(InvalidInferenceOutputError):
            generate("planner")
    assert [event[2] for event in calls] == ["success", "invalid_output"]
    assert calls[0][1] != calls[1][1]


def test_paused_conversation_does_not_send_or_emit_and_other_operations_are_untouched() -> None:
    events = []

    async def deny(kind: str, contract: str) -> None:
        events.append((kind, contract))
        raise InferenceUnavailableError("generate")

    model = TestModel(custom_output_text='{"value":"ok"}')
    adapter = PydanticAIConversationGenerator(model=model, operation="atomic_memory.extract")
    turn = ConversationTurn(instructions="Test", message="Question", check=str)
    with bind_processing_calls(lambda *args: events.append(args), before=deny):
        with pytest.raises(InferenceUnavailableError):
            asyncio.run(adapter.generate(turn))
        assert model.last_model_request_parameters is None
        for op in ("memory.write-gate", "memory.rerank"):
            generation = PydanticAIStructuredGenerator(
                model=model, instructions="Test", input_type=_Value, output_type=_Value, operation=op
            )
            assert asyncio.run(generation.generate(_Value(value="input"))).output.value == "ok"
    assert len(events) == 1 and events[0][0] == "generation"
    with bind_processing_calls(lambda *args: events.append(args)):
        assert asyncio.run(adapter.generate(turn)).usage.requests == 1
    assert events[-1] == (*events[0], "success", None)


def test_embedding_preflight_and_terminal_outcome_cover_the_full_batch() -> None:
    def adapter(dimensions: int) -> PydanticAIEmbeddingModel:
        return PydanticAIEmbeddingModel(
            embedder=Embedder(TestEmbeddingModel(dimensions=dimensions)),
            profile=EmbeddingProfile(profile_id="test", model="test", dimension=2),
            batch_size=1,
            budget=EmbeddingBudget(max_input_tokens_per_text=4),
        )

    attempts, calls = [], []
    with bind_processing_calls(lambda *args: calls.append(args), before=lambda *args: attempts.append(args)):
        with pytest.raises(InferenceBudgetExceededError):
            asyncio.run(adapter(2).embed(("x", "oversized" * 8)))
        assert not attempts
        result = asyncio.run(adapter(2).embed(("x", "y")))
        assert result.usage.requests == 2
        with pytest.raises(InvalidInferenceOutputError):
            asyncio.run(adapter(3).embed_query(("x",)))
    assert [event[:2] for event in calls] == attempts
    assert [(event[0], event[2]) for event in calls] == [("embedding", "success"), ("embedding", "invalid_output")]
    assert calls[0][1] != calls[1][1]


def test_managed_plugin_generation_preserves_raw_provider_failures() -> None:
    error = ModelHTTPError(503, "test", {"text": "Private"})

    async def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        raise error

    settings = SimpleNamespace(generation_timeout_seconds=30.0, generation_model_settings={})
    models = ServerModels(None, FunctionModel(respond), settings)
    calls = []
    with bind_processing_calls(lambda *args: calls.append(args)), pytest.raises(ModelHTTPError) as raised:
        asyncio.run(models.generate([ChatMessage(role="user", content="Private")]))
    assert raised.value is error
    assert len(calls) == 1 and calls[0][2] == "unavailable" and "Private" not in repr(calls)


def test_native_embedding_honors_retry_after_and_excludes_unclassified_business_errors() -> None:
    replies = iter([
        httpx2.ConnectError("local connection failure"),
        httpx2.Response(429, headers={"Retry-After": "49"}),
        httpx2.Response(200, json={"base_resp": {"status_code": 2013, "status_msg": "Private"}}),
        httpx2.Response(200, json={"vectors": [[0.6, 0.8]]}),
    ])
    calls = []

    def respond(_request: httpx2.Request) -> httpx2.Response:
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def run() -> None:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            model = MiniMaxEmbeddingModel(
                base_url="https://provider.example/v1",
                model="embo-01",
                profile=EmbeddingProfile(profile_id="test", model="test", dimension=2),
                http_client=client,
            )
            with bind_processing_calls(lambda *args: calls.append(args)):
                with pytest.raises(InferenceUnavailableError):
                    await model.embed(("offline",))
                with pytest.raises(InferenceUnavailableError):
                    await model.embed(("first",))
                with pytest.raises(InferenceUnavailableError):
                    await model.embed(("second",))
                assert (await model.embed(("third",))).vectors[0] == pytest.approx((0.6, 0.8))

    asyncio.run(run())
    assert [(kind, result, delay) for kind, _, result, delay in calls] == [
        ("embedding", "rate_limit", 49.0),
        ("embedding", "success", None),
    ]


def test_upstream_context_rejections_interrupt_an_outage_streak() -> None:
    replies = iter([503, 400] * 4 + [503, 200])

    async def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        status = next(replies)
        if status == 400:
            raise ModelHTTPError(400, "test", {"error": {"code": "context_length_exceeded"}})
        if status == 503:
            raise ModelHTTPError(503, "test")
        return ModelResponse(parts=[TextPart('{"value":"ok"}')])

    async def run() -> None:
        adapter = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Test",
            input_type=_Value,
            output_type=_Value,
            operation="profile.generate",
        )
        async with open_recovery() as controller:
            for scope in range(9):
                async with controller.invocation(str(scope)):
                    with pytest.raises(InferenceError):
                        await adapter.generate(_Value(value="input"))
            async with controller.invocation("next"):
                assert (await adapter.generate(_Value(value="input"))).output.value == "ok"

    asyncio.run(run())


def _successful_chat_response() -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "recovered",
            "object": "chat.completion",
            "created": 0,
            "model": "test",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": '{"value":"ok"}'}, "finish_reason": "stop"}
            ],
        },
    )


@pytest.mark.parametrize(("status", "failures", "cooldown"), [(503, 5, 30), (429, 1, 120)])
def test_http_service_outage_suppresses_new_requests_until_a_real_trial(
    monkeypatch, status, failures, cooldown
) -> None:
    clock = RecoveryClock(monkeypatch)
    sent = 0

    def respond(_request: httpx2.Request) -> httpx2.Response:
        nonlocal sent
        sent += 1
        if sent <= failures:
            if status == 429:
                return httpx2.Response(
                    429, json={"error": {"code": "insufficient_quota"}}, headers={"Retry-After": "120"}
                )
            return httpx2.Response(503, json={"error": {"message": "service unavailable"}})
        return _successful_chat_response()

    async def run() -> None:
        async with (
            open_recovery() as controller,
            httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client,
        ):
            sdk = AsyncOpenAI(api_key="test", http_client=client, max_retries=0)
            adapter = PydanticAIStructuredGenerator(
                model=OpenAIChatModel("test", provider=OpenAIProvider(openai_client=sdk)),
                instructions="Test",
                input_type=_Value,
                output_type=_Value,
                operation="profile.generate",
                budget=InferenceConfig(
                    generation_request_budget=GenerationRequestBudgetConfig(input_tokens_limit=1_500)
                ).generation_budget("profile.generate"),
            )
            value = _Value(value="input")
            for scope in ("a", "b", "c", "a", "b")[:failures]:
                async with controller.invocation(scope):
                    with pytest.raises(InferenceUnavailableError):
                        await adapter.generate(value)
            clock.advance(cooldown - 1)
            async with controller.invocation("next"):
                with pytest.raises(processing_recovery.ProcessingPaused):
                    await adapter.generate(value)
            assert sent == failures
            clock.advance(1)
            oversized = _Value(value="oversized " * 5_000)
            async with controller.invocation("too-large"):
                with pytest.raises(InferenceBudgetExceededError):
                    await adapter.generate(oversized)
            async with controller.invocation("trial"):
                # A shorter prefix can reach the provider on this same trial.
                with pytest.raises(InferenceBudgetExceededError):
                    await adapter.generate(oversized)
                assert sent == failures
                assert (await adapter.generate(value)).output.value == "ok"
            async with controller.invocation("resumed"):
                assert (await adapter.generate(value)).output.value == "ok"
            assert sent == failures + 2

    asyncio.run(run())


@pytest.mark.parametrize(
    ("outer_deadline", "headers"),
    [
        (True, {"Retry-After": "120"}),
        (False, {"Retry-After": "120"}),
        (True, {"retry-after-ms": "120000"}),
        (False, {"retry-after-ms": "120000", "Retry-After": "60"}),
        (True, {"retry-after-ms": "invalid", "Retry-After": "Tue Jan  1 00:02:00 2030"}),
    ],
)
@time_machine.travel("2030-01-01T00:00:00+00:00", tick=False)
def test_sdk_retry_timeout_preserves_only_the_remaining_scope_delay(monkeypatch, outer_deadline, headers) -> None:
    clock = RecoveryClock(monkeypatch)
    monkeypatch.setattr(processing_calls, "monotonic", clock.monotonic)
    sent = 0

    def respond(_request: httpx2.Request) -> httpx2.Response:
        nonlocal sent
        sent += 1
        if sent == 1:
            # Simulate 30 seconds elapsing while the SDK sleeps after this response.
            asyncio.get_running_loop().call_soon(clock.advance, 30)
            return httpx2.Response(429, json={"error": {"code": "rate_limit"}}, headers=headers)
        return _successful_chat_response()

    async def run() -> None:
        async with (
            open_recovery() as controller,
            httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client,
        ):
            sdk = AsyncOpenAI(api_key="test", http_client=client)
            model = OpenAIChatModel("test", provider=OpenAIProvider(openai_client=sdk))

            def adapter(operation: str) -> PydanticAIStructuredGenerator[_Value, _Value]:
                return PydanticAIStructuredGenerator(
                    model=model,
                    instructions="Test",
                    input_type=_Value,
                    output_type=_Value,
                    operation=operation,
                    limits=InferenceLimits(timeout_seconds=30 if outer_deadline else 2),
                )

            experience, profile = adapter("experience.incubate"), adapter("profile.generate")
            value = _Value(value="input")
            async with controller.invocation("same"):
                with pytest.raises(InferenceTimeoutError):
                    async with generation_deadline("experience.incubate", 2 if outer_deadline else None):
                        await experience.generate(value)
            async with controller.invocation("other"):
                assert (await profile.generate(value)).output.value == "ok"
            clock.advance(89)
            async with controller.invocation("same"):
                with pytest.raises(processing_recovery.ProcessingPaused):
                    await profile.generate(value)
            assert sent == 2
            clock.advance(1)
            async with controller.invocation("same"):
                assert (await profile.generate(value)).output.value == "ok"
            assert sent == 3

    asyncio.run(run())


def test_rejected_correction_after_dispatch_still_extends_a_trial(monkeypatch) -> None:
    clock = RecoveryClock(monkeypatch)
    start = clock.now

    async def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        if clock.now == start:
            raise ModelHTTPError(401, "test", provider_error_code="invalid_api_key")
        return ModelResponse(parts=[TextPart("invalid " * 5_000)])

    adapter = PydanticAIStructuredGenerator(
        model=FunctionModel(respond),
        instructions="Test",
        input_type=_Value,
        output_type=_Value,
        operation="experience.incubate",
        budget=InferenceConfig(
            generation_request_budget=GenerationRequestBudgetConfig(input_tokens_limit=1_500)
        ).generation_budget("experience.incubate"),
    )
    value = _Value(value="input")

    async def run() -> None:
        async with open_recovery() as controller:
            async with controller.invocation("outage"):
                with pytest.raises(InferenceError):
                    await adapter.generate(value)
            clock.advance(30)
            async with controller.invocation("trial"):
                with pytest.raises(InferenceBudgetExceededError) as rejected:
                    await adapter.generate(value)
            assert rejected.value.requests_sent == 1
            async with controller.invocation("next"):
                with pytest.raises(processing_recovery.ProcessingPaused):
                    await adapter.generate(value)

    asyncio.run(run())


def test_per_request_plugin_option_does_not_pause_other_generators() -> None:
    async def respond(_messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(400, "test", {"error": {"code": "unsupported_parameter", "param": "max_tokens"}})

    settings = SimpleNamespace(generation_timeout_seconds=30.0, generation_model_settings={})
    models = ServerModels(None, FunctionModel(respond), settings)
    calls = []
    with bind_processing_calls(lambda *args: calls.append(args)), pytest.raises(ModelHTTPError):
        asyncio.run(models.generate([ChatMessage(role="user", content="Private")], max_tokens=500))
    assert not calls

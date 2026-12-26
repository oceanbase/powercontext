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
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

import httpx2
import pytest
from openai import AsyncOpenAI
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic_ai import Embedder
from pydantic_ai.embeddings import (
    EmbeddingModel as PydanticAIEmbeddingModelBase,
)
from pydantic_ai.embeddings import (
    EmbeddingResult as PydanticAIEmbeddingResult,
)
from pydantic_ai.embeddings import (
    EmbeddingSettings,
    TestEmbeddingModel,
)
from pydantic_ai.embeddings.result import EmbedInputType
from pydantic_ai.exceptions import ModelContextWindowExceededError, ModelHTTPError, UsageLimitExceeded
from pydantic_ai.messages import (
    FinishReason,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters, ModelResponseState, StreamedResponse
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.instrumented import InstrumentationSettings, InstrumentedModel
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings, OpenAIResponsesModelSettings
from pydantic_ai.models.openai_codex import OpenAICodexModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.profiles import ModelProfile
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.profiles.openai_codex import openai_codex_model_profile
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openai_codex import OpenAICodexProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.prompt.models import ResolvedPrompt
from powercontext.builtin.artifacts.prompt.service import _SELECTIONS
from powercontext.builtin.inference import (
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.inference.pydantic_ai import (
    InferenceLimits,
    PydanticAIConfigurationError,
    PydanticAIEmbeddingModel,
    PydanticAIStructuredGenerator,
    StreamingAggregateModel,
    _map_error,
    probe_pydantic_ai_model,
)
from powercontext.builtin.processing_diagnostics import (
    ProcessingFailureReason,
    ProcessingStage,
    classify_processing_error,
    safe_log_fields,
)
from powercontext.server.logging import JsonFormatter


@dataclass(frozen=True, slots=True)
class Question:
    value: str


@dataclass(frozen=True, slots=True)
class Answer:
    value: str


# Nested on purpose: retry feedback only carries the raw model output when the validation
# error location is longer than one element, which a flat output type cannot produce.
@dataclass(frozen=True, slots=True)
class Candidate:
    text: str
    intent: str


@dataclass(frozen=True, slots=True)
class Proposal:
    candidates: tuple[Candidate, ...]


TEST_PROFILE = EmbeddingProfile(
    profile_id="test-v1",
    model="test:test",
    dimension=3,
    distance="l2",
    normalization="none",
)


class ResultEmbeddingModel(PydanticAIEmbeddingModelBase):
    def __init__(
        self,
        embeddings: Sequence[Sequence[float]],
        *,
        returned_inputs: Sequence[str] | None = None,
        error: Exception | None = None,
    ) -> None:
        super().__init__()
        self._embeddings = embeddings
        self._returned_inputs = returned_inputs
        self._error = error

    @property
    def model_name(self) -> str:
        return "result-model"

    @property
    def system(self) -> str:
        return "test"

    async def embed(
        self,
        inputs: str | Sequence[str],
        *,
        input_type: EmbedInputType,
        settings: EmbeddingSettings | None = None,
    ) -> PydanticAIEmbeddingResult:
        prepared, _ = self.prepare_embed(inputs, settings)
        if self._error is not None:
            raise self._error
        return PydanticAIEmbeddingResult(
            embeddings=self._embeddings,
            inputs=prepared if self._returned_inputs is None else self._returned_inputs,
            input_type=input_type,
            model_name=self.model_name,
            provider_name=self.system,
        )


class RecordingEmbeddingModel(PydanticAIEmbeddingModelBase):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, ...]] = []
        self.input_types: list[EmbedInputType] = []

    @property
    def model_name(self) -> str:
        return "recording-model"

    @property
    def system(self) -> str:
        return "test"

    async def embed(
        self,
        inputs: str | Sequence[str],
        *,
        input_type: EmbedInputType,
        settings: EmbeddingSettings | None = None,
    ) -> PydanticAIEmbeddingResult:
        prepared, _ = self.prepare_embed(inputs, settings)
        self.calls.append(tuple(prepared))
        self.input_types.append(input_type)
        return PydanticAIEmbeddingResult(
            embeddings=((1.0, 2.0, 3.0),) * len(prepared),
            inputs=prepared,
            input_type=input_type,
            model_name=self.model_name,
            provider_name=self.system,
            usage=RequestUsage(input_tokens=len(prepared)),
        )


def test_structured_generator_binds_schema_and_usage() -> None:
    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=TestModel(custom_output_text='{"value":"durable preference"}'),
            instructions="Return the durable value.",
            input_type=Question,
            output_type=Answer,
        )

        result = await generator.generate(Question("I prefer aisle seats."))

        assert result.output == Answer("durable preference")
        assert result.usage.requests == 1
        assert result.usage.input_tokens is not None
        assert result.usage.output_tokens is not None

    asyncio.run(scenario())


@pytest.mark.parametrize("conversation", [False, True])
@pytest.mark.parametrize(
    ("source", "expected_input"),
    [("sdk", 20), ("provider", 22), ("error", 23), ("provider-and-error", 22)],
)
def test_exhausted_output_corrections_report_usage_once(conversation: bool, source: str, expected_input: int) -> None:
    from powercontext.builtin.inference.models import ConversationTurn, InferenceUsage
    from powercontext.builtin.inference.pydantic_ai import PydanticAIConversationGenerator
    from powercontext.builtin.inference.usage import (
        UsageReportingStructuredGenerator,
        bind_usage_reporter,
        record_approved_usage,
    )
    from powercontext.builtin.statistics import ModelUsagePurpose

    reported = []

    async def report(purpose, operation, usage):
        reported.append((usage.requests, usage.input_tokens, usage.output_tokens))

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if source in {"provider", "provider-and-error"}:
            record_approved_usage(InferenceUsage(requests=1, input_tokens=11, output_tokens=4))
        return ModelResponse(
            parts=[TextPart('{"value":"invalid"}')], usage=RequestUsage(input_tokens=10, output_tokens=4)
        )

    def reject(*args) -> None:
        error = InvalidInferenceOutputError("test", "invalid assignment")
        if source in {"error", "provider-and-error"}:
            error.usage = InferenceUsage(requests=2, input_tokens=23, output_tokens=8)
        raise error

    model = FunctionModel(respond)
    limits = InferenceLimits(max_requests=2)
    with (
        bind_usage_reporter(report, generation_purpose=ModelUsagePurpose.TOPIC_MEMORY_GENERATION),
        pytest.raises(InvalidInferenceOutputError, match="invalid assignment"),
    ):
        if conversation:
            turns = PydanticAIConversationGenerator(model=model, limits=limits)
            turn = ConversationTurn(instructions="Return one value.", message="evidence", check=reject)
            asyncio.run(UsageReportingStructuredGenerator(turns).generate(turn))
        else:
            structured = PydanticAIStructuredGenerator(
                model=model,
                instructions="Return one value.",
                input_type=Question,
                output_type=Answer,
                output_check=reject,
                limits=limits,
            )
            asyncio.run(UsageReportingStructuredGenerator(structured).generate(Question("evidence")))

    assert reported == [(2, expected_input, 8)]


@pytest.mark.parametrize("first", ['{"value":"invalid"}', "{}"], ids=["domain-then-schema", "schema-only"])
def test_schema_failure_retains_both_responses_once(first: str) -> None:
    responses = iter(((first, 10, 4), ("{}", 13, 2)))

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        text, prompt, completion = next(responses)
        return ModelResponse(parts=[TextPart(text)], usage=RequestUsage(input_tokens=prompt, output_tokens=completion))

    def reject(question: Question, answer: Answer) -> None:
        raise InvalidInferenceOutputError("test", "invalid assignment")

    generator = PydanticAIStructuredGenerator(
        model=FunctionModel(respond),
        instructions="Return one value.",
        input_type=Question,
        output_type=Answer,
        output_check=reject,
        limits=InferenceLimits(max_requests=2),
    )
    with pytest.raises(InvalidInferenceOutputError) as error:
        asyncio.run(generator.generate(Question("evidence")))

    diagnostics = classify_processing_error(error.value)
    assert diagnostics is not None and diagnostics.reason is ProcessingFailureReason.SCHEMA_INVALID
    usage = error.value.usage
    assert usage is not None
    assert (usage.requests, usage.input_tokens, usage.output_tokens) == (2, 23, 6)


def test_structured_generator_passes_explicit_model_settings() -> None:
    observed_temperatures: list[float | None] = []

    async def record_settings(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages
        observed_temperatures.append(None if info.model_settings is None else info.model_settings.get("temperature"))
        return ModelResponse(parts=[TextPart('{"value":"stable"}')])

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(record_settings),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            model_settings={"temperature": 0.0},
        )

        result = await generator.generate(Question("bounded evidence"))

        assert result.output == Answer("stable")
        assert observed_temperatures == [0.0]

    asyncio.run(scenario())


def test_structured_generator_applies_a_bound_deployment_system_prompt() -> None:
    observed: list[str | None] = []

    async def record_instructions(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages
        observed.append(info.instructions)
        return ModelResponse(parts=[TextPart('{"value":"stable"}')])

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(record_instructions),
            instructions="Built-in instructions.",
            input_type=Question,
            output_type=Answer,
            prompt_key="memory.extract",
        )
        selection = ResolvedPrompt(
            scope_id="scope-a",
            key="memory.extract",
            definition_version="powercontext.prompt.memory.extract.v1",
            builtin_version="powercontext.prompt.memory.extract.v1",
            selection="built_in",
            artifact=None,
            selected_version="deployment-baseline@2",
            system_prompt_id="deployment-baseline",
            compiled_digest="0" * 64,
            instructions="",
            demonstrations=(),
            compiled_instructions="Deployment instructions.",
        )
        token = _SELECTIONS.set((selection,))
        try:
            result = await generator.generate(Question("bounded evidence"))
        finally:
            _SELECTIONS.reset(token)

        assert result.output == Answer("stable")
        assert observed[0] is not None
        assert observed[0].startswith("Deployment instructions.")
        assert "Built-in instructions." not in observed[0]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("model_name", "overrides", "profile"),
    [
        ("o3", {"max_tokens": 512}, None),
        ("gpt-4o", {"max_tokens": 512}, None),
        # Non-Anthropic adapters must not inherit Anthropic's default max_tokens.
        ("gpt-4o", {}, None),
        ("gpt-5.1", {}, None),
        ("gpt-5.1", {"openai_reasoning_effort": "low"}, None),
        ("gpt-5.1", {"openai_reasoning_effort": "none"}, None),
        ("gpt-5.1", {"thinking": "medium"}, None),
        ("gpt-5.1", {"thinking": False}, None),
        ("gpt-5.1", {"openai_reasoning_effort": "none", "thinking": "medium"}, None),
        # Reasons by default but can turn reasoning off.
        ("gpt-5.5", {}, None),
        ("gpt-5.5", {"thinking": False}, None),
        # Pinned accepted efforts decide whether reasoning can be turned off.
        ("gpt-5.1", {}, OpenAIModelProfile(openai_reasoning_efforts=frozenset({"low", "medium", "high"}))),
        # The profile's unsupported settings are dropped from the request.
        ("gpt-4o", {"max_tokens": 512}, openai_codex_model_profile("gpt-4o")),
    ],
)
@pytest.mark.filterwarnings("ignore:Sampling parameters.*:UserWarning")
def test_structured_generator_receipt_uses_reasoning_provider_settings(
    model_name: str, overrides: OpenAIChatModelSettings, profile: ModelProfile | None
) -> None:
    requests: list[dict[str, object]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "receipt-settings",
                "object": "chat.completion",
                "created": 0,
                "model": model_name,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"value":"stable"}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    async def scenario() -> None:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            settings: OpenAIChatModelSettings = {"temperature": 0.0, "top_p": 0.2}
            settings.update(overrides)
            generator = PydanticAIStructuredGenerator(
                model=OpenAIChatModel(
                    model_name, provider=OpenAIProvider(api_key="test", http_client=client), profile=profile
                ),
                instructions="Return a value.",
                input_type=Question,
                output_type=Answer,
                model_settings=settings,
            )
            result = await generator.generate(Question("settings evidence"))
            assert result.output == Answer("stable")
            effective = cast(dict[str, object], generator.receipt_configuration()["effective_settings"])
            sent = requests[0]
            for key in ("temperature", "top_p"):
                assert (key in effective) == (key in sent)
                assert effective.get(key) == sent.get(key)
            assert ("max_tokens" in effective) == ("max_completion_tokens" in sent)
            assert effective.get("max_tokens") == sent.get("max_completion_tokens")

    asyncio.run(scenario())


@pytest.mark.parametrize("model_name", ["gpt-4o", "gpt-5.1"])
# Reasoning that keeps sampling must not keep settings the backend rejects.
@pytest.mark.parametrize("overrides", [{}, {"openai_reasoning_effort": "none"}])
@pytest.mark.filterwarnings("ignore:Sampling parameters.*:UserWarning")
def test_structured_generator_receipt_omits_settings_the_codex_backend_rejects(
    model_name: str, overrides: OpenAIResponsesModelSettings
) -> None:
    requests: list[dict[str, object]] = []
    defaults = {"item_id": "msg", "output_index": 0, "content_index": 0, "sequence_number": 0}
    events = [
        {**defaults, "type": "response.output_text.delta", "delta": '{"value":"stable"}'},
        {
            **defaults,
            "type": "response.completed",
            "response": {
                "id": "resp",
                "model": model_name,
                "status": "completed",
                "output": [],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
    ]
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, content=stream, headers={"content-type": "text/event-stream"})

    async def scenario() -> None:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            settings: OpenAIResponsesModelSettings = {"temperature": 0.0, "top_p": 0.2, "max_tokens": 512}
            settings.update(overrides)
            provider = OpenAICodexProvider(openai_client=AsyncOpenAI(api_key="test", http_client=client))
            generator = PydanticAIStructuredGenerator(
                model=OpenAICodexModel(model_name, provider=provider),
                instructions="Return a value.",
                input_type=Question,
                output_type=Answer,
                model_settings=settings,
            )
            result = await generator.generate(Question("settings evidence"))
            assert result.output == Answer("stable")
            effective = cast(dict[str, object], generator.receipt_configuration()["effective_settings"])
            sent = requests[0]
            for key, wire_key in (
                ("temperature", "temperature"),
                ("top_p", "top_p"),
                ("max_tokens", "max_output_tokens"),
            ):
                assert key not in effective
                assert wire_key not in sent

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("model_name", "overrides", "sends_sampling", "wrapped"),
    [
        ("claude-sonnet-5-5", {"max_tokens": 512}, False, False),
        ("claude-sonnet-4-5", {"max_tokens": 512}, True, False),
        # Without max_tokens the adapter sends its own default, raised to leave room for a thinking budget.
        ("claude-opus-4-1", {}, True, False),
        ("claude-opus-4-1", {"thinking": "high"}, True, False),
        ("claude-opus-4-1", {"anthropic_thinking": {"type": "enabled", "budget_tokens": 12000}}, True, False),
        ("claude-opus-4-1", {"extra_body": {"thinking": {"type": "enabled", "budget_tokens": 8000}}}, True, False),
        # Current models default to their output limit, which the adapter must stream.
        ("claude-haiku-4-5", {}, True, False),
        # Models without a documented output limit fall back to the adapter's default (16384).
        ("claude-custom-future", {}, True, False),
        # Adaptive thinking has no budget to make room for.
        ("claude-sonnet-4-6", {"thinking": "high"}, True, False),
        # Composition wraps the adapter for streaming and instrumentation.
        ("claude-sonnet-4-6", {}, True, True),
    ],
)
@pytest.mark.filterwarnings("ignore:Sampling parameters.*:UserWarning")
def test_structured_generator_receipt_uses_anthropic_adapter_settings(
    model_name: str, overrides: AnthropicModelSettings, sends_sampling: bool, wrapped: bool
) -> None:
    # Use whichever HTTP library the installed Anthropic SDK builds its clients on
    # (``httpx`` for 0.117, ``httpx2`` for newer releases); importability alone is
    # not enough because other packages can pull in ``httpx2`` too.
    import anthropic._base_client as _anthropic_client

    _http = vars(_anthropic_client).get("httpx") or vars(_anthropic_client)["httpx2"]
    requests: list[dict[str, object]] = []

    message = {
        "id": "msg_receipt",
        "type": "message",
        "role": "assistant",
        "model": model_name,
        "content": [{"type": "text", "text": '{"value":"stable"}'}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    events = [
        {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": '{"value":"stable"}'}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]
    stream = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)

    def respond(request: _http.Request) -> _http.Response:
        body = json.loads(request.content)
        requests.append(body)
        if body.get("stream"):
            return _http.Response(200, content=stream, headers={"content-type": "text/event-stream"})
        return _http.Response(200, json=message)

    async def scenario() -> None:
        async with _http.AsyncClient(transport=_http.MockTransport(respond)) as client:
            settings: AnthropicModelSettings = {"temperature": 0.0, "top_p": 0.2}
            settings.update(overrides)
            model: Model = AnthropicModel(model_name, provider=AnthropicProvider(api_key="test", http_client=client))
            if wrapped:
                model = InstrumentedModel(
                    StreamingAggregateModel(model), InstrumentationSettings(tracer_provider=TracerProvider())
                )
            generator = PydanticAIStructuredGenerator(
                model=model,
                instructions="Return a value.",
                input_type=Question,
                output_type=Answer,
                model_settings=settings,
            )
            result = await generator.generate(Question("settings evidence"))
            assert result.output == Answer("stable")
            effective = cast(dict[str, object], generator.receipt_configuration()["effective_settings"])
            sent = requests[0]
            for key in ("temperature", "top_p"):
                assert (key in sent) == sends_sampling
                assert (key in effective) == (key in sent)
                assert effective.get(key) == sent.get(key)
            assert effective.get("max_tokens") == sent["max_tokens"]
            assert sent["max_tokens"] == overrides.get("max_tokens", sent["max_tokens"])

    asyncio.run(scenario())


def test_structured_generator_enforces_wire_and_cumulative_output_limits() -> None:
    observed_max_tokens: list[int | None] = []

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages
        observed_max_tokens.append(None if info.model_settings is None else info.model_settings.get("max_tokens"))
        return ModelResponse(
            parts=[TextPart('{"value":"stable"}')],
            usage=RequestUsage(output_tokens=11),
        )

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(
                max_requests=1,
                max_output_tokens_per_request=7,
                output_tokens_limit=10,
            ),
            model_settings={"max_tokens": 100},
        )

        with pytest.raises(InvalidInferenceOutputError):
            await generator.generate(Question("bounded evidence"))
        assert observed_max_tokens == [7]

    asyncio.run(scenario())


def test_structured_generator_bounds_each_retry_and_cumulative_output() -> None:
    observed_max_tokens: list[int | None] = []
    retry_feedback: list[str] = []
    calls = 0

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        observed_max_tokens.append(None if info.model_settings is None else info.model_settings.get("max_tokens"))
        if calls > 1:
            retry_feedback.extend(
                part.content
                for part in messages[-1].parts
                if isinstance(part, UserPromptPart) and isinstance(part.content, str)
            )
        text = (
            '{"candidates":[{"text":"candidate"}]}'
            if calls == 1
            else '{"candidates":[{"text":"candidate","intent":"durable"}]}'
        )
        return ModelResponse(parts=[TextPart(text)], usage=RequestUsage(output_tokens=3))

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Return proposals.",
            input_type=Question,
            output_type=Proposal,
            limits=InferenceLimits(
                max_requests=2,
                max_output_tokens_per_request=5,
                output_tokens_limit=6,
            ),
            model_settings={"max_tokens": 100},
        )

        result = await generator.generate(Question("bounded evidence"))

        assert result.output == Proposal(candidates=(Candidate(text="candidate", intent="durable"),))
        assert result.usage.requests == 2
        assert result.usage.output_tokens == 6
        assert observed_max_tokens == [5, 5]
        assert len(retry_feedback) == 1
        assert len(retry_feedback[0]) < 512

    asyncio.run(scenario())


def test_structured_generator_maps_rate_limit_without_exposing_provider_body() -> None:
    async def rate_limited(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages, info
        raise ModelHTTPError(429, "test-model", {"secret": "provider response"})

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(rate_limited),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
        )

        with pytest.raises(InferenceUnavailableError) as error:
            await generator.generate(Question("bounded evidence"))
        assert "secret" not in str(error.value)
        assert isinstance(error.value.__cause__, ModelHTTPError)
        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.stage is ProcessingStage.GENERATION
        assert diagnostics.reason is ProcessingFailureReason.RATE_LIMIT
        assert diagnostics.cause_exception_type == "ModelHTTPError"

    asyncio.run(scenario())


def test_structured_generator_times_out_and_cancels_underlying_call() -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        cleaned_up = asyncio.Event()

        async def never_finishes(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            del messages, info
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned_up.set()
            raise AssertionError("unreachable")

        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(never_finishes),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(timeout_seconds=1, max_requests=1),
        )

        generation = asyncio.create_task(generator.generate(Question("bounded evidence")))
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(InferenceTimeoutError):
            await generation
        assert cleaned_up.is_set()

    asyncio.run(scenario())


class _ScriptedStream(StreamedResponse):
    """Stream scripted chunk events to exercise aggregation edge cases."""

    def __init__(
        self,
        script,
        final_state: ModelResponseState = "complete",
        finish_reason: FinishReason | None = "stop",
        usage: RequestUsage | None = None,
    ) -> None:
        super().__init__(ModelRequestParameters())
        self._script = script
        self._final_state = final_state
        self._finish_reason = finish_reason
        self._usage = RequestUsage() if usage is None else usage

    async def _get_event_iterator(self):
        async for event in self._script(self):
            yield event
        self.state = self._final_state
        self.finish_reason = self._finish_reason

    @property
    def model_name(self) -> str:
        return "scripted-stream"

    @property
    def provider_name(self) -> str:
        return "test"

    @property
    def provider_url(self) -> str | None:
        return None

    async def close_stream(self) -> None:
        return None

    @property
    def timestamp(self) -> datetime:
        return datetime.now(tz=UTC)


class _ScriptedModel(Model):
    """Serve one scripted stream and reject the non-streaming request path."""

    system = "scripted"

    def __init__(self, factory, open_delay_seconds: float = 0.0) -> None:
        self._factory = factory
        self._open_delay_seconds = open_delay_seconds

    @property
    def model_name(self) -> str:
        return "scripted-model"

    async def request(self, messages, model_settings, model_request_parameters, run_context=None) -> ModelResponse:
        raise AssertionError("non-streaming path")  # noqa: TRY003

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        await asyncio.sleep(self._open_delay_seconds)
        yield self._factory()


def test_streaming_aggregate_model_aggregates_chunks_usage_and_identity(caplog) -> None:
    async def chunked_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content=""):
            yield event
        for word in ("aggregated ", "value"):
            for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content=word):
                yield event

    async def scenario() -> None:
        stream = _ScriptedStream(chunked_script, usage=RequestUsage(input_tokens=5, output_tokens=7))
        model = StreamingAggregateModel(_ScriptedModel(lambda: stream), idle_timeout_seconds=5)

        with caplog.at_level(logging.WARNING, logger="powercontext.builtin.inference.pydantic_ai"):
            response = await model.request(
                [ModelRequest(parts=[UserPromptPart("bounded evidence")])],
                ModelSettings(),
                ModelRequestParameters(),
            )

        assert list(response.parts) == [TextPart("aggregated value")]
        assert response.state == "complete"
        assert response.usage == RequestUsage(input_tokens=5, output_tokens=7)
        assert response.model_name == "scripted-stream"
        assert response.provider_name == "test"
        assert not [record for record in caplog.records if record.levelno == logging.WARNING]

    asyncio.run(scenario())


def test_streaming_aggregate_model_warns_when_provider_usage_is_missing(caplog) -> None:
    async def silent_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content="aggregated value"):
            yield event

    async def scenario() -> None:
        # The default RequestUsage reports zero tokens: no final usage chunk arrived.
        stream = _ScriptedStream(silent_script)
        model = StreamingAggregateModel(_ScriptedModel(lambda: stream), idle_timeout_seconds=5)

        with caplog.at_level(logging.WARNING, logger="powercontext.builtin.inference.pydantic_ai"):
            response = await model.request(
                [ModelRequest(parts=[UserPromptPart("bounded evidence")])],
                ModelSettings(),
                ModelRequestParameters(),
            )

        assert response.state == "complete"
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert warnings[0].event == "inference.generation.usage_missing"
        assert warnings[0].operation == "generate"
        assert warnings[0].unit == "inference"

    asyncio.run(scenario())


def test_streaming_aggregate_model_times_out_when_chunks_stall() -> None:
    cleaned_up = asyncio.Event()

    async def stalling_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content=""):
            yield event
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up.set()

    async def scenario() -> None:
        stream = _ScriptedStream(stalling_script)
        model = StreamingAggregateModel(_ScriptedModel(lambda: stream), idle_timeout_seconds=0.1)

        with pytest.raises(TimeoutError):
            await model.request(
                [ModelRequest(parts=[UserPromptPart("bounded evidence")])],
                ModelSettings(),
                ModelRequestParameters(),
            )
        assert await asyncio.wait_for(cleaned_up.wait(), timeout=2)

    asyncio.run(scenario())


def test_streaming_aggregate_model_rejects_incomplete_provider_response() -> None:
    async def partial_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content="partial"):
            yield event

    async def scenario() -> None:
        stream = _ScriptedStream(partial_script, final_state="incomplete")
        model = StreamingAggregateModel(_ScriptedModel(lambda: stream), idle_timeout_seconds=5)

        with pytest.raises(InvalidInferenceOutputError):
            await model.request(
                [ModelRequest(parts=[UserPromptPart("bounded evidence")])],
                ModelSettings(),
                ModelRequestParameters(),
            )

    asyncio.run(scenario())


def test_streaming_aggregate_model_keeps_interleaved_part_deltas() -> None:
    async def interleaved_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        manager = stream._parts_manager
        if (
            event := manager.handle_tool_call_delta(
                vendor_part_id=0, tool_name="get_weather", args='{"city":', tool_call_id="call_0"
            )
        ) is not None:
            yield event
        if (
            event := manager.handle_tool_call_delta(
                vendor_part_id=1, tool_name="get_time", args='{"tz":', tool_call_id="call_1"
            )
        ) is not None:
            yield event
        # The first tool call keeps receiving argument deltas after the second one started.
        if (event := manager.handle_tool_call_delta(vendor_part_id=0, args=' "Beijing"}')) is not None:
            yield event
        if (event := manager.handle_tool_call_delta(vendor_part_id=1, args=' "UTC"}')) is not None:
            yield event

    async def scenario() -> None:
        stream = _ScriptedStream(interleaved_script)
        model = StreamingAggregateModel(_ScriptedModel(lambda: stream), idle_timeout_seconds=5)

        response = await model.request(
            [ModelRequest(parts=[UserPromptPart("weather and time")])],
            ModelSettings(),
            ModelRequestParameters(),
        )

        assert [(part.tool_name, part.args) for part in response.parts if isinstance(part, ToolCallPart)] == [
            ("get_weather", '{"city": "Beijing"}'),
            ("get_time", '{"tz": "UTC"}'),
        ]

    asyncio.run(scenario())


def test_streaming_aggregate_model_times_out_while_opening_the_stream() -> None:
    async def scripted_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content="late first chunk"):
            yield event

    async def scenario() -> None:
        stream = _ScriptedStream(scripted_script)
        # Opening the stream stalls before any chunk exists; the watchdog must
        # cover that phase instead of waiting for the overall generation timeout.
        model = StreamingAggregateModel(
            _ScriptedModel(lambda: stream, open_delay_seconds=0.3), idle_timeout_seconds=0.05
        )

        with pytest.raises(TimeoutError):
            await model.request(
                [ModelRequest(parts=[UserPromptPart("bounded evidence")])],
                ModelSettings(),
                ModelRequestParameters(),
            )

    asyncio.run(scenario())


def test_streaming_aggregate_model_rejects_eof_without_completion_signal() -> None:
    async def truncated_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content="partial answer"):
            yield event

    async def scenario() -> None:
        # The stream ends cleanly but never carried a finish reason, like an
        # OpenAI-compatible gateway dropping the connection before the final chunk.
        stream = _ScriptedStream(truncated_script, finish_reason=None)
        model = StreamingAggregateModel(_ScriptedModel(lambda: stream), idle_timeout_seconds=5)

        with pytest.raises(InvalidInferenceOutputError):
            await model.request(
                [ModelRequest(parts=[UserPromptPart("bounded evidence")])],
                ModelSettings(),
                ModelRequestParameters(),
            )

    asyncio.run(scenario())


def test_streaming_aggregate_model_accepts_unmapped_raw_finish_reason() -> None:
    async def exotic_script(stream: _ScriptedStream) -> AsyncIterator[object]:
        stream.provider_details = {"finish_reason": "eos"}
        for event in stream._parts_manager.handle_text_delta(vendor_part_id=0, content="done"):
            yield event

    async def scenario() -> None:
        # The gateway reported a finish reason that pydantic_ai does not map to a
        # known value; the raw signal still proves the provider finished generating.
        stream = _ScriptedStream(exotic_script, finish_reason=None)
        model = StreamingAggregateModel(_ScriptedModel(lambda: stream), idle_timeout_seconds=5)

        response = await model.request(
            [ModelRequest(parts=[UserPromptPart("bounded evidence")])],
            ModelSettings(),
            ModelRequestParameters(),
        )

        assert response.state == "complete"
        assert [part.content for part in response.parts if isinstance(part, TextPart)] == ["done"]

    asyncio.run(scenario())


def test_structured_generator_runs_the_aggregate_wrapper_end_to_end() -> None:
    async def chunked_stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        del messages, info
        for word in ('{"value":', ' "chunked"}'):
            yield word

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=StreamingAggregateModel(FunctionModel(stream_function=chunked_stream), idle_timeout_seconds=5),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(timeout_seconds=10, max_requests=2),
        )

        result = await generator.generate(Question("bounded evidence"))

        assert result.output == Answer("chunked")
        assert result.usage.requests == 1

    asyncio.run(scenario())


def test_generation_readiness_probe_uses_one_bounded_text_request() -> None:
    observed_settings: list[dict[str, object] | None] = []

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert messages
        observed_settings.append(None if info.model_settings is None else dict(info.model_settings))
        return ModelResponse(parts=[TextPart("ok")])

    asyncio.run(
        probe_pydantic_ai_model(
            FunctionModel(respond),
            timeout_seconds=1,
            model_settings={
                "max_tokens": 100,
                "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
            },
        )
    )

    assert observed_settings == [
        {
            "max_tokens": 16,
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        }
    ]


def test_generation_readiness_probe_maps_bad_provider_endpoint_without_leaking_body() -> None:
    async def reject(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages, info
        raise ModelHTTPError(404, "test-model", {"api_key": "secret-provider-body"})

    async def scenario() -> None:
        with pytest.raises(PydanticAIConfigurationError) as error:
            await probe_pydantic_ai_model(FunctionModel(reject), timeout_seconds=1)
        assert "secret-provider-body" not in str(error.value)

    asyncio.run(scenario())


def test_invalid_structured_output_maps_to_stable_error() -> None:
    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=TestModel(custom_output_text='{"missing":"value"}'),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(max_requests=1),
        )

        with pytest.raises(InvalidInferenceOutputError):
            await generator.generate(Question("bounded evidence"))

    asyncio.run(scenario())


def test_invalid_output_logging_uses_only_declared_field_names() -> None:
    class Output(BaseModel):
        model_config = ConfigDict(extra="forbid")
        answer: dict[str, int]

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=TestModel(custom_output_text='{"answer":{"PRIVATE_NESTED_KEY":"PRIVATE_VALUE"},"PRIVATE_EXTRA":0}'),
            instructions="Return a value.",
            input_type=Question,
            output_type=Output,
            limits=InferenceLimits(max_requests=1),
        )
        with pytest.raises(InvalidInferenceOutputError) as failure:
            await generator.generate(Question("bounded evidence"))
        diagnostics = classify_processing_error(failure.value)
        record = logging.makeLogRecord({"msg": "Invalid model output", **safe_log_fields(diagnostics)})
        formatted = JsonFormatter().format(record)
        assert "PRIVATE_" not in formatted
        payload = json.loads(formatted)
        assert payload["validation_rule"] in {"int_parsing", "extra_forbidden"}
        assert set(payload["invalid_fields"].split(",")) == {"answer", "<unknown>"}

    asyncio.run(scenario())


@pytest.mark.parametrize("budget_binding", ["none", "generator", "exchange"])
@pytest.mark.parametrize("allow_continuations", [False, True])
def test_instrumented_generation_spans_exclude_schema_retry_content(
    budget_binding: str, allow_continuations: bool
) -> None:
    from powercontext.builtin.inference.request_accounting import BudgetedModel, budgeted_exchange
    from powercontext.builtin.runtime.config import InferenceConfig

    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentation = InstrumentationSettings(
        tracer_provider=provider,
        include_content=False,
        include_binary_content=False,
        include_model_request_parameters=False,
    )
    # The first response drops the required `intent`, so the retry feedback quotes it back.
    pending = [
        '{"candidates":[{"text":"traveler prefers aisle seats"}]}',
        '{"candidates":[{"text":"redacted","intent":"add"}]}',
    ]

    async def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages, info
        return ModelResponse(parts=[TextPart(pending.pop(0))])

    async def scenario() -> None:
        budget = InferenceConfig().generation_budget("skill.generate")
        model = InstrumentedModel(FunctionModel(reply), instrumentation)
        generator = PydanticAIStructuredGenerator(
            model=BudgetedModel.wrap(model) if budget_binding == "exchange" else model,
            instructions="Propose candidates.",
            input_type=Question,
            output_type=Proposal,
            limits=InferenceLimits(allow_continuations=allow_continuations),
            budget=budget if budget_binding == "generator" else None,
            operation="skill.generate" if budget_binding == "generator" else None,
            name="instrumented_generation",
        )

        exchange = (
            budgeted_exchange(budget, operation="skill.generate") if budget_binding == "exchange" else nullcontext()
        )
        with exchange:
            result = await generator.generate(Question("bounded evidence"))

        assert result.output.candidates[0].intent == "add"

    asyncio.run(scenario())

    spans = exporter.get_finished_spans()
    # Both responses consumed and two chat spans recorded prove the retry path ran.
    assert not pending
    assert len([span for span in spans if span.name.startswith("chat ")]) == 2
    agent_spans = [span for span in spans if span.name == "invoke_agent instrumented_generation"]
    assert len(agent_spans) == 1
    agent_span = agent_spans[0]
    for span in spans:
        if span.name.startswith("chat "):
            assert span.parent is not None
            assert span.parent.span_id == agent_span.context.span_id
    for span in spans:
        assert "traveler prefers aisle seats" not in str(span.attributes)


def test_embedding_adapter_returns_validated_vectors_and_usage() -> None:
    async def scenario() -> None:
        model = PydanticAIEmbeddingModel(
            embedder=Embedder(TestEmbeddingModel(dimensions=3)),
            profile=TEST_PROFILE,
        )

        result = await model.embed(("alpha", "beta"))

        assert result.vectors == ((1.0, 1.0, 1.0), (1.0, 1.0, 1.0))
        assert result.usage.requests == 1

    asyncio.run(scenario())


def test_embedding_adapter_preserves_order_across_bounded_provider_batches() -> None:
    async def scenario() -> None:
        provider = RecordingEmbeddingModel()
        model = PydanticAIEmbeddingModel(
            embedder=Embedder(provider),
            profile=TEST_PROFILE,
            batch_size=2,
        )

        result = await model.embed(("alpha", "beta", "gamma", "delta", "epsilon"))

        assert provider.calls == [("alpha", "beta"), ("gamma", "delta"), ("epsilon",)]
        assert result.vectors == ((1.0, 2.0, 3.0),) * 5
        assert result.usage.requests == 3
        assert result.usage.input_tokens == 5

    asyncio.run(scenario())


def test_embedding_adapter_forwards_query_input_type() -> None:
    async def scenario() -> None:
        provider = RecordingEmbeddingModel()
        model = PydanticAIEmbeddingModel(
            embedder=Embedder(provider),
            profile=TEST_PROFILE,
        )

        result = await model.embed_query(("find this",))

        assert provider.calls == [("find this",)]
        assert provider.input_types == ["query"]
        assert result.vectors == ((1.0, 2.0, 3.0),)

    asyncio.run(scenario())


def test_embedding_adapter_enforces_unit_normalization_profile() -> None:
    async def scenario() -> None:
        model = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel(((3.0, 4.0),))),
            profile=EmbeddingProfile(
                profile_id="unit-v1",
                model="test:result-model",
                dimension=2,
                normalization="unit",
            ),
        )

        result = await model.embed(("alpha",))

        assert result.vectors[0] == pytest.approx((0.6, 0.8))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "embeddings",
    [
        ((1.0, 2.0),),
        ((1.0, 2.0, float("inf")),),
    ],
)
def test_embedding_adapter_preserves_invalid_output_classification(
    embeddings: tuple[tuple[float, ...], ...],
) -> None:
    async def scenario() -> None:
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel(embeddings)),
            profile=TEST_PROFILE,
        )

        with pytest.raises(InvalidInferenceOutputError):
            await adapter.embed(("bounded text",))

    asyncio.run(scenario())


def test_embedding_adapter_maps_provider_errors_and_preserves_cause() -> None:
    async def scenario() -> None:
        provider_error = ModelHTTPError(503, "result-model", {"secret": "provider response"})
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel((), error=provider_error)),
            profile=TEST_PROFILE,
        )

        with pytest.raises(InferenceUnavailableError) as error:
            await adapter.embed(("bounded text",))
        assert error.value.__cause__ is provider_error
        assert "secret" not in str(error.value)
        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.stage is ProcessingStage.EMBEDDING
        assert diagnostics.reason is ProcessingFailureReason.PROVIDER_UNAVAILABLE

    asyncio.run(scenario())


def test_embedding_adapter_maps_a_rejected_request_to_a_stable_reason_without_leaking_body() -> None:
    async def scenario() -> None:
        provider_error = ModelHTTPError(400, "result-model", {"error": {"message": "secret provider body"}})
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel((), error=provider_error)),
            profile=TEST_PROFILE,
        )

        with pytest.raises(PydanticAIConfigurationError) as error:
            await adapter.embed(("bounded text",))
        assert error.value.code == "provider-rejected"
        assert error.value.detail == "HTTP 400"
        assert "HTTP 400" in str(error.value)
        assert "secret provider body" not in str(error.value)
        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.reason is ProcessingFailureReason.CONFIGURATION

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_error_kind", ["typed", "typed-http", "uncategorized-http"])
def test_embedding_adapter_classifies_a_provider_context_limit_without_leaking_the_body(
    provider_error_kind: str,
) -> None:
    async def scenario() -> None:
        provider_error = {
            # A typed error names the limit directly; the HTTP variants carry it in the response body, which is
            # the only signal an OpenAI-compatible endpoint that does not set a context-limit code provides.
            "typed": lambda: ModelContextWindowExceededError("result-model", "secret-provider-body"),
            "typed-http": lambda: ModelHTTPError.for_category(
                ModelContextWindowExceededError,
                status_code=400,
                model_name="result-model",
                body={"error": {"message": "secret-provider-body"}},
            ),
            "uncategorized-http": lambda: ModelHTTPError(
                400,
                "result-model",
                {"error": {"message": "Input is too long for this model: secret-provider-body"}},
            ),
        }[provider_error_kind]()
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel((), error=provider_error)),
            profile=TEST_PROFILE,
        )

        with pytest.raises(PydanticAIConfigurationError) as error:
            await adapter.embed(("bounded text",))

        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.stage is ProcessingStage.EMBEDDING
        assert diagnostics.reason is ProcessingFailureReason.CONTEXT_OVERFLOW
        assert "secret-provider-body" not in str(error.value)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("provider", "failure"),
    [
        ("anthropic", "context"),
        ("anthropic", "prefixed-context"),
        ("openai", "context"),
        ("openai", "prefixed-context"),
        ("openai", "compatible-context"),
        ("openai", "prefixed-compatible-context"),
        ("anthropic", "output-setting"),
        ("openai", "output-setting"),
    ],
)
def test_native_provider_context_errors_keep_their_classification(provider: str, failure: str) -> None:
    import anthropic._base_client as _anthropic_client

    _http = (
        (vars(_anthropic_client).get("httpx") or vars(_anthropic_client)["httpx2"])
        if provider == "anthropic"
        else httpx2
    )
    message = (
        "prompt is too long: 210000 tokens > 200000 maximum"
        if provider == "anthropic" or "compatible" in failure
        else "This model's maximum context length is 8192 tokens. You requested 9000 tokens."
    )
    if failure.startswith("prefixed-"):
        message = f"400: {message}"
    elif failure == "output-setting":
        message = "The requested output token limit is unsupported"
    message += " private-provider-detail"

    def respond(request: _http.Request) -> _http.Response:
        return _http.Response(
            400, json={"type": "error", "error": {"type": "invalid_request_error", "message": message}}
        )

    async def scenario() -> None:
        async with _http.AsyncClient(transport=_http.MockTransport(respond)) as client:
            model = (
                AnthropicModel("claude-sonnet-5-5", provider=AnthropicProvider(api_key="fixture", http_client=client))
                if provider == "anthropic"
                else OpenAIChatModel("gpt-4o", provider=OpenAIProvider(api_key="fixture", http_client=client))
            )
            generator = PydanticAIStructuredGenerator(
                model=model,
                instructions="Return a value.",
                input_type=Question,
                output_type=Answer,
                limits=InferenceLimits(max_requests=1),
            )
            with pytest.raises(PydanticAIConfigurationError) as caught:
                await generator.generate(Question("bounded evidence"))
            diagnostics = classify_processing_error(caught.value)
            assert diagnostics is not None
            assert diagnostics.stage is ProcessingStage.GENERATION
            assert diagnostics.reason is (
                ProcessingFailureReason.CONFIGURATION
                if failure == "output-setting"
                else ProcessingFailureReason.CONTEXT_OVERFLOW
            )
            assert "private-provider-detail" not in repr(diagnostics) + str(caught.value)

    asyncio.run(scenario())


@pytest.mark.parametrize("allow_continuations", [True, False])
@pytest.mark.parametrize("budgeted", [False, True])
@pytest.mark.parametrize("state", ["complete", "incomplete", "interrupted"])
def test_structured_generator_classifies_a_length_finish_reason_as_truncated_output(
    allow_continuations: bool, budgeted: bool, state: ModelResponseState
) -> None:
    from powercontext.builtin.runtime.config import InferenceConfig

    async def truncated(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages, info
        return ModelResponse(
            parts=[TextPart("partial" if allow_continuations else '{"value":"partial"}')],
            provider_response_id="req-truncated",
            finish_reason="length",
            state=state,
        )

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(truncated),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(allow_continuations=allow_continuations),
            budget=InferenceConfig().generation_budget("skill.generate") if budgeted else None,
            operation="skill.generate" if budgeted else None,
        )

        with pytest.raises(InvalidInferenceOutputError) as error:
            await generator.generate(Question("bounded evidence"))

        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.stage is ProcessingStage.GENERATION
        assert diagnostics.reason is ProcessingFailureReason.OUTPUT_TRUNCATED
        assert diagnostics.finish_reason == "length"
        assert diagnostics.provider_request_id == "req-truncated"

    asyncio.run(scenario())


@pytest.mark.parametrize("final_response", ["schema", "timeout", "success"])
def test_generation_does_not_reuse_truncation_evidence_across_retries(final_response: str) -> None:
    calls = 0

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(
                parts=[TextPart('{"value":')],
                provider_response_id="first-length",
                finish_reason="length",
            )
        if final_response == "timeout":
            raise TimeoutError
        return ModelResponse(
            parts=[TextPart('{"value":"final"}' if final_response == "success" else "private-invalid-json")],
            provider_response_id="second-stop",
            finish_reason="stop",
        )

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(max_requests=2),
        )
        if final_response == "success":
            assert (await generator.generate(Question("bounded evidence"))).output == Answer("final")
        else:
            expected_error = InferenceTimeoutError if final_response == "timeout" else InvalidInferenceOutputError
            with pytest.raises(expected_error) as caught:
                await generator.generate(Question("bounded evidence"))
            diagnostics = classify_processing_error(caught.value)
            assert diagnostics is not None
            if final_response == "timeout":
                assert diagnostics.reason is ProcessingFailureReason.TIMEOUT
                assert diagnostics.provider_request_id is None
            else:
                assert diagnostics.reason is ProcessingFailureReason.JSON_INVALID
                assert diagnostics.provider_request_id == "second-stop"
                assert diagnostics.finish_reason == "stop"
                assert "private-invalid-json" not in repr(diagnostics)
        assert calls == 2

    asyncio.run(scenario())


def test_concurrent_generation_keeps_response_evidence_separate() -> None:
    async def scenario() -> None:
        ready = asyncio.Event()
        arrivals = 0

        async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            nonlocal arrivals
            prompt = next(part.content for part in messages[-1].parts if isinstance(part, UserPromptPart))
            arrivals += 1
            if arrivals == 2:
                ready.set()
            await ready.wait()
            return ModelResponse(
                parts=[TextPart("invalid-json")],
                provider_response_id="req-length" if prompt == "length" else "req-stop",
                finish_reason="length" if prompt == "length" else "stop",
            )

        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            input_renderer=lambda value: value.value,
            limits=InferenceLimits(max_requests=1),
        )

        async def generate(finish: str) -> None:
            with pytest.raises(InvalidInferenceOutputError) as caught:
                await generator.generate(Question(finish))
            diagnostics = classify_processing_error(caught.value)
            assert diagnostics is not None
            assert diagnostics.provider_request_id == f"req-{finish}"
            assert diagnostics.finish_reason == finish
            assert diagnostics.reason is (
                ProcessingFailureReason.OUTPUT_TRUNCATED if finish == "length" else ProcessingFailureReason.JSON_INVALID
            )

        await asyncio.wait_for(asyncio.gather(generate("length"), generate("stop")), timeout=5)

    asyncio.run(scenario())


@pytest.mark.parametrize("final_response", ["length", "stop", "success"])
def test_generation_continuation_uses_terminal_response_evidence(final_response: str) -> None:
    calls = 0

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(
                parts=[],
                provider_details={"finish_reason": "pause_turn"},
                state="suspended",
                provider_response_id="earlier-paused",
                provider_name="function",
            )
        return ModelResponse(
            parts=[TextPart('{"value":"final"}' if final_response == "success" else "invalid-json")],
            finish_reason="length" if final_response == "length" else "stop",
            provider_response_id="terminal-response",
            provider_name="function",
        )

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(max_requests=1),
        )
        if final_response == "success":
            assert (await generator.generate(Question("bounded evidence"))).output == Answer("final")
        else:
            with pytest.raises(InvalidInferenceOutputError) as caught:
                await generator.generate(Question("bounded evidence"))
            diagnostics = classify_processing_error(caught.value)
            assert diagnostics is not None
            assert diagnostics.provider_request_id == "terminal-response"
            assert diagnostics.finish_reason == final_response
            assert diagnostics.reason is (
                ProcessingFailureReason.OUTPUT_TRUNCATED
                if final_response == "length"
                else ProcessingFailureReason.JSON_INVALID
            )
        assert calls == 2

    asyncio.run(scenario())


def test_instrumented_embedding_spans_nest_under_the_active_span_without_recording_text() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instrumentation = InstrumentationSettings(
        tracer_provider=provider,
        include_content=False,
        include_binary_content=False,
        include_model_request_parameters=False,
    )
    model = PydanticAIEmbeddingModel(
        embedder=Embedder(TestEmbeddingModel(dimensions=3), instrument=instrumentation),
        profile=TEST_PROFILE,
    )

    async def scenario() -> None:
        with provider.get_tracer("test").start_as_current_span("powercontext flush_memory"):
            await model.embed(("bounded evidence",))

    asyncio.run(scenario())

    spans = exporter.get_finished_spans()
    operation = next(span for span in spans if span.name == "powercontext flush_memory")
    embeddings = next(span for span in spans if span.name.startswith("embeddings "))
    assert embeddings.parent is not None
    assert embeddings.parent.span_id == operation.context.span_id
    assert "bounded evidence" not in str(embeddings.attributes)


def test_embedding_adapter_maps_empty_provider_data_to_unavailable() -> None:
    async def scenario() -> None:
        provider_error = ValueError("No embedding data received")
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel((), error=provider_error)),
            profile=TEST_PROFILE,
        )

        with pytest.raises(InferenceUnavailableError):
            await adapter.embed(("bounded text",))

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [409, 425])
def test_structured_generator_keeps_transient_provider_conflicts_unavailable(status_code) -> None:
    async def conflict(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages, info
        raise ModelHTTPError(status_code, "test-model", {"error": "try again"})

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(conflict),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
        )

        with pytest.raises(InferenceUnavailableError) as error:
            await generator.generate(Question("bounded evidence"))

        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.reason is ProcessingFailureReason.PROVIDER_UNAVAILABLE
        assert diagnostics.cause_exception_type == "ModelHTTPError"

    asyncio.run(scenario())


def test_usage_limit_maps_to_the_originating_generation_stage() -> None:
    mapped = _map_error(UsageLimitExceeded("request limit"), operation="generate", timeout_seconds=1.0)

    assert mapped is not None
    diagnostics = classify_processing_error(mapped)

    assert diagnostics is not None
    assert diagnostics.stage is ProcessingStage.GENERATION
    assert diagnostics.reason is ProcessingFailureReason.USAGE_LIMIT
    assert diagnostics.cause_exception_type == "UsageLimitExceeded"


def test_usage_limit_public_generate_path_reports_generation_stage() -> None:
    async def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages, info
        return ModelResponse(parts=[TextPart('{"value":"stable"}')], usage=RequestUsage(output_tokens=11))

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(output_tokens_limit=10),
        )

        with pytest.raises(InvalidInferenceOutputError) as error:
            await generator.generate(Question("bounded evidence"))

        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.stage is ProcessingStage.GENERATION
        assert diagnostics.reason is ProcessingFailureReason.USAGE_LIMIT
        assert diagnostics.cause_exception_type == "UsageLimitExceeded"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status", "message"), [(413, "upload too large"), (400, "The requested output token limit is unsupported")]
)
def test_http_rejection_without_input_context_evidence_is_not_context_overflow(status: int, message: str) -> None:
    mapped = _map_error(
        ModelHTTPError(status, "test-model", {"error": {"message": message}}),
        operation="generate",
        timeout_seconds=1.0,
    )

    assert mapped is not None
    diagnostics = classify_processing_error(mapped)

    assert diagnostics is not None
    assert diagnostics.reason is ProcessingFailureReason.CONFIGURATION


def test_non_length_incomplete_response_does_not_claim_truncation() -> None:
    async def filtered(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        del messages, info
        return ModelResponse(parts=[TextPart("partial")], finish_reason="content_filter", state="incomplete")

    async def scenario() -> None:
        generator = PydanticAIStructuredGenerator(
            model=FunctionModel(filtered),
            instructions="Return a value.",
            input_type=Question,
            output_type=Answer,
            limits=InferenceLimits(allow_continuations=False),
        )

        with pytest.raises(InvalidInferenceOutputError) as error:
            await generator.generate(Question("bounded evidence"))

        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.reason is None
        assert diagnostics.finish_reason == "content_filter"

    asyncio.run(scenario())


def test_embedding_public_path_maps_validation_error_to_invalid_output() -> None:
    class Payload(BaseModel):
        value: int

    with pytest.raises(ValidationError) as captured:
        Payload.model_validate({"value": "not-an-integer"})
    validation_error = captured.value

    async def scenario() -> None:
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel((), error=validation_error)),
            profile=TEST_PROFILE,
        )

        with pytest.raises(InvalidInferenceOutputError) as error:
            await adapter.embed(("bounded text",))

        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.stage is ProcessingStage.EMBEDDING
        assert diagnostics.reason is ProcessingFailureReason.INVALID_OUTPUT
        assert diagnostics.cause_exception_type == "ValidationError"

    asyncio.run(scenario())


def test_embedding_public_path_reports_usage_limit_in_embedding_stage() -> None:
    async def scenario() -> None:
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(ResultEmbeddingModel((), error=UsageLimitExceeded("limit"))),
            profile=TEST_PROFILE,
        )

        with pytest.raises(InvalidInferenceOutputError) as error:
            await adapter.embed(("bounded text",))

        diagnostics = classify_processing_error(error.value)
        assert diagnostics is not None
        assert diagnostics.stage is ProcessingStage.EMBEDDING
        assert diagnostics.reason is ProcessingFailureReason.USAGE_LIMIT
        assert diagnostics.cause_exception_type == "UsageLimitExceeded"

    asyncio.run(scenario())


@pytest.mark.parametrize("query", [False, True])
def test_embedding_budget_checks_later_items_before_sending_any_batch(query: bool) -> None:
    from powercontext.builtin.inference.budget import EmbeddingBudget
    from powercontext.builtin.inference.errors import InferenceBudgetExceededError

    async def scenario():
        recording = RecordingEmbeddingModel()
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(recording),
            profile=TEST_PROFILE,
            batch_size=1,
            budget=EmbeddingBudget(max_input_tokens_per_text=2),
        )
        with pytest.raises(InferenceBudgetExceededError):
            await (adapter.embed_query(("ok", "X" * 100)) if query else adapter.embed(("ok", "X" * 100)))
        assert recording.calls == []

    asyncio.run(scenario())


def test_embedding_failure_retains_usage_from_the_previous_batch() -> None:
    async def scenario():
        class FailingEmbedding(RecordingEmbeddingModel):
            async def embed(self, inputs, *, input_type, settings=None):
                if self.calls:
                    raise InferenceUnavailableError("embed")
                return await super().embed(inputs, input_type=input_type, settings=settings)

        adapter = PydanticAIEmbeddingModel(embedder=Embedder(FailingEmbedding()), profile=TEST_PROFILE, batch_size=1)
        with pytest.raises(InferenceUnavailableError) as rejected:
            await adapter.embed(("first", "second"))
        assert rejected.value.usage is not None
        assert rejected.value.usage.requests == 1
        assert rejected.value.usage.input_tokens == 1

    asyncio.run(scenario())


def test_conversation_turns_share_one_request_prefix_and_correct_a_rejected_reply() -> None:
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.inference import InvalidInferenceOutputError
    from powercontext.builtin.inference.models import ConversationTurn
    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIConversationGenerator

    requests = []

    async def respond(messages, _info):
        requests.append(messages)
        return ModelResponse(parts=[TextPart(f"reply {len(requests)}")])

    def sent(messages):
        return [
            (type(message).__name__, [getattr(part, "content", None) for part in message.parts]) for message in messages
        ]

    def check(reply: str) -> str:
        if reply == "reply 2":
            raise InvalidInferenceOutputError("fixture", "use only the labels shown")
        return reply.upper()

    async def scenario() -> None:
        generator = PydanticAIConversationGenerator(model=FunctionModel(respond), limits=InferenceLimits())
        first = await generator.generate(ConversationTurn(instructions="Rules.", message="evidence", check=check))
        second = await generator.generate(
            ConversationTurn(instructions="Rules.", message="memories", check=check, history=first.output.history)
        )
        assert (first.output.output, second.output.output) == ("REPLY 1", "REPLY 3")
        assert first.usage.requests == 1 and second.usage.requests == 2
        # The second turn resends the first exchange unchanged, under the same instructions.
        assert sent(requests[1])[:2] == [*sent(requests[0]), ("ModelResponse", ["reply 1"])]
        assert sent(requests[1])[2] == ("ModelRequest", ["memories"])
        assert {message.instructions for call in requests for message in call if isinstance(message, ModelRequest)} == {
            "Rules."
        }
        # The rejected reply and the broken rule stay in the conversation for the correction.
        assert "use only the labels shown" in str(sent(requests[2])[-1])
        # The transcript is the text of the conversation a next turn would resend, corrections included.
        assert first.output.transcript == ("evidence", "reply 1")
        assert second.output.transcript[:4] == ("evidence", "reply 1", "memories", "reply 2")
        assert "use only the labels shown" in second.output.transcript[4]
        assert second.output.transcript[5:] == ("reply 3",)

    asyncio.run(scenario())


@pytest.mark.parametrize("settings_source", ["model", "embedder"])
@pytest.mark.parametrize("query", [False, True])
def test_embedding_rejects_input_overrides_before_any_sdk_request(settings_source, query) -> None:
    from openai import AsyncOpenAI
    from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel

    from powercontext.builtin.inference.budget import EmbeddingBudget

    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": "embedding-fixture",
                "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 0.0, 0.0]}],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            sdk = AsyncOpenAI(api_key="synthetic", http_client=client)
            settings: EmbeddingSettings = {"extra_body": {"input": "X" * 900}}
            model = OpenAIEmbeddingModel(
                "embedding-fixture",
                provider=OpenAIProvider(openai_client=sdk),
                settings=settings if settings_source == "model" else None,
            )
            adapter = PydanticAIEmbeddingModel(
                embedder=Embedder(model, settings=settings if settings_source == "embedder" else None),
                profile=TEST_PROFILE,
                batch_size=1,
                budget=EmbeddingBudget(max_input_tokens_per_text=4, max_input_tokens_per_batch=4),
            )
            with pytest.raises(PydanticAIConfigurationError) as rejected:
                await (adapter.embed_query(("ok", "ok")) if query else adapter.embed(("ok", "ok")))
            assert rejected.value.code == "embedding-input-override"
            assert "X" * 900 not in str(rejected.value)

    asyncio.run(scenario())
    assert requests == []


@pytest.mark.parametrize("oversized_later_batch", [False, True])
def test_embedding_sdk_keeps_effective_inputs_and_preflights_all_batches(oversized_later_batch) -> None:
    from openai import AsyncOpenAI
    from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel

    from powercontext.builtin.inference.budget import EmbeddingBudget
    from powercontext.builtin.inference.errors import InferenceBudgetExceededError

    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": "embedding-fixture",
                "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 0.0, 0.0]}],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    async def scenario():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            sdk = AsyncOpenAI(api_key="synthetic", http_client=client)
            model = OpenAIEmbeddingModel(
                "embedding-fixture",
                provider=OpenAIProvider(openai_client=sdk),
                settings={"extra_body": {"input": "X" * 900}},
            )
            # Embedder settings replace the whole model-level extra_body, just as in the SDK.
            adapter = PydanticAIEmbeddingModel(
                embedder=Embedder(model, settings={"extra_body": {"fixture_extension": "preserved"}}),
                profile=TEST_PROFILE,
                batch_size=1,
                budget=EmbeddingBudget(max_input_tokens_per_text=4, max_input_tokens_per_batch=4),
            )
            if oversized_later_batch:
                with pytest.raises(InferenceBudgetExceededError):
                    await adapter.embed(("ok", "X" * 900))
            else:
                result = await adapter.embed(("ok", "also ok"))
                assert len(result.vectors) == 2

    asyncio.run(scenario())
    assert [body["input"] for body in requests] == ([] if oversized_later_batch else [["ok"], ["also ok"]])
    assert all(body["fixture_extension"] == "preserved" for body in requests)


@pytest.mark.parametrize("input_override", [None, "", []], ids=["null", "empty", "empty-list"])
def test_embedding_rejects_even_empty_input_overrides_without_a_budget(input_override) -> None:
    async def scenario():
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(RecordingEmbeddingModel(), settings={"extra_body": {"input": input_override}}),
            profile=TEST_PROFILE,
        )
        with pytest.raises(PydanticAIConfigurationError) as rejected:
            await adapter.embed(("ok",))
        assert rejected.value.code == "embedding-input-override"

    asyncio.run(scenario())


def test_embedding_adapter_slices_batches_within_batch_token_limit() -> None:
    from powercontext.builtin.inference.budget import EmbeddingBudget

    async def scenario():
        recording = RecordingEmbeddingModel()
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(recording),
            profile=TEST_PROFILE,
            batch_size=10,
            budget=EmbeddingBudget(max_input_tokens_per_text=4, max_input_tokens_per_batch=6),
        )
        result = await adapter.embed(("abcdefgh", "abcdefgh", "abcdefgh", "abcdefgh"))
        assert len(result.vectors) == 4
        assert [len(call) for call in recording.calls] == [3, 1]

    asyncio.run(scenario())


def test_embedding_adapter_applies_timeout_per_provider_batch() -> None:
    class SlowRecordingModel(RecordingEmbeddingModel):
        def __init__(self, delays: list[float]) -> None:
            super().__init__()
            self._delays = list(delays)

        async def embed(self, inputs, *, input_type, settings=None):
            await asyncio.sleep(self._delays.pop(0))
            return await super().embed(inputs, input_type=input_type, settings=settings)

    async def scenario() -> None:
        # Two 80 ms batches exceed one 120 ms deadline cumulatively, yet each fits independently.
        timely = SlowRecordingModel([0.08, 0.08])
        adapter = PydanticAIEmbeddingModel(
            embedder=Embedder(timely),
            profile=TEST_PROFILE,
            batch_size=1,
            limits=InferenceLimits(timeout_seconds=0.12),
        )
        result = await adapter.embed(("first", "second"))
        assert len(result.vectors) == 2
        assert result.usage.requests == 2

        # A single batch exceeding the deadline still raises InferenceTimeoutError and retains prior usage.
        slow_second = SlowRecordingModel([0.02, 0.25])
        failing = PydanticAIEmbeddingModel(
            embedder=Embedder(slow_second),
            profile=TEST_PROFILE,
            batch_size=1,
            limits=InferenceLimits(timeout_seconds=0.1),
        )
        with pytest.raises(InferenceTimeoutError) as timed_out:
            await failing.embed(("first", "second"))
        assert timed_out.value.usage is not None
        assert timed_out.value.usage.requests == 1

    asyncio.run(scenario())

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

"""Optional adapters backed by application-injected Pydantic AI objects."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, replace
from typing import Any, Generic, Literal, Self, TypeVar, cast

from pydantic import BaseModel, Field
from typing_extensions import override

from powercontext._logging import log_safely
from powercontext.builtin.artifacts.memory.canonical import canonical_embedding
from powercontext.builtin.artifacts.memory.models import EmbeddingProfile
from powercontext.builtin.artifacts.prompt.models import ResolvedPrompt
from powercontext.builtin.artifacts.prompt.service import current_prompt
from powercontext.builtin.inference.budget import (
    GENERATION_OPERATIONS,
    EffectiveRequestBudget,
    EmbeddingBudget,
    plan_embedding_batches,
)
from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferenceConfigurationError,
    InferenceError,
    InferencePrivacyError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
    find_admission_error,
    find_privacy_error,
)
from powercontext.builtin.inference.models import (
    ConversationReply,
    ConversationTurn,
    EmbeddingResult,
    GenerationResult,
    InferenceUsage,
    combine_inference_usage,
)
from powercontext.builtin.inference.observability import (
    ProviderObservationSource,
    current_provider_observer,
    provider_name,
)
from powercontext.builtin.inference.processing_calls import (
    CallResult,
    bounded_retry_after,
    embedding_contract,
    generation_contract,
    processing_model_call,
    transient_failure,
)
from powercontext.builtin.inference.request_accounting import BudgetedModel, budgeted_exchange, watch_provider_retries
from powercontext.builtin.inference.usage import approved_usage, collect_approved_usage
from powercontext.builtin.inference.window_reservations import reserve_embedding_batch
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
    diagnostics_of,
    stage_for_operation,
)


class PydanticAIConfigurationError(InferenceConfigurationError):
    """Raised when the Pydantic AI adapter cannot be configured safely."""

    def __init__(self, code: str, detail: object | None = None) -> None:
        self.code = code
        self.detail = detail
        messages = {
            "dependency": "Pydantic AI adapters require the 'powercontext[builtin]' optional dependency",
            "model-instance": "model must be an already constructed Pydantic AI Model",
            "instructions": "Pydantic AI instructions must not be empty",
            "schema": "Pydantic AI input or output schema is not supported",
            "input-type": f"generation input must be {detail}",
            "serialize": "generation input could not be serialized",
            "embedder-instance": "embedder must contain an already constructed Pydantic AI embedding model",
            "embedding-model": "embedder does not contain a Pydantic AI embedding model",
            "embedding-batch-size": "embedding batch size must be positive",
            "embedding-input-override": "embedding extra_body must not override input",
            "dimension-positive": "embedding profile dimension must be positive",
            "profile-identifiers": "embedding profile identifiers must not be empty",
            "provider-rejected": "provider rejected the configured Pydantic AI request",
            "pydantic-rejected": "Pydantic AI rejected the configured request",
        }
        message = messages.get(code, f"Pydantic AI adapter is not configured correctly: {code}")
        if code == "provider-rejected" and detail is not None:
            # The detail is structured (e.g. "HTTP 400"), never the raw provider response body.
            message = f"{message} ({detail})"
        super().__init__(message)


try:
    from pydantic import PydanticSchemaGenerationError, PydanticUserError, TypeAdapter, ValidationError
    from pydantic_ai import Agent, Embedder, ModelRetry, NativeOutput, PromptedOutput, RunContext
    from pydantic_ai.embeddings import EmbeddingModel as PydanticAIEmbeddingModelBase
    from pydantic_ai.embeddings import merge_embedding_settings
    from pydantic_ai.exceptions import (
        ConcurrencyLimitExceeded,
        ModelAPIError,
        ModelConnectionError,
        ModelContextWindowExceededError,
        ModelHTTPError,
        ModelQuotaExceededError,
        ModelRateLimitError,
        ModelRequestRejectedError,
        ModelServerError,
        ModelUnavailableError,
        UnexpectedModelBehavior,
        UsageLimitExceeded,
        UserError,
    )
    from pydantic_ai.messages import (
        ModelMessage,
        ModelRequest,
        ModelResponse,
        UserPromptPart,
    )
    from pydantic_ai.models import Model, ModelRequestParameters
    from pydantic_ai.models.instrumented import InstrumentedModel
    from pydantic_ai.models.wrapper import WrapperModel
    from pydantic_ai.profiles.anthropic import ANTHROPIC_THINKING_BUDGET_MAP
    from pydantic_ai.profiles.openai import SAMPLING_PARAMS
    from pydantic_ai.settings import ModelSettings, merge_model_settings
    from pydantic_ai.usage import RunUsage, UsageLimits
    from pydantic_core import PydanticSerializationError
except ModuleNotFoundError as error:  # pragma: no cover - exercised in a dependency-free environment
    if error.name is None or error.name.split(".", maxsplit=1)[0] not in {"pydantic", "pydantic_ai", "pydantic_core"}:
        raise
    raise PydanticAIConfigurationError("dependency") from error

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")

logger = logging.getLogger(__name__)


# Sampling settings the Anthropic adapter drops for models that reject them (pydantic_ai ANTHROPIC_SAMPLING_PARAMS).
_ANTHROPIC_SAMPLING_PARAMS = ("temperature", "top_p", "top_k")
# The max_tokens the Anthropic adapter sends when a request sets none (pydantic_ai anthropic _default_max_tokens).
_ANTHROPIC_DEFAULT_MAX_TOKENS = 16384
_ANTHROPIC_LEGACY_DEFAULT_MAX_TOKENS = 4096
_ANTHROPIC_MIN_TOKENS_AFTER_THINKING_BUDGET = 4096


def _anthropic_default_max_tokens(profile: Any, settings: dict[str, object]) -> int:
    """Return the max_tokens the pinned Anthropic adapter sends when the settings set none."""

    if profile.get("anthropic_rejects_max_tokens_beyond_context_window", False):
        default = _ANTHROPIC_LEGACY_DEFAULT_MAX_TOKENS
    else:
        default = profile.get("anthropic_max_output_tokens") or _ANTHROPIC_DEFAULT_MAX_TOKENS
    # The wire thinking object: extra_body wins over anthropic_thinking, which wins over unified thinking.
    extra_body = settings.get("extra_body")
    thinking = extra_body.get("thinking") if isinstance(extra_body, Mapping) else None
    if not isinstance(thinking, Mapping):
        thinking = settings.get("anthropic_thinking")
        level = settings.get("thinking")
        if (
            not thinking
            and level
            and profile.get("supports_thinking", False)
            and not profile.get("anthropic_supports_adaptive_thinking", False)
        ):
            thinking = {"type": "enabled", "budget_tokens": ANTHROPIC_THINKING_BUDGET_MAP.get(level)}
    enabled = isinstance(thinking, Mapping) and thinking.get("type") == "enabled"
    budget = thinking.get("budget_tokens") if enabled else None
    return max(default, (budget if isinstance(budget, int) else 0) + _ANTHROPIC_MIN_TOKENS_AFTER_THINKING_BUDGET)


def _unwrap_model(model: Model) -> Model:
    while isinstance(model, WrapperModel):
        model = model.wrapped
    return model


def _receipt_model_settings(model: Model, settings: ModelSettings | None) -> dict[str, object]:
    """Return settings that the pinned provider will pass to its request builder."""

    effective = dict(settings or {})
    profile = getattr(model, "profile", None)
    if not hasattr(profile, "get"):
        return effective
    adapter = _unwrap_model(model)
    # An adapter instance can only come from a loaded module. Inspect it
    # without importing an unrelated provider SDK to classify this request.
    anthropic_model = getattr(sys.modules.get("pydantic_ai.models.anthropic"), "AnthropicModel", ())
    if isinstance(adapter, anthropic_model) and "max_tokens" not in effective:
        effective["max_tokens"] = _anthropic_default_max_tokens(profile, effective)
    if profile.get("anthropic_disallows_sampling_settings", False):
        for setting in _ANTHROPIC_SAMPLING_PARAMS:
            effective.pop(setting, None)
    elif _openai_reasoning_drops_sampling(profile, effective):
        for setting in SAMPLING_PARAMS:
            effective.pop(setting, None)
    openai_models = sys.modules.get("pydantic_ai.models.openai")
    if isinstance(
        adapter, (getattr(openai_models, "OpenAIChatModel", ()), getattr(openai_models, "OpenAIResponsesModel", ()))
    ):
        # The OpenAI adapters drop these last, after deciding whether reasoning drops sampling.
        for setting in profile.get("openai_unsupported_model_settings", ()):
            effective.pop(setting, None)
    return effective


def _openai_reasoning_drops_sampling(profile: Any, settings: dict[str, object]) -> bool:
    """Whether the pinned OpenAI adapter drops sampling settings because reasoning is active or always on."""

    if not profile.get("openai_supports_reasoning", False):
        return False
    efforts = profile.get("openai_reasoning_efforts")
    supports_effort_none = (
        "none" in efforts if efforts is not None else profile.get("openai_supports_reasoning_effort_none", False)
    )
    if not supports_effort_none:
        return True
    reasoning_effort = settings.get("openai_reasoning_effort")
    if reasoning_effort is not None:
        return reasoning_effort != "none"
    if (thinking := settings.get("thinking")) is not None and profile.get("supports_thinking", False):
        return thinking is not False
    return bool(profile.get("thinking_enabled_by_default", False))


class InferenceLimits(BaseModel):
    """Bound one Pydantic AI call by wall-clock time and model requests."""

    timeout_seconds: float = Field(default=30.0, gt=0)
    max_requests: int = Field(default=2, ge=1)
    max_output_tokens_per_request: int | None = Field(default=None, ge=1)
    output_tokens_limit: int | None = Field(default=None, ge=1)
    allow_continuations: bool = True


_TRUNCATED_FINISH_REASONS = {"length", "max_tokens", "max_output_tokens", "max_completion_tokens"}
_SAFE_FINISH_REASONS = _TRUNCATED_FINISH_REASONS | {
    "stop",
    "end_turn",
    "tool_call",
    "tool_calls",
    "tool_use",
    "content_filter",
    "error",
    "pause_turn",
}


@dataclass(slots=True)
class _GenerationResponseEvidence:
    latest: ProcessingDiagnostics | None = None
    cache_read_missing: bool = False


_response_evidence: ContextVar[_GenerationResponseEvidence | None] = ContextVar(
    "powercontext_generation_response_evidence", default=None
)


@asynccontextmanager
async def _generation_call(
    provider: ProviderObservationSource,
    operation: str,
    input_type: type,
    output_type: type,
    selections: tuple[ResolvedPrompt | None, ...],
    stage: str | None = None,
) -> AsyncIterator[_GenerationResponseEvidence]:
    """Apply processing admission before starting provider observations or an Agent run."""
    evidence = _GenerationResponseEvidence()
    token = _response_evidence.set(evidence)
    try:
        async with (
            processing_model_call(
                "generation",
                lambda: generation_contract(operation, stage, input_type, output_type, *selections),
                lambda error: processing_provider_failure(error, evidence),
            )
            if operation in _PROCESSING_OPERATIONS or operation.startswith("artifact_dreaming")
            else nullcontext()
        ):
            with provider.operation():
                yield evidence
    finally:
        _response_evidence.reset(token)


def _response_diagnostics(response: ModelResponse) -> ProcessingDiagnostics | None:
    with suppress(Exception):
        normalized = response.finish_reason
        raw = (response.provider_details or {}).get("finish_reason")
        # Native adapters can preserve the reason only in their structured metadata.
        reason = normalized if normalized in _SAFE_FINISH_REASONS else None
        if isinstance(raw, str) and raw in _TRUNCATED_FINISH_REASONS and normalized not in _TRUNCATED_FINISH_REASONS:
            reason = raw
        response_id = response.provider_response_id
        return ProcessingDiagnostics(
            stage=ProcessingStage.GENERATION,
            reason=ProcessingFailureReason.OUTPUT_TRUNCATED if reason in _TRUNCATED_FINISH_REASONS else None,
            provider_request_id=(
                response_id
                if isinstance(response_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", response_id)
                else None
            ),
            finish_reason=reason,
            failure_location="provider-response",
        )
    return None


# A rejected input, ambiguous permission error, or bare HTTP status must never
# disable a deployment. Only use bounded, machine-readable provider facts.
_CONFIGURATION_CODES = frozenset({
    "invalid_api_key",
    "invalid_api_key_error",
    "authentication_error",
    "invalid_authentication",
    "insufficient_quota",
    "billing_error",
    "billing_hard_limit_reached",
    "quota_exceeded",
    "model_not_found",
    "deployment_not_found",
    "DeploymentNotFound",
})
_PROCESSING_OPERATIONS = GENERATION_OPERATIONS - {"memory.rerank", "memory.write-gate", "prompt_demonstrations"}


def _confirmed_configuration_error(error: ModelAPIError, *, static_parameters: bool) -> bool:
    if isinstance(error, ModelQuotaExceededError) and not isinstance(error, ModelHTTPError):
        return True
    body = error.body
    if isinstance(body, dict):
        body = body.get("error", body)
    codes = (error.provider_error_code, error.provider_error_type)
    if isinstance(body, dict):
        codes += (body.get("code"), body.get("type"))
        # A provider may reject a per-input tool or field. Only a named, static
        # setting is evidence that the deployment itself cannot serve this call.
        if (
            static_parameters
            and "unsupported_parameter" in codes
            and body.get("param")
            in (
                "temperature",
                "max_tokens",
                "max_completion_tokens",
                "top_p",
                "top_k",
                "dimensions",
            )
        ):
            return True
    return any(isinstance(code, str) and code in _CONFIGURATION_CODES for code in codes)


def processing_provider_failure(
    error: Exception, evidence: _GenerationResponseEvidence | None = None, *, static_parameters: bool = True
) -> tuple[CallResult, float | None] | None:
    """Identify provider facts across normalized adapters and direct plugin calls."""
    if isinstance(error, InvalidInferenceOutputError):
        diagnostics = diagnostics_of(error)
        if (diagnostics is not None and diagnostics.reason is ProcessingFailureReason.USAGE_LIMIT) or (
            evidence is not None and evidence.latest is None
        ):
            return None
        return "invalid_output", None

    # Structured adapters normalize provider failures. Direct plugin calls keep
    # the original exception. Never traverse an arbitrary chain of local errors.
    provider = (
        error.__cause__ if isinstance(error, (InferenceUnavailableError, PydanticAIConfigurationError)) else error
    )
    if not isinstance(provider, ModelAPIError) or provider.in_stream:
        return None
    if isinstance(provider, ModelConnectionError):
        # Connection failures can be specific to a node even when several Scopes are affected.
        return None
    status = provider.status_code if isinstance(provider, ModelHTTPError) else None
    if status in {408, 504}:
        return None
    if _looks_like_context_overflow(provider):
        # A confirmed rejection interrupts an outage streak without proving recovery.
        return "input_rejected", bounded_retry_after(provider.retry_after)
    if _confirmed_configuration_error(provider, static_parameters=static_parameters):
        return "configuration", bounded_retry_after(provider.retry_after)
    if isinstance(provider, ModelRateLimitError):
        status = 429
    elif isinstance(provider, (ModelUnavailableError, ModelServerError)):
        status = 503
    return transient_failure(status, provider.retry_after)


class _ResponseDiagnosticsModel(WrapperModel):
    """Capture terminal response metadata while preserving the continuation policy."""

    def __init__(self, wrapped: Model, *, allow_continuations: bool) -> None:
        super().__init__(wrapped)
        self._allow_continuations = allow_continuations
        watch_provider_retries(wrapped)
        # Only this adapter distinguishes an explicit cache-read zero from the SDK's default zero.
        chat_adapter = sys.modules.get("powercontext.builtin.inference.openai_chat")
        self._tracks_missing_cache_reads = isinstance(
            _unwrap_model(wrapped), getattr(chat_adapter, "OpenAIChatUsageModel", ())
        )

    @override
    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        evidence = _response_evidence.get()
        if evidence is not None:
            evidence.latest = None
        response = await self.wrapped.request(messages, model_settings, model_request_parameters)
        diagnostics = _response_diagnostics(response)
        if evidence is not None:
            evidence.latest = diagnostics
            if (
                self._tracks_missing_cache_reads
                and not response.usage.cache_read_tokens
                and response.usage.details.get("cache_read_tokens") != 0
            ):
                evidence.cache_read_missing = True
        truncated = diagnostics is not None and diagnostics.reason is ProcessingFailureReason.OUTPUT_TRUNCATED
        if not self._allow_continuations and (response.state != "complete" or truncated):
            raise attach_diagnostics(
                InvalidInferenceOutputError("generate", "provider continuation is not allowed"), diagnostics
            ) from None
        return response


class StreamingAggregateModel(WrapperModel):
    """Stream one request and aggregate the chunks into a complete response.

    Gateways in front of non-streaming inference endpoints may drop an idle
    HTTP exchange long before the configured generation timeout. Streaming the
    same request keeps the connection active. The watchdog bounds both opening
    the stream (sending the request and waiting for its first chunk) and the
    gap between model events (text, thinking, or tool-call parts). Provider
    heartbeat frames that are not yielded as model events do not reset it.
    The wall-clock budget stays owned by the calling generator.

    The aggregate is read from the drained stream, so parts whose deltas
    interleave keep every update. A provider stream is accepted only when it
    reports a finish reason: one that ends without its terminal event (for
    example a gateway that drops the connection before the final chunk) is
    rejected instead of being returned truncated. Streams without a provider
    behind them end when their event iterator ends and are accepted without a
    finish reason. The complete-state guard rejects provider continuations
    (separately billed follow-up requests) and streams the provider left
    unfinished.
    """

    def __init__(self, wrapped: Model, *, idle_timeout_seconds: float = 60.0) -> None:
        if idle_timeout_seconds <= 0:
            raise InferenceConfigurationError("stream-idle-timeout-seconds")
        super().__init__(wrapped)
        self._idle_timeout_seconds = idle_timeout_seconds

    @override
    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        async with AsyncExitStack() as stack:
            # Entering the stream context sends the provider request and waits for
            # its first chunk, so the watchdog bounds that phase too, not just the
            # gaps between later events.
            stream = await asyncio.wait_for(
                stack.enter_async_context(
                    self.wrapped.request_stream(messages, model_settings, model_request_parameters)
                ),
                timeout=self._idle_timeout_seconds,
            )
            events = stream.__aiter__()
            while True:
                try:
                    # Watch the gap between model events instead of the whole exchange.
                    await asyncio.wait_for(anext(events), timeout=self._idle_timeout_seconds)
                except StopAsyncIteration:
                    break
            # The parts manager kept applying every delta, including to parts whose
            # updates interleave with other parts, so the drained stream is the
            # authority for the aggregated response.
            response = stream.get()
        if response.state != "complete":
            raise attach_diagnostics(
                InvalidInferenceOutputError(
                    "generate",
                    "provider continuation is not allowed"
                    if response.state == "suspended"
                    else "provider stream ended before completion",
                ),
                _response_diagnostics(response),
            )
        if (
            stream.provider_name is not None
            and response.finish_reason is None
            and not (response.provider_details or {}).get("finish_reason")
        ):
            # A provider stream can end cleanly without its terminal event, for
            # example when a gateway drops the connection before the final chunk.
            # The accumulated content is then truncated even though the stream
            # state defaults to complete, so a missing finish reason is rejected.
            raise attach_diagnostics(
                InvalidInferenceOutputError("generate", "provider stream ended without a completion signal"),
                _response_diagnostics(response),
            )
        if response.usage.input_tokens == 0 and response.usage.output_tokens == 0:
            # Some gateways stream the response without a final usage chunk; usage
            # statistics for this request will be missing. Warn without failing: the
            # aggregated response itself is valid.
            log_safely(
                logger,
                logging.WARNING,
                "Streamed generation completed without provider usage; usage statistics will be incomplete",
                extra={
                    "event": "inference.generation.usage_missing",
                    "operation": "generate",
                    "unit": "inference",
                },
            )
        return response


class PydanticAIStructuredGenerator(Generic[InputT, OutputT]):
    """Bind one injected Pydantic AI model to fixed instructions and schemas."""

    def __init__(  # noqa: C901 - bind schema, request budgets, diagnostics and tracing at one boundary
        self,
        *,
        model: Model,
        instructions: str,
        input_type: type[InputT],
        output_type: type[OutputT],
        limits: InferenceLimits | None = None,
        model_settings: ModelSettings | None = None,
        name: str | None = None,
        prompt_key: str | None = None,
        output_check: Callable[[InputT, OutputT], None] | None = None,
        input_renderer: Callable[[InputT], str] | None = None,
        budget: EffectiveRequestBudget | None = None,
        operation: str | None = None,
        stage: str | None = None,
        prefer_native_output: bool = False,
    ) -> None:
        if isinstance(model, str) or not isinstance(model, Model):
            raise PydanticAIConfigurationError("model-instance")
        if not instructions.strip():
            raise PydanticAIConfigurationError("instructions")
        if budget is not None and not operation:
            raise PydanticAIConfigurationError("budget-operation")
        self._budget = budget
        self._exchange_operation = operation or ""
        self._stage = stage
        self._limits = InferenceLimits() if limits is None else limits
        self._receipt_model = model
        self._input_type = input_type
        self._output_type = output_type
        self._output_fields = (
            frozenset(output_type.model_fields)
            if isinstance(output_type, type) and issubclass(output_type, BaseModel)
            else frozenset()
        )
        self._prompt_key = prompt_key
        self._input_renderer = input_renderer
        self._provider_observations = ProviderObservationSource(
            provider_name(model.system), "generation", current_provider_observer()
        )
        try:
            self._input_adapter = TypeAdapter(input_type)
            bounded_settings = model_settings
            if budget is not None:
                merged = merge_model_settings(model.settings, model_settings) or {}
                requested = self._limits.max_output_tokens_per_request or merged.get("max_tokens")
                self._budget = budget.with_output_limit(requested)
                self._limits = self._limits.model_copy(
                    update={"max_output_tokens_per_request": self._budget.output_reserve_tokens}
                )
            if self._limits.max_output_tokens_per_request is not None:
                bounded_settings = merge_model_settings(
                    model_settings,
                    ModelSettings(max_tokens=self._limits.max_output_tokens_per_request),
                )
            self._receipt_settings = _receipt_model_settings(
                model,
                merge_model_settings(model.settings, bounded_settings),
            )
            # Keep the instrumentation outermost so Agent retains run spans and prompt metadata.
            if isinstance(model, InstrumentedModel):
                model = copy(model)
                model.wrapped = _ResponseDiagnosticsModel(
                    model.wrapped, allow_continuations=self._limits.allow_continuations
                )
            else:
                model = _ResponseDiagnosticsModel(model, allow_continuations=self._limits.allow_continuations)
            profile = getattr(model, "profile", None)
            supports_native = bool(profile) and bool(profile.get("supports_json_schema_output", False))
            output_spec: Any = (
                NativeOutput(output_type) if prefer_native_output and supports_native else PromptedOutput(output_type)
            )
            self._agent = Agent(
                model if budget is None else BudgetedModel.wrap(model),
                deps_type=input_type,
                output_type=output_spec,
                instructions=instructions,
                model_settings=bounded_settings,
                retries=self._limits.max_requests - 1,
                name=name,
            )
        except (PydanticSchemaGenerationError, PydanticUserError, UserError) as error:
            raise PydanticAIConfigurationError("schema") from error
        if output_check is not None:
            # A rule relating output to input is returned to the model like a schema error, within the same budget.
            # The InvalidInferenceOutputError detail is sent to the provider, so it must name the rule, not content.

            def check(context: RunContext[InputT], output: Any) -> Any:
                try:
                    output_check(context.deps, cast(OutputT, output))
                except InvalidInferenceOutputError as error:
                    raise ModelRetry(error.detail) from error
                return output

            self._agent.output_validator(check)

    def receipt_configuration(self) -> dict[str, object]:
        """Report the bound model and effective non-content controls for receipt validation."""
        model_name = getattr(self._receipt_model, "model_name", None)
        system = getattr(self._receipt_model, "system", None)
        if not isinstance(model_name, str) or not isinstance(system, str):
            raise TypeError("rerank model identity unavailable")  # noqa: TRY003
        return {
            "model": f"{system}:{model_name}",
            "effective_settings": {
                **(self._receipt_settings or {}),
                "allow_continuations": self._limits.allow_continuations,
                **(
                    {"output_tokens_limit": self._limits.output_tokens_limit}
                    if self._limits.output_tokens_limit is not None
                    else {}
                ),
            },
            "timeout_seconds": self._limits.timeout_seconds,
            "max_requests": self._limits.max_requests,
        }

    async def generate(self, value: InputT, /) -> GenerationResult[OutputT]:
        """Generate one structured value within the configured request and time limits."""

        if not isinstance(value, self._input_type):
            raise PydanticAIConfigurationError("input-type", self._input_type.__qualname__)
        try:
            prompt = (
                self._input_adapter.dump_json(value).decode("utf-8")
                if self._input_renderer is None
                else self._input_renderer(value)
            )
        except (PydanticSerializationError, PydanticUserError, ValidationError, UnicodeError) as error:
            raise PydanticAIConfigurationError("serialize") from error

        selection = None if self._prompt_key is None else current_prompt(self._prompt_key)
        async with _generation_call(
            self._provider_observations,
            self._exchange_operation,
            self._input_type,
            self._output_type,
            (selection,),
            self._stage,
        ) as evidence:
            run_usage = RunUsage()
            raw_usage: list[InferenceUsage] = []
            try:
                # Agent.override uses task-local state; concurrent Scopes never mutate a shared Agent.
                # A deployment system prompt replaces the built-in instructions even when Auto selects no Artifact.
                override = (
                    self._agent.override(instructions=selection.compiled_instructions)
                    if selection is not None
                    and (selection.selection == "artifact" or selection.system_prompt_id is not None)
                    else nullcontext()
                )
                exchange = (
                    nullcontext()
                    if self._budget is None
                    else budgeted_exchange(self._budget, operation=self._exchange_operation, stage=self._stage)
                )
                with override, exchange, collect_approved_usage() as raw_usage:
                    result = await asyncio.wait_for(
                        self._agent.run(
                            prompt,
                            deps=value,
                            usage=run_usage,
                            usage_limits=UsageLimits(
                                request_limit=self._limits.max_requests,
                                output_tokens_limit=self._limits.output_tokens_limit,
                            ),
                            metadata=None if selection is None else selection.trace_attributes(),
                        ),
                        timeout=self._limits.timeout_seconds,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                mapped = _map_generation_error(
                    error,
                    timeout_seconds=self._limits.timeout_seconds,
                    run_usage=run_usage,
                    raw_usage=raw_usage,
                    evidence=evidence,
                    output_fields=self._output_fields,
                )
                if mapped is None or mapped is error:
                    raise
                raise mapped from error

            usage = (
                approved_usage(raw_usage)
                if raw_usage
                else _generation_usage(result.usage, cache_read_missing=evidence.cache_read_missing)
            )
            return GenerationResult(output=cast(OutputT, result.output), usage=usage)


class PydanticAIConversationGenerator:
    """Continue one text conversation with an injected Pydantic AI model.

    Each turn sends its instructions, the earlier messages unchanged and one new message. The reply is plain text
    checked by the turn itself, so every step of a conversation shares one request prefix whatever shape its reply has.
    """

    def __init__(
        self,
        *,
        model: Model,
        limits: InferenceLimits | None = None,
        model_settings: ModelSettings | None = None,
        name: str | None = None,
        budget: EffectiveRequestBudget | None = None,
        operation: str | None = None,
    ) -> None:
        if isinstance(model, str) or not isinstance(model, Model):
            raise PydanticAIConfigurationError("model-instance")
        if budget is not None and not operation:
            raise PydanticAIConfigurationError("budget-operation")
        self._budget = budget
        self._exchange_operation = operation or ""
        self._limits = InferenceLimits() if limits is None else limits
        self._provider_observations = ProviderObservationSource(
            provider_name(model.system), "generation", current_provider_observer()
        )
        bounded_settings = model_settings
        if budget is not None:
            merged = merge_model_settings(model.settings, model_settings) or {}
            requested = self._limits.max_output_tokens_per_request or merged.get("max_tokens")
            self._budget = budget.with_output_limit(requested)
            self._limits = self._limits.model_copy(
                update={"max_output_tokens_per_request": self._budget.output_reserve_tokens}
            )
        if self._limits.max_output_tokens_per_request is not None:
            bounded_settings = merge_model_settings(
                model_settings,
                ModelSettings(max_tokens=self._limits.max_output_tokens_per_request),
            )
        # Keep the instrumentation outermost so Agent retains run spans and prompt metadata.
        if isinstance(model, InstrumentedModel):
            model = copy(model)
            model.wrapped = _ResponseDiagnosticsModel(
                model.wrapped, allow_continuations=self._limits.allow_continuations
            )
        else:
            model = _ResponseDiagnosticsModel(model, allow_continuations=self._limits.allow_continuations)
        self._agent = Agent(
            model if budget is None else BudgetedModel.wrap(model),
            deps_type=ConversationTurn,
            output_type=str,
            model_settings=bounded_settings,
            retries=self._limits.max_requests - 1,
            name=name,
        )

        def check(context: RunContext[ConversationTurn[Any]], output: str) -> Any:
            try:
                return context.deps.check(output)
            except InvalidInferenceOutputError as error:
                raise ModelRetry(error.detail) from error

        self._agent.output_validator(check)

    async def generate(self, value: ConversationTurn[OutputT], /) -> GenerationResult[ConversationReply[OutputT]]:
        """Generate one checked reply within the configured request and time limits."""

        if not value.instructions.strip():
            raise PydanticAIConfigurationError("instructions")
        exchange = (
            nullcontext()
            if self._budget is None
            else budgeted_exchange(self._budget, operation=self._exchange_operation)
        )
        with self._agent.override(instructions=value.instructions), exchange:
            result, usage = await _run_bounded(
                lambda run_usage, usage_limits: self._agent.run(
                    value.message,
                    deps=value,
                    message_history=cast("list[ModelMessage]", list(value.history)) or None,
                    usage=run_usage,
                    usage_limits=usage_limits,
                    metadata=None if value.metadata is None else dict(value.metadata),
                ),
                self._limits,
                self._provider_observations,
                self._exchange_operation,
                value.stage,
            )
        history = tuple(result.all_messages())
        reply = ConversationReply(output=cast(OutputT, result.output), history=history, transcript=_transcript(history))
        return GenerationResult(output=reply, usage=usage)


def _transcript(messages: Sequence[ModelMessage], /) -> tuple[str, ...]:
    """The text a later turn resends for these messages: prompts, replies and correction requests."""

    texts: list[str] = []
    for message in messages:
        for part in message.parts:
            # A correction request is sent as its rendered response; every other text part is sent as its content.
            rendered = getattr(part, "model_response", None)
            content = rendered() if callable(rendered) else getattr(part, "content", None)
            if isinstance(content, str):
                texts.append(content)
    return tuple(texts)


async def _run_bounded(
    run: Callable[[RunUsage, UsageLimits], Awaitable[Any]],
    limits: InferenceLimits,
    provider: ProviderObservationSource,
    operation: str,
    stage: str | None,
    /,
) -> tuple[Any, InferenceUsage]:
    """Run one Agent call within the limits and map its failures, keeping the usage known so far."""

    run_usage = RunUsage()
    raw_usage: list[InferenceUsage] = []
    # All turns of one-pass Atomic Memory share the combined instructions.
    keys = ("atomic_memory.extract", "atomic_memory.reconcile")
    selections = tuple(current_prompt(key) for key in keys) if operation in keys else (current_prompt(operation),)
    async with _generation_call(
        provider, operation, ConversationTurn, ConversationReply, selections, stage
    ) as evidence:
        try:
            with collect_approved_usage() as raw_usage:
                result = await asyncio.wait_for(
                    run(
                        run_usage,
                        UsageLimits(request_limit=limits.max_requests, output_tokens_limit=limits.output_tokens_limit),
                    ),
                    timeout=limits.timeout_seconds,
                )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            mapped = _map_generation_error(
                error,
                timeout_seconds=limits.timeout_seconds,
                run_usage=run_usage,
                raw_usage=raw_usage,
                evidence=evidence,
            )
            if mapped is None or mapped is error:
                raise
            raise mapped from error
    usage = (
        approved_usage(raw_usage)
        if raw_usage
        else _generation_usage(result.usage, cache_read_missing=evidence.cache_read_missing)
    )
    return result, usage


class PydanticAIEmbeddingModel:
    """Adapt an injected Pydantic AI Embedder to the PowerContext embedding port."""

    def __init__(
        self,
        *,
        embedder: Embedder,
        profile: EmbeddingProfile,
        batch_size: int = 10,
        limits: InferenceLimits | None = None,
        budget: EmbeddingBudget | None = None,
    ) -> None:
        if not isinstance(embedder, Embedder) or isinstance(embedder.model, str):
            raise PydanticAIConfigurationError("embedder-instance")
        if not isinstance(embedder.model, PydanticAIEmbeddingModelBase):
            raise PydanticAIConfigurationError("embedding-model")
        if profile.dimension < 1:
            raise PydanticAIConfigurationError("dimension-positive")
        if batch_size < 1:
            raise PydanticAIConfigurationError("embedding-batch-size")
        if not profile.profile_id.strip() or not profile.model.strip() or not profile.normalization.strip():
            raise PydanticAIConfigurationError("profile-identifiers")
        self._embedder = embedder
        watch_provider_retries(embedder.model)
        self._provider_observations = ProviderObservationSource(
            provider_name(embedder.model.system), "embedding", current_provider_observer()
        )
        self.profile = profile
        self._batch_size = batch_size
        self._limits = InferenceLimits() if limits is None else limits
        self._budget = budget

    def _without_instrumentation(self) -> Self:
        """Copy this adapter for readiness without changing operational tracing."""

        adapter = copy(self)
        adapter._embedder = copy(self._embedder)
        adapter._embedder.instrument = False
        return adapter

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        """Embed documents and validate order, count, dimension, and finite values."""

        return await self._embed(texts, input_type="document")

    async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        """Embed retrieval queries and validate order, count, dimension, and finite values."""

        return await self._embed(texts, input_type="query")

    async def _embed(self, texts: tuple[str, ...], *, input_type: Literal["document", "query"]) -> EmbeddingResult:
        """Embed one document or query batch through Pydantic AI."""

        if not texts:
            return EmbeddingResult(vectors=())

        # Reject invalid options and oversized inputs before claiming a recovery trial.
        batches = self._plan_batches(texts)
        async with processing_model_call(
            "embedding", lambda: embedding_contract(self.profile, input_type), processing_provider_failure
        ):
            try:
                with self._provider_observations.operation():
                    result = await self._embed_batches(batches, input_type=input_type)
            except asyncio.CancelledError:
                raise
            except InvalidInferenceOutputError:
                raise
            except ValidationError as error:
                # Malformed provider output is an invalid-output failure, not a
                # transient availability failure; match the structured mapping.
                mapped = _map_error(error, operation="embed", timeout_seconds=self._limits.timeout_seconds)
                if mapped is None:
                    raise
                raise mapped from error
            except ValueError as error:
                raise InferenceUnavailableError("embed") from error
            except Exception as error:
                mapped = _map_error(error, operation="embed", timeout_seconds=self._limits.timeout_seconds)
                if mapped is None:
                    raise
                if mapped is error:
                    raise
                raise mapped from error

            return result

    def _plan_batches(self, texts: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
        # The pinned Embedder stores its defaults privately. Use its merge rule, including model overrides.
        settings = merge_embedding_settings(self._embedder._get_model().settings, self._embedder._settings)
        extra_body = (settings or {}).get("extra_body")
        if isinstance(extra_body, Mapping) and "input" in extra_body:
            raise PydanticAIConfigurationError("embedding-input-override")
        return plan_embedding_batches(self._budget, texts, self._batch_size)

    async def _embed_batches(
        self, batches: tuple[tuple[str, ...], ...], *, input_type: Literal["document", "query"]
    ) -> EmbeddingResult:
        vectors: list[tuple[float, ...]] = []
        usage = InferenceUsage(requests=0)
        for batch in batches:
            try:
                await reserve_embedding_batch(self._budget, batch)
                with collect_approved_usage() as raw_usage:
                    result = await asyncio.wait_for(
                        self._embedder.embed(batch, input_type=input_type),
                        timeout=self._limits.timeout_seconds,
                    )
                batch_usage = (
                    approved_usage(raw_usage)
                    if raw_usage
                    else InferenceUsage(requests=1, input_tokens=result.usage.input_tokens)
                )
                usage = combine_inference_usage(usage, batch_usage)
                vectors.extend(
                    self._validated_vectors(batch, result.inputs, result.input_type, result.embeddings, input_type)
                )
            except Exception as error:
                mapped = _map_error(error, operation="embed", timeout_seconds=self._limits.timeout_seconds)
                if mapped is not None and usage.requests:
                    mapped.usage = usage if mapped.usage is None else combine_inference_usage(usage, mapped.usage)
                    if isinstance(mapped, InferenceBudgetExceededError):
                        mapped.requests_sent += usage.requests
                if mapped is not None and mapped is not error:
                    raise mapped from error
                raise
        return EmbeddingResult(
            vectors=tuple(vectors),
            usage=usage,
        )

    def _validated_vectors(
        self,
        texts: tuple[str, ...],
        inputs: Sequence[str],
        input_type: str,
        values: Sequence[Sequence[float]],
        expected_input_type: Literal["document", "query"],
    ) -> tuple[tuple[float, ...], ...]:
        if input_type != expected_input_type:
            raise InvalidInferenceOutputError("embed", "provider returned the wrong input type")
        returned_inputs = tuple(inputs)
        rows = tuple(values)
        if returned_inputs != texts:
            raise InvalidInferenceOutputError("embed", "provider changed input order")
        if len(rows) != len(texts):
            raise InvalidInferenceOutputError("embed", "provider returned the wrong vector count")

        vectors: list[tuple[float, ...]] = []
        for row in rows:
            try:
                vectors.append(
                    canonical_embedding(
                        row,
                        dimension=self.profile.dimension,
                        normalization=self.profile.normalization,
                    )
                )
            except (TypeError, ValueError) as error:
                raise InvalidInferenceOutputError("embed", str(error)) from error
        return tuple(vectors)


async def probe_pydantic_ai_model(
    model: Model,
    /,
    *,
    timeout_seconds: float,
    model_settings: ModelSettings | None = None,
) -> None:
    """Send one minimal text request through an assembled generation model."""

    if isinstance(model, str) or not isinstance(model, Model):
        raise PydanticAIConfigurationError("model-instance")
    try:
        await asyncio.wait_for(
            model.request(
                [ModelRequest(parts=[UserPromptPart("Reply with one token.")])],
                merge_model_settings(model_settings, ModelSettings(max_tokens=16)),
                ModelRequestParameters(),
            ),
            timeout=timeout_seconds,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        mapped = _map_error(error, operation="generate", timeout_seconds=timeout_seconds)
        if mapped is None:
            raise
        if mapped is error:
            raise
        raise mapped from error


def _generation_usage(value: RunUsage, *, cache_read_missing: bool) -> InferenceUsage:
    # The SDK adds known counts even when some responses omitted the field.
    cache_read = None
    if not cache_read_missing:
        cache_read = value.cache_read_tokens or (0 if value.details.get("cache_read_tokens") == 0 else None)
    return InferenceUsage(
        requests=value.requests,
        input_tokens=value.input_tokens,
        output_tokens=value.output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=value.cache_write_tokens or None,
        reasoning_tokens=value.details.get("reasoning_tokens"),
        incomplete=value.input_tokens == 0 and value.output_tokens == 0,
    )


def _map_generation_error(
    error: Exception,
    *,
    timeout_seconds: float,
    run_usage: RunUsage,
    raw_usage: list[InferenceUsage],
    evidence: _GenerationResponseEvidence,
    output_fields: frozenset[str] = frozenset(),
) -> InferenceError | None:
    rejected = _checked_rule(error) if isinstance(error, UnexpectedModelBehavior) else None
    mapped = rejected or _map_error(
        error, operation="generate", timeout_seconds=timeout_seconds, output_fields=output_fields
    )
    if mapped is None:
        return None
    if mapped is not error and isinstance(mapped, InvalidInferenceOutputError):
        # Domain and schema failures both consume responses. Provider and SDK totals cover the same attempts.
        if raw_usage:
            mapped.usage = approved_usage(raw_usage)
        elif mapped.usage is None and run_usage.requests:
            mapped.usage = _generation_usage(run_usage, cache_read_missing=evidence.cache_read_missing)
        if rejected is None and evidence.latest is not None:
            _enrich_output_failure(mapped, evidence.latest)
        return mapped

    if raw_usage:
        prior = approved_usage(raw_usage)
        mapped.usage = prior if mapped.usage is None else combine_inference_usage(prior, mapped.usage)
    elif isinstance(mapped, (InferencePrivacyError, InferenceBudgetExceededError)) and run_usage.requests:
        prior = _generation_usage(run_usage, cache_read_missing=evidence.cache_read_missing)
        if isinstance(mapped, InferenceBudgetExceededError):
            prior = prior.model_copy(update={"requests": mapped.requests_sent})
        mapped.usage = prior if mapped.usage is None else combine_inference_usage(prior, mapped.usage)
    return mapped


def _enrich_output_failure(error: InferenceError, response: ProcessingDiagnostics) -> None:
    """Use evidence from the final response only for mapped output failures."""
    with suppress(Exception):
        original = diagnostics_of(error)
        if original is None or original.reason not in {
            ProcessingFailureReason.SCHEMA_INVALID,
            ProcessingFailureReason.JSON_INVALID,
        }:
            return
        if response.reason is ProcessingFailureReason.OUTPUT_TRUNCATED:
            attach_diagnostics(error, replace(response, cause_exception_type=original.cause_exception_type))
        else:
            attach_diagnostics(
                error,
                replace(
                    original, provider_request_id=response.provider_request_id, finish_reason=response.finish_reason
                ),
            )


def _checked_rule(error: BaseException) -> InvalidInferenceOutputError | None:
    cause = error.__cause__
    while cause is not None:
        if isinstance(cause, InvalidInferenceOutputError):
            return cause
        cause = cause.__cause__
    return None


_SAFE_RULE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")


def _validation_cause(error: BaseException) -> ValidationError | None:
    """Find the provider-output validation failure behind Pydantic AI's retry wrapper."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ValidationError):
            return cause
        cause = cause.__cause__
    return None


def _safe_rule(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if _SAFE_RULE.fullmatch(cleaned) else "unknown"


def _business_rule(error: ValidationError) -> str | None:
    """Return the server rule code carried by a model-level business rejection."""
    for item in error.errors(include_input=False):
        context = item.get("ctx")
        if not isinstance(context, dict):
            continue
        rule = getattr(context.get("error"), "code", None)
        if rule is not None:
            return _safe_rule(rule)
    return None


def _invalid_fields(error: ValidationError, output_fields: frozenset[str]) -> str | None:
    """Report only declared top-level fields and redact all other locations."""
    fields: dict[str, None] = {}
    for item in error.errors(include_input=False)[:8]:
        location = item["loc"]
        if location:
            field = location[0]
            fields[field if isinstance(field, str) and field in output_fields else "<unknown>"] = None
    return ",".join(fields)[:512] or None


def _map_error(  # noqa: C901 - bounded mapping across status codes and provider exception classes
    error: Exception,
    *,
    operation: str,
    timeout_seconds: float,
    output_fields: frozenset[str] = frozenset(),
) -> InferenceError | None:
    budget_error = find_admission_error(error)
    if budget_error is not None:
        return budget_error
    privacy_error = find_privacy_error(error)
    if privacy_error is not None:
        return privacy_error
    if isinstance(error, InferenceError):
        return error
    stage = stage_for_operation(operation)
    cause_type = type(error).__name__
    if isinstance(error, TimeoutError):
        return attach_diagnostics(
            InferenceTimeoutError(operation, timeout_seconds),
            ProcessingDiagnostics(stage=stage, reason=ProcessingFailureReason.TIMEOUT, cause_exception_type=cause_type),
        )
    if isinstance(error, ModelHTTPError):
        if error.status_code in {408, 504}:
            return attach_diagnostics(
                InferenceTimeoutError(operation, timeout_seconds),
                ProcessingDiagnostics(
                    stage=stage,
                    reason=ProcessingFailureReason.TIMEOUT,
                    cause_exception_type=cause_type,
                ),
            )
        if error.status_code in {409, 425, 429}:
            return attach_diagnostics(
                InferenceUnavailableError(operation),
                ProcessingDiagnostics(
                    stage=stage,
                    reason=(
                        ProcessingFailureReason.RATE_LIMIT
                        if error.status_code == 429
                        else ProcessingFailureReason.PROVIDER_UNAVAILABLE
                    ),
                    cause_exception_type=cause_type,
                ),
            )
        if error.status_code >= 500:
            return attach_diagnostics(
                InferenceUnavailableError(operation),
                ProcessingDiagnostics(
                    stage=stage,
                    reason=ProcessingFailureReason.PROVIDER_UNAVAILABLE,
                    cause_exception_type=cause_type,
                ),
            )
    if isinstance(error, (ModelHTTPError, ModelRequestRejectedError)):
        # Typed errors are authoritative; an uncategorized HTTP error still carries the provider's own
        # words, so the body-based check keeps classifying a limit Pydantic AI did not tag as one.
        reason = (
            ProcessingFailureReason.CONTEXT_OVERFLOW
            if _looks_like_context_overflow(error)
            else ProcessingFailureReason.CONFIGURATION
        )
        return attach_diagnostics(
            PydanticAIConfigurationError(
                "provider-rejected", detail=f"HTTP {error.status_code}" if isinstance(error, ModelHTTPError) else None
            ),
            ProcessingDiagnostics(
                stage=stage,
                reason=reason,
                failure_location="provider-response",
                cause_exception_type=cause_type,
            ),
        )
    if isinstance(error, (ModelAPIError, ConcurrencyLimitExceeded, OSError)):
        return attach_diagnostics(
            InferenceUnavailableError(operation),
            ProcessingDiagnostics(
                stage=stage,
                reason=ProcessingFailureReason.PROVIDER_UNAVAILABLE,
                cause_exception_type=cause_type,
            ),
        )
    if isinstance(error, UsageLimitExceeded):
        return attach_diagnostics(
            InvalidInferenceOutputError(operation, "provider did not return a valid result"),
            ProcessingDiagnostics(
                stage=stage or ProcessingStage.GENERATION,
                reason=ProcessingFailureReason.USAGE_LIMIT,
                failure_location="inference-limits",
                cause_exception_type=cause_type,
            ),
        )
    if isinstance(error, (UnexpectedModelBehavior, ValidationError)):
        embedding = stage is ProcessingStage.EMBEDDING
        if embedding:
            return attach_diagnostics(
                InvalidInferenceOutputError(operation, "provider did not return a valid result"),
                ProcessingDiagnostics(
                    stage=ProcessingStage.EMBEDDING,
                    reason=ProcessingFailureReason.INVALID_OUTPUT,
                    failure_location="provider-output",
                    cause_exception_type=cause_type,
                ),
            )
        validation = _validation_cause(error)
        if validation is not None:
            rule = _business_rule(validation)
            if rule is not None:
                return attach_diagnostics(
                    InvalidInferenceOutputError(operation, "provider did not return a valid result"),
                    ProcessingDiagnostics(
                        stage=ProcessingStage.BUSINESS_VALIDATION,
                        reason=ProcessingFailureReason.INVALID_OUTPUT,
                        failure_location="operation-contract",
                        validation_rule=rule,
                        invalid_fields=_invalid_fields(validation, output_fields),
                        cause_exception_type=cause_type,
                    ),
                )
            errors = validation.errors(include_input=False)
            json_invalid = any(item.get("type") == "json_invalid" for item in errors)
            return attach_diagnostics(
                InvalidInferenceOutputError(operation, "provider did not return a valid result"),
                ProcessingDiagnostics(
                    stage=ProcessingStage.OUTPUT_PARSING,
                    reason=(
                        ProcessingFailureReason.JSON_INVALID if json_invalid else ProcessingFailureReason.SCHEMA_INVALID
                    ),
                    failure_location="json" if json_invalid else "provider-output",
                    validation_rule=_safe_rule(errors[0].get("type")) if errors else None,
                    invalid_fields=_invalid_fields(validation, output_fields),
                    cause_exception_type=cause_type,
                ),
            )
        return attach_diagnostics(
            InvalidInferenceOutputError(operation, "provider did not return a valid result"),
            ProcessingDiagnostics(
                stage=ProcessingStage.OUTPUT_PARSING,
                reason=ProcessingFailureReason.SCHEMA_INVALID,
                failure_location="provider-output",
                cause_exception_type=cause_type,
            ),
        )
    if isinstance(error, (PydanticSchemaGenerationError, PydanticUserError, UserError)):
        return attach_diagnostics(
            PydanticAIConfigurationError("pydantic-rejected"),
            ProcessingDiagnostics(
                stage=stage,
                reason=ProcessingFailureReason.CONFIGURATION,
                cause_exception_type=cause_type,
            ),
        )
    return None


def _looks_like_context_overflow(error: ModelAPIError) -> bool:
    """Classify only when the provider's own response names a context limit."""

    if isinstance(error, ModelContextWindowExceededError):
        return True
    if not isinstance(error, ModelHTTPError) or error.status_code not in {400, 413, 422}:
        return False
    limit_codes = ("context_length_exceeded", "context_window_exceeded")
    if error.provider_error_code in limit_codes:
        return True
    details = error.body
    if isinstance(details, dict):
        details = details.get("error", details)
    if isinstance(details, dict):
        if details.get("code") in limit_codes:
            return True
        details = details.get("message")
    if not isinstance(details, str):
        return False
    message = re.sub(r"^(?:400|413|422):\s*", "", details[:1024].lower())
    if re.match(r"(?:prompt|input) is too long:\s*\d+\s+tokens\s*>\s*\d+\s+maximum\b", message):
        return True
    return message.startswith((
        "this model's maximum context length is",
        "maximum context length exceeded",
        "context length exceeded",
        "context window exceeded",
        "input is too long for this model",
        "prompt is too long for this model",
    ))


__all__ = [
    "InferenceLimits",
    "PydanticAIConfigurationError",
    "PydanticAIEmbeddingModel",
    "PydanticAIStructuredGenerator",
    "StreamingAggregateModel",
    "probe_pydantic_ai_model",
]

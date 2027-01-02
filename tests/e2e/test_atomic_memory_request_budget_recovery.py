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

"""Recover a serialized SDK request that exceeds a budget its Source preview fits."""

import asyncio
import json
from contextlib import AsyncExitStack
from dataclasses import replace
from hashlib import sha256
from typing import cast

import httpx
import pytest

from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionOutput,
    AtomicMemoryGenerationPipeline,
)
from powercontext.builtin.artifacts.atomic_memory.prefixed_extraction import (
    GatewayPrefixedConversation,
    GatewayPrefixedExtractor,
)
from powercontext.builtin.artifacts.atomic_memory.processing import AtomicMemoryInputBudgetError
from powercontext.builtin.artifacts.atomic_memory.reconciliation import AtomicMemoryReconciliationInput
from powercontext.builtin.inference import InferenceBudgetExceededError, TokenEstimator, TokenEstimatorProfile
from powercontext.builtin.inference.budget import AdmissionDecision, EffectiveRequestBudget
from powercontext.builtin.inference.models import ConversationReply, GenerationResult
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, RuntimeConfig, composition, open_builtin_runtime
from powercontext.builtin.runtime.config import (
    GenerationOperationBudgetConfig,
    GenerationRequestBudgetConfig,
    InferenceConfig,
)
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingBlockedError
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY
from powercontext.server.app import ServerApplication, create_app
from tests.builtin.inference.test_request_accounting import _budget, _Provider


async def _pipeline(provider, resources, monkeypatch, limit, *, separate=False):
    async def open_model(*args, **kwargs):
        model = provider.model()
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    settings = InferenceConfig(
        generation_model="test",
        generation_model_context_window_tokens=limit + 1000 if separate else 125_000,
        generation_request_budget=GenerationRequestBudgetConfig(
            context_semantics="separate_limits",
            input_tokens_limit=100_000,
            output_reserve_tokens=1000,
            safety_margin_ratio=0,
        )
        if separate
        else GenerationRequestBudgetConfig(),
        generation_operation_budgets={
            "atomic_memory.extract": GenerationOperationBudgetConfig(input_tokens_limit=100_000 if separate else limit),
        },
    )
    pipelines = await composition._generation_pipelines(
        settings, RuntimeConfig(), resources, None, BUILTIN_SOURCE_REGISTRY
    )
    return pipelines[1]


def _config(tmp_path, mode="per_candidate"):
    return BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
        runtime=RuntimeConfig(
            atomic_memory_input_tokens_limit=100_000,
            atomic_memory_related_mode="fts",
            atomic_memory_processing_mode=mode,
        ),
    )


async def _capture(runtime, count=1, *, metadata=None):
    assert runtime.scopes is not None
    scope = (
        await runtime.scopes.create(ScopeDraft(title="Evidence", summary="Evidence", idempotency_key="evidence"))
    ).scope_id
    for index in range(count):
        await runtime.sources.for_scope(scope).capture(
            CaptureSource(source_id=f"source-{index}", content="Preserve all source evidence.", metadata=metadata or {})
        )
    return scope


@pytest.mark.parametrize(
    "mode,limit,separate", [("per_candidate", 1500, False), ("one_pass", 2500, False), ("per_candidate", 1500, True)]
)
def test_serialized_request_block_survives_restart_and_retry_checks_before_sending(
    tmp_path, monkeypatch, mode, limit, separate
):
    output = json.dumps({
        "candidates": [
            {
                "kind": "preference",
                "text": "The user requires complete source evidence retention.",
                "description": "Evidence retention preference",
                "evidence_ids": ["source:1"],
            }
        ],
    })

    async def scenario():
        content = json.loads(output)["candidates"][0]
        reconciliation = json.dumps({
            "action": "create",
            "compared_ids": [],
            "target_ids": [],
            "content": {key: content[key] for key in ("kind", "text", "description")},
            "evidence_ids": ["source:1"],
            "reason": "Retain the supported preference.",
        })
        replies = [output, reconciliation]
        if mode == "one_pass":
            replies = [
                json.dumps({
                    "items": [
                        {"memory": "Evidence retention", "details": ["Retain evidence"], "query": "evidence retention"}
                    ]
                }),
                json.dumps({
                    "operations": [
                        {**content, "action": "create", "target_ids": [], "reason": "Retain the supported preference."}
                    ]
                }),
            ]
        provider = _Provider(replies)
        config = _config(tmp_path, mode)
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, limit, separate=separate)
                estimator = pipeline.estimator
                previews = []

                def count(text):
                    previews.append(text)
                    return estimator.estimate(text)

                pipeline = replace(pipeline, estimator=TokenEstimator(estimator.profile, count))
                async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(ArtifactProcessingBlockedError):
                        await memory.flush(limit=1)
                    # The Source preview fits; only the complete SDK request is too large.
                    assert estimator.estimate(previews[0]) <= limit
                    block = (await memory.processing_status()).block
                    assert block.estimated_input_tokens > block.effective_budget == limit
                    assert block.input_fingerprint == sha256(previews[0].encode("utf-8")).hexdigest()
                    assert (await memory.cursor()).sequence == 0
                    assert provider.calls == []

                async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    memory = runtime.atomic_memory.for_scope(scope)
                    assert (await memory.processing_status()).block == block
                    with pytest.raises(ArtifactProcessingBlockedError):
                        await memory.flush(limit=1)
                    with pytest.raises(AtomicMemoryInputBudgetError):
                        await memory.retry(block.block_id)
                    assert (await memory.processing_status()).block == block
                    assert (await memory.cursor()).sequence == 0
                    assert provider.calls == []

                corrected = await _pipeline(provider, resources, monkeypatch, 4000, separate=separate)
                async with open_builtin_runtime(config, candidate_pipeline=corrected) as runtime:
                    assert runtime.atomic_memory is not None
                    memory = runtime.atomic_memory.for_scope(scope)
                    receipt = await memory.retry(block.block_id)
                    assert await memory.retry(block.block_id) == receipt
                    assert provider.calls == []
                    assert (await memory.flush(limit=1)).current_cursor == 1
                    assert len(provider.calls) == 2
                    assert len((await memory.list(limit=10)).items) == 1
                    assert (await memory.get_block(block.block_id)).input_fingerprint == block.input_fingerprint
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_serialized_request_reduces_multi_source_windows_without_skipping(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider(['{"candidates":[]}'] * 3)
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 1800)
                async with open_builtin_runtime(_config(tmp_path), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime, count=3)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(InferenceBudgetExceededError):
                        await memory.flush(limit=3)
                    assert (await memory.processing_status()).block is None
                    assert (await memory.cursor()).sequence == 0
                    assert provider.calls == []
                    for sequence in range(1, 4):
                        assert (await memory.flush(limit=3)).current_cursor == sequence
                    assert len(provider.calls) == 3
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_a_rejected_output_retry_is_not_a_durable_unsent_source_block(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider(["X" * 10_000])
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 1800)
                async with open_builtin_runtime(_config(tmp_path), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(InferenceBudgetExceededError) as rejected:
                        await memory.flush(limit=1)
                    assert rejected.value.requests_sent == 1
                    assert rejected.value.decision.phase == "retry_dispatch"
                    assert (await memory.processing_status()).block is None
                    assert (await memory.cursor()).sequence == 0
                    assert len(provider.calls) == 1
        finally:
            await provider.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["atomic_memory.extract", "atomic_memory.reconcile"])
def test_one_pass_later_turn_rejection_does_not_become_an_unsent_block(tmp_path, monkeypatch, operation):
    class Conversation:
        replies = 0

        async def generate(self, turn):
            if self.replies:
                raise InferenceBudgetExceededError(
                    AdmissionDecision(
                        allowed=False,
                        operation=operation,
                        dimension="input_tokens",
                        estimated_value=10_000,
                        limit_value=4000,
                        phase="initial_dispatch",
                        estimator_id="character:weighted",
                        estimator_version="1",
                    )
                )
            self.replies += 1
            text = json.dumps({"items": [{"memory": "Evidence", "details": ["Retain evidence"], "query": "evidence"}]})
            return GenerationResult(
                output=ConversationReply(output=turn.check(text), history=(text,), transcript=(text,))
            )

    async def scenario():
        provider = _Provider()
        conversation = Conversation()
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 4000)
                pipeline = replace(pipeline, conversation=conversation, reconciliation_conversation=None)
                async with open_builtin_runtime(_config(tmp_path, "one_pass"), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(InferenceBudgetExceededError):
                        await memory.flush(limit=1)
                    assert conversation.replies == 1
                    assert (await memory.processing_status()).block is None
                    assert (await memory.cursor()).sequence == 0
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_one_pass_fallback_after_a_sent_reply_is_not_an_unsent_source_block(tmp_path, monkeypatch):
    provider = _Provider([
        json.dumps({"items": [{"memory": "Evidence", "details": ["Retain evidence"], "query": "evidence"}]})
    ])

    async def scenario():
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 4000)
                pipeline = replace(
                    pipeline,
                    extractor=_RejectedExtractor(),
                    request_budgets={**pipeline.request_budgets, "atomic_memory.reconcile": _budget(1)},
                )
                async with open_builtin_runtime(_config(tmp_path, "one_pass"), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(InferenceBudgetExceededError) as rejected:
                        await memory.flush(limit=1)
                    assert rejected.value.requests_sent == 0
                    assert len(provider.calls) == 1
                    assert (await memory.processing_status()).block is None
                    assert (await memory.cursor()).sequence == 0
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def _initial_dispatch_rejection() -> InferenceBudgetExceededError:
    return InferenceBudgetExceededError(
        AdmissionDecision(
            allowed=False,
            operation="atomic_memory.extract",
            dimension="input_tokens",
            estimated_value=10_000,
            limit_value=4_000,
            phase="initial_dispatch",
            estimator_id="character:weighted",
            estimator_version="1",
        )
    )


class _RejectedExtractor:
    async def generate(self, value):
        raise _initial_dispatch_rejection()


class _RejectedConversation:
    async def generate(self, turn):
        raise _initial_dispatch_rejection()


def _prefixed_metadata(*, prefix_tokens: tuple[int, int] | None) -> dict[str, object]:
    metadata: dict[str, object] = {"kind": "gateway_turn", "target_profile": "codex", "prefix_handle": "a" * 32}
    if prefix_tokens is not None:
        metadata["prefix_input_tokens"], metadata["prefix_output_tokens"] = prefix_tokens
    return metadata


def _prefixed_transcript() -> str:
    # A tool turn long enough that reading the cached prefix is cheaper than resending the transcript.
    return json.dumps({
        "kind": "gateway_turn",
        "user": "Preserve the team's deployment day.",
        "steps": [
            {"type": "tool_call", "name": "exec", "arguments": '{"cmd": "cat release.sh"}'},
            {"type": "tool_output", "output": "echo release\n" * 2000},
        ],
        "assistant": "Noted.",
    })


async def _capture_prefixed(runtime, metadata, *, parts=1, content=None):
    assert runtime.scopes is not None
    scope = (
        await runtime.scopes.create(ScopeDraft(title="Evidence", summary="Evidence", idempotency_key="evidence"))
    ).scope_id
    for index in range(parts):
        part_metadata = dict(metadata)
        if parts > 1:
            part_metadata["turn"] = {"source_id": "turn", "part": index + 1, "parts": parts}
            if index != parts - 1:
                for key in ("prefix_handle", "prefix_input_tokens", "prefix_output_tokens"):
                    part_metadata.pop(key)
        await runtime.sources.for_scope(scope).capture(
            CaptureSource(source_id=f"turn-{index}", content=content or _prefixed_transcript(), metadata=part_metadata)
        )
    return scope


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
def test_prefixed_fallback_budget_rejection_blocks_only_when_nothing_was_sent(tmp_path, monkeypatch, mode):
    async def scenario():
        provider = _Provider()
        requests = []

        def gateway(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(502, json={"decision": "sent", "attempts": 1})

        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 100_000)
                client = httpx.AsyncClient(base_url="http://gateway.local", transport=httpx.MockTransport(gateway))
                async with client:
                    if mode == "one_pass":
                        pipeline = replace(
                            pipeline,
                            conversation=_RejectedConversation(),
                            prefixed_conversation=GatewayPrefixedConversation(
                                client=client, estimator=pipeline.estimator
                            ),
                            extraction_budget_check=None,
                            conversation_budget_check=None,
                            reconciliation_conversation=None,
                        )
                        metadata = _prefixed_metadata(prefix_tokens=(30_000, 50))
                    else:
                        pipeline = replace(
                            pipeline,
                            extractor=_RejectedExtractor(),
                            prefixed=GatewayPrefixedExtractor(
                                client=client, instructions="Extract memories.", estimator=pipeline.estimator
                            ),
                            extraction_budget_check=None,
                        )
                        metadata = _prefixed_metadata(prefix_tokens=(30_000, 50))
                    async with open_builtin_runtime(_config(tmp_path, mode), candidate_pipeline=pipeline) as runtime:
                        assert runtime.atomic_memory is not None
                        scope = await _capture_prefixed(runtime, metadata)
                        memory = runtime.atomic_memory.for_scope(scope)
                        with pytest.raises(InferenceBudgetExceededError) as rejected:
                            await memory.flush(limit=1)
                        assert rejected.value.requests_sent == 0
                        assert len(requests) == 1
                        assert (await memory.processing_status()).block is None
                        assert (await memory.cursor()).sequence == 0
        finally:
            await provider.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
def test_prefixed_local_rejection_remains_a_durable_unsent_source_block(tmp_path, monkeypatch, mode):
    async def scenario():
        provider = _Provider()
        requests = []

        def gateway(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"text": '{"candidates": []}'})

        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 100_000)
                client = httpx.AsyncClient(base_url="http://gateway.local", transport=httpx.MockTransport(gateway))
                async with client:
                    if mode == "one_pass":
                        pipeline = replace(
                            pipeline,
                            conversation=_RejectedConversation(),
                            prefixed_conversation=GatewayPrefixedConversation(
                                client=client, estimator=pipeline.estimator
                            ),
                            extraction_budget_check=None,
                            conversation_budget_check=None,
                            reconciliation_conversation=None,
                        )
                    else:
                        pipeline = replace(
                            pipeline,
                            extractor=_RejectedExtractor(),
                            prefixed=GatewayPrefixedExtractor(
                                client=client, instructions="Extract memories.", estimator=pipeline.estimator
                            ),
                            extraction_budget_check=None,
                        )
                    async with open_builtin_runtime(_config(tmp_path, mode), candidate_pipeline=pipeline) as runtime:
                        assert runtime.atomic_memory is not None
                        scope = await _capture_prefixed(runtime, _prefixed_metadata(prefix_tokens=None))
                        memory = runtime.atomic_memory.for_scope(scope)
                        with pytest.raises(ArtifactProcessingBlockedError):
                            await memory.flush(limit=1)
                        block = (await memory.processing_status()).block
                        assert block is not None
                        assert requests == []
                        assert (await memory.cursor()).sequence == 0
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_prefixed_extraction_fallback_after_a_sent_request_is_not_a_durable_unsent_source_block(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider()
        requests = []

        def gateway(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"text": "not-json", "usage": {"input_tokens": 1000, "output_tokens": 20}})

        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 100_000)
                client = httpx.AsyncClient(base_url="http://gateway.local", transport=httpx.MockTransport(gateway))
                async with client:
                    pipeline = replace(
                        pipeline,
                        extractor=_RejectedExtractor(),
                        prefixed=GatewayPrefixedExtractor(
                            client=client, instructions="Extract memories.", estimator=pipeline.estimator
                        ),
                        extraction_budget_check=None,
                    )
                    async with open_builtin_runtime(_config(tmp_path), candidate_pipeline=pipeline) as runtime:
                        assert runtime.atomic_memory is not None
                        scope = await _capture_prefixed(runtime, _prefixed_metadata(prefix_tokens=(30_000, 50)))
                        memory = runtime.atomic_memory.for_scope(scope)
                        with pytest.raises(InferenceBudgetExceededError) as rejected:
                            await memory.flush(limit=1)
                        assert rejected.value.requests_sent == 0
                        assert len(requests) == 1
                        assert (await memory.processing_status()).block is None
                        assert (await memory.cursor()).sequence == 0
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_prefixed_one_pass_fallback_after_a_sent_reply_is_not_a_durable_unsent_source_block(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider()
        requests = []
        entries = {"items": [{"memory": "Evidence", "details": ["Retain evidence"], "query": "evidence"}]}

        def gateway(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx.Response(
                    200,
                    json={
                        "text": json.dumps(entries),
                        "usage": {"input_tokens": 1000, "output_tokens": 20},
                    },
                )
            return httpx.Response(502, json={"decision": "not_sent", "attempts": 1})

        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 100_000)
                client = httpx.AsyncClient(base_url="http://gateway.local", transport=httpx.MockTransport(gateway))
                async with client:
                    pipeline = replace(
                        pipeline,
                        conversation=_RejectedConversation(),
                        prefixed_conversation=GatewayPrefixedConversation(client=client, estimator=pipeline.estimator),
                        extraction_budget_check=None,
                        conversation_budget_check=None,
                        reconciliation_conversation=None,
                    )
                    async with open_builtin_runtime(
                        _config(tmp_path, "one_pass"), candidate_pipeline=pipeline
                    ) as runtime:
                        assert runtime.atomic_memory is not None
                        scope = await _capture_prefixed(runtime, _prefixed_metadata(prefix_tokens=(30_000, 50)))
                        memory = runtime.atomic_memory.for_scope(scope)
                        with pytest.raises(InferenceBudgetExceededError) as rejected:
                            await memory.flush(limit=1)
                        assert rejected.value.requests_sent == 0
                        assert len(requests) == 2
                        assert (await memory.processing_status()).block is None
                        assert (await memory.cursor()).sequence == 0
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def _gateway_fallback_response(request, outcome):
    if outcome == "connect_error":
        raise httpx.ConnectError("refused", request=request)
    if outcome == "timeout":
        raise httpx.ReadTimeout("timeout", request=request)
    responses = {
        "prefix_unavailable": (404, {"error": "prefix_unavailable"}),
        "prefix_disabled": (404, {"error": "prefix_extraction_disabled"}),
        "target_mismatch": (409, {"error": "target_mismatch"}),
        "credentials_unavailable": (502, {"error": "subscription_auth_failed"}),
        "concurrency_limit": (503, {"error": "concurrency_limit"}),
        "body_too_large": (413, {"error": "request_body_too_large"}),
        "invalid_gateway_key": (401, {"error": "invalid_gateway_key"}),
        "lifecycle_not_sent": (503, {"decision": "gateway_shutdown", "model_send": "no_send"}),
        "lifecycle_possibly_sent": (503, {"decision": "gateway_shutdown", "model_send": "possibly_sent"}),
        "release_withheld": (400, {"decision": "withhold", "reason_codes": ["response_buffer_limit_exceeded"]}),
        "not_sent": (502, {"decision": "not_sent"}),
        "indeterminate": (502, {"decision": "send_indeterminate"}),
        "unknown_429": (429, {"error": {"type": "rate_limit"}}),
    }
    status, payload = responses.get(outcome, (200, {"text": "not-json"}))
    return httpx.Response(status, json=payload)


@pytest.mark.parametrize("mode", ["per_candidate", "one_pass"])
@pytest.mark.parametrize(
    "outcome",
    [
        "prefix_unavailable",
        "not_sent",
        "connect_error",
        "indeterminate",
        "timeout",
        "invalid_output",
        "unknown_429",
        "prefix_disabled",
        "target_mismatch",
        "credentials_unavailable",
        "concurrency_limit",
        "body_too_large",
        "invalid_gateway_key",
        "lifecycle_not_sent",
        "lifecycle_possibly_sent",
        "release_withheld",
    ],
)
@pytest.mark.parametrize("parts", [1, 2])
def test_gateway_fallback_preserves_window_reduction_and_unsent_blocks(tmp_path, monkeypatch, mode, outcome, parts):
    async def scenario():
        provider = _Provider(
            ['{"candidates":[]}'] * parts if mode == "per_candidate" else ['{"items":[]}', '{"operations":[]}'] * parts
        )
        requests = []

        def gateway(request):
            requests.append(request)
            return _gateway_fallback_response(request, outcome)

        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 100_000)
                client = await resources.enter_async_context(
                    httpx.AsyncClient(base_url="http://gateway.local", transport=httpx.MockTransport(gateway))
                )
                # Use real budget admission for the fallback, including its full SDK serialization.
                # Both parts fit separately, but the complete turn exceeds the request allowance.
                content = _prefixed_transcript().replace("\\n", " ")
                limit = pipeline.estimator.estimate(content) * parts + (
                    (2600 if parts == 1 else 2800) if mode == "one_pass" else 1500 + 100 * parts
                )
                pipeline = await _pipeline(provider, resources, monkeypatch, limit)
                estimates = []
                estimator = pipeline.estimator

                def count(text):
                    result = estimator.estimate(text)
                    estimates.append(result)
                    return result

                pipeline = replace(pipeline, estimator=TokenEstimator(estimator.profile, count))
                if mode == "one_pass":
                    pipeline = replace(
                        pipeline,
                        prefixed_conversation=GatewayPrefixedConversation(client=client, estimator=pipeline.estimator),
                    )
                else:
                    pipeline = replace(
                        pipeline,
                        prefixed=GatewayPrefixedExtractor(
                            client=client, instructions="Extract memories.", estimator=pipeline.estimator
                        ),
                    )
                async with open_builtin_runtime(_config(tmp_path, mode), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture_prefixed(
                        runtime, _prefixed_metadata(prefix_tokens=(30_000, 50)), parts=parts, content=content
                    )
                    memory = runtime.atomic_memory.for_scope(scope)
                    unsent = outcome in {
                        "prefix_unavailable",
                        "not_sent",
                        "connect_error",
                        "prefix_disabled",
                        "target_mismatch",
                        "credentials_unavailable",
                        "concurrency_limit",
                        "body_too_large",
                        "invalid_gateway_key",
                        "lifecycle_not_sent",
                    }
                    error_type = (
                        ArtifactProcessingBlockedError if parts == 1 and unsent else InferenceBudgetExceededError
                    )
                    with pytest.raises(error_type):
                        await memory.flush(limit=parts)
                    assert requests
                    assert estimates[0] <= limit  # The Source preview passed before the gateway was called.
                    prefix_attempts = len(requests)
                    assert provider.calls == []
                    assert (await memory.cursor()).sequence == 0
                    block = (await memory.processing_status()).block
                    if parts == 1:
                        assert (block is not None) == unsent
                        if block is not None:
                            with pytest.raises(AtomicMemoryInputBudgetError):
                                await memory.retry(block.block_id)
                            assert (await memory.processing_status()).block == block
                    else:
                        assert block is None
                        for sequence in range(1, parts + 1):
                            assert (await memory.flush(limit=parts)).current_cursor == sequence
                        assert len(requests) == prefix_attempts
                        assert len(provider.calls) == parts * (2 if mode == "one_pass" else 1)
        finally:
            await provider.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("runtime_limit,phase", [(100_000, "initial_dispatch"), (1400, "selection")])
def test_http_flush_after_window_reduction_retains_budget_details(tmp_path, monkeypatch, runtime_limit, phase):
    async def scenario():
        provider = _Provider(['{"candidates":[]}'] * 3)
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 1800)
                config = _config(tmp_path)
                config = config.model_copy(
                    update={
                        "runtime": config.runtime.model_copy(update={"atomic_memory_input_tokens_limit": runtime_limit})
                    }
                )
                async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime, count=3)
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime))),
                        base_url="http://test",
                    ) as client:
                        response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                        assert response.status_code == 422, response.text
                        error = response.json()["error"]
                        assert error["code"] == "inference_budget_exceeded"
                        details = error["details"]
                        assert details["operation"] == "atomic_memory.extract"
                        assert details["phase"] == phase
                        assert details["estimated_value"] > details["limit_value"]
                        assert details["limit_value"] == min(runtime_limit, 1800)
                        assert details["estimator_id"]
                        assert details["unit"] == "tokens"
                        for sequence in range(1, 4):
                            response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                            assert response.status_code == 200, response.text
                            assert response.json()["current_cursor"] == sequence
                        assert (await runtime.atomic_memory.for_scope(scope).processing_status()).block is None
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_http_flush_window_reduction_reports_context_binding_dimension(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider(['{"candidates":[]}'] * 2)
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 100_000)
                original = pipeline.request_budgets["atomic_memory.extract"]
                budget = EffectiveRequestBudget.model_validate({
                    **original.model_dump(),
                    "context_semantics": "joint_window",
                    "context_window_tokens": 5_000,
                    "input_tokens_limit": 100_000,
                    "output_reserve_tokens": 0,
                    "safety_margin_tokens": 0,
                })
                estimator = pipeline.estimator
                pipeline = replace(
                    pipeline,
                    extraction_instructions="",
                    input_renderer=lambda value: "X" * (4_000 * len(value.evidence)),
                    estimator=TokenEstimator(estimator.profile, lambda text: len(text)),
                    request_budgets={**pipeline.request_budgets, "atomic_memory.extract": budget},
                )
                config = _config(tmp_path)
                config = config.model_copy(
                    update={"runtime": config.runtime.model_copy(update={"atomic_memory_input_tokens_limit": 100_000})}
                )
                async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    assert runtime.scopes is not None
                    scope = (
                        await runtime.scopes.create(
                            ScopeDraft(title="Evidence", summary="Evidence", idempotency_key="context-binding")
                        )
                    ).scope_id
                    for index in range(2):
                        await runtime.sources.for_scope(scope).capture(
                            CaptureSource(
                                source_id=f"source-{index}",
                                content="Preserve all source evidence.",
                                metadata={},
                            )
                        )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime))),
                        base_url="http://test",
                    ) as client:
                        response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                        assert response.status_code == 422, response.text
                        details = response.json()["error"]["details"]
                        assert details["dimension"] == "context_tokens"
                        assert details["estimated_value"] == 8_001
                        assert details["limit_value"] == 5_000
                        for sequence in range(1, 3):
                            response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                            assert response.status_code == 200, response.text
                            assert response.json()["current_cursor"] == sequence
                        assert (await runtime.atomic_memory.for_scope(scope).processing_status()).block is None
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_http_flush_without_request_budgets_returns_ordinary_budget_error_for_reduced_window(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider(['{"candidates":[]}'] * 3)
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 100_000)
                estimator = pipeline.estimator
                pipeline = replace(
                    pipeline,
                    extraction_instructions="",
                    input_renderer=lambda value: "X" * (100 * len(value.evidence)),
                    estimator=TokenEstimator(estimator.profile, lambda text: len(text)),
                    request_budgets={},
                )
                config = _config(tmp_path)
                config = config.model_copy(
                    update={"runtime": config.runtime.model_copy(update={"atomic_memory_input_tokens_limit": 150})}
                )
                async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime, count=3)
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime))),
                        base_url="http://test",
                    ) as client:
                        response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                        assert response.status_code == 422, response.text
                        error = response.json()["error"]
                        assert error["code"] == "inference_budget_exceeded"
                        details = error["details"]
                        assert details["operation"] == "atomic_memory.extract"
                        assert details["phase"] == "selection"
                        assert details["dimension"] == "input_tokens"
                        assert details["estimated_value"] > details["limit_value"] == 150
                        assert details["estimator_id"]
                        assert (await runtime.atomic_memory.for_scope(scope).processing_status()).block is None
                        for sequence in range(1, 4):
                            response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                            assert response.status_code == 200, response.text
                            assert response.json()["current_cursor"] == sequence
                        assert (await runtime.atomic_memory.for_scope(scope).processing_status()).block is None
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_http_reconcile_without_request_budgets_preserves_existing_error_behavior(tmp_path):
    class Extractor:
        async def generate(self, value):
            return GenerationResult(
                output=AtomicMemoryExtractionOutput(
                    candidates=(
                        AtomicMemoryCandidate(
                            kind="fact",
                            text="Related fact for reconciliation.",
                            description="Related reconciliation fact",
                            evidence_ids=("source:1",),
                        ),
                    )
                )
            )

    class Reconciler:
        async def generate(self, value):
            raise AssertionError

    async def scenario():
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=Extractor(),
            reconciler=Reconciler(),
            estimator=TokenEstimator(
                TokenEstimatorProfile(estimator_id="fixture", version="1"), lambda text: len(text)
            ),
            extraction_instructions="",
            input_renderer=lambda value: "R" * 300 if isinstance(value, AtomicMemoryReconciliationInput) else "E" * 100,
        )
        config = _config(tmp_path)
        config = config.model_copy(
            update={"runtime": config.runtime.model_copy(update={"atomic_memory_input_tokens_limit": 150})}
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            assert runtime.atomic_memory is not None
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Reconcile", summary="Reconcile", idempotency_key="reconcile-budget")
                )
            ).scope_id
            await runtime.atomic_memory.for_scope(scope).create((
                AtomicMemoryContent(
                    kind="fact", text="Related fact for reconciliation.", description="Existing related fact"
                ),
            ))
            await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="new-fact", content="New evidence for reconciliation.", metadata={})
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime))),
                base_url="http://test",
            ) as client:
                response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                assert response.status_code == 503, response.text
                assert response.json()["error"]["code"] == "invalid_model_output"
            assert (await runtime.atomic_memory.for_scope(scope).processing_status()).block is None
            assert (await runtime.atomic_memory.for_scope(scope).cursor()).sequence == 0

    asyncio.run(scenario())


def test_http_retry_preflight_reports_input_budget_conflict(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider()
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 1500)
                async with open_builtin_runtime(_config(tmp_path), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(ArtifactProcessingBlockedError):
                        await memory.flush(limit=1)
                    block = (await memory.processing_status()).block
                    assert block is not None
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime))),
                        base_url="http://test",
                    ) as client:
                        response = await client.post(
                            "/v1/atomic-memory/processing/retry",
                            json={"scope_id": scope, "block_id": block.block_id},
                        )
                        assert response.status_code == 409, response.text
                        assert response.json()["error"]["code"] == "input_budget_exceeded"
                    assert (await memory.processing_status()).block == block
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_zero_extraction_capacity_fails_at_use_without_a_durable_block(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider()
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 4000)
                original = pipeline.request_budgets["atomic_memory.extract"]
                zero = EffectiveRequestBudget.model_validate({
                    **original.model_dump(),
                    "context_semantics": "separate_limits",
                    "input_tokens_limit": 1500,
                    "safety_margin_tokens": 2000,
                })
                pipeline = replace(
                    pipeline, request_budgets={**pipeline.request_budgets, "atomic_memory.extract": zero}
                )
                async with open_builtin_runtime(_config(tmp_path), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(InferenceBudgetExceededError) as rejected:
                        await memory.flush()
                    assert rejected.value.decision.limit_value == 0
                    assert rejected.value.decision.estimated_value > 0
                    assert rejected.value.requests_sent == 0
                    assert (await memory.processing_status()).block is None
                    assert provider.calls == []
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_zero_extraction_capacity_returns_422_without_a_block(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider()
        try:
            async with AsyncExitStack() as resources:
                pipeline = await _pipeline(provider, resources, monkeypatch, 4000)
                original = pipeline.request_budgets["atomic_memory.extract"]
                zero = EffectiveRequestBudget.model_validate({
                    **original.model_dump(),
                    "context_semantics": "separate_limits",
                    "input_tokens_limit": 1500,
                    "safety_margin_tokens": 2000,
                })
                pipeline = replace(
                    pipeline, request_budgets={**pipeline.request_budgets, "atomic_memory.extract": zero}
                )
                async with open_builtin_runtime(_config(tmp_path), candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime))),
                        base_url="http://test",
                    ) as client:
                        response = await client.post("/v1/memory/flush", json={"scope_id": scope})
                        assert response.status_code == 422, response.text
                        error = response.json()["error"]
                        assert error["code"] == "inference_budget_exceeded"
                        details = error["details"]
                        assert details["operation"] == "atomic_memory.extract"
                        assert details["dimension"] == "input_tokens"
                        assert details["phase"] == "selection"
                        assert details["estimated_value"] > 0
                        assert details["limit_value"] == 0
                        assert (await runtime.atomic_memory.for_scope(scope).processing_status()).block is None
                        assert provider.calls == []
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_zero_extraction_capacity_retry_keeps_existing_block_and_returns_422(tmp_path, monkeypatch):
    async def scenario():
        provider = _Provider()
        try:
            async with AsyncExitStack() as resources:
                normal = await _pipeline(provider, resources, monkeypatch, 1500)
                config = _config(tmp_path)
                async with open_builtin_runtime(config, candidate_pipeline=normal) as runtime:
                    assert runtime.atomic_memory is not None
                    scope = await _capture(runtime)
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(ArtifactProcessingBlockedError):
                        await memory.flush()
                    block = (await memory.processing_status()).block
                    assert block is not None
                original = normal.request_budgets["atomic_memory.extract"]
                zero = EffectiveRequestBudget.model_validate({
                    **original.model_dump(),
                    "context_semantics": "separate_limits",
                    "input_tokens_limit": 1500,
                    "safety_margin_tokens": 2000,
                })
                pipeline = replace(normal, request_budgets={**normal.request_budgets, "atomic_memory.extract": zero})
                async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
                    assert runtime.atomic_memory is not None
                    memory = runtime.atomic_memory.for_scope(scope)
                    with pytest.raises(InferenceBudgetExceededError) as rejected:
                        await memory.retry(block.block_id)
                    assert rejected.value.decision.limit_value == 0
                    assert rejected.value.decision.estimated_value > 0
                    assert (await memory.processing_status()).block == block
                    assert (await memory.cursor()).sequence == 0
                    assert provider.calls == []
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime))),
                        base_url="http://test",
                    ) as client:
                        response = await client.post(
                            "/v1/atomic-memory/processing/retry",
                            json={"scope_id": scope, "block_id": block.block_id},
                        )
                        assert response.status_code == 422, response.text
                        error = response.json()["error"]
                        assert error["code"] == "inference_budget_exceeded"
                        assert error["details"]["estimated_value"] > 0
                        assert error["details"]["limit_value"] == 0
                    assert (await memory.processing_status()).block == block
        finally:
            await provider.aclose()

    asyncio.run(scenario())

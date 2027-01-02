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

"""Configured Atomic Memory encoding reaches the model without changing its domain input."""

from __future__ import annotations

import asyncio
import json
from typing import Literal

import pytest
from pydantic import JsonValue, SecretStr
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from powercontext.builtin.inference.errors import InferenceBudgetExceededError, InferencePrivacyError
from powercontext.builtin.inference.input_encoding import decode_input
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, PrivacyPolicy, UpstreamProfile
from powercontext.builtin.inference.usage import collect_input_encodings
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import (
    BuiltinConfig,
    CaptureSource,
    InferenceConfig,
    RuntimeConfig,
    composition,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.atomic_memory_input import ATOMIC_MEMORY_INPUT_SCHEMA
from powercontext.builtin.runtime.config import GenerationOperationBudgetConfig
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.statistics import ModelUsagePurpose


async def _capture_repeated_sources(runtime, name: str, *, content: str = "Use migration tests.") -> str:
    assert runtime.scopes is not None
    scope = (await runtime.scopes.create(ScopeDraft(title=name, summary=name, idempotency_key=name))).scope_id
    for index in range(3):
        await runtime.sources.for_scope(scope).capture(
            CaptureSource(
                source_id=f"turn-{index}",
                content=content,
                metadata={"metadata": {"repository_rules": "preserve evidence; " * 120}},
            )
        )
    return scope


def _deep_nested(leaf: str) -> dict[str, JsonValue]:
    nested: JsonValue = leaf
    for index in range(19):
        nested = {f"level-{index}": nested}
    return {"deep": nested, "shared": "keep the exact rule; " * 300}


async def _capture_deep_sources(runtime, name: str, leaf: str) -> str:
    assert runtime.scopes is not None
    scope = (await runtime.scopes.create(ScopeDraft(title=name, summary=name, idempotency_key=name))).scope_id
    for index in range(3):
        await runtime.sources.for_scope(scope).capture(
            CaptureSource(
                source_id=f"turn-{index}",
                content="Deep evidence." if index == 0 else "Different evidence.",
                metadata=_deep_nested(leaf) if index == 0 else {"shared": "keep the exact rule; " * 300},
            )
        )
    return scope


@pytest.mark.parametrize("mode", ["off", "shadow", "active"])
def test_configured_encoding_preserves_model_input_and_observes_only_generation(
    monkeypatch, tmp_path, mode: Literal["off", "shadow", "active"]
) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        prompts.extend(part.content for msg in messages for part in msg.parts if isinstance(part, UserPromptPart))
        return ModelResponse(
            parts=[TextPart('{"candidates":[]}')], usage=RequestUsage(input_tokens=17, output_tokens=9)
        )

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'encoding-{mode}.db'}"),
            inference=InferenceConfig(generation_model="test", atomic_memory_input_encoding=mode),
            runtime=RuntimeConfig(model_usage_write_timeout_seconds=5.0, model_usage_flush_timeout_seconds=10.0),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.atomic_memory is not None
            scope = await _capture_repeated_sources(runtime, f"encoding-{mode}")
            with collect_input_encodings() as reports:
                flushed = await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert flushed.source_count == 3
            assert len(prompts) == 1
            if mode == "off":
                assert reports == []
            else:
                # Stage budget estimation uses the renderer without emitting a second report; only generation reports.
                assert len(reports) == 1
                assert reports[0].candidate_bytes is not None
                assert reports[0].candidate_bytes < reports[0].original_bytes
            if mode == "active":
                decoded = json.loads(
                    decode_input(prompts[0], schema=ATOMIC_MEMORY_INPUT_SCHEMA, stage="atomic_memory.extract")
                )
            else:
                decoded = json.loads(prompts[0])
                assert "schema" not in decoded
            assert [item["source_ref"]["source_id"] for item in decoded["evidence"]] == ["turn-0", "turn-1", "turn-2"]
            assert all(item["content"]["content"] == "Use migration tests." for item in decoded["evidence"])

        async with open_builtin_runtime(config) as reopened:
            statistics = await reopened.statistics.for_scope(scope).overview()
            usage = statistics.usage.totals.generation
            assert (usage.requests, usage.input_tokens, usage.output_tokens) == (1, 17, 9)
            purpose = next(
                item for item in statistics.usage.by_purpose if item.purpose is ModelUsagePurpose.MEMORY_EXTRACTION
            )
            assert purpose.generation == usage

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["off", "active"])
def test_stage_budget_uses_the_exact_input_sent_and_rejects_uncompressed_overflow(
    monkeypatch, tmp_path, mode: Literal["off", "active"]
) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        prompts.extend(part.content for msg in messages for part in msg.parts if isinstance(part, UserPromptPart))
        return ModelResponse(parts=[TextPart('{"candidates":[]}')])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'stage-budget-{mode}.db'}"),
            inference=InferenceConfig(generation_model="test", atomic_memory_input_encoding=mode),
            runtime=RuntimeConfig(atomic_memory_input_tokens_limit=2500),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(
                        title="encoding-stage-budget",
                        summary="encoding-stage-budget",
                        idempotency_key="encoding-stage-budget",
                    )
                )
            ).scope_id
            for index in range(3):
                await runtime.sources.for_scope(scope).capture(
                    CaptureSource(
                        source_id=f"turn-{index}",
                        content=f"Preserve independent migration condition {index}.",
                        metadata={"repository_rules": "preserve evidence; " * 120},
                    )
                )
            with collect_input_encodings() as reports:
                if mode == "off":
                    with pytest.raises(InferenceBudgetExceededError, match=r"atomic_memory\.extract"):
                        await runtime.atomic_memory.for_scope(scope).flush(limit=3)
                    assert (await runtime.atomic_memory.for_scope(scope).cursor()).sequence == 0
                    assert prompts == reports == []
                else:
                    flushed = await runtime.atomic_memory.for_scope(scope).flush(limit=3)
                    assert flushed.source_count == flushed.current_cursor == 3
                    assert (await runtime.atomic_memory.for_scope(scope).cursor()).sequence == 3
                    assert len(prompts) == 1
                    decoded = json.loads(
                        decode_input(prompts[0], schema=ATOMIC_MEMORY_INPUT_SCHEMA, stage="atomic_memory.extract")
                    )
                    assert [item["content"]["content"] for item in decoded["evidence"]] == [
                        f"Preserve independent migration condition {index}." for index in range(3)
                    ]
                    assert len(reports) == 1 and reports[0].reason == "applied"

    asyncio.run(scenario())


def test_custom_prompt_preserves_original_input_contract(monkeypatch, tmp_path) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        assert "Inspect evidence[].source_metadata" in info.instructions
        prompts.extend(part.content for msg in messages for part in msg.parts if isinstance(part, UserPromptPart))
        return ModelResponse(parts=[TextPart('{"candidates":[]}')])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'custom-prompt.db'}"),
            inference=InferenceConfig(generation_model="test", atomic_memory_input_encoding="active"),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.atomic_memory is not None
            scope = await _capture_repeated_sources(runtime, "custom-prompt")
            await runtime.records.for_scope(scope).create_artifact(
                "prompt",
                ArtifactWrite(
                    prompt_key="atomic_memory.extract",
                    content={
                        "schema_version": "powercontext.prompt.v1",
                        "mode": "custom",
                        "instructions": "Inspect evidence[].source_metadata",
                        "demonstrations": [],
                    },
                ),
            )
            with collect_input_encodings() as reports:
                await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert len(prompts) == 1
            document = json.loads(prompts[0])
            assert "schema" not in document
            assert len(document["evidence"]) == 3
            assert len(reports) == 1 and reports[0].selected_bytes == reports[0].original_bytes
            assert reports[0].reason == "unsupported_prompt"

    asyncio.run(scenario())


def test_compaction_cannot_hide_a_forbidden_original_serialization(monkeypatch, tmp_path) -> None:
    async def respond(messages, info):
        pytest.fail("A prohibited original representation must never reach the model")

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        # This key/value sequence changes in the typed codec, unlike an ordinary
        # secret string that remains intact in its shared-value table.
        forbidden = '"source_metadata":{"name":'
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'forbidden-orig.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                atomic_memory_input_encoding="active",
                protection=InferenceProtectionConfig(mode="enforcing", forbidden_values=(SecretStr(forbidden),)),
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.atomic_memory is not None
            scope = await _capture_repeated_sources(runtime, "forbidden-orig")
            with pytest.raises(InferencePrivacyError) as error:
                await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert error.value.phase == "before_send" and error.value.decision == "block"

    asyncio.run(scenario())


@pytest.mark.parametrize("secret", ["sensitive\nvalue", 'sensitive"value'])
def test_deep_encoding_cannot_hide_an_escaped_sensitive_scalar(monkeypatch, tmp_path, secret: str) -> None:
    async def respond(messages, info):
        pytest.fail("Decoded sensitive evidence must be blocked before a model call")

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        # The scalar is escaped in JSON text; checking only raw text misses it, while
        # typed tree encoding exceeds the policy's JSON depth.
        assert secret not in json.dumps(_deep_nested(secret), separators=(",", ":"))
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'deep-secret.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                atomic_memory_input_encoding="active",
                protection=InferenceProtectionConfig(mode="enforcing", forbidden_values=(SecretStr(secret),)),
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.atomic_memory is not None
            scope = await _capture_deep_sources(runtime, "deep-secret", secret)
            with pytest.raises(InferencePrivacyError) as error:
                await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert error.value.phase == "before_send"
            assert error.value.decision == "block"

    asyncio.run(scenario())


def test_safe_deep_input_falls_back_before_model_and_budget_check(monkeypatch, tmp_path) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        prompts.extend(part.content for msg in messages for part in msg.parts if isinstance(part, UserPromptPart))
        return ModelResponse(parts=[TextPart('{"candidates":[]}')])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'deep-safe.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                atomic_memory_input_encoding="active",
                protection=InferenceProtectionConfig(mode="enforcing", max_json_depth=10),
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.atomic_memory is not None
            scope = await _capture_repeated_sources(runtime, "deep-safe")
            with collect_input_encodings() as reports:
                flushed = await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert flushed.source_count == 3
            assert len(prompts) == 1
            assert "schema" not in json.loads(prompts[0])
            assert len(reports) == 1
            assert reports[0].reason == "privacy_profile_unsupported"
            assert reports[0].candidate_bytes is not None
            assert reports[0].candidate_bytes < reports[0].original_bytes
            assert reports[0].selected_bytes == reports[0].original_bytes

    asyncio.run(scenario())


def test_structured_content_allow_still_requires_full_wire_admission() -> None:
    policy = PrivacyPolicy(
        InferenceProtectionConfig(
            mode="enforcing",
            targets={
                "test": UpstreamProfile(
                    endpoint="https://model.invalid/v1/chat/completions",
                    model="test-model",
                    protocol="openai-chat",
                    context_window_tokens=100_000,
                    max_output_tokens=1000,
                    validated_utf8_token_bound=True,
                )
            },
        )
    )
    original = json.dumps({"evidence": [_deep_nested("safe evidence")]}, separators=(",", ":"))
    content_check = policy.inspect_structured_input(original)
    assert content_check.decision == "allow"
    assert not content_check.coverage.complete

    body = {"model": "test-model", "messages": [{"role": "user", "content": original}], "max_tokens": 1000}
    approved = policy.inspect_json(json.dumps(body).encode(), phase="before_send", target_profile="test")
    assert approved.decision == "allow" and approved.coverage.complete
    body["model"] = "different-model"
    denied = policy.inspect_json(json.dumps(body).encode(), phase="before_send", target_profile="test")
    assert denied.decision == "withhold"
    assert denied.reason_codes == ("model_mismatch",)
    assert not denied.coverage.complete


def test_operation_budget_shrinks_the_window_without_skipping_sources(monkeypatch, tmp_path) -> None:
    async def respond(messages, info):
        return ModelResponse(parts=[TextPart('{"candidates":[]}')])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'budget.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_operation_budgets={
                    "atomic_memory.extract": GenerationOperationBudgetConfig(input_tokens_limit=6000),
                },
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(
                        title="bounded-operation", summary="bounded-operation", idempotency_key="bounded-operation"
                    )
                )
            ).scope_id
            for index in range(3):
                await runtime.sources.for_scope(scope).capture(
                    CaptureSource(source_id=f"s-{index}", content="Fact " + "X" * 8000, metadata={})
                )
            with pytest.raises(InferenceBudgetExceededError):
                await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert (await runtime.atomic_memory.for_scope(scope).cursor()).sequence == 0
            first = await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert first.source_count == 1
            assert (await runtime.atomic_memory.for_scope(scope).cursor()).sequence == 1
            await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            await runtime.atomic_memory.for_scope(scope).flush(limit=3)
            assert (await runtime.atomic_memory.for_scope(scope).cursor()).sequence == 3

    asyncio.run(scenario())

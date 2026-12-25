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

"""Configured Experience preparation preserves its reviewed generation contract."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from typing import Literal

import pytest
from pydantic import SecretStr
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RequestUsage

from powercontext.builtin.artifacts.experience import (
    MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS,
    MAX_EXPERIENCE_INCUBATION_SOURCES,
    ExperienceContent,
)
from powercontext.builtin.artifacts.generation import (
    ArtifactGenerationInput,
    GenerationEvidence,
    GenerationEvidenceKind,
)
from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferencePrivacyError,
    InferenceTimeoutError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.inference.input_encoding import INPUT_ENCODING_SCHEMA, INPUT_ENCODING_SCHEMA_V2, decode_input
from powercontext.builtin.inference.models import InferenceUsage
from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.inference.usage import bind_usage_reporter, collect_input_encodings, record_approved_usage
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.review import InvalidCandidateError
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    CaptureSource,
    GenerateExperienceRequest,
    GetExperienceRequest,
    ListCandidatesRequest,
    composition,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.config import GenerationOperationBudgetConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY
from powercontext.builtin.statistics import ModelUsageOperation, ModelUsagePurpose


def _proposal() -> ExperienceContent:
    return ExperienceContent(
        situation="A migration changes persisted data.",
        action="Run the migration and read the result after reopening the database.",
        outcome="The persisted evidence survived reopening.",
        lesson="Verify persisted reads before declaring a migration successful.",
    )


def _repeated_input() -> ArtifactGenerationInput:
    # A deterministic algorithm fixture, not a claim about dataset compression.
    content = "Run the migration and preserve the observed failure before retrying. " * 100
    return ArtifactGenerationInput(
        evidence=tuple(
            GenerationEvidence(
                evidence_id=f"source:content/task-{index}",
                kind=GenerationEvidenceKind.SOURCE,
                content=content,
            )
            for index in range(3)
        ),
        target_evidence_id=None,
    )


def _prompt(messages) -> str:
    return next(part.content for message in messages for part in message.parts if isinstance(part, UserPromptPart))


def _restored(prompt: str, stage: str = "experience.generate") -> str:
    document = json.loads(prompt)
    schema = document.get("schema")
    return (
        decode_input(prompt, schema=schema, stage=stage)
        if schema in {INPUT_ENCODING_SCHEMA, INPUT_ENCODING_SCHEMA_V2}
        else prompt
    )


@pytest.fixture
def controlled_model(monkeypatch):
    def configure(respond):
        async def open_model(*args, **kwargs):
            model = FunctionModel(respond)
            return model, model

        monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)

    return configure


@pytest.mark.parametrize("mode", ["off", "shadow", "active"])
def test_configured_experience_encoding_preserves_evidence_and_attributes_actual_usage(
    controlled_model, mode: Literal["off", "shadow", "active"]
) -> None:
    prompts: list[str] = []
    usages: list[InferenceUsage] = []

    async def respond(messages, info):
        prompts.append(_prompt(messages))
        return ModelResponse(
            parts=[TextPart(json.dumps({"proposal": _proposal().model_dump()}))],
            usage=RequestUsage(input_tokens=19, output_tokens=11),
        )

    async def report(purpose, operation, usage):
        assert purpose is ModelUsagePurpose.EXPERIENCE_GENERATION
        assert operation is ModelUsageOperation.GENERATION
        usages.append(usage)

    controlled_model(respond)

    async def scenario():
        async with AsyncExitStack() as resources:
            pipelines = await composition._generation_pipelines(
                InferenceConfig(generation_model="test", input_encoding={"experience.generate": mode}),
                RuntimeConfig(),
                resources,
                None,
                BUILTIN_SOURCE_REGISTRY,
            )
            generator = pipelines[3]
            assert generator is not None
            value = _repeated_input()
            with (
                collect_input_encodings() as reports,
                bind_usage_reporter(report, generation_purpose=ModelUsagePurpose.EXPERIENCE_GENERATION),
            ):
                assert await generator.generate(value) == _proposal()
            assert len(prompts) == 1
            assert _restored(prompts[0]) == value.model_dump_json()
            assert len(usages) == 1
            assert (usages[0].requests, usages[0].input_tokens, usages[0].output_tokens) == (1, 19, 11)
            assert usages[0].input_encodings == tuple(reports)
            if mode == "off":
                assert reports == []
            else:
                assert len(reports) == 1
                assert reports[0].stage == "experience.generate"
                assert reports[0].candidate_bytes is not None
                assert reports[0].candidate_bytes < reports[0].original_bytes
                assert reports[0].reason == ("applied" if mode == "active" else "shadow_candidate")
            assert (prompts[0] != value.model_dump_json()) is (mode == "active")

    asyncio.run(scenario())


def test_shared_input_type_does_not_enable_skill_encoding(controlled_model) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        prompts.append(_prompt(messages))
        return ModelResponse(parts=[TextPart('{"proposal":null}')])

    controlled_model(respond)

    async def scenario():
        async with AsyncExitStack() as resources:
            pipelines = await composition._generation_pipelines(
                InferenceConfig(generation_model="test", input_encoding={"experience.generate": "active"}),
                RuntimeConfig(),
                resources,
                None,
                BUILTIN_SOURCE_REGISTRY,
            )
            experience, skill = pipelines[3:5]
            assert experience is not None and skill is not None
            value = _repeated_input()
            with collect_input_encodings() as reports:
                assert await experience.generate(value) is None
                assert await skill.generate(value) is None
            assert len(prompts) == 2
            assert prompts[0] != value.model_dump_json()
            assert _restored(prompts[0]) == value.model_dump_json()
            assert prompts[1] == value.model_dump_json()
            assert [report.stage for report in reports] == ["experience.generate"]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["off", "shadow", "active"])
def test_configured_experience_survives_review_approval_and_database_reopen(
    controlled_model, tmp_path, mode: Literal["off", "shadow", "active"]
) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        prompts.append(_prompt(messages))
        return ModelResponse(
            parts=[TextPart(json.dumps({"proposal": _proposal().model_dump()}))],
            usage=RequestUsage(input_tokens=23, output_tokens=17),
        )

    controlled_model(respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'reviewed.db'}"),
            inference=InferenceConfig(generation_model="test", input_encoding={"experience.generate": mode}),
            # Exact persisted counts need write/flush time; recorder tests cover short-budget drops.
            runtime=RuntimeConfig(model_usage_write_timeout_seconds=5.0, model_usage_flush_timeout_seconds=10.0),
        )
        content = "Migration returned exit code 1. Reopening retained the old schema. " * 50
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Encoding", summary="Encoding", idempotency_key="encoding")
                )
            ).scope_id
            refs = tuple([
                (
                    await runtime.sources.for_scope(scope).capture(
                        CaptureSource(source_id=f"task-{index}", content=content, metadata={"attempt": index})
                    )
                ).source_ref
                for index in range(2)
            ])
            with collect_input_encodings() as reports:
                generated = await runtime.experience.for_scope(scope).generate(GenerateExperienceRequest(sources=refs))
            assert generated.candidate is not None
            candidate = generated.candidate
            assert candidate.sources == refs
            assert candidate.result_artifact is None
            assert len(prompts) == 1
            document = json.loads(_restored(prompts[0]))
            assert [item["evidence_id"] for item in document["evidence"]] == [
                f"source:{ref.source_type}/{ref.source_id}" for ref in refs
            ]
            assert [json.loads(item["content"])["content"] for item in document["evidence"]] == [content, content]
            # Evidence beyond the contract bound is rejected before generation, so the
            # rendered input carries no truncation marker at all.
            assert all("truncated" not in item for item in document["evidence"])
            assert all(report.stage == "experience.generate" for report in reports)
            assert len(reports) == (0 if mode == "off" else 1)
            approved = await runtime.review.for_scope(scope).approve(
                ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
            )
            assert approved.result_artifact is not None
            reference = approved.result_artifact
            experience = await runtime.experience.for_scope(scope).get(GetExperienceRequest(artifact=reference))
            assert experience.content == _proposal()
            assert experience.lineage.sources == refs

        # Reopening also flushes the existing usage recorder; estimates never
        # become persisted provider counts, even when representation changes.
        async with open_builtin_runtime(config) as reopened:
            stored = await reopened.experience.for_scope(scope).get(GetExperienceRequest(artifact=reference))
            assert stored == experience
            statistics = await reopened.statistics.for_scope(scope).overview()
            usage = statistics.usage.totals.generation
            assert (usage.requests, usage.input_tokens, usage.output_tokens) == (1, 23, 17)
            purpose = next(
                item for item in statistics.usage.by_purpose if item.purpose is ModelUsagePurpose.EXPERIENCE_GENERATION
            )
            assert purpose.generation == usage

    asyncio.run(scenario())


def test_scoped_custom_prompt_fallback_and_foreign_evidence_are_isolated(controlled_model, tmp_path) -> None:
    observed: list[tuple[str, str]] = []

    async def respond(messages, info):
        observed.append((_prompt(messages), info.instructions or ""))
        await asyncio.sleep(0)
        return ModelResponse(parts=[TextPart('{"proposal":null}')])

    controlled_model(respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scopes.db'}"),
            inference=InferenceConfig(generation_model="test", input_encoding={"experience.generate": "active"}),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scopes = [
                (await runtime.scopes.create(ScopeDraft(title=name, summary=name, idempotency_key=name))).scope_id
                for name in ("custom", "builtin")
            ]
            refs = [
                (
                    await runtime.sources.for_scope(scope).capture(
                        CaptureSource(
                            source_id=f"evidence-{index}", content=f"Scope {index}: keep exact evidence.", metadata={}
                        )
                    )
                ).source_ref
                for index, scope in enumerate(scopes)
            ]
            await runtime.records.for_scope(scopes[0]).create_artifact(
                "prompt",
                ArtifactWrite(
                    prompt_key="experience.generate",
                    content={
                        "schema_version": "powercontext.prompt.v1",
                        "mode": "custom",
                        "instructions": "CUSTOM_SCOPE: inspect evidence[].content as the original JSON string.",
                        "demonstrations": [],
                    },
                ),
            )

            async def generate(scope, reference):
                with collect_input_encodings() as reports:
                    result = await runtime.experience.for_scope(scope).generate(
                        GenerateExperienceRequest(sources=(reference,))
                    )
                assert result.candidate is None
                return reports

            custom, builtin = await asyncio.gather(
                *(generate(scope, ref) for scope, ref in zip(scopes, refs, strict=True))
            )
            assert len(custom) == len(builtin) == 1
            assert custom[0].reason == "unsupported_prompt"
            assert builtin[0].reason != "unsupported_prompt"
            custom_payload, _ = next(item for item in observed if "CUSTOM_SCOPE" in item[1])
            assert "schema" not in json.loads(custom_payload)
            assert json.loads(custom_payload)["evidence"][0]["evidence_id"] == "source:content/evidence-0"
            builtin_payload, _ = next(item for item in observed if "CUSTOM_SCOPE" not in item[1])
            assert json.loads(_restored(builtin_payload))["evidence"][0]["evidence_id"] == "source:content/evidence-1"
            with pytest.raises(InvalidCandidateError):
                await runtime.experience.for_scope(scopes[0]).generate(GenerateExperienceRequest(sources=(refs[1],)))
            assert len(observed) == 2
            for scope in scopes:
                assert (await runtime.review.for_scope(scope).list(ListCandidatesRequest())).candidates == ()

    asyncio.run(scenario())


@pytest.mark.parametrize("forbidden", ['"evidence":[', "sensitive\nvalue", 'sensitive"value'])
@pytest.mark.parametrize("nested_array", [False, True])
def test_experience_original_privacy_failure_never_calls_model_or_writes_candidate(
    controlled_model, tmp_path, forbidden: str, nested_array: bool
) -> None:
    async def respond(messages, info):
        pytest.fail("Forbidden evidence reached the controlled model")

    controlled_model(respond)

    async def scenario():
        content = "Safe evidence with a forbidden outer serialization." if forbidden == '"evidence":[' else forbidden
        if nested_array:
            content = json.dumps(
                [content, *("Long repeated evidence retained exactly. " * 100 for _ in range(3))],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'blocked.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                input_encoding={"experience.generate": "active"},
                protection=InferenceProtectionConfig(mode="enforcing", forbidden_values=(SecretStr(forbidden),)),
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(ScopeDraft(title="Blocked", summary="Blocked", idempotency_key="blocked"))
            ).scope_id
            captured = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="secret", content=content, metadata={})
            )
            with collect_input_encodings() as reports, pytest.raises(InferencePrivacyError) as error:
                await runtime.experience.for_scope(scope).generate(
                    GenerateExperienceRequest(sources=(captured.source_ref,))
                )
            assert error.value.phase == "before_send" and error.value.decision == "block"
            assert reports == []
            assert (await runtime.review.for_scope(scope).list(ListCandidatesRequest())).candidates == ()
            # Rejection of generation must not consume or rewrite its source.
            source = await runtime.records.for_scope(scope).get_source("content", "secret")
            assert source.content == content

    asyncio.run(scenario())


def test_experience_candidate_outside_privacy_profile_falls_back_to_checked_original(controlled_model) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        prompts.append(_prompt(messages))
        return ModelResponse(parts=[TextPart('{"proposal":null}')])

    controlled_model(respond)

    async def scenario():
        async with AsyncExitStack() as resources:
            pipelines = await composition._generation_pipelines(
                InferenceConfig(
                    generation_model="test",
                    input_encoding={"experience.generate": "active"},
                    protection=InferenceProtectionConfig(mode="enforcing", max_json_depth=8),
                ),
                RuntimeConfig(),
                resources,
                None,
                BUILTIN_SOURCE_REGISTRY,
            )
            generator = pipelines[3]
            assert generator is not None
            value = _repeated_input()
            with collect_input_encodings() as reports:
                assert await generator.generate(value) is None
            assert prompts == [value.model_dump_json()]
            assert len(reports) == 1
            assert reports[0].reason == "privacy_profile_unsupported"
            assert reports[0].candidate_bytes is not None and reports[0].candidate_bytes < reports[0].original_bytes
            assert reports[0].selected_bytes == reports[0].original_bytes

    asyncio.run(scenario())


def test_forbidden_candidate_is_rejected_instead_of_falling_back_to_original(controlled_model) -> None:
    async def respond(messages, info):
        pytest.fail("A prohibited candidate must not fall back and reach the model")

    controlled_model(respond)

    async def scenario():
        async with AsyncExitStack() as resources:
            pipelines = await composition._generation_pipelines(
                InferenceConfig(
                    generation_model="test",
                    input_encoding={"experience.generate": "active"},
                    protection=InferenceProtectionConfig(
                        mode="enforcing", forbidden_values=(SecretStr(INPUT_ENCODING_SCHEMA_V2),)
                    ),
                ),
                RuntimeConfig(),
                resources,
                None,
                BUILTIN_SOURCE_REGISTRY,
            )
            generator = pipelines[3]
            assert generator is not None
            value = _repeated_input()
            assert INPUT_ENCODING_SCHEMA_V2 not in value.model_dump_json()
            with pytest.raises(InferencePrivacyError) as error:
                await generator.generate(value)
            assert error.value.decision == "block"
            assert error.value.reason_codes == ("forbidden_content",)

    asyncio.run(scenario())


def test_invalid_generated_experience_does_not_create_candidate(controlled_model, tmp_path) -> None:
    async def respond(messages, info):
        return ModelResponse(parts=[TextPart('{"proposal":{"situation":"Incomplete proposal"}}')])

    controlled_model(respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'invalid.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_max_requests=1,
                input_encoding={"experience.generate": "active"},
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(ScopeDraft(title="Invalid", summary="Invalid", idempotency_key="invalid"))
            ).scope_id
            source = await runtime.sources.for_scope(scope).capture(
                CaptureSource(
                    source_id="task", content="Migration failed; no successful check was observed.", metadata={}
                )
            )
            with pytest.raises(InvalidInferenceOutputError):
                await runtime.experience.for_scope(scope).generate(
                    GenerateExperienceRequest(sources=(source.source_ref,))
                )
            assert (await runtime.review.for_scope(scope).list(ListCandidatesRequest())).candidates == ()

    asyncio.run(scenario())


def test_configured_incubation_encoding_preserves_task_outcome_refs_and_cursor(controlled_model, tmp_path) -> None:
    prompts: list[str] = []

    async def respond(messages, info):
        prompt = _prompt(messages)
        prompts.append(prompt)
        document = json.loads(_restored(prompt, "experience.incubate"))
        output = {
            "candidates": [
                {
                    "proposal": _proposal().model_dump(),
                    "evidence_ids": [item["evidence_id"] for item in document["evidence"]],
                }
            ]
        }
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    controlled_model(respond)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'incubate.db'}"),
            inference=InferenceConfig(generation_model="test", input_encoding={"experience.incubate": "active"}),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Incubate", summary="Incubate", idempotency_key="incubate")
                )
            ).scope_id
            content = "The migration failed; preserve the observed failure and exact source evidence. " * 100
            receipts = [
                await runtime.sources.for_scope(scope).capture(
                    CaptureSource(source_id=f"task-{index}", content=content, metadata={"kind": "task-outcome"})
                )
                for index in range(3)
            ]
            with collect_input_encodings() as reports:
                result = await runtime.experience.for_scope(scope).incubate(limit=3)
            assert result.source_count == 3 and result.candidate_count == 1
            assert result.current_cursor == receipts[-1].sequence
            assert len(prompts) == len(reports) == 1
            assert reports[0].stage == "experience.incubate" and reports[0].reason == "applied"
            document = json.loads(_restored(prompts[0], "experience.incubate"))
            assert [item["content"] for item in document["evidence"]] == [content] * 3
            candidate = (await runtime.review.for_scope(scope).list(ListCandidatesRequest())).candidates[0]
            assert candidate.sources == tuple(item.source_ref for item in receipts)
            assert candidate.result_artifact is None
            assert not (await runtime.experience.for_scope(scope).incubate(limit=3)).processed
            assert len(prompts) == 1

    asyncio.run(scenario())


def test_incubation_deadline_preserves_usage_of_completed_response(controlled_model, tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    from powercontext.builtin.inference import usage as inference_usage

    deadline: asyncio.Timeout | None = None

    def generation_timeout(seconds):
        nonlocal deadline
        deadline = asyncio.timeout(seconds)
        return deadline

    monkeypatch.setattr(
        inference_usage, "asyncio", SimpleNamespace(timeout=generation_timeout, CancelledError=asyncio.CancelledError)
    )
    confirmed = InferenceUsage(requests=1, input_tokens=23, output_tokens=17, target_model="test")
    attempts = 0

    async def respond(messages, info):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # The protected transport reports an approved response even when its JSON needs correction.
            record_approved_usage(confirmed)
            return ModelResponse(
                parts=[TextPart("invalid JSON")], usage=RequestUsage(input_tokens=23, output_tokens=17)
            )
        # Expire the real window deadline during correction, after the first response is billable.
        assert deadline is not None
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    controlled_model(respond)

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'timeout.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(model_usage_write_timeout_seconds=5.0, model_usage_flush_timeout_seconds=10.0),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(ScopeDraft(title="Timeout", summary="Timeout", idempotency_key="timeout"))
            ).scope_id
            await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="task", content="Observed result", metadata={"kind": "task-outcome"})
            )
            with pytest.raises(InferenceTimeoutError) as failure:
                await runtime.experience.for_scope(scope).incubate()
            assert attempts == 2

        async with open_builtin_runtime(config) as reopened:
            usage = (await reopened.statistics.for_scope(scope).overview()).usage.totals.generation
            assert (usage.requests, usage.input_tokens, usage.output_tokens) == (1, 23, 17)
            assert failure.value.usage == confirmed

    asyncio.run(scenario())


@pytest.mark.parametrize(("oversize_case", "expected"), [(False, 2), (True, 2), (False, 3)])
def test_incubation_only_sends_complete_prefixes_and_retains_the_tail(
    controlled_model, oversize_case, expected, tmp_path
) -> None:
    sent: list[list[str]] = []

    async def respond(messages, info):
        document = json.loads(_restored(_prompt(messages), "experience.incubate"))
        ids = [item["evidence_id"] for item in document["evidence"]]
        sent.append(ids)
        output = {"candidates": [{"proposal": _proposal().model_dump(), "evidence_ids": ids}]}
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    controlled_model(respond)

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'prefix.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                generation_operation_budgets={
                    "experience.incubate": GenerationOperationBudgetConfig(input_tokens_limit=12_000)
                },
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Incubate", summary="Incubate", idempotency_key="incubation-prefix")
                )
            ).scope_id
            # Both sizes overflow together. The smaller cases allow a three-case prefix.
            normal = "Test passed. " * (1_200 if expected == 2 else 900)
            third = "x" * (MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS + 1) if oversize_case else normal
            fourth = "Test passed. " * 1_200
            receipts = await runtime.sources.for_scope(scope).capture_many(
                tuple(
                    CaptureSource(source_id=f"task-{index}", content=content, metadata={"kind": "task-outcome"})
                    for index, content in enumerate((normal, normal, third, fourth))
                )
            )
            consumer = runtime.experience.for_scope(scope)
            prefix = await consumer.incubate()
            assert (prefix.previous_cursor, prefix.current_cursor, prefix.high_watermark) == (0, expected, 4)
            assert sent == [[f"source:content/task-{index}" for index in range(expected)]]
            inbox = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))
            assert len(inbox.candidates) == 1
            assert inbox.candidates[0].status == "pending"
            assert inbox.candidates[0].sources == tuple(item.source_ref for item in receipts[:expected])
            if oversize_case:
                with pytest.raises(InferenceBudgetExceededError) as failure:
                    await consumer.incubate()
                assert failure.value.requests_sent == 0
                assert len(sent) == 1
            else:
                tail = await consumer.incubate()
                assert (tail.previous_cursor, tail.current_cursor) == (expected, 4)
                assert sent[1] == [f"source:content/task-{index}" for index in range(expected, 4)]

    asyncio.run(scenario())


def test_large_incubation_window_counts_only_task_outcomes_against_the_schema(controlled_model, tmp_path) -> None:
    counts: list[int] = []

    async def respond(messages, info):
        document = json.loads(_restored(_prompt(messages), "experience.incubate"))
        counts.append(len(document["evidence"]))
        return ModelResponse(parts=[TextPart('{"candidates":[]}')])

    controlled_model(respond)

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'large.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Incubate", summary="Incubate", idempotency_key="case-count")
                )
            ).scope_id
            maximum = MAX_EXPERIENCE_INCUBATION_SOURCES
            await runtime.sources.for_scope(scope).capture_many(
                tuple(
                    CaptureSource(
                        source_id=f"task-{index}",
                        content="OK",
                        metadata={"kind": "prompt" if index == 0 else "task-outcome"},
                    )
                    for index in range(maximum + 2)
                )
            )
            consumer = runtime.experience.for_scope(scope)
            prefix = await consumer.incubate(limit=maximum + 2)
            assert prefix.current_cursor == maximum + 1
            assert (await consumer.incubate()).current_cursor == maximum + 2
            assert counts == [maximum, 1]

    asyncio.run(scenario())


@pytest.mark.parametrize("rejection", ["outside_window", "misplaced", "review"])
def test_incubation_pauses_only_for_repeated_model_evidence_failures(
    controlled_model, rejection, tmp_path, monkeypatch
) -> None:
    from powercontext.builtin.runtime import processing_recovery
    from tests.builtin.runtime.recovery_helpers import RecoveryClock

    clock = RecoveryClock(monkeypatch)
    sent = 0
    citation = "valid" if rejection == "review" else rejection

    async def respond(messages, info):
        nonlocal sent
        sent += 1
        evidence = "source:content/unavailable" if citation == "outside_window" else "source:content/task"
        candidate = {"proposal": _proposal().model_dump(), "evidence_ids": [evidence]}
        output = {"candidates": [candidate]}
        if citation == "misplaced":
            output["evidence_ids"] = candidate.pop("evidence_ids")
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    async def reject_commit(connection, candidates):
        raise InvalidInferenceOutputError("experience-incubate", "review rejected this write")

    controlled_model(respond)

    async def scenario() -> None:
        nonlocal citation
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'evidence.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            assert runtime.scopes is not None
            for index in range(5):
                scope = (
                    await runtime.scopes.create(
                        ScopeDraft(title="Evidence", summary="Evidence", idempotency_key=f"evidence-{index}")
                    )
                ).scope_id
                await runtime.sources.for_scope(scope).capture(
                    CaptureSource(source_id="task", content="Migration passed", metadata={"kind": "task-outcome"})
                )
                consumer = runtime.experience.for_scope(scope)
                with pytest.raises(InvalidInferenceOutputError):
                    await consumer.incubate(on_commit=reject_commit if rejection == "review" else None)
            assert sent == 5
            if rejection != "review":
                with pytest.raises(processing_recovery.ProcessingPaused):
                    await consumer.incubate()
                # A misplaced citation on the recovery trial must extend the pause without a correction request.
                clock.advance(30)
                citation = "misplaced"
                with pytest.raises(InvalidInferenceOutputError):
                    await consumer.incubate()
                citation = "valid"
                clock.advance(30)
                with pytest.raises(processing_recovery.ProcessingPaused):
                    await consumer.incubate()
                assert sent == 6
                clock.advance(30)
            result = await consumer.incubate()
            assert (result.previous_cursor, result.current_cursor, result.candidate_count) == (0, 1, 1)
            assert sent == (6 if rejection == "review" else 7)

    asyncio.run(scenario())


@pytest.mark.parametrize("missing_proof", [False, True])
def test_incubation_distinguishes_a_wrong_failure_cue_from_unavailable_proof(
    controlled_model, monkeypatch, tmp_path, missing_proof
):
    from powercontext.builtin.artifacts.handoff import HandoffSourceCitation
    from powercontext.builtin.runtime import processing_recovery
    from powercontext.builtin.work.models import TaskCheck, TaskOutcome, WorkClaim
    from powercontext.sources import SourceRef
    from tests.builtin.runtime.recovery_helpers import RecoveryClock

    clock = RecoveryClock(monkeypatch)
    cue = "migration failed" if missing_proof else "backup failed"
    sent = 0

    async def respond(messages, info):
        nonlocal sent
        sent += 1
        proposal = _proposal().model_dump()
        proposal["failure"] = {
            "signature": {"recall_cue": cue},
            "repair_surface": "experience_content",
            "verification": {"condition": "schema changed", "check_subject": "migration succeeds"},
        }
        output = {"candidates": [{"proposal": proposal, "evidence_ids": ["source:content/task"]}]}
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    controlled_model(respond)

    async def scenario():
        nonlocal cue
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'cue.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_runtime(config, dispatch_processing=False) as runtime:
            assert runtime.scopes is not None
            for index in range(5):
                scope = (
                    await runtime.scopes.create(ScopeDraft(title="Cue", summary="Test", idempotency_key=f"cue-{index}"))
                ).scope_id
                sources = runtime.sources.for_scope(scope)
                citation = HandoffSourceCitation(source_ref=SourceRef(source_type="content", source_id="proof"))
                proof = CaptureSource(source_id="proof", content="Migration log", metadata={})
                if not missing_proof:
                    await sources.capture(proof)
                outcome = TaskOutcome(
                    objective="Run migrations.",
                    status="failed",
                    summary="Migration failed.",
                    observations=(WorkClaim(text="Migration exited with an error."),),
                )
                # A match in another, uncited Task Outcome cannot support this proposal.
                for source_id, name in (("task", "Migration failed."), ("other", "Backup failed.")):
                    check = TaskCheck(name=name, status="failed", basis="verified", evidence=(citation,))
                    task = outcome.model_copy(update={"checks": (check,)})
                    await sources.capture(
                        CaptureSource(
                            source_id=source_id,
                            content=task.model_dump_json(by_alias=True),
                            metadata={"kind": "task-outcome"},
                        )
                    )
                consumer = runtime.experience.for_scope(scope)
                with pytest.raises(InvalidCandidateError, match="failed Task Outcome"):
                    await consumer.incubate()
            if missing_proof:
                # The model cited a matching check. Restoring its proof allows an immediate retry.
                await sources.capture(proof)
            else:
                with pytest.raises(processing_recovery.ProcessingPaused):
                    await consumer.incubate()
                clock.advance(30)
                with pytest.raises(InvalidCandidateError, match="failed Task Outcome"):
                    await consumer.incubate()
                cue = "migration failed"
                with pytest.raises(processing_recovery.ProcessingPaused):
                    await consumer.incubate()
                clock.advance(60)
            assert sent == (5 if missing_proof else 6)
            assert (await runtime.review.for_scope(scope).list(ListCandidatesRequest())).candidates == ()
            result = await consumer.incubate()
            assert (result.previous_cursor, result.current_cursor, result.candidate_count) == (0, 3, 1)

    asyncio.run(scenario())

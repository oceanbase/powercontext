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
import os
import socket
import subprocess
import sys
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryGenerationError, TopicMemoryProbeOutput
from powercontext.builtin.dependency_outcomes import AdmissionDenial, DependencyFailureKind
from powercontext.builtin.inference import GenerationResult, TokenEstimator, character_token_estimator
from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.inference.recovery import DependencyInterrupted, bind_child, model_call, processing_calls
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.dependency_recovery import read_states, report
from powercontext.builtin.persistence.errors import ArtifactProcessingClaimLostError
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import TOPIC_MEMORY_WORK_BUDGETS_TABLE
from powercontext.builtin.persistence.topic_memory_budget import (
    MAX_TOPIC_MEMORY_WORK_ATTEMPTS,
    MAX_TOPIC_MEMORY_WORK_REQUESTS,
    MAX_TOPIC_MEMORY_WORK_TOKENS,
    TopicMemoryWorkBudget,
    record_topic_memory_interruption,
    spent_attempts,
)
from powercontext.builtin.persistence.topic_memory_recovery import read_topic_memory_processing_status
from powercontext.builtin.processing_diagnostics import (
    ProcessingFailureReason,
    ProcessingStage,
    classify_processing_error,
)
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingWorkerOutcome, _read_worker_result
from powercontext.builtin.runtime.composition import (
    BuiltinConfigurationError,
    _artifact_processing_bindings,
    _provider_factory,
    _topic_memory_processing_available,
)
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.topic_memory_processing import (
    MAX_TOPIC_MEMORY_SOURCE_CHARACTERS,
    MAX_TOPIC_MEMORY_SOURCE_DEPTH,
    MAX_TOPIC_MEMORY_SOURCE_NODES,
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryWindowSelector,
    TopicMemoryWorkerSpec,
    _open_topic_memory_processor,
)
from powercontext.builtin.sources import (
    CONTENT_SOURCE_ADAPTER,
    ContentCapture,
    ContentSource,
    ContentSourceInternal,
    ContentSourceTarget,
)
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import SOURCE_ADAPTERS
from tests.builtin.runtime.test_cluster_recovery import _controller, _expire
from tests.builtin.runtime.test_topic_memory_processing import _assignment, _repositories, _stages
from tests.processing_claims import claim_intent, hold_claim


class _FastProbe:
    def __init__(self, failure=None):
        self.calls = 0
        self.characters = 0
        self.failure = failure

    async def generate(self, value, /):
        self.calls += 1
        self.characters += sum(len(item.content) for item in value.evidence)
        if self.failure == "crash":
            os._exit(73)
        if self.failure == "cancel":
            raise asyncio.CancelledError
        if self.failure:
            raise RuntimeError("provider unavailable")  # noqa: TRY003
        return GenerationResult(output=TopicMemoryProbeOutput())


def _processor(profile, sources, topics, fake, *, limit=100_000, requests=2, reserve=None, concurrency=1):
    stages = replace(
        _stages(probe=TopicMemoryProbeOutput(), global_output=None, limit=limit),
        probe=fake,
        max_requests=requests,
        transcript_reserve=reserve,
    )
    return TopicMemoryProcessor(
        database=profile.database,
        sources=sources,
        topics=topics,
        stages=stages,
        generation_concurrency=concurrency,
        publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
    )


async def _capture(profile, *, metadata=None, tail=True):
    captures = [ContentCapture(source_id="first", content="body", metadata=metadata or {})]
    if tail:
        captures.append(ContentCapture(source_id="tail", content="ordinary tail"))
    return await _capture_all(profile, captures)


async def _capture_all(profile, items):
    sources = SourceRepository((*SOURCE_ADAPTERS, CONTENT_SOURCE_ADAPTER))
    async with profile.database.transaction() as connection:
        for item in items:
            source = await CONTENT_SOURCE_ADAPTER.resolve(item) if isinstance(item, ContentCapture) else item
            await sources.add(connection, "scope-a", source)
        await ArtifactProcessingPendingRepository().raise_source(
            connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, len(items)
        )
        await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
    return sources, _assignment()


async def _cursor(profile):
    async with profile.database.transaction() as connection:
        return await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)


async def _row(profile):
    async with profile.database.transaction() as connection:
        row = (await connection.execute(select(TOPIC_MEMORY_WORK_BUDGETS_TABLE))).mappings().one_or_none()
        return None if row is None else dict(row)


async def _assert_unpublished(profile, topics):
    async with profile.database.transaction() as connection:
        assert await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING) is None
        assert await topics.browse_current(connection, "scope-a", limit=10) == ()
        pending = await ArtifactProcessingPendingRepository().load(
            connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
        )
        assert pending is not None and pending.source_through == 2


@pytest.mark.parametrize("character", ["a", "界"])
def test_maximum_canonical_metadata_fast_zero_probe_preserves_complete_source_and_tail(character):
    async def scenario():
        manager, profile, _, topics = await _repositories()
        try:
            overhead = len(json.dumps({"content": "body", "metadata": {"data": ""}}, separators=(",", ":")))
            metadata = {"data": character * (MAX_TOPIC_MEMORY_SOURCE_CHARACTERS - overhead)}
            sources, assignment = await _capture(profile, metadata=metadata)
            fake = _FastProbe()
            processor = _processor(profile, sources, topics, fake)
            selector = TopicMemoryWindowSelector(
                profile.database, sources, character_token_estimator(), context_window_tokens=125_000
            )
            assert await selector.select("scope-a", 0, 2) == 1
            assert (await processor.process(assignment)).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            assert fake.characters == MAX_TOPIC_MEMORY_SOURCE_CHARACTERS
            assert 1 < fake.calls * 2 <= MAX_TOPIC_MEMORY_WORK_REQUESTS
            assert fake.calls * 250_000 <= MAX_TOPIC_MEMORY_WORK_TOKENS
            assert await _row(profile) is None
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is not None and cursor.cursor.sequence == 1
            tail = replace(
                assignment, source_after=1, source_through=2, wave_target=2, cursor_generation=cursor.generation
            )
            assert (await processor.process(tail)).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is not None and cursor.cursor.sequence == 2
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", ["characters", "depth", "nodes"])
def test_metadata_complexity_rejection_is_durable_and_never_skips_tail(boundary):
    async def scenario():
        metadata = {"data": "界" * MAX_TOPIC_MEMORY_SOURCE_CHARACTERS}
        if boundary == "depth":
            metadata = {"data": "ok"}
            for _ in range(MAX_TOPIC_MEMORY_SOURCE_DEPTH):
                metadata = {"next": metadata}
        elif boundary == "nodes":
            metadata = {"data": [0] * MAX_TOPIC_MEMORY_SOURCE_NODES}
        manager, profile, _, topics = await _repositories()
        try:
            sources, assignment = await _capture(profile, metadata=metadata)
            fake = _FastProbe()
            processor = _processor(profile, sources, topics, fake)
            selector = TopicMemoryWindowSelector(
                profile.database, sources, character_token_estimator(), context_window_tokens=125_000
            )
            assert await selector.select("scope-a", 0, 2) == 1
            for _ in range(2):
                with pytest.raises(TopicMemoryGenerationError, match="source_complexity_limit"):
                    await processor.process(assignment)
            row = await _row(profile)
            assert row["attempts"] == 1 and row["requests"] == row["tokens"] == fake.calls == 0
            with pytest.raises(TopicMemoryGenerationError, match="source_complexity_limit"):
                await selector.select("scope-a", 0, 2)
            await _assert_unpublished(profile, topics)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_failing_source_ends_the_window_after_the_healthy_prefix():
    async def scenario():
        manager, profile, _, topics = await _repositories()
        try:
            healthy = [ContentCapture(source_id=f"healthy-{index}", content=f"note {index}") for index in range(3)]
            lineage = ContentSource(
                name="lineage",
                materialization=SourceMaterialization.CAPTURED,
                content="lineage only",
                internal=ContentSourceInternal(
                    role="lineage_only",
                    operation="artifact_create",
                    target=ContentSourceTarget(scope_id="scope-a", family="profile", artifact_id="profile", revision=1),
                ),
            )
            failing = ContentCapture(source_id="oversized", content="x" * (MAX_TOPIC_MEMORY_SOURCE_CHARACTERS + 1))
            sources, assignment = await _capture_all(profile, [*healthy, lineage, failing])
            processor = _processor(profile, sources, topics, _FastProbe())
            selector = TopicMemoryWindowSelector(
                profile.database, sources, character_token_estimator(), context_window_tokens=125_000
            )
            # The Window keeps the lineage-only Source and ends just before the failing one.
            assert await selector.select("scope-a", 0, 5) == 4
            prefix = replace(assignment, source_through=4, wave_target=5)
            assert (await processor.process(prefix)).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            cursor = await _cursor(profile)
            assert cursor is not None and cursor.cursor.sequence == 4
            # Only at the frontier does the failing Source form its own Window.
            assert await selector.select("scope-a", 4, 5) == 5
            frontier = replace(prefix, source_after=4, source_through=5, cursor_generation=cursor.generation)
            with pytest.raises(TopicMemoryGenerationError, match="source_complexity_limit"):
                await processor.process(frontier)
            row = await _row(profile)
            assert (row["source_after"], row["requests"], row["failure_code"]) == (4, 0, "source_complexity_limit")
            with pytest.raises(TopicMemoryGenerationError, match="source_complexity_limit"):
                await selector.select("scope-a", 4, 5)
            assert await _cursor(profile) == cursor
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "characters,count,per_window",
    [(80_000, 60, 3), (MAX_TOPIC_MEMORY_SOURCE_CHARACTERS // 2, 4, 2)],
    ids=["probe-budget", "character-ceiling"],
)
def test_large_healthy_backlog_fills_each_window_to_its_budget(characters, count, per_window):
    async def scenario():
        manager, profile, _, topics = await _repositories()
        try:
            # Both backlogs exceed the Window character ceiling. Each Source has exactly `characters`
            # canonical evidence characters and costs 30,000 of the 100,000-token Probe budget, so two
            # half-ceiling Sources fill a Window exactly before the Probe budget would bind.
            marker = "backlog-source"

            def capture(index):
                head = f"{marker} {index}\n"
                overhead = len(json.dumps({"content": head, "metadata": {}}, separators=(",", ":")))
                return ContentCapture(source_id=f"source-{index}", content=head + "x" * (characters - overhead))

            sources, assignment = await _capture_all(profile, [capture(index) for index in range(count)])
            processor = _processor(profile, sources, topics, _FastProbe())
            estimator = TokenEstimator(character_token_estimator().profile, lambda text: text.count(marker) * 30_000)
            selector = TopicMemoryWindowSelector(profile.database, sources, estimator, context_window_tokens=125_000)
            windows = []
            cursor = None
            while (after := 0 if cursor is None else cursor.cursor.sequence) < count:
                through = await selector.select("scope-a", after, count)
                window = replace(
                    assignment,
                    source_after=after,
                    source_through=through,
                    wave_target=count,
                    cursor_generation=None if cursor is None else cursor.generation,
                )
                assert (await processor.process(window)).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
                windows.append((after, through))
                cursor = await _cursor(profile)
            assert windows == [(after, after + per_window) for after in range(0, count, per_window)]
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("ceiling,limit,requests", [("requests", 1_000, 2), ("tokens", 100_000, 2)])
def test_fast_provider_stops_before_cumulative_request_or_token_ceiling(ceiling, limit, requests):
    async def scenario():
        manager, profile, _, topics = await _repositories()
        try:
            sources, assignment = await _capture(profile, metadata={"data": "界" * 1_000_000})
            fake = _FastProbe()
            reserve = 8_000_000 if ceiling == "tokens" else limit // 4
            capacity = limit + reserve
            processor = _processor(profile, sources, topics, fake, limit=limit, requests=requests, reserve=reserve)
            with pytest.raises(TopicMemoryGenerationError, match="window_provider_budget_exceeded") as raised:
                await processor.process(assignment)

            diagnostics = classify_processing_error(raised.value)
            assert diagnostics is not None
            assert diagnostics.stage is ProcessingStage.GENERATION
            assert diagnostics.reason is ProcessingFailureReason.USAGE_LIMIT
            assert diagnostics.failure_location == "window_provider_budget_exceeded"
            if ceiling == "requests":
                # The request ceiling stopped the window; the token budget did not.
                assert diagnostics.estimated_input_tokens is None
                assert diagnostics.effective_budget is None
            else:
                assert diagnostics.estimated_input_tokens is not None
                assert diagnostics.effective_budget == MAX_TOPIC_MEMORY_WORK_TOKENS
            before = await _row(profile)
            assert before["failure_code"] == "window_provider_budget_exceeded"
            assert before["requests"] == fake.calls * requests <= MAX_TOPIC_MEMORY_WORK_REQUESTS
            assert before["tokens"] == fake.calls * requests * capacity <= MAX_TOPIC_MEMORY_WORK_TOKENS
            allowance = (
                MAX_TOPIC_MEMORY_WORK_REQUESTS // requests
                if ceiling == "requests"
                else MAX_TOPIC_MEMORY_WORK_TOKENS // (requests * capacity)
            )
            assert fake.calls == allowance
            # New processor, wider window, new flush and worker cannot reset it.
            replacement = _processor(profile, sources, topics, fake)
            async with profile.database.transaction() as connection:
                await claim_intent(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "replacement")
            with pytest.raises(TopicMemoryGenerationError, match="window_provider_budget_exceeded"):
                await replacement.process(
                    replace(
                        assignment,
                        source_through=2,
                        wave_target=2,
                        claimed_flush_generation=99,
                        worker_id="replacement",
                    )
                )
            assert await _row(profile) == before
            await _assert_unpublished(profile, topics)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def _crash_worker(database_path):
    async def scenario():
        manager, profile, _, topics = await _repositories(SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"))
        try:
            sources = SourceRepository((*SOURCE_ADAPTERS, CONTENT_SOURCE_ADAPTER))
            async with profile.database.transaction() as connection:
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            await _processor(profile, sources, topics, _FastProbe("crash")).process(_assignment())
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_process_death_and_leader_restart_cannot_repeat_the_window_forever(tmp_path):
    database_path = tmp_path / "restart.sqlite3"

    async def setup():
        manager, profile, _, _ = await _repositories(SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"))
        try:
            await _capture(profile)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(setup())
    command = [
        sys.executable,
        "-c",
        "from tests.builtin.runtime.test_topic_memory_work_budget import _crash_worker; import sys; _crash_worker(sys.argv[1])",
        str(database_path),
    ]
    for _ in range(MAX_TOPIC_MEMORY_WORK_ATTEMPTS):
        result = subprocess.run(command, capture_output=True, timeout=30, check=False)
        assert result.returncode == 73, result.stderr.decode()

    async def verify():
        manager, profile, _, topics = await _repositories(SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"))
        try:
            before = await _row(profile)
            assert before["attempts"] == MAX_TOPIC_MEMORY_WORK_ATTEMPTS
            assert before["requests"] == MAX_TOPIC_MEMORY_WORK_ATTEMPTS * 2
            assert before["tokens"] == MAX_TOPIC_MEMORY_WORK_ATTEMPTS * 250_000
            sources = SourceRepository((*SOURCE_ADAPTERS, CONTENT_SOURCE_ADAPTER))
            async with profile.database.transaction() as connection:
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            fake = _FastProbe()
            processor = _processor(profile, sources, topics, fake)
            with pytest.raises(TopicMemoryGenerationError, match="window_attempt_limit"):
                await processor.process(replace(_assignment(through=2), claimed_flush_generation=99))
            # Forging a later frontier without Cursor progress also cannot skip.
            assert (
                await processor.process(replace(_assignment(through=2), source_after=1))
            ).outcome is ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT
            assert fake.calls == 0
            selector = TopicMemoryWindowSelector(
                profile.database, sources, character_token_estimator(), context_window_tokens=125_000
            )
            with pytest.raises(TopicMemoryGenerationError, match="window_attempt_limit"):
                await selector.select("scope-a", 0, 2)
            await _assert_unpublished(profile, topics)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(verify())


def test_cancelled_reservation_is_not_refunded_and_retry_can_recover_tail():
    async def scenario():
        manager, profile, _, topics = await _repositories()
        try:
            sources, assignment = await _capture(profile)
            fake = _FastProbe("cancel")
            with pytest.raises(asyncio.CancelledError):
                await _processor(profile, sources, topics, fake).process(assignment)
            row = await _row(profile)
            assert row["attempts"] == 1 and row["requests"] == 2 and row["tokens"] == 250_000
            await _assert_unpublished(profile, topics)
            fake.failure = None
            replacement = _processor(profile, sources, topics, fake)
            assert (
                await replacement.process(replace(assignment, source_through=2, wave_target=2))
            ).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            assert await _row(profile) is None
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is not None and cursor.cursor.sequence == 2
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_name", ["openai", "anthropic"])
@pytest.mark.parametrize("with_headers", [False, True])
@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_topic_provider_disables_sdk_transport_retries(provider_name, with_headers, mode, monkeypatch):
    async def scenario():
        calls = []

        async def fail(request):
            calls.append(request)
            return httpx2.Response(
                429, headers={"retry-after": "0"}, json={"error": {"message": "busy", "type": "rate_limit_error"}}
            )

        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
        async with AsyncExitStack() as resources:
            provider = _provider_factory(
                None,
                {"x-test": SecretStr("test")} if with_headers else {},
                workload="generation",
                resources=resources,
                disable_retries=True,
                protection=InferenceProtectionConfig(mode=mode),
            )(provider_name)
            await resources.enter_async_context(provider)
            client = provider.client
            assert client.max_retries == 0
            # Preserve the SDK's real request/retry implementation; substitute transport only.
            transport = await resources.enter_async_context(httpx2.AsyncClient(transport=httpx2.MockTransport(fail)))
            client._client = transport
            with pytest.raises(Exception, match="busy"):
                if provider_name == "openai":
                    await client.chat.completions.create(
                        model="test", messages=[{"role": "user", "content": "x"}], max_completion_tokens=7
                    )
                else:
                    await client.messages.create(
                        model="test", messages=[{"role": "user", "content": "x"}], max_tokens=7
                    )
            assert len(calls) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "workload,key,value",
    [
        ("generation", "extra_body", {"max_completion_tokens": 999_999_999}),
        ("embedding", "extra_body", {"chat_template_kwargs": {"enable_thinking": False}}),
        ("generation", "extra_body", None),
        ("generation", "extra_body", []),
        ("generation", "extra_body", {}),
        ("generation", "extra_body", {"chat_template_kwargs": None}),
        ("generation", "extra_body", {"chat_template_kwargs": {}}),
        ("generation", "extra_body", {"chat_template_kwargs": {"enable_thinking": True}}),
        ("generation", "extra_body", {"chat_template_kwargs": {"enable_thinking": 0}}),
        ("generation", "extra_body", {"chat_template_kwargs": {"enable_thinking": "false"}}),
        ("generation", "extra_body", {"chat_template_kwargs": {"enable_thinking": None}}),
        (
            "generation",
            "extra_body",
            {"chat_template_kwargs": {"enable_thinking": False}, "max_completion_tokens": 999_999_999},
        ),
        (
            "generation",
            "extra_body",
            {"chat_template_kwargs": {"enable_thinking": False, "messages": "hidden"}},
        ),
        ("generation", "openai_background", True),
        ("generation", "openai_previous_response_id", "response-id"),
        ("generation", "openai_conversation_id", "conversation-id"),
        ("generation", "openai_native_tools", [{"type": "web_search"}]),
    ],
)
def test_worker_and_binding_reject_unmetered_settings_before_opening_resources(workload, key, value):
    async def scenario():
        settings = {"generation_model": "openai-chat:test"}
        if workload == "embedding":
            settings.update(embedding_model="openai:test", embedding_profile_id="test", embedding_dimension=2)
        settings[workload + "_model_settings"] = {key: value}
        config = BuiltinConfig(
            database=SQLiteConfig(url="sqlite+aiosqlite:///not-opened.sqlite3"),
            inference=InferenceConfig.model_validate(settings),
        )
        bindings = _artifact_processing_bindings(config, cast(Any, SimpleNamespace(database=None)), ())
        assert all(binding.artifact_family != "topic-memory" for binding in bindings)
        assert not _topic_memory_processing_available(config, ())
        api = config.model_copy(update={"runtime": RuntimeConfig(artifact_processing_role="api")})
        assert not _topic_memory_processing_available(api, ())
        scheduled = config.model_copy(update={"runtime": RuntimeConfig(topic_memory_schedule_seconds=60)})
        with pytest.raises(BuiltinConfigurationError, match="bounded stateless"):
            _artifact_processing_bindings(scheduled, cast(Any, None), ())
        spec = TopicMemoryWorkerSpec(config=config)
        with pytest.raises(BuiltinConfigurationError):
            async with _open_topic_memory_processor(spec, "scope-a"):
                pytest.fail("unsafe worker opened")

    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["openai", "openai-responses", "azure-responses", "anthropic", "test"])
def test_thinking_exception_requires_chat_completions(provider):
    config = BuiltinConfig(
        database=SQLiteConfig(url="sqlite+aiosqlite:///not-opened.sqlite3"),
        inference=InferenceConfig(
            generation_model="test" if provider == "test" else f"{provider}:qwen",
            generation_model_settings={"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}},
        ),
        runtime=RuntimeConfig(topic_memory_schedule_seconds=60),
    )
    with pytest.raises(BuiltinConfigurationError, match="bounded stateless"):
        _artifact_processing_bindings(config, cast(Any, None), ())


def test_structured_retries_and_failed_calls_share_durable_reservation():
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryProbeInput
    from powercontext.builtin.inference import InvalidInferenceOutputError
    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator

    async def scenario():
        manager, profile, _, topics = await _repositories()
        observations = []
        valid = False
        try:
            sources, assignment = await _capture(profile)

            async def respond(_messages, _info):
                observations.append(await _row(profile))
                return ModelResponse(parts=[TextPart('{"probes":[]}' if valid else "not JSON")])

            raw = PydanticAIStructuredGenerator(
                model=FunctionModel(respond),
                instructions="Generate probes.",
                input_type=TopicMemoryProbeInput,
                output_type=TopicMemoryProbeOutput,
                limits=InferenceLimits(max_requests=2, max_output_tokens_per_request=512, output_tokens_limit=1024),
            )
            with pytest.raises(InvalidInferenceOutputError):
                await _processor(profile, sources, topics, raw).process(assignment)
            assert len(observations) == 2
            assert all(row["requests"] == 2 and row["tokens"] == 250_000 for row in observations)
            await _assert_unpublished(profile, topics)
            valid = True
            assert (
                await _processor(profile, sources, topics, raw).process(assignment)
            ).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            assert len(observations) == 3  # The unused fourth request stays conservatively charged.
            assert observations[-1]["attempts"] == 2
            assert observations[-1]["requests"] == 4 and observations[-1]["tokens"] == 500_000
            assert await _row(profile) is None
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_suspended_response_cannot_hide_multiple_provider_calls_in_one_request():
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryProbeInput
    from powercontext.builtin.inference import InvalidInferenceOutputError
    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator

    async def scenario():
        manager, profile, _, topics = await _repositories()
        calls = 0
        try:
            sources, assignment = await _capture(profile)

            async def respond(_messages, _info):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return ModelResponse(
                        parts=[], state="suspended", usage=RequestUsage(input_tokens=1, output_tokens=0)
                    )
                return ModelResponse(parts=[TextPart('{"probes":[]}')])

            raw = PydanticAIStructuredGenerator(
                model=FunctionModel(respond),
                instructions="Generate probes.",
                input_type=TopicMemoryProbeInput,
                output_type=TopicMemoryProbeOutput,
                limits=InferenceLimits(
                    max_requests=1, max_output_tokens_per_request=7, output_tokens_limit=7, allow_continuations=False
                ),
            )
            with pytest.raises(InvalidInferenceOutputError, match="continuation"):
                await _processor(profile, sources, topics, raw, requests=1).process(assignment)
            assert calls == 1
            row = await _row(profile)
            assert row["requests"] == 1 and row["attempts"] == 1
            await _assert_unpublished(profile, topics)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["google", "openai-codex"])
def test_unsupported_worker_provider_fails_when_binding_is_assembled(provider):
    config = BuiltinConfig(
        database=SQLiteConfig(url="sqlite+aiosqlite:///not-opened.sqlite3"),
        inference=InferenceConfig(generation_model=f"{provider}:test"),
        runtime=RuntimeConfig(topic_memory_schedule_seconds=60, artifact_processing_families=("topic-memory",)),
    )
    with pytest.raises(BuiltinConfigurationError, match="bounded stateless"):
        _artifact_processing_bindings(config, cast(Any, None), ())


def test_embedding_shares_exhausted_generation_budget_and_other_scope_can_progress(monkeypatch):
    from powercontext.builtin.artifacts.memory import EmbeddingProfile
    from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryProbe
    from powercontext.builtin.inference import EmbeddingResult
    from powercontext.builtin.persistence import topic_memory_budget

    async def scenario():
        manager, profile, _, topics = await _repositories()
        try:
            sources, assignment = await _capture(profile)
            # A small allowance reaches the embedding boundary without a long
            # synthetic model run. The default hard ceilings are tested above.
            monkeypatch.setattr(topic_memory_budget, "MAX_TOPIC_MEMORY_WORK_REQUESTS", 2)
            calls = 0

            class Embedding:
                profile = EmbeddingProfile(
                    profile_id="test", model="test", dimension=2, distance="l2", normalization="none"
                )

                async def embed(self, texts, /):
                    nonlocal calls
                    calls += 1
                    return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="query", evidence_ids=("evidence-0001",)),)
                ),
                global_output=None,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                embedding_model=Embedding(),
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            with pytest.raises(TopicMemoryGenerationError, match="window_provider_budget_exceeded"):
                await processor.process(assignment)
            assert calls == 0
            row = await _row(profile)
            assert row["requests"] == 2 and row["failure_code"] == "window_provider_budget_exceeded"
            await _assert_unpublished(profile, topics)
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-b",
                    await CONTENT_SOURCE_ADAPTER.resolve(
                        ContentCapture(source_id="healthy", content="ordinary source")
                    ),
                )
                await hold_claim(connection, "scope-b", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            healthy = _processor(profile, sources, topics, _FastProbe())
            assert (
                await healthy.process(replace(assignment, scope_id="scope-b"))
            ).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-b", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is not None and cursor.cursor.sequence == 1
            assert await _row(profile) == row
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("dimension", ["requests", "tokens", "both", "exact_requests"])
def test_rejected_reservation_readback_does_not_invent_token_evidence(dimension):
    from powercontext.builtin.persistence.topic_memory_budget import (
        require_topic_memory_work_available,
    )

    async def scenario():
        manager, profile, _, _ = await _repositories()
        try:
            _, assignment = await _capture(profile)
            budget = TopicMemoryWorkBudget(
                profile.database,
                scope_id="scope-a",
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                source_after=0,
                source_through=2,
                cursor_generation=None,
                claim_token=assignment.worker_id,
            )
            await budget.begin()
            initial_requests = MAX_TOPIC_MEMORY_WORK_REQUESTS if dimension == "exact_requests" else 510
            await budget.reserve(requests=initial_requests, tokens=1000)
            requests = 3 if dimension in {"requests", "both"} else 1
            tokens = MAX_TOPIC_MEMORY_WORK_TOKENS if dimension in {"tokens", "both"} else 10
            with pytest.raises(TopicMemoryGenerationError) as rejected:
                await budget.reserve(requests=requests, tokens=tokens)
            original = classify_processing_error(rejected.value)
            assert original is not None
            assert original.reason is ProcessingFailureReason.USAGE_LIMIT
            assert original.effective_budget == (MAX_TOPIC_MEMORY_WORK_TOKENS if dimension == "tokens" else None)
            before = await _row(profile)
            assert before["requests"] == initial_requests and before["tokens"] == 1000

            async def guard():
                async with profile.database.transaction() as connection:
                    await require_topic_memory_work_available(
                        connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, 0
                    )

            async def complete():
                async with profile.database.transaction() as connection:
                    await budget.complete(connection)

            for readback in (guard, budget.begin, complete):
                with pytest.raises(TopicMemoryGenerationError) as failure:
                    await readback()
                diagnostics = classify_processing_error(failure.value)
                assert diagnostics is not None
                assert diagnostics.reason is original.reason
                assert diagnostics.failure_location == original.failure_location
                assert diagnostics.estimated_input_tokens is None
                assert diagnostics.effective_budget is None
            # A new oversized proposal must not reinterpret the existing rejection.
            with pytest.raises(TopicMemoryGenerationError) as repeated:
                await budget.reserve(requests=1, tokens=MAX_TOPIC_MEMORY_WORK_TOKENS)
            diagnostics = classify_processing_error(repeated.value)
            assert diagnostics is not None
            assert diagnostics.estimated_input_tokens is None
            assert diagnostics.effective_budget is None
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_single_request_admission_rejection_does_not_reset_the_work_ledger():
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryProbeInput
    from powercontext.builtin.inference.budget import BudgetProvenance, EffectiveRequestBudget
    from powercontext.builtin.inference.errors import InferenceBudgetExceededError
    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator
    from powercontext.builtin.inference.tokens import character_token_estimator

    async def scenario():
        manager, profile, _, topics = await _repositories()
        calls = 0
        try:
            sources, assignment = await _capture(profile)

            async def respond(_messages, _info):
                nonlocal calls
                calls += 1
                return TopicMemoryProbeOutput()

            budget = EffectiveRequestBudget(
                estimator=character_token_estimator().profile,
                provenance=BudgetProvenance(
                    context_window="test",
                    input_limit="test",
                    output_limit="test",
                    output_reserve="test",
                    safety_margin="test",
                    estimator="test",
                ),
                context_window_tokens=400_000,
                input_tokens_limit=5,
                output_reserve_tokens=1_000,
                safety_margin_tokens=0,
            )
            generator = PydanticAIStructuredGenerator(
                model=FunctionModel(respond),
                instructions="Generate probes.",
                input_type=TopicMemoryProbeInput,
                output_type=TopicMemoryProbeOutput,
                limits=InferenceLimits(max_requests=2, max_output_tokens_per_request=512, output_tokens_limit=1024),
                budget=budget,
                operation="topic_memory.probe",
            )

            with pytest.raises(InferenceBudgetExceededError):
                await _processor(profile, sources, topics, generator).process(assignment)

            assert calls == 0
            row = await _row(profile)
            assert row is not None
            assert row["attempts"] == 1
            assert row["requests"] == 2
            assert row["tokens"] == 250_000
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is None or cursor.cursor.sequence == 0
            await _assert_unpublished(profile, topics)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("allowance", [4, 5])
def test_history_batch_reserves_every_probe_before_embedding_and_keeps_cancelled_charge(monkeypatch, allowance):
    from powercontext.builtin.artifacts.memory import EmbeddingProfile
    from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryProbe
    from powercontext.builtin.persistence import topic_memory_budget

    async def scenario():
        manager, profile, _, topics = await _repositories()
        calls = []
        try:
            sources, assignment = await _capture(profile)
            assignment = replace(assignment, source_through=2, wave_target=2)
            monkeypatch.setattr(topic_memory_budget, "MAX_TOPIC_MEMORY_WORK_REQUESTS", allowance)
            probes = (
                TopicMemoryProbe(query="first probe", evidence_ids=("evidence-0001",)),
                TopicMemoryProbe(query="second probe", evidence_ids=("evidence-0002",)),
                TopicMemoryProbe(query="first probe", evidence_ids=("evidence-0002",)),
            )

            class CancelledEmbedding:
                profile = EmbeddingProfile(profile_id="test", model="test", dimension=2)

                async def embed(self, texts, /):
                    pytest.fail("history must use query embeddings")

                async def embed_query(self, texts, /):
                    calls.append((texts, await _row(profile)))
                    raise asyncio.CancelledError

            stages = _stages(probe=TopicMemoryProbeOutput(probes=probes), global_output=None)
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                embedding_model=CancelledEmbedding(),
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            if allowance == 4:
                with pytest.raises(TopicMemoryGenerationError, match="window_provider_budget_exceeded"):
                    await processor.process(assignment)
                assert calls == []
                assert (await _row(profile))["requests"] == 2
            else:
                with pytest.raises(asyncio.CancelledError):
                    await processor.process(assignment)
                [(texts, reserved)] = calls
                assert texts == ("first probe", "second probe")
                assert reserved["requests"] == 5
                assert reserved["tokens"] == 250_000 + sum(stages.estimator.estimate(probe.query) for probe in probes)
                assert await _row(profile) == reserved
            await _assert_unpublished(profile, topics)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def _allowance(profile, *, through=1, claim="worker-a"):
    return TopicMemoryWorkBudget(
        profile.database,
        scope_id="scope-a",
        binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
        source_after=0,
        source_through=through,
        cursor_generation=None,
        claim_token=claim,
    )


async def _interrupt(connection, allowance, stage="global"):
    await record_topic_memory_interruption(
        connection,
        allowance.scope_id,
        allowance.binding_name,
        claim_token=allowance.claim_token,
        attempt_id=allowance.attempt_id,
        stage=stage,
    )


def test_topic_interruption_preserves_costs_and_is_fenced_by_attempt_claim_and_actual_window():
    async def scenario():
        manager, profile, _, _ = await _repositories()
        try:
            await _capture(profile)
            old = _allowance(profile, through=2)
            await old.reserve(requests=1, tokens=10)
            async with profile.database.transaction() as connection:
                await _interrupt(connection, old)
            current = _allowance(profile)
            async with profile.database.transaction() as connection:
                assert await current.inspect_window(connection) is None
            await current.reserve(requests=2, tokens=20)
            async with profile.database.transaction() as connection:
                # A late report for an earlier attempt under this claim cannot settle its successor.
                await _interrupt(connection, old)
            active = await _row(profile)
            assert active["attempts"] == 1 and active["finished_at"] is None
            assert active["source_through"] == 2 and active["attempt_source_through"] == 1
            async with profile.database.transaction() as connection:
                await _interrupt(connection, current)
                await _interrupt(connection, current, "planner")
                await ArtifactProcessingIntentRepository().release(
                    connection, current.scope_id, current.binding_name, current.claim_token
                )
            async with profile.database.transaction() as connection:
                status = await read_topic_memory_processing_status(connection, current.scope_id, current.binding_name)
                assert status["state"] == "pending" and status["budget"]["attempts"] == 0
                assert status["budget"]["requests"] == 3 and status["budget"]["tokens"] == 30
                assert await _allowance(profile, through=2).inspect_window(connection) is None
                assert await _allowance(profile).inspect_window(connection) == "global"
                await hold_claim(connection, current.scope_id, current.binding_name, "worker-b")
            with pytest.raises(ArtifactProcessingClaimLostError):
                async with profile.database.transaction() as connection:
                    await _interrupt(connection, current)
            await _allowance(profile, claim="worker-b").reserve(requests=1, tokens=10)
            row = await _row(profile)
            assert row["attempts"] == 1 and row["requests"] == 4 and row["tokens"] == 40
            assert row["last_error_code"] is None and row["attempt_id"] != current.attempt_id
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@asynccontextmanager
async def _worker_channel(control):
    parent, child = socket.socketpair()
    with parent, child, bind_child(child):
        parent.setblocking(False)
        reader = asyncio.create_task(_read_worker_result(parent, control))
        try:
            yield
        finally:
            reader.cancel()
            with suppress(asyncio.CancelledError):
                await reader


@pytest.mark.parametrize("cluster", [False, True], ids=["node", "cluster"])
@pytest.mark.parametrize("fails", [False, True], ids=["recovered", "still-down"])
def test_parallel_probes_share_the_last_attempt_and_let_one_recovery_trial_finish(tmp_path, cluster, fails):
    exc = pytest.importorskip("pydantic_ai.exceptions")

    async def scenario():
        manager, profile, _, topics = await _repositories(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'trial.db'}")
        )
        try:
            sources, assignment = await _capture(profile, metadata={"text": "界" * 3500})
            for _ in range(2):
                prior = _allowance(profile)
                await prior.reserve(requests=1, tokens=500)
                await prior.record_failure("prior_business")
            db = profile.database
            db.processing_recovery = control = _controller(db)
            target = control.targets["generation"]
            key = target.key
            assert key is not None
            if cluster:
                async with db.transaction() as connection:
                    await report(connection, key, identity="absent", result=DependencyFailureKind.SHARED)
                await control.prime()
                await _expire(db, key)
                await control.refresh()
            else:
                async with processing_calls(db):
                    for _ in range(3):
                        with pytest.raises(DependencyInterrupted):
                            async with model_call("generation"):
                                raise exc.ModelHTTPError(503, "fixture")
                target.model.until = 0

            class Probe(_FastProbe):
                async def generate(self, value, /):
                    async with model_call("generation"):
                        result = await super().generate(value)
                        if self.calls == 1:
                            row = await _row(profile)
                            assert row["attempts"] == 3 and row["requests"] == 4
                            if fails:
                                raise exc.ModelHTTPError(503, "fixture")
                        return result

            probe = Probe()
            processor = _processor(profile, sources, topics, probe, limit=1000, concurrency=2)
            async with _worker_channel(control):
                if fails:
                    with pytest.raises(DependencyInterrupted) as interrupted:
                        await processor.process(assignment)
                    assert interrupted.value.reason is DependencyFailureKind.SERVER_ERROR and probe.calls == 1
                    # Cancelling the sibling must not lose the stage report on the shared socket.
                    assert target.stages["probe"].count == 1
                    assert target.stages["probe"].kind is DependencyFailureKind.SERVER_ERROR
                    assert interrupted.value.attempt_id is not None
                    allowance = _allowance(profile)
                    allowance.attempt_id = interrupted.value.attempt_id
                    async with db.transaction() as connection:
                        await _interrupt(connection, allowance, "probe")
                    row = await _row(profile)
                    assert spent_attempts(row) == 2 and row["requests"] == 4 and row["tokens"] == 3500
                    await _assert_unpublished(profile, topics)
                else:
                    assert (await processor.process(assignment)).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
                    assert probe.calls > 1 and (await _cursor(profile)).cursor.sequence == 1
            if cluster:
                async with db.transaction() as connection:
                    rows, _ = await read_states(connection, (key,))
                assert rows[key].state.phase == ("cooldown" if fails else "healthy")
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_topic_trial_race_rolls_back_first_charge_but_oversize_charge_commits_block_before_trial():
    async def scenario():
        manager, profile, _, _ = await _repositories()
        try:
            await _capture(profile)

            async def unavailable(_connection):
                raise DependencyInterrupted(AdmissionDenial.PAUSED)

            with pytest.raises(DependencyInterrupted):
                await _allowance(profile).reserve(requests=1, tokens=10, authorize=unavailable)
            assert await _row(profile) is None
            earlier = _allowance(profile)
            await earlier.reserve(requests=510, tokens=1000)
            async with profile.database.transaction() as connection:
                await _interrupt(connection, earlier)
            before = await _row(profile)
            with pytest.raises(DependencyInterrupted):
                await _allowance(profile).reserve(requests=2, tokens=10, authorize=unavailable)
            assert await _row(profile) == before
            with pytest.raises(TopicMemoryGenerationError, match="window_provider_budget_exceeded"):
                await _allowance(profile).reserve(requests=3, tokens=10, authorize=unavailable)
            row = await _row(profile)
            assert row["failure_code"] == "window_provider_budget_exceeded"
            assert row["requests"] == 510 and row["tokens"] == 1000
            with pytest.raises(TopicMemoryGenerationError, match="window_provider_budget_exceeded"):
                await _allowance(profile).begin()
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("empty", [True, False])
def test_paused_model_does_not_block_empty_projection_or_hide_a_local_rejection(empty):
    class Paused:
        async def request(self, op, **data):
            raise DependencyInterrupted(AdmissionDenial.PAUSED)

    async def scenario():
        manager, profile, _, topics = await _repositories()
        try:
            source = (
                ContentSource(
                    name="lineage",
                    materialization=SourceMaterialization.CAPTURED,
                    content="lineage only",
                    internal=ContentSourceInternal(
                        role="lineage_only",
                        operation="artifact_create",
                        target=ContentSourceTarget(
                            scope_id="scope-a", family="profile", artifact_id="profile", revision=1
                        ),
                    ),
                )
                if empty
                else ContentCapture(source_id="oversized", content="x" * (MAX_TOPIC_MEMORY_SOURCE_CHARACTERS + 1))
            )
            sources, assignment = await _capture_all(profile, [source])
            fake = _FastProbe()
            processor = _processor(profile, sources, topics, fake)
            async with processing_calls(SimpleNamespace(processing_recovery=Paused())):
                if empty:
                    await processor.process(assignment)
                    assert (await _cursor(profile)).cursor.sequence == 1
                    assert await _row(profile) is None
                else:
                    with pytest.raises(TopicMemoryGenerationError, match="source_complexity_limit"):
                        await processor.process(assignment)
                    row = await _row(profile)
                    assert row["failure_code"] == "source_complexity_limit"
                    assert row["attempts"] == 1 and row["requests"] == 0
            assert fake.calls == 0
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())

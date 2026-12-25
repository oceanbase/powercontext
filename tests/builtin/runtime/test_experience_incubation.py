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

import pytest

from powercontext.builtin.artifacts.experience import ExperienceCandidateInput, ExperienceContent
from powercontext.builtin.artifacts.experience.incubation import MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS
from powercontext.builtin.inference import InferenceTimeoutError, InferenceUnavailableError
from powercontext.builtin.inference.budget import hard_limit_decision
from powercontext.builtin.inference.errors import InferenceBudgetExceededError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    BuiltinConfigurationError,
    BuiltinRuntime,
    CaptureSource,
    GetExperienceRequest,
    ListCandidatesRequest,
    RuntimeConfig,
    open_builtin_runtime,
)
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import ContentSource
from powercontext.sources import Source, SourceRef


class _TaskOutcomePipeline:
    def __init__(self, *, fail_once: bool = False) -> None:
        self._fail_once = fail_once
        self.calls: list[tuple[Source, ...]] = []

    async def incubate(self, sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
        self.calls.append(sources)
        if self._fail_once:
            self._fail_once = False
            raise InferenceUnavailableError("experience-incubate")
        task_outcomes = tuple(
            source
            for source in sources
            if isinstance(source, ContentSource) and source.metadata.get("kind") == "task-outcome"
        )
        return tuple(
            ExperienceCandidateInput(
                proposal=ExperienceContent(
                    situation="A strict configuration fixture failed.",
                    action="Set the configuration mode to strict.",
                    outcome=source.content,
                    lesson="Run the strict fixture after configuration changes.",
                ),
                sources=(SourceRef(source_type="content", source_id=source.name),),
            )
            for source in task_outcomes
        )


async def _create_scope(runtime: BuiltinRuntime, idempotency_key: str) -> str:
    assert runtime.scopes is not None
    scope = await runtime.scopes.create(
        ScopeDraft(title="Experience Test", summary="Experience incubation test", idempotency_key=idempotency_key)
    )
    return scope.scope_id


def test_incubation_uses_an_independent_cursor_and_keeps_candidates_gated() -> None:
    async def scenario() -> None:
        pipeline = _TaskOutcomePipeline()
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_pipeline=pipeline,
        ) as runtime:
            scope = await _create_scope(runtime, "scheduled-experience")
            await runtime.sources.for_scope(scope).capture(
                CaptureSource(
                    source_id="prompt",
                    content="Please fix the configuration.",
                    metadata={"kind": "prompt"},
                )
            )
            outcome = await runtime.sources.for_scope(scope).capture(
                CaptureSource(
                    source_id="task-1",
                    content="python test_config.py passed",
                    metadata={"kind": "task-outcome"},
                )
            )

            ordinary = await runtime.experience.for_scope(scope).incubate(limit=1)
            assert runtime.atomic_memory is not None
            memory_cursor = await runtime.atomic_memory.for_scope(scope).cursor()
            incubated = await runtime.experience.for_scope(scope).incubate(limit=1)
            replay = await runtime.experience.for_scope(scope).incubate(limit=1)
            inbox = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))

            assert ordinary.candidate_count == 0
            assert ordinary.current_cursor == 1
            assert memory_cursor.sequence == 0
            assert incubated.previous_cursor == 1
            assert incubated.current_cursor == outcome.sequence
            assert incubated.candidate_count == 1
            assert replay.processed is False
            assert len(inbox.candidates) == 1
            candidate = inbox.candidates[0]
            assert incubated.candidate_ids == (candidate.candidate_id,)
            assert ordinary.candidate_ids == ()
            assert replay.candidate_ids == ()
            assert candidate.sources == (outcome.source_ref,)
            assert candidate.result_artifact is None

            approved = await runtime.review.for_scope(scope).approve(
                ApproveCandidateRequest(
                    candidate_id=candidate.candidate_id,
                    expected_version=candidate.version,
                )
            )
            assert approved.result_artifact is not None
            experience = await runtime.experience.for_scope(scope).get(
                GetExperienceRequest(artifact=approved.result_artifact)
            )
            assert experience.lineage.sources == (outcome.source_ref,)

    asyncio.run(scenario())


def test_incubation_commits_multiple_candidates_from_one_generation_call() -> None:
    async def scenario() -> None:
        pipeline = _TaskOutcomePipeline()
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_pipeline=pipeline,
        ) as runtime:
            scope = await _create_scope(runtime, "multi-output-experience")
            first = await runtime.sources.for_scope(scope).capture(
                CaptureSource(
                    source_id="task-1",
                    content="python test_config.py passed",
                    metadata={"kind": "task-outcome"},
                )
            )
            second = await runtime.sources.for_scope(scope).capture(
                CaptureSource(
                    source_id="task-2",
                    content="python test_upgrade.py passed",
                    metadata={"kind": "task-outcome"},
                )
            )

            incubated = await runtime.experience.for_scope(scope).incubate()
            inbox = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))

            assert len(pipeline.calls) == 1
            assert tuple(source.name for source in pipeline.calls[0] if isinstance(source, ContentSource)) == (
                "task-1",
                "task-2",
            )
            assert (incubated.previous_cursor, incubated.current_cursor) == (0, second.sequence)
            assert incubated.source_count == incubated.candidate_count == 2
            assert set(incubated.candidate_ids) == {candidate.candidate_id for candidate in inbox.candidates}
            assert all(candidate.status == "pending" for candidate in inbox.candidates)
            assert {
                (candidate.sources[0].source_type, candidate.sources[0].source_id) for candidate in inbox.candidates
            } == {
                (first.source_ref.source_type, first.source_ref.source_id),
                (second.source_ref.source_type, second.source_ref.source_id),
            }

    asyncio.run(scenario())


def test_incubation_retries_the_same_window_after_generation_failure() -> None:
    async def scenario() -> None:
        pipeline = _TaskOutcomePipeline(fail_once=True)
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_pipeline=pipeline,
        ) as runtime:
            scope = await _create_scope(runtime, "retry-experience")
            await runtime.sources.for_scope(scope).capture(
                CaptureSource(
                    source_id="task-1",
                    content="python test_config.py passed",
                    metadata={"kind": "task-outcome"},
                )
            )

            with pytest.raises(InferenceUnavailableError):
                await runtime.experience.for_scope(scope).incubate()
            retried = await runtime.experience.for_scope(scope).incubate()
            inbox = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))

            assert retried.previous_cursor == 0
            assert retried.current_cursor == 1
            assert retried.candidate_count == 1
            assert len(pipeline.calls) == 2
            assert len(inbox.candidates) == 1

    asyncio.run(scenario())


def test_incubation_uses_the_fixed_source_window_budget() -> None:
    async def scenario() -> None:
        pipeline = _TaskOutcomePipeline()
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_pipeline=pipeline,
        ) as runtime:
            scope = await _create_scope(runtime, "bounded-experience")
            for index in range(33):
                await runtime.sources.for_scope(scope).capture(
                    CaptureSource(
                        source_id=f"prompt-{index}",
                        content="An ordinary prompt.",
                        metadata={"kind": "prompt"},
                    )
                )

            first = await runtime.experience.for_scope(scope).incubate()
            second = await runtime.experience.for_scope(scope).incubate()

            assert first.source_count == 32
            assert first.current_cursor == 32
            assert second.source_count == 1
            assert second.current_cursor == 33

    asyncio.run(scenario())


def test_incubation_skips_lineage_only_sources_but_advances_the_full_window() -> None:
    async def scenario() -> None:
        pipeline = _TaskOutcomePipeline()
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_pipeline=pipeline,
        ) as runtime:
            scope = await _create_scope(runtime, "lineage-only")
            created = await runtime.records.for_scope(scope).create_artifact(
                "atomic-memory",
                ArtifactWrite(content={"kind": "working_note", "text": "Do not incubate direct writes"}),
            )
            result = await runtime.experience.for_scope(scope).incubate()

            assert created.revision == 1
            assert result.current_cursor == 1
            assert result.source_count == 0
            assert result.candidate_count == 0
            assert pipeline.calls == []

    asyncio.run(scenario())


def test_scheduled_incubation_requires_a_configured_pipeline(tmp_path) -> None:
    async def scenario() -> None:
        with pytest.raises(BuiltinConfigurationError, match="Experience incubation"):
            async with open_builtin_runtime(
                BuiltinConfig(
                    database=SQLiteConfig(),
                    runtime=RuntimeConfig(experience_schedule_seconds=60),
                ),
            ):
                pass

    asyncio.run(scenario())


class _BudgetRejectingPipeline(_TaskOutcomePipeline):
    """Rejects the window once with a budget decision, then behaves normally."""

    def __init__(self) -> None:
        super().__init__()
        self._rejected = False

    async def incubate(self, sources, /):
        if not self._rejected:
            self._rejected = True
            self.calls.append(sources)
            raise InferenceBudgetExceededError(
                hard_limit_decision(
                    operation="experience.incubate",
                    dimension="input_bytes",
                    estimated_value=MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS + 1,
                    limit_value=MAX_EXPERIENCE_INCUBATION_SOURCE_CHARS,
                    unit="characters",
                )
            )
        return await super().incubate(sources)


def test_incubation_budget_rejection_does_not_advance_the_cursor() -> None:
    async def scenario() -> None:
        pipeline = _BudgetRejectingPipeline()
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()),
            experience_pipeline=pipeline,
        ) as runtime:
            scope = await _create_scope(runtime, "budget-experience")
            await runtime.sources.for_scope(scope).capture(
                CaptureSource(
                    source_id="task-1",
                    content="python test_config.py passed",
                    metadata={"kind": "task-outcome"},
                )
            )

            with pytest.raises(InferenceBudgetExceededError):
                await runtime.experience.for_scope(scope).incubate()
            empty = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))
            assert not empty.candidates

            retried = await runtime.experience.for_scope(scope).incubate()
            inbox = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))

            assert retried.previous_cursor == 0
            assert retried.current_cursor == 1
            assert retried.candidate_count == 1
            assert len(inbox.candidates) == 1
            assert [tuple(s.name for s in call) for call in pipeline.calls] == [("task-1",), ("task-1",)]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("dimension", "requests_sent", "phase", "reducible"),
    [
        ("input_tokens", 0, "selection", True),
        ("context_tokens", 0, "initial_dispatch", True),
        ("input_tokens", 1, "initial_dispatch", False),
        ("input_tokens", 0, "retry_dispatch", False),
        ("output_tokens", 0, "selection", False),
    ],
)
def test_only_presend_input_rejections_can_reduce_an_experience_window(
    dimension, requests_sent, phase, reducible
) -> None:
    class Pipeline(_TaskOutcomePipeline):
        async def incubate(self, sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
            if len(sources) > 1:
                decision = hard_limit_decision(
                    operation="experience.incubate",
                    dimension=dimension,
                    estimated_value=11,
                    limit_value=10,
                    unit="tokens",
                )
                error = InferenceBudgetExceededError(decision.model_copy(update={"phase": phase}))
                error.requests_sent = requests_sent
                raise error
            return await super().incubate(sources)

    async def scenario() -> None:
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), experience_pipeline=Pipeline()
        ) as runtime:
            scope = await _create_scope(runtime, "prefix-admission")
            sources = runtime.sources.for_scope(scope)
            await sources.capture(CaptureSource(source_id="first", content="One", metadata={"kind": "task-outcome"}))
            await runtime.records.for_scope(scope).create_artifact(
                "atomic-memory",
                ArtifactWrite(content={"kind": "working_note", "text": "Only lineage"}),
            )
            await sources.capture(CaptureSource(source_id="second", content="Two", metadata={"kind": "task-outcome"}))
            consumer = runtime.experience.for_scope(scope)
            if not reducible:
                with pytest.raises(InferenceBudgetExceededError):
                    await consumer.incubate()
                assert (await consumer.incubate(limit=1)).previous_cursor == 0
                return
            first = await consumer.incubate()
            second = await consumer.incubate()
            assert (first.previous_cursor, first.current_cursor, first.high_watermark) == (0, 2, 3)
            assert (second.previous_cursor, second.current_cursor) == (2, 3)
            assert first.source_count == second.source_count == 1
            assert not (await consumer.incubate()).processed
            inbox = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))
            assert sorted(item.sources[0].source_id for item in inbox.candidates) == ["first", "second"]

    asyncio.run(scenario())


def test_incubation_reselection_does_not_renew_the_deadline() -> None:
    class SlowPipeline(_TaskOutcomePipeline):
        timeout_seconds = 0.1

        async def incubate(self, sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
            await asyncio.sleep(0.07)
            if len(sources) > 1:
                raise InferenceBudgetExceededError(
                    hard_limit_decision(
                        operation="experience.incubate",
                        dimension="input_tokens",
                        estimated_value=11,
                        limit_value=10,
                        unit="tokens",
                    )
                )
            return await super().incubate(sources)

    async def scenario() -> None:
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), experience_pipeline=SlowPipeline()
        ) as runtime:
            scope = await _create_scope(runtime, "incubation-timeout")
            await runtime.sources.for_scope(scope).capture_many(
                tuple(
                    CaptureSource(source_id=f"task-{index}", content="Result", metadata={"kind": "task-outcome"})
                    for index in range(2)
                )
            )
            with pytest.raises(InferenceTimeoutError):
                await runtime.experience.for_scope(scope).incubate()
            inbox = await runtime.review.for_scope(scope).list(ListCandidatesRequest(family="experience"))
            assert not inbox.candidates

    asyncio.run(scenario())

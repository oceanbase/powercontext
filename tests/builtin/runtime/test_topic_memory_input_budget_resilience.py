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

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING, TopicMemoryContent
from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryEvidence,
    TopicMemoryEvolveInput,
    TopicMemoryEvolveOutput,
    TopicMemoryGlobalInput,
    TopicMemoryGlobalOutput,
    TopicMemoryPlanItem,
    TopicMemoryPlannerOutput,
    TopicMemoryProbe,
    TopicMemoryProbeInput,
    TopicMemoryProbeOutput,
    TopicMemoryProposal,
    TopicMemoryReconcileOutput,
    TopicMemoryTemporaryInput,
    TopicMemoryTemporaryOutput,
)
from powercontext.builtin.inference import GenerationResult, character_token_estimator
from powercontext.builtin.inference.budget import AdmissionDecision
from powercontext.builtin.inference.errors import InferenceBudgetExceededError
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.runtime.topic_memory_processing import (
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryStageSet,
    TopicMemoryWindowSelector,
)
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import NoteSource
from tests.builtin.runtime.test_topic_memory_processing import _assignment, _QueueGenerator, _repositories
from tests.processing_claims import hold_claim


def _budget_exceeded(operation: str, stage: str, *, correction: bool = False) -> InferenceBudgetExceededError:
    return InferenceBudgetExceededError(
        AdmissionDecision(
            allowed=False,
            operation=operation,
            stage=stage,
            dimension="input_tokens",
            estimated_value=108_803,
            limit_value=100_000,
            estimator_id="character:weighted",
            estimator_version="1",
            phase="retry_dispatch" if correction else "initial_dispatch",
        )
    )


def _content(title: str, detail: str) -> TopicMemoryContent:
    return TopicMemoryContent(title=title, summary=f"Summary: {title}", detail=detail)


def test_stage_set_fits_reserves_http_envelope_safety_margin() -> None:
    estimator = character_token_estimator()
    payload = TopicMemoryProbeInput(
        evidence=(
            TopicMemoryEvidence(
                evidence_id="evidence-0001",
                source_type="content",
                content="alpha beta gamma " * 200,
            ),
        )
    )
    raw_tokens = estimator.estimate(f"probe\n{payload.model_dump_json(exclude_none=False)}")
    # Limit is ~10% above raw tokens: fits without margin, rejected with 0.85 HTTP safety ratio.
    tight_limit = int(raw_tokens * 1.10)
    unmargined = TopicMemoryStageSet(
        probe=_QueueGenerator(),
        global_evolver=_QueueGenerator(),
        planner=_QueueGenerator(),
        evolver=_QueueGenerator(),
        temporary=_QueueGenerator(),
        reconciler=_QueueGenerator(),
        estimator=estimator,
        input_tokens_limit=tight_limit,
        http_envelope_safety_ratio=1.0,
    )
    margined = TopicMemoryStageSet(
        probe=_QueueGenerator(),
        global_evolver=_QueueGenerator(),
        planner=_QueueGenerator(),
        evolver=_QueueGenerator(),
        temporary=_QueueGenerator(),
        reconciler=_QueueGenerator(),
        estimator=estimator,
        input_tokens_limit=tight_limit,
        http_envelope_safety_ratio=0.85,
    )

    assert unmargined.fits(payload, "probe") is True
    assert margined.fits(payload, "probe") is False
    assert margined.fits(payload, "reconcile") is True


def test_window_selector_adaptively_caps_dual_oversized_sources() -> None:
    async def run() -> tuple[int, int]:
        manager, profile, sources, _ = await _repositories()
        scope_id = "scp_adaptive_window"
        # Two large sources (~2000 tokens + ~1100 tokens) + one small source under a 5000-token input limit.
        # Under 0.65 evidence_budget_ratio (~2760 tokens after HTTP envelope margin), source 1 stays as a
        # singleton window, and sources 2 + 3 fit together in the next window.
        large_a = "gw-turn-a " * 1_200
        large_b = "gw-turn-b " * 600
        small_c = "short follow-up note"
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    scope_id,
                    NoteSource(name="s-1", materialization=SourceMaterialization.CAPTURED, body=large_a),
                )
                await sources.add(
                    connection,
                    scope_id,
                    NoteSource(name="s-2", materialization=SourceMaterialization.CAPTURED, body=large_b),
                )
                await sources.add(
                    connection,
                    scope_id,
                    NoteSource(name="s-3", materialization=SourceMaterialization.CAPTURED, body=small_c),
                )

            selector = TopicMemoryWindowSelector(
                profile.database,
                sources,
                character_token_estimator(),
                context_window_tokens=10_000,
                input_tokens_limit=5_000,
                probe_fixed_prompt="probe",
                evidence_budget_ratio=0.65,
            )
            first_through = await selector.select(scope_id, 0, 3)
            second_through = await selector.select(scope_id, first_through, 3)
            return first_through, second_through
        finally:
            await manager.__aexit__(None, None, None)

    first_through, second_through = asyncio.run(run())
    assert first_through == 1
    assert second_through == 3


@pytest.mark.parametrize("retry_stage", [None, "global", "planner"])
def test_only_unsent_initial_budget_rejections_allow_fallback(retry_stage: str | None) -> None:
    class _Planner:
        async def generate(self, value: object, /) -> GenerationResult[TopicMemoryPlannerOutput]:
            if retry_stage == "planner":
                error = _budget_exceeded("topic_planner", "planner", correction=True)
                error.requests_sent = 1
                raise error
            return GenerationResult(
                output=TopicMemoryPlannerOutput(items=(TopicMemoryPlanItem(probe_ids=("probe-0001",)),))
            )

    class _BudgetOverflowGlobal:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, value: TopicMemoryGlobalInput, /) -> GenerationResult[TopicMemoryGlobalOutput]:
            self.calls += 1
            error = _budget_exceeded("topic_global", "global")
            error.requests_sent = int(retry_stage == "global")
            raise error

    async def run() -> tuple[int, int]:
        manager, profile, sources, topics = await _repositories()
        scope_id = "scope-a"
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    scope_id,
                    NoteSource(
                        name="s-1",
                        materialization=SourceMaterialization.CAPTURED,
                        body="Topic memory fallback observation",
                    ),
                )

            global_stage = _BudgetOverflowGlobal()
            probe_out = TopicMemoryProbeOutput(
                probes=(TopicMemoryProbe(query="fallback observation", evidence_ids=("evidence-0001",)),)
            )
            evolve_out = TopicMemoryEvolveOutput(
                proposal=TopicMemoryProposal(
                    content=_content("Fallback Topic", "Recovered via _plan after global budget overflow"),
                    evidence_ids=("evidence-0001",),
                )
            )
            stages = TopicMemoryStageSet(
                probe=_QueueGenerator(probe_out),
                global_evolver=global_stage,  # type: ignore[arg-type]
                planner=_Planner(),
                evolver=_QueueGenerator(evolve_out),
                temporary=_QueueGenerator(),
                reconciler=_QueueGenerator(TopicMemoryReconcileOutput()),
                estimator=character_token_estimator(),
                input_tokens_limit=100_000,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            assignment = _assignment(through=1)
            async with profile.database.transaction() as connection:
                await hold_claim(
                    connection,
                    scope_id,
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                    assignment.worker_id,
                )
            if retry_stage:
                with pytest.raises(InferenceBudgetExceededError) as rejected:
                    await processor.process(assignment)
                assert rejected.value.decision.stage == retry_stage
                async with profile.database.transaction() as connection:
                    cursor = await SourceCursorRepository().load(
                        connection, scope_id, TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                    )
                assert cursor is None or cursor.cursor.sequence == 0
                return global_stage.calls, 0
            await processor.process(assignment)

            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, scope_id, TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert cursor is not None
            return global_stage.calls, cursor.cursor.sequence
        finally:
            await manager.__aexit__(None, None, None)

    global_calls, cursor_pos = asyncio.run(run())
    assert global_calls == 1
    assert cursor_pos == (0 if retry_stage else 1)


class _AdaptiveBisectStages:
    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        self.probe_lengths: list[int] = []
        self.temp_lengths: list[int] = []

    async def generate(self, value, /):
        if isinstance(value, TopicMemoryProbeInput):
            content_len = sum(len(item.content) for item in value.evidence)
            self.probe_lengths.append(content_len)
            if content_len > self.max_chars:
                raise _budget_exceeded("topic_probe", "probe")
            return GenerationResult(
                output=TopicMemoryProbeOutput(
                    probes=(
                        TopicMemoryProbe(
                            query=f"chunk-{value.evidence[0].metadata.get('fragment_start', 0)}",
                            evidence_ids=("evidence-0001",),
                        ),
                    )
                )
            )
        if isinstance(value, TopicMemoryGlobalInput):
            error = _budget_exceeded("topic_global", "global")
            raise error
        if isinstance(value, TopicMemoryTemporaryInput):
            content_len = sum(len(item.content) for item in value.evidence)
            self.temp_lengths.append(content_len)
            if content_len > self.max_chars:
                raise _budget_exceeded("topic_temporary", "temporary")
            return GenerationResult(
                output=TopicMemoryTemporaryOutput(
                    proposals=(
                        TopicMemoryProposal(
                            content=_content(
                                "Bisected Topic",
                                f"part-{value.evidence[0].metadata.get('fragment_start', 0)}",
                            ),
                            evidence_ids=("evidence-0001",),
                        ),
                    )
                )
            )
        if isinstance(value, TopicMemoryEvolveInput):
            if value.evidence:
                raise _budget_exceeded("topic_evolver", "evolve")
            details = "; ".join(item.content.detail for item in value.temporary)
            return GenerationResult(
                output=TopicMemoryEvolveOutput(
                    proposal=TopicMemoryProposal(
                        content=_content("Bisected Topic", details),
                        evidence_ids=("evidence-0001",),
                    )
                )
            )
        raise AssertionError(f"unexpected stage input: {type(value).__name__}")  # noqa: TRY003


def test_single_oversized_source_bisects_on_probe_and_temporary_budget_exceeded() -> None:

    async def run() -> tuple[list[int], list[int], int]:
        manager, profile, sources, topics = await _repositories()
        scope_id = "scope-a"
        oversized = "A" * 1_600
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    scope_id,
                    NoteSource(
                        name="s-1",
                        materialization=SourceMaterialization.CAPTURED,
                        body=oversized,
                    ),
                )

            adaptive = _AdaptiveBisectStages(max_chars=900)
            stages = TopicMemoryStageSet(
                probe=adaptive,  # type: ignore[arg-type]
                global_evolver=adaptive,  # type: ignore[arg-type]
                planner=_QueueGenerator(
                    TopicMemoryPlannerOutput(items=(TopicMemoryPlanItem(probe_ids=("probe-0001", "probe-0002")),))
                ),
                evolver=adaptive,  # type: ignore[arg-type]
                temporary=adaptive,  # type: ignore[arg-type]
                reconciler=_QueueGenerator(TopicMemoryReconcileOutput()),
                estimator=character_token_estimator(),
                input_tokens_limit=100_000,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            assignment = _assignment(through=1)
            async with profile.database.transaction() as connection:
                await hold_claim(
                    connection,
                    scope_id,
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                    assignment.worker_id,
                )
            await processor.process(assignment)

            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, scope_id, TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert cursor is not None
            return adaptive.probe_lengths, adaptive.temp_lengths, cursor.cursor.sequence
        finally:
            await manager.__aexit__(None, None, None)

    probe_lengths, temp_lengths, cursor_pos = asyncio.run(run())
    assert cursor_pos == 1
    assert any(length > 900 for length in probe_lengths)
    assert any(length <= 900 for length in probe_lengths)
    assert any(length > 900 for length in temp_lengths)
    assert any(length <= 900 for length in temp_lengths)


@pytest.mark.parametrize("size", [1_200_000, 1_300_000])
def test_json_lines_with_separate_work_items_fit_the_window_budget(size: int) -> None:
    class Provider(_AdaptiveBisectStages):
        async def generate(self, value, /):
            if isinstance(value, TopicMemoryProbeInput):
                if value.evidence[0].metadata.get("fragment_start", 0):
                    return GenerationResult(output=TopicMemoryProbeOutput())
                return GenerationResult(
                    output=TopicMemoryProbeOutput(
                        probes=tuple(
                            TopicMemoryProbe(query=f"event {i}", evidence_ids=("evidence-0001",)) for i in range(11)
                        )
                    )
                )
            if isinstance(value, TopicMemoryEvolveInput):
                return GenerationResult(output=TopicMemoryEvolveOutput())
            return await super().generate(value)

    async def run():
        manager, profile, sources, topics = await _repositories()
        try:
            line = '{"event":"capture"}\n'
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="log",
                        materialization=SourceMaterialization.CAPTURED,
                        body=line * (size // len(line)),
                    ),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            provider = Provider(max_chars=85_000)
            planner = _QueueGenerator(
                TopicMemoryPlannerOutput(
                    items=tuple(TopicMemoryPlanItem(probe_ids=(f"probe-{i:04d}",)) for i in range(1, 12))
                )
            )
            stages = TopicMemoryStageSet(
                probe=provider,
                global_evolver=provider,
                planner=planner,
                temporary=provider,
                evolver=provider,
                reconciler=_QueueGenerator(),
                estimator=character_token_estimator(),
                input_tokens_limit=100_000,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            await processor.process(_assignment(through=1))
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert cursor is not None and cursor.cursor.sequence == 1
            assert sum(n for n in provider.temp_lengths if n <= provider.max_chars) == size * 11
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(run())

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
from datetime import UTC, datetime, timedelta

import pytest

from powercontext.builtin.inference import character_token_estimator
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerHandle,
    _schedule_deadline,
)
from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.builtin.runtime.topic_memory_processing import (
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryStageSet,
    TopicMemoryWindowSelector,
)
from powercontext.builtin.runtime.topic_memory_scope import TopicMemoryScopeProcessor
from tests.builtin.runtime.test_topic_memory_processing import _repositories
from tests.builtin.runtime.test_topic_memory_scope import _assignment, _capture, _Probe


class _DummyLauncher:
    async def start(self, assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerHandle:
        raise NotImplementedError


def _binding(*, interval_s: float = 60.0, catchup_s: float | None = 1.0) -> ArtifactProcessingBinding:
    return ArtifactProcessingBinding(
        binding_name="topic-memory-source-window",
        artifact_family="topic-memory",
        launcher=_DummyLauncher(),
        automatic_processing_interval=timedelta(seconds=interval_s),
        catchup_interval=None if catchup_s is None else timedelta(seconds=catchup_s),
    )


def test_schedule_deadline_uses_catchup_interval_when_active_and_reverts_when_idle() -> None:
    binding = _binding(interval_s=60.0, catchup_s=1.0)
    checkpoint = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)

    # Without catchup, 2s after checkpoint is not due (next_time = +60s).
    due, next_time = _schedule_deadline(binding, checkpoint, checkpoint + timedelta(seconds=2), catchup=False)
    assert due is None
    assert next_time == checkpoint + timedelta(seconds=60)

    # With catchup active, 0.5s after checkpoint is not due yet, next_time = +1s.
    due, next_time = _schedule_deadline(binding, checkpoint, checkpoint + timedelta(milliseconds=500), catchup=True)
    assert due is None
    assert next_time == checkpoint + timedelta(seconds=1)

    # With catchup active, 1.5s after checkpoint is immediately due.
    now = checkpoint + timedelta(milliseconds=1500)
    due, next_time = _schedule_deadline(binding, checkpoint, now, catchup=True)
    assert due == now
    assert next_time == checkpoint + timedelta(seconds=1)


def test_schedule_deadline_never_lengthens_interval_and_rejects_non_positive_catchup() -> None:
    binding = _binding(interval_s=5.0, catchup_s=10.0)
    checkpoint = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    due, next_time = _schedule_deadline(binding, checkpoint, checkpoint + timedelta(seconds=2), catchup=True)
    assert due is None
    assert next_time == checkpoint + timedelta(seconds=5)

    with pytest.raises(ValueError, match="catchup interval must be positive"):
        _binding(interval_s=60.0, catchup_s=0.0)


def test_runtime_config_adaptive_catchup_defaults_and_overrides() -> None:
    default = RuntimeConfig()
    assert default.adaptive_catchup_enabled is False
    assert default.catchup_interval_seconds == 1.0
    assert default.topic_memory_max_window_limit == 25

    custom = RuntimeConfig(
        adaptive_catchup_enabled=True,
        catchup_interval_seconds=2.5,
        topic_memory_max_window_limit=30,
    )
    assert custom.adaptive_catchup_enabled is True
    assert custom.catchup_interval_seconds == 2.5
    assert custom.topic_memory_max_window_limit == 30


@pytest.mark.parametrize(("maximum", "expected"), [(None, 2), (1, 2), (3, 3), (10, 4)])
def test_window_scales_with_backlog(maximum: int | None, expected: int) -> None:
    async def scenario():
        manager, profile, sources, topics = await _repositories()
        try:
            for number in range(1, 5):
                await _capture(profile, sources, number, flush=number == 4)
            probe = _Probe()
            estimator = character_token_estimator()
            stages = TopicMemoryStageSet(
                probe=probe,
                global_evolver=probe,
                planner=probe,
                evolver=probe,
                temporary=probe,
                reconciler=probe,
                estimator=estimator,
                input_tokens_limit=100_000,
            )
            processor = TopicMemoryScopeProcessor(
                profile.database,
                TopicMemoryProcessor(
                    database=profile.database,
                    sources=sources,
                    topics=topics,
                    stages=stages,
                    publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                ),
                TopicMemoryWindowSelector(profile.database, sources, estimator, context_window_tokens=100_000),
                source_window_limit=2,
                max_window_limit=maximum,
            )
            await processor.process(await _assignment(profile))
            assert len(probe.inputs[0].evidence) == expected
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_retry_of_expanded_window_keeps_normal_limit_until_target_finishes() -> None:
    async def scenario():
        manager, profile, sources, topics = await _repositories()
        try:
            for number in range(1, 61):
                await _capture(profile, sources, number, flush=number == 60)

            async def reject_large_window(_count):
                if len(probe.inputs[-1].evidence) > 12:
                    raise TimeoutError

            probe = _Probe(reject_large_window)
            estimator = character_token_estimator()
            stages = TopicMemoryStageSet(
                probe=probe,
                global_evolver=probe,
                planner=probe,
                evolver=probe,
                temporary=probe,
                reconciler=probe,
                estimator=estimator,
                input_tokens_limit=100_000,
            )

            def worker():
                return TopicMemoryScopeProcessor(
                    profile.database,
                    TopicMemoryProcessor(
                        database=profile.database,
                        sources=sources,
                        topics=topics,
                        stages=stages,
                        publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                    ),
                    TopicMemoryWindowSelector(profile.database, sources, estimator, context_window_tokens=100_000),
                    source_window_limit=10,
                    max_window_limit=25,
                )

            assignment = await _assignment(profile)
            with pytest.raises(TimeoutError):
                await worker().process(assignment)
            await worker().process(assignment)
            assert [len(item.evidence) for item in probe.inputs] == [25, 10, 10, 10, 10, 10, 10]
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())

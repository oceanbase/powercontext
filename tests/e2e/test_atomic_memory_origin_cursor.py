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

"""Independent Atomic Memory windows within one receiving Scope."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    BuiltinConfig,
    CaptureSource,
    RuntimeConfig,
    StatisticsPeriod,
    open_builtin_contexts,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.processing_discovery import runnable_source_scopes
from powercontext.builtin.scope import ScopeDraft
from powercontext.server.mapping import flush_response
from tests.e2e.dream_support import atomic_memory_pipeline
from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor
from tests.e2e.test_source_sharing_processing import _scopes, _shared


class _RecordingExtractor(_RevisionExtractor):
    def __init__(self):
        self.windows = []
        self.fail = False

    async def generate(self, request, /):
        self.windows.append(tuple(item.journal_position for item in request.evidence))
        if self.fail:
            self.fail = False
            raise InvalidInferenceOutputError("atomic-memory-extraction", "unusable input")
        return await super().generate(request)


def _config(path, *, split=None):
    runtime = RuntimeConfig(atomic_memory_related_mode="fts")
    if split is not None:
        runtime = runtime.model_copy(update={"source_independent_cursors": split})
    return BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"),
        runtime=runtime,
    )


async def _deliver(runtime):
    group, user = await _scopes(runtime)
    other = await runtime.scopes.create(
        ScopeDraft(title="Second group", summary="Logistics", idempotency_key="second", processing_enabled=False)
    )
    await _shared(runtime, group, user, "a1", "Android rollout scheduled.")
    await _shared(runtime, other.scope_id, user, "b1", "iOS rollout scheduled.")
    await runtime.sources.for_scope(user).capture(
        CaptureSource(source_id="note", content="Pick up charger.", metadata={})
    )
    await _shared(runtime, group, user, "a2", "Android waiting for review.")
    await _shared(runtime, other.scope_id, user, "b2", "iOS rollout complete.")
    return group, other.scope_id, user


async def _check_counts(runtime, scope, processed, pending):
    stats = await runtime.statistics.for_scope(scope).overview(period=StatisticsPeriod.TODAY)
    assert stats.inventory.sources.memory_processed == processed
    assert stats.inventory.sources.memory_pending == pending


def test_origin_window_resume_and_drain_before_returning_to_mixed_windows(tmp_path):
    async def run():
        path = tmp_path / "cursor.db"
        extractor = _RecordingExtractor()
        pipeline = atomic_memory_pipeline(extractor)
        async with open_builtin_runtime(_config(path), candidate_pipeline=pipeline) as runtime:
            group, other, user = await _deliver(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            first = await memory.flush()
            assert (first.current_cursor, first.source_count, first.remaining_work) == (1, 2, True)
            assert (await memory.cursor()).model_dump() == {"sequence": 1}
            await _check_counts(runtime, user, 2, 3)
        async with open_builtin_runtime(_config(path, split=False), candidate_pipeline=pipeline) as runtime:
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            await _shared(runtime, group, user, "a3", "Android next delivery.")
            await _shared(runtime, other, user, "b3", "iOS release archived.")
            assert (await memory.flush()).current_cursor == 2
            third = await memory.flush()
            assert (third.current_cursor, third.source_count, third.remaining_work) == (5, 1, True)
            final = await memory.flush()
            assert (final.current_cursor, final.source_count, final.remaining_work) == (7, 2, False)
            assert not (await memory.flush()).processed
            assert extractor.windows == [(1, 4), (2, 5), (3,), (6, 7)]
            await _check_counts(runtime, user, 7, 0)
            assert len((await memory.list()).items) == 7

    asyncio.run(run())


def test_origin_failure_leaves_healthy_groups_runnable_and_retries_only_the_frozen_batch(tmp_path, monkeypatch):
    async def run():
        clock = AsyncMock(return_value=datetime.fromtimestamp(100, UTC))
        monkeypatch.setattr("powercontext.builtin.runtime.processing_schedule.database_utc_now", clock)
        path = tmp_path / "failure.db"
        extractor = _RecordingExtractor()
        pipeline = atomic_memory_pipeline(extractor)
        async with open_builtin_runtime(_config(path), candidate_pipeline=pipeline) as runtime:
            group, other, user = await _deliver(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            extractor.fail = True
            with pytest.raises(InvalidInferenceOutputError):
                await memory.flush()
            await _check_counts(runtime, user, 0, 5)
            second = await memory.flush()
            assert second.previous_cursor == second.current_cursor == 0
            assert second.processed and second.source_count == 2 and second.remaining_work
            assert flush_response(second).status.value == "processed"
            assert (await memory.flush()).processed
            await _shared(runtime, group, user, "late", "Android QA asked for more time.")
            await _shared(runtime, other, user, "late", "iOS test complete.")
            assert (await memory.flush()).source_count == 1
            assert extractor.windows == [(1, 4), (2, 5), (3,), (7,)]
            await _check_counts(runtime, user, 4, 3)
        async with (
            open_builtin_contexts(_config(path), candidate_pipeline=pipeline) as contexts,
            contexts.database.transaction() as connection,
        ):
            assert not await runnable_source_scopes(connection, (user,), binding="memory-source-window", enabled=True)
            clock.return_value = datetime.fromtimestamp(200, UTC)
            assert await runnable_source_scopes(connection, (user,), binding="memory-source-window", enabled=True) == {
                user
            }
        async with open_builtin_runtime(_config(path), candidate_pipeline=pipeline) as runtime:
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            retry = await memory.flush()
            assert (retry.current_cursor, retry.source_count) == (5, 2)
            tail = await memory.flush()
            assert (tail.current_cursor, tail.source_count, tail.remaining_work) == (7, 1, False)
            assert extractor.windows[-2:] == [(1, 4), (6,)]
            await _check_counts(runtime, user, 7, 0)
            assert len((await memory.list()).items) == 7

    asyncio.run(run())


def test_manual_flush_retries_the_earliest_failure_only_after_all_ready_work(tmp_path, monkeypatch):
    async def run():
        clock = AsyncMock(return_value=datetime.fromtimestamp(100, UTC))
        monkeypatch.setattr("powercontext.builtin.runtime.processing_schedule.database_utc_now", clock)
        extractor = _RecordingExtractor()
        async with open_builtin_runtime(
            _config(tmp_path / "early.db"), candidate_pipeline=atomic_memory_pipeline(extractor)
        ) as runtime:
            _, _, user = await _deliver(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            for instant in (100, 115):
                clock.return_value = datetime.fromtimestamp(instant, UTC)
                extractor.fail = True
                with pytest.raises(InvalidInferenceOutputError):
                    await memory.flush()
            assert (await memory.flush()).source_count == 1
            # The DB clock is still before both deadlines. One flush can retry only one group.
            assert (await memory.flush()).current_cursor == 1
            assert (await memory.flush()).current_cursor == 5
            assert extractor.windows == [(1, 4), (2, 5), (3,), (1, 4), (2, 5)]

    asyncio.run(run())


def test_purge_while_an_earlier_origin_waits_consumes_only_the_placeholder(tmp_path, monkeypatch):
    async def run():
        clock = AsyncMock(return_value=datetime.fromtimestamp(100, UTC))
        monkeypatch.setattr("powercontext.builtin.runtime.processing_schedule.database_utc_now", clock)
        extractor = _RecordingExtractor()
        extractor.fail = True
        config = _config(tmp_path / "purge.db")
        async with open_builtin_runtime(config, candidate_pipeline=atomic_memory_pipeline(extractor)) as runtime:
            _, other, user = await _deliver(runtime)
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            with pytest.raises(InvalidInferenceOutputError):
                await memory.flush()
            assert runtime.source_sharing is not None
            await runtime.source_sharing.purge(other, "content", "b1")
            await runtime.source_sharing.purge(other, "content", "b2")
            result = await memory.flush()
            assert result.current_cursor == result.previous_cursor == result.source_count == 0
            assert result.processed and result.remaining_work
            assert extractor.windows == [(1, 4)]
            await _check_counts(runtime, user, 2, 3)
            assert (await memory.flush()).source_count == 1
            clock.return_value = datetime.fromtimestamp(200, UTC)
            assert (await memory.flush()).current_cursor == 5
            assert len((await memory.list()).items) == 3

    asyncio.run(run())


def test_concurrent_workers_cannot_publish_the_same_group_while_prefix_is_stuck(tmp_path, monkeypatch):
    from tests.e2e.test_atomic_memory_flush_concurrency import _PausedExtractor

    async def run():
        clock = AsyncMock(return_value=datetime.fromtimestamp(100, UTC))
        monkeypatch.setattr("powercontext.builtin.runtime.processing_schedule.database_utc_now", clock)
        config = _config(tmp_path / "concurrent.db")
        extractor = _RecordingExtractor()
        extractor.fail = True
        other = _PausedExtractor()
        async with (
            open_builtin_runtime(config, candidate_pipeline=atomic_memory_pipeline(extractor)) as first,
            open_builtin_runtime(config, candidate_pipeline=atomic_memory_pipeline(other)) as second,
        ):
            assert first.atomic_memory is not None and second.atomic_memory is not None
            _, _, user = await _deliver(first)
            memory = first.atomic_memory.for_scope(user)
            with pytest.raises(InvalidInferenceOutputError):
                await memory.flush()
            stale = asyncio.create_task(second.atomic_memory.for_scope(user).flush())
            try:
                await asyncio.wait_for(other.entered.wait(), timeout=10)
                winner = await memory.flush()
                assert winner.source_count == 2 and winner.current_cursor == 0
            finally:
                other.release.set()
                retried = await stale
            assert retried.source_count == 1 and retried.current_cursor == 0
            await _check_counts(first, user, 3, 2)
            clock.return_value = datetime.fromtimestamp(200, UTC)
            assert (await memory.flush()).current_cursor == 5
            assert len((await memory.list()).items) == 5

    asyncio.run(run())


def test_one_pass_keeps_an_explicit_predecessor_with_its_group_without_consuming_it_twice(tmp_path):
    import json

    from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryGenerationPipeline
    from powercontext.builtin.inference import character_token_estimator
    from tests.e2e.dream_support import _IndependentMemoryReconciler
    from tests.e2e.test_atomic_memory_one_pass import _Conversation, _facts

    async def run():
        conversation = _Conversation(*[_facts(), {"operations": []}] * 3)
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(),
            reconciler=_IndependentMemoryReconciler(),
            estimator=character_token_estimator(),
            conversation=conversation,
        )
        config = _config(tmp_path / "one_pass.db")
        config.runtime.atomic_memory_processing_mode = "one_pass"
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            assert runtime.atomic_memory is not None and runtime.scopes is not None
            group, user = await _scopes(runtime)
            other = await runtime.scopes.create(ScopeDraft(title="iOS", summary="QA", idempotency_key="ios"))
            memory = runtime.atomic_memory.for_scope(user)
            task = await _shared(runtime, group, user, "task", "Lin will test Android.")
            assert (await memory.flush()).current_cursor == 1
            ios = await _shared(runtime, other.scope_id, user, "task", "Lin will test iOS.")
            done = await _shared(runtime, group, user, "done", "Test passed.", previous="task")
            assert (await memory.flush()).current_cursor == 2
            third = await memory.flush()
            assert third.current_cursor == 3 and third.source_count == 1 and not third.remaining_work
            batches = [json.loads(turn.message.split("\n", 1)[0])["evidence"] for turn in conversation.turns[::2]]
            assert [[row["source_ref"]["source_id"] for row in batch] for batch in batches] == [
                [task.source_id],
                [ios.source_id],
                [done.source_id, task.source_id],
            ]
            await _check_counts(runtime, user, 3, 0)

    asyncio.run(run())

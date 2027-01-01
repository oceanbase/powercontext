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

"""Experience consumes journal positions per origin, retaining Task Outcome evidence."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from powercontext.builtin.artifacts.experience import LLMExperienceCandidatePipeline
from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    CaptureSource,
    ListCandidatesRequest,
    RuntimeConfig,
    open_builtin_runtime,
)
from powercontext.builtin.scope import ScopeDraft
from tests.builtin.runtime.test_experience_incubation import _LimitedGenerator
from tests.e2e.test_source_sharing_processing import _Experience, _scopes, _shared


def test_incubation_shrink_keeps_the_unprocessed_outcome_after_other_origins_and_restart(tmp_path):
    async def run():
        generator = _LimitedGenerator(limit=6)
        pipeline = LLMExperienceCandidatePipeline(generator)
        database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'outcomes.db'}")
        async with open_builtin_runtime(BuiltinConfig(database=database), experience_pipeline=pipeline) as runtime:
            group, user = await _scopes(runtime)
            app = runtime.experience.for_scope(user)
            for i in range(2):
                await runtime.sources.for_scope(user).capture(
                    CaptureSource(source_id=f"outcome-{i}", content="passed", metadata={"kind": "task-outcome"})
                )
                await _shared(runtime, group, user, f"announcement-{i}", "Can we close the issue?")
            # Only one of the two interleaved outcomes fits. Its candidate and position commit together.
            first = await app.incubate()
            assert (first.current_cursor, first.source_count, first.candidate_count) == (1, 1, 1)
            assert generator.answered == [("outcome-0",)]
            assert runtime.source_sharing is not None
            await runtime.source_sharing.purge(group, "content", "announcement-0")

        cfg = BuiltinConfig(database=database, runtime=RuntimeConfig(source_independent_cursors=False))
        async with open_builtin_runtime(cfg, experience_pipeline=pipeline) as runtime:
            app = runtime.experience.for_scope(user)
            # Switching back to mixed mode still drains the saved page first.
            shared = await app.incubate()
            assert (shared.current_cursor, shared.source_count, shared.candidate_count) == (2, 1, 0)
            assert generator.answered == [("outcome-0",)]

            async def reject(connection, candidates):
                raise PermissionError

            with pytest.raises(PermissionError):
                await app.incubate(on_commit=reject)
            inbox = runtime.review.for_scope(user)
            request = ListCandidatesRequest(family="experience")
            assert len((await inbox.list(request)).candidates) == 1
            last = await app.incubate()
            assert (last.previous_cursor, last.current_cursor, last.candidate_count) == (2, 4, 1)
            assert not (await app.incubate()).processed
            assert generator.answered == [("outcome-0",), ("outcome-1",), ("outcome-1",)]
            candidates = (await inbox.list(request)).candidates
            assert sorted(c.sources[0].source_id for c in candidates) == ["outcome-0", "outcome-1"]

    asyncio.run(run())


def test_incubation_waiting_origin_does_not_replay_a_later_candidate(tmp_path, monkeypatch):
    class Pipeline(_Experience):
        async def incubate(self, sources):
            if sources[0].content == "Retry" and not self.inputs:
                self.inputs.append(sources)
                raise InvalidInferenceOutputError("experience-incubate", "invalid output")
            return await super().incubate(sources)

    async def run():
        clock = AsyncMock(return_value=datetime.fromtimestamp(100, UTC))
        monkeypatch.setattr("powercontext.builtin.runtime.processing_schedule.database_utc_now", clock)
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'retry.db'}"))
        pipeline = Pipeline()
        async with open_builtin_runtime(config, experience_pipeline=pipeline) as runtime:
            group, user = await _scopes(runtime)
            assert runtime.scopes is not None
            other = await runtime.scopes.create(ScopeDraft(title="Other", summary="Other", idempotency_key="other"))
            await _shared(runtime, group, user, "first", "Retry")
            await _shared(runtime, other.scope_id, user, "second", "Ready")
            await _shared(runtime, group, user, "third", "Same group")
            app = runtime.experience.for_scope(user)
            with pytest.raises(InvalidInferenceOutputError):
                await app.incubate()
            ready = await app.incubate()
            assert ready.processed and ready.previous_cursor == ready.current_cursor == 0
            assert ready.source_count == ready.candidate_count == 1
            await _shared(runtime, other.scope_id, user, "fourth", "Removed")
            await _shared(runtime, group, user, "fifth", "Later arrival")
            assert runtime.source_sharing is not None
            await runtime.source_sharing.purge(other.scope_id, "content", "fourth")
            tombstone = await app.incubate()
            assert tombstone.processed and tombstone.previous_cursor == tombstone.current_cursor == 0
            assert tombstone.source_count == tombstone.candidate_count == 0
            assert not (await app.incubate()).processed
            approved = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=ready.candidate_ids[0], expected_version=1)
            )
            assert approved.result_artifact is not None

        clock.return_value = datetime.fromtimestamp(200, UTC)
        async with open_builtin_runtime(config, experience_pipeline=pipeline) as runtime:
            app = runtime.experience.for_scope(user)
            assert (await app.incubate()).current_cursor == 4
            assert (await app.incubate()).current_cursor == 5
            assert not (await app.incubate()).processed
            assert [[s.content for s in batch] for batch in pipeline.inputs] == [
                ["Retry", "Same group"],
                ["Ready"],
                ["Retry", "Same group"],
                ["Later arrival"],
            ]

    asyncio.run(run())

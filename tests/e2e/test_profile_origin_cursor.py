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


"""A single Profile can advance independent origins without dropping pending inputs."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    CaptureSource,
    RejectCandidateRequest,
    open_builtin_runtime,
)
from tests.builtin.runtime.test_generation_budget_wiring import rejected_profile_request
from tests.e2e.test_source_sharing_archive import _authorize, _config
from tests.e2e.test_source_sharing_processing import _scopes, _shared


class _Profile:
    def __init__(self):
        self.batches = []

    async def generate(self, value):
        bodies = [json.loads(text)["content"] for text in value.sources]
        self.batches.append(bodies)
        return (value.previous_content or "") + "\n".join(bodies)


async def _deliver(runtime, *, review=False):
    origin, user = await _scopes(runtime)
    await runtime.profiles.put_policy(
        user, generation_enabled=True, expected_version=0, activation_mode="review_required" if review else "automatic"
    )
    first = await _shared(runtime, origin, user, "weekday", "Friday")
    await runtime.sources.for_scope(user).capture(CaptureSource(source_id="note", content="Tea", metadata={}))
    third = await _shared(runtime, origin, user, "slot", "Morning")
    return origin, user, (first, third)


def test_profile_approval_after_restore_consumes_only_the_frozen_origin_and_reject_keeps_the_head(tmp_path):
    async def run():
        archive = tmp_path / "review.pcb"
        generator = _Profile()
        async with open_builtin_runtime(_config(tmp_path / "original.db"), profile_generator=generator) as runtime:
            origin, user, shared = await _deliver(runtime, review=True)
            assert runtime.profiles is not None and runtime.archive is not None
            pending = await runtime.profiles.flush(user)
            assert pending.candidate_id and pending.current_cursor == 0
            assert pending.processed_source_count == 2
            await runtime.archive.export([origin, user], archive, authorize=_authorize)

        async with open_builtin_runtime(_config(tmp_path / "review.db"), profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.archive is not None
            await runtime.archive.restore(archive)
            assert (await runtime.profiles.flush(user)).candidate_id == pending.candidate_id
            review = runtime.review.for_scope(user)
            await review.approve(ApproveCandidateRequest(candidate_id=pending.candidate_id, expected_version=1))
            private = await runtime.profiles.flush(user)
            assert private.candidate_id and private.previous_cursor == private.current_cursor == 1
            await review.reject(
                RejectCandidateRequest(candidate_id=private.candidate_id, expected_version=1, reason="Temporary")
            )
            idle = await runtime.profiles.flush(user)
            assert idle.current_cursor == idle.previous_cursor == 3
            async with runtime.primary_database.transaction() as connection:
                current = await runtime.profiles.latest(connection, user)
            assert current is not None and current.lineage.sources == shared
            assert current.content.content == "Friday\nMorning\n"
            assert generator.batches == [["Friday", "Morning"], ["Tea"]]

    asyncio.run(run())


def test_profile_retry_becomes_due_during_another_origins_review(tmp_path, monkeypatch):
    class Flaky(_Profile):
        async def generate(self, value):
            markdown = await super().generate(value)
            return " " if len(self.batches) == 1 else markdown

    async def run():
        clock = AsyncMock(return_value=datetime.fromtimestamp(100, UTC))
        monkeypatch.setattr("powercontext.builtin.runtime.processing_schedule.database_utc_now", clock)
        config = _config(tmp_path / "retry.db")
        generator = Flaky()
        async with open_builtin_runtime(config, profile_generator=generator) as runtime:
            _, user, _ = await _deliver(runtime, review=True)
            assert runtime.profiles is not None
            with pytest.raises(InvalidInferenceOutputError):
                await runtime.profiles.flush(user)
            pending = await runtime.profiles.flush(user)
            assert pending.candidate_id and pending.current_cursor == 0
            assert generator.batches == [["Friday", "Morning"], ["Tea"]]

        async with open_builtin_runtime(config, profile_generator=generator) as runtime:
            assert runtime.profiles is not None
            clock.return_value = datetime.fromtimestamp(200, UTC)
            review = runtime.review.for_scope(user)
            await review.approve(ApproveCandidateRequest(candidate_id=pending.candidate_id, expected_version=1))
            retried = await runtime.profiles.flush(user)
            assert retried.candidate_id and retried.current_cursor == 0
            assert generator.batches[-1] == ["Friday", "Morning"]
            await review.approve(ApproveCandidateRequest(candidate_id=retried.candidate_id, expected_version=1))
            assert (await runtime.profiles.flush(user)).current_cursor == 3
            async with runtime.primary_database.transaction() as connection:
                current = await runtime.profiles.latest(connection, user)
            assert current is not None and current.content.content == "Tea\nFriday\nMorning\n"

    asyncio.run(run())


def test_profile_budget_shrink_commits_only_the_admitted_prefix(tmp_path):
    class SmallBudget(_Profile):
        async def generate(self, value):
            if len(value.sources) > 1:
                raise rejected_profile_request()
            return await super().generate(value)

    async def run():
        generator = SmallBudget()
        async with open_builtin_runtime(_config(tmp_path / "budget.db"), profile_generator=generator) as runtime:
            assert runtime.profiles is not None
            _, user, _ = await _deliver(runtime)
            for cursor in (1, 2, 3):
                result = await runtime.profiles.flush(user)
                assert result.current_cursor == cursor and result.processed_source_count == 1
            assert generator.batches == [["Friday"], ["Tea"], ["Morning"]]
            async with runtime.primary_database.transaction() as connection:
                current = await runtime.profiles.latest(connection, user)
            assert current is not None and current.content.content == "Friday\nTea\nMorning\n"

    asyncio.run(run())

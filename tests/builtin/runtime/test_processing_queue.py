# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from powercontext.builtin.persistence.processing_intents import BlockedReport, FailureReport
from powercontext.builtin.runtime.processing_queue import InMemoryArtifactProcessingQueue, QueuedScope
from powercontext.builtin.runtime.processing_schedule import next_attempt_at, retry_delay_seconds, retry_jitter

NOW = datetime(2026, 1, 1, 12, tzinfo=UTC).replace(tzinfo=None)


def test_memory_queue_pops_oldest_first_and_keeps_the_first_put_of_a_scope() -> None:
    async def scenario() -> None:
        queue = InMemoryArtifactProcessingQueue()
        later = NOW + timedelta(seconds=5)
        await queue.put("memory", [QueuedScope("a", 1), QueuedScope("b", 0)], NOW)
        # A Scope that is already queued keeps its position, time and generation.
        await queue.put("memory", [QueuedScope("a", 2), QueuedScope("c", 0)], later)
        await queue.put("profile", [QueuedScope("a", 7)], later)
        assert await queue.size("memory") == 3

        assert await queue.pop("memory", 2) == (QueuedScope("a", 1, NOW), QueuedScope("b", 0, NOW))
        assert await queue.pop("memory", 5) == (QueuedScope("c", 0, later),)
        assert await queue.pop("memory", 5) == ()
        assert await queue.size("memory") == 0
        # Bindings do not share a queue, and a popped Scope can be put again.
        assert await queue.pop("profile", 1) == (QueuedScope("a", 7, later),)
        await queue.put("memory", [QueuedScope("a", 3)], later)
        assert await queue.pop("memory", 0) == ()
        assert await queue.pop("memory", 1) == (QueuedScope("a", 3, later),)

    asyncio.run(scenario())


def _failure(failures: int) -> FailureReport:
    return FailureReport(
        failures=failures, failed_at=NOW, request_generation=1, error_code="worker_timeout", stage="worker"
    )


def test_failure_backoff_doubles_to_a_cap_with_jitter_fixed_by_scope_and_count() -> None:
    assert all(0.8 <= retry_jitter(f"scope-{index}", count) < 1.2 for index in range(200) for count in (1, 2, 9))
    assert len({retry_jitter(f"scope-{index}", 1) for index in range(200)}) > 150
    assert retry_jitter("scope-a", 3) == retry_jitter("scope-a", 3)

    for failures, nominal in ((1, 30), (2, 60), (3, 120), (6, 960)):
        delay = retry_delay_seconds("scope-a", failures)
        assert nominal * 0.8 <= delay < nominal * 1.2
        assert next_attempt_at(_failure(failures), "scope-a", 1) == NOW + timedelta(seconds=delay)
    assert retry_delay_seconds("scope-a", 7) == retry_delay_seconds("scope-a", 500) == 1800


def test_a_block_is_checked_again_after_the_interval_or_at_once_for_a_newer_request() -> None:
    blocked = BlockedReport(
        blocked_at=NOW,
        request_generation=4,
        block_code="window_attempt_limit",
        stage="topic_memory",
        failure=_failure(2),
    )
    assert next_attempt_at(blocked, "scope-a", 4) == NOW + timedelta(seconds=300)
    assert next_attempt_at(blocked, "scope-a", 4, blocked_check_seconds=10) == NOW + timedelta(seconds=10)
    assert next_attempt_at(blocked, "scope-a", 5) == NOW

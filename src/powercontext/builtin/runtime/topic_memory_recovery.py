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

"""Scope-bound inspection and explicit retry of Topic processing frontiers."""

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.artifacts.topic_memory.processing import (
    TopicMemoryProcessingStatus,
    TopicMemoryRetryResult,
    TopicMemoryWorkBlock,
)
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.topic_memory_budget import active_topic_memory_frontier, exhausted_reason
from powercontext.builtin.persistence.topic_memory_recovery import (
    get_topic_memory_block,
    observe_topic_memory_block,
    retry_topic_memory_block,
    topic_memory_status_snapshot,
)


class TopicMemoryRecoveryService:
    def __init__(self, database: AsyncDatabase) -> None:
        self._database = database

    async def status(self, scope_id: str) -> TopicMemoryProcessingStatus:
        # Polling should not compete with the publisher for SQLite's only writer.
        # Only an unobserved, spent allowance may require writing a durable block.
        binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
        async with self._database.transaction(consistent_snapshot=True) as connection:
            status, budget = await topic_memory_status_snapshot(connection, scope_id, binding)
            if status.block is not None or budget is None or not exhausted_reason(budget):
                return status
            if await active_topic_memory_frontier(connection, scope_id, binding) is not None:
                return status

        async with self._database.transaction() as connection:
            if await observe_topic_memory_block(connection, scope_id, binding) is None:
                return status
        # A retry or a new attempt can win between observation and readback.
        async with self._database.transaction(consistent_snapshot=True) as connection:
            status, _ = await topic_memory_status_snapshot(connection, scope_id, binding)
            return status

    async def get_block(self, scope_id: str, block_id: str) -> TopicMemoryWorkBlock:
        async with self._database.transaction() as connection:
            return await get_topic_memory_block(connection, scope_id, TOPIC_MEMORY_SOURCE_WINDOW_BINDING, block_id)

    async def retry(self, scope_id: str, block_id: str) -> TopicMemoryRetryResult:
        async with self._database.transaction() as connection:
            block = await retry_topic_memory_block(connection, scope_id, TOPIC_MEMORY_SOURCE_WINDOW_BINDING, block_id)
        return TopicMemoryRetryResult(block=block)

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

"""Concurrent publication must leave the journal available to the lease holder."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.errors import ArtifactProcessingLeadershipLostError
from powercontext.builtin.persistence.supervision import ArtifactProcessingFence, ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_LEASES_TABLE, SOURCE_JOURNAL_HEADS_TABLE
from powercontext.builtin.runtime.atomic_memory_processing import AtomicMemorySourceWindowProcessor
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.processing_execution import ScopeInvocation
from tests.e2e.atomic_memory_migration_backend import MigrationBackend, migration_profile


@pytest.mark.parametrize("migration_backend", ["oceanbase"], indirect=True)
def test_lease_holder_can_lock_journal_while_atomic_publisher_waits(migration_backend: MigrationBackend) -> None:
    async def scenario() -> None:
        waiting = asyncio.Event()

        class ObservedLeases(ArtifactProcessingLeaseRepository):
            async def require_fence(self, connection: AsyncConnection, fence: ArtifactProcessingFence, /):
                waiting.set()
                return await super().require_fence(connection, fence)

        async with migration_profile(migration_backend.config) as profile:
            database = profile.database
            heads = SOURCE_JOURNAL_HEADS_TABLE
            leases = ARTIFACT_PROCESSING_LEASES_TABLE
            async with database.transaction() as setup:
                await setup.run_sync(leases.create)
                await setup.run_sync(heads.create)
                await setup.execute(insert(heads).values(scope_id="scope", position=1))
                await setup.execute(
                    insert(leases).values(supervisor_group="global", holder_id="current", supervisor_generation=2)
                )

            # A stale publisher still has to wait for the lease row before discovering its term ended.
            invocation = ScopeInvocation(
                ArtifactProcessingWorkAssignment(
                    binding_name="memory-source-window",
                    scope_id="scope",
                    artifact_family="memory",
                    claimed_request_generation=1,
                    fence=ArtifactProcessingFence(
                        supervisor_group="global", holder_id="previous", supervisor_generation=1, lease_mode="oceanbase"
                    ),
                    worker_id="worker",
                )
            )
            invocation.leases = ObservedLeases()

            async def publish() -> None:
                with pytest.raises(ArtifactProcessingLeadershipLostError):
                    async with database.transaction() as connection:
                        await AtomicMemorySourceWindowProcessor._lock_publication(connection, "scope", invocation)

            async with asyncio.timeout(15), asyncio.TaskGroup() as tasks, database.transaction() as holder:
                assert await invocation.leases.load(holder, "global", for_update=True) is not None
                task = tasks.create_task(publish())
                await waiting.wait()
                assert not task.done()
                journal = select(heads.c.position).where(heads.c.scope_id == "scope").with_for_update(nowait=True)
                assert await holder.scalar(journal) == 1

    asyncio.run(scenario())

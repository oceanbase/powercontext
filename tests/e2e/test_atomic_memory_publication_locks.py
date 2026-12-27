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
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select

from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
from powercontext.builtin.persistence.errors import ArtifactProcessingClaimLostError, GenerationConflictError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    ARTIFACT_PROCESSING_LEASES_TABLE,
    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
    SOURCE_CURSORS_TABLE,
    SOURCE_JOURNAL_HEADS_TABLE,
)
from powercontext.builtin.persistence.topic_memory import TopicMemoryRepository
from powercontext.builtin.runtime.atomic_memory_processing import AtomicMemorySourceWindowProcessor
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment
from powercontext.builtin.runtime.processing_execution import ScopeInvocation
from powercontext.builtin.runtime.topic_memory_processing import (
    ArtifactProcessingWaveKind,
    TopicMemoryAtomicPublisher,
    TopicMemoryWindowAssignment,
)
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY
from tests.e2e.atomic_memory_migration_backend import MigrationBackend, migration_profile


@pytest.mark.parametrize("migration_backend", ["oceanbase"], indirect=True)
@pytest.mark.parametrize("family", ["memory", "topic-memory"])
def test_stale_publication_leaves_the_journal_to_the_lease_holder(
    migration_backend: MigrationBackend, family: str
) -> None:
    async def scenario() -> None:
        binding = "memory-source-window" if family == "memory" else TOPIC_MEMORY_SOURCE_WINDOW_BINDING
        async with migration_profile(migration_backend.config) as profile:
            database = profile.database
            heads = SOURCE_JOURNAL_HEADS_TABLE
            leases = ARTIFACT_PROCESSING_LEASES_TABLE
            async with database.transaction() as setup:
                for table in (
                    leases,
                    heads,
                    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
                    ARTIFACT_PROCESSING_INTENTS_TABLE,
                    SOURCE_CURSORS_TABLE,
                ):
                    await setup.run_sync(table.create)
                await setup.execute(insert(heads).values(scope_id="scope", position=1))
                await setup.execute(
                    insert(leases).values(supervisor_group="global", holder_id="current", supervisor_generation=2)
                )
                # A successor holds the claim, so the publisher below is stale.
                intents = ArtifactProcessingIntentRepository()
                await intents.request(setup, "scope", binding)
                await intents.claim(setup, "scope", binding, "successor", datetime.now(UTC) + timedelta(minutes=5))

            async def publish() -> None:
                if family == "topic-memory":
                    publisher = TopicMemoryAtomicPublisher(
                        database, SourceRepository(BUILTIN_SOURCE_REGISTRY), TopicMemoryRepository()
                    )
                    # The window starts after a Cursor that is not there: publication locks the journal and the
                    # Cursor, then stops.
                    window = TopicMemoryWindowAssignment(
                        binding_name=binding,
                        scope_id="scope",
                        source_after=1,
                        source_through=2,
                        wave_target=2,
                        claimed_flush_generation=1,
                        cursor_generation=None,
                        wave_kind=ArtifactProcessingWaveKind.EXPLICIT,
                        worker_id="worker",
                    )
                    with pytest.raises(GenerationConflictError):
                        await publisher.publish(window, {}, ())
                    return
                invocation = ScopeInvocation(
                    ArtifactProcessingWorkAssignment(
                        binding_name=binding,
                        scope_id="scope",
                        artifact_family=family,
                        claimed_request_generation=1,
                        worker_id="worker",
                    )
                )
                with pytest.raises(ArtifactProcessingClaimLostError):
                    async with database.transaction() as connection:
                        await AtomicMemorySourceWindowProcessor._lock_publication(connection, "scope", invocation)

            async with asyncio.timeout(15), database.transaction() as holder:
                assert await ArtifactProcessingLeaseRepository().load(holder, "global", for_update=True) is not None
                # Publication checks the claim, not the term: it ends without waiting for the lease row.
                await publish()
                journal = select(heads.c.position).where(heads.c.scope_id == "scope").with_for_update(nowait=True)
                assert await holder.scalar(journal) == 1

    asyncio.run(scenario())

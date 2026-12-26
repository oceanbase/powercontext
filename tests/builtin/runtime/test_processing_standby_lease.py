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

"""Lease probes must stay independent of shared queue consumption."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from sqlalchemy import update

from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_LEASES_TABLE
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingBinding, ArtifactProcessingSupervisor
from powercontext.builtin.runtime.processing_queue import QueuedScope
from tests.builtin.runtime.test_processing_consumption import BINDING, _SharedQueue
from tests.builtin.runtime.test_processing_scheduler import _Launcher, _profile, _request, _SchedulerClock, _wait


def _node(profile, queue, launcher):
    return ArtifactProcessingSupervisor(
        database=profile.database,
        bindings=(ArtifactProcessingBinding(BINDING, "memory", launcher),),
        lease_mode="oceanbase",
        queue=queue,
        scan_interval_seconds=60,
        pop_interval_seconds=60,
        oceanbase_tick_seconds=1,
    )


def test_standby_starts_while_the_live_leader_holds_its_lease_lock(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "locked-lease") as profile:
            leases = ArtifactProcessingLeaseRepository()
            async with profile.database.transaction() as connection:
                assert await leases.try_acquire(connection, "leader", 60) is not None

            node = _node(profile, _SharedQueue(), _Launcher(profile.database))
            try:
                # SQLite emulates the OceanBase row lock with its writer lock. Standby startup
                # must only read the committed live term, without joining the write queue.
                async with profile.database.transaction() as connection:
                    await leases.load(connection, for_update=True)
                    await asyncio.wait_for(node.start(), timeout=2)
                    assert node.family_status["memory"]["supervisor_role"] == "standby"
            finally:
                await node.close()

    asyncio.run(scenario())


def test_shared_queue_wakes_consume_immediately_and_do_not_postpone_lease_takeover(tmp_path, monkeypatch):
    async def scenario():
        clock = _SchedulerClock(monkeypatch)
        async with _profile(tmp_path, "lease-tick") as profile:
            leases = ArtifactProcessingLeaseRepository()
            async with profile.database.transaction() as connection:
                original = await leases.try_acquire(connection, "leader", 60)
                assert original is not None

            queue = _SharedQueue()
            launcher = _Launcher(profile.database)
            async with _node(profile, queue, launcher) as node:
                assert node.family_status["memory"]["supervisor_role"] == "standby"
                async with profile.database.transaction() as connection:
                    await connection.execute(
                        update(ARTIFACT_PROCESSING_LEASES_TABLE)
                        .where(ARTIFACT_PROCESSING_LEASES_TABLE.c.supervisor_group == "global")
                        .values(lease_expires_at=datetime(1970, 1, 1, tzinfo=UTC).replace(tzinfo=None))
                    )

                # A notification and a Worker exit both happen between lease probes.
                clock.advance_to(0.75)
                await _request(profile.database, BINDING, "queued")
                await queue.put(BINDING, [QueuedScope("queued", 0)], datetime.now(UTC).replace(tzinfo=None))
                node.wake(BINDING)
                await _wait(lambda: node.family_status["memory"]["completed"] == 1)
                assert node.family_status["memory"]["supervisor_role"] == "standby"

                # No one put this Scope. Discovery must resume at the original probe deadline,
                # even though the queue's next ordinary pop is a minute away.
                await _request(profile.database, BINDING, "undiscovered")
                clock.advance_to(1)
                await _wait(lambda: node.family_status["memory"]["completed"] == 2)
                assert node.family_status["memory"]["supervisor_role"] == "leader"
                assert [work.scope_id for work in launcher.assignments] == ["queued", "undiscovered"]
                async with profile.database.transaction() as connection:
                    subsequent = await leases.load(connection)
                    assert subsequent is not None and subsequent.holder_id == node.holder_id
                    assert subsequent.supervisor_generation == original.supervisor_generation + 1

    asyncio.run(scenario())

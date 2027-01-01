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

"""Processing maintenance must preserve dependency state on all three stores."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import insert, select

from powercontext.builtin.dependency_outcomes import DependencyFailureKind
from powercontext.builtin.persistence.dependency_recovery import RecoveryState, clean_healthy, read_states, report
from powercontext.builtin.persistence.errors import (
    ArtifactProcessingLeadershipLostError,
    InvalidRepositoryArgumentError,
)
from powercontext.builtin.persistence.processing_migration import apply_processing_migration
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import ARTIFACT_PROCESSING_LEASES_TABLE as LEASES
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_registry import canonical_processing_manifest
from tests.e2e.atomic_memory_migration_backend import MigrationBackend, migration_profile
from tests.e2e.atomic_memory_migration_fixture import _migrate, _seed


def test_maintenance_leadership_and_cleanup_touch_only_their_own_lease_rows(migration_backend: MigrationBackend):
    async def scenario():
        config = migration_backend.config
        await _seed(config)
        leases = ArtifactProcessingLeaseRepository()
        dependency = "dep:v1:" + "a" * 52
        retired = "artifact:retired-family"
        mismatched = {"artifact:wrong-role": "{}", "dep:v1:" + "d" * 51 + "a": None}
        async with migration_profile(config) as profile, profile.database.transaction() as connection:
            await connection.exec_driver_sql("CREATE INDEX lease_by_holder ON pc_artifact_processing_leases(holder_id)")
            old = await leases.start_single_process_term(connection, "old-holder", supervisor_group=retired)
            cooldown, _ = await report(connection, dependency, result=DependencyFailureKind.SHARED, identity="absent")
            for key, state in mismatched.items():
                await connection.execute(
                    insert(LEASES).values(
                        supervisor_group=key, holder_id="untouched", supervisor_generation=1, recovery_state=state
                    )
                )
            for group in (dependency, *mismatched):
                with pytest.raises(InvalidRepositoryArgumentError):
                    await leases.start_single_process_term(connection, "forbidden", supervisor_group=group)

        migrated = await _migrate(config)
        assert migrated.ready, migrated.errors

        async with migration_profile(config) as profile:
            async with profile.database.transaction() as connection:
                with pytest.raises(ArtifactProcessingLeadershipLostError):
                    await leases.require_fence(connection, old.fence("single-process"))
                assert (await read_states(connection, (dependency,)))[0][dependency] == cooldown
                term = await leases.try_acquire(connection, "first", 120, supervisor_group=retired)
                assert term is not None
                await leases.renew(connection, term.fence("oceanbase"), 240)

            manifest = canonical_processing_manifest(BuiltinConfig(database=config))
            manifest["mode"] = "dedicated"
            for _ in range(10):
                async with profile.database.transaction() as connection:
                    step = await apply_processing_migration(connection, config_manifest=manifest, migration_id="switch")
                if step.complete:
                    break
            assert step.complete

            async with profile.database.transaction() as connection:
                with pytest.raises(ArtifactProcessingLeadershipLostError):
                    await leases.revoke(connection, term.fence("oceanbase"), "stale")
                current = await leases.try_acquire(connection, "second", 120, supervisor_group=retired)
                assert current is not None
                await leases.revoke(connection, current.fence("oceanbase"), "stopped")
                holder = await leases.start_single_process_term(connection, "replacement")
                idle = "dep:v1:" + "b" * 51 + "a"
                damaged = "dep:v1:" + "c" * 51 + "a"
                healthy = RecoveryState(
                    phase="healthy", updated_at=datetime(2000, 1, 1, tzinfo=UTC).replace(tzinfo=None)
                )
                for key, state in ((idle, healthy.model_dump_json(exclude_none=True)), (damaged, '{"v":2}')):
                    await connection.execute(
                        insert(LEASES).values(
                            supervisor_group=key, holder_id=str(uuid4()), supervisor_generation=1, recovery_state=state
                        )
                    )
                await clean_healthy(connection)
            async with profile.database.transaction() as connection:
                assert await leases.require_fence(connection, holder.fence("single-process")) == holder
                untouched = await connection.execute(
                    select(LEASES.c.supervisor_group, LEASES.c.recovery_state).where(
                        LEASES.c.holder_id == "untouched", LEASES.c.supervisor_generation == 1
                    )
                )
                assert {row.supervisor_group: row.recovery_state for row in untouched} == mismatched
                states, _ = await read_states(connection, (dependency, idle, damaged))
                assert states[dependency] == cooldown and states[idle].generation == 0 and damaged not in states
                assert (
                    await connection.scalar(select(LEASES.c.recovery_state).where(LEASES.c.supervisor_group == damaged))
                    == '{"v":2}'
                )

    asyncio.run(scenario())

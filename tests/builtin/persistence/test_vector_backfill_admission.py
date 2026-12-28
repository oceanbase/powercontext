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

"""Migration-owned task registration and Runtime-owned verification."""

import asyncio

import pytest
from sqlalchemy import create_engine, delete, select

from powercontext.builtin.persistence.tables import VECTOR_BACKFILL_STATE_TABLE as STATE
from powercontext.builtin.persistence.vector_backfill import VectorBackfillError
from powercontext.builtin.persistence.vector_backfill_admission import (
    ensure_vector_backfill,
    needs_vector_backfill_state,
    pending_vector_families,
)
from tests.builtin.runtime.test_vector_backfill_verification import _open
from tests.builtin.runtime.test_vector_online_backfill import PROFILE, _seed_topic, migrate, seed_history


def test_disabled_profile_needs_no_task_table():
    with create_engine("sqlite://").connect() as connection:
        assert not needs_vector_backfill_state(connection, None)
        assert not ensure_vector_backfill(connection, None)
        assert not pending_vector_families(connection, None)
        assert not connection.in_transaction()


@pytest.mark.parametrize(("seed", "family"), [(seed_history, "atomic-memory"), (_seed_topic, "topic-memory")])
def test_register_only_nonempty_families_as_pending_in_the_upgrade_transaction(tmp_path, seed, family):
    path = tmp_path / "registration.db"
    seed(path)
    migrate(path, PROFILE)
    with create_engine(f"sqlite:///{path}").connect() as connection:
        assert needs_vector_backfill_state(connection, PROFILE)
        assert not connection.execute(select(STATE)).all()
        assert ensure_vector_backfill(connection, PROFILE) == (family,)
        connection.rollback()
        assert needs_vector_backfill_state(connection, PROFILE)
        assert ensure_vector_backfill(connection, PROFILE) == (family,)
        connection.commit()
        assert not needs_vector_backfill_state(connection, PROFILE)
        assert pending_vector_families(connection, PROFILE) == (family,)
        assert dict(connection.execute(select(STATE.c.family, STATE.c.status)).tuples().all()) == {
            "atomic-memory": "running" if family == "atomic-memory" else "completed",
            "topic-memory": "running" if family == "topic-memory" else "completed",
        }
        with pytest.raises(VectorBackfillError, match="embedding_profile_mismatch"):
            ensure_vector_backfill(connection, PROFILE.model_copy(update={"model": "incompatible"}))


def test_restart_preserves_checkpoint_and_verifies_untracked_complete_history_without_model_work(tmp_path):
    path = tmp_path / "restart.db"
    seed_history(path)
    migrate(path, PROFILE)
    family = "atomic-memory"

    async def verify():
        async with _open(path) as manager:
            async with manager.database.transaction() as connection:
                assert await connection.run_sync(ensure_vector_backfill, PROFILE) == (family,)
            await manager.prepare()
            assert manager.readiness.snapshot.atomic_memory.pending
            initial = manager._states[family]
            batch = await anext(manager._scan(initial))
            saved = await manager._commit_batch(initial, batch, await manager._compute(batch.inputs))
            assert saved.progress.written and saved.cursor
            async with manager.database.transaction() as connection:
                assert await connection.run_sync(ensure_vector_backfill, PROFILE) == (family,)
                assert await manager.repository.get(connection, family) == saved
        async with _open(path) as restarted:
            await restarted.prepare()
            assert restarted._states[family] == saved
            await restarted._fail(family, VectorBackfillError("invalid_embedding_result"))
            async with restarted.database.transaction() as connection:
                assert await connection.run_sync(ensure_vector_backfill, PROFILE) == (family,)
                failed = await restarted.repository.get(connection, family)
                assert failed.status == "failed" and failed.cursor == saved.cursor and failed.progress.failed == 1
            # A released vector store can have complete projections but no task history.
            async with restarted.database.transaction() as connection:
                await connection.execute(delete(STATE).where(STATE.c.family == family))
                assert await connection.run_sync(needs_vector_backfill_state, PROFILE)
                assert await connection.run_sync(ensure_vector_backfill, PROFILE) == (family,)
        async with _open(path) as reader:
            await reader.prepare(read_only=True)
            assert reader.readiness.snapshot.atomic_memory.status == "ready"
            async with reader.database.transaction() as connection:
                assert await connection.run_sync(pending_vector_families, PROFILE) == (family,)
        async with _open(path) as owner:
            await owner.prepare()
            assert owner.readiness.snapshot.atomic_memory.status == "ready"
            assert not owner.model.calls
            async with owner.database.transaction() as connection:
                assert not await connection.run_sync(pending_vector_families, PROFILE)
                assert not await connection.run_sync(ensure_vector_backfill, PROFILE)

    asyncio.run(verify())

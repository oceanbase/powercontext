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

"""Backfill a text-only store while other operations use the same database."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from shutil import copyfile

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import mysql

from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent
from powercontext.builtin.inference.budget import EmbeddingBudget
from powercontext.builtin.inference.models import EmbeddingResult
from powercontext.builtin.persistence.atomic_memory_index import AtomicMemoryIndexError
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile, SQLiteTopicMemoryVectorIndex
from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex
from powercontext.builtin.persistence.sqlite.experience_vectors import SQLiteExperienceVectorIndex
from powercontext.builtin.persistence.vector_backfill import VectorBackfillError
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.runtime.vector_backfill import VectorBackfillManager
from powercontext.builtin.runtime.vector_backfill_config import VectorBackfillConfig
from powercontext.builtin.runtime.vector_backfill_projection import BackfillProjections
from powercontext.builtin.runtime.vector_readiness import VectorReadiness
from powercontext.builtin.tags import ArtifactTagTarget
from tests.builtin.runtime.test_vector_online_backfill import PROFILE, migrate

_VECTOR = (1.0, 0.0, 0.0)
_ATOMIC = "atomic-memory"
_A = "scope-a"
_B = "scope-b"


class _Embedding:
    profile = PROFILE

    def __init__(self, vector=_VECTOR):
        self.vector = vector
        self.calls = []

    async def embed(self, texts, /):
        self.calls.append(texts)
        return EmbeddingResult(vectors=(self.vector,) * len(texts))


@asynccontextmanager
async def _open(path, *, vector=_VECTOR):
    config = SQLiteConfig(url=f"sqlite+aiosqlite:///{path}", busy_timeout_ms=0)
    async with SQLiteProfile.open(config, tables=(), load_vector_extension=True) as profile:
        yield VectorBackfillManager(
            profile.database,
            BackfillProjections(
                SQLiteAtomicMemoryIndex(PROFILE),
                SQLiteTopicMemoryVectorIndex(PROFILE),
                SQLiteExperienceVectorIndex(PROFILE),
            ),
            lambda: _Embedding(vector),
            VectorReadiness(enabled=True),
            embedding_batch_size=10,
            embedding_budget=EmbeddingBudget(),
            config=VectorBackfillConfig(batch_size=4, requests_per_second=1000, write_pause_ms=0),
        )


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    path = tmp_path_factory.mktemp("verification") / "baseline.db"
    migrate(path)

    async def seed():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
        async with open_builtin_contexts(config) as contexts:
            service = contexts.atomic_memory.service
            # Equal Artifact IDs with different content and tags must stay isolated.
            for scope in (_A, _B):
                for key in ("a", "b", "c"):
                    content = AtomicMemoryContent(kind="fact", text=f"Historical fact {scope} {key}")
                    async with contexts.database.transaction() as connection:
                        plan = await service.inspect_change(connection, scope, key, content, None)
                    prepared = await service.prepare_change(plan)
                    async with contexts.database.transaction() as connection:
                        await service.commit(connection, prepared, None)
                target = ArtifactTagTarget(family=_ATOMIC, artifact_id="a")
                tags = await contexts.records.get_tags(scope, target)
                await contexts.records.replace_tags(scope, target, (scope,), expected_etag=tags.etag)
                await contexts.atomic_memory.for_scope(scope).forget("c", expected_revision=1, expected_state_version=0)

    asyncio.run(seed())
    migrate(path, PROFILE)
    return path


@pytest.fixture
def db(tmp_path, baseline):
    return copyfile(baseline, tmp_path / "verification.db")


def test_scan_keeps_scopes_separate_and_skips_forgotten_heads(db):
    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            assert manager.readiness.snapshot.atomic_memory.pending
            assert manager.readiness.snapshot.topic_memory.status == "ready"
            # Native scans use a snapshot. Locked rechecks must see the latest committed revision.
            locking = False

            @event.listens_for(manager.database.engine.sync_engine, "before_execute")
            def check_read(_conn, statement, _multi, _params, _options):
                if statement.is_select:
                    assert ("FOR UPDATE" in str(statement.compile(dialect=mysql.dialect()))) == locking

            batches = [batch async for batch in manager._scan(manager._states[_ATOMIC])]
            assert [key for batch in batches for key in batch.identities] == [
                (scope, key) for scope in (_A, _B) for key in ("a", "b", "c")
            ]
            assert all(len({scope for scope, _ in batch.identities}) == 1 for batch in batches)
            assert [item.cursor for batch in batches for item in batch.inputs] == [
                (scope, key) for scope in (_A, _B) for key in ("a", "b")
            ]
            async with manager.database.transaction() as connection:
                locking = True
                for batch in batches:
                    scope = batch.identities[0][0]
                    refs = [item.ref for item in batch.inputs]
                    await manager.projections.artifacts.lock_heads(connection, scope, refs)
                    locked = await manager.projections.read_locked(
                        connection, _ATOMIC, scope, [ref.artifact_id for ref in refs]
                    )
                    assert locked == {item.cursor: item for item in batch.inputs}

    asyncio.run(verify())


def test_invalid_model_vector_keeps_recall_closed_and_preserves_cursor(db):
    async def verify():
        async with _open(db, vector=(0.0, 0.0, 0.0)) as manager:
            await manager.prepare()
            await manager._run(manager._states[_ATOMIC])
            status = manager.readiness.snapshot.atomic_memory
            assert status.status == "failed" and status.last_error_code == "invalid_embedding_result"
            async with manager.database.transaction() as connection:
                state = await manager.repository.get(connection, _ATOMIC)
                assert state.cursor is None and state.progress.written == 0

    asyncio.run(verify())


@asynccontextmanager
async def _busy_writer(manager, db, *, release_on_busy=True):
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("BEGIN IMMEDIATE")

        def release(context):
            if release_on_busy and getattr(context.original_exception, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
                writer.rollback()

        engine = manager.database.engine.sync_engine
        event.listen(engine, "handle_error", release)
        try:
            yield
            assert writer.in_transaction != release_on_busy
        finally:
            event.remove(engine, "handle_error", release)


def test_sqlite_busy_before_head_lock_reuses_computed_vectors(db):
    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            async with _busy_writer(manager, db):
                await manager._run(manager._states[_ATOMIC])
            assert manager.readiness.snapshot.atomic_memory.status == "ready"
            assert sum(map(len, manager.model.calls)) == 4
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                state = await manager.repository.get(connection, _ATOMIC)
                assert state.progress.processed == 6 and state.progress.written == 4
                assert not await manager._verify(connection, _ATOMIC)

    asyncio.run(verify())


@pytest.mark.parametrize("release_writer", [True, False])
def test_sqlite_failure_record_under_write_contention(db, caplog, release_writer):
    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            initial = manager._states[_ATOMIC]
            first = await anext(manager._scan(initial))
            prefix = await manager._commit_batch(initial, first, await manager._compute(first.inputs))
            async with _busy_writer(manager, db, release_on_busy=release_writer):
                await manager._fail(_ATOMIC, VectorBackfillError("invalid_embedding_result"))
                status = manager.readiness.snapshot.atomic_memory
                assert status.status == "failed" and status.last_error_code == "invalid_embedding_result"
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                state = await manager.repository.get(connection, _ATOMIC)
            assert state.cursor == prefix.cursor
            assert state.progress.processed == prefix.progress.processed
            if release_writer:
                assert state.status == "failed" and state.last_error_code == status.last_error_code
                assert state.progress.failed == 1
            else:
                assert state == prefix
                assert "could not confirm persistence of the failure state" in caplog.text

        async with _open(db) as restarted:
            await restarted.prepare()
            resumed = restarted._states[_ATOMIC]
            assert resumed.status == "running" and resumed.cursor == prefix.cursor
            assert resumed.progress == state.progress
            await restarted._run(resumed)
            assert restarted.readiness.snapshot.atomic_memory.status == "ready"

    asyncio.run(verify())


def test_short_vector_update_rolls_back_the_entire_slice_and_cursor(db):
    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            initial = manager._states[_ATOMIC]
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                page = await manager.projections.read_page(connection, _ATOMIC, None, 2)
            # Simulate a guarded update matching only the first row of a slice.
            async with manager.database.transaction() as connection:
                await connection.exec_driver_sql(
                    "CREATE TRIGGER reject_vector BEFORE UPDATE OF embedding ON pc_atomic_memory_current "
                    "WHEN NEW.artifact_id = 'b' BEGIN SELECT RAISE(IGNORE); END"
                )
            results = {item.cursor: (item, (_VECTOR,)) for item in page.pending}
            assert tuple(results) == ((_A, "a"), (_A, "b"))

            with pytest.raises(AtomicMemoryIndexError) as failed:
                await manager._commit_slice(initial, page.identities, results, frozenset())
            assert failed.value.code == "backfill-conflict"
            async with manager.database.transaction(consistent_snapshot=True) as connection:
                assert await manager.repository.get(connection, _ATOMIC) == initial
                assert await manager.projections.read_page(connection, _ATOMIC, None, 2) == page
                await manager.projections.verify_membership(connection, _ATOMIC)
            async with manager.database.transaction() as connection:
                await connection.exec_driver_sql("DROP TRIGGER reject_vector")
            committed = await manager._commit_slice(initial, page.identities, results, frozenset())
            assert committed.cursor == (_A, "b")
            assert committed.progress.written == 2
            await manager._run(committed)
            assert manager.readiness.snapshot.atomic_memory.status == "ready"
            async with manager.database.transaction() as connection:
                state = await manager.repository.get(connection, _ATOMIC)
                assert state.progress.written == 4

    asyncio.run(verify())


def test_verification_sees_one_snapshot_during_concurrent_writeback(db):
    async def verify():
        async with _open(db) as manager:
            await manager.prepare()
            async with manager.database.transaction(consistent_snapshot=True) as reader:
                page = await manager.projections.read_page(reader, _ATOMIC, None, 1)
                assert page.pending
                await manager._run(manager._states[_ATOMIC])
                assert manager.readiness.snapshot.atomic_memory.status == "ready"
                # The original reader must still see the pending records.
                assert await manager._verify(reader, _ATOMIC)
            async with manager.database.transaction(consistent_snapshot=True) as reader:
                assert not await manager._verify(reader, _ATOMIC)

    asyncio.run(verify())

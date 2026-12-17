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

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, insert, select
from sqlalchemy.exc import IntegrityError

from powercontext.builtin.persistence.errors import (
    ArtifactProcessingLeadershipLostError,
    InvalidRepositoryArgumentError,
)
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sources import SOURCE_PROCESSING_BINDINGS, SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import (
    ArtifactProcessingBindingStateRepository,
    ArtifactProcessingLeaseRepository,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    SHARED_TABLES,
    SOURCE_JOURNAL_HEADS_TABLE,
)
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import SOURCE_ADAPTERS, NoteSource

BINDING = "topic-memory-source-window"


def test_dirty_batches_preserve_scope_binding_and_increment_boundaries() -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            for scope_id in ("scope-a", "scope-b"):
                await intents.mark_dirty_many(connection, scope_id, (BINDING, "other-binding"), increment=2)
            await intents.mark_dirty_many(connection, "scope-a", (BINDING, BINDING), increment=3)
            await intents.mark_dirty_many(connection, "scope-b", ("other-binding",), increment=5)
            await intents.mark_dirty_many(connection, "scope-a", (), increment=7)
            for scope_id, binding, expected in (
                ("scope-a", BINDING, 5),
                ("scope-a", "other-binding", 2),
                ("scope-b", BINDING, 2),
                ("scope-b", "other-binding", 7),
            ):
                stored = await intents.load(connection, scope_id, binding)
                assert stored is not None
                assert stored.dirty_generation == expected
                assert stored.requested_generation == stored.clean_generation == stored.handled_generation == 0

    asyncio.run(scenario())


def test_late_requests_and_dirty_survive_partial_and_duplicate_acknowledgement() -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            await intents.mark_dirty(connection, "a", BINDING)
            first = await intents.request(connection, "a", BINDING)
            await intents.mark_dirty(connection, "a", BINDING)
            second = await intents.request(connection, "a", BINDING)
            acknowledged = await intents.acknowledge(
                connection, "a", BINDING, first.requested_generation, clean_generation=1
            )
            assert (acknowledged.requested_generation, acknowledged.handled_generation) == (2, 1)
            assert (acknowledged.dirty_generation, acknowledged.clean_generation) == (2, 1)
            duplicate = await intents.acknowledge(
                connection, "a", BINDING, first.requested_generation, clean_generation=2
            )
            assert duplicate == acknowledged
            partial = await intents.acknowledge(connection, "a", BINDING, second.requested_generation)
            assert partial.handled_generation == 2 and partial.clean_generation == 1
            with pytest.raises(InvalidRepositoryArgumentError):
                await intents.acknowledge(connection, "a", BINDING, 3)
            assert partial.pending_sequence == first.pending_sequence

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("requested_only", "upper_sequence", "index"),
    [
        (True, None, "ix_pc_processing_intent_requested"),
        (False, 10, "ix_pc_processing_intent_dirty"),
    ],
)
def test_sqlite_discovery_scan_reads_through_the_marker_index(
    requested_only: bool, upper_sequence: int | None, index: str
) -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        executed: list[tuple[str, Any]] = []

        def record(_connection, _cursor, statement, parameters, _context, _many) -> None:
            executed.append((statement, parameters))

        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            event.listen(connection.sync_connection, "before_cursor_execute", record)
            await intents.scan(
                connection,
                BINDING,
                after_sequence=1,
                requested_only=requested_only,
                dirty_only=not requested_only,
                upper_sequence=upper_sequence,
            )
            event.remove(connection.sync_connection, "before_cursor_execute", record)
            statement, parameters = executed[-1]
            plan = (await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)).all()
            assert [index in row[3] for row in plan] == [True], plan

    asyncio.run(scenario())


def test_markers_follow_the_counters_through_every_write_and_drive_discovery() -> None:
    async def scenario() -> None:
        intents, states = ArtifactProcessingIntentRepository(), ArtifactProcessingBindingStateRepository()
        table = ARTIFACT_PROCESSING_INTENTS_TABLE

        async def discovered(connection) -> tuple[set[str], set[str], int]:
            rows = (await connection.execute(select(table))).mappings().all()
            assert rows
            for row in rows:
                assert row["is_requested"] == (row["requested_generation"] > row["handled_generation"]), row
                assert row["is_dirty"] == (row["dirty_generation"] > row["clean_generation"]), row
            requested = await intents.scan(connection, BINDING, requested_only=True)
            dirty = await intents.scan(connection, BINDING, dirty_only=True)
            pending = (await intents.pending_observation(connection, BINDING)).pending_count
            return {row.scope_id for row in requested}, {row.scope_id for row in dirty}, pending

        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            # A registered Scope without work is never discovered.
            await intents.ensure(connection, "registered", BINDING)
            assert await discovered(connection) == (set(), set(), 0)

            await intents.mark_dirty(connection, "dirty", BINDING)
            await intents.mark_dirty_many(connection, "batch", (BINDING, "other-binding"), increment=2)
            assert await discovered(connection) == (set(), {"dirty", "batch"}, 0)

            explicit = await intents.request(connection, "explicit", BINDING)
            assert await discovered(connection) == ({"explicit"}, {"dirty", "batch"}, 1)

            scan = await states.start_scan(connection, BINDING, datetime(2026, 1, 1, tzinfo=UTC))
            admitted = await intents.admit(connection, "dirty", BINDING, scan.scan_generation)
            # A member without unprocessed content is stamped by the scan without becoming pending.
            await intents.admit(connection, "registered", BINDING, scan.scan_generation)
            assert await discovered(connection) == ({"explicit", "dirty"}, {"dirty", "batch"}, 2)

            # Acknowledging the invocation alone leaves unseen content dirty.
            await intents.acknowledge(connection, "dirty", BINDING, admitted.requested_generation)
            assert await discovered(connection) == ({"explicit"}, {"dirty", "batch"}, 1)

            late = await intents.request(connection, "dirty", BINDING)
            await intents.mark_dirty(connection, "dirty", BINDING)
            newer = await intents.request(connection, "dirty", BINDING)
            await intents.acknowledge(connection, "dirty", BINDING, late.requested_generation, clean_generation=1)
            assert await discovered(connection) == ({"explicit", "dirty"}, {"dirty", "batch"}, 2)
            await intents.acknowledge(connection, "dirty", BINDING, newer.requested_generation, clean_generation=2)
            await intents.acknowledge(connection, "explicit", BINDING, explicit.requested_generation)
            assert await discovered(connection) == (set(), {"batch"}, 0)

    asyncio.run(scenario())


def test_resumed_scan_deduplicates_completed_front_pages_and_freezes_upper_bound() -> None:
    async def scenario() -> None:
        intents, states = ArtifactProcessingIntentRepository(), ArtifactProcessingBindingStateRepository()
        async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:
            async with profile.database.transaction() as connection:
                first = await intents.mark_dirty(connection, "z-first", BINDING)
                second = await intents.mark_dirty(connection, "a-second", BINDING)
                scan = await states.start_scan(connection, BINDING, datetime(2026, 1, 1, tzinfo=UTC))
                assert scan.scan_upper_pending_sequence == second.pending_sequence
                accepted = await intents.admit(connection, "z-first", BINDING, scan.scan_generation)
                await intents.acknowledge(connection, "z-first", BINDING, accepted.requested_generation)
            # Simulates process restart after front-page work already completed.
            async with profile.database.transaction() as connection:
                late = await intents.mark_dirty(connection, "late", BINDING)
                resumed = await states.start_scan(connection, BINDING, datetime(2026, 2, 1, tzinfo=UTC))
                assert resumed == scan
                page = await intents.scan(
                    connection, BINDING, limit=1, dirty_only=True, upper_sequence=scan.scan_upper_pending_sequence
                )
                assert page[0].pending_sequence == first.pending_sequence
                repeated = await intents.admit(connection, "z-first", BINDING, scan.scan_generation)
                assert repeated.requested_generation == repeated.handled_generation == 1
                with pytest.raises(InvalidRepositoryArgumentError):
                    await intents.admit(connection, "late", BINDING, scan.scan_generation)
                await states.finish_scan(connection, BINDING)
                next_scan = await states.start_scan(connection, BINDING, datetime(2026, 2, 1, tzinfo=UTC))
                assert next_scan.scan_generation == scan.scan_generation + 1
                assert next_scan.scan_upper_pending_sequence == late.pending_sequence

    asyncio.run(scenario())


def test_reconciling_a_large_page_is_transactional_and_keeps_registration_order() -> None:
    class Rollback(Exception):
        pass

    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        leases = ArtifactProcessingLeaseRepository()
        scopes = [f"item-{i:04d}" for i in reversed(range(1024))]
        async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:
            async with profile.database.transaction() as connection:
                term = await leases.start_single_process_term(connection, "holder")
                original = await intents.request(connection, "original", BINDING)
                await intents.mark_dirty(connection, scopes[0], "other")
            fence = term.fence("single-process")
            page = [*scopes, "original", scopes[0]]
            with pytest.raises(Rollback):
                async with profile.database.transaction() as connection:
                    await leases.require_fence(connection, fence)
                    await intents.reconcile_dirty(connection, BINDING, page)
                    raise Rollback
            async with profile.database.transaction() as connection:
                assert await intents.scan(connection, BINDING) == (original,)
            for _ in range(2):
                async with profile.database.transaction() as connection:
                    await leases.require_fence(connection, fence)
                    await intents.reconcile_dirty(connection, BINDING, page)
                async with profile.database.transaction() as connection:
                    dirty = await intents.scan(connection, BINDING, limit=len(page), dirty_only=True)
                    assert [row.scope_id for row in dirty] == ["original", *scopes]
                    assert all(row.dirty_generation == 1 for row in dirty)
                    assert dirty[0].pending_sequence == original.pending_sequence
                    assert await intents.scan(connection, BINDING, requested_only=True) == (dirty[0],)
                    other = await intents.load(connection, scopes[0], "other")
                    assert other is not None and other.dirty_generation == 1

    asyncio.run(scenario())


def test_concurrent_first_requests_keep_one_sequence_and_both_requests(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'intents.db'}", busy_timeout_ms=10_000)
        intents = ArtifactProcessingIntentRepository()
        async with (
            SQLiteProfile.open(config, tables=SHARED_TABLES) as first,
            SQLiteProfile.open(config, tables=SHARED_TABLES) as second,
        ):
            barrier = asyncio.Barrier(2)

            async def request(profile):
                async with profile.database.transaction() as connection:
                    await barrier.wait()
                    return await intents.request(connection, "same", BINDING)

            results = await asyncio.gather(request(first), request(second))
            assert results[0].pending_sequence == results[1].pending_sequence
            async with first.database.transaction() as connection:
                stored = await intents.load(connection, "same", BINDING)
                assert stored is not None and stored.requested_generation == 2

    asyncio.run(scenario())


def test_source_publication_dirties_every_family_once_and_rolls_back_with_intent_failure() -> None:
    async def scenario() -> None:
        source = NoteSource(name="note", materialization=SourceMaterialization.CAPTURED, body="body")
        sources, intents = SourceRepository(SOURCE_ADAPTERS), ArtifactProcessingIntentRepository()
        async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:
            async with profile.database.transaction() as connection:
                await sources.add(connection, "a", source)
                await sources.add(connection, "a", source)
                for binding in SOURCE_PROCESSING_BINDINGS:
                    stored = await intents.load(connection, "a", binding)
                    assert stored is not None and stored.dirty_generation == 1 and stored.requested_generation == 0
                await connection.exec_driver_sql("""
                    CREATE TRIGGER reject_intent BEFORE INSERT ON pc_artifact_processing_intents
                    WHEN NEW.scope_id = 'b' BEGIN SELECT RAISE(ABORT, 'reject intent'); END
                """)
            with pytest.raises(IntegrityError, match="reject intent"):
                async with profile.database.transaction() as connection:
                    await sources.add(connection, "b", source)
            async with profile.database.transaction() as connection:
                assert await sources.list(connection, "b") == ()
                assert await intents.load(connection, "b", BINDING) is None

    asyncio.run(scenario())


def test_sqlite_fence_lock_serializes_worker_commit_and_term_replacement(tmp_path) -> None:
    async def scenario() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'fence.db'}", busy_timeout_ms=10_000)
        leases = ArtifactProcessingLeaseRepository()
        locked, release, replacing = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as worker_profile:
            async with worker_profile.database.transaction() as connection:
                lease = await leases.start_single_process_term(connection, "same-holder")
            async with SQLiteProfile.open(config, tables=SHARED_TABLES) as leader_profile:

                async def worker():
                    async with worker_profile.database.transaction() as connection:
                        await leases.require_fence(connection, lease.fence("single-process"))
                        locked.set()
                        await release.wait()
                        await connection.execute(
                            insert(SOURCE_JOURNAL_HEADS_TABLE).values(scope_id="commit", position=0)
                        )

                async def replace():
                    await locked.wait()
                    replacing.set()
                    async with leader_profile.database.transaction() as connection:
                        return await leases.start_single_process_term(connection, "same-holder")

                worker_task, replace_task = asyncio.create_task(worker()), asyncio.create_task(replace())
                await replacing.wait()
                # The replacement must wait while the real Worker transaction
                # owns its fence. This is production code, not a locking mock.
                await asyncio.sleep(0.03)
                assert not replace_task.done()
                release.set()
                await worker_task
                new_term = await replace_task
                assert new_term.supervisor_generation == lease.supervisor_generation + 1
                with pytest.raises(ArtifactProcessingLeadershipLostError):
                    async with worker_profile.database.transaction() as connection:
                        await leases.require_fence(connection, lease.fence("single-process"))
                        await connection.execute(
                            insert(SOURCE_JOURNAL_HEADS_TABLE).values(scope_id="stale", position=0)
                        )
                async with worker_profile.database.transaction() as connection:
                    scopes = tuple(await connection.scalars(select(SOURCE_JOURNAL_HEADS_TABLE.c.scope_id)))
                    assert scopes == ("commit",)

    asyncio.run(scenario())


def test_runtime_requires_explicit_counter_migration_without_changing_pending_work(tmp_path):
    import sqlite3

    from powercontext.builtin.persistence.dream_schema import DreamSchemaNotReadyError
    from powercontext.builtin.runtime.composition import open_builtin_contexts
    from powercontext.builtin.runtime.config import BuiltinConfig

    async def scenario():
        path = tmp_path / "upgrade.db"
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{path}"))
        async with open_builtin_contexts(config) as contexts, contexts.database.transaction() as connection:
            await ArtifactProcessingIntentRepository().request(connection, "upgrade", BINDING)
            await connection.exec_driver_sql(
                "ALTER TABLE pc_artifact_processing_intents DROP COLUMN consecutive_dream_attempts"
            )
        with sqlite3.connect(path) as connection:
            before = tuple(connection.iterdump())
        with pytest.raises(DreamSchemaNotReadyError, match="migration_required"):
            async with open_builtin_contexts(config):
                pytest.fail("Pending work needs explicit migration")
        with sqlite3.connect(path) as connection:
            assert tuple(connection.iterdump()) == before
            assert connection.execute(
                "SELECT requested_generation FROM pc_artifact_processing_intents WHERE scope_id='upgrade'"
            ).fetchone() == (1,)

    asyncio.run(scenario())

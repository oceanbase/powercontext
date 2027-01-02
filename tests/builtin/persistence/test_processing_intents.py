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
import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import event, insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.builtin.persistence.bootstrap import mysql_error_code
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import (
    ArtifactProcessingClaimLostError,
    ArtifactProcessingLeadershipLostError,
    InvalidRepositoryArgumentError,
)
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.processing_intents import (
    ArtifactProcessingIntentRepository,
    BlockedReport,
    FailureReport,
)
from powercontext.builtin.persistence.schema import create_tables
from powercontext.builtin.persistence.sources import SOURCE_PROCESSING_BINDINGS, SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.supervision import (
    ArtifactProcessingBindingStateRepository,
    ArtifactProcessingLeaseRepository,
)
from powercontext.builtin.persistence.tables import (
    ARTIFACT_PROCESSING_INTENTS_TABLE,
    ARTIFACT_PROCESSING_SEQUENCES_TABLE,
    SCOPES_TABLE,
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
    ("schedule", "requested_only", "upper_sequence", "index"),
    [
        (False, True, None, "ix_pc_processing_intent_requested"),
        (False, False, 10, "ix_pc_processing_intent_dirty"),
        (True, True, None, "ix_pc_processing_intent_requested"),
        (True, True, 10, "ix_pc_processing_intent_requested"),
    ],
)
def test_sqlite_discovery_scan_reads_through_the_marker_index(
    schedule: bool, requested_only: bool, upper_sequence: int | None, index: str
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
            if schedule:
                await intents.scan_schedule(connection, BINDING, after_sequence=1, upper_sequence=upper_sequence)
            else:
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


def test_automatic_page_rechecks_counters_without_replacing_claims_or_replaying_accepted_work() -> None:
    async def scenario() -> None:
        intents, states = ArtifactProcessingIntentRepository(), ArtifactProcessingBindingStateRepository()
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            for scope in ("fresh", "claimed", "finished", "pending"):
                await intents.mark_dirty(connection, scope, BINDING)
            await intents.mark_dirty(connection, "fresh", "another-binding")
            scan = await states.start_scan(connection, BINDING)
            page = await intents.scan(connection, BINDING, dirty_only=True)
            scopes = tuple(row.scope_id for row in page)

            # Another node can accept or finish work after the initial page read.
            for scope in ("claimed", "finished", "pending"):
                await intents.request(connection, scope, BINDING)
            await intents.request(connection, "pending", BINDING)
            await intents.schedule(connection, "claimed", BINDING, for_update=True)
            expires_at = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)
            await intents.claim(connection, "claimed", BINDING, "holder", expires_at)
            await intents.acknowledge(connection, "finished", BINDING, 1, clean_generation=1)
            await intents.admit_many(connection, scopes, BINDING, scan.scan_generation)
            claimed = await intents.require_claim(connection, "claimed", BINDING, "holder")
            assert claimed.requested_generation == 1
            assert [(r.scope_id, r.requested_generation) for r in await intents.scan_schedule(connection, BINDING)] == [
                ("fresh", 1),
                ("claimed", 1),
                ("pending", 2),
            ]
            assert all(
                r.last_auto_scan_generation == scan.scan_generation for r in await intents.scan(connection, BINDING)
            )
            assert not await intents.scan_schedule(connection, "another-binding")

            # A repeated page cannot re-request already acknowledged but still dirty input.
            await intents.acknowledge(connection, "fresh", BINDING, 1)
            await intents.admit_many(connection, scopes, BINDING, scan.scan_generation)
            assert [r.scope_id for r in await intents.scan_schedule(connection, BINDING)] == ["claimed", "pending"]

    asyncio.run(scenario())


def test_automatic_page_rejects_stale_scans_and_out_of_range_members_before_admitting_any() -> None:
    async def scenario() -> None:
        intents, states = ArtifactProcessingIntentRepository(), ArtifactProcessingBindingStateRepository()
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            original = await intents.mark_dirty(connection, "early", BINDING)
            scan = await states.start_scan(connection, BINDING)
            await intents.mark_dirty(connection, "late", BINDING)
            for invalid in ("late", "absent"):
                with pytest.raises(InvalidRepositoryArgumentError):
                    await intents.admit_many(connection, ("early", invalid), BINDING, scan.scan_generation)
            await states.finish_scan(connection, BINDING)
            await states.start_scan(connection, BINDING)
            with pytest.raises(InvalidRepositoryArgumentError):
                await intents.admit_many(connection, ("early", "late"), BINDING, scan.scan_generation)
            assert await intents.load(connection, "early", BINDING) == original
            assert not await intents.scan_schedule(connection, BINDING)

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


def _failure(failures: int, generation: int, worker_id: str) -> FailureReport:
    return FailureReport(
        failures=failures,
        failed_at=datetime(2026, 1, 1, 12, tzinfo=UTC).replace(tzinfo=None),
        request_generation=generation,
        error_code="worker_timeout",
        stage="worker",
        worker_id=worker_id,
    )


@pytest.mark.parametrize("retained_failure", [False, True], ids=["no-report", "retained-failure"])
@pytest.mark.parametrize("lift_during_claim", [False, True], ids=["unchanged", "lifted"])
def test_valid_claim_failure_keeps_its_count_and_backoff(retained_failure: bool, lift_during_claim: bool) -> None:
    from powercontext.builtin.runtime.processing_schedule import next_attempt_at

    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        expires = datetime(2026, 1, 1, 13, tzinfo=UTC).replace(tzinfo=None)
        async with SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile:
            async with profile.database.transaction() as connection:
                first = await intents.request(connection, "a", BINDING)
                previous = _failure(3, first.requested_generation, "previous") if retained_failure else None
                if previous is not None:
                    await intents.claim(connection, "a", BINDING, "previous", expires)
                    await intents.release(connection, "a", BINDING, "previous", report=previous)
                await intents.claim(connection, "a", BINDING, "worker", expires)
                claimed = await intents.schedule(connection, "a", BINDING)
                assert claimed is not None
            # Dream admission and Worker completion commit in separate transactions.
            if lift_during_claim:
                async with profile.database.transaction() as connection:
                    await intents.lift_block(connection, "a", BINDING)
                    await intents.request(connection, "a", BINDING)
            failure = _failure(1 if previous is None else previous.failures + 1, first.requested_generation, "worker")
            failure = failure.model_copy(
                update={"failed_at": datetime(2026, 1, 1, 12, 30, tzinfo=UTC).replace(tzinfo=None)}
            )
            async with profile.database.transaction() as connection:
                await intents.release(
                    connection,
                    "a",
                    BINDING,
                    "worker",
                    report=failure,
                    claimed_report_generation=claimed.report_generation,
                )
            async with profile.database.transaction() as connection:
                stored = await intents.schedule(connection, "a", BINDING)
                assert stored is not None
                assert isinstance(stored.report, FailureReport)
                assert stored.report == failure
                assert stored.claim_token is stored.claim_expires_at is None
                assert stored.handled_generation < stored.requested_generation
                assert next_attempt_at(stored.report, "a") > failure.failed_at
                if previous is not None:
                    assert next_attempt_at(stored.report, "a") > next_attempt_at(previous, "a")

    asyncio.run(scenario())


@pytest.mark.parametrize("retained_failure", [False, True], ids=["no-report", "retained-failure"])
def test_a_late_blocked_report_does_not_suppress_a_manual_lift(retained_failure: bool) -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        expires = datetime(2026, 1, 1, 13, tzinfo=UTC).replace(tzinfo=None)
        blocked_at = datetime(2026, 1, 1, 12, 30, tzinfo=UTC).replace(tzinfo=None)
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            first = await intents.request(connection, "a", BINDING)
            failure = _failure(3, first.requested_generation, "failed-worker") if retained_failure else None
            if failure is not None:
                await intents.claim(connection, "a", BINDING, "failed-worker", expires)
                await intents.release(connection, "a", BINDING, "failed-worker", report=failure)
            await intents.claim(connection, "a", BINDING, "worker", expires)
            claimed = await intents.schedule(connection, "a", BINDING)
            assert claimed is not None
            newer = await intents.request(connection, "a", BINDING)
            assert newer.requested_generation == first.requested_generation + 1
            await intents.lift_block(connection, "a", BINDING)
            await intents.release(
                connection,
                "a",
                BINDING,
                "worker",
                report=BlockedReport(
                    blocked_at=blocked_at,
                    request_generation=first.requested_generation,
                    block_code="input_budget_exceeded",
                    stage="atomic_memory",
                    failure=failure,
                ),
                claimed_report_generation=claimed.report_generation,
            )
            stored = await intents.schedule(connection, "a", BINDING)
            assert stored is not None
            assert (stored.claim_token, stored.claim_expires_at, stored.report) == (None, None, failure)
            assert stored.report_generation == claimed.report_generation + 1
            assert stored.requested_generation == newer.requested_generation
            assert stored.handled_generation < stored.requested_generation

    asyncio.run(scenario())


def test_only_the_claim_holder_commits_and_a_report_survives_until_success() -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        expires = datetime(2026, 1, 1, 13, tzinfo=UTC).replace(tzinfo=None)
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            requested = await intents.request(connection, "a", BINDING)
            initial = await intents.schedule(connection, "a", BINDING, for_update=True)
            assert initial is not None
            assert (initial.claim_token, initial.claim_expires_at, initial.report, initial.report_generation) == (
                None,
                None,
                None,
                0,
            )

            await intents.claim(connection, "a", BINDING, "first", expires)
            assert (await intents.require_claim(connection, "a", BINDING, "first")) == requested
            with pytest.raises(ArtifactProcessingClaimLostError):
                await intents.require_claim(connection, "a", BINDING, "other")

            # A failed attempt ends its claim and leaves a report under a new generation.
            await intents.release(connection, "a", BINDING, "first", report=_failure(1, 1, "first"))
            failed = await intents.schedule(connection, "a", BINDING)
            assert failed is not None
            assert (failed.claim_token, failed.claim_expires_at, failed.report_generation) == (None, None, 1)
            assert failed.report == _failure(1, 1, "first")
            with pytest.raises(ArtifactProcessingClaimLostError):
                await intents.require_claim(connection, "a", BINDING, "first")

            # A successor's claim replaces the token. The earlier holder can neither commit nor report,
            # and claiming or releasing without a report leaves the stored report alone.
            replaced, holder = "second", "fourth"
            await intents.claim(connection, "a", BINDING, replaced, expires)
            await intents.claim(connection, "a", BINDING, "third", expires + timedelta(minutes=1))
            for late in (
                intents.release(connection, "a", BINDING, replaced, report=_failure(2, 1, replaced)),
                intents.acknowledge(connection, "a", BINDING, 1, claim_token=replaced),
            ):
                with pytest.raises(ArtifactProcessingClaimLostError):
                    await late
            await intents.release(connection, "a", BINDING, "third")
            released = await intents.schedule(connection, "a", BINDING)
            assert released is not None
            assert (released.claim_token, released.report, released.report_generation) == (
                None,
                _failure(1, 1, "first"),
                1,
            )

            # Success by the holder ends the claim and the report in the statement that acknowledges.
            await intents.claim(connection, "a", BINDING, holder, expires)
            acknowledged = await intents.acknowledge(connection, "a", BINDING, 1, claim_token=holder)
            assert acknowledged.handled_generation == 1
            done = await intents.schedule(connection, "a", BINDING)
            assert done is not None
            assert (done.claim_token, done.claim_expires_at, done.report, done.report_generation) == (
                None,
                None,
                None,
                2,
            )

    asyncio.run(scenario())


def test_schedule_scan_pages_unhandled_requests_and_a_new_term_can_drop_every_claim() -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        expires = datetime(2026, 1, 1, 13, tzinfo=UTC).replace(tzinfo=None)
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            for scope in ("a", "b", "c"):
                await intents.request(connection, scope, BINDING)
            await intents.request(connection, "a", "other-binding")
            await intents.mark_dirty_many(connection, "dirty-only", (BINDING,))
            await intents.acknowledge(connection, "b", BINDING, 1)
            await intents.claim(connection, "a", BINDING, "one", expires)
            await intents.claim(connection, "a", "other-binding", "two", expires)

            first = await intents.scan_schedule(connection, BINDING, limit=1)
            assert [(row.scope_id, row.claim_token, row.claim_expires_at) for row in first] == [("a", "one", expires)]
            rest = await intents.scan_schedule(connection, BINDING, after_sequence=first[0].pending_sequence)
            assert [(row.scope_id, row.claim_token) for row in rest] == [("c", None)]

            assert await intents.clear_claims(connection, (BINDING,)) == 1
            assert [row.claim_token for row in await intents.scan_schedule(connection, BINDING)] == [None, None]
            other = await intents.schedule(connection, "a", "other-binding")
            assert other is not None
            assert [other.claim_token] == ["two"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "stored",
    [
        # As a node of a later release would store them: a later version of a known category, a
        # category this release does not know, and a later version that lacks today's fields.
        b'{"version":2,"category":"failure","detail":{"attempts":1}}',
        b'{"version":1,"category":"quota","retry_after":"2026-01-01T13:00:00"}',
        b'{"version":2,"category":"blocked","blocked_at":"2026-01-01T12:00:00","request_generation":1,'
        b'"block_code":"window_attempt_limit","stage":"topic_memory"}',
    ],
)
def test_a_report_of_an_unknown_category_or_version_reads_as_no_report_and_does_not_stop_the_scan(stored) -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        expires = datetime(2026, 1, 1, 13, tzinfo=UTC).replace(tzinfo=None)
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            for scope in ("newer", "current"):
                await intents.request(connection, scope, BINDING)
                await intents.claim(connection, scope, BINDING, "worker", expires)
                await intents.release(connection, scope, BINDING, "worker", report=_failure(1, 1, "worker"))
            await connection.execute(
                update(table)
                .where(table.c.scope_id == "newer", table.c.binding_name == BINDING)
                .values(last_report=stored)
            )

            rows = await intents.scan_schedule(connection, BINDING)
            assert [(row.scope_id, row.report is None) for row in rows] == [("newer", True), ("current", False)]
            newer = await intents.schedule(connection, "newer", BINDING)
            assert newer is not None and newer.report is None and newer.report_generation == 1

    asyncio.run(scenario())


def test_each_report_category_is_stored_in_its_own_structure_and_added_fields_are_ignored() -> None:
    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        table = ARTIFACT_PROCESSING_INTENTS_TABLE
        at = datetime(2026, 1, 1, 12, tzinfo=UTC).replace(tzinfo=None)
        blocked = BlockedReport(
            blocked_at=at,
            request_generation=1,
            block_code="window_attempt_limit",
            stage="topic_memory",
            failure=_failure(3, 1, "worker"),
        )

        async def stored(connection, scope):
            statement = select(table.c.last_report).where(table.c.scope_id == scope, table.c.binding_name == BINDING)
            return json.loads((await connection.execute(statement)).scalar_one())

        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            for scope, report in (("failed", _failure(2, 1, "worker")), ("blocked", blocked)):
                await intents.request(connection, scope, BINDING)
                await intents.claim(connection, scope, BINDING, "worker", at + timedelta(hours=1))
                await intents.release(connection, scope, BINDING, "worker", report=report)
                row = await intents.schedule(connection, scope, BINDING)
                assert row is not None and row.report == report

            assert await stored(connection, "failed") == {
                "category": "failure",
                "version": 1,
                "failures": 2,
                "failed_at": "2026-01-01T12:00:00",
                "request_generation": 1,
                "error_code": "worker_timeout",
                "stage": "worker",
                "worker_id": "worker",
                "trace_id": None,
            }
            assert await stored(connection, "blocked") == {
                "category": "blocked",
                "version": 1,
                "blocked_at": "2026-01-01T12:00:00",
                "request_generation": 1,
                "block_code": "window_attempt_limit",
                "stage": "topic_memory",
                "failure": {**(await stored(connection, "failed")), "failures": 3},
            }

            # A field added without a new version is one that readers may ignore.
            payload = {**(await stored(connection, "blocked")), "remediation": "administrator_retry"}
            await connection.execute(
                update(table)
                .where(table.c.scope_id == "blocked", table.c.binding_name == BINDING)
                .values(last_report=json.dumps(payload).encode())
            )
            row = await intents.schedule(connection, "blocked", BINDING)
            assert row is not None and row.report == blocked

    asyncio.run(scenario())


@pytest.mark.parametrize("retained_failure", [False, True])
def test_oceanbase_snapshot_release_recovers_after_transaction_rollback(retained_failure: bool) -> None:
    url = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
    if not url:
        pytest.skip("set POWERCONTEXT_TEST_OCEANBASE_URL to a dedicated test database")

    async def scenario() -> None:
        intents = ArtifactProcessingIntentRepository()
        scope = str(uuid4())
        now = datetime.now(UTC).replace(tzinfo=None)
        failure = _failure(3, 1, "failed-worker") if retained_failure else None
        report = BlockedReport(
            blocked_at=now,
            request_generation=1,
            block_code="input_budget_exceeded",
            stage="atomic_memory",
            failure=failure,
        )
        async with OceanBaseProfile.open(
            OceanBaseConfig(url=SecretStr(url)), tables=(SCOPES_TABLE, *SHARED_TABLES)
        ) as profile:
            async with profile.database.transaction() as connection:
                await intents.request(connection, scope, BINDING)
                if failure is not None:
                    await intents.claim(connection, scope, BINDING, "failed-worker", now + timedelta(minutes=1))
                    await intents.release(connection, scope, BINDING, "failed-worker", report=failure)
                await intents.claim(connection, scope, BINDING, "worker", now + timedelta(minutes=1))
            # OceanBase rejects a locking read of a concurrently changed row under RR.
            # Let the error leave the transaction so its owner rolls the whole attempt back.
            with pytest.raises(DBAPIError) as conflict:
                async with profile.database.transaction(consistent_snapshot=True) as worker:
                    claimed = await intents.schedule(worker, scope, BINDING)
                    assert claimed is not None
                    async with profile.database.transaction() as recovery:
                        await intents.request(recovery, scope, BINDING)
                        await intents.lift_block(recovery, scope, BINDING)
                    await intents.release(
                        worker,
                        scope,
                        BINDING,
                        "worker",
                        report=report,
                        claimed_report_generation=claimed.report_generation,
                    )
            assert mysql_error_code(conflict.value) == 6235

            async with profile.database.transaction() as connection:
                recovered = await intents.schedule(connection, scope, BINDING)
                assert recovered is not None
                assert recovered.claim_token == claimed.claim_token
                assert recovered.report == failure
                assert recovered.report_generation == claimed.report_generation + 1
                # Retain the original assignment's generation in the fresh transaction.
                await intents.release(
                    connection,
                    scope,
                    BINDING,
                    "worker",
                    report=report,
                    claimed_report_generation=claimed.report_generation,
                )
            async with profile.database.transaction() as connection:
                stored = await intents.schedule(connection, scope, BINDING)
                assert stored is not None
                assert (stored.claim_token, stored.claim_expires_at, stored.report) == (None, None, failure)
                assert stored.report_generation == claimed.report_generation + 1
                assert stored.requested_generation == 2
                assert stored.handled_generation == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("retained_failure", [False, True])
def test_mysql_current_read_preserves_recovery_inside_an_older_snapshot(retained_failure: bool) -> None:
    """Exercise InnoDB SQL semantics, not additional Server backend support."""
    url = os.environ.get("POWERCONTEXT_TEST_MYSQL_URL")
    if not url:
        pytest.skip("set POWERCONTEXT_TEST_MYSQL_URL to a dedicated mysql+aiomysql test database")

    async def scenario() -> None:
        engine = create_async_engine(url, hide_parameters=True, connect_args={"init_command": "SET autocommit = 0"})
        database = AsyncDatabase.own(engine)
        intents = ArtifactProcessingIntentRepository()
        scope = str(uuid4())
        now = datetime.now(UTC).replace(tzinfo=None)
        failure = _failure(3, 1, "failed-worker") if retained_failure else None
        try:
            async with database.transaction() as connection:
                version = (await connection.exec_driver_sql("SELECT VERSION()")).scalar_one()
                assert not any(name in version.lower() for name in ("oceanbase", "mariadb"))
                assert (await connection.exec_driver_sql("SELECT @@default_storage_engine")).scalar_one() == "InnoDB"
                await create_tables(
                    connection, (ARTIFACT_PROCESSING_SEQUENCES_TABLE, ARTIFACT_PROCESSING_INTENTS_TABLE)
                )
                await intents.request(connection, scope, BINDING)
                if failure is not None:
                    await intents.claim(connection, scope, BINDING, "failed-worker", now + timedelta(minutes=1))
                    await intents.release(connection, scope, BINDING, "failed-worker", report=failure)
                await intents.claim(connection, scope, BINDING, "worker", now + timedelta(minutes=1))
            async with database.transaction(consistent_snapshot=True) as worker:
                claimed = await intents.schedule(worker, scope, BINDING)
                assert claimed is not None
                async with database.transaction() as recovery:
                    await intents.request(recovery, scope, BINDING)
                    await intents.lift_block(recovery, scope, BINDING)
                # Establish that a plain read still sees the original report generation.
                snapshot = await intents.schedule(worker, scope, BINDING)
                assert snapshot is not None and snapshot.report_generation == claimed.report_generation
                assert snapshot.requested_generation == 1
                await intents.release(
                    worker,
                    scope,
                    BINDING,
                    "worker",
                    report=BlockedReport(
                        blocked_at=now,
                        request_generation=1,
                        block_code="input_budget_exceeded",
                        stage="atomic_memory",
                        failure=failure,
                    ),
                    claimed_report_generation=claimed.report_generation,
                )
            async with database.transaction() as connection:
                stored = await intents.schedule(connection, scope, BINDING)
                assert stored is not None
                assert (stored.claim_token, stored.claim_expires_at, stored.report) == (None, None, failure)
                assert stored.report_generation == claimed.report_generation + 1
                assert stored.requested_generation == 2
                assert stored.handled_generation == 0
        finally:
            await database.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("retained_failure", [False, True])
def test_lifting_an_unclaimed_unblocked_intent_preserves_its_queued_generation(retained_failure):
    async def scenario():
        intents = ArtifactProcessingIntentRepository()
        async with (
            SQLiteProfile.open(SQLiteConfig(), tables=SHARED_TABLES) as profile,
            profile.database.transaction() as connection,
        ):
            await intents.request(connection, "queued", BINDING)
            if retained_failure:
                await intents.claim(
                    connection, "queued", BINDING, "worker", datetime(2026, 1, 1, 13, tzinfo=UTC).replace(tzinfo=None)
                )
                await intents.release(connection, "queued", BINDING, "worker", report=_failure(1, 1, "worker"))
            queued = await intents.schedule(connection, "queued", BINDING)
            await intents.request(connection, "queued", BINDING)
            await intents.lift_block(connection, "queued", BINDING)
            current = await intents.schedule(connection, "queued", BINDING)
            assert queued is not None and current is not None
            assert current.report_generation == queued.report_generation
            assert current.report == queued.report
            assert current.requested_generation == queued.requested_generation + 1

    asyncio.run(scenario())

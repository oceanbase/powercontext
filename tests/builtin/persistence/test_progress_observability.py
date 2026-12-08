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

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.progress import (
    WINDOW_BUCKETS,
    ArtifactProgressDelta,
    CursorProgress,
    ProgressCollector,
    record_revisions,
    validated_progress_delta,
)
from powercontext.builtin.persistence.tables import SOURCE_CURSORS_TABLE
from powercontext.builtin.sources import SourceCursor


def test_cursor_progress_waits_for_commit_and_discards_rollback_and_savepoint_rollback() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(SOURCE_CURSORS_TABLE.create)
        observed: list[ArtifactProgressDelta] = []
        database = AsyncDatabase.own(engine)
        database.progress_observer = observed.append
        cursors = SourceCursorRepository()
        try:
            async with database.transaction() as connection:
                stored = await cursors.save(
                    connection,
                    "scope",
                    "topic-memory-source-window",
                    SourceCursor(sequence=10),
                    expected_generation=None,
                )
                assert observed == [], "commit event must not publish before the outer context confirms success"
            assert stored.generation == 1
            assert len(observed) == 1
            assert observed[0].cursors[0][0] == "topic-memory"
            assert observed[0].cursors[0][1].advances == 1
            assert observed[0].cursors[0][1].distance == 10

            async with database.transaction() as connection:
                await cursors.save(
                    connection,
                    "scope",
                    "topic-memory-source-window",
                    SourceCursor(sequence=10),
                    expected_generation=1,
                )
            assert len(observed) == 1, "an unchanged cursor save is not journal progress"

            with pytest.raises(RuntimeError, match="rollback outer"):
                async with database.transaction() as connection:
                    await cursors.save(
                        connection,
                        "scope",
                        "topic-memory-source-window",
                        SourceCursor(sequence=20),
                        expected_generation=2,
                    )
                    raise RuntimeError("rollback outer")  # noqa: TRY003
            assert len(observed) == 1

            async with database.transaction() as connection:
                with pytest.raises(RuntimeError, match="rollback savepoint"):
                    async with connection.begin_nested():
                        await cursors.save(
                            connection,
                            "scope",
                            "topic-memory-source-window",
                            SourceCursor(sequence=20),
                            expected_generation=2,
                        )
                        raise RuntimeError("rollback savepoint")  # noqa: TRY003
                await cursors.save(
                    connection,
                    "scope",
                    "topic-memory-source-window",
                    SourceCursor(sequence=15),
                    expected_generation=2,
                )
            assert len(observed) == 2
            cursor = observed[1].cursors[0][1]
            assert cursor.advances == 1
            assert cursor.distance == 5
            assert sum(cursor.buckets) == 1
        finally:
            await database.close()

    asyncio.run(scenario())


def test_revision_rows_commit_as_bounded_family_counts() -> None:
    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        observed: list[ArtifactProgressDelta] = []
        database = AsyncDatabase.own(engine)
        database.progress_observer = observed.append
        try:
            async with database.transaction() as connection:
                record_revisions(connection, ["memory", "memory", "Invalid Family"])
                assert observed == []
            assert observed[-1].revisions == (("memory", 2), ("other", 1))
        finally:
            await database.close()

    asyncio.run(scenario())


def test_child_progress_validation_rejects_unsafe_or_inconsistent_reports() -> None:
    buckets = (1, *([0] * len(WINDOW_BUCKETS)))
    valid = ArtifactProgressDelta(
        cursors=(("topic-memory", CursorProgress(advances=1, distance=10, buckets=buckets)),),
        revisions=(("memory", 2),),
    )
    normalized = validated_progress_delta(valid)
    assert normalized == valid

    collector = ProgressCollector()
    collector.add(valid)
    before = collector.snapshot()
    invalid_reports = (
        ArtifactProgressDelta(cursors=(("topic-memory", CursorProgress(advances=True, distance=10, buckets=buckets)),)),
        ArtifactProgressDelta(cursors=(("topic-memory", CursorProgress(advances=1, distance=10, buckets=(0,) * 11)),)),
        ArtifactProgressDelta(revisions=(("memory", -1),)),
    )
    for report in invalid_reports:
        collector.add(report)
    assert collector.snapshot() == before

    unsafe = validated_progress_delta(ArtifactProgressDelta(revisions=(("../../private", 1),)))
    assert unsafe is not None and unsafe.revisions == (("other", 1),)


def test_invalidated_connection_rollback_preserves_original_error_and_cancellation() -> None:
    async def scenario() -> None:
        # Unconfigured SDK path (progress_observer is None): install_progress_events()
        # is still active on the engine and must not mask failures with PendingRollbackError.
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        database = AsyncDatabase.own(engine)
        try:
            with pytest.raises(RuntimeError, match="original failure"):
                async with database.transaction() as connection:
                    await connection.invalidate()
                    raise RuntimeError("original failure")  # noqa: TRY003

            async def cancelled_transaction() -> None:
                async with database.transaction() as connection:
                    await connection.invalidate()
                    raise asyncio.CancelledError

            with pytest.raises(asyncio.CancelledError):
                await cancelled_transaction()
        finally:
            await database.close()

        # Configured observer with buffered progress and savepoint: invalidation
        # discards uncommitted progress and preserves the original exception.
        observed: list[ArtifactProgressDelta] = []
        observed_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        observed_db = AsyncDatabase.own(observed_engine)
        observed_db.progress_observer = observed.append
        try:
            with pytest.raises(RuntimeError, match="invalidated after write"):
                async with observed_db.transaction() as connection:
                    record_revisions(connection, ["memory"])
                    async with connection.begin_nested():
                        record_revisions(connection, ["skill"])
                        await connection.invalidate()
                        raise RuntimeError("invalidated after write")  # noqa: TRY003
            assert observed == []

            async with observed_db.transaction() as connection:
                record_revisions(connection, ["memory"])
            assert len(observed) == 1
            assert observed[0].revisions == (("memory", 1),)
        finally:
            await observed_db.close()

    asyncio.run(scenario())

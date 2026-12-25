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

"""Startup reconciliation of pending Sources across full and partially populated pages."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import event, insert

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.errors import ArtifactProcessingLeadershipLostError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.supervision import ArtifactProcessingLeaseRepository
from powercontext.builtin.persistence.tables import SOURCE_JOURNAL_HEADS_TABLE
from powercontext.builtin.runtime.processing_discovery import SourceProcessingPendingProvider
from powercontext.builtin.sources import SourceCursor
from tests.builtin.runtime.test_processing_consumption import BINDING
from tests.builtin.runtime.test_processing_scheduler import _intent, _profile


def test_reconcile_pages_over_dirty_backlog_without_per_scope_locks_or_queries(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "dirty") as profile:
            db = profile.database
            provider = SourceProcessingPendingProvider(db, BINDING, "memory")
            intents = ArtifactProcessingIntentRepository()
            scopes = [f"a{i:02}" for i in range(20)]
            async with db.transaction() as connection:
                lease = await ArtifactProcessingLeaseRepository().start_single_process_term(connection, "owner")
                await connection.execute(
                    insert(SOURCE_JOURNAL_HEADS_TABLE),
                    [{"scope_id": scope, "position": 1} for scope in [*scopes, "tail"]],
                )
                for scope in scopes:
                    await intents.mark_dirty(connection, scope, BINDING)
            fence = lease.fence("single-process")
            statements = []

            def capture(_conn, _cursor, statement, *_args):
                statements.append(statement.lower())

            event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
            try:
                after = await provider.reconcile(None, len(scopes), fence=fence)
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
            assert after == scopes[-1]
            assert len(statements) < len(scopes)
            assert not any(sql.startswith(("insert", "update", "delete")) for sql in statements)
            assert await _intent(db, BINDING, "tail") is None
            assert await provider.reconcile(after, len(scopes), fence=fence) is None
            assert (await _intent(db, BINDING, "tail")).dirty_generation == 1
            async with db.transaction() as connection:
                await ArtifactProcessingLeaseRepository().start_single_process_term(connection, "successor")
            with pytest.raises(ArtifactProcessingLeadershipLostError):
                await provider.reconcile(None, len(scopes), fence=fence)

    asyncio.run(scenario())


def test_reconcile_repairs_only_missing_or_clean_lagging_intents_of_the_current_binding(tmp_path):
    async def scenario():
        async with _profile(tmp_path, "repair") as profile:
            db = profile.database
            provider = SourceProcessingPendingProvider(db, BINDING, "memory")
            leases = ArtifactProcessingLeaseRepository()
            intents = ArtifactProcessingIntentRepository()
            async with db.transaction() as connection:
                lease = await leases.start_single_process_term(connection, "owner")
                await connection.execute(
                    insert(SOURCE_JOURNAL_HEADS_TABLE),
                    [{"scope_id": s, "position": 2} for s in ("missing", "clean", "current", "dirty")],
                )
                await intents.mark_dirty(connection, "missing", "other")
                await intents.ensure(connection, "clean", BINDING)
                await intents.mark_dirty(connection, "dirty", BINDING)
                dirty = await intents.request(connection, "dirty", BINDING)
                for scope, position in (("clean", 1), ("current", 2)):
                    await SourceCursorRepository().save(
                        connection, scope, BINDING, SourceCursor(sequence=position), expected_generation=None
                    )
            fence = lease.fence("single-process")
            for _ in range(2):
                assert await provider.reconcile(None, 10, fence=fence) is None
            for scope in ("missing", "clean"):
                row = await _intent(db, BINDING, scope)
                assert row.dirty_generation == 1 and row.requested_generation == 0
            assert (await _intent(db, "other", "missing")).dirty_generation == 1
            assert await _intent(db, BINDING, "dirty") == dirty
            assert await _intent(db, BINDING, "current") is None
            async with db.transaction() as connection:
                await leases.start_single_process_term(connection, "successor")
            with pytest.raises(ArtifactProcessingLeadershipLostError):
                await provider.reconcile(None, 10, fence=fence)

    asyncio.run(scenario())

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

"""Source cursor progress across interleaved origins, retries and bounded recovery."""

import asyncio
import json

import pytest
from sqlalchemy import insert, select

from powercontext.builtin.persistence import GenerationConflictError, InvalidStoredPayloadError
from powercontext.builtin.persistence.tables import SOURCE_CURSORS_TABLE, SOURCES_TABLE
from powercontext.builtin.sources import SourceCursor
from powercontext.builtin.triggers import SOURCE_WINDOW_TRIGGER_NAME
from tests.builtin.persistence.contract import repository_profile


def test_scalar_cursor_preserves_its_public_field_when_serializing_and_copying():
    cursor = SourceCursor(sequence=11)
    assert cursor.model_dump(include={"sequence"}) == cursor.model_dump(by_alias=False) == {"sequence": 11}
    assert SourceCursor.model_validate_json(cursor.model_dump_json(by_alias=False)) == cursor
    assert cursor.model_copy(update={"sequence": 22}).sequence == 22


async def _journal(connection, origins: list[str | None]) -> None:
    await connection.execute(
        insert(SOURCES_TABLE),
        [
            {
                "scope_id": "receiver",
                "source_type": "content",
                "source_id": f"source-{position}",
                "origin_scope_id": origin,
                "journal_position": position,
                "payload": b"{}",
            }
            for position, origin in enumerate(origins, start=1)
        ],
    )


def test_failed_origin_keeps_exact_batch_and_resumes_sparse_tail_after_restart() -> None:
    async def run():
        async with repository_profile() as (profile, repositories):
            cursors = repositories.cursors
            binding = SOURCE_WINDOW_TRIGGER_NAME
            async with profile.database.transaction() as conn:
                await _journal(conn, [None, "a", "b", "a", None, "a", *(["b"] * 600), "a"])
                saved = await cursors.save(
                    conn, "receiver", binding, SourceCursor(sequence=1), expected_generation=None
                )
                window = await cursors.select_origin_window(conn, "receiver", saved.cursor, head=5, limit=4, now=0)
                assert window.positions == (2, 4)
                cursor = window.park(retry_at=20)
                assert (cursor.sequence, cursor.through, cursor.processed_count) == (1, 5, 1)
                other = []
                while cursor.runnable(607, 10):
                    window = await cursors.select_origin_window(conn, "receiver", cursor, head=607, limit=100, now=10)
                    other.extend(window.positions)
                    cursor = window.consume() if window.positions else window.cursor
                assert other == [3, 5, *range(7, 607)]
                assert (cursor.sequence, cursor.through, cursor.processed_count) == (1, 607, 603)
                await cursors.save(conn, "receiver", binding, cursor, expected_generation=saved.generation)
                with pytest.raises(GenerationConflictError):
                    await cursors.save(conn, "receiver", binding, saved.cursor, expected_generation=saved.generation)
            resumed = []
            while True:
                async with profile.database.transaction() as conn:
                    current = await cursors.load(conn, "receiver", binding)
                    assert current is not None
                    if current.cursor.sequence == 607:
                        assert await conn.scalar(select(SOURCE_CURSORS_TABLE.c.cursor)) == b'{"sequence":607}'
                        break
                    window = await cursors.select_origin_window(
                        conn, "receiver", current.cursor, head=607, limit=100, now=20
                    )
                    if window.positions:
                        resumed.append(window.positions)
                        assert window.origin_scope_id == "a"
                        after = window.consume()
                    else:
                        assert window.cursor.sequence > current.cursor.sequence
                        assert window.cursor.processed_count == current.cursor.processed_count
                        after = window.cursor
                    await cursors.save(conn, "receiver", binding, after, expected_generation=current.generation)
            assert resumed == [(2, 4), (6,), (607,)]

    asyncio.run(run())


def test_full_failure_set_waits_then_drains_without_skipping_new_origins() -> None:
    async def run():
        async with (
            repository_profile() as (profile, repositories),
            profile.database.transaction() as conn,
        ):
            await _journal(conn, [str(i) for i in range(1000)])
            cursor = SourceCursor()
            blocked = []
            while cursor.runnable(1000, 0):
                window = await repositories.cursors.select_origin_window(
                    conn, "receiver", cursor, head=1000, limit=100, now=0
                )
                blocked.extend(window.positions)
                cursor = window.park(retry_at=5)
            assert blocked == list(range(1, cursor.through + 1))
            assert cursor.processed_count == 0 and 0 < cursor.through < 1000
            assert len(cursor.model_dump_json().encode()) <= 32 * 1024
            recovered = []
            for _ in range(1000):
                window = await repositories.cursors.select_origin_window(
                    conn, "receiver", cursor, head=1000, limit=100, now=5
                )
                (position,) = window.positions
                recovered.append(position)
                cursor = window.consume()
            assert [p for p in recovered if p in blocked] == blocked
            assert [p for p in recovered if p not in blocked] == list(range(len(blocked) + 1, 1001))
            assert cursor == SourceCursor(sequence=1000)

    asyncio.run(run())


def test_shrink_splits_only_failed_origin_and_rejects_missing_journal_positions() -> None:
    async def run():
        async with (
            repository_profile() as (profile, repositories),
            profile.database.transaction() as conn,
        ):
            await _journal(conn, ["a", "b", "a", "b", "a", "a"])
            cursors = repositories.cursors
            first = await cursors.select_origin_window(conn, "receiver", SourceCursor(), head=6, limit=6, now=0)
            cursor = first.park(retry_at=1, shrink=True)
            for now, positions in [(0, (2, 4)), (1, (1, 3)), (1, (5, 6))]:
                window = await cursors.select_origin_window(conn, "receiver", cursor, head=6, limit=6, now=now)
                assert window.positions == positions
                cursor = window.consume()
            assert cursor == SourceCursor(sequence=6)
            with pytest.raises(InvalidStoredPayloadError):
                await cursors.select_origin_window(conn, "receiver", cursor, head=7, limit=6, now=0)

    asyncio.run(run())


def test_reduced_window_survives_restart_until_only_that_origins_backlog_drains() -> None:
    async def run():
        async with (
            repository_profile() as (profile, repositories),
            profile.database.transaction() as conn,
        ):
            await _journal(conn, ["a", "b", "a", "b", "a", "a", "a"])
            cursors = repositories.cursors
            first = await cursors.select_origin_window(conn, "receiver", SourceCursor(), head=5, limit=5, now=0)
            assert first.positions == (1, 3, 5)
            cursor = first.park(retry_at=10, shrink=True)
            for now, positions in [(0, (2, 4)), (10, (1,)), (10, (3,)), (10, (5,))]:
                restored = SourceCursor.model_validate_json(cursor.model_dump_json())
                window = await cursors.select_origin_window(conn, "receiver", restored, head=5, limit=5, now=now)
                assert window.positions == positions
                cursor = window.consume()
            assert cursor == SourceCursor(sequence=5)
            new = await cursors.select_origin_window(conn, "receiver", cursor, head=7, limit=5, now=11)
            assert new.positions == (6, 7)

    asyncio.run(run())


def test_inconsistent_or_unknown_checkpoint_never_restarts_at_zero() -> None:
    async def run():
        async with (
            repository_profile() as (profile, repositories),
            profile.database.transaction() as conn,
        ):
            for i, data in enumerate([
                {},
                {"sequence": -1},
                {"sequence": {"v": 3, "through": 3, "pending": {"a": {"positions": [1]}}}},
                {"sequence": {"v": 2, "through": 3, "pending": {"a": {"positions": [3, 1]}}}},
                {"sequence": {"v": 2, "through": 3, "pending": {"a": {"positions": [1]}, "b": {"positions": [1]}}}},
                {"sequence": {"v": 2, "through": 3, "pending": {"a": {"positions": [4]}}}},
                {"sequence": {"v": 2, "through": 3, "pending": {"a": {"positions": [], "remaining": 1}}}},
            ]):
                await conn.execute(
                    insert(SOURCE_CURSORS_TABLE).values(
                        scope_id=str(i),
                        binding_name=SOURCE_WINDOW_TRIGGER_NAME,
                        cursor=json.dumps(data).encode(),
                        generation=1,
                    )
                )
                with pytest.raises(InvalidStoredPayloadError):
                    await repositories.cursors.load(conn, str(i), SOURCE_WINDOW_TRIGGER_NAME)

    asyncio.run(run())


@pytest.mark.parametrize("limit", [1, 4])
def test_infrequent_schedule_services_new_origins_and_rotates_due_retries(limit):
    async def run():
        async with (
            repository_profile() as (profile, repositories),
            profile.database.transaction() as conn,
        ):
            await _journal(conn, ["a", "b", "c", "d"])
            cursor = SourceCursor()
            completed = []
            retries = []
            for hour in range(12):
                now = hour * 3600
                window = await repositories.cursors.select_origin_window(
                    conn, "receiver", cursor, head=4, limit=limit, now=now
                )
                if window.origin_scope_id in {"a", "b"}:
                    retries.append(window.origin_scope_id)
                    cursor = window.park(retry_at=now + 1800)
                else:
                    completed.extend(window.positions)
                    cursor = window.consume()
            assert completed == [3, 4]
            assert set(retries[-2:]) == {"a", "b"}
            assert cursor.processed_count == 2 and cursor.sequence == 0
            # Recover in deadline order. The earlier retry can belong to either journal position.
            for origin in retries[-2:]:
                position = 1 if origin == "a" else 2
                window = await repositories.cursors.select_origin_window(
                    conn, "receiver", cursor, head=4, limit=limit, now=24 * 3600
                )
                assert window.positions == (position,)
                cursor = window.consume()
            assert cursor == SourceCursor(sequence=4)

    asyncio.run(run())


def test_retry_diagnostics_fit_at_capacity_and_older_checkpoints_remain_readable():
    from powercontext.builtin.sources.origin_cursor import OriginWindow, register_page

    # Wide origin names and long journal positions leave the least room for retry metadata.
    origins = tuple(str(i).zfill(254) for i in range(64))
    start = 10**18
    cursor = register_page(SourceCursor(sequence=start), tuple(key for key in origins for _ in range(4)))
    assert cursor.progress is not None
    for key, row in cursor.progress.pending.items():
        cursor = OriginWindow(cursor, key, row.positions).park(
            retry_at=1_800_000_030, failed_at=1_800_000_000, error_code="inference_budget_exceeded"
        )
    payload = cursor.model_dump_json().encode()
    assert len(payload) <= 32 * 1024
    restored = SourceCursor.model_validate_json(payload)
    assert restored == cursor and restored.progress is not None
    assert restored.progress.next_retry is not None and restored.progress.next_retry.attempts == 1

    # The original full page has no diagnostic fields. It must drain before admitting a new page.
    old = {key: {"positions": [pos], "attempts": 1, "retry_at": 30} for pos, key in enumerate(origins, 1)}
    current = SourceCursor.model_validate({"sequence": {"v": 2, "through": len(old), "pending": old}})
    assert not current.runnable(65, 29)
    assert current.runnable(65, 30)
